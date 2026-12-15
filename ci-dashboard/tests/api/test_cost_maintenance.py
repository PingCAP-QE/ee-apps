from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from ci_dashboard.api.dependencies import get_engine
from ci_dashboard.api.main import app
from ci_dashboard.api.queries import utilization
from ci_dashboard.common.config import get_settings, load_settings

COST_PATHS = (
    'cost', 'cost-sources', 'cost-filter-values', 'cost-trend', 'cost-share',
    'cost-budget-pace', 'cost-weekly-account-summaries', 'ci-weekly-cost', 'weekly-cost',
    'weekly-cost/trend', 'weekly-cost/allocation', 'cost-repo-group-stack',
    'cost-engineering-group-share', 'cost-unmatched-resources',
)


@pytest.mark.parametrize('path', COST_PATHS)
def test_real_cost_routes_reject_before_sql(path, sqlite_engine, monkeypatch):
    monkeypatch.setenv('CI_DASHBOARD_COST_MAINTENANCE', 'true')
    get_settings.cache_clear()
    calls = []
    event.listen(sqlite_engine, 'before_cursor_execute', lambda *args: calls.append(args[2]))
    app.dependency_overrides[get_engine] = lambda: sqlite_engine
    try:
        with TestClient(app) as client:
            response = client.get('/api/v1/pages/' + path)
            assert response.status_code == 503
            assert response.headers['cache-control'] == 'no-store'
            assert calls == []
            assert client.get('/healthz').status_code == 200
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


def test_maintenance_does_not_disable_ci_or_tencent_metadata(sqlite_engine, monkeypatch):
    monkeypatch.setenv('CI_DASHBOARD_COST_MAINTENANCE', 'true')
    monkeypatch.setenv('CI_DASHBOARD_UTILIZATION_ENABLED', 'true')
    get_settings.cache_clear()
    app.dependency_overrides[get_engine] = lambda: sqlite_engine
    try:
        with TestClient(app) as client:
            assert client.get('/api/v1/pages/overview').status_code == 200
        result = utilization.get_machine_metadata(
            None, account_id='100050658403', usage_date=date(2026, 12, 11), machine_id='synthetic',
            region='synthetic', now=datetime(2026, 12, 15, tzinfo=UTC),
        )
        assert result['reason'] == 'database_unavailable'
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


def test_maintenance_defaults_off():
    assert load_settings({'CI_DASHBOARD_DB_URL': 'sqlite://'}).cost_maintenance is False


def test_aws_billing_metadata_rejects_without_any_sql(sqlite_engine, monkeypatch):
    monkeypatch.setenv('CI_DASHBOARD_COST_MAINTENANCE', 'true')
    monkeypatch.setenv('CI_DASHBOARD_UTILIZATION_ENABLED', 'true')
    get_settings.cache_clear()
    calls = []
    event.listen(sqlite_engine, 'before_cursor_execute', lambda *args: calls.append(args[2]))
    try:
        result = utilization.get_machine_metadata(
            sqlite_engine, account_id='946646677266', usage_date=date(2026, 12, 11),
            machine_id='i-synthetic', region='us-west-2', now=datetime(2026, 12, 15, tzinfo=UTC),
        )
        assert result['available'] is False
        assert result['reason'] == 'maintenance'
        assert calls == []
    finally:
        get_settings.cache_clear()
