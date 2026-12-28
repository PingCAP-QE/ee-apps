from __future__ import annotations

import copy
import json
from datetime import datetime, timezone

import httpx
import pytest

from ci_dashboard.api.queries import data_sync_execution as query

NOW = datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc)  # Noon in Shanghai.


def cronjob(name="ci-dashboard-sync-builds", args=None, command=None, label=None,
            schedule="5 * * * *", module="ci-dashboard", **spec):
    container = {"args": ["sync-builds"] if args is None else args}
    if command is not None:
        container["command"] = command
    return {
        "metadata": {"name": name, "namespace": "apps", "uid": "uid-" + name,
                     "labels": {query.PART_OF: module}},
        "spec": {"schedule": schedule, "timeZone": "Asia/Shanghai", "suspend": False,
                 "jobTemplate": {"spec": {"template": {
                     "metadata": {"labels": {query.APP_NAME: label or name}},
                     "spec": {"containers": [container]},
                 }}}, **spec},
    }


def job(cron, *, scheduled="2026-12-28T03:05:00Z", manual=False, status="success",
        name="build-1", uid=None, started="2026-12-28T03:05:01Z"):
    annotations = {query.SCHEDULED_AT: scheduled} if scheduled else {}
    if manual:
        annotations["cronjob.kubernetes.io/instantiate"] = "manual"
    state = {"startTime": started}
    if status in ("success", "failed"):
        state["conditions"] = [{"type": "Complete" if status == "success" else "Failed",
                                "status": "True", "reason": "CompletionsReached"
                                if status == "success" else "DeadlineExceeded",
                                "lastTransitionTime": "2026-12-28T03:06:00Z"}]
    elif status == "running":
        state["active"] = 1
    return {
        "metadata": {"name": name, "namespace": "apps", "uid": uid or "uid-" + name,
                     "creationTimestamp": started, "annotations": annotations,
                     "labels": {query.APP_NAME: cron["spec"]["jobTemplate"]["spec"]
                                ["template"]["metadata"]["labels"][query.APP_NAME]},
                     "ownerReferences": [{"apiVersion": "batch/v1", "kind": "CronJob",
                                          "controller": True, "name": cron["metadata"]["name"],
                                          "uid": cron["metadata"]["uid"]}]},
        "spec": copy.deepcopy(cron["spec"]["jobTemplate"]["spec"]),
        "status": state,
    }


def row(rows, key="ci/builds"):
    return next(item for item in rows if item["key"] == key)


def first_step(cron, jobs, **kwargs):
    rows, _ = query._execution_rows([cron], jobs, NOW, **kwargs)
    return row(rows)["steps"][0]


@pytest.fixture
def all_cronjobs():
    # Sanitized offline transcription of ee-ops@088493f3, not generated from BINDINGS.
    result = []
    for vendor, account, suffix in [
        ("gcp", "qa-kernel-test", "qa-kernel-test"),
        ("gcp", "gcp-qa-dbaas-dev", "gcp-qa-dbaas-dev"),
        ("gcp", "gcp-qa-system-testing-dev", "gcp-qa-system-testing-dev"),
        ("gcp", "qa-infra-dev", "qa-infra-dev"),
        ("gcp", "pingcap-testing-account", "pingcap-testing-account"),
        ("aws", "676546228356", "aws-676546228356"),
        ("aws", "296171618728", "aws-296171618728-sync"),
        ("aws", "131464424160", "aws-131464424160"),
        ("aws", "986330900858", "aws-986330900858"),
        ("aws", "380838443567", "aws-f04"),
        ("azure", "aaa5414d-7537-4e24-99bd-a7a841221810", "azure-dev"),
    ]:
        result.append(cronjob(
            "cost-insight-l4-" + suffix,
            ["sync-public-billing-daily", "--vendor", vendor, "--account-id", account,
             "--enable-pub-billing"], ["cost-insight"], "cost-insight-public-billing-daily",
            module="cost-insight"))
    for vendor, account, command, args in [
        ("alibaba", "5028760335873601", "sync-alibaba-billing-summary",
         ["sync-alibaba-public-daily", "--account-id", "5028760335873601", "--enable-pub-billing"]),
        ("aws", "946646677266", "sync-aws-billing-summary",
         ["sync-aws-billing-summary", "--account-id", "946646677266", "--daily-attribution"]),
        ("tencent", "100050658403", "sync-tencent-billing-summary",
         ["sync-tencent-billing-summary", "--daily-attribution"]),
    ]:
        cron = cronjob("cost-insight-" + command, args, ["cost-insight"], module="cost-insight")
        if vendor == "tencent":
            cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"] = [
                {"name": "COST_INSIGHT_TENCENT_ACCOUNT_ID", "value": account}]
        result.append(cron)
    for phase in ("aws-plan", "aws-work", "tencent"):
        suffix = "tencent-machine-daily" if phase == "tencent" else phase.replace(
            "aws-", "aws-ec2-daily-")
        cron = cronjob("cost-insight-" + suffix, [phase],
                       ["python", "-u", "/run/code/machine-daily.py"], module="cost-insight",
                       suspend=phase != "tencent")
        if phase == "tencent":
            cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["volumes"] = [
                {"name": "profile", "configMap": {
                    "name": "tencent-machine-utilization-daily-profile-2f7dgfht26"}}]
        result.append(cron)
    for phase in ("publish", "drain"):
        cron = cronjob("cost-insight-azure-utilization-daily-" + phase,
                       ["azure-utilization-daily", "--phase", phase, "--profile",
                        "/run/config/azure-profile.json"], ["cost-insight"], module="cost-insight")
        cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["volumes"] = [
            {"name": "config", "configMap": {"name": "azure-dev-utilization-daily-profile"}}]
        result.append(cron)
    for command, cron in [("sync-builds", "5 * * * *"),
                          ("refresh-build-derived", "20,50 * * * *"),
                          ("sync-pr-events", "15 * * * *"),
                          ("sync-flaky-issues", "0 */4 * * *"),
                          ("archive-error-logs", "5,25,45 * * * *"),
                          ("analyze-errors", "15,35,55 * * * *")]:
        args = [command, "--limit", "100"] if command in (
            "archive-error-logs", "analyze-errors") else [command]
        result.append(cronjob("ci-dashboard-" + command, args, schedule=cron))
    result.append(cronjob("roster-sync", ["sync-roster"], schedule="0 3 * * *", module="roster"))
    return result


def test_all_26_bindings_and_23_business_objects(all_cronjobs):
    rows, partial = query._execution_rows(all_cronjobs, [], NOW)
    assert len(all_cronjobs) == sum(len(item["steps"]) for item in rows) == 26
    assert len(rows) == len({item["key"] for item in rows}) == 23
    assert not partial
    assert row(rows, query.EXCLUDED_KEY) == {
        "key": query.EXCLUDED_KEY, "status": "excluded", "steps": []}
    assert row(rows, "utilization/aws/946646677266")["status"] == "paused"
    assert row(rows, "cost/aws/380838443567")["steps"][0]["name"] == "cost-insight-l4-aws-f04"


def test_all_26_job_snapshots_match_their_own_business_templates(all_cronjobs):
    runs = [job(cron, name=f"job-{index}") for index, cron in enumerate(all_cronjobs)]
    rows, partial = query._execution_rows(all_cronjobs, runs, NOW)
    assert not partial
    assert sum(len(step["runs"]) for item in rows for step in item["steps"]) == 26


def test_manual_success_cannot_mask_scheduled_failure():
    cron = cronjob()
    scheduled = job(cron, status="failed")
    manual = job(cron, manual=True, started="2026-12-28T03:30:00Z", name="manual-1")
    step = first_step(cron, [scheduled, manual])
    assert step["status"] == "failed"
    assert [r["source"] for r in step["runs"]] == ["manual", "scheduled"]
    assert step["runs"][0]["scheduledAt"] is None


@pytest.mark.parametrize("scheduled", ["2026-12-28T02:05:00Z", None, "bad", "2026-12-28T04:05:00Z",
                                       "2026-12-28T03:05:00"])
def test_old_missing_invalid_future_or_naive_schedule_cannot_be_current_success(scheduled):
    cron = cronjob()
    step = first_step(cron, [job(cron, scheduled=scheduled)])
    assert step["status"] == "unknown"
    assert step["nextAt"] == "2026-12-28T04:05:00Z"


def test_active_manual_is_independent_of_scheduled_failure():
    cron = cronjob()
    step = first_step(cron, [job(cron, status="failed"),
                             job(cron, manual=True, status="running", name="manual-1")])
    assert step["status"] == "failed" and step["active"]


@pytest.mark.parametrize("status, expected", [("success", "success"), ("failed", "failed"),
                                                ("running", "running"), ("pending", "unknown")])
def test_terminal_conditions_only(status, expected):
    cron = cronjob()
    run = job(cron, status=status)
    run["status"]["failed"] = 3  # Pod retry count is not a failed Job.
    assert first_step(cron, [run])["status"] == expected


@pytest.mark.parametrize("mutation", ["uid", "kind", "name", "controller", "apiVersion",
                                       "namespace", "orphan"])
def test_strict_owner_join(mutation):
    cron = cronjob()
    run = job(cron)
    if mutation == "namespace":
        run["metadata"]["namespace"] = "other"
    elif mutation == "orphan":
        run["metadata"]["ownerReferences"] = []
    else:
        run["metadata"]["ownerReferences"][0][mutation] = False if mutation == "controller" else "wrong"
    assert first_step(cron, [run])["runs"] == []


def test_duplicate_uids_deduplicated_but_duplicate_schedule_is_unknown():
    cron = cronjob()
    run = job(cron)
    assert len(first_step(cron, [run, copy.deepcopy(run)])["runs"]) == 1
    assert first_step(cron, [run, job(cron, name="build-2")])["status"] == "unknown"


def test_history_is_bounded_and_sorts_scheduled_by_schedule_not_start():
    cron = cronjob()
    runs = [job(cron, name=f"build-{hour}", scheduled=f"2026-12-27T{hour:02d}:05:00Z",
                started="2026-12-28T03:55:00Z") for hour in range(20)]
    step = first_step(cron, list(reversed(runs)))
    assert len(step["runs"]) == 14
    assert [r["name"] for r in step["runs"]] == [f"build-{hour}" for hour in range(19, 5, -1)]


def test_failed_end_time_reason_allowlist_and_no_sensitive_fields():
    cron = cronjob()
    run = job(cron, status="failed")
    run["status"]["conditions"][0].update(reason="secret-value", message="raw secret")
    run["spec"]["template"]["spec"]["unexposed"] = "not public"
    result = first_step(cron, [run])["runs"][0]
    assert result["finishedAt"] == "2026-12-28T03:06:00Z"
    assert result["reason"] is None
    assert "secret" not in json.dumps(result)
    run["status"]["conditions"][0]["lastTransitionTime"] = "2026-12-27T00:00:00Z"
    assert first_step(cron, [run])["runs"][0]["finishedAt"] is None


def test_conflicting_cronjob_uids_cannot_share_a_run(all_cronjobs):
    first, second = all_cronjobs[:2]
    second["metadata"]["uid"] = first["metadata"]["uid"]
    rows, partial = query._execution_rows(all_cronjobs, [job(first)], NOW)
    assert partial
    for key in ("cost/gcp/qa-kernel-test", "cost/gcp/gcp-qa-dbaas-dev"):
        assert row(rows, key)["steps"][0]["runs"] == []


@pytest.mark.parametrize("change", ["missing-spec", "missing-template", "missing-containers",
                                    "command", "args", "account", "vendor", "pod-label"])
def test_historical_job_template_changes_cannot_inherit_current_identity(all_cronjobs, change):
    cron = all_cronjobs[0]
    stale = job(cron, name="old-job", scheduled="2026-12-27T03:05:00Z")
    container = stale["spec"]["template"]["spec"]["containers"][0]
    if change == "missing-spec":
        del stale["spec"]
    elif change == "missing-template":
        del stale["spec"]["template"]
    elif change == "missing-containers":
        del stale["spec"]["template"]["spec"]["containers"]
    elif change == "command":
        container["command"] = ["different-program"]
    elif change == "args":
        container["args"] = ["different-task"]
    elif change in ("account", "vendor"):
        flag = "--account-id" if change == "account" else "--vendor"
        container["args"][container["args"].index(flag) + 1] = "different-scope"
    else:
        stale["spec"]["template"]["metadata"]["labels"][query.APP_NAME] = "different-app"
    current = job(cron, name="current-job")
    rows, partial = query._execution_rows(all_cronjobs, [stale, current], NOW)
    step = row(rows, "cost/gcp/qa-kernel-test")["steps"][0]
    assert partial and step["status"] == "unknown"
    assert [run["name"] for run in step["runs"]] == ["current-job"]
    # The remaining valid run must not be tainted by mutation of the old snapshot.
    assert step["runs"][0]["status"] == "success"


@pytest.mark.parametrize("name, field", [
    ("cost-insight-sync-tencent-billing-summary", "account-env"),
    ("cost-insight-tencent-machine-daily", "profile"),
    ("cost-insight-azure-utilization-daily-publish", "profile"),
])
def test_job_own_account_env_and_profiles_are_required(all_cronjobs, name, field):
    cron = next(item for item in all_cronjobs if item["metadata"]["name"] == name)
    run = job(cron, status="running")
    pod = run["spec"]["template"]["spec"]
    if field == "account-env":
        pod["containers"][0]["env"][0]["value"] = "different-account"
    else:
        pod["volumes"][0]["configMap"]["name"] = "different-account-profile"
    rows, partial = query._execution_rows(all_cronjobs, [run], NOW)
    key = next(binding.key for binding in query.BINDINGS if binding.name == name)
    step = next(step for step in row(rows, key)["steps"] if step["name"] == name)
    assert partial and step["status"] == "unknown"
    assert not step["runs"] and not step["active"]


def test_job_template_accepts_kubernetes_generated_fields(all_cronjobs):
    cron = all_cronjobs[0]
    run = job(cron)
    run["metadata"]["labels"].update({"batch.kubernetes.io/job-name": "build-1"})
    run["spec"].update(selector={"matchLabels": {"batch.kubernetes.io/controller-uid": "job-uid"}},
                       backoffLimit=4, completionMode="NonIndexed")
    pod = run["spec"]["template"]
    pod["metadata"].update(creationTimestamp=None)
    pod["metadata"]["labels"].update({"batch.kubernetes.io/controller-uid": "job-uid"})
    pod["spec"].update(dnsPolicy="ClusterFirst", schedulerName="default-scheduler",
                        securityContext={}, restartPolicy="Never")
    pod["spec"]["containers"][0].update(
        image="registry.example/jobs:previous-release", terminationMessagePath="/dev/termination-log",
        terminationMessagePolicy="File", imagePullPolicy="IfNotPresent")
    rows, partial = query._execution_rows(all_cronjobs, [run], NOW)
    step = row(rows, "cost/gcp/qa-kernel-test")["steps"][0]
    assert not partial and step["status"] == "success"
    assert len(step["runs"]) == 1


def test_mismatched_job_label_invalidates_current_step():
    cron = cronjob()
    invalid = job(cron, name="build-2")
    invalid["metadata"]["labels"] = {}
    rows, partial = query._execution_rows([cron], [job(cron), invalid], NOW)
    assert partial and row(rows)["steps"][0]["status"] == "unknown"


@pytest.mark.parametrize("statuses, expected", [
    (["success", "success"], "success"), (["running", "success"], "running"),
    (["failed", "running"], "failed"), (["paused", "success"], "unknown"),
    (["paused", "paused"], "paused"), (["unknown", "success"], "unknown"),
])
def test_multistep_status_is_not_an_end_to_end_run(statuses, expected):
    assert query._row_status([{"status": value} for value in statuses]) == expected


def test_missing_steps_do_not_create_composite_success():
    cron = cronjob()
    rows, partial = query._execution_rows([cron], [job(cron)], NOW)
    assert partial and row(rows)["status"] == "unknown"
    assert [step["status"] for step in row(rows)["steps"]] == ["success", "unknown"]


def test_incomplete_listing_cannot_claim_healthy_or_failed_current_result():
    cron = cronjob()
    assert first_step(cron, [job(cron)], complete=False)["status"] == "unknown"
    paused = cronjob(suspend=True)
    step = first_step(paused, [], complete=False)
    assert step["status"] == "paused" and step["nextAt"] is None


@pytest.mark.parametrize("mutation", ["account", "vendor", "command", "namespace", "label",
                                       "duplicate", "extra-container"])
def test_shared_public_template_never_copies_success_to_wrong_account(all_cronjobs, mutation):
    cron = all_cronjobs[0]
    run = job(cron)
    if mutation in ("account", "vendor"):
        args = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["args"]
        args[args.index("--account-id" if mutation == "account" else "--vendor") + 1] = "other"
    elif mutation == "command":
        cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["command"] = ["sh"]
    elif mutation == "namespace":
        cron["metadata"]["namespace"] = "other"
    elif mutation == "label":
        cron["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"][query.APP_NAME] = "other"
    elif mutation == "extra-container":
        cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"].append({})
    else:
        all_cronjobs.append(copy.deepcopy(cron))
    rows, partial = query._execution_rows(all_cronjobs, [run], NOW)
    step = row(rows, "cost/gcp/qa-kernel-test")["steps"][0]
    assert partial and step["status"] == "unknown" and step["runs"] == []


@pytest.mark.parametrize("suffix", ["-short", "-2f7dgfht260", "-2f7dgfht2_", "-other"])
def test_generated_profile_requires_the_exact_prefix_and_ten_character_hash(all_cronjobs, suffix):
    cron = next(item for item in all_cronjobs if item["metadata"]["name"]
                == "cost-insight-tencent-machine-daily")
    pod = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    pod["volumes"][0]["configMap"]["name"] = "tencent-machine-utilization-daily-profile" + suffix
    binding = next(item for item in query.BINDINGS if item.name == cron["metadata"]["name"])
    assert not query._matches(cron, binding)


def test_tencent_account_env_and_profile_are_required(all_cronjobs):
    for cron in all_cronjobs:
        if cron["metadata"]["name"] == "cost-insight-sync-tencent-billing-summary":
            cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] = "other"
        if cron["metadata"]["name"] == "cost-insight-azure-utilization-daily-publish":
            cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["volumes"] = []
    rows, partial = query._execution_rows(all_cronjobs, [], NOW)
    assert partial
    assert row(rows, "cost/tencent/100050658403")["steps"][0]["cron"] == ""
    assert row(rows, "utilization/azure/aaa5414d-7537-4e24-99bd-a7a841221810")["steps"][0]["cron"] == ""


@pytest.mark.parametrize("cron, zone, previous, following", [
    ("5 * * * *", "Asia/Shanghai", "2026-12-28T03:05:00Z", "2026-12-28T04:05:00Z"),
    ("20,50 * * * *", "Asia/Shanghai", "2026-12-28T03:50:00Z", "2026-12-28T04:20:00Z"),
    ("0 */4 * * *", "Asia/Shanghai", "2026-12-28T04:00:00Z", "2026-12-28T08:00:00Z"),
    ("*/20 * * * *", "UTC", "2026-12-28T04:00:00Z", "2026-12-28T04:20:00Z"),
    ("0 3 * * *", "Asia/Shanghai", "2026-12-27T19:00:00Z", "2026-12-28T19:00:00Z"),
    ("10 22 * * 1", "Asia/Shanghai", "2026-12-21T14:10:00Z", "2026-12-28T14:10:00Z"),
    ("10 22 * * 0,7", "Asia/Shanghai", "2026-12-27T14:10:00Z", "2027-01-03T14:10:00Z"),
    ("0 1-4 * * *", "UTC", None, None),
    ("0 3 1 * *", "UTC", None, None),
    ("0 3 * * MON", "UTC", None, None),
    ("60 * * * *", "UTC", None, None),
    ("*/0 * * * *", "UTC", None, None),
    ("0 3 * * *", "", None, None),
    ("0 3 * * *", "not/a-zone", None, None),
])
def test_observed_cron_grammar_and_explicit_timezone(cron, zone, previous, following):
    before, after = query._schedule_slots(cron, zone, NOW)
    assert (query._iso(before), query._iso(after)) == (previous, following)


def test_dst_nonexistent_minute_is_not_a_schedule():
    now = datetime(2026, 3, 8, 8, tzinfo=timezone.utc)
    previous, following = query._schedule_slots("30 2 * * *", "America/New_York", now)
    assert query._iso(previous) == "2026-03-07T07:30:00Z"
    assert query._iso(following) == "2026-03-09T06:30:00Z"


@pytest.fixture
def in_cluster(monkeypatch, tmp_path):
    (tmp_path / "token").write_text("rotating-token")
    (tmp_path / "namespace").write_text("apps")
    monkeypatch.setattr(query, "SERVICE_ACCOUNT", tmp_path)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setattr(query.ssl, "create_default_context", lambda **kwargs: True)
    return tmp_path


def install_client(monkeypatch, handler):
    real_client = httpx.Client
    clients = []

    def factory(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        clients.append(kwargs)
        return real_client(**kwargs, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(query.httpx, "Client", factory)
    return clients


def test_production_reader_only_uses_bounded_namespaced_lists(monkeypatch, in_cluster, all_cronjobs):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer rotating-token"
        assert request.url.params["limit"] == "100"
        assert request.url.path.startswith("/apis/batch/v1/namespaces/apps/")
        if request.url.path.endswith("cronjobs"):
            assert request.url.params["labelSelector"] == (
                "app.kubernetes.io/part-of in (ci-dashboard,cost-insight,roster)")
            return httpx.Response(200, json={"items": all_cronjobs, "metadata": {}})
        selector = request.url.params["labelSelector"]
        assert selector.startswith("app.kubernetes.io/name in (")
        assert "cost-insight-public-billing-daily" in selector
        assert "unmatched" not in selector and "freshness" not in selector
        return httpx.Response(200, json={"items": [], "metadata": {}})

    clients = install_client(monkeypatch, handler)
    rows, partial = query.get_execution()
    assert len(rows) == 23 and not partial and len(requests) == 2
    assert clients[0]["base_url"] == "https://10.0.0.1:443"
    assert "rotating-token" not in json.dumps(rows)


@pytest.mark.parametrize("resource", ["jobs", "cronjobs"])
def test_pagination_caps_and_continuation(monkeypatch, in_cluster, resource):
    requests = []

    def handler(request):
        requests.append(request)
        page = len(requests)
        if page > 1:
            assert request.url.params["continue"] == f"page-{page}"
        return httpx.Response(200, json={"items": [{"id": page}] * 100,
                                        "metadata": {"continue": f"page-{page + 1}"}})
    with httpx.Client(base_url="https://10.0.0.1", transport=httpx.MockTransport(handler)) as client:
        limit = 300 if resource == "jobs" else 100
        items, complete = query._list(client, resource, "fixed", limit, query.time.monotonic() + 4)
    assert len(items) == limit and not complete
    assert len(requests) == limit // 100


def test_token_rotates_between_pages(monkeypatch, in_cluster):
    tokens = []

    def handler(request):
        tokens.append(request.headers["Authorization"])
        (in_cluster / "token").write_text("new-token")
        return httpx.Response(200, json={"items": [], "metadata": {
            "continue": "next" if len(tokens) == 1 else ""}})
    with httpx.Client(base_url="https://10.0.0.1", transport=httpx.MockTransport(handler)) as client:
        _, complete = query._list(client, "jobs", "fixed", 300, query.time.monotonic() + 4)
    assert complete and tokens == ["Bearer rotating-token", "Bearer new-token"]


def test_job_read_failure_returns_partial_unknown_not_failed(monkeypatch, in_cluster, all_cronjobs):
    def handler(request):
        if request.url.path.endswith("cronjobs"):
            return httpx.Response(200, json={"items": all_cronjobs, "metadata": {}})
        return httpx.Response(403, text="sensitive cluster details")
    install_client(monkeypatch, handler)
    rows, partial = query.get_execution()
    assert partial
    assert row(rows)["status"] == "unknown"
    assert "sensitive" not in json.dumps(rows)


@pytest.mark.parametrize("failure", ["forbidden", "timeout", "malformed", "missing", "host", "namespace"])
def test_total_failure_is_generic_and_never_falls_back(monkeypatch, in_cluster, failure):
    calls = []

    def handler(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("secret-token")
        if failure == "malformed":
            return httpx.Response(200, text="secret-json")
        return httpx.Response(403, text="secret-forbidden")
    install_client(monkeypatch, handler)
    if failure == "missing":
        (in_cluster / "namespace").unlink()
    elif failure == "host":
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "attacker.invalid/path")
    elif failure == "namespace":
        (in_cluster / "namespace").write_text("other")
    with pytest.raises(RuntimeError, match="^Execution source unavailable$") as error:
        query.get_execution()
    assert error.value.__cause__ is None
    assert len(calls) == (0 if failure in ("missing", "host", "namespace") else 1)


def test_expired_total_budget_prevents_request(monkeypatch, in_cluster):
    def handler(request):
        pytest.fail("Expired budgets must not request more data")
    with httpx.Client(base_url="https://10.0.0.1", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RuntimeError, match="Execution source unavailable"):
            query._list(client, "jobs", "fixed", 300, query.time.monotonic() - 1)


def test_oversized_response_rejected(monkeypatch, in_cluster):
    monkeypatch.setattr(query, "MAX_PAGE_BYTES", 10)
    with httpx.Client(base_url="https://10.0.0.1", transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"items": [], "metadata": {}}))) as client:
        with pytest.raises(RuntimeError, match="Execution source unavailable"):
            query._list(client, "jobs", "fixed", 300, query.time.monotonic() + 4)
