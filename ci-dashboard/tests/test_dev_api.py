from __future__ import annotations

import runpy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from scripts.dev_api import create_dev_app
from ci_dashboard.api.auth import API_KEY_HEADER
from ci_dashboard.api.main import app, create_app


@pytest.fixture()
def dev_app(monkeypatch, local_api_auth):
    local_api_auth()  # The development subclass must delegate key requests to real production auth.
    monkeypatch.delenv("CI_DASHBOARD_OIDC_CLIENT_ID")
    monkeypatch.delenv("CI_DASHBOARD_OIDC_HOSTED_DOMAINS")
    return create_dev_app()


def test_local_entrypoint_binds_only_loopback(monkeypatch):
    calls = []
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: calls.append((args, kwargs)))
    runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "dev_api.py"), run_name="__main__")
    assert calls[0][1]["host"] == "127.0.0.1"
    assert calls[0][1]["factory"] is True


@pytest.mark.parametrize("database_available", [True, False])
def test_development_readiness_checks_db_not_google_configuration(
    dev_app, sqlite_engine, monkeypatch, database_available,
):
    def database():
        if not database_available:
            raise ValueError("local database missing")
        return sqlite_engine

    monkeypatch.setattr("ci_dashboard.api.main.get_engine", database)
    with TestClient(dev_app) as client:
        assert client.get("/openapi.json").status_code == 200
        assert client.get("/readyz").status_code == (200 if database_available else 503)
        for path in ("/healthz", "/livez"):
            assert client.get(path).status_code == 200
    # Neither the global production app nor a fresh app inherits development's override.
    for production_app in (app, create_app()):
        with TestClient(production_app) as client:
            assert client.get("/openapi.json").status_code == 503
            assert client.get("/readyz").status_code == 503


def test_development_explicit_api_keys_never_fall_back_to_anonymous(dev_app):
    with TestClient(dev_app) as client:
        assert client.get("/openapi.json").status_code == 200
        for key in ("", "malformed"):
            assert client.get("/openapi.json", headers={API_KEY_HEADER: key}).status_code == 401
