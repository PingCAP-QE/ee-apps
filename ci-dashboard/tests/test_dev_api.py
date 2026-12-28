from __future__ import annotations

import json
import runpy
from hashlib import sha256
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from scripts.dev_api import create_dev_app
from ci_dashboard.api.auth import API_KEY_HEADER, get_api_clients, get_identity_verifier
from ci_dashboard.api.dependencies import get_engine
from ci_dashboard.api.main import create_app


@pytest.fixture()
def dev_app(monkeypatch, local_api_auth):
    local_api_auth()
    monkeypatch.delenv("CI_DASHBOARD_OIDC_CLIENT_ID")
    monkeypatch.delenv("CI_DASHBOARD_OIDC_HOSTED_DOMAINS")
    return create_dev_app()


def test_local_entrypoint_binds_only_loopback(monkeypatch):
    calls = []
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: calls.append((args, kwargs)))
    runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "dev_api.py"), run_name="__main__")
    assert calls[0][1]["host"] == "127.0.0.1"
    assert calls[0][1]["factory"] is True


def test_development_readiness_checks_db_not_google_configuration(dev_app, sqlite_engine, monkeypatch):
    monkeypatch.setattr("ci_dashboard.api.main.get_engine", lambda: sqlite_engine)
    with TestClient(dev_app) as client:
        assert client.get("/openapi.json").status_code == 200
        assert client.get("/readyz").status_code == 200
        assert client.get("/livez").status_code == 200
    # The separate dev app must not modify the production app or its cached verifier.
    with TestClient(create_app()) as client:
        assert client.get("/openapi.json").status_code == 503
        assert client.get("/readyz").status_code == 503
    with pytest.raises(Exception) as exc:
        get_identity_verifier()
    assert exc.value.status_code == 503


def test_development_readiness_still_reports_database_failure(dev_app, monkeypatch):
    def unavailable():
        raise ValueError("local database missing")

    monkeypatch.setattr("ci_dashboard.api.main.get_engine", unavailable)
    with TestClient(dev_app) as client:
        assert client.get("/readyz").status_code == 503
        assert client.get("/livez").status_code == 200


def test_development_preserves_explicit_api_key_authentication(dev_app, sqlite_engine, monkeypatch):
    key = "A" * 43
    monkeypatch.setenv("CI_DASHBOARD_API_CLIENTS_JSON", json.dumps([{
        "client_id": "flaky", "allowed_paths": ["/api/v1/flaky/trend"],
        "keys": [{"sha256": sha256(key.encode()).hexdigest(),
                  "expires_at": "2099-01-01T00:00:00Z"}],
    }]))
    dev_app.dependency_overrides[get_engine] = lambda: sqlite_engine
    with TestClient(dev_app) as client:
        assert client.get("/openapi.json").status_code == 200
        for headers in (
            {API_KEY_HEADER: ""}, {API_KEY_HEADER: "malformed"}, {API_KEY_HEADER: "B" * 43},
            [(API_KEY_HEADER, key), (API_KEY_HEADER, key)],
        ):
            assert client.get("/openapi.json", headers=headers).status_code == 401
        assert client.get("/openapi.json", headers={API_KEY_HEADER: key}).status_code == 403
        assert client.post("/api/v1/flaky/trend", headers={API_KEY_HEADER: key}).status_code == 403
        response = client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: key})
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        monkeypatch.setenv("CI_DASHBOARD_API_CLIENTS_JSON", "invalid")
        get_api_clients.cache_clear()
        assert client.get("/openapi.json").status_code == 200
        assert client.get("/openapi.json", headers={API_KEY_HEADER: key}).status_code == 503
