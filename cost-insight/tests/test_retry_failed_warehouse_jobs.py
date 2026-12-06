"""Public inspector behavior against a fake namespace API and real SQLite state."""
import copy
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, text

from cost_insight.jobs import state_store
from cost_insight.jobs.retry_failed_warehouse_jobs import run_retry_failed_warehouse_jobs

CRON = "cost-insight-sync-aws-warehouse-summary"
CRON_UID = "11111111-1111-4111-8111-111111111111"
PARENT_UID = "22222222-2222-4222-8222-222222222222"
ACCOUNT = "131464424160"
SIBLING = "296171618728"
RUN_ID = "33333333-3333-4333-8333-333333333333"
IMAGE = "ghcr.io/pingcap-qe/ee-apps/cost-insight-jobs@sha256:" + "a" * 64
NOW = datetime(2026, 12, 6, 10, tzinfo=UTC)


def parent():
    return {
        "metadata": {"name": CRON + "-29942350", "uid": PARENT_UID,
            "annotations": {"batch.kubernetes.io/cronjob-scheduled-timestamp": "2026-12-06T15:10:00+08:00"},
            "ownerReferences": [{"kind": "CronJob", "name": CRON, "uid": CRON_UID}]},
        "spec": {"activeDeadlineSeconds": 10800, "template": {
            "metadata": {"labels": {"app.kubernetes.io/name": CRON,
                "batch.kubernetes.io/controller-uid": PARENT_UID, "job-name": CRON + "-29942350"}},
            "spec": {"serviceAccountName": "cost-insight-gcp-billing", "restartPolicy": "Never",
                "containers": [{"name": "sync-aws-warehouse-summary", "image": IMAGE,
                    "command": ["cost-insight"], "args": ["sync-warehouse-billing-summary",
                        "--vendor", "aws", "--account-id", ACCOUNT, "--account-id", SIBLING],
                    "env": [{"name": "COST_INSIGHT_BILLING_BQ_PROJECT", "value": "warehouse-f80fbbe8e8"},
                            {"name": "COST_INSIGHT_BILLING_BQ_LOCATION", "value": "us-west1"}],
                    "resources": {"limits": {"cpu": "2", "memory": "4Gi"}}}]}}},
        "status": {"conditions": [{"type": "Failed", "status": "True",
            "lastTransitionTime": "2026-12-06T07:37:15Z"}]},
    }


def checkpoint():
    return {"accounts": [ACCOUNT], "vendor": "aws", "project": "warehouse-f80fbbe8e8",
        "source_profile": "ordinary", "run_id": RUN_ID, "pod_name": CRON + "-29942350-pod",
        "pod_uid": "44444444-4444-4444-8444-444444444444", "pod_namespace": "apps",
        "windows": [{"account_id": ACCOUNT, "start": "2026-12-01", "end": "2026-12-05"}],
        "completed_account_days": [ACCOUNT + "/2026-12-01", ACCOUNT + "/2026-12-02"],
        "phase": "write"}


class NamespaceAPI:
    namespace = "apps"

    def __init__(self):
        self.cronjob = {"metadata": {"name": CRON, "uid": CRON_UID}, "spec": {"suspend": False}}
        self.jobs = [parent()]
        self.created = []

    def get_cronjob(self, name):
        assert name == CRON
        return copy.deepcopy(self.cronjob)

    def list_jobs(self):
        return copy.deepcopy(self.jobs)

    def get_pod(self, name):
        return {"metadata": {"name": name, "namespace": "apps", "uid": checkpoint()["pod_uid"],
            "ownerReferences": [{"kind": "Job", "uid": PARENT_UID}]}, "status": {"phase": "Failed"}}

    def create_job(self, value):
        if any(j["metadata"]["name"] == value["metadata"]["name"] for j in self.jobs):
            return False  # Kubernetes HTTP 409: no second object.
        self.jobs.append(copy.deepcopy(value))
        self.created.append(copy.deepcopy(value))
        return True


@pytest.fixture
def database():
    engine = create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(text("""CREATE TABLE cost_job_state (job_name TEXT PRIMARY KEY,
            watermark_json TEXT, last_started_at TEXT,last_succeeded_at TEXT,
            last_status TEXT,last_error TEXT,updated_at TEXT)"""))
        state_store.mark_job_succeeded(c, "sync_aws_warehouse_daily", {})
        c.execute(text("UPDATE cost_job_state SET last_status='account_scoped' WHERE job_name='sync_aws_warehouse_daily'"))
        state_store.mark_job_failed(c, "sync_aws_warehouse_daily:aws:" + ACCOUNT,
            checkpoint(), "OperationalError(2013, 'Lost connection to MySQL server during query')")
        state_store.mark_job_succeeded(c, "sync_aws_warehouse_daily:aws:" + SIBLING,
            {**checkpoint(), "accounts": [SIBLING]})
    yield engine
    engine.dispose()


def test_due_failure_creates_one_scoped_recovery_not_fresh_sibling_work(database):
    api = NamespaceAPI()
    outcome = run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert outcome["status"] == "created"
    assert len(api.created) == 1
    child = api.created[0]
    container = child["spec"]["template"]["spec"]["containers"][0]
    assert container["args"] == ["sync-warehouse-billing-summary", "--vendor", "aws",
        "--account-id", ACCOUNT, "--recover-run-id", ACCOUNT + "=" + RUN_ID]
    assert child["spec"]["backoffLimit"] == 0
    assert child["metadata"]["ownerReferences"][0]["uid"] == PARENT_UID
    assert container["image"] == IMAGE
    assert container["resources"] == {"limits": {"cpu": "2", "memory": "4Gi"}}
    assert "job-name" not in child["spec"]["template"]["metadata"]["labels"]
    assert "ttlSecondsAfterFinished" not in child["spec"]


@pytest.mark.parametrize("at,created", [
    (datetime(2026, 12, 6, 9, 37, 14, tzinfo=UTC), False),
    (datetime(2026, 12, 6, 9, 37, 15, tzinfo=UTC), True),
    (datetime(2026, 12, 6, 9, 37, 16, tzinfo=UTC), True),
])
def test_two_hour_boundary_uses_final_failure_not_pod_failure(database, at, created):
    api = NamespaceAPI()
    run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=at)
    assert bool(api.created) is created


@pytest.mark.parametrize("change", ["running", "succeeded", "suspended", "deleted_cron", "new_cron_uid",
    "manual_parent", "active_pods", "deleted_parent", "newer_success", "newer_running"])
def test_noneligible_parents_never_create_recoveries(database, change):
    api = NamespaceAPI()
    if change == "running":
        api.jobs[0]["status"] = {"failed": 2, "active": 1}
    elif change == "succeeded":
        api.jobs[0]["status"] = {"conditions": [{"type": "Complete", "status": "True"}]}
    elif change == "suspended":
        api.cronjob["spec"]["suspend"] = True
    elif change == "deleted_cron":
        api.cronjob["metadata"]["deletionTimestamp"] = "2026-12-06T09:00:00Z"
    elif change == "new_cron_uid":
        api.cronjob["metadata"]["uid"] = "new-cron"
    elif change == "manual_parent":
        api.jobs[0]["metadata"]["annotations"] = {}
    elif change == "active_pods":
        api.jobs[0]["status"]["active"] = 1
    elif change == "deleted_parent":
        api.jobs[0]["metadata"]["deletionTimestamp"] = "2026-12-06T09:00:00Z"
    else:
        new = parent()
        new["metadata"]["name"] += "-new"
        new["metadata"]["annotations"]["batch.kubernetes.io/cronjob-scheduled-timestamp"] = "2026-12-06T09:00:00Z"
        new["status"] = ({"conditions": [{"type": "Complete", "status": "True"}]}
                         if change == "newer_success" else {"active": 1})
        api.jobs.append(new)
    run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert api.created == []


def test_a_newer_deleting_job_does_not_resurrect_an_old_failure(database):
    api = NamespaceAPI()
    newer = parent()
    newer["metadata"]["name"] += "-newer"
    newer["metadata"]["annotations"]["batch.kubernetes.io/cronjob-scheduled-timestamp"] = "2026-12-06T09:00:00Z"
    newer["metadata"]["deletionTimestamp"] = "2026-12-06T09:05:00Z"
    newer["status"] = {"active": 1}
    api.jobs.append(newer)
    run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert api.created == []


@pytest.mark.parametrize("error", [
    "OperationalError(8175, 'Memory limit')", "ValueError('over-budget estimate')",
    "OperationalError(1205, 'Lock wait timeout')", "OperationalError(2013, 'read timeout')",
    "OperationalError(2013, 'timed out')", "ValidationError('2013')", None,
])
def test_permanent_unknown_and_timeout_failures_are_not_replayed(database, error):
    with database.begin() as c:
        state_store.mark_job_failed(c, "sync_aws_warehouse_daily:aws:" + ACCOUNT, checkpoint(), error or "")
        if error is None:
            c.execute(text("UPDATE cost_job_state SET last_error=NULL WHERE job_name=:name"),
                {"name": "sync_aws_warehouse_daily:aws:" + ACCOUNT})
    api = NamespaceAPI()
    outcome = run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert outcome["reason"] == "no_recoverable_disconnect"
    assert api.created == []


@pytest.mark.parametrize("code", [2006, 2013])
def test_wrapped_driver_disconnects_are_eligible(database, code):
    with database.begin() as c:
        state_store.mark_job_failed(c, "sync_aws_warehouse_daily:aws:" + ACCOUNT, checkpoint(),
            f'OperationalError("(pymysql.err.OperationalError) ({code}, \'Lost connection\')")')
    api = NamespaceAPI()
    assert run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)["status"] == "created"


@pytest.mark.parametrize("change", ["succeeded", "running", "old_parent", "namespace", "profile", "project",
    "empty_window", "corrupt_window", "corrupt_completions"])
def test_only_valid_failed_checkpoints_owned_by_this_parent_are_recovered(database, change):
    w = checkpoint()
    if change == "old_parent":
        w["pod_name"] = "old-scheduled-job-pod"
    elif change == "namespace":
        w["pod_namespace"] = "other"
    elif change == "profile":
        w["source_profile"] = "custom"
    elif change == "project":
        w["project"] = "other"
    elif change == "empty_window":
        w["windows"] = []
    elif change == "corrupt_window":
        w["windows"][0]["end"] = "2026-12-15"
    elif change == "corrupt_completions":
        w["completed_account_days"].append(ACCOUNT + "/2026-12-15")
    with database.begin() as c:
        state_store.mark_job_failed(c, "sync_aws_warehouse_daily:aws:" + ACCOUNT, w,
            "OperationalError(2013, 'Lost connection')")
        if change in ("succeeded", "running"):
            c.execute(text("UPDATE cost_job_state SET last_status=:status WHERE job_name=:name"),
                {"status": change, "name": "sync_aws_warehouse_daily:aws:" + ACCOUNT})
    api = NamespaceAPI()
    run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert api.created == []


@pytest.mark.parametrize("state", ["Failed", "Complete", "Running"])
def test_a_recovery_attempt_is_never_repeated_even_if_it_fails(database, state):
    api = NamespaceAPI()
    first = run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    api.jobs[-1]["status"] = ({"active": 1} if state == "Running" else
        {"conditions": [{"type": state, "status": "True"}]})
    second = run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert first["status"] == "created" and second["reason"] == "already_retried"
    assert len(api.created) == 1


@pytest.mark.parametrize("change", ["running", "uid", "job_owner"])
def test_a_live_or_unattributable_pod_is_never_taken_over(database, change):
    api = NamespaceAPI()
    pod = api.get_pod(checkpoint()["pod_name"])
    if change == "running":
        pod["status"]["phase"] = "Running"
    elif change == "uid":
        pod["metadata"]["uid"] = "different-uid"
    else:
        pod["metadata"]["ownerReferences"] = []
    api.get_pod = lambda name: pod
    run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert api.created == []


@pytest.mark.parametrize("field", ["name", "namespace"])
def test_mismatched_pod_identity_is_not_proof_of_termination(database, field):
    api = NamespaceAPI()
    pod = api.get_pod(checkpoint()["pod_name"])
    pod["metadata"][field] = "other"
    api.get_pod = lambda name: pod
    run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert api.created == []


def test_missing_old_pod_does_not_abandon_a_terminal_jobs_checkpoint(database):
    api = NamespaceAPI()
    api.get_pod = lambda name: None
    assert run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)["status"] == "created"


def test_inflight_manual_writer_defers_the_recovery(database):
    api = NamespaceAPI()
    api.jobs.append({"metadata": {"name": "manual-repair", "labels": {"app.kubernetes.io/name": CRON}},
                     "status": {"active": 1}})
    outcome = run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert outcome["reason"] == "writer_active" and api.created == []


def test_kubernetes_create_conflict_means_another_inspector_already_created_it(database):
    api = NamespaceAPI()
    api.create_job = lambda child: False
    outcome = run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert outcome["reason"] == "already_retried" and outcome["status"] == "skipped"


@pytest.mark.parametrize("status", ["running", "failed", "ready", "missing"])
def test_an_unfenced_legacy_worker_blocks_account_recovery(database, status):
    with database.begin() as c:
        if status == "missing":
            c.execute(text("DELETE FROM cost_job_state WHERE job_name='sync_aws_warehouse_daily'"))
        else:
            c.execute(text("UPDATE cost_job_state SET last_status=:status WHERE job_name='sync_aws_warehouse_daily'"),
                {"status": status})
    api = NamespaceAPI()
    result = run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert result["reason"] == "legacy_state_unfenced" and api.created == []


def test_inspector_performs_no_database_writes(database):
    from sqlalchemy import event
    statements = []
    event.listen(database, "before_cursor_execute", lambda c, cur, sql, *rest: statements.append(sql))
    run_retry_failed_warehouse_jobs(database, api=NamespaceAPI(), image=IMAGE, now=NOW)
    assert statements and all(s.lstrip().upper().startswith("SELECT") for s in statements)


@pytest.mark.parametrize("change", ["no_container", "extra_container", "init_container", "shell", "f04", "split", "invalid_account", "extra_flag"])
def test_unrecognized_parent_commands_are_not_cloned(database, change):
    api = NamespaceAPI()
    pod = api.jobs[0]["spec"]["template"]["spec"]
    if change == "no_container":
        pod["containers"] = []
    elif change == "extra_container":
        pod["containers"].append(copy.deepcopy(pod["containers"][0]))
    elif change == "init_container":
        pod["initContainers"] = [copy.deepcopy(pod["containers"][0])]
    elif change == "shell":
        pod["containers"][0]["command"] = ["/bin/sh", "-c"]
    elif change in ("f04", "split", "invalid_account"):
        pod["containers"][0]["args"][4] = {
            "f04": "380838443567", "split": "946646677266", "invalid_account": "not-an-account",
        }[change]
    else:
        pod["containers"][0]["args"].append("--dry-run")
    with pytest.raises(ValueError, match="Unsupported"):
        run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert api.created == []


def test_two_failed_accounts_share_one_scoped_recovery_job(database):
    api = NamespaceAPI()
    other = checkpoint()
    other["accounts"] = [SIBLING]
    other["run_id"] = "55555555-5555-4555-8555-555555555555"
    other["windows"][0]["account_id"] = SIBLING
    other["completed_account_days"] = [s.replace(ACCOUNT, SIBLING) for s in other["completed_account_days"]]
    with database.begin() as c:
        state_store.mark_job_failed(c, "sync_aws_warehouse_daily:aws:" + SIBLING, other,
            "OperationalError(2013, 'Lost connection')")
    api.jobs[0]["spec"]["template"]["spec"]["containers"][0]["args"][4:] = [SIBLING, "--account-id", ACCOUNT]
    result = run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert result["accounts"] == [ACCOUNT, SIBLING] and len(api.created) == 1
    assert api.created[0]["spec"]["template"]["spec"]["containers"][0]["args"] == [
        "sync-warehouse-billing-summary", "--vendor", "aws", "--account-id", ACCOUNT,
        "--recover-run-id", ACCOUNT + "=" + RUN_ID, "--account-id", SIBLING,
        "--recover-run-id", SIBLING + "=" + other["run_id"],
    ]


@pytest.mark.parametrize("value", [None, "", {"name": "COST_INSIGHT_BILLING_BQ_PROJECT", "valueFrom": {"secretKeyRef": {"name": "settings", "key": "project"}}}])
def test_nonexplicit_parent_project_is_a_visible_configuration_error(database, value):
    api = NamespaceAPI()
    container = api.jobs[0]["spec"]["template"]["spec"]["containers"][0]
    container["env"] = ([value] if isinstance(value, dict) else
        [{"name": "COST_INSIGHT_BILLING_BQ_PROJECT", "value": value}])
    with pytest.raises(ValueError, match="explicit billing project"):
        run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert api.created == []


@pytest.mark.parametrize("location", [None, "", {"valueFrom": {"secretKeyRef": {"name": "settings", "key": "location"}}}])
def test_missing_parent_location_does_not_consume_the_recovery_slot(database, location):
    api = NamespaceAPI()
    container = api.jobs[0]["spec"]["template"]["spec"]["containers"][0]
    container["env"] = [e for e in container["env"] if e["name"] != "COST_INSIGHT_BILLING_BQ_LOCATION"]
    if location is not None:
        container["env"].append({"name": "COST_INSIGHT_BILLING_BQ_LOCATION",
            **(location if isinstance(location, dict) else {"value": location})})
    with pytest.raises(ValueError, match="explicit billing location"):
        run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert api.created == []


def test_parent_pod_annotations_are_preserved(database):
    api = NamespaceAPI()
    api.jobs[0]["spec"]["template"]["metadata"]["annotations"] = {"example.com/trace": "enabled"}
    run_retry_failed_warehouse_jobs(database, api=api, image=IMAGE, now=NOW)
    assert api.created[0]["spec"]["template"]["metadata"]["annotations"] == {"example.com/trace": "enabled"}


@pytest.mark.parametrize("image", ["latest", "repo:tag", "repo@sha256:short", IMAGE + "\n"])
def test_mutable_or_invalid_recovery_images_are_rejected(database, image):
    api = NamespaceAPI()
    with pytest.raises(ValueError, match="immutable"):
        run_retry_failed_warehouse_jobs(database, api=api, image=image, now=NOW)
    assert api.created == []
