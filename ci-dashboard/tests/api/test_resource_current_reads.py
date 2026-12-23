"""Public ASGI routes + durable SQLite read fixtures, not TiDB/browser evidence.

Only auth's established local-test mode and get_engine dependency are replaced.
No business query, result builder, publication check or route returns are mocked.
The three writer phases are explicit SQL fixtures, not source/writer completion.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text

from ci_dashboard.api.dependencies import get_engine
from ci_dashboard.api.main import create_app
from test_resource_serving import _SCHEMA, _publish, _serving_row

PATH = "/api/v1/pages/cost-unmatched-resources"
PARAMS = {
    "start_date": "2026-08-10",
    "end_date": "2026-08-10",
    "granularity": "day",
    "cost_source": "gcp:project-1",
}


@pytest.fixture()
def read_fixture(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'current-read.sqlite'}")
    with engine.begin() as connection:
        for statement in _SCHEMA:
            connection.execute(text(statement))
        connection.execute(text("INSERT INTO cost_sources VALUES ('gcp','project-1',1,NULL)"))
        # Current rows omit unused legacy diagnostics; old-mode fixtures keep them.
        columns = ",".join(row[1] for row in connection.execute(text("PRAGMA table_info(cost_resource_serving_daily)"))
                           if row[1] not in {"basis_key", "materialization_version", "resource_identity_kind", "metadata_variant_count", "source_row_count", "calculated_at"})
        connection.execute(text(f"CREATE TABLE cost_resource_serving_current_daily AS SELECT {columns} FROM cost_resource_serving_daily WHERE 0"))
        connection.execute(text('''CREATE TABLE cost_resource_serving_current_publication(
            vendor TEXT, account_id TEXT, usage_date TEXT, refresh_epoch INTEGER, source_revision INTEGER,
            output_row_count INTEGER, output_digest TEXT, currency TEXT, source_row_count INTEGER,
            total_list_cost NUMERIC, PRIMARY KEY(vendor, account_id, usage_date))'''))
        connection.execute(text("CREATE TABLE cost_job_state(job_name TEXT PRIMARY KEY,watermark_json TEXT,last_status TEXT)"))
        _publish(connection, "2026-08-10")
        _serving_row(connection, usage_date="2026-08-10", resource_group_key="old-A", resource_key="old-A",
                     resource_name="OLD-A-MUST-NOT-LEAK", resource_id="old-A", service_name="Old service",
                     labels=None, usage_seconds=999, list_cost=999)
    try:
        yield engine
    finally:
        engine.dispose()


def seed_read_state(engine, state):
    with engine.begin() as connection:
        if state != "empty":
            _serving_row(connection, usage_date="2026-08-10", resource_group_key="B", resource_key="B",
                         resource_name="B", resource_id="B", service_name="Compute Engine",
                         labels='{"cluster":"prow","note":"合成"}', usage_seconds=40, list_cost=25)
            columns = ",".join(row[1] for row in connection.execute(text("PRAGMA table_info(cost_resource_serving_current_daily)")))
            connection.execute(text(f"INSERT INTO cost_resource_serving_current_daily ({columns}) SELECT {columns} FROM cost_resource_serving_daily WHERE resource_group_key='B'"))
            connection.execute(text("DELETE FROM cost_resource_serving_daily WHERE resource_group_key='B'"))
        control = {"fixture_only": True, "writer": {"phase": "failed" if state == "failed" else "inserting"},
                   "inputs": {"D": {"status": "unknown"}}, "completion": None}
        connection.execute(text("INSERT INTO cost_job_state VALUES ('synthetic-current-read',:payload,:status)"),
                           {"payload": json.dumps(control), "status": "failed" if state == "failed" else "running"})


@pytest.mark.parametrize("state", ["empty", "partial", "failed"])
def test_public_resource_route_reads_current_without_a_completion_certificate(read_fixture, monkeypatch, state):
    monkeypatch.setenv("COST_RESOURCE_SERVING_MODE", "new")
    seed_read_state(read_fixture, state)
    statements = []

    def record(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(read_fixture, "before_cursor_execute", record)
    app = create_app()
    app.dependency_overrides[get_engine] = lambda: read_fixture
    with TestClient(app) as client:
        response = client.get(PATH, params=PARAMS)
    assert response.status_code == 200
    body = response.json()
    assert body["meta"]["serving_mode"] == "new"
    assert body["meta"]["pending_dates"] == ["2026-08-10"]
    assert body["meta"]["next_cursor"] is None
    if state == "empty":
        assert body["items"] == []
        assert body["meta"]["services"] == []
        assert body["meta"]["resource_detail_cost"] == 0
        assert body["meta"]["resource_data_source"] == "attribution_fallback"
    else:
        assert [(item["resource_name"], item["resource_id"], item["list_cost"], item["usage_seconds"])
                for item in body["items"]] == [("B", "B", 25, 40)]
        assert body["items"][0]["source_currency"] == "USD"
        assert body["items"][0]["labels"]
        assert body["meta"]["services"] == [{"value": "Compute Engine", "label": "Compute Engine"}]
        assert body["meta"]["resource_detail_cost"] == 25
        assert body["meta"]["resource_detail_coverage_pct"] == 100
        assert body["meta"]["resource_data_source"] == "resource_detail"
    executed = "\n".join(statements)
    assert "cost_resource_serving_current_daily" in executed
    assert "cost_resource_serving_publication " not in executed
    assert "FROM cost_resource_serving_daily " not in executed
    assert "cost_unmatched_resource_daily" not in executed
    assert "cost_attribution_daily" not in executed
    assert "cost_resource_serving_current_essd" not in executed
    assert not any(sql.lstrip().upper().startswith(("INSERT ", "DELETE ", "UPDATE ")) for sql in statements)
    with read_fixture.connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM cost_resource_serving_current_publication")).scalar_one() == 0
        expected_status = "failed" if state == "failed" else "running"
        assert connection.execute(text("SELECT last_status FROM cost_job_state")).scalar_one() == expected_status


def test_completed_current_route_does_not_query_basis_or_data_versions(read_fixture, monkeypatch):
    monkeypatch.setenv("COST_RESOURCE_SERVING_MODE", "new")
    seed_read_state(read_fixture, "partial")
    with read_fixture.begin() as connection:
        connection.execute(text('''INSERT INTO cost_resource_serving_current_publication
            VALUES('gcp','project-1','2026-08-10',1,1,1,:digest,'USD',1,25)'''), {"digest": "0" * 64})
    statements = []
    event.listen(read_fixture, "before_cursor_execute", lambda _c, _cur, sql, _p, _ctx, _many: statements.append(sql))
    app = create_app()
    app.dependency_overrides[get_engine] = lambda: read_fixture
    with TestClient(app) as client:
        response = client.get(PATH, params=PARAMS)
    assert response.status_code == 200
    body = response.json()
    assert body["meta"]["pending_dates"] == []
    assert [(item["resource_name"], item["list_cost"]) for item in body["items"]] == [("B", 25)]
    assert body["items"][0]["labels"]
    assert not any("basis_key" in sql or "materialization_version" in sql for sql in statements)


def test_old_default_still_requires_old_publication(read_fixture, monkeypatch):
    monkeypatch.delenv("COST_RESOURCE_SERVING_MODE", raising=False)
    seed_read_state(read_fixture, "partial")
    app = create_app()
    app.dependency_overrides[get_engine] = lambda: read_fixture
    with TestClient(app) as client:
        response = client.get(PATH, params=PARAMS)
    assert response.status_code == 200
    body = response.json()
    assert body["meta"]["serving_mode"] == "old"
    assert body["meta"]["pending_dates"] == []
    assert [(item["resource_name"], item["list_cost"]) for item in body["items"]] == [("OLD-A-MUST-NOT-LEAK", 999)]
