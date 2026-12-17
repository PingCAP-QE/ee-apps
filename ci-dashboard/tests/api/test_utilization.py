from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import StaticPool

from ci_dashboard.api.main import create_app
from ci_dashboard.api.queries import utilization as queries
from ci_dashboard.api.routes import utilization as routes

NOW = datetime(2026, 11, 24, 5, tzinfo=UTC)
MACHINE_REPORT_PATH = "/api/v1/utilization/machine-report"
MISSING_MACHINE_METRIC = {"percent_sum": 0, "sample_minutes": 0, "peak_percent": None}


@pytest.fixture
def engine():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    with engine.begin() as connection:
        connection.execute(text("""CREATE TABLE machine_utilization_daily (
            id INTEGER PRIMARY KEY, account_id TEXT, region TEXT, cluster_id TEXT,
            machine_id TEXT, usage_date DATE, resource_class TEXT,
            cpu_percent_sum REAL, cpu_sample_minutes INTEGER, cpu_peak_percent REAL,
            memory_percent_sum REAL, memory_sample_minutes INTEGER, memory_peak_percent REAL,
            UNIQUE (account_id, region, cluster_id, machine_id, usage_date))"""))
        connection.execute(text("""CREATE TABLE workload_utilization_daily (
            account_id TEXT, usage_date DATE, group_key TEXT, labels_json JSON,
            cpu_used REAL, cpu_requested REAL, cpu_matched_pod_minutes INTEGER,
            memory_used REAL, memory_requested REAL, memory_matched_pod_minutes INTEGER,
            expected_pod_minutes INTEGER, PRIMARY KEY (account_id, usage_date, group_key))"""))
        connection.execute(text("""CREATE TABLE pod_utilization_context (
            id INTEGER PRIMARY KEY, account_id TEXT, closed_at DATETIME, expires_at DATETIME,
            planned_until DATETIME, observed_until DATETIME)"""))
        connection.execute(text("""CREATE TABLE utilization_task (
            id TEXT PRIMARY KEY, account_id TEXT, status TEXT, deadline_at DATETIME,
            kind TEXT, window_start DATETIME, window_end DATETIME)"""))
        connection.execute(text(
            "CREATE TABLE cost_job_state (job_name TEXT PRIMARY KEY, watermark_json JSON)"
        ))
    configure(engine)

    def no_legacy_reads(_conn, _cursor, statement, *_args):
        assert "cost_utilization_" not in statement, "V3 must never access legacy fact tables"

    event.listen(engine, "before_cursor_execute", no_legacy_reads)
    yield engine
    engine.dispose()


@pytest.fixture
def client(engine, monkeypatch):
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ENABLED", "true")
    monkeypatch.setattr(queries, "utc_now", lambda: NOW)
    app = create_app()
    app.dependency_overrides[routes.utilization_allowed] = lambda: True
    app.dependency_overrides[routes.utilization_engine] = lambda: engine
    with TestClient(app) as client:
        yield client


def configure(engine, **extra):
    state = {
        "version": 3, "enabled": True, "pod_collection_enabled": True,
        "contracts": {"cvm": {"cpu": {"contract": {"numerator": "percent"}}}},
        "scope": {"account_id": queries.ACCOUNT_ID,
                  "labels": ["repo", "job", "test_project", "test_plan", "environment", "project", "service"]},
        "maintenance_at": "2026-11-24T04:00:00", "paused": False,
        "pause_reasons": [], "counts_reliable": True, "retained_rows": 0,
        "observed_bytes": 0, "bytes_observed_at": "2026-11-24T04:00:00", **extra,
    }
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM cost_job_state"))
        connection.execute(text("INSERT INTO cost_job_state VALUES (:key,:state)"),
                           {"key": queries.STATE_KEY, "state": json.dumps(state)})


def machine_metric(total=250, count=10, peak=93.12):
    return {"percent_sum": total, "sample_minutes": count, "peak_percent": peak}


def workload_metric(used=50, requested=200, matched=4):
    return {"used": used, "requested": requested, "matched_pod_minutes": matched}


def insert(engine, kind="machine", cpu=None, memory=None, **extra):
    row = {"account_id": queries.ACCOUNT_ID, "usage_date": "2026-11-24"}
    if kind == "machine":
        row.update(region="ap-beijing", cluster_id="", machine_id="ins-example", resource_class="cvm")
        defaults = (machine_metric(), MISSING_MACHINE_METRIC)
    else:
        row.update(labels_json=json.dumps({"service": "build"}), expected_pod_minutes=6)
        defaults = (workload_metric(), workload_metric(matched=3))
    for prefix, values, default in zip(("cpu", "memory"), (cpu, memory), defaults, strict=True):
        row.update({f"{prefix}_{key}": value for key, value in (values or default).items()})
    row.update(extra)
    if kind == "workload":
        row.setdefault("group_key", sha256(row["labels_json"].encode()).hexdigest())
    with engine.begin() as connection:
        connection.execute(text(
            f"INSERT INTO {kind}_utilization_daily ({','.join(row)}) "
            f"VALUES ({','.join(':' + key for key in row)})"
        ), row)


def test_disabled_needs_no_database(monkeypatch):
    monkeypatch.delenv("CI_DASHBOARD_UTILIZATION_ENABLED", raising=False)
    monkeypatch.setattr(routes, "get_engine", lambda: pytest.fail("must not build engine"))
    app = create_app()
    app.dependency_overrides[routes.utilization_allowed] = lambda: True
    with TestClient(app) as client:
        for path in ("status", "daily", "machine-report", "aws-ec2/daily"):
            payload = client.get(f"/api/v1/utilization/{path}").json()
            assert payload["enabled"] is False and payload["available"] is False
            assert payload["reason"] == "disabled"
    assert queries.get_daily(None)["reason"] == "disabled"
    assert queries.get_status(None)["reason"] == "disabled"
    assert queries.get_machine_report(None)["reason"] == "disabled"


AZURE_ACCOUNT_ID = "aaa5414d-7537-4e24-99bd-a7a841221810"
AZURE_MACHINE_ID = f"/subscriptions/{AZURE_ACCOUNT_ID}/resourcegroups/ci/providers/microsoft.compute/virtualmachines/vm-a"


@pytest.fixture
def azure(client, engine):
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO cost_job_state VALUES (:key,:state)"), {
            "key": f"utilization:azure:{AZURE_ACCOUNT_ID}",
            "state": json.dumps({"provider_contract": "azure-vm-native-daily-v1"}),
        })
    return client, engine


def azure_insert(engine, **extra):
    insert(engine, **{"account_id": AZURE_ACCOUNT_ID, "region": "westus3", "resource_class": "azure_vm",
                      "machine_id": AZURE_MACHINE_ID, **extra})


@pytest.mark.parametrize("region", ["westus3", "japaneast"])
def test_azure_daily_preserves_native_zero_and_missing_without_duration(azure, region):
    client, engine = azure
    azure_insert(engine, region=region, cpu=machine_metric(0, 0, 0), memory=machine_metric(14, 0, 14))
    azure_insert(engine, region=region, usage_date="2026-11-23", cpu=MISSING_MACHINE_METRIC,
                 memory=machine_metric(0, 0, 0))
    params = {"account_id": AZURE_ACCOUNT_ID, "resource_class": "azure_vm", "machine_id": AZURE_MACHINE_ID}
    response = client.get("/api/v1/utilization/daily", params=params)
    assert response.status_code == 200
    payload = response.json()
    assert payload["available"] and payload["vendor"] == "azure"
    assert {key: payload[key] for key in ("statistic_basis", "duration_basis", "population_basis")} == {
        "statistic_basis": "provider_daily", "duration_basis": "billed_compute_approx",
        "population_basis": "billing_candidates",
    }
    assert payload["items"][0]["metrics"] == {
        "cpu": {"avg": 0, "peak": 0, "sample_minutes": None, "observed_days": 1},
        "memory": {"avg": 14, "peak": 14, "sample_minutes": None, "observed_days": 1},
    }
    assert payload["items"][1]["metrics"] == {
        "cpu": {"avg": None, "peak": None, "sample_minutes": None, "observed_days": 0},
        "memory": {"avg": 0, "peak": 0, "sample_minutes": None, "observed_days": 1},
    }
    assert not any(item["review_candidate"] or item["focus_candidate"] for item in payload["items"])


@pytest.mark.parametrize("region", ["westus3", "japaneast"])
def test_azure_interval_and_report_use_equal_valid_days_and_candidate_population(azure, region):
    client, engine = azure
    azure_insert(engine, region=region, usage_date="2026-11-22", cpu=machine_metric(10, 60, 20),
                 memory=machine_metric(40, 60, 80))
    azure_insert(engine, region=region, usage_date="2026-11-23", cpu=machine_metric(30, 1440, 50),
                 memory=machine_metric(0, 1440, 0))
    azure_insert(engine, region=region, cpu=machine_metric(0, 0, 0), memory=MISSING_MACHINE_METRIC)
    missing_id = AZURE_MACHINE_ID.replace("vm-a", "missing")
    azure_insert(engine, region=region, machine_id=missing_id, cpu=MISSING_MACHINE_METRIC)
    params = {"account_id": AZURE_ACCOUNT_ID, "start_date": "2026-11-22", "end_date": "2026-11-24"}
    response = client.get("/api/v1/utilization/daily", params={**params, "machine_id": AZURE_MACHINE_ID, "page_size": 1})
    summary = response.json()["interval_summary"]
    assert summary["metrics"] == {
        "cpu": {"avg": pytest.approx(13.3333333333), "peak": 50, "sample_minutes": None, "observed_days": 3},
        "memory": {"avg": 20, "peak": 80, "sample_minutes": None, "observed_days": 2},
    }
    result = client.get(MACHINE_REPORT_PATH, params=params)
    assert result.status_code == 200
    report = result.json()
    assert report["available"] and report["population_basis"] == "billing_candidates"
    assert len(report["items"]) == 2  # Unmeasured billing candidates must not disappear.
    machine = next(item for item in report["items"] if item["machine_id"] == AZURE_MACHINE_ID)
    assert machine["metrics"] == summary["metrics"] and machine["status"] is None
    assert report["metrics"]["cpu"] == {"avg": pytest.approx(13.3333333333), "machines": 1}
    assert report["metrics"]["memory"] == {"avg": 20, "machines": 1}
    assert [day["metrics"]["cpu"]["avg"] for day in report["daily_trend"]] == [10, 30, 0]
    assert [day["metrics"]["memory"]["avg"] for day in report["daily_trend"]] == [40, 0, None]
    known = client.get("/api/v1/utilization/daily", params={**params, "machine_id": AZURE_MACHINE_ID,
                       "end_date": "2026-11-23"}).json()["interval_summary"]
    assert known["metrics"]["cpu"]["sample_minutes"] == known["metrics"]["memory"]["sample_minutes"] == 1500
    unrecorded = {**params, "start_date": "2026-11-21", "end_date": "2026-11-23"}
    summary = client.get("/api/v1/utilization/daily", params={**unrecorded, "machine_id": AZURE_MACHINE_ID}).json()["interval_summary"]
    assert summary["metrics"]["cpu"]["sample_minutes"] is None
    report = client.get(MACHINE_REPORT_PATH, params=unrecorded).json()
    assert report["items"][0]["metrics"]["cpu"]["sample_minutes"] is None


@pytest.mark.parametrize("region", ["westus3", "japaneast"])
def test_azure_status_uses_scoped_contract_and_retained_candidate_counts(azure, region):
    client, engine = azure
    azure_insert(engine, region=region, usage_date="2026-11-22", cpu=machine_metric(0, 0, 0), memory=machine_metric(0, 0, 0))
    azure_insert(engine, region=region, usage_date="2026-11-23", cpu=machine_metric(2, 0, 5))
    azure_insert(engine, region=region, cpu=MISSING_MACHINE_METRIC)
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO utilization_task (id,account_id,status,deadline_at,kind) "
                                "VALUES ('azure-retry',:account,'retry','2026-11-25','machine')"),
                           {"account": AZURE_ACCOUNT_ID})
    response = client.get("/api/v1/utilization/status", params={"account_id": AZURE_ACCOUNT_ID})
    assert response.status_code == 200
    status = response.json()
    assert status["available"] and status["configured"] and status["vendor"] == "azure"
    assert status["latest_machine_usage_date"] == "2026-11-23"
    assert status["candidate_machine_days"] == 3
    assert status["complete_machine_days"] == 1
    assert status["partial_machine_days"] == 1
    assert status["missing_machine_days"] == 1
    assert status["task_backlog"] == {"pending": 0, "running": 0, "retry": 1}
    assert status["machine_report_window"] == {"start_date": "2026-10-26", "end_date": "2026-11-24"}
    assert "pod_collection_enabled" not in status and "healthy" not in status
    assert any(account["account_id"] == AZURE_ACCOUNT_ID for account in status["accounts"])
    with engine.begin() as connection:
        connection.execute(text("UPDATE cost_job_state SET watermark_json='{}' WHERE job_name=:key"),
                           {"key": f"utilization:azure:{AZURE_ACCOUNT_ID}"})
    assert client.get("/api/v1/utilization/status", params={"account_id": AZURE_ACCOUNT_ID}).json()["configured"] is False


@pytest.mark.parametrize("params", [
    {"focus_only": True}, {"include_review_summary": True}, {"resource_class": "ec2"},
    {"resource_class": "cvm"}, {"account_id": "aaa5414d-7537-4e24-99bd-a7a841221811"},
    {"account_id": queries.ACCOUNT_ID, "resource_class": "azure_vm"},
    {"account_id": queries.AWS_ACCOUNT_ID, "resource_class": "azure_vmss"},
])
def test_azure_undefined_screening_and_account_class_combinations_fail_closed(azure, params):
    client, _ = azure
    assert client.get("/api/v1/utilization/daily", params={"account_id": AZURE_ACCOUNT_ID, **params}).status_code == 422


@pytest.mark.parametrize("changes", [
    {"cpu_percent_sum": 10, "cpu_peak_percent": None}, {"cpu_percent_sum": 11, "cpu_peak_percent": 10},
    {"cpu_peak_percent": 101}, {"memory_percent_sum": -1}, {"memory_sample_minutes": 1},
    {"cpu_sample_minutes": 1441, "memory_sample_minutes": 1441},
    {"cpu_sample_minutes": 1.5, "memory_sample_minutes": 1.5},
    {"cpu_sample_minutes": None, "memory_sample_minutes": None}, {"resource_class": "cvm"},
    {"cluster_id": "aks-cluster"}, {"machine_id": AZURE_MACHINE_ID.upper()},
    {"machine_id": AZURE_MACHINE_ID + "x" * 256},
    {"machine_id": AZURE_MACHINE_ID.replace(AZURE_ACCOUNT_ID, "abd27163-b965-4217-8cba-2a4c799579fe")},
    {"machine_id": "/subscriptions/other/resourcegroups/ci/providers/microsoft.compute/virtualmachines/vm-a"},
    {"machine_id": f"/subscriptions/{AZURE_ACCOUNT_ID}/not-a-machine"},
])
@pytest.mark.parametrize("region", ["westus3", "japaneast"])
def test_azure_invalid_facts_are_not_published_as_daily_or_fleet_values(azure, changes, region):
    client, engine = azure
    azure_insert(engine, region=region, cpu=machine_metric(0, 0, 0), memory=machine_metric(0, 0, 0), **changes)
    for path in ("daily", "machine-report"):
        payload = client.get(f"/api/v1/utilization/{path}", params={"account_id": AZURE_ACCOUNT_ID}).json()
        assert payload["available"] is False and payload["reason"] == "invalid_data", (path, changes, payload)


@pytest.mark.parametrize("region,resource_class,resource_path,valid", [
    ("westus3", "azure_vm", "ci/providers/microsoft.compute/virtualmachines/vm-a", True),
    ("westus3", "azure_vm", "ci.test_(1)-a/providers/microsoft.compute/virtualmachines/vm_.(1)-a", True),
    ("westus3", "azure_vmss", "ci/providers/microsoft.compute/virtualmachinescalesets/set/virtualmachines/0", True),
    ("westus3", "azure_vmss", "ci/providers/microsoft.compute/virtualmachinescalesets/set/virtualmachines/12", True),
    ("japaneast", "azure_vm", "ci/providers/microsoft.compute/virtualmachines/vm-a", True),
    ("japaneast", "azure_vmss", "ci/providers/microsoft.compute/virtualmachinescalesets/set/virtualmachines/0", True),
    ("japanwest", "azure_vm", "ci/providers/microsoft.compute/virtualmachines/vm-a", False),
    ("JapanEast", "azure_vm", "ci/providers/microsoft.compute/virtualmachines/vm-a", False),
    ("eastus", "azure_vm", "ci/providers/microsoft.compute/virtualmachines/vm-a", False),
    ("WestUS3", "azure_vm", "ci/providers/microsoft.compute/virtualmachines/vm-a", False),
    ("westus3", "azure_vm", "ci space/providers/microsoft.compute/virtualmachines/vm-a", False),
    ("westus3", "azure_vm", "ci/providers/microsoft.compute/virtualmachines/vm:a", False),
    ("westus3", "azure_vm", "ci/providers/microsoft.compute/virtualmachines/vm a", False),
    ("westus3", "azure_vmss", "ci/providers/microsoft.compute/virtualmachinescalesets/set space/virtualmachines/0", False),
    ("westus3", "azure_vmss", "ci/providers/microsoft.compute/virtualmachinescalesets/set/virtualmachines/not-an-instance-number", False),
    ("westus3", "azure_vmss", "ci/providers/microsoft.compute/virtualmachinescalesets/set/virtualmachines/00", False),
    ("westus3", "azure_vmss", "ci/providers/microsoft.compute/virtualmachinescalesets/set/virtualmachines/01", False),
    ("westus3", "azure_vmss", "ci/providers/microsoft.compute/virtualmachinescalesets/set/virtualmachines/-1", False),
    ("westus3", "azure_vmss", "ci/providers/microsoft.compute/virtualmachinescalesets/set/virtualmachines/1.0", False),
    ("westus3", "azure_vmss", "ci/providers/microsoft.compute/virtualmachinescalesets/set/virtualmachines/+1", False),
    ("westus3", "azure_vm", "ci/providers/microsoft.compute/virtualmachinescalesets/set/virtualmachines/0", False),
    ("westus3", "azure_vmss", "ci/providers/microsoft.compute/virtualmachines/vm-a", False),
])
def test_azure_canonical_identity_vectors_gate_public_daily_and_fleet_population(
    azure, region, resource_class, resource_path, valid,
):
    client, engine = azure
    azure_insert(engine, machine_id=AZURE_MACHINE_ID.replace("vm-a", "vm-control"),
                 cpu=machine_metric(10, 0, 10), memory=machine_metric(20, 0, 20))
    machine_id = f"/subscriptions/{AZURE_ACCOUNT_ID}/resourcegroups/{resource_path}"
    azure_insert(engine, region=region, resource_class=resource_class, machine_id=machine_id,
                 cpu=machine_metric(0, 0, 0), memory=machine_metric(0, 0, 0))
    for path in ("daily", "machine-report"):
        response = client.get(f"/api/v1/utilization/{path}", params={"account_id": AZURE_ACCOUNT_ID})
        assert response.status_code == 200
        payload = response.json()
        if valid:
            assert payload["available"] is True and len(payload["items"]) == 2
            assert machine_id in {item["machine_id"] for item in payload["items"]}
            if path == "machine-report":
                assert payload["metrics"] == {"cpu": {"avg": 5, "machines": 2},
                                              "memory": {"avg": 10, "machines": 2}}
        else:
            assert payload["available"] is False and payload["reason"] == "invalid_data"
            assert payload["items"] == []
            assert "metrics" not in payload and "daily_trend" not in payload


def test_azure_duplicate_arm_ids_across_regions_are_not_silently_merged(azure):
    client, engine = azure
    for region, mean in (("westus3", 10), ("japaneast", 30)):
        azure_insert(engine, region=region, cpu=machine_metric(mean, 60, mean),
                     memory=machine_metric(0, 60, 0))
    params = {"account_id": AZURE_ACCOUNT_ID, "start_date": "2026-11-24", "end_date": "2026-11-24"}
    response = client.get("/api/v1/utilization/daily", params={**params, "machine_id": AZURE_MACHINE_ID,
                                                           "page_size": 1})
    assert response.status_code == 200
    daily = response.json()
    assert daily["available"] and daily["has_more"]
    assert daily["interval_summary"] == {"reason": "ambiguous_machine"}
    for region, mean in (("westus3", 10), ("japaneast", 30)):
        scoped = client.get("/api/v1/utilization/daily", params={
            **params, "machine_id": AZURE_MACHINE_ID, "region": region,
        }).json()
        assert scoped["available"] and len(scoped["items"]) == 1
        assert scoped["interval_summary"]["region"] == region
        assert scoped["interval_summary"]["metrics"]["cpu"]["avg"] == mean
    response = client.get(MACHINE_REPORT_PATH, params=params)
    assert response.status_code == 200
    report = response.json()
    assert report["available"] and len(report["items"]) == 2
    assert {(item["region"], item["machine_id"], item["metrics"]["cpu"]["avg"])
            for item in report["items"]} == {
                ("westus3", AZURE_MACHINE_ID, 10), ("japaneast", AZURE_MACHINE_ID, 30),
            }
    assert report["metrics"] == {"cpu": {"avg": 20, "machines": 2}, "memory": {"avg": 0, "machines": 2}}


def test_azure_vmss_is_a_child_machine_and_workload_and_metadata_remain_unsupported(azure):
    client, engine = azure
    machine_id = f"/subscriptions/{AZURE_ACCOUNT_ID}/resourcegroups/ci/providers/microsoft.compute/virtualmachinescalesets/set/virtualmachines/0"
    azure_insert(engine, resource_class="azure_vmss", machine_id=machine_id,
                 cpu=machine_metric(2.2132847222222223, 0, 3.5), memory=machine_metric(14, 0, 14))
    params = {"account_id": AZURE_ACCOUNT_ID, "resource_class": "azure_vmss"}
    payload = client.get("/api/v1/utilization/daily", params=params).json()
    assert payload["items"][0]["machine_id"] == machine_id
    assert payload["items"][0]["metrics"]["cpu"]["avg"] == pytest.approx(2.2132847222222223)
    workload = client.get("/api/v1/utilization/daily", params={"account_id": AZURE_ACCOUNT_ID, "kind": "workload"})
    assert workload.status_code == 200 and workload.json()["reason"] == "pod_collection_disabled"
    assert client.get("/api/v1/utilization/machine-metadata", params={
        "account_id": AZURE_ACCOUNT_ID, "usage_date": "2026-11-24", "machine_id": machine_id, "region": "westus3",
    }).status_code == 422


def test_azure_endpoints_keep_utilization_allowlist_gate(engine, monkeypatch):
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ENABLED", "true")
    app = create_app()
    app.dependency_overrides[routes.utilization_allowed] = lambda: False
    app.dependency_overrides[routes.utilization_engine] = lambda: engine
    with TestClient(app) as client:
        for path in ("daily", "machine-report", "status"):
            assert client.get(f"/api/v1/utilization/{path}", params={"account_id": AZURE_ACCOUNT_ID}).status_code == 403


AWS_DAILY = "/api/v1/utilization/aws-ec2/daily"


@pytest.fixture
def aws_ec2(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    with engine.begin() as connection:
        connection.execute(text("""CREATE TABLE machine_utilization_daily (
            id INTEGER PRIMARY KEY, account_id TEXT, region TEXT, cluster_id TEXT,
            machine_id TEXT, usage_date DATE, resource_class TEXT,
            cpu_percent_sum REAL, cpu_sample_minutes INTEGER, cpu_peak_percent REAL,
            memory_percent_sum REAL, memory_sample_minutes INTEGER, memory_peak_percent REAL,
            UNIQUE (account_id, region, cluster_id, machine_id, usage_date))"""))
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ENABLED", "true")
    monkeypatch.setattr(queries, "utc_now", lambda: NOW)
    monkeypatch.setattr(routes, "get_engine", lambda: engine)
    app = create_app()
    app.dependency_overrides[routes.utilization_allowed] = lambda: True
    with TestClient(app) as client:
        yield client, engine
    engine.dispose()


def test_aws_ec2_daily_uses_native_cpu_stats_and_preserves_missing_rows(aws_ec2):
    client, engine = aws_ec2
    with engine.begin() as connection:
        connection.execute(text("""INSERT INTO machine_utilization_daily
            (account_id,usage_date,region,cluster_id,machine_id,resource_class,
             cpu_percent_sum,cpu_sample_minutes,cpu_peak_percent) VALUES
            ('946646677266', '2026-11-24', 'us-west-2', '', 'i-short', 'ec2', 12.28, 1, 31.31),
            ('946646677266', '2026-11-24', 'us-west-2', '', 'i-missing', 'ec2', 0, 0, NULL),
            ('946646677266', '2026-11-24', 'us-east-1', '', 'i-idle', 'ec2', 0, 1440, 0),
            ('946646677266', '2026-11-23', 'us-west-2', '', 'i-short', 'ec2', 4, NULL, 6),
            ('946646677266', '2026-11-15', 'us-west-2', '', 'i-outside-default', 'ec2', 2, -1, 2),
            ('999999999999', '2026-11-24', 'us-west-2', '', 'i-other-account', 'ec2', 15, -1, 15),
            ('946646677266', '2026-11-24', 'us-west-2', '', 'not-ec2', 'other', 20, 0, 20),
            ('946646677266', '2026-11-24', 'us-west-2', 'cluster', 'belongs-to-cluster', 'ec2', 20, 0, 20)"""))

    payload = client.get(AWS_DAILY, params={"page_size": 2}).json()
    assert payload["available"] is True and payload["vendor"] == "aws"
    assert payload["account_id"] == "946646677266" and payload["timezone"] == "Asia/Shanghai"
    assert (payload["start_date"], payload["end_date"]) == ("2026-11-16", "2026-11-24")
    assert payload["has_more"] is True
    measured, missing = payload["items"]
    assert measured == {"usage_date": "2026-11-24", "region": "us-west-2", "instance_id": "i-short",
                        "cpu_avg_percent": pytest.approx(12.28), "cpu_peak_percent": 31.31,
                        "metrics": {"cpu": {"avg": pytest.approx(12.28), "peak": 31.31, "sample_minutes": 1},
                                    "memory": {"avg": None, "peak": None, "sample_minutes": None}}}
    assert missing == {"usage_date": "2026-11-24", "region": "us-west-2", "instance_id": "i-missing",
                       "cpu_avg_percent": None, "cpu_peak_percent": None,
                       "metrics": {"cpu": {"avg": None, "peak": None, "sample_minutes": None},
                                   "memory": {"avg": None, "peak": None, "sample_minutes": None}}}
    assert all(set(row) == {"usage_date", "region", "instance_id", "cpu_avg_percent", "cpu_peak_percent",
                            "metrics"}
               for row in payload["items"])
    second = client.get(AWS_DAILY, params={"page_size": 2, "page": 2}).json()
    assert second["has_more"] is False
    assert [row["instance_id"] for row in second["items"]] == ["i-idle", "i-short"]
    assert second["items"][0]["cpu_avg_percent"] == second["items"][0]["cpu_peak_percent"] == 0
    assert [row["metrics"]["cpu"]["sample_minutes"] for row in second["items"]] == [1440, None]
    filtered = client.get(AWS_DAILY, params={"region": "us-west-2", "instance_id": "i-short"}).json()
    assert [row["usage_date"] for row in filtered["items"]] == ["2026-11-24", "2026-11-23"]
    assert [row["metrics"]["cpu"]["sample_minutes"] for row in filtered["items"]] == [1, None]
    assert client.get(AWS_DAILY, params={"region": "us-east-1", "instance_id": "i-short"}).json()["items"] == []
    assert client.get(AWS_DAILY, params={"instance_id": "' OR 1=1 --"}).json()["items"] == []


def test_aws_ec2_daily_uses_365_beijing_dates_and_bounded_pagination(aws_ec2, monkeypatch):
    client, _ = aws_ec2
    monkeypatch.setattr(queries, "utc_now", lambda: datetime(2026, 11, 23, 16, tzinfo=UTC))
    first, today = "2025-11-25", "2026-11-24"
    result = client.get(AWS_DAILY, params={"start_date": first, "end_date": today}).json()
    assert result["available"] is True and result["items"] == []
    assert result["machine_window"] == {"start_date": first, "end_date": today}
    for params in (
        {"start_date": "2025-11-24", "end_date": today},
        {"start_date": first, "end_date": "2026-11-25"},
        {"start_date": today, "end_date": first},
        {"start_date": first}, {"page": 0}, {"page": 1001}, {"page_size": 101},
        {"account_id": "999999999999"}, {"kind": "workload"}, {"region": "r" * 65},
    ):
        assert client.get(AWS_DAILY, params=params).status_code == 422, params


@pytest.mark.parametrize("average,peak", [
    (20, None), (20, 9), (-1, 0), (0, -1), (20, 101),
    (float("inf"), 100), (20, float("inf")), (None, 0),
])
def test_aws_ec2_daily_rejects_invalid_statistics(aws_ec2, average, peak):
    client, engine = aws_ec2
    with engine.begin() as connection:
        connection.execute(text("""INSERT INTO machine_utilization_daily
            (account_id,usage_date,region,cluster_id,machine_id,resource_class,
             cpu_percent_sum,cpu_sample_minutes,cpu_peak_percent)
            VALUES ('946646677266','2026-11-24','us-west-2','','i-bad','ec2',:average,0,:peak)"""),
            {"average": average, "peak": peak})
    result = client.get(AWS_DAILY).json()
    assert result["available"] is False and result["reason"] == "invalid_data"


@pytest.mark.parametrize("minutes,tencent_total", [(1, 12), (7, 84), (1440, 17280)])
def test_tencent_and_aws_share_cpu_duration_contract_without_changing_daily_means(
    client, engine, minutes, tencent_total,
):
    insert(engine, machine_id="ins-shared", cpu=machine_metric(tencent_total, minutes, 50))
    insert(engine, account_id=queries.AWS_ACCOUNT_ID, region="us-west-2", machine_id="i-shared",
           resource_class="ec2", cpu=machine_metric(12, minutes, 50))
    tencent = client.get("/api/v1/utilization/daily").json()["items"][0]
    aws_item = client.get(AWS_DAILY).json()["items"][0]
    expected = {"avg": 12, "peak": 50, "sample_minutes": minutes}
    assert tencent["metrics"]["cpu"] == aws_item["metrics"]["cpu"] == expected
    # Keep the pre-existing AWS percent fields, not a second duration name/path.
    assert aws_item["cpu_avg_percent"] == 12 and aws_item["cpu_peak_percent"] == 50
    assert "cpu_sample_minutes" not in aws_item
    assert aws_item["metrics"]["memory"] == {"avg": None, "peak": None, "sample_minutes": None}


@pytest.mark.parametrize("minutes,expected", [(1, 1), (60, 60), (1440, 1440), (0, None), (None, None)])
def test_aws_ec2_daily_keeps_billing_minutes_separate_from_native_cpu(aws_ec2, minutes, expected):
    client, engine = aws_ec2
    with engine.begin() as connection:
        connection.execute(text("""INSERT INTO machine_utilization_daily
            (account_id,usage_date,region,cluster_id,machine_id,resource_class,
             cpu_percent_sum,cpu_sample_minutes,cpu_peak_percent)
            VALUES ('946646677266','2026-11-24','us-west-2','','i-short','ec2',12.28,:minutes,31.31)"""),
            {"minutes": minutes})
    result = client.get(AWS_DAILY).json()
    assert result["available"] is True
    assert result["items"][0]["metrics"]["cpu"]["sample_minutes"] == expected
    assert result["items"][0]["cpu_avg_percent"] == pytest.approx(12.28)
    assert result["items"][0]["cpu_peak_percent"] == 31.31
    assert result["items"][0]["metrics"]["cpu"]["avg"] == result["items"][0]["cpu_avg_percent"]
    assert result["items"][0]["metrics"]["cpu"]["peak"] == result["items"][0]["cpu_peak_percent"]


@pytest.mark.parametrize("minutes", [-1, 1.5, 1441, float("inf"), "bad"])
def test_aws_ec2_daily_rejects_invalid_billing_minutes(aws_ec2, minutes):
    client, engine = aws_ec2
    with engine.begin() as connection:
        connection.execute(text("""INSERT INTO machine_utilization_daily
            (account_id,usage_date,region,cluster_id,machine_id,resource_class,
             cpu_percent_sum,cpu_sample_minutes,cpu_peak_percent)
            VALUES ('946646677266','2026-11-24','us-west-2','','i-bad','ec2',12.28,:minutes,31.31)"""),
            {"minutes": minutes})
    result = client.get(AWS_DAILY).json()
    assert result["available"] is False and result["reason"] == "invalid_data"
    assert result["items"] == []


def test_base_machine_schema_is_valid_for_aws_and_missing_table_is_informative(client, engine):
    payload = client.get(AWS_DAILY).json()
    assert payload["available"] is True and payload["items"] == []
    assert payload["vendor"] == "aws"
    assert client.get("/api/v1/utilization/status").json()["configured"] is True

    with engine.begin() as connection:
        connection.execute(text("DROP TABLE machine_utilization_daily"))
    payload = client.get(AWS_DAILY).json()
    assert payload["available"] is False and payload["reason"] == "missing_schema"
    assert payload["vendor"] == "aws" and payload["items"] == []
    assert queries.get_aws_ec2_daily(None)["reason"] == "database_unavailable"


def add_unsettled(engine, kind, start, end, *, account=queries.ACCOUNT_ID):
    with engine.begin() as connection:
        if kind == "task":
            connection.execute(text(
                "INSERT INTO utilization_task (id,account_id,status,kind,window_start,window_end,deadline_at) "
                "VALUES (:start,:account,'pending','pod',:start,:end,:deadline)"
            ), {"account": account, "start": start, "end": end,
                "deadline": (NOW + timedelta(days=1)).replace(tzinfo=None)})
        else:
            connection.execute(text(
                "INSERT INTO pod_utilization_context (account_id,planned_until,observed_until) "
                "VALUES (:account,:start,:end)"
            ), {"account": account, "start": start, "end": end})


@pytest.mark.parametrize("unsettled", ["task", "tail"])
def test_workload_coverage_is_partial_until_confirmed_windows_settle(client, engine, unsettled):
    full_window = workload_metric(matched=6)
    insert(engine, "workload", cpu=full_window, memory=full_window)
    params = {"kind": "workload", "start_date": "2026-11-24", "end_date": "2026-11-24"}
    assert client.get("/api/v1/utilization/daily", params=params).json()["partial"] is False
    add_unsettled(engine, unsettled, "2026-11-23 16:00:00.000000", "2026-11-23 16:10:00.000000")
    result = client.get("/api/v1/utilization/daily", params=params).json()
    assert result["partial"] is True
    assert result["items"][0]["metrics"]["cpu"]["coverage"] == 1.0  # Settled windows only.
    other_day = {**params, "start_date": "2026-11-23", "end_date": "2026-11-23"}
    assert client.get("/api/v1/utilization/daily", params=other_day).json()["partial"] is False
    with engine.begin() as connection:
        if unsettled == "task":
            connection.execute(text("UPDATE utilization_task SET status='expired'"))
        else:
            connection.execute(text("UPDATE pod_utilization_context SET planned_until=observed_until"))
    assert client.get("/api/v1/utilization/daily", params=params).json()["partial"] is False


def test_machine_identity_observed_peak_and_derived_metrics(client, engine):
    insert(engine)
    insert(engine, account_id="other-account")
    insert(engine, machine_id="np-other", resource_class="tke_native")
    payload = client.get("/api/v1/utilization/daily", params={
        "kind": "machine", "machine_id": "ins-example", "region": "ap-beijing",
        "resource_class": "cvm",
    }).json()
    assert payload["available"] is True and payload["kind"] == "machine"
    assert len(payload["items"]) == 1
    row = payload["items"][0]
    assert row["machine_id"] == "ins-example" and row["region"] == "ap-beijing"
    assert row["cluster_id"] == "" and row["usage_date"] == "2026-11-24"
    assert row["metrics"] == {
        "cpu": {"avg": 25, "peak": 93.12, "sample_minutes": 10},
        "memory": {"avg": None, "peak": None, "sample_minutes": 0},
    }
    assert set(row) == {"account_id", "usage_date", "region", "cluster_id", "machine_id", "resource_class", "metrics",
                        "review_candidate", "focus_candidate"}
    assert row["review_candidate"] is False
    assert row["focus_candidate"] is False
    assert client.get("/api/v1/utilization/daily", params={"machine_id": "' OR 1=1 --"}).json()["items"] == []


def test_machine_metadata_matches_tencent_billing_id_and_selected_day(client, engine):
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE cost_bq_export_summary_daily (vendor TEXT,account_id TEXT,"
                                "usage_date DATE,resource_name TEXT,vendor_tags_json JSON)"))
        connection.execute(text("INSERT INTO cost_bq_export_summary_daily VALUES (:v,:a,:d,:r,:j)"), [
            {"v": "tencent", "a": account, "d": day, "r": rid, "j": json.dumps(tags)}
            for account, day, rid, tags in [
                (queries.ACCOUNT_ID, "2026-11-24", "cls-a_np-node", {"owner": "a", "__tencent_product_code": "internal"}),
                (queries.ACCOUNT_ID, "2026-11-24", "cls-a_np-node", {"owner": "b", "service": "ci"}),
                (queries.ACCOUNT_ID, "2026-11-24", "cls-b_np-node", {"owner": "wrong-cluster"}),
                (queries.ACCOUNT_ID, "2026-11-23", "cls-a_np-node", {"owner": "wrong-day"}),
                ("another-account", "2026-11-24", "cls-a_np-node", {"owner": "wrong-account"}),
            ]
        ])
    insert(engine, machine_id="np-node", cluster_id="cls-a", resource_class="tke_native")
    insert(engine, machine_id="ins-no-metadata")
    params = {"account_id": queries.ACCOUNT_ID, "usage_date": "2026-11-24", "machine_id": "np-node",
              "region": "ap-beijing", "cluster_id": "cls-a"}
    url = "/api/v1/utilization/machine-metadata"
    assert client.get(url, params=params).json() == {"available": True, "name": None, "source": "tencent_billing",
                                                      "tags": [{"key": "owner", "values": ["a", "b"]},
                                                               {"key": "service", "values": ["ci"]}]}
    assert client.get(url, params={**params, "cluster_id": "cls-b"}).json()["reason"] == "machine_not_found"
    assert client.get(url, params={**params, "machine_id": "ins-no-metadata", "cluster_id": ""}).json()["tags"] == []
    insert(engine, machine_id="np-node", cluster_id="cls-a", region="other", resource_class="tke_native")
    assert client.get(url, params=params).json()["reason"] == "ambiguous_machine"
    assert client.get(url, params={**params, "account_id": "unsupported"}).status_code == 422


def test_machine_metadata_uses_published_aws_name_tag(client, engine):
    account_id = queries.AWS_ACCOUNT_ID
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO cost_job_state VALUES (:key,:state)"), {
            "key": queries.AWS_STATE_KEY, "state": json.dumps({"2026-11-24": "checkpoint"}),
        })
        connection.execute(text("CREATE TABLE cost_resource_serving_publication (vendor TEXT,account_id TEXT,"
                                "usage_date DATE,basis_key TEXT,active_materialization_version TEXT)"))
        connection.execute(text("CREATE TABLE cost_resource_serving_daily (vendor TEXT,account_id TEXT,usage_date DATE,"
                                "basis_key TEXT,materialization_version TEXT,resource_id TEXT,representative_labels_json JSON)"))
        connection.execute(text("INSERT INTO cost_resource_serving_publication VALUES "
                                "('aws',:account,'2026-11-24','native','active')"), {"account": account_id})
        connection.execute(text("INSERT INTO cost_resource_serving_daily VALUES "
                                "('aws',:account,'2026-11-24','native',:version,:rid,:tags)"), [
            {"account": account_id, "version": version, "rid": rid, "tags": json.dumps({"name": name})}
            for version, rid, name in [("active", "i-node", "runner"), ("inactive", "i-node", "stale"),
                                       ("active", "i-other", "unrelated")]
        ])
    insert(engine, account_id=account_id, machine_id="i-node", region="us-west-2", resource_class="ec2")
    params = {"account_id": account_id, "usage_date": "2026-11-24", "machine_id": "i-node", "region": "us-west-2"}
    payload = client.get("/api/v1/utilization/machine-metadata", params=params).json()
    assert payload == {"available": True, "name": "runner", "source": "aws_billing",
                       "tags": [{"key": "name", "values": ["runner"]}]}


def test_aws_metadata_reads_current_without_basis_or_data_versions(client, engine, monkeypatch):
    monkeypatch.setenv("COST_RESOURCE_SERVING_MODE", "new")
    account_id = queries.AWS_ACCOUNT_ID
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO cost_job_state VALUES (:key,:state)"), {
            "key": queries.AWS_STATE_KEY, "state": json.dumps({"2026-11-24": "checkpoint"}),
        })
        connection.execute(text('''CREATE TABLE cost_resource_serving_current_daily(
            vendor TEXT, account_id TEXT, usage_date DATE, resource_id TEXT, representative_labels_json JSON)'''))
        connection.execute(text('''INSERT INTO cost_resource_serving_current_daily
            VALUES('aws',:account,'2026-11-24','i-node',:tags)'''),
                           {"account": account_id, "tags": json.dumps({"name": "runner"})})
    insert(engine, account_id=account_id, machine_id="i-node", region="us-west-2", resource_class="ec2")
    payload = client.get("/api/v1/utilization/machine-metadata", params={
        "account_id": account_id, "usage_date": "2026-11-24", "machine_id": "i-node", "region": "us-west-2",
    }).json()
    assert payload == {"available": True, "name": "runner", "source": "aws_billing",
                       "tags": [{"key": "name", "values": ["runner"]}]}


def test_machine_reads_365_days_with_direct_pagination(client, engine):
    first = NOW.date() - timedelta(days=364)
    insert(engine, usage_date=first.isoformat(), machine_id="old-machine")
    insert(engine, machine_id="new-machine")
    params = {"start_date": first.isoformat(), "end_date": NOW.date().isoformat(), "page_size": 1}
    payload = client.get("/api/v1/utilization/daily", params=params).json()
    assert payload["items"][0]["machine_id"] == "new-machine" and payload["has_more"] is True
    payload = client.get("/api/v1/utilization/daily", params={**params, "page": 2}).json()
    assert payload["items"][0]["machine_id"] == "old-machine" and payload["has_more"] is False
    params["start_date"] = (first - timedelta(days=1)).isoformat()
    assert client.get("/api/v1/utilization/daily", params=params).status_code == 422


@pytest.mark.parametrize("is_aws", [False, True])
def test_daily_review_badges_and_summary_use_account_rule_over_all_scoped_rows(client, engine, is_aws):
    account_id = queries.AWS_ACCOUNT_ID if is_aws else queries.ACCOUNT_ID
    resource_class = "ec2" if is_aws else "cvm"
    if is_aws:
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO cost_job_state VALUES (:key,:state)"), {
                "key": queries.AWS_STATE_KEY, "state": json.dumps({"2026-11-23": "checkpoint"}),
            })
    for day, machine_id, peak, memory in [
        ("2026-11-21", "repeat", 0.99, machine_metric(50, 10, 9.99)),
        ("2026-11-21", "another", 0, machine_metric(0, 10, 0)),
        ("2026-11-22", "repeat", 0.01, machine_metric(50, 10, 9.99)),
        ("2026-11-23", "at-cpu-threshold", 1, machine_metric(10, 10, 8)),
        ("2026-11-23", "at-memory-threshold", 0, machine_metric(25, 10, 10)),
        ("2026-11-23", "missing-memory-peak", 0, machine_metric(0.5, -1, None)),
    ]:
        insert(engine, account_id=account_id, resource_class=resource_class, usage_date=day, machine_id=machine_id,
               cpu=machine_metric(peak, 0 if is_aws else 1, peak), memory=None if is_aws else memory)
    insert(engine, account_id=account_id, resource_class=resource_class, cpu=MISSING_MACHINE_METRIC)
    insert(engine, usage_date="2026-11-23", region="other", cpu=machine_metric(0, 10, 0))
    insert(engine, usage_date="2026-11-23", account_id="other", cpu=machine_metric(0, 10, 0))
    params = {"account_id": account_id, "start_date": "2026-11-21", "end_date": "2026-11-24",
              "region": "ap-beijing", "include_review_summary": True, "sort_by": "cpu_peak"}
    endpoint = "/api/v1/utilization/daily"
    payload = client.get(endpoint, params={**params, "page_size": 1}).json()
    assert len(payload["items"]) == 1 and payload["has_more"]
    days = 5 if is_aws else 3
    assert payload["review_summary"] == {
        "machines": 4 if is_aws else 2, "assessable_days": 3, "machine_days": days,
        "selected_days": 4, "avg_machines_per_day": 1.25 if is_aws else 0.75,
        "total_machines": 6, "total_machine_days": 7, "assessable_machine_days": 6 if is_aws else 5,
        "recorded_days": 4, "avg_total_machines_per_day": 1.75,
        "daily_counts": [
            {"usage_date": "2026-11-21", "total_machines": 2, "flagged_machines": 2, "assessable_machines": 2},
            {"usage_date": "2026-11-22", "total_machines": 1, "flagged_machines": 1, "assessable_machines": 1},
            {"usage_date": "2026-11-23", "total_machines": 3, "flagged_machines": 2 if is_aws else 0,
             "assessable_machines": 3 if is_aws else 2},
            {"usage_date": "2026-11-24", "total_machines": 1, "flagged_machines": 0, "assessable_machines": 0},
        ],
    }
    assert "review_summary" not in client.get(endpoint, params={**params, "page_size": 1, "page": 2}).json()
    items = client.get(endpoint, params=params).json()["items"]
    assert {row["machine_id"] for row in items if row["review_candidate"]} == (
        {"repeat", "another", "at-memory-threshold", "missing-memory-peak"} if is_aws else {"repeat", "another"}
    )
    missing = client.get(endpoint, params={**params, "start_date": "2026-11-24"}).json()["review_summary"]
    assert missing["assessable_days"] == 0 and missing["avg_machines_per_day"] == 0
    assert missing["total_machines"] == missing["total_machine_days"] == 1
    assert missing["avg_total_machines_per_day"] == 1
    empty = client.get(endpoint, params={**params, "machine_id": "not-found"}).json()["review_summary"]
    assert empty["recorded_days"] == empty["total_machines"] == empty["machines"] == 0
    assert empty["avg_machines_per_day"] is empty["avg_total_machines_per_day"] is None
    assert empty["daily_counts"] == []


@pytest.mark.parametrize("is_aws", [False, True])
def test_focus_only_filters_before_sort_and_pagination_without_shrinking_summaries(client, engine, is_aws):
    account_id = queries.AWS_ACCOUNT_ID if is_aws else queries.ACCOUNT_ID
    resource_class = "ec2" if is_aws else "cvm"
    if is_aws:
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO cost_job_state VALUES (:key,:state)"), {
                "key": queries.AWS_STATE_KEY, "state": json.dumps({"2026-11-24": "checkpoint"}),
            })
    for name, minutes, peak, memory in [
        ("long-a", 121, 0.5, machine_metric(121, 121, 5)),
        ("long-b", 480, 0.2, machine_metric(480, 480, 5)),
        ("two-hours", 120, 0.1, machine_metric(120, 120, 5)),
        ("short", 119, 0.1, machine_metric(119, 119, 5)),
        ("unknown-duration", 0 if is_aws else -1, 0.1 if is_aws else None, MISSING_MACHINE_METRIC),
        ("cpu-busy", 121, 1, machine_metric(121, 121, 5)),
        ("memory-busy", 121, 0.1, machine_metric(121, 121, 10)),
        ("memory-short", 121, 0.1, machine_metric(120, 120, 5)),
        ("memory-missing", 121, 0.1, MISSING_MACHINE_METRIC),
        ("cpu-missing", 0, None, machine_metric(121, 121, 5)),
    ]:
        cpu = machine_metric(0, minutes, peak)
        insert(engine, account_id=account_id, resource_class=resource_class, machine_id=name,
               cpu=cpu, memory=MISSING_MACHINE_METRIC if is_aws else memory)
    insert(engine, account_id=account_id, resource_class=resource_class, machine_id="long-a",
           usage_date="2026-11-23", cpu=machine_metric(0, 60, 0.1),
           memory=MISSING_MACHINE_METRIC if is_aws else machine_metric(60, 60, 5))
    insert(engine, account_id=account_id, resource_class=resource_class, machine_id="other-region",
           region="other", cpu=machine_metric(0, 1440, 0),
           memory=MISSING_MACHINE_METRIC if is_aws else machine_metric(0, 1440, 0))
    endpoint = "/api/v1/utilization/daily"
    params = {"account_id": account_id, "region": "ap-beijing", "start_date": "2026-11-22",
              "end_date": "2026-11-24", "include_review_summary": True, "sort_by": "cpu_peak",
              "sort_direction": "desc"}
    original = client.get(endpoint, params=params).json()
    focused = client.get(endpoint, params={**params, "focus_only": True, "page_size": 1})
    assert focused.status_code == 200
    first = focused.json()
    assert first["review_summary"] == original["review_summary"]
    assert first["review_summary"]["total_machines"] == 10
    assert first["review_summary"]["total_machine_days"] == 11
    assert first["review_summary"]["recorded_days"] == 2  # No fabricated zero for Nov 22.
    assert first["items"][0]["machine_id"] == "long-a"
    assert first["has_more"] is True
    expected = ["long-a", "long-b"] + (["memory-busy", "memory-missing", "memory-short"] if is_aws else [])
    rows = []
    for page in range(1, len(expected) + 1):
        payload = client.get(endpoint, params={**params, "focus_only": True, "page_size": 1, "page": page}).json()
        rows.extend(payload["items"])
        assert payload["has_more"] is (page < len(expected))
        if page > 1:
            assert "review_summary" not in payload
    assert [row["machine_id"] for row in rows] == expected
    assert all(row["review_candidate"] and row["focus_candidate"] for row in rows)
    assert {row["machine_id"] for row in original["items"] if row["focus_candidate"]} == set(expected)
    interval = client.get(endpoint, params={**params, "focus_only": True, "machine_id": "long-a"}).json()
    assert len(interval["items"]) == 1
    assert interval["interval_summary"]["days_with_facts"] == 2
    assert interval["review_summary"]["total_machine_days"] == 2
    short = client.get(endpoint, params={**params, "focus_only": True, "machine_id": "two-hours"}).json()
    assert short["items"] == [] and short["review_summary"]["total_machines"] == 1
    assert client.get(endpoint, params={"kind": "workload", "focus_only": True}).status_code == 422
    assert client.get(endpoint, params={"focus_only": "nonsense"}).status_code == 422


@pytest.mark.parametrize("is_aws", [False, True])
def test_machine_cpu_sort_orders_all_pages_and_keeps_missing_last(client, engine, is_aws):
    scoped = {}
    if is_aws:
        scoped = {"account_id": queries.AWS_ACCOUNT_ID, "resource_class": "ec2"}
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO cost_job_state VALUES (:key,:state)"), {
                "key": queries.AWS_STATE_KEY, "state": json.dumps({"2026-11-23": "checkpoint"}),
            })
    # Highest mean has a smaller minute sum and peak than the next row on Tencent.
    for name, average, count, peak in [("high", 20, 2, 50), ("spike", 10, 100, 90),
                                      ("spike-tie", 10, 9, 90), ("zero", 0, 3, 0)]:
        cpu = machine_metric(average, 0, peak) if is_aws else machine_metric(average * count, count, peak)
        insert(engine, **scoped, machine_id=name, cpu=cpu)
    insert(engine, **scoped, machine_id="missing", cpu=MISSING_MACHINE_METRIC)
    insert(engine, **scoped, machine_id="other-region", region="us-west-2", cpu=machine_metric(100, 0, 100))

    endpoint = "/api/v1/utilization/daily"
    params = {**scoped, "region": "ap-beijing", "page_size": 2}
    for by, direction, expected in (
        ("cpu_avg", "desc", ["high", "spike", "spike-tie", "zero", "missing"]),
        ("cpu_avg", "asc", ["zero", "spike", "spike-tie", "high", "missing"]),
        ("cpu_peak", "desc", ["spike", "spike-tie", "high", "zero", "missing"]),
        ("cpu_peak", "asc", ["zero", "high", "spike", "spike-tie", "missing"]),
    ):
        values = []
        for page in (1, 2, 3):
            response = client.get(endpoint, params={**params, "page": page, "sort_by": by, "sort_direction": direction})
            assert response.status_code == 200
            payload = response.json()
            assert payload["has_more"] == (page < 3)
            values.extend(row["machine_id"] for row in payload["items"])
        assert values == expected


@pytest.mark.parametrize("utc_time,today", [
    ("2026-11-23T15:59:59+00:00", date(2026, 11, 23)),
    ("2026-11-23T16:00:00+00:00", date(2026, 11, 24)),
])
def test_machine_single_day_reads_match_advertised_beijing_window(client, engine, monkeypatch, utc_time, today):
    monkeypatch.setattr(queries, "utc_now", lambda: datetime.fromisoformat(utc_time))
    first = today - timedelta(days=364)
    status = client.get("/api/v1/utilization/status").json()
    assert status["machine_window"] == {"start_date": first.isoformat(), "end_date": today.isoformat()}
    for day, accepted in ((first, True), (today, True), (first - timedelta(days=1), False),
                          (today + timedelta(days=1), False), (date(2020, 1, 1), False)):
        insert(engine, usage_date=day.isoformat())
        result = client.get("/api/v1/utilization/daily", params={"start_date": day, "end_date": day})
        assert result.status_code == (200 if accepted else 422)
        if accepted:
            assert [item["usage_date"] for item in result.json()["items"]] == [day.isoformat()]


def test_machine_interval_summary_is_weighted_and_independent_of_page(client, engine):
    insert(engine, usage_date="2026-11-22", cpu=machine_metric(80, 2, 75))
    insert(engine, cpu=machine_metric(120, 6, 70), memory=machine_metric(0, 1, 0))
    insert(engine, usage_date="2026-11-21", cpu_peak_percent=100)
    insert(engine, account_id="other-account", cpu_peak_percent=100)
    params = {"machine_id": "ins-example", "start_date": "2026-11-22", "end_date": "2026-11-24",
              "page_size": 1}
    expected = {
        "account_id": queries.ACCOUNT_ID, "region": "ap-beijing", "cluster_id": "",
        "machine_id": "ins-example", "days_with_facts": 2,
        "metrics": {"cpu": {"avg": 25, "peak": 75, "sample_minutes": 8},
                    "memory": {"avg": 0, "peak": 0, "sample_minutes": 1}},
    }
    for page, dates, more in ((1, ["2026-11-24"], True), (2, ["2026-11-22"], False), (3, [], False)):
        payload = client.get("/api/v1/utilization/daily", params={**params, "page": page}).json()
        assert payload["interval_summary"] == expected
        assert [row["usage_date"] for row in payload["items"]] == dates
        assert payload["has_more"] is more
    assert client.get("/api/v1/utilization/daily").json().get("interval_summary") is None


def test_daily_writer_rows_round_trip_through_the_unchanged_reader(client, engine):
    # Exactly what cost-insight writes for a Tencent day: percent_sum is the daily mean
    # times the billed minutes, sample_minutes is those minutes, and peak_percent is the
    # provider daily maximum. A day point without a peak is written as no data instead.
    insert(engine, cpu=machine_metric(10 * 30, 30, 55), memory=machine_metric(20 * 30, 30, 20))
    insert(engine, usage_date="2026-11-23", cpu=machine_metric(0, 0, None), memory=machine_metric(0, 0, None))
    payload = client.get("/api/v1/utilization/daily?machine_id=ins-example").json()
    assert payload["available"] is True
    assert payload["items"][0]["metrics"] == {
        "cpu": {"avg": 10, "peak": 55, "sample_minutes": 30},
        "memory": {"avg": 20, "peak": 20, "sample_minutes": 30},
    }
    assert payload["items"][1]["metrics"] == {
        "cpu": {"avg": None, "peak": None, "sample_minutes": 0},
        "memory": {"avg": None, "peak": None, "sample_minutes": 0},
    }


def test_native_zero_missing_and_legacy_days(client, engine):
    insert(engine, cpu=machine_metric(0, -1, None))
    insert(engine, usage_date="2026-11-23", cpu=machine_metric(120, 4, 60), memory=machine_metric(9, -1, None))
    response = client.get("/api/v1/utilization/daily?machine_id=ins-example").json()
    assert response["items"][0]["metrics"] == {
        "cpu": {"avg": 0, "peak": None, "sample_minutes": None},
        "memory": {"avg": None, "peak": None, "sample_minutes": 0},
    }
    assert response["interval_summary"]["metrics"] == {
        "cpu": {"avg": 15, "valid_days": 2, "peak": None, "sample_minutes": None},
        "memory": {"avg": 9, "valid_days": 1, "peak": None, "sample_minutes": None},
    }


def test_duplicate_machine_ids_require_matching_region_and_cluster_for_summary(client, engine):
    insert(engine, cluster_id="cls-a", resource_class="tke_native")
    insert(engine, usage_date="2026-11-23", cluster_id="cls-b", resource_class="tke_native", cpu_peak_percent=100)
    insert(engine, usage_date="2026-11-22", region="ap-shanghai", cluster_id="cls-a", cpu_peak_percent=100)
    params = {"machine_id": "ins-example", "page_size": 1}
    for scope in ({}, {"region": "ap-beijing"}, {"cluster_id": "cls-a"}):
        payload = client.get("/api/v1/utilization/daily", params={**params, **scope}).json()
        assert payload["interval_summary"] == {"reason": "ambiguous_machine"}
        assert payload["has_more"] is True and len(payload["items"]) == 1
    payload = client.get("/api/v1/utilization/daily", params={
        **params, "region": "ap-beijing", "cluster_id": "cls-a",
    }).json()
    assert payload["has_more"] is False
    summary = payload["interval_summary"]
    assert summary["cluster_id"] == payload["items"][0]["cluster_id"] == "cls-a"
    assert summary["metrics"] == payload["items"][0]["metrics"]
    payload = client.get("/api/v1/utilization/daily", params={**params, "resource_class": "cvm"}).json()
    assert payload["interval_summary"]["region"] == payload["items"][0]["region"] == "ap-shanghai"


def test_duplicate_machine_ids_on_one_day_keep_database_pagination(client, engine):
    for region in ("ap-beijing", "ap-shanghai"):
        insert(engine, region=region)
    params = {"machine_id": "ins-example", "page_size": 1,
              "start_date": NOW.date(), "end_date": NOW.date()}
    for page, region, has_more in ((1, "ap-beijing", True), (2, "ap-shanghai", False)):
        payload = client.get("/api/v1/utilization/daily", params={**params, "page": page}).json()
        assert payload["interval_summary"] == {"reason": "ambiguous_machine"}
        assert [item["region"] for item in payload["items"]] == [region]
        assert payload["has_more"] is has_more


def test_invalid_off_page_machine_data_withholds_only_the_interval_summary(client, engine):
    insert(engine)
    insert(engine, usage_date="2026-11-23", cpu=machine_metric(total=-1))
    payload = client.get("/api/v1/utilization/daily?machine_id=ins-example&page_size=1").json()
    assert payload["interval_summary"] == {"reason": "invalid_data"}
    assert payload["has_more"] is True and len(payload["items"]) == 1


def test_machine_report_weights_minutes_per_machine_and_votes_per_observed_machine(client, engine):
    identity = {"machine_id": "np-same", "cluster_id": "cls-a", "resource_class": "tke_native"}
    insert(engine, **identity, usage_date="2026-11-16", cpu=machine_metric(80, 2, 75))
    insert(engine, **identity, usage_date="2026-11-22", cpu=machine_metric(120, 6, 70))
    insert(engine, **{**identity, "cluster_id": "cls-b"}, usage_date="2026-11-22",
           cpu=machine_metric(0, 100, 0), memory=machine_metric(50, 1, 50))
    insert(engine, **identity, region="ap-shanghai", usage_date="2026-11-21",
           cpu=MISSING_MACHINE_METRIC, memory=machine_metric(0, 100, 0))
    insert(engine, usage_date="2026-11-16", account_id="different-account")
    insert(engine, usage_date="2026-11-15")
    insert(engine, usage_date="2026-11-23")
    queries_run = []

    def record(_conn, _cursor, statement, *_args):
        queries_run.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        response = client.get(MACHINE_REPORT_PATH, params={"start_date": "2026-11-16", "end_date": "2026-11-22"})
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert response.status_code == 200
    assert response.json() == {
        "available": True, "configured": True, "version": 3, "account_id": queries.ACCOUNT_ID,
        "timezone": "Asia/Shanghai", "start_date": "2026-11-16", "end_date": "2026-11-22",
        "metrics": {"cpu": {"avg": 12.5, "machines": 2}, "memory": {"avg": 25, "machines": 2}},
        "daily_trend": [
            {"usage_date": "2026-11-16", "metrics": {
                "cpu": {"avg": 40, "sample_minutes": 2, "machines": 1},
                "memory": {"avg": None, "sample_minutes": 0, "machines": 0},
            }},
            {"usage_date": "2026-11-21", "metrics": {
                "cpu": {"avg": None, "sample_minutes": 0, "machines": 0},
                "memory": {"avg": 0, "sample_minutes": 100, "machines": 1},
            }},
            {"usage_date": "2026-11-22", "metrics": {
                "cpu": {"avg": pytest.approx(120 / 106), "sample_minutes": 106, "machines": 2},
                "memory": {"avg": 50, "sample_minutes": 1, "machines": 1},
            }},
        ],
        "items": [
            {**identity, "region": "ap-beijing", "status": "thin", "metrics": {
                "cpu": {"avg": 25, "peak": 75, "sample_minutes": 8},
                "memory": {"avg": None, "peak": None, "sample_minutes": 0},
            }},
            {**identity, "region": "ap-beijing", "cluster_id": "cls-b", "status": "thin", "metrics": {
                "cpu": {"avg": 0, "peak": 0, "sample_minutes": 100},
                "memory": {"avg": 50, "peak": 50, "sample_minutes": 1},
            }},
            {**identity, "region": "ap-shanghai", "status": "thin", "metrics": {
                "cpu": {"avg": None, "peak": None, "sample_minutes": 0},
                "memory": {"avg": 0, "peak": 0, "sample_minutes": 100},
            }},
        ],
    }
    assert len(queries_run) == 3  # Configuration and two grouped queries, not one per machine or date.
    assert "GROUP BY region,cluster_id,machine_id" in queries_run[1]
    assert "GROUP BY usage_date" in queries_run[2]


@pytest.mark.parametrize("utc_time,expected", [
    ("2026-11-22T15:59:59+00:00", ("2026-10-24", "2026-11-22")),
    ("2026-11-22T16:00:00+00:00", ("2026-10-25", "2026-11-23")),
])
def test_machine_report_defaults_to_30_beijing_dates_including_today(client, monkeypatch, utc_time, expected):
    monkeypatch.setattr(queries, "utc_now", lambda: datetime.fromisoformat(utc_time))
    payload = client.get(MACHINE_REPORT_PATH).json()
    assert (payload["start_date"], payload["end_date"]) == expected
    status = client.get("/api/v1/utilization/status").json()
    assert status["machine_report_window"] == dict(zip(("start_date", "end_date"), expected, strict=True))
    assert payload["items"] == payload["daily_trend"] == []
    assert payload["metrics"] == {metric: {"avg": None, "machines": 0} for metric in queries.METRICS}


@pytest.mark.parametrize("start,end", [("2026-10-25", "2026-11-24"), ("2025-11-25", "2025-11-25")])
def test_machine_report_accepts_31_inclusive_days_and_oldest_retained_date(client, engine, start, end):
    insert(engine, usage_date=start)
    payload = client.get(MACHINE_REPORT_PATH, params={"start_date": start, "end_date": end}).json()
    assert payload["available"] is True and len(payload["items"]) == 1
    assert (payload["start_date"], payload["end_date"]) == (start, end)


@pytest.mark.parametrize("pattern,expected", [
    ("HHHLL--", "load"),  # Inclusive 85% peak, 65% mean, and 60 qualifying minutes.
    ("PPPAAAL", "load"),  # The mean and peak evidence can come from different days/metrics.
    ("PPPLLLL", "spike"), ("RRRLLLL", "spike"),
    ("PPRRLLL", "keep"),  # Cannot combine CPU and memory counts to reach three peak days.
    ("HHHLLxx-", "thin"), ("LLLL---", "thin"), ("LLLLLLL---", "low"),
    ("PPxLLLL", "keep"), ("PPyLLLL", "keep"),  # Both metrics need 60 minutes on a qualifying day.
    ("LLLLB--", "low"),  # Exactly 80% of qualified days is sufficient.
    ("LLLBM--", "keep"),  # CPU 25% and memory 40% are excluded by the strict low bounds.
    ("LLLLLx-", "keep"),  # An unqualified day's saved high peak still rules out low.
    ("L", "low"), ("LL", "low"), ("HH", "keep"),
])
def test_machine_report_screening_status(client, engine, pattern, expected):
    low_cpu, low_memory = machine_metric(1200, 60, 24), machine_metric(1200, 60, 39)
    pairs = {
        "L": (low_cpu, low_memory),
        "H": (machine_metric(3900, 60, 85), low_memory),
        "P": (machine_metric(1200, 60, 85), low_memory),
        "R": (low_cpu, machine_metric(1200, 60, 85)),
        "A": (low_cpu, machine_metric(3900, 60, 65)),
        "B": (machine_metric(1200, 60, 25), low_memory),
        "M": (low_cpu, machine_metric(1200, 60, 40)),
        "x": (machine_metric(1180, 59, 85), low_memory),
        "y": (machine_metric(1200, 60, 85), machine_metric(1180, 59, 39)),
    }
    start = date(2026, 11, 15)
    for offset, evidence in enumerate(pattern):
        if evidence != "-":
            cpu, memory = pairs[evidence]
            insert(engine, usage_date=(start + timedelta(days=offset)).isoformat(), cpu=cpu, memory=memory)
    result = client.get(MACHINE_REPORT_PATH, params={
        "start_date": start, "end_date": start + timedelta(days=len(pattern) - 1),
    }).json()
    assert result["items"][0]["status"] == expected


def test_machine_report_limits_identities_not_daily_facts_and_never_returns_partial_kpis(client, engine, monkeypatch):
    monkeypatch.setattr(queries, "MACHINE_REPORT_LIMIT", 2)
    for day in ("2026-11-16", "2026-11-17", "2026-11-18"):
        insert(engine, usage_date=day)
    insert(engine, usage_date="2026-11-16", machine_id="ins-second")
    assert len(client.get(MACHINE_REPORT_PATH).json()["items"]) == 2
    insert(engine, usage_date="2026-11-16", machine_id="ins-third")
    payload = client.get(MACHINE_REPORT_PATH).json()
    assert payload["available"] is False and payload["reason"] == "report_too_large"
    assert payload["row_limit"] == 2 and payload["items"] == [] and "metrics" not in payload


@pytest.mark.parametrize("invalid", [
    {"cpu_percent_sum": -1}, {"cpu_percent_sum": None}, {"cpu_percent_sum": "bad"},
    {"cpu_sample_minutes": 0}, {"cpu_sample_minutes": -1},
    {"cpu_peak_percent": None}, {"cpu_peak_percent": -1}, {"cpu_peak_percent": float("inf")},
    {"cpu_percent_sum": 0, "cpu_sample_minutes": 0, "cpu_peak_percent": 0},
    {"resource_class": "tke_native"},
])
def test_machine_report_invalid_daily_rows_cannot_be_masked_by_aggregates(client, engine, invalid):
    insert(engine, usage_date="2026-11-16")
    insert(engine, usage_date="2026-11-17", **invalid)
    payload = client.get(MACHINE_REPORT_PATH).json()
    assert payload["available"] is False and payload["reason"] == "invalid_data"
    assert payload["items"] == [] and "metrics" not in payload


def test_tencent_native_daily_means_render_and_mix_with_legacy_minute_facts(client, engine):
    def native(avg):
        return machine_metric(avg, -1, None)

    insert(engine, machine_id="mixed", usage_date="2026-11-21", cpu=machine_metric(200, 10, 65))
    insert(engine, machine_id="mixed", usage_date="2026-11-22", cpu=native(0), memory=native(20))
    insert(engine, machine_id="legacy", usage_date="2026-11-22", cpu=machine_metric(2400, 80, 80))
    insert(engine, machine_id="native-memory-only", usage_date="2026-11-22", cpu=MISSING_MACHINE_METRIC, memory=native(40))
    insert(engine, machine_id="empty", usage_date="2026-11-23", cpu=MISSING_MACHINE_METRIC)
    params = {"start_date": "2026-11-21", "end_date": "2026-11-23"}
    report = client.get(MACHINE_REPORT_PATH, params=params).json()
    assert report["available"] and report["uses_native_daily"]
    assert report["metrics"] == {"cpu": {"avg": 20, "machines": 2}, "memory": {"avg": 30, "machines": 2}}
    items = {row["machine_id"]: row for row in report["items"]}
    assert set(items) == {"mixed", "legacy", "native-memory-only"}
    mixed = items["mixed"]
    assert mixed["status"] == "thin"
    assert mixed["metrics"]["cpu"] == {"avg": 10, "peak": None, "sample_minutes": None, "valid_days": 2}
    assert items["legacy"]["metrics"]["cpu"] == {"avg": 30, "peak": 80, "sample_minutes": 80}
    assert [row["usage_date"] for row in report["daily_trend"]] == ["2026-11-21", "2026-11-22"]
    assert [row["metrics"]["cpu"] for row in report["daily_trend"]] == [
        {"avg": 20, "machines": 1, "sample_minutes": 10}, {"avg": 15, "machines": 2, "sample_minutes": None},
    ]
    detail = client.get("/api/v1/utilization/daily", params={**params, "machine_id": "mixed"}).json()
    assert detail["interval_summary"]["metrics"] == mixed["metrics"]
    assert detail["items"][0]["metrics"]["cpu"] == {"avg": 0, "peak": None, "sample_minutes": None}
    assert detail["items"][1]["metrics"]["cpu"] == {"avg": 20, "peak": 65, "sample_minutes": 10}
    sorted_detail = client.get("/api/v1/utilization/daily", params={**params, "sort_by": "cpu_avg"}).json()
    assert [row["machine_id"] for row in sorted_detail["items"][:3]] == ["legacy", "mixed", "mixed"]


@pytest.mark.parametrize("avg,count,peak", [(101, -1, None), (2, -1, 3), (2, -2, None)])
def test_malformed_tencent_native_daily_mean_still_fails_closed(client, engine, avg, count, peak):
    insert(engine, cpu=machine_metric(avg, count, peak))
    assert client.get(MACHINE_REPORT_PATH).json()["reason"] == "invalid_data"
    assert client.get("/api/v1/utilization/daily").json()["reason"] == "invalid_data"


def test_aws_daily_statistics_remain_cpu_only_and_account_scoped(client, engine, monkeypatch):
    account_id = queries.AWS_ACCOUNT_ID
    scope = {"account_id": account_id, "resource_class": "ec2", "region": "us-west-2"}
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO cost_job_state VALUES (:key,:state)"), {
            "key": queries.AWS_STATE_KEY, "state": json.dumps({"2026-11-23": "2026-11-24T05:00:00+00:00"}),
        })
    insert(engine, **scope, machine_id="i-a", usage_date="2026-11-22", cpu=machine_metric(10, 0, 60))
    insert(engine, **scope, machine_id="i-a", usage_date="2026-11-23", cpu=machine_metric(30, 75, 45))
    insert(engine, **scope, machine_id="i-b", usage_date="2026-11-23", cpu=machine_metric(0, 1440, 0))
    insert(engine, **scope, machine_id="i-placeholder", cpu=machine_metric(0, 1, None))
    insert(engine, machine_id="i-a", usage_date="2026-11-23")
    options = {"account_id": account_id}
    status = client.get("/api/v1/utilization/status", params=options).json()
    assert status["configured"] and status["vendor"] == "aws" and status["account_id"] == account_id
    assert status["latest_machine_usage_date"] == "2026-11-23"  # Placeholder on the next day.
    assert [account["account_id"] for account in status["accounts"]] == [queries.ACCOUNT_ID, account_id, AZURE_ACCOUNT_ID]
    assert {"task_backlog", "workload_window", "healthy"}.isdisjoint(status)
    workload = client.get("/api/v1/utilization/daily", params={**options, "kind": "workload"}).json()
    assert workload["reason"] == "pod_collection_disabled" and workload["account_id"] == account_id

    report = client.get(MACHINE_REPORT_PATH, params=options).json()
    assert report["account_id"] == account_id
    assert report["metrics"] == {"cpu": {"avg": 10, "machines": 2}, "memory": {"avg": None, "machines": 0}}
    assert [(row["usage_date"], row["metrics"]["cpu"]) for row in report["daily_trend"]] == [
        ("2026-11-22", {"avg": 10, "machines": 1, "sample_minutes": None}),
        ("2026-11-23", {"avg": 15, "machines": 2, "sample_minutes": None}),
    ]
    daily = client.get("/api/v1/utilization/daily", params={**options, "machine_id": "i-a",
                                                          "resource_class": "ec2"}).json()
    assert daily["items"][0]["metrics"] == {
        "cpu": {"avg": 30, "peak": 45, "sample_minutes": 75, "observed_days": 1},
        "memory": {"avg": None, "peak": None, "sample_minutes": None},
    }
    assert daily["interval_summary"]["metrics"]["cpu"] == {
        "avg": 20, "peak": 60, "sample_minutes": None, "observed_days": 2,
    }
    assert report["items"][0]["metrics"] == daily["interval_summary"]["metrics"]
    assert report["items"][0]["status"] is None
    assert [row["machine_id"] for row in client.get(MACHINE_REPORT_PATH).json()["items"]] == ["i-a"]

    with monkeypatch.context() as patch:
        patch.setattr(queries, "AWS_MACHINE_REPORT_LIMIT", 1)
        oversized = client.get(MACHINE_REPORT_PATH, params=options).json()
        assert oversized["reason"] == "report_too_large" and oversized["row_limit"] == 1
        assert oversized["items"] == [] and "daily_trend" not in oversized

    insert(engine, **scope, machine_id="i-bad", cpu=machine_metric(80, 0, 50))
    assert client.get(MACHINE_REPORT_PATH, params=options).json()["reason"] == "invalid_data"
    assert client.get("/api/v1/utilization/daily", params={**options, "machine_id": "i-bad"}).json()["reason"] == "invalid_data"


def test_aws_billed_placeholder_is_visible_in_detail_but_not_a_cpu_observation(client, engine):
    account = queries.AWS_ACCOUNT_ID
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO cost_job_state VALUES (:key,:state)"),
                           {"key": queries.AWS_STATE_KEY, "state": '{"configured":true}'})
    insert(engine, account_id=account, resource_class="ec2", region="us-west-2", machine_id="i-awaiting",
           cpu=machine_metric(0, 1, None))
    detail = client.get("/api/v1/utilization/daily", params={"account_id": account}).json()
    assert detail["available"]
    assert detail["items"][0]["metrics"]["cpu"] == {
        "avg": None, "peak": None, "sample_minutes": 1, "observed_days": 0,
    }
    report = client.get(MACHINE_REPORT_PATH, params={"account_id": account}).json()
    assert report["available"] and report["items"] == [] and report["daily_trend"] == []


@pytest.mark.parametrize("minutes", [-1, 1.5, 1441, "bad"])
def test_unified_aws_detail_and_report_reject_invalid_billing_minutes(client, engine, minutes):
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO cost_job_state VALUES (:key,:state)"),
                           {"key": queries.AWS_STATE_KEY, "state": '{"configured":true}'})
    insert(engine, account_id=queries.AWS_ACCOUNT_ID, resource_class="ec2", region="us-west-2",
           machine_id="i-invalid-duration", cpu=machine_metric(12.28, minutes, 31.31))
    for path in ("/api/v1/utilization/daily", MACHINE_REPORT_PATH):
        payload = client.get(path, params={"account_id": queries.AWS_ACCOUNT_ID}).json()
        assert not payload["available"] and payload["reason"] == "invalid_data", (path, payload)


def test_machine_report_ignores_empty_machine_days_without_hiding_observed_zero(client, engine):
    empty = MISSING_MACHINE_METRIC
    insert(engine, machine_id="ins-no-observations", usage_date="2026-11-22", cpu=empty, memory=empty)
    insert(engine, machine_id="ins-no-observations", usage_date="2026-11-23", cpu=empty, memory=empty)
    insert(engine, machine_id="ins-observed-zero", usage_date="2026-11-22", cpu=machine_metric(0, 100, 0), memory=empty)
    insert(engine, machine_id="ins-observed-zero", usage_date="2026-11-23", cpu=empty, memory=empty)
    report = client.get(MACHINE_REPORT_PATH, params={"start_date": "2026-11-22", "end_date": "2026-11-23"}).json()
    assert report["available"] is True
    assert [row["machine_id"] for row in report["items"]] == ["ins-observed-zero"]
    assert report["metrics"]["cpu"] == {"avg": 0, "machines": 1}
    assert [row["usage_date"] for row in report["daily_trend"]] == ["2026-11-22"]
    assert report["daily_trend"][0]["metrics"]["cpu"] == {"avg": 0, "machines": 1, "sample_minutes": 100}


def test_generic_workload_groups_sum_integrals_not_percentages(client, engine):
    labels = json.dumps({"repo": "pingcap/tidb", "job": "build"})
    insert(engine, "workload", labels_json=labels, expected_pod_minutes=4,
           cpu=workload_metric(10, 20, 2), memory=workload_metric(0, 0, 0))
    insert(engine, "workload", labels_json=labels, usage_date="2026-11-16", expected_pod_minutes=8,
           cpu=workload_metric(9, 180, 7), memory=workload_metric(20, 40, 4))
    insert(engine, "workload", labels_json=json.dumps({"repo": "pingcap/tidb"}))
    insert(engine, "workload", labels_json=json.dumps({"repo": "pingcap/tidb", "job": "expired"}),
           usage_date="2026-11-15")
    insert(engine, "workload", labels_json=labels, account_id="other-account")
    params = {"kind": "workload", "group_by": "job", "label_key": "repo", "label_value": "pingcap/tidb"}
    payload = client.get("/api/v1/utilization/daily", params=params).json()
    assert len(payload["items"]) == 2
    assert payload["items"][0]["group_value"] is None  # Unlabeled work is not discarded.
    assert payload["items"][1] == {
        "group_value": "build", "metrics": {
            "cpu": {"avg": 9.5, "coverage": 0.75},  # Not mean(50%, 5%).
            "memory": {"avg": 50, "coverage": 4 / 12},
        },
    }
    total = client.get("/api/v1/utilization/daily?kind=workload").json()["items"]
    assert len(total) == 1 and total[0]["metrics"]["cpu"]["avg"] == pytest.approx(100 * 69 / 400)
    first = client.get("/api/v1/utilization/daily", params={**params, "page_size": 1}).json()
    assert first["has_more"] is True
    second = client.get("/api/v1/utilization/daily", params={**params, "page_size": 1, "page": 2}).json()
    assert second["items"][0]["group_value"] == "build" and second["has_more"] is False


def test_business_label_values_and_json_paths_are_bound(client, engine):
    value = "' OR 1=1 --"
    insert(engine, "workload", labels_json=json.dumps({"test_project": value, "test_plan": "nightly"}))
    insert(engine, "workload")
    reads = []

    def record(_conn, _cursor, statement, params, *_args):
        reads.append((statement, params))

    event.listen(engine, "before_cursor_execute", record)
    try:
        payload = client.get("/api/v1/utilization/daily", params={
            "kind": "workload", "label_key": "test_project", "label_value": value, "group_by": "test_plan",
        }).json()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(payload["items"]) == 1
    assert payload["items"][0]["group_value"] == "nightly"
    assert payload["items"][0]["metrics"]["cpu"] == {"avg": 25, "coverage": 4 / 6}
    sql, params = reads[-1]
    assert value not in sql and 'test_project' not in sql
    assert value in params and '$."test_project"' in params


def test_workload_unmatched_minutes_and_measured_zero_are_distinct(client, engine):
    # Unknown or zero requests produce no matched integrals, but still contribute expected minutes.
    insert(engine, "workload", cpu=workload_metric(0, 0, 0), memory=workload_metric(0, 200, 4))
    metrics = client.get("/api/v1/utilization/daily?kind=workload").json()["items"][0]["metrics"]
    assert metrics == {"cpu": {"avg": None, "coverage": 0}, "memory": {"avg": 0, "coverage": 4 / 6}}


def test_missing_machine_metric_is_not_invented_zero(client, engine):
    assert client.get("/api/v1/utilization/daily").json()["items"] == []
    insert(engine, cpu=MISSING_MACHINE_METRIC, memory=machine_metric(0, 1, 0))
    row = client.get("/api/v1/utilization/daily").json()["items"][0]
    assert row["metrics"] == {
        "cpu": {"avg": None, "peak": None, "sample_minutes": 0},
        "memory": {"avg": 0, "peak": 0, "sample_minutes": 1},
    }


def test_null_workload_integrals_fail_closed(client, engine):
    insert(engine, "workload", cpu=workload_metric(used=None), usage_date="2026-11-23")
    insert(engine, "workload")
    payload = client.get("/api/v1/utilization/daily?kind=workload").json()
    assert payload["reason"] == "invalid_data" and payload["items"] == []


def test_mysql_json_filter_expression_is_bound(client, engine, monkeypatch):
    # Exercise the production JSON_UNQUOTE branch offline with an equivalent SQLite function.
    with engine.connect() as connection:
        connection.connection.driver_connection.create_function("JSON_UNQUOTE", 1, lambda value: value)
    monkeypatch.setattr(engine.dialect, "name", "mysql")
    # Do not send MySQL's date arithmetic to SQLite in this JSON-specific test.
    monkeypatch.setattr(queries, "_workload_partial", lambda *_args: False)
    insert(engine, "workload")
    payload = client.get("/api/v1/utilization/daily", params={
        "kind": "workload", "label_key": "service", "label_value": "build",
    }).json()
    assert payload["available"] is True and len(payload["items"]) == 1


def test_workload_scan_fail_closed_without_partial_totals(client, engine, monkeypatch):
    assert queries.WORKLOAD_ROW_LIMIT == 10_000
    monkeypatch.setattr(queries, "WORKLOAD_ROW_LIMIT", 2)
    for job in ("compile", "unit", "integration"):
        insert(engine, "workload", labels_json=json.dumps({"job": job}))
    payload = client.get("/api/v1/utilization/daily?kind=workload").json()
    assert payload["reason"] == "query_too_large" and payload["items"] == []
    assert payload["row_limit"] == 2


@pytest.mark.parametrize("bad_labels", ["invalid-json", "[]", '{"service":123}'])
def test_invalid_stored_labels_fail_closed(client, engine, bad_labels):
    insert(engine, "workload", labels_json=bad_labels)
    payload = client.get("/api/v1/utilization/daily?kind=workload&group_by=service").json()
    assert payload["reason"] == "invalid_data" and payload["items"] == []


def test_negative_or_overmatched_workload_facts_fail_closed(client, engine):
    insert(engine, "workload", cpu=workload_metric(used=-1))
    assert client.get("/api/v1/utilization/daily?kind=workload").json()["reason"] == "invalid_data"
    with engine.begin() as connection:
        connection.execute(text("UPDATE workload_utilization_daily SET cpu_used=0, cpu_matched_pod_minutes=7"))
    assert client.get("/api/v1/utilization/daily?kind=workload").json()["reason"] == "invalid_data"


def test_nonfinite_peaks_or_overflowed_ratios_fail_closed(client, engine):
    insert(engine, cpu_peak_percent=float("inf"))
    assert client.get("/api/v1/utilization/daily").json()["reason"] == "invalid_data"
    insert(engine, "workload", cpu=workload_metric(used=1e308, requested=1e-308))
    assert client.get("/api/v1/utilization/daily?kind=workload").json()["reason"] == "invalid_data"


def test_status_uses_v3_guard_active_contexts_backlog_and_latest_machine_usage_day(client, engine):
    insert(engine, usage_date="2026-11-21")
    insert(engine, usage_date="2026-11-20")
    insert(engine, account_id="other-account")
    insert(engine, usage_date="2026-11-25")
    insert(engine, "workload")
    with engine.begin() as connection:
        for closed, expires, account in ((None, "2026-11-25", queries.ACCOUNT_ID),
                                         ("2026-11-24", "2026-11-25", queries.ACCOUNT_ID),
                                         (None, "2026-11-23", queries.ACCOUNT_ID),
                                         (None, "2026-11-25", "other")):
            connection.execute(text("INSERT INTO pod_utilization_context "
                                    "(account_id,closed_at,expires_at) VALUES (:a,:c,:e)"),
                               {"a": account, "c": closed, "e": expires})
        for index, status in enumerate(("pending", "retry", "running", "done", "expired")):
            connection.execute(text("INSERT INTO utilization_task (id,account_id,status,deadline_at) "
                                    "VALUES (:id,:a,:s,'2026-11-25')"),
                               {"id": str(index), "a": queries.ACCOUNT_ID, "s": status})
        connection.execute(text("INSERT INTO utilization_task (id,account_id,status,deadline_at) "
                                "VALUES ('past',:a,'retry','2026-11-23')"), {"a": queries.ACCOUNT_ID})
    payload = client.get("/api/v1/utilization/status").json()
    assert payload["version"] == 3 and payload["configured"] is True and payload["healthy"] is True
    assert payload["active_contexts"] == 1
    assert payload["task_backlog"] == {"pending": 1, "running": 1, "retry": 1}
    assert payload["latest_machine_usage_date"] == "2026-11-21"
    assert payload["pod_collection_enabled"] is True and payload["workload_history_available"] is True
    assert payload["maintenance_stale"] is False
    assert payload["label_keys"] == ["repo", "job", "test_project", "test_plan", "environment", "project", "service"]
    assert {"latest_cutoff", "workload_cutoff", "stale"}.isdisjoint(payload)
    assert payload["machine_window"] == {"start_date": "2025-11-25", "end_date": "2026-11-24"}
    assert payload["workload_window"]["start_date"] == "2026-11-16"
    assert "contracts" not in payload and "scope" not in payload and "payload_json" not in payload
    configure(engine, paused=True, pause_reasons=["budget"])
    payload = client.get("/api/v1/utilization/status").json()
    assert payload["reason"] == "unhealthy" and payload["paused"] is True
    assert payload["pause_reasons"] == ["budget"]


def test_machine_only_source_works_without_pod_tables_or_status(client, engine):
    configure(engine, pod_collection_enabled=False)
    insert(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE workload_utilization_daily"))
        connection.execute(text("DROP TABLE pod_utilization_context"))
        connection.execute(text("INSERT INTO utilization_task (id,account_id,status,deadline_at,kind) "
                                "VALUES ('pod',:a,'retry','2026-11-25','pod'),"
                                "('machine',:a,'pending','2026-11-25','machine')"), {"a": queries.ACCOUNT_ID})
    status = client.get("/api/v1/utilization/status").json()
    assert status["healthy"] is True and status["latest_machine_usage_date"] == "2026-11-24"
    assert status["pod_collection_enabled"] is False and status["workload_history_available"] is False
    assert status["pod_collection_stopped"] is False and status["workload_draining"] is False
    assert {"workload_window", "active_contexts", "label_keys"}.isdisjoint(status)
    assert status["task_backlog"] == {"pending": 1, "running": 0, "retry": 0}
    assert client.get("/api/v1/utilization/daily").json()["available"] is True
    assert client.get(MACHINE_REPORT_PATH).json()["available"] is True
    response = client.get("/api/v1/utilization/daily?kind=workload").json()
    assert response["reason"] == "pod_collection_disabled" and "partial" not in response


@pytest.mark.parametrize("unsettled", ["task", "tail"])
def test_disabled_pod_collection_can_read_retained_history_and_caps_partial_at_stop(client, engine, unsettled):
    configure(engine, pod_collection_enabled=False, pod_stop_at="2026-11-24T04:10:30Z")
    insert(engine, "workload")
    add_unsettled(engine, unsettled, "2026-11-24 04:10:00.000000", "2026-11-24 04:30:00.000000")
    status = client.get("/api/v1/utilization/status").json()
    assert status["pod_collection_enabled"] is False and status["workload_history_available"] is True
    assert "active_contexts" not in status and "workload_window" in status
    path = "/api/v1/utilization/daily?kind=workload&label_key=service&label_value=build"
    payload = client.get(path).json()
    assert payload["items"][0]["metrics"]["cpu"] == {"avg": 25, "coverage": 4 / 6}
    assert payload["partial"] is False
    add_unsettled(engine, unsettled, "2026-11-24 04:09:00.000000", "2026-11-24 04:10:00.000000")
    assert client.get(path).json()["partial"] is True
    # The settled fact is physically present, but has aged out of the serving window.
    with engine.begin() as connection:
        connection.execute(text("UPDATE workload_utilization_daily SET usage_date='2026-11-15'"))
        if unsettled == "task":
            connection.execute(text("UPDATE utilization_task SET status='done' WHERE window_end<='2026-11-24 04:10:30'"))
        else:
            connection.execute(text("UPDATE pod_utilization_context SET planned_until=observed_until"))
    status = client.get("/api/v1/utilization/status").json()
    assert status["workload_history_available"] is False and status["workload_draining"] is False
    assert status["pod_collection_stopped"] is True
    assert client.get(path).json()["reason"] == "pod_collection_disabled"


@pytest.mark.parametrize("unsettled,end", [("task", "04:10:00"), ("tail", "04:30:00")])
def test_stopped_workload_drains_before_the_first_fact(client, engine, unsettled, end):
    configure(engine, pod_collection_enabled=False, pod_stop_at="2026-11-24T04:10:30Z")
    add_unsettled(engine, unsettled, "2026-11-24 04:00:00.000000", f"2026-11-24 {end}.000000")
    path = "/api/v1/utilization/daily?kind=workload&label_key=service&label_value=build"
    result = client.get(path).json()
    assert result["available"] is True and result["partial"] is True and result["items"] == []
    status = client.get("/api/v1/utilization/status").json()
    assert status["pod_collection_enabled"] is False and status["pod_collection_stopped"] is True
    assert status["workload_draining"] is True and status["workload_history_available"] is False
    assert status["task_backlog"]["pending"] == (1 if unsettled == "task" else 0)
    assert status["workload_window"] == status["default_window"] and "service" in status["label_keys"]
    other_day = client.get(path + "&start_date=2026-11-23&end_date=2026-11-23").json()
    assert other_day["available"] is True and other_day["partial"] is False and other_day["items"] == []
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM utilization_task"))
        connection.execute(text("DELETE FROM pod_utilization_context"))
    insert(engine, "workload")
    status = client.get("/api/v1/utilization/status").json()
    assert status["workload_history_available"] is True and status["workload_draining"] is False
    result = client.get(path).json()
    assert result["available"] is True and result["partial"] is False and len(result["items"]) == 1


def test_stopped_workload_ignores_out_of_scope_or_unconfirmed_work(client, engine):
    configure(engine, pod_collection_enabled=False, pod_stop_at="2026-11-24T04:10:30Z")
    for unsettled in ("task", "tail"):
        # Nov 15 Beijing is out of retention; absence of whole minutes around the cutoff is not work.
        add_unsettled(engine, unsettled, "2026-11-15 15:50:00.000000", "2026-11-15 16:00:00.000000")
        add_unsettled(engine, unsettled, "2026-11-24 04:10:00.000000", "2026-11-24 04:30:00.000000")
        add_unsettled(engine, unsettled, "2026-11-24 04:00:00.000000", "2026-11-24 04:10:00.000000",
                      account="other")
    add_unsettled(engine, "task", "2026-11-24 04:09:00.000000", "2026-11-24 04:11:00.000000")
    add_unsettled(engine, "tail", "2026-11-24 04:09:01.000000", "2026-11-24 04:11:00.000000")
    status = client.get("/api/v1/utilization/status").json()
    assert status["pod_collection_stopped"] is True and status["workload_draining"] is False
    assert "workload_window" not in status
    assert client.get("/api/v1/utilization/daily?kind=workload").json()["reason"] == "pod_collection_disabled"


@pytest.mark.parametrize("cutoff", [None, "not a date", "2026-11-24T04:10:30", "2026-11-24T12:10:30+08:00"])
def test_pod_drain_requires_a_trusted_cutoff(client, engine, cutoff):
    configure(engine, pod_collection_enabled=False, pod_stop_at=cutoff)
    add_unsettled(engine, "task", "2026-11-24 04:00:00.000000", "2026-11-24 04:10:00.000000")
    status = client.get("/api/v1/utilization/status").json()
    assert status["pod_collection_stopped"] is False and status["workload_draining"] is False
    assert client.get("/api/v1/utilization/daily?kind=workload").json()["reason"] == "pod_collection_disabled"


def test_workload_partial_requires_a_whole_minute_and_not_future_or_other_account(client, engine):
    configure(engine, pod_stop_at="2026-11-22T04:10:30Z")  # An old stop doesn't cap a reopened source.
    path = "/api/v1/utilization/daily?kind=workload&start_date=2026-11-24&end_date=2026-11-24"
    status = client.get("/api/v1/utilization/status").json()
    assert status["pod_collection_enabled"] is True and status["workload_history_available"] is False
    assert status["pod_collection_stopped"] is False and status["workload_draining"] is False
    add_unsettled(engine, "tail", "2026-11-24 04:00:01.000000", "2026-11-24 04:01:59.999999")
    add_unsettled(engine, "tail", "2026-11-24 05:00:00.000000", "2026-11-24 05:10:00.000000")
    add_unsettled(engine, "task", "2026-11-24 04:00:00.000000", "2026-11-24 04:01:00.000000", account="other")
    add_unsettled(engine, "task", "2026-11-23 15:59:00.000000", "2026-11-23 16:00:00.000000")
    payload = client.get(path).json()
    assert payload["available"] is True and payload["items"] == [] and payload["partial"] is False
    add_unsettled(engine, "task", "2026-11-23 15:58:00.000000", "2026-11-23 16:01:00.000000")
    assert client.get(path).json()["partial"] is True


@pytest.mark.parametrize("extra", [
    {"version": 1}, {"version": 2}, {"contracts": {}}, {"scope": {}}, {"scope": {"account_id": "other"}},
])
def test_legacy_or_incomplete_guard_cannot_configure_v3(client, engine, extra):
    configure(engine, **extra)
    payload = client.get("/api/v1/utilization/status").json()
    assert payload["configured"] is False and payload["reason"] == "unconfigured"
    assert client.get("/api/v1/utilization/daily").json()["reason"] == "unconfigured"
    report = client.get(MACHINE_REPORT_PATH).json()
    assert report["reason"] == "unconfigured" and report["configured"] is False


@pytest.mark.parametrize("maintenance", [None, "bad", "2026-11-23T00:00:00Z"])
def test_status_missing_or_stale_maintenance_is_unhealthy(client, engine, maintenance):
    configure(engine, maintenance_at=maintenance)
    payload = client.get("/api/v1/utilization/status").json()
    assert payload["reason"] == "unhealthy" and payload["maintenance_stale"] is True
    assert payload["latest_machine_usage_date"] is None


@pytest.mark.parametrize("path,params", [
    ("daily", {"page": 1001}), ("daily", {"page_size": 0}), ("daily", {"kind": "person"}),
    ("daily", {"scope": "job"}), ("daily", {"repo": "org/repo"}),
    ("daily", {"job_name": "stable"}), ("daily", {"owner": "someone"}),
    ("daily", {"start_date": "2026-11-16"}),
    ("daily", {"start_date": "2026-11-24", "end_date": "2026-11-25"}),
    ("daily", {"start_date": "2026-11-24", "end_date": "2026-11-23"}),
    ("daily", {"start_date": "0001-01-01", "end_date": "2026-11-23"}),
    ("daily", {"start_date": "2020-01-01", "end_date": "2020-01-01"}),
    ("daily", {"kind": "workload", "start_date": "2026-11-15", "end_date": "2026-11-24"}),
    ("daily", {"kind": "workload", "machine_id": "node"}),
    ("daily", {"kind": "workload", "cluster_id": "cls-a"}),
    ("daily", {"cluster_id": "x" * 513}),
    ("daily", {"kind": "machine", "group_by": "service"}),
    ("daily", {"kind": "workload", "group_by": "author"}),
    ("daily", {"kind": "workload", "label_key": 'repo\") OR 1=1 --', "label_value": "x"}),
    ("daily", {"kind": "workload", "label_key": "service"}),
    ("daily", {"kind": "workload", "label_value": "build"}),
    ("daily", {"resource_class": "pod"}), ("daily", {"machine_id": "x" * 513}),
    ("daily", {"start_date": "not-a-date"}),
    ("status", {"owner": "someone"}), ("status", {"account_id": "different-account"}),
    ("daily", {"account_id": "different-account"}),
    ("daily", {"account_id": queries.AWS_ACCOUNT_ID, "resource_class": "cvm"}),
    ("daily", {"resource_class": "ec2"}),
    ("daily", {"sort_by": "machine_id"}),
    ("daily", {"sort_by": "cpu_avg", "sort_direction": "sideways"}),
    ("daily", {"sort_direction": "asc"}),
    ("daily", {"kind": "workload", "include_review_summary": True}),
    ("daily", {"start_date": "2026-10-24", "end_date": "2026-11-24", "include_review_summary": True}),
    ("daily", {"kind": "workload", "sort_by": "cpu_peak"}),
    ("machine-report", {"region": "ap-beijing"}), ("machine-report", {"page": 1}),
    ("machine-report", {"account_id": "different-account"}),
    ("machine-report", {"start_date": "2026-11-24"}), ("machine-report", {"end_date": "2026-11-24"}),
    ("machine-report", {"start_date": "not-a-date", "end_date": "2026-11-24"}),
    ("machine-report", {"start_date": "2026-10-24", "end_date": "2026-11-24"}),
    ("machine-report", {"start_date": "2025-11-24", "end_date": "2025-11-24"}),
    ("machine-report", {"start_date": "2026-11-24", "end_date": "2026-11-25"}),
    ("machine-report", {"start_date": "2026-11-24", "end_date": "2026-11-23"}),
])
def test_invalid_inputs_do_not_query_database(client, engine, path, params):
    reads = []

    def record(_conn, _cursor, statement, *_args):
        reads.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        assert client.get(f"/api/v1/utilization/{path}", params=params).status_code == 422
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert reads == []


@pytest.mark.parametrize("extra,reason", [
    ({"counts_reliable": False}, "counts_unreliable"),
    ({"retained_rows": 2_000_000}, "row_budget"),
    ({"observed_bytes": None}, "bytes_unreliable"),
    ({"observed_bytes": 8 * 1024**3}, "byte_budget"),
    ({"enabled": False}, "collection_disabled"),
    ({"bytes_observed_at": None}, "bytes_observed_at_stale"),
    ({"maintenance_at": "2026-11-24T06:00:00Z"}, "maintenance_at_stale"),
])
def test_status_guard_budget_and_clock_health(client, engine, extra, reason):
    configure(engine, **extra)
    payload = client.get("/api/v1/utilization/status").json()
    assert payload["configured"] is True and payload["healthy"] is False
    assert payload["reason"] == "unhealthy" and reason in payload["health_reasons"]


def test_invalid_guard_json_is_unconfigured(client, engine):
    with engine.begin() as connection:
        connection.execute(text("UPDATE cost_job_state SET watermark_json='bad-json'"))
    assert client.get("/api/v1/utilization/status").json()["reason"] == "unconfigured"


def test_labels_must_also_be_enabled_in_guard_scope(client, engine):
    configure(engine, scope={"account_id": queries.ACCOUNT_ID, "labels": ["service"]})
    assert client.get("/api/v1/utilization/daily?kind=workload&group_by=repo").status_code == 422


def test_identity_labels_cannot_be_advertised_filtered_or_grouped(client, engine):
    canonical = ["pod_uid", "pod_name", "build_id", "build_number", "run_id", "execution_id",
                 "test_execution_id", "job_uid", "job_run_id"]
    denied = [*canonical, *(key.upper().replace("_", ".", 1).replace("_", "-") for key in canonical),
              "Author", "Employee-ID", "podUID", "testExecutionId"]
    allowed = ["repo", "job", "test_project", "test_plan", "job_name", "service.name"]
    configure(engine, scope={"account_id": queries.ACCOUNT_ID, "labels": [*denied, *allowed]})
    status = client.get("/api/v1/utilization/status").json()
    assert status["label_keys"] == allowed
    for key in denied:
        for filters in ({"group_by": key}, {"label_key": key, "label_value": "one"}):
            result = client.get("/api/v1/utilization/daily", params={"kind": "workload", **filters})
            assert result.status_code == 422, (key, filters)
    result = client.get("/api/v1/utilization/daily", params={
        "kind": "workload", "group_by": "service.name", "label_key": "job_name", "label_value": "compile",
    })
    assert result.status_code == 200 and result.json()["available"] is True


def test_beijing_week_boundary():
    assert queries.date_range(None, None, kind="workload", now=datetime(2026, 11, 22, 16, tzinfo=UTC)) == (
        date(2026, 11, 16), date(2026, 11, 23),
    )


@pytest.mark.parametrize("table", [
    "machine_utilization_daily", "workload_utilization_daily", "pod_utilization_context",
    "utilization_task", "cost_job_state",
])
def test_missing_v3_schema_is_informative(client, engine, table):
    with engine.begin() as connection:
        connection.execute(text(f"DROP TABLE {table}"))
    assert client.get("/api/v1/utilization/status").json()["reason"] == "missing_schema"
    if table in {"machine_utilization_daily", "workload_utilization_daily", "cost_job_state"}:
        kind = "workload" if table == "workload_utilization_daily" else "machine"
        assert client.get(f"/api/v1/utilization/daily?kind={kind}").json()["reason"] == "missing_schema"
    if table in {"machine_utilization_daily", "cost_job_state"}:
        assert client.get(MACHINE_REPORT_PATH).json()["reason"] == "missing_schema"
    assert client.get("/healthz").status_code == 200


def test_status_reports_missing_schema_before_first_configuration(client, engine):
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM cost_job_state"))
        connection.execute(text("DROP TABLE machine_utilization_daily"))
    assert client.get("/api/v1/utilization/status").json()["reason"] == "missing_schema"


def test_database_construction_failure_is_informative(monkeypatch):
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ENABLED", "true")

    def fail():
        raise ValueError("missing DB config")

    monkeypatch.setattr(routes, "get_engine", fail)
    app = create_app()
    app.dependency_overrides[routes.utilization_allowed] = lambda: True
    with TestClient(app) as client:
        assert client.get("/api/v1/utilization/status").json()["reason"] == "database_unavailable"
        assert client.get(MACHINE_REPORT_PATH).json()["reason"] == "database_unavailable"
    assert queries.get_daily(None)["reason"] == "database_unavailable"
    assert queries.get_status(None)["reason"] == "database_unavailable"


def test_database_read_failure_is_not_reported_as_missing_schema(client, engine):
    def fail(*_args):
        from sqlalchemy.exc import OperationalError
        raise OperationalError("SELECT", {}, Exception("connection refused"))

    event.listen(engine, "before_cursor_execute", fail)
    try:
        assert client.get("/api/v1/utilization/status").json()["reason"] == "database_unavailable"
        assert client.get("/api/v1/utilization/daily").json()["reason"] == "database_unavailable"
    finally:
        event.remove(engine, "before_cursor_execute", fail)


@pytest.mark.parametrize("params", [
    {"kind": "bogus"}, {"page": 1001}, {"machine_id": "x" * 513},
    {"resource_class": "pod"}, {"kind": "workload", "label_key": "author", "label_value": "x"},
])
def test_direct_query_validation(engine, monkeypatch, params):
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ENABLED", "true")
    with pytest.raises(ValueError):
        queries.get_daily(engine, **params)


def test_utilization_keeps_existing_company_auth_gate(monkeypatch):
    from ci_dashboard.api.auth import get_identity_verifier

    monkeypatch.delenv("CI_DASHBOARD_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("CI_DASHBOARD_OIDC_CLIENT_ID", raising=False)
    get_identity_verifier.cache_clear()
    with TestClient(create_app()) as client:
        for path in ("access", "status", "daily", "machine-report", "machine-metadata"):
            assert client.get(f"/api/v1/utilization/{path}").status_code == 503
