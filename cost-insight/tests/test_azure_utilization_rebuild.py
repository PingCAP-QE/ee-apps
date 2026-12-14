"""The public coordinator uses only a fake namespace API, never DB/cloud clients."""
import copy
import json
from datetime import UTC, datetime
from itertools import pairwise

import pytest

from cost_insight.jobs.azure_utilization_rebuild import coordinate

ACCOUNT = "aaa5414d-7537-4e24-99bd-a7a841221810"
IMAGE = "ghcr.io/pingcap-qe/ee-apps/cost-insight-jobs@sha256:" + "1" * 64
EPOCH = "a" * 32
METRICS = {"cpu_avg_percent": 0, "cpu_peak_percent": 2,
           "memory_avg_percent": 10, "memory_peak_percent": 20}
SAMPLES = [{"region": "westus3", "resource_class": "azure_vm",
            "machine_id": f"/subscriptions/{ACCOUNT}/resourcegroups/rg/providers/microsoft.compute/virtualmachines/vm{i}",
            **METRICS} for i in range(3)]


def config(**changes):
    return {"run_id": "azure-20261101", "namespace": "apps", "start_date": "2026-11-01",
            "end_date": "2026-11-02", "image": IMAGE, "config_map": "azure-import-input",
            "progress_map": "azure-import-progress", "profile_key": "azure-profile.json",
            "canary_task_ids": [str(i) * 64 for i in range(3)],
            "expected_canary_values": copy.deepcopy(SAMPLES), **changes}


class Clock:
    def __init__(self):
        self.value = 0
        self.sleeps = []

    def monotonic(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds
        self.sleeps.append(seconds)

    def now(self):
        return datetime.fromtimestamp(1793491200 + self.value, UTC)


class API:
    namespace = "apps"
    auto_approve = True
    approve_after = 1
    approval_value = None

    def __init__(self):
        self.jobs = {}
        self.created = []
        self.pods = {}
        self.polls = {}
        self.patches = []
        self.events = []
        self.approval_reads = 0
        self.maps = {
            "azure-import-input": {"immutable": True, "metadata": {"resourceVersion": "1"},
                                   "data": {"azure-profile.json": "{}"}},
            "azure-import-progress": {"metadata": {"resourceVersion": "1"}, "data": {}},
        }

    def get_configmap(self, name):
        cm = self.maps.get(name)
        if cm is not None and cm.get("data", {}).get("state") == "canary_awaiting_approval":
            self.approval_reads += 1
            if self.auto_approve and self.approval_reads >= self.approve_after and "canary_approval" not in cm["data"]:
                # External operator acts only after observing the completed canary;
                # the SUT must GET the new resourceVersion, never set this field.
                cm["data"]["canary_approval"] = self.approval_value or cm["data"]["config_hash"]
                cm["metadata"]["resourceVersion"] = str(int(cm["metadata"]["resourceVersion"]) + 1)
                self.events.append(("operator_approval", cm["data"]["canary_approval"]))
        return copy.deepcopy(cm)

    def patch_configmap(self, name, body):
        assert "canary_approval" not in body["data"]
        assert body["metadata"]["resourceVersion"] == self.maps[name]["metadata"]["resourceVersion"]
        self.events.append(("patch", body["data"]["state"]))
        self.maps[name]["data"].update(body["data"])
        self.maps[name]["metadata"]["resourceVersion"] = str(int(body["metadata"]["resourceVersion"]) + 1)
        self.patches.append(copy.deepcopy(body["data"]))
        return copy.deepcopy(self.maps[name])

    def list_jobs(self):
        return copy.deepcopy(list(self.jobs.values()))

    def create_job(self, manifest):
        name = manifest["metadata"]["name"]
        assert not any(j["status"].get("active") for j in self.jobs.values()
                       if j["metadata"]["labels"]["phase"] != "coordinator")
        self.events.append(("create", name))
        if name in self.jobs:
            return False
        job = copy.deepcopy(manifest)
        job["metadata"]["uid"] = "job-" + str(len(self.jobs))
        job["status"] = {"active": 1}
        self.jobs[name] = job
        self.created.append(name)
        self.polls[name] = 0
        return True

    def get_job(self, name):
        job = self.jobs.get(name)
        if job is not None and job["status"].get("active"):
            self.polls[name] += 1
            if self.polls[name] >= 2:
                self.finish(name)
        return copy.deepcopy(job)

    def finish(self, name):
        job = self.jobs[name]
        job["status"] = {"succeeded": 1, "conditions": [{"type": "Complete", "status": "True"}]}
        self.pods[name] = [{
            "metadata": {"namespace": "apps", "name": name + "-pod", "uid": "pod-" + name,
                         "labels": {"job-name": name}, "ownerReferences": [{
                             "kind": "Job", "uid": job["metadata"]["uid"], "name": name, "controller": True}]},
            "spec": copy.deepcopy(job["spec"]["template"]["spec"]),
            "status": {"phase": "Succeeded", "containerStatuses": [{
                "name": "azure", "restartCount": 0, "state": {"terminated": {
                    "exitCode": 0, "message": json.dumps(self.receipt(job)),
                }},
            }]},
        }]

    def receipt(self, job):
        labels = job["metadata"]["labels"]
        phase, day = labels["phase"], labels["window-start"]
        base = {"account_id": ACCOUNT, "lease_epoch": EPOCH}
        if phase in ("configure", "freeze"):
            return {**base, "start_date": "2026-11-01", "enabled": phase == "configure",
                    "lease_epoch": EPOCH if phase == "configure" else "b" * 32}
        if phase == "plan":
            return {**base, "usage_date": day, "candidates": 5, "planned": 5, "population_hash": "f" * 64}
        canary = phase == "canary"
        return {**base, "usage_day": day, "mode": "canary" if canary else "day",
                "candidates": 5, "selected_tasks": 3 if canary else 5,
                "checkpoint_counts": {"done": 3, "pending": 2} if canary else {"done": 4, "retry": 1},
                "cpu_measured": 3 if canary else 5, "memory_measured": 3 if canary else 4,
                "memory_supported": 5,
                "missing_tasks": 0 if canary else 1,
                "processing_complete": not canary, "canary_complete": canary,
                **({"stored_samples": copy.deepcopy(SAMPLES)} if canary else {"round_id": 1, "population_hash": "f" * 64})}

    def list_pods(self, job_name):
        self.events.append(("pods", job_name))
        return copy.deepcopy(self.pods.get(job_name, []))


def execute(api=None, cfg=None, clock=None):
    api, clock = api or API(), clock or Clock()
    result = coordinate(cfg or config(), api=api, sleep=clock.sleep, monotonic=clock.monotonic, now=clock.now)
    return result, api, clock


def test_two_day_sequence_freezes_after_processing_and_separates_coverage():
    result, api, clock = execute()
    assert result["state"] == "completed" and result["collector_paused"] is True
    assert result["completed_days"] == 2 and result["percent"] == 100
    assert result["processed_candidates"] == 10
    assert result["cpu_measured"] == 10 and result["memory_measured"] == 8
    assert result["missing_tasks"] == 2
    receipts = [json.loads(p["last_receipt"]) for p in api.patches if p["active_phase"] == "day"
                and p["child_state"] == "completed"]
    assert len(receipts) == 2 and all(r["missing_tasks"] == 1 for r in receipts)
    assert all(r["processing_complete"] is True and r["checkpoint_counts"] == {"done": 4, "retry": 1}
               for r in receipts)
    assert result["cpu_coverage_percent"] == 100 and result["memory_coverage_percent"] == 80
    phases = [api.jobs[n]["metadata"]["labels"]["phase"] for n in api.created]
    assert phases == ["configure", "plan", "canary", "day", "plan", "day", "freeze"]
    assert clock.sleeps and set(clock.sleeps) == {15}
    canary_progress = [p for p in api.patches if p["active_phase"] == "canary"]
    assert canary_progress and all(p["completed_days"] == "0" for p in canary_progress)
    waiting = [p for p in canary_progress if p["state"] == "canary_awaiting_approval"]
    assert waiting and json.loads(waiting[0]["last_receipt"])["stored_samples"] == SAMPLES
    approval_event = next(i for i, e in enumerate(api.events) if e[0] == "operator_approval")
    first_day_event = next(i for i, e in enumerate(api.events)
                           if e[0] == "create" and api.jobs[e[1]]["metadata"]["labels"]["phase"] == "day")
    assert approval_event < first_day_event
    assert api.maps["azure-import-progress"]["data"]["canary_approval"] == result["config_hash"]
    assert all(int(p["percent"]) == int(p["completed_days"]) * 100 // 2 for p in api.patches)


def test_three_days_keep_source_scope_and_one_day_children_with_hardened_fixed_credentials():
    result, api, _ = execute(cfg=config(end_date="2026-11-03"))
    assert result["completed_days"] == 3 and result["processed_candidates"] == 15
    for job in api.jobs.values():
        spec, meta = job["spec"], job["metadata"]
        pod = spec["template"]["spec"]
        container = pod["containers"][0]
        phase = meta["labels"]["phase"]
        worker = phase in ("canary", "day")
        assert len(meta["name"]) <= 63 and not meta.get("ownerReferences")
        assert spec["backoffLimit"] == 0 and spec["parallelism"] == spec["completions"] == 1
        assert spec["podReplacementPolicy"] == "Failed"
        assert pod["nodeSelector"] == {"cloud.google.com/compute-class": "ee-application", "kubernetes.io/arch": "amd64"}
        args = container["args"]
        if phase == "configure":
            assert "--expected-epoch" not in args
        else:
            assert args[args.index("--expected-epoch") + 1] == EPOCH
        if phase == "plan":
            assert "--require-source-dates" in args
        assert spec["activeDeadlineSeconds"] == {"canary": 2700, "day": 7200}.get(phase, 1200)
        assert spec["ttlSecondsAfterFinished"] == 604800
        assert meta["labels"]["window-start"] == meta["labels"]["window-end"]
        assert meta["labels"]["run-start"] == "2026-11-01" and meta["labels"]["run-end"] == "2026-11-03"
        assert container["image"] == IMAGE and container["command"] == ["cost-insight"]
        assert container["envFrom"] == [{"secretRef": {"name": "ci-dashboard-eq-prd-insight-db"}}]
        assert pod["serviceAccountName"] == ("cost-insight-azure-reader" if worker else "cost-insight-gcp-billing")
        assert pod["automountServiceAccountToken"] is False and pod["restartPolicy"] == "Never"
        assert pod["securityContext"]["runAsUser"] == pod["securityContext"]["fsGroup"] == 1000
        assert container["securityContext"]["readOnlyRootFilesystem"] is True
        env = {e["name"]: e["value"] for e in container["env"]}
        assert env["COST_INSIGHT_TERMINATION_LOG"] == "/dev/termination-log"
        assert not any("IMPERSONAT" in k or "CLIENT_SECRET" in k for k in env)
        profile = next(v for v in pod["volumes"] if v["name"] == "profile")["configMap"]
        assert profile["defaultMode"] == 288 and profile["name"] == "azure-import-input"
        if worker:
            assert env["AZURE_TENANT_ID"] == "6c865c34-8ff8-4792-bbca-8c9d15efb29d"
            assert env["AZURE_CLIENT_ID"] == "e4e1fcbd-41de-4002-a3d8-7dcd7b5024bb"
            token = next(v for v in pod["volumes"] if v["name"] == "azure-identity-token")["projected"]
            assert token["defaultMode"] == 288
            assert token["sources"][0]["serviceAccountToken"]["audience"] == "api://AzureADTokenExchange"
        else:
            assert env["COST_INSIGHT_BILLING_BQ_PROJECT"] == "warehouse-f80fbbe8e8"
            assert env["COST_INSIGHT_BILLING_BQ_LOCATION"] == "us-west1"
            assert "AZURE_CLIENT_ID" not in env


@pytest.mark.parametrize("changes", [
    {"image": IMAGE.split("@")[0] + ":latest"},
    {"image": IMAGE.replace("cost-insight-jobs", "other")},
    {"namespace": "default"}, {"start_date": "2026-11-03"},
    {"end_date": "2027-02-01"}, {"profile_key": "other.json"},
    {"canary_task_ids": ["1" * 64] * 3}, {"canary_task_ids": ["x"]},
    {"expected_canary_values": [{**SAMPLES[0], "memory_peak_percent": None}]},
    {"config_map": "../secrets"}, {"progress_map": "azure-import-input"},
    {"run_id": "run;command"}, {"command": ["sh"]},
])
def test_invalid_configuration_refuses_all_api_writes(changes):
    api = API()
    with pytest.raises((ValueError, TypeError)):
        execute(api, config(**changes))
    assert not api.created and not api.patches


class DamagedReceipt(API):
    def __init__(self, phase, damage):
        super().__init__()
        self.phase, self.damage = phase, damage

    def receipt(self, job):
        value = super().receipt(job)
        if job["metadata"]["labels"]["phase"] == self.phase:
            self.damage(value)
        return value


@pytest.mark.parametrize("damage", [
    lambda r: r.update(canary_complete=False),
    lambda r: r.update(processing_complete=True),
    lambda r: r.update(selected_tasks=2),
    lambda r: r.update(stored_samples=r["stored_samples"][:2]),
    lambda r: r["stored_samples"][0].update(memory_avg_percent=None),
    lambda r: r["stored_samples"][0].update(cpu_peak_percent=2.000000002),
    lambda r: r["stored_samples"].__setitem__(1, r["stored_samples"][0]),
    lambda r: r.update(lease_epoch="c" * 32),
])
def test_canary_must_match_complete_independent_values_before_any_day_is_counted(damage):
    api = DamagedReceipt("canary", damage)
    with pytest.raises(ValueError):
        execute(api)
    assert [j["metadata"]["labels"]["phase"] for j in api.jobs.values()] == ["configure", "plan", "canary"]
    assert api.patches[-1]["state"] == "failed" and api.patches[-1]["percent"] == "0"
    assert api.patches[-1]["completed_days"] == "0"


@pytest.mark.parametrize("phase,damage", [
    ("configure", lambda r: r.update(enabled=False)),
    ("configure", lambda r: r.update(account_id="Prod")),
    ("plan", lambda r: r.update(usage_date="2026-11-02")),
    ("plan", lambda r: r.update(planned=6)),
    ("day", lambda r: r.update(candidates=4)),
    ("day", lambda r: r.update(processing_complete=False)),
    ("day", lambda r: r.update(selected_tasks=3)),
    ("day", lambda r: r.update(lease_epoch="c" * 32)),
    ("day", lambda r: r.update(checkpoint_counts={"pending": 1, "done": 4})),
    ("day", lambda r: r.update(checkpoint_counts={"retry": 1, "done": 3})),
    ("day", lambda r: r.update(missing_tasks=0)),
    ("day", lambda r: r.update(cpu_measured=True)),
    ("freeze", lambda r: r.update(enabled=True)),
    ("freeze", lambda r: r.update(lease_epoch=EPOCH)),
])
def test_invalid_receipt_stops_without_the_next_phase(phase, damage):
    api = DamagedReceipt(phase, damage)
    with pytest.raises(ValueError):
        execute(api)
    phases = [j["metadata"]["labels"]["phase"] for j in api.jobs.values()]
    assert phases[-1] == phase
    assert api.patches[-1]["state"] == "failed"
    assert api.patches[-1]["completed_days"] == ("2" if phase == "freeze" else "0")


@pytest.mark.parametrize("damage", [
    lambda p: p["metadata"]["ownerReferences"][0].update(uid="different-job-uid"),
    lambda p: p["metadata"].update(namespace="other"),
    lambda p: p["metadata"]["labels"].update({"job-name": "other"}),
    lambda p: p["status"]["containerStatuses"][0]["state"]["terminated"].update(exitCode=2),
    lambda p: p["status"]["containerStatuses"][0]["state"]["terminated"].update(message="{}"),
    lambda p: p["status"]["containerStatuses"][0]["state"]["terminated"].update(message="x" * 4001),
    lambda p: p["status"]["containerStatuses"][0].update(restartCount=1),
    lambda p: p["spec"]["containers"][0].update(image=IMAGE.replace("1", "2")),
    lambda p: p["spec"]["containers"][0]["securityContext"].update(privileged=True),
    lambda p: p["spec"]["securityContext"].update(runAsUser=0),
    lambda p: p["spec"].update(shareProcessNamespace=True),
])
def test_successful_job_cannot_hide_wrong_pod_or_termination_receipt(damage):
    class CorruptPod(API):
        def finish(self, name):
            super().finish(name)
            damage(self.pods[name][0])
    api = CorruptPod()
    with pytest.raises(ValueError):
        execute(api)
    assert len(api.created) == 1 and api.patches[-1]["state"] == "failed"


def test_two_pods_are_not_treated_as_one_successful_writer():
    class ExtraPod(API):
        def finish(self, name):
            super().finish(name)
            self.pods[name].append(copy.deepcopy(self.pods[name][0]))
    api = ExtraPod()
    with pytest.raises(ValueError, match="exactly one"):
        execute(api)
    assert len(api.created) == 1


def test_failed_child_is_never_retried_or_followed_even_after_parent_restart():
    class Failed(API):
        def finish(self, name):
            if self.jobs[name]["metadata"]["labels"]["phase"] == "day":
                self.jobs[name]["status"] = {"failed": 1, "conditions": [{"type": "Failed", "status": "True"}]}
            else:
                super().finish(name)
    api = Failed()
    with pytest.raises(RuntimeError, match="Child failed"):
        execute(api)
    created = list(api.created)
    with pytest.raises(RuntimeError, match="Child failed"):
        execute(api)
    assert api.created == created and len(created) == 4
    assert api.patches[-1]["completed_days"] == "0"


def test_successful_restart_reconciles_receipts_without_double_counting_or_creating():
    result, api, _ = execute()
    created = list(api.created)
    again, _, _ = execute(api)
    assert api.created == created
    for key in ("completed_days", "processed_candidates", "cpu_measured", "memory_measured", "percent"):
        assert again[key] == result[key]


def test_uncertain_post_stops_immediately_but_explicit_restart_adopts_existing_active_child():
    class UncertainPost(API):
        once = True
        def create_job(self, manifest):
            created = super().create_job(manifest)
            if manifest["metadata"]["labels"]["phase"] == "canary" and self.once:
                self.once = False
                raise TimeoutError("POST reply lost after persistence")
            return created
    api = UncertainPost()
    with pytest.raises(TimeoutError):
        execute(api)
    assert len(api.created) == 3 and api.patches[-1]["child_state"] == "starting"
    assert api.patches[-1]["attempted_phases"] == "3"
    result, _, _ = execute(api)
    assert result["state"] == "completed" and len(api.created) == 7
    assert len(set(api.created)) == 7


def test_uncertain_patch_is_not_repeated_even_to_publish_failure_then_restart_reconciles():
    class UncertainPatch(API):
        once = True
        attempts = 0
        def patch_configmap(self, name, body):
            self.attempts += 1
            result = super().patch_configmap(name, body)
            if body["data"]["completed_days"] == "1" and self.once:
                self.once = False
                raise TimeoutError("PATCH reply lost after persistence")
            return result
    api = UncertainPatch()
    with pytest.raises(TimeoutError):
        execute(api)
    assert len(api.created) == 4
    assert api.attempts == len(api.patches)
    assert api.patches[-1]["state"] == "running"  # No blind failure PATCH after uncertainty.
    result, _, _ = execute(api)
    assert result["completed_days"] == 2 and len(api.created) == 7


@pytest.mark.parametrize("wrong", [False, True])
def test_post409_requires_get_and_exact_existing_template_validation(wrong):
    class Conflict(API):
        def create_job(self, manifest):
            super().create_job(manifest)
            if wrong:
                self.jobs[manifest["metadata"]["name"]]["spec"]["template"]["spec"]["serviceAccountName"] = "other"
            return False
    api = Conflict()
    if wrong:
        with pytest.raises(ValueError, match="template mismatch"):
            execute(api)
        assert len(api.created) == 1
    else:
        result, _, _ = execute(api)
        assert result["state"] == "completed" and len(api.created) == 7


@pytest.mark.parametrize("damage", ["duplicate", "unknown", "hole", "multiple_active", "image", "epoch"])
def test_restart_rejects_duplicate_holes_unexpected_children_and_changed_scope(damage):
    _, api, _ = execute()
    created = list(api.created)
    if damage == "duplicate":
        original = api.list_jobs
        api.list_jobs = lambda: [*original(), original()[0]]
    elif damage == "unknown":
        job = copy.deepcopy(next(iter(api.jobs.values())))
        job["metadata"]["name"] = "unexpected-child"
        api.jobs["unexpected-child"] = job
    elif damage == "hole":
        del api.jobs[api.created[1]]
    elif damage == "multiple_active":
        for name in api.created[3:5]:
            api.jobs[name]["status"] = {"active": 1}
    elif damage == "image":
        api.jobs[api.created[1]]["spec"]["template"]["spec"]["containers"][0]["image"] = IMAGE.replace("1", "2")
    else:
        pod = api.pods[api.created[1]][0]
        term = pod["status"]["containerStatuses"][0]["state"]["terminated"]
        value = json.loads(term["message"])
        term["message"] = json.dumps({**value, "lease_epoch": "c" * 32})
    with pytest.raises(ValueError):
        execute(api)
    assert api.created == created


def test_run_config_and_input_profile_hash_are_bound_to_precreated_progress_map():
    _, api, _ = execute()
    before = len(api.patches)
    with pytest.raises(ValueError, match="different run/configuration"):
        execute(api, config(end_date="2026-11-03"))
    assert len(api.patches) == before
    api.maps["azure-import-input"]["data"]["azure-profile.json"] = '{"changed":true}'
    with pytest.raises(ValueError, match="different run/configuration"):
        execute(api)
    assert len(api.patches) == before


def test_mutable_input_or_missing_progress_map_refuse_children():
    for field in ("input", "progress"):
        api = API()
        if field == "input":
            api.maps["azure-import-input"]["immutable"] = False
        else:
            del api.maps["azure-import-progress"]
        with pytest.raises(ValueError):
            execute(api)
        assert not api.created and not api.patches


def test_active_child_heartbeat_is_durable_within_300_seconds():
    class Slow(API):
        def get_job(self, name):
            if self.jobs[name]["status"].get("active"):
                self.polls[name] += 1
                if self.polls[name] >= 20:
                    self.finish(name)
            return copy.deepcopy(self.jobs[name])
    _, api, _ = execute(Slow())
    stamps = [datetime.fromisoformat(p["updated_at"]) for p in api.patches]
    assert max((b - a).total_seconds() for a, b in pairwise(stamps)) <= 135
    assert any(p["child_state"] == "active" for p in api.patches)


@pytest.mark.parametrize("damage", [
    lambda p: p["containers"][0]["securityContext"].update(privileged=True),
    lambda p: p.update(hostNetwork=True),
    lambda p: p.update(shareProcessNamespace=True),
    lambda p: p.update(serviceAccount="different"),
    lambda p: p["containers"][0].update(lifecycle={"postStart": {"exec": {"command": ["sh"]}}}),
    lambda p: p["volumes"][0]["configMap"].update(optional=True),
])
def test_restart_cannot_adopt_a_job_with_injected_execution_fields_even_with_original_hash(damage):
    _, api, _ = execute()
    created = list(api.created)
    damage(api.jobs[api.created[0]]["spec"]["template"]["spec"])
    damage(api.pods[api.created[0]][0]["spec"])
    with pytest.raises(ValueError):
        execute(api)
    assert api.created == created


def test_parent_48_hour_budget_prevents_any_later_child_even_after_current_success():
    clock = Clock()
    def deadline_sleep(seconds):
        clock.sleep(seconds)
        clock.value += 49 * 3600
    api = API()
    with pytest.raises(TimeoutError):
        coordinate(config(), api=api, sleep=deadline_sleep, monotonic=clock.monotonic, now=clock.now)
    assert len(api.created) == 1


def test_namespace_transport_uses_merge_patch_pod_selector_and_rotated_tokens(monkeypatch, tmp_path, capsys):
    from io import BytesIO
    from unittest.mock import Mock
    from urllib.parse import parse_qs, urlsplit

    from cost_insight.jobs import retry_failed_warehouse_jobs as retry
    from cost_insight.jobs.azure_utilization_rebuild import KubernetesAPI

    (tmp_path / "namespace").write_text("apps")
    (tmp_path / "token").write_text("test-token")
    (tmp_path / "ca.crt").write_text("test-ca")
    monkeypatch.setattr(retry, "_SERVICE_ACCOUNT", tmp_path)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setattr(retry.ssl, "create_default_context", Mock())
    opener = Mock()
    monkeypatch.setattr(retry, "build_opener", Mock(return_value=opener))
    api = KubernetesAPI()
    opener.open.return_value = BytesIO(b'{"metadata":{"resourceVersion":"2"},"data":{}}')
    api.patch_configmap("progress", {"metadata": {"resourceVersion": "1"}, "data": {"state": "running"}})
    request = opener.open.call_args.args[0]
    assert request.get_method() == "PATCH"
    assert request.get_header("Content-type") == "application/merge-patch+json"
    assert json.loads(request.data)["metadata"]["resourceVersion"] == "1"
    opener.open.return_value = BytesIO(b'{"items":[]}')
    assert api.list_pods("child") == []
    url = urlsplit(opener.open.call_args.args[0].full_url)
    assert url.path == "/api/v1/namespaces/apps/pods"
    assert parse_qs(url.query)["labelSelector"] == ["job-name=child"]
    opener.open.return_value = BytesIO(b'{"kind":"Job"}')
    api.create_job({"kind": "Job"})
    assert opener.open.call_args.args[0].get_header("Content-type") == "application/json"
    assert opener.open.call_args.args[0].get_header("Authorization") == "Bearer test-token"
    (tmp_path / "token").write_text("rotated-token")
    opener.open.return_value = BytesIO(b'{"kind":"Job"}')
    api.get_job("child")
    assert opener.open.call_args.args[0].get_header("Authorization") == "Bearer rotated-token"
    for invalid in ("", "one two", "one\ntwo"):
        (tmp_path / "token").write_text(invalid)
        before = opener.open.call_count
        with pytest.raises(ValueError, match="Invalid service account token"):
            api.get_job("child")
        assert opener.open.call_count == before
    output = capsys.readouterr()
    assert "test-token" not in output.out + output.err and "rotated-token" not in output.out + output.err


def test_api_defaulted_jobs_are_adopted_without_loosening_execution_fields():
    class Defaults(API):
        def create_job(self, manifest):
            result = super().create_job(manifest)
            job = self.jobs[manifest["metadata"]["name"]]
            job["spec"].update(manualSelector=False, completionMode="NonIndexed")
            pod = job["spec"]["template"]["spec"]
            pod.update(serviceAccount=pod["serviceAccountName"], dnsPolicy="ClusterFirst",
                       schedulerName="default-scheduler", terminationGracePeriodSeconds=30,
                       enableServiceLinks=True)
            pod["containers"][0]["imagePullPolicy"] = "IfNotPresent"
            return result
    result, _, _ = execute(Defaults())
    assert result["state"] == "completed"


def test_legitimate_entirely_missing_second_day_completes_processing_not_measurement():
    class Missing(API):
        def receipt(self, job):
            value = super().receipt(job)
            if job["metadata"]["labels"]["phase"] == "day" and value["usage_day"] == "2026-11-02":
                value.update(checkpoint_counts={"retry": 5}, cpu_measured=0, memory_measured=0,
                             missing_tasks=5, measurement_complete=False)
            return value
    result, api, _ = execute(Missing())
    assert result["completed_days"] == 2 and result["percent"] == 100
    assert result["cpu_coverage_percent"] == 50 and result["memory_coverage_percent"] == 40
    assert api.patches[-1]["state"] == "completed"


def test_conflicting_measurement_complete_flag_cannot_be_accepted_as_consistent_receipt():
    api = DamagedReceipt("day", lambda r: r.update(measurement_complete=True))
    with pytest.raises(ValueError):
        execute(api)
    assert len(api.created) == 4 and api.patches[-1]["completed_days"] == "0"


def test_finite_child_wait_stops_without_restarting_or_advancing():
    class Stuck(API):
        def get_job(self, name):
            return copy.deepcopy(self.jobs[name])
    api, clock = Stuck(), Clock()
    with pytest.raises(TimeoutError):
        execute(api, clock=clock)
    assert len(api.created) == 1 and 1200 < clock.value <= 1350
    assert api.patches[-1]["state"] == "failed"


def test_progress_cas_conflict_stops_without_another_patch_or_create():
    class Conflict(API):
        attempts = 0
        def patch_configmap(self, name, body):
            self.attempts += 1
            raise ValueError("resourceVersion conflict")
    api = Conflict()
    with pytest.raises(ValueError, match="resourceVersion conflict"):
        execute(api)
    assert api.attempts == 1 and not api.created


@pytest.mark.parametrize("credentialed", [False, True])
def test_api_only_parent_job_is_not_mistaken_for_an_unexpected_child(credentialed):
    api = API()
    api.jobs["azure-parent"] = {
        "metadata": {"name": "azure-parent", "labels": {"run-id": "azure-20261101", "phase": "coordinator"}},
        "spec": {"backoffLimit": 0, "activeDeadlineSeconds": 172800, "template": {"spec": {
            "serviceAccountName": "azure-rebuild-coordinator", "containers": [{
                "image": IMAGE, "command": ["cost-insight"],
                "args": ["rebuild-azure-utilization", "--run-config", "/run/config/rebuild.json"],
            }],
        }}}, "status": {"active": 1},
    }
    if credentialed:
        api.jobs["azure-parent"]["spec"]["template"]["spec"]["containers"][0]["envFrom"] = [
            {"secretRef": {"name": "ci-dashboard-eq-prd-insight-db"}},
        ]
        with pytest.raises(ValueError, match="API-only"):
            execute(api)
        assert not api.created
    else:
        result, _, _ = execute(api)
        assert result["state"] == "completed" and len(api.created) == 7


def test_missing_durable_proof_never_erases_high_water_or_allows_replay_on_second_restart():
    _, api, _ = execute()
    created = list(api.created)
    api.jobs.clear()
    api.pods.clear()
    for _ in range(2):
        with pytest.raises(ValueError, match="Durable child proof is missing"):
            execute(api)
        assert api.created == created
        assert api.patches[-1]["state"] == "failed"
        assert api.patches[-1]["completed_days"] == "2"
        assert api.patches[-1]["completed_phases"] == "7"


def approval_deadline_clock(api):
    clock = Clock()
    def bounded_sleep(seconds):
        Clock.sleep(clock, seconds)
        if api.maps["azure-import-progress"]["data"].get("state") == "canary_awaiting_approval":
            clock.value += 48 * 3600
    clock.sleep = bounded_sleep
    return clock


def test_without_operator_approval_no_full_day_is_created_and_restart_does_not_rerun_canary():
    api = API()
    api.auto_approve = False
    for _ in range(2):
        with pytest.raises(TimeoutError, match="approval"):
            execute(api, clock=approval_deadline_clock(api))
        assert len(api.created) == 3
        assert [j["metadata"]["labels"]["phase"] for j in api.jobs.values()] == ["configure", "plan", "canary"]
        assert api.patches[-1]["completed_days"] == "0" and api.patches[-1]["percent"] == "0"
        assert json.loads(api.patches[-1]["last_receipt"])["stored_samples"] == SAMPLES
    api.auto_approve = True
    result, _, _ = execute(api)
    assert result["state"] == "completed" and len(api.created) == 7


@pytest.mark.parametrize("wrong_hash", ["f" * 64, "true", ""])
def test_stale_or_truthy_approval_is_not_a_matching_scope_hash(wrong_hash):
    class WrongApproval(API):
        def get_configmap(self, name):
            result = super().get_configmap(name)
            if result is not None and result.get("data", {}).get("state") == "canary_awaiting_approval":
                result["data"]["canary_approval"] = wrong_hash
                self.maps[name]["data"]["canary_approval"] = wrong_hash
            return result
    api = WrongApproval()
    with pytest.raises(TimeoutError, match="approval"):
        execute(api, clock=approval_deadline_clock(api))
    assert len(api.created) == 3


def test_waiting_for_approval_heartbeats_and_never_claims_day_progress():
    api = API()
    api.approve_after = 25
    result, _, _ = execute(api)
    waiting = [p for p in api.patches if p["state"] == "canary_awaiting_approval"]
    assert len(waiting) >= 3 and all(p["completed_days"] == p["percent"] == "0" for p in waiting)
    stamps = [datetime.fromisoformat(p["updated_at"]) for p in waiting]
    assert max((b - a).total_seconds() for a, b in pairwise(stamps)) <= 120
    assert all(json.loads(p["last_receipt"])["stored_samples"] == SAMPLES for p in waiting)
    assert all(p["active_phase"] == "canary" and p["child_state"] == "completed" for p in waiting)
    assert result["state"] == "completed"


@pytest.mark.parametrize("active_child", [False, True])
def test_existing_later_child_without_matching_approval_is_rejected_not_retroactively_approved(active_child):
    _, api, _ = execute()
    del api.maps["azure-import-progress"]["data"]["canary_approval"]
    if active_child:
        first_day = next(j for j in api.jobs.values() if j["metadata"]["labels"]["phase"] == "day")
        first_day["status"] = {"active": 1}
    before, patches = list(api.created), len(api.patches)
    with pytest.raises(ValueError, match="post-canary.*approval"):
        execute(api)
    assert api.created == before
    assert api.patches[-1]["state"] == "failed" and len(api.patches) == patches + 1
    assert api.maps["azure-import-progress"]["data"].get("canary_approval") is None


@pytest.mark.parametrize("damage", [
    lambda cm: cm["data"].update(run_id="other-run"),
    lambda cm: cm["data"].update(config_hash="f" * 64),
    lambda cm: cm["metadata"].update(resourceVersion=""),
    lambda cm: cm["data"].update(canary_approval=False),
    lambda cm: cm["data"].update(completed_days="1"),
])
def test_waiting_progress_get_refuses_changed_scope_or_corrupt_state_without_overwriting_it(damage):
    class CorruptRead(API):
        auto_approve = False
        def get_configmap(self, name):
            result = super().get_configmap(name)
            if result is not None and result.get("data", {}).get("state") == "canary_awaiting_approval":
                damage(result)
            return result
    api = CorruptRead()
    with pytest.raises(ValueError, match="approval progress"):
        execute(api)
    assert len(api.created) == 3 and api.patches[-1]["state"] == "canary_awaiting_approval"


def test_unknown_approval_get_stops_without_creating_or_rewriting_progress():
    class UnknownRead(API):
        auto_approve = False
        def get_configmap(self, name):
            result = super().get_configmap(name)
            if result is not None and result.get("data", {}).get("state") == "canary_awaiting_approval":
                raise OSError("approval GET outcome unknown")
            return result
    api = UnknownRead()
    with pytest.raises(OSError):
        execute(api)
    assert len(api.created) == 3 and api.patches[-1]["state"] == "canary_awaiting_approval"


def test_raw_joblist_items_without_type_envelope_restore_via_typed_get():
    _, api, _ = execute()
    created = list(api.created)
    original = api.list_jobs
    def raw_list():
        items = original()
        for job in items:
            job.pop("kind", None)
            job.pop("apiVersion", None)
        return items
    api.list_jobs = raw_list
    result, _, _ = execute(api)
    assert result["state"] == "completed" and api.created == created


def test_list_and_get_uid_disagreement_refuses_replacement_proof():
    _, api, _ = execute()
    original = api.list_jobs
    def stale_list():
        items = original()
        items[0]["metadata"]["uid"] = "old-deleted-uid"
        return items
    api.list_jobs = stale_list
    with pytest.raises(ValueError, match="UID"):
        execute(api)
    assert len(api.created) == 7


@pytest.mark.parametrize("status,terminal", [
    ({}, False), ({"succeeded": 1}, False),
    ({"conditions": [{"type": "FailureTarget", "status": "True"}]}, False),
    ({"conditions": [{"type": "Complete", "status": "True"}], "active": 1}, False),
    ({"conditions": [{"type": "Failed", "status": "True"}], "terminating": 1}, False),
    ({"conditions": [{"type": "Complete", "status": "True"}], "succeeded": 1}, True),
    ({"conditions": [{"type": "Failed", "status": "True"}], "failed": 1}, True),
])
def test_other_run_source_writer_requires_positive_terminal_proof(status, terminal):
    api = API()
    api.jobs["foreign"] = {"metadata": {"name": "foreign", "labels": {
        "run-id": "other", "source": "azure-" + ACCOUNT, "phase": "day",
    }}, "status": status}
    if terminal:
        assert execute(api)[0]["state"] == "completed"
    else:
        with pytest.raises(ValueError, match="Another Azure source writer"):
            execute(api)
        assert not api.created


@pytest.mark.parametrize("field,value", [
    ("podFailurePolicy", {"rules": [{"action": "Ignore", "onExitCodes": {"operator": "In", "values": [1]}}]}),
    ("managedBy", "external/controller"), ("successPolicy", {"rules": []}),
    ("backoffLimitPerIndex", 1), ("podReplacementPolicy", "TerminatingOrFailed"),
])
def test_unexpected_job_retry_or_execution_policy_is_not_adopted(field, value):
    _, api, _ = execute()
    api.jobs[api.created[0]]["spec"][field] = value
    with pytest.raises(ValueError):
        execute(api)
    assert len(api.created) == 7


def test_actual_pod_observed_gke_scheduling_defaults_and_same_digest_mirror_are_valid():
    class Scheduled(API):
        def finish(self, name):
            super().finish(name)
            pod = self.pods[name][0]["spec"]
            pod.update(nodeName="gke-prow-node-123", schedulerName="gke.io/optimize-utilization-scheduler",
                       priority=0, preemptionPolicy="PreemptLowerPriority", tolerations=[
                           {"effect": "NoExecute", "key": "node.kubernetes.io/not-ready", "operator": "Exists", "tolerationSeconds": 300},
                           {"effect": "NoExecute", "key": "node.kubernetes.io/unreachable", "operator": "Exists", "tolerationSeconds": 300},
                           {"effect": "NoSchedule", "key": "cloud.google.com/compute-class", "operator": "Equal", "value": "ee-application"},
                       ])
            pod["containers"][0]["image"] = IMAGE.replace("ghcr.io/", "us-docker.pkg.dev/pingcap-testing-account/ghcr-remote/")
    assert execute(Scheduled())[0]["state"] == "completed"


def test_lost_get_after_last_writer_then_lost_job_proof_never_reposts_across_restarts():
    class LostGet(API):
        once = True
        def get_job(self, name):
            job = self.jobs.get(name)
            if job is not None and job["metadata"]["labels"]["phase"] == "day" and self.once:
                self.once = False
                self.finish(name)
                raise OSError("GET reply lost after successful DB-writing child")
            return super().get_job(name)
    api = LostGet()
    with pytest.raises(OSError):
        execute(api)
    writer = api.created[-1]
    assert api.jobs[writer]["metadata"]["labels"]["phase"] == "day"
    assert api.patches[-1]["completed_phases"] == "3" and api.patches[-1]["attempted_phases"] == "4"
    assert api.patches[-1]["child_state"] == "starting"
    del api.jobs[writer]
    del api.pods[writer]
    before = list(api.created)
    for _ in range(2):
        with pytest.raises(ValueError, match="create intent.*missing"):
            execute(api)
        assert api.created == before and api.patches[-1]["attempted_phases"] == "4"


def test_prefilled_matching_approval_without_durable_hold_is_rejected_before_any_writer():
    result, _, _ = execute()
    api = API()
    api.maps["azure-import-progress"]["data"] = {
        "run_id": config()["run_id"], "config_hash": result["config_hash"],
        "canary_approval": result["config_hash"],
    }
    with pytest.raises(ValueError, match="Premature.*approval"):
        execute(api)
    assert not api.created and not api.patches


def test_early_configure_approval_then_cas_conflict_still_cannot_release_on_restart():
    class EarlyOperator(API):
        once = True
        def get_job(self, name):
            result = super().get_job(name)
            if result is not None and result["metadata"]["labels"]["phase"] == "configure" and self.once:
                self.once = False
                cm = self.maps["azure-import-progress"]
                cm["data"]["canary_approval"] = cm["data"]["config_hash"]
                cm["metadata"]["resourceVersion"] = str(int(cm["metadata"]["resourceVersion"]) + 1)
            return result
        def patch_configmap(self, name, body):
            if body["metadata"]["resourceVersion"] != self.maps[name]["metadata"]["resourceVersion"]:
                raise ValueError("resourceVersion conflict")
            return super().patch_configmap(name, body)
    api = EarlyOperator()
    with pytest.raises(ValueError, match="resourceVersion conflict"):
        execute(api)
    for _ in range(2):
        with pytest.raises(ValueError, match="Premature.*approval"):
            execute(api)
        assert len(api.created) == 1
        assert api.maps["azure-import-progress"]["data"]["canary_approval"]


def test_approval_after_durable_hold_survives_unknown_read_and_restart():
    class ApprovedThenLostRead(API):
        once = True
        def get_configmap(self, name):
            result = super().get_configmap(name)
            if result is not None and result.get("data", {}).get("state") == "canary_awaiting_approval" and self.once:
                self.once = False
                raise OSError("GET reply lost after legitimate external approval")
            return result
    api = ApprovedThenLostRead()
    with pytest.raises(OSError):
        execute(api)
    data = api.maps["azure-import-progress"]["data"]
    assert data["canary_hold_rv"] and data["canary_hold_uid"] == api.jobs[api.created[-1]]["metadata"]["uid"]
    assert len(api.created) == 3 and data["canary_approval"] == data["config_hash"]
    assert execute(api)[0]["state"] == "completed" and len(api.created) == 7


def test_resumed_children_pin_configure_receipt_epoch_not_mutable_progress_epoch():
    class InterruptedConfigure(API):
        once = True
        def receipt(self, job):
            value = super().receipt(job)
            if job["metadata"]["labels"]["phase"] != "freeze":
                value["lease_epoch"] = "d" * 32
            return value
        def patch_configmap(self, name, body):
            result = super().patch_configmap(name, body)
            if body["data"]["completed_phases"] == "1" and self.once:
                self.once = False
                raise TimeoutError("configure progress ACK lost")
            return result
    api = InterruptedConfigure()
    with pytest.raises(TimeoutError):
        execute(api)
    api.maps["azure-import-progress"]["data"]["lease_epoch"] = "e" * 32
    assert execute(api)[0]["state"] == "completed"
    for job in api.jobs.values():
        args = job["spec"]["template"]["spec"]["containers"][0]["args"]
        if job["metadata"]["labels"]["phase"] != "configure":
            assert args[args.index("--expected-epoch") + 1] == "d" * 32


def test_lost_create_intent_field_cannot_be_reset_from_starting_child_metadata():
    class Unknown(API):
        def create_job(self, manifest):
            raise TimeoutError("POST unknown")
    api = Unknown()
    with pytest.raises(TimeoutError):
        execute(api)
    del api.maps["azure-import-progress"]["data"]["attempted_phases"]
    for _ in range(2):
        with pytest.raises(ValueError, match="intent"):
            execute(api)
    assert not api.created


@pytest.mark.parametrize("adopt_active", [False, True])
def test_polling_pins_observed_uid_and_never_accepts_same_name_replacement(adopt_active):
    class Replaced(API):
        stop_after_create = adopt_active
        day_gets = 0
        mismatch_counts = None
        def create_job(self, manifest):
            result = super().create_job(manifest)
            if manifest["metadata"]["labels"]["phase"] == "day" and self.stop_after_create:
                self.stop_after_create = False
                raise TimeoutError("POST ACK lost; explicit restart will adopt the active child")
            return result
        def get_job(self, name):
            job = self.jobs.get(name)
            if job is not None and job["metadata"]["labels"]["phase"] == "day" and self.day_gets < 2:
                self.day_gets += 1
                if self.day_gets == 2:
                    job["metadata"]["uid"] = "same-name-replacement-uid"
                    self.finish(name)
                    self.mismatch_counts = (len(self.created), len(self.patches))
                return copy.deepcopy(job)
            return super().get_job(name)
    api = Replaced()
    if adopt_active:
        with pytest.raises(TimeoutError):
            execute(api)
    with pytest.raises(ValueError, match="UID"):
        execute(api)
    assert api.mismatch_counts == (len(api.created), len(api.patches))
    assert len(api.created) == 4 and api.patches[-1]["completed_days"] == "0"
    assert api.patches[-1]["state"] == "running"


@pytest.mark.parametrize("read", ["jobs", "pods"])
@pytest.mark.parametrize("invalid_result", [False, True])
def test_unknown_namespace_list_on_completed_restart_preserves_frozen_progress_without_writes(read, invalid_result):
    _, api, _ = execute()
    before_cm = copy.deepcopy(api.maps["azure-import-progress"])
    before_created, before_patches = list(api.created), len(api.patches)
    def unknown(*args):
        if invalid_result:
            return
        raise TimeoutError("namespace LIST outcome unknown")
    if read == "jobs":
        api.list_jobs = unknown
    else:
        api.list_pods = unknown
    with pytest.raises(ValueError if invalid_result else TimeoutError):
        execute(api)
    assert api.created == before_created and len(api.patches) == before_patches
    assert api.maps["azure-import-progress"] == before_cm
    assert before_cm["data"]["state"] == "completed" and before_cm["data"]["collector_paused"] == "true"


def test_post_outcome_unknown_before_job_visibility_is_not_blindly_replayed():
    class Unknown(API):
        attempts = 0
        def create_job(self, manifest):
            self.attempts += 1
            raise TimeoutError("unknown create outcome")
    api = Unknown()
    with pytest.raises(TimeoutError):
        execute(api)
    assert api.attempts == 1 and not api.created
    assert api.patches[-1]["state"] == "running" and api.patches[-1]["child_state"] == "starting"
    assert api.patches[-1]["attempted_phases"] == "1"
    for _ in range(2):
        with pytest.raises(ValueError, match="create intent.*missing"):
            execute(api)
        assert api.attempts == 1 and api.patches[-1]["attempted_phases"] == "1"
