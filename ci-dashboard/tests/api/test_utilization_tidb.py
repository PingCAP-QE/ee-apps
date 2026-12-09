"""Opt-in public HTTP checks on private local TiDB, never an application DSN.

From ci-dashboard with the dev venv and local TiDB v8.5.3 installed:
    COST_TEST_LOCAL_TIDB=1 PYTHONPATH=src:../cost-insight/src:../cost-insight/tests \
        python -m pytest tests/api/test_utilization_tidb.py

The reviewed cost-insight fixture owns a disposable unistore and private Unix
socket. It is imported only for explicit opt-in; default CI needs no TiDB or
cross-project Python dependency.
"""

import json
import os
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from ci_dashboard.api.main import create_app
from ci_dashboard.api.queries import utilization as queries
from ci_dashboard.api.routes import utilization as routes
from test_utilization import AZURE_MACHINE_ID, NOW, azure_insert, machine_metric

pytestmark = pytest.mark.skipif(
    os.environ.get("COST_TEST_LOCAL_TIDB") != "1", reason="private local TiDB opt-in"
)


@pytest.fixture(scope="module")
def private_tidb():
    from test_split_refresh_tidb import tidb

    with contextmanager(tidb.__wrapped__)() as engine:
        sql_dir = Path(__file__).resolve().parents[3] / "cost-insight/sql"
        with engine.begin() as connection:
            for filename in ("031_create_utilization.sql", "033_expand_utilization_account_id.sql",
                             "001_create_cost_tables.sql"):
                sql = "\n".join(line for line in (sql_dir / filename).read_text().splitlines()
                                if not line.lstrip().startswith("--"))
                for statement in sql.split(";"):
                    statement = statement.strip()
                    if statement and (filename != "001_create_cost_tables.sql" or statement.startswith(
                        "CREATE TABLE IF NOT EXISTS cost_job_state ("
                    )):
                        connection.exec_driver_sql(statement)
            connection.execute(text("INSERT INTO cost_job_state (job_name,watermark_json) VALUES (:key,:state)"), {
                "key": queries.AZURE_STATE_KEY,
                "state": json.dumps({"provider_contract": "azure-vm-native-daily-v1"}),
            })
            assert "TiDB-v8.5.3" in connection.exec_driver_sql("SELECT VERSION()").scalar_one()
            assert connection.exec_driver_sql(
                "SELECT _utf8mb4'westus3 ' = _utf8mb4'westus3' COLLATE utf8mb4_bin"
            ).scalar_one() == 1
        yield engine


@pytest.mark.parametrize("field,canonical", [
    ("region", "westus3"), ("machine_id", AZURE_MACHINE_ID),
    ("cluster_id", ""), ("resource_class", "azure_vm"),
])
@pytest.mark.parametrize("order", ["valid-only", "bad-only", "valid-first", "bad-first"])
def test_azure_padded_identity_cannot_hide_in_cross_day_tidb_report(
    private_tidb, monkeypatch, field, canonical, order,
):
    engine = private_tidb
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ENABLED", "true")
    monkeypatch.setattr(queries, "utc_now", lambda: NOW)
    with engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM machine_utilization_daily")
    observations = {
        "valid-only": [("2026-11-23", False)],
        "bad-only": [("2026-11-23", True)],
        "valid-first": [("2026-11-23", False), ("2026-11-24", True)],
        "bad-first": [("2026-11-23", True), ("2026-11-24", False)],
    }
    for day, bad in observations[order]:
        values = machine_metric(90 if bad else 10, 10, 90 if bad else 10)
        azure_insert(engine, usage_date=day, cpu=values, memory=values,
                     **{field: canonical + (" " if bad else "")})
    app = create_app()
    app.dependency_overrides[routes.utilization_allowed] = lambda: True
    app.dependency_overrides[routes.utilization_engine] = lambda: engine
    params = {"account_id": queries.AZURE_ACCOUNT_ID,
              "start_date": "2026-11-23", "end_date": "2026-11-24"}
    with TestClient(app) as client:
        for endpoint in ("daily", "machine-report"):
            response = client.get(f"/api/v1/utilization/{endpoint}", params=params)
            assert response.status_code == 200
            payload = response.json()
            if order == "valid-only":
                assert payload["available"] is True and len(payload["items"]) == 1
                if endpoint == "machine-report":
                    assert payload["metrics"] == {
                        "cpu": {"avg": 10, "machines": 1}, "memory": {"avg": 10, "machines": 1},
                    }
                    assert [day["metrics"]["cpu"]["avg"] for day in payload["daily_trend"]] == [10]
            else:
                assert payload["available"] is False and payload["reason"] == "invalid_data"
                assert payload["items"] == []
                assert "metrics" not in payload and "daily_trend" not in payload
