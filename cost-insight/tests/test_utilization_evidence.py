"""Offline regressions for refreshing canary evidence without repinning tasks."""

import json
from copy import deepcopy
from datetime import UTC, timedelta

import pytest
from sqlalchemy import create_engine, select, text

from cost_insight.utilization import policy, runner, store, tencent
from cost_insight.utilization.contracts import contract_semantics
from cost_insight.utilization.schema import contexts, metadata, tasks
from test_utilization_collection import EXAMPLE, START, api_call, reader, repin, target

# Align both windows without crossing Beijing midnight or excluding the stub's sample.
WINDOW_START = START.replace(tzinfo=None, minute=START.minute // 10 * 10)
WINDOW_END = WINDOW_START + timedelta(minutes=10)
NOW = WINDOW_END + timedelta(minutes=10)
START_DATE = policy.usage_date(NOW) - timedelta(days=1)


def _offline_call(service, action, region, params):
    response = api_call(service, action, region, params)
    # The existing stubs include a closing sample, which must match the aligned window.
    end = WINDOW_END.replace(tzinfo=UTC).timestamp()
    if action == "GetMonitorData":
        response["DataPoints"][0]["Timestamps"][-1] = end
    elif action == "DescribeStatisticData":
        for metric in response["Data"]:
            metric["Points"][0]["Values"][-1]["Timestamp"] = end
    return response


@pytest.fixture
def registry(tmp_path):
    raw = json.loads(EXAMPLE.read_text())
    raw["pod_collection_enabled"] = True
    raw["measurement"].update(
        verified_horizon_seconds=7 * 86400,
        timestamp_alignment_verified=True,
        horizon_verified_at="2020-01-01T00:00:00+00:00",
        evidence_reference="offline-original",
        source_scales={kind: {"cpu": 1, "memory": 1} for kind in ("cvm", "tke_native", "pod")},
    )
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(raw))
    profile = tencent.load_profile(str(path))
    engine = create_engine(f"sqlite:///{tmp_path}/evidence.db")
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE cost_job_state (job_name VARCHAR(255) PRIMARY KEY,watermark_json JSON,"
            "last_status TEXT,updated_at DATETIME)"
        ))
    store.configure(engine, profile, start_date=START_DATE, enabled=True, now=WINDOW_START)
    store.maintain(engine, now=NOW)
    yield engine, profile
    engine.dispose()


def test_contract_semantics_excludes_only_metric_entry_provenance():
    behavior = {
        "verified_horizon_seconds": 86400,
        "safety_margin_seconds": 3600,
        "timestamp_alignment_verified": True,
        "contract": {
            "metric": "CpuUsage",
            "unit": "%",
            "source_scale": 1,
            "timestamp_alignment": "bucket_start",
            "values_avg_verified": True,
            "source_scope_hash": "scope",
        },
    }
    raw = {"cvm": {"cpu": {**behavior, "horizon_verified_at": "date", "evidence_reference": "link"}}}
    original = deepcopy(raw)
    assert contract_semantics(raw) == {"cvm": {"cpu": behavior}}
    assert raw == original


@pytest.mark.parametrize(("field", "new_value"), [
    ("evidence_reference", "offline-refreshed"),
    ("horizon_verified_at", "2021-01-01T00:00:00+00:00"),
])
def test_enabled_evidence_refresh_keeps_registered_tasks_and_old_reader(registry, field, new_value):
    engine, old = registry
    before = store.load_state(engine)
    old_reader = reader(old, call=_offline_call)  # Use the real reader's contract check.
    machine_window = (target(), WINDOW_START, WINDOW_END)
    assert store.enqueue_windows(engine, [machine_window], now=NOW)["planned"] == 1
    with engine.begin() as connection:
        pod = target("pod")
        connection.execute(contexts.insert().values(
            **{key: value for key, value in pod.items() if key in contexts.c},
            context_key="offline-pod", account_id=old["account_id"], labels_json={},
            cpu_request_cores=2, memory_request_bytes=4,
            observed_from=WINDOW_START, observed_until=WINDOW_END, planned_until=WINDOW_START,
            closed_at=WINDOW_END, expires_at=NOW + timedelta(days=1),
        ))
    assert store.plan_contexts(engine, now=NOW)["planned"] == 1
    with engine.connect() as connection:
        old_tasks = connection.execute(select(tasks).order_by(tasks.c.kind)).mappings().all()
    assert [task["kind"] for task in old_tasks] == ["machine", "pod"]
    assert [task["payload_json"]["contract_version"] for task in old_tasks] == [
        old["contract_version"], old["pod_contract_version"],
    ]

    refresh = deepcopy(old)
    for metrics in refresh["contracts"].values():
        for entry in metrics.values():
            entry[field] = new_value
    repin(refresh)
    for key in ("contract_version", "pod_contract_version"):
        assert refresh[key] == old[key]
    store.configure(engine, refresh, start_date=START_DATE, enabled=True, now=NOW)
    state = store.load_state(engine)
    assert state["contracts"] == refresh["contracts"]
    for key in ("contract_version", "pod_contract_version", "pod_start_at", "pod_stop_at", "scope"):
        assert state[key] == before[key]

    assert store.enqueue_windows(engine, [machine_window], now=NOW)["planned"] == 0
    assert store.plan_contexts(engine, now=NOW)["planned"] == 0
    with engine.connect() as connection:
        assert connection.execute(select(tasks).order_by(tasks.c.kind)).mappings().all() == old_tasks
    assert runner.work_batch(
        engine, old, [task["id"] for task in old_tasks], now=NOW, reader=old_reader,
    ) == ["done", "done"]


@pytest.mark.parametrize(("source", "change", "version_key", "error"), [
    ("cvm", "horizon", "contract_version", "incompatible machine registry"),
    ("pod", "scale", "pod_contract_version", "stop and drain Pod collection"),
])
def test_enabled_registry_rejects_behavior_changes(registry, source, change, version_key, error):
    engine, old = registry
    changed = deepcopy(old)
    entry = changed["contracts"][source]["memory"]
    if change == "horizon":
        entry["verified_horizon_seconds"] += 86400
    else:
        entry["contract"]["source_scale"] *= 2
    repin(changed)
    assert changed[version_key] != old[version_key]
    other_key = "pod_contract_version" if version_key == "contract_version" else "contract_version"
    assert changed[other_key] == old[other_key]
    before = store.load_state(engine)
    with pytest.raises(ValueError, match=error):
        store.configure(engine, changed, start_date=START_DATE, enabled=True, now=NOW)
    with pytest.raises(ValueError, match="configure the exact V3"):
        runner.dispatch(engine, changed, None, now=NOW, dry_run=True)
    assert store.load_state(engine) == before


@pytest.mark.parametrize(("source", "field", "invalid", "error"), [
    ("cvm", "evidence_reference", " ", "canary evidence"),
    ("pod", "horizon_verified_at", "2021-01-01T00:00:00", "verification time"),
])
def test_invalid_evidence_is_rejected_before_registry_write(registry, source, field, invalid, error):
    engine, old = registry
    refresh = deepcopy(old)
    refresh["contracts"][source]["cpu"][field] = invalid
    repin(refresh)
    before = store.load_state(engine)
    with pytest.raises(ValueError, match=error):
        store.configure(engine, refresh, start_date=START_DATE, enabled=True, now=NOW)
    assert store.load_state(engine) == before


@pytest.mark.parametrize("key", ["contract_version", "pod_contract_version"])
def test_old_contract_pin_is_rejected_even_when_semantics_match(registry, key):
    engine, profile = registry
    state = store.load_state(engine)
    state[key] = "old-full-contract-hash"
    with engine.begin() as connection:
        store._save(connection, state)
    with pytest.raises(ValueError, match="configure the exact V3"):
        runner._ready(engine, profile, NOW)


def test_pod_stop_can_refresh_machine_evidence_without_replacing_draining_pod(registry):
    engine, old = registry
    stopped = deepcopy(old)
    stopped["pod_collection_enabled"] = False
    stopped["contracts"]["cvm"]["cpu"]["evidence_reference"] = "offline-machine-refresh"
    stopped["contracts"]["pod"]["cpu"]["evidence_reference"] = "not-admitted-for-draining"
    stopped["contracts"]["pod"]["memory"]["contract"]["source_scale"] *= 2
    repin(stopped)
    state = store.configure(engine, stopped, start_date=START_DATE, enabled=True, now=NOW)
    assert state["contracts"]["cvm"] == stopped["contracts"]["cvm"]
    assert state["contracts"]["pod"] == old["contracts"]["pod"]
    assert state["pod_contract_version"] == old["pod_contract_version"]
    assert policy.utc_naive(state["pod_stop_at"]) == NOW
