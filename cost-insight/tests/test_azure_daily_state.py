"""ResourceVersion claims and append-only bounded redacted evidence."""
import copy
import io
import json
from urllib.error import HTTPError

import pytest

from cost_insight.jobs import azure_daily_state as module
from cost_insight.jobs.retry_failed_warehouse_jobs import KubernetesAPI
from cost_insight.utilization import azure
from test_azure_daily import API, DAY, SETTLED, inventory


@pytest.fixture
def state(monkeypatch):
    monkeypatch.setenv("POD_UID", "pod-one")
    return module.DailyState(API())


def entry(**changes):
    return {"day": DAY, "account_id": azure.ACCOUNT_ID, **inventory()["instances"][0],
            "reason": "missing_metrics", "attempts": 4, "retry": 3,
            "phase": "handle_message", **changes}


def draining(state):
    state.claim_publish(DAY)
    state.finish(DAY, "publish", {"candidates": 2})
    state.claim_drain(DAY, state.current())


def test_cas_conflict_retry_and_duplicate_claim(state):
    state.client.conflicts = 1
    state.claim_publish(DAY)
    patches = [p for m, p in state.client.calls if m == "PATCH"]
    assert [p["metadata"]["resourceVersion"] for p in patches] == ["1", "2"]
    with pytest.raises(ValueError, match="state changed"):
        state.claim_publish(DAY)


@pytest.mark.parametrize("previous,changed", [
    (None, {"day": DAY, "status": "publishing", "pod_uid": "other"}), (None, SETTLED),
    (SETTLED, {**SETTLED, "day": "2026-12-13"}), (SETTLED, {**SETTLED, "committed": 2.0}),
])
def test_cas_race_never_adopts_new_or_stale_baseline(state, previous, changed):
    if previous:
        state.client.cm["data"]["current.json"] = module.canonical(previous)
    state.client.conflicts = 1
    state.client.mutate = lambda cm: cm["data"].update({"current.json": module.canonical(changed)})
    with pytest.raises(ValueError, match="state changed"):
        state.claim_publish(DAY, previous)
    assert state.current() == changed
    assert len([m for m, _ in state.client.calls if m == "PATCH"]) == 1


def test_confirmed_rejection_limit_and_unknown_failure_no_retry(state):
    state.client.conflicts = 3
    with pytest.raises(ValueError, match="409"):
        state.claim_publish(DAY)
    assert len([m for m, _ in state.client.calls if m == "PATCH"]) == 3
    state.client.patch_error = TimeoutError("uncertain")
    with pytest.raises(TimeoutError):
        state.claim_publish(DAY)
    assert len([m for m, _ in state.client.calls if m == "PATCH"]) == 4


def test_patch_success_must_be_read_confirmed(state):
    original = state.client._request

    def request(method, path, payload=None, **kwargs):
        result = original(method, path, payload, **kwargs)
        if method == "PATCH":
            state.client.cm["data"].clear()
        return result
    state.client._request = request
    with pytest.raises(ValueError, match="persistence"):
        state.claim_publish(DAY)


@pytest.mark.parametrize("change", [
    lambda cm: cm["metadata"].update(name="other"),
    lambda cm: cm["metadata"].update(uid=""),
    lambda cm: cm["metadata"].update(resourceVersion=""),
    lambda cm: cm["metadata"].update(deletionTimestamp="now"),
    lambda cm: cm.update(data=[]),
    lambda cm: cm["data"].update({"arbitrary": "x"}),
    lambda cm: cm["data"].update({"current.json": {}}),
    lambda cm: cm["data"].update({"recent.json": "{}"}),
    lambda cm: cm["data"].update({"current.json": "null"}),
])
def test_invalid_preprovisioned_state_fails(state, change):
    change(state.client.cm)
    with pytest.raises((ValueError, TypeError)):
        state.current()


@pytest.mark.parametrize("previous,day", [
    (None, "20261214"), (None, "bad"), ({**SETTLED, "day": "2026-12-15"}, DAY),
    ({**SETTLED, "day": DAY}, DAY), ({**SETTLED, "day": "20261212"}, DAY),
    ({**SETTLED, "committed": None}, DAY), ({**SETTLED, "status": "publishing"}, DAY),
])
def test_invalid_publish_history_cannot_claim(state, previous, day):
    with pytest.raises(ValueError):
        state.claim_publish(day, previous)
    assert state.client.calls == []


def test_missing_or_recreated_cm(state):
    state.read()
    state.client.cm["metadata"]["uid"] = "cm-2"
    with pytest.raises(ValueError, match="identity"):
        state.read()
    state.client._request = lambda *a, **kw: None
    with pytest.raises(ValueError, match="missing"):
        state.read()


def test_namespace_and_pod_identity(monkeypatch):
    api = API()
    api.namespace = "default"
    with pytest.raises(ValueError, match="namespace"):
        module.DailyState(api)
    api.namespace = "apps"
    for uid in ("", "evil/../pod", "x" * 129):
        monkeypatch.setenv("POD_UID", uid)
        with pytest.raises(ValueError, match="POD_UID"):
            module.DailyState(api)


def test_finish_owner_phase_and_daily_rollover(state):
    state.claim_publish(DAY)
    other = module.DailyState(state.client)
    other.owner = "other"
    with pytest.raises(ValueError, match="claim changed"):
        other.finish(DAY, "publish", {})
    with pytest.raises(ValueError):
        state.finish("2026-12-15", "publish", {})
    state.finish(DAY, "publish", {"candidates": 2})
    publication = state.current()
    with pytest.raises(ValueError):
        state.claim_drain("2026-12-15", publication)
    with pytest.raises(ValueError):
        state.claim_drain(DAY, {**publication, "candidates": 1})
    state.claim_drain(DAY, publication)
    state.finish(DAY, "drain", {"coverage_state": "complete", "end_offset": 2, "committed": 2})
    state.claim_publish("2026-12-16", state.current())
    assert json.loads(state.client.cm["data"]["recent.json"])["day"] == DAY


def test_bypass_append_only_durable_redacted_and_capacity(state, monkeypatch):
    draining(state)
    state.save_bypass(DAY, entry())
    before = copy.deepcopy(state.client.cm["data"])
    state.save_bypass(DAY, entry(elapsed_ms=1234, consecutive_db_errors=2))
    assert state.client.cm["data"] == before
    assert len(state.bypasses(DAY)) == 1
    assert state.bypasses("2026-12-13") == {}
    assert inventory()["instances"][0]["machine_id"] not in json.dumps(before)
    with pytest.raises(ValueError, match="append-only"):
        state.save_bypass(DAY, entry(reason="source_transient"))
    monkeypatch.setattr(module, "CAPACITY", sum(len(k) + len(v) for k, v in before.items()))
    other = inventory()["instances"][1]
    with pytest.raises(ValueError, match="capacity.*before ACK"):
        state.save_bypass(DAY, entry(**other))
    assert state.client.cm["data"] == before
    # Overwriting summaries cannot erase retained terminal evidence.
    monkeypatch.setattr(module, "CAPACITY", 700 * 1024)
    state.finish(DAY, "drain", {"end_offset": 2, "committed": 2})
    state.claim_publish("2026-12-15", state.current())
    assert len(state.bypasses(DAY)) == 1


@pytest.mark.parametrize("changes", [
    {"account_id": "other"}, {"day": "2026-12-13"}, {"reason": "free-text-secret"},
    {"attempts": 3}, {"attempts": True}, {"retry": 2}, {"retry": True}, {"phase": "other"},
    {"machine_id": "wrong"},
])
def test_invalid_bypass_no_patch(state, changes):
    draining(state)
    count = len(state.client.calls)
    with pytest.raises(ValueError):
        state.save_bypass(DAY, entry(**changes))
    assert len(state.client.calls) == count


def test_bypass_requires_active_owned_claim(state):
    with pytest.raises(ValueError, match="owned"):
        state.save_bypass(DAY, entry())
    draining(state)
    state.owner = "other"
    with pytest.raises(ValueError, match="owned"):
        state.save_bypass(DAY, entry())


@pytest.mark.parametrize("changes", [
    {"day": "wrong"}, {"identity_sha256": "wrong"}, {"reason": "wrong"},
    {"attempts": 3}, {"retry": 1}, {"phase": "wrong"}, {"unexpected": "raw"},
])
def test_retained_bypass_validation(state, changes):
    draining(state)
    state.save_bypass(DAY, entry())
    key = next(k for k in state.client.cm["data"] if k.startswith("bypass-"))
    raw = json.loads(state.client.cm["data"][key])
    state.client.cm["data"][key] = json.dumps({**raw, **changes})
    with pytest.raises(ValueError, match="retained"):
        state.bypasses(DAY)


def test_real_kubernetes_api_cas_409_and_unknown_patch(monkeypatch, tmp_path):
    """Use actual request/HTTP error handling, no fake replacement for _request."""
    from cost_insight.jobs import retry_failed_warehouse_jobs as kubernetes

    (tmp_path / "token").write_text("projected-token")
    monkeypatch.setattr(kubernetes, "_SERVICE_ACCOUNT", tmp_path)
    monkeypatch.setenv("POD_UID", "pod-real-api")
    api = object.__new__(KubernetesAPI)
    api.namespace, api._base = "apps", "https://offline.invalid"
    server = API()
    seen = []
    conflict, uncertain = True, False

    def open_request(request, timeout):
        nonlocal conflict
        assert timeout == 10 and request.full_url == api._base + module.PATH
        assert request.get_header("Authorization") == "Bearer projected-token"
        method = request.get_method()
        seen.append(method)
        if method == "PATCH":
            assert request.get_header("Content-type") == "application/merge-patch+json"
            payload = json.loads(request.data)
            if conflict:
                conflict = False
                server.cm["metadata"]["resourceVersion"] = "2"
                raise HTTPError(request.full_url, 409, "Conflict", {}, io.BytesIO())
            server._request("PATCH", module.PATH, payload, content_type="application/merge-patch+json")
            if uncertain:
                raise TimeoutError("server applied but response lost")
        return io.BytesIO(json.dumps(server.cm).encode())
    api._opener = type("Opener", (), {"open": staticmethod(open_request)})()
    state = module.DailyState(api)
    state.claim_publish(DAY)
    assert state.current()["status"] == "publishing" and seen.count("PATCH") == 2
    uncertain = True
    with pytest.raises(TimeoutError):
        state.finish(DAY, "publish", {"candidates": 2})
    assert seen.count("PATCH") == 3 and state.current()["status"] == "published"
    with pytest.raises(ValueError, match="state changed"):
        state.claim_publish(DAY)
    assert seen.count("PATCH") == 3
