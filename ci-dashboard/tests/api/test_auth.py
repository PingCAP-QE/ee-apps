from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from datetime import UTC, datetime, timedelta
from threading import Event

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import HTTPException
from fastapi.testclient import TestClient
from google.auth import crypt, jwt

from ci_dashboard.api import auth
from ci_dashboard.api.dependencies import get_engine
from ci_dashboard.api.main import app, create_app
from ci_dashboard.api.routes import utilization

CLIENT_ID = "dashboard-test.apps.googleusercontent.com"
API_KEY = "A" * 43
API_KEY_HEADER = "X-CI-Dashboard-API-Key"
FLAKY_API_PATHS = (
    "/api/v1/flaky/trend", "/api/v1/flaky/composition",
    "/api/v1/flaky/distinct-case-counts", "/api/v1/flaky/case-flow-v2",
    "/api/v1/flaky/issue-weekly-rates", "/api/v1/flaky/top-cases",
    "/api/v1/flaky/top-jobs", "/api/v1/flaky/period-comparison",
    "/api/v1/pages/flaky", "/api/v1/pages/flaky/distinct_flaky_case_counts",
    "/api/v1/pages/flaky/issue_sections", "/api/v1/pages/flaky/issue_case_rates",
    "/api/v1/pages/flaky/chart_sections", "/api/v1/pages/flaky/top_jobs",
    "/api/v1/pages/flaky/failure_category_share", "/api/v1/pages/flaky/failure_category_trend",
    "/api/v1/pages/flaky/period_comparison",
)


@pytest.fixture()
def api_key_settings(monkeypatch):
    record = {
        "client_id": "flaky", "allowed_paths": list(FLAKY_API_PATHS),
        "keys": [{"sha256": sha256(API_KEY.encode()).hexdigest(),
                  "expires_at": "2099-01-01T00:00:00Z"}],
    }

    def configure(records):
        monkeypatch.setenv("CI_DASHBOARD_API_CLIENTS_JSON", json.dumps(records))
        auth.get_api_clients.cache_clear()

    configure([record])
    return record, configure


def test_query_fixture_preserves_api_key_validation(api_key_settings, sqlite_engine, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_engine, lambda: sqlite_engine)
    with TestClient(app) as client:
        assert client.get("/openapi.json").status_code == 200
        for key in ("", "malformed", "B" * 43):
            assert client.get("/openapi.json", headers={API_KEY_HEADER: key}).status_code == 401
        assert client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: API_KEY}).status_code == 200


def test_api_key_can_read_flaky_without_personal_login(
    secured_app, sqlite_engine, monkeypatch,
):
    key = "A" * 43  # Deliberately non-secret fixture; never a deployed credential.
    monkeypatch.setenv("CI_DASHBOARD_API_CLIENTS_JSON", json.dumps([{
        "client_id": "flaky",
        "allowed_paths": ["/api/v1/flaky/trend"],
        "keys": [{"sha256": sha256(key.encode()).hexdigest(), "expires_at": "2099-01-01T00:00:00Z"}],
    }]))
    secured_app.dependency_overrides[get_engine] = lambda: sqlite_engine
    with TestClient(secured_app) as client:
        assert client.get("/api/v1/flaky/trend").status_code == 401
        response = client.get(
            "/api/v1/flaky/trend?start_date=2026-01-01&end_date=2026-01-03",
            headers={"X-CI-Dashboard-API-Key": key},
        )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert secured_app.state.certificate_requests == []


@pytest.fixture(scope="module")
def signing_keys():
    def make_key(key_id):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, key_id)])
        public = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.now(UTC) - timedelta(days=1))
            .not_valid_after(datetime.now(UTC) + timedelta(days=1))
            .sign(key, hashes.SHA256())
            .public_bytes(serialization.Encoding.PEM)
            .decode()
        )
        return crypt.RSASigner.from_string(private), public

    signer, public = make_key("google-key")
    other_signer, other_public = make_key("google-key")
    return signer, public, other_signer, other_public


@pytest.fixture()
def secured_app(monkeypatch, local_api_auth, signing_keys):
    local_api_auth()
    monkeypatch.setenv("CI_DASHBOARD_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("CI_DASHBOARD_OIDC_HOSTED_DOMAINS", "pingcap.com")
    auth.get_identity_verifier.cache_clear()
    requests = []

    def certificates(url, **kwargs):
        requests.append((url, kwargs))
        return httpx.Response(
            200,
            json={"google-key": signing_keys[1]},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(auth.httpx, "get", certificates)
    app = create_app()

    @app.get("/api/auth-check")
    def auth_check():
        return {"ok": True}

    app.router.routes.insert(0, app.router.routes.pop())  # Before the frontend catch-all.
    app.state.certificate_requests = requests
    return app


@pytest.fixture()
def token(signing_keys):
    def encode(**overrides):
        claims = {
            "iss": "https://accounts.google.com",
            "aud": CLIENT_ID,
            "sub": "company-user",
            "email": "employee@pingcap.com",
            "email_verified": True,
            "hd": "pingcap.com",
            "iat": int(time.time()) - 10,
            "exp": int(time.time()) + 3600,
        }
        claims.update(overrides)
        return jwt.encode(signing_keys[0], claims, header={"kid": "google-key"}).decode()

    return encode


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/pages/cost",
        "/api/v1/pages/cost-sources",
        "/api/v1/pages/cost-filter-values",
        "/api/v1/pages/cost-share?dimension=owner",
        "/api/v1/pages/cost-unmatched-resources?page_size=1",
        "/api/v1/pages/weekly-cost",
        "/api/v1/status/freshness",
        "/api/v1/filters/repos",
        "/api/v1/builds/trend",
        "/api/v1/pages/runtime-error-builds?limit=-1",
        "/",
        "/assets/app.js",
        "/docs",
        "/redoc",
        "/openapi.json",
        "/unknown",
    ],
)
def test_missing_identity_rejected_before_queries_or_validation(secured_app, path):
    def forbidden_engine():
        pytest.fail("unauthorized request reached the database")

    secured_app.dependency_overrides[get_engine] = forbidden_engine
    with TestClient(secured_app) as client:
        response = client.get(path)
    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"
    assert secured_app.state.certificate_requests == []


UTILIZATION_DATA_PATHS = (
    "status", "daily", "machine-report", "aws-ec2/daily",
    "machine-metadata?account_id=100050658403&usage_date=2026-11-01&machine_id=ins-a&region=ap-beijing",
)


def test_only_allowlisted_company_emails_can_access_utilization(secured_app, token, monkeypatch):
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ENABLED", "true")
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ALLOWED_EMAILS", " , Employee@Pingcap.COM , peer@pingcap.com ")
    monkeypatch.setattr(utilization.queries, "utc_now", lambda: datetime(2026, 11, 2, tzinfo=UTC))
    paths = [f"/api/v1/utilization/{suffix}" for suffix in UTILIZATION_DATA_PATHS]
    capability = "/api/v1/utilization/access"
    allowed = {auth.ID_TOKEN_HEADER: token(email="EMPLOYEE@pingcap.com")}
    denied = {auth.ID_TOKEN_HEADER: token(email="other@pingcap.com"), "X-Forwarded-Email": "employee@pingcap.com"}
    secured_app.dependency_overrides[utilization.utilization_engine] = lambda: pytest.fail("must not build engine")
    with TestClient(secured_app) as client:
        for headers in (allowed, denied):
            assert client.get("/api/auth-check", headers=headers).json() == {"ok": True}
        response = client.get(capability, headers=denied)
        assert response.json() == {"allowed": False}
        assert response.headers["cache-control"] == "private, no-store"
        for path in paths:
            response = client.get(path, headers=denied)
            assert response.status_code == 403
            assert response.headers["cache-control"] == "private, no-store"
            assert client.get(path).status_code == 401
        response = client.get(capability, headers=allowed)
        assert response.json() == {"allowed": True}
        assert response.headers["cache-control"] == "private, no-store"
        secured_app.dependency_overrides[utilization.utilization_engine] = lambda: None
        for path in paths:
            assert client.get(path, headers=allowed).json()["reason"] == "database_unavailable"
        monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ENABLED", "false")
        assert client.get(capability, headers=allowed).json() == {"allowed": False}
        monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ENABLED", "true")
        monkeypatch.delenv("CI_DASHBOARD_UTILIZATION_ALLOWED_EMAILS")
        assert client.get(capability, headers=allowed).json() == {"allowed": False}
        assert client.get(paths[0], headers=allowed).status_code == 403


def test_utilization_does_not_trust_email_headers_without_company_auth(monkeypatch):
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ENABLED", "true")
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ALLOWED_EMAILS", "employee@pingcap.com")
    with TestClient(create_app()) as client:
        headers = {"X-Forwarded-Email": "employee@pingcap.com", "X-Verified-Company-Email": "employee@pingcap.com"}
        assert client.get("/api/v1/utilization/access", headers=headers).json() == {"allowed": False}
        assert client.get("/api/v1/utilization/status", headers=headers).status_code == 403


def test_plain_headers_bearer_and_cookies_are_not_identity(secured_app, token):
    with TestClient(secured_app) as client:
        response = client.get(
            "/api/auth-check",
            headers={
                "X-Forwarded-Email": "employee@pingcap.com",
                "X-Envoy-Internal": "true",
                "Authorization": f"Bearer {token()}",
                "Cookie": f"IdToken={token()}",
            },
        )
    assert response.status_code == 401
    assert secured_app.state.certificate_requests == []


@pytest.mark.parametrize("issuer", ["accounts.google.com", "https://accounts.google.com"])
def test_signed_company_identity_is_accepted_and_certificates_cached(secured_app, token, issuer):
    with TestClient(secured_app) as client:
        for _ in range(2):
            response = client.get(
                "/api/auth-check",
                headers={
                    auth.ID_TOKEN_HEADER: token(iss=issuer),
                },
            )
            assert response.status_code == 200
            assert response.json() == {"ok": True}
            assert response.headers["cache-control"] == "private, no-store"
    assert secured_app.state.certificate_requests == [
        (auth.GOOGLE_CERTS_URL, {"timeout": 5.0, "follow_redirects": False}),
    ]


def test_authenticated_cost_sources_route(secured_app, token, sqlite_engine):
    secured_app.dependency_overrides[get_engine] = lambda: sqlite_engine
    with TestClient(secured_app) as client:
        response = client.get(
            "/api/v1/pages/cost-sources",
            headers={"X-CI-Dashboard-ID-Token": token()},
        )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": "another-app"},
        {"aud": None},
        {"aud": [CLIENT_ID, "another-app"]},
        {"iss": "https://attacker.invalid"},
        {"iss": None},
        {"exp": 1},
        {"exp": None},
        {"exp": "not-a-date"},
        {"exp": float("nan")},
        {"iat": int(time.time()) + 7200},
        {"iat": None},
        {"iat": True},
        {"sub": ""},
        {"sub": None},
        {"sub": 42},
        {"email": ""},
        {"email": None},
        {"azp": "another-app"},
    ],
)
def test_invalid_signed_claims_are_rejected(secured_app, token, claims):
    with TestClient(secured_app) as client:
        response = client.get("/api/auth-check", headers={auth.ID_TOKEN_HEADER: token(**claims)})
    assert response.status_code == 401
    assert response.json() == {"detail": "valid company identity required"}


@pytest.mark.parametrize(
    "claim,offset,status",
    [("iat", 20, 200), ("iat", 60, 401), ("exp", -20, 200), ("exp", -60, 401)],
)
def test_token_time_checks_allow_only_small_clock_skew(secured_app, token, claim, offset, status):
    now = int(time.time())
    claims = {"iat": now - 3600, "exp": now + 3600, claim: now + offset}
    with TestClient(secured_app) as client:
        response = client.get("/api/auth-check", headers={auth.ID_TOKEN_HEADER: token(**claims)})
    assert response.status_code == status


@pytest.mark.parametrize(
    "claims",
    [
        {"hd": None},
        {"hd": "external.example"},
        {"hd": "pingcap.com.attacker.example"},
        {"hd": ["pingcap.com"]},
        {"email_verified": False},
        {"email_verified": "true"},
        {"email_verified": 1},
        {"email_verified": None},
        # A signed email suffix without Google's signed Workspace claim is insufficient.
        {"email": "employee@pingcap.com", "hd": None},
    ],
)
def test_noncompany_or_unverified_identity_is_forbidden(secured_app, token, claims):
    with TestClient(secured_app) as client:
        response = client.get("/api/auth-check", headers={auth.ID_TOKEN_HEADER: token(**claims)})
    assert response.status_code == 403


def test_only_configured_hosted_domains_are_allowed(secured_app, token, monkeypatch):
    monkeypatch.setenv("CI_DASHBOARD_OIDC_HOSTED_DOMAINS", " pingcap.com, approved.example ")
    with TestClient(secured_app) as client:
        response = client.get(
            "/api/auth-check",
            headers={
                auth.ID_TOKEN_HEADER: token(hd="approved.example"),
            },
        )
    assert response.status_code == 200


def test_forged_signature_is_rejected(secured_app, token, signing_keys):
    claims = jwt.decode(token(), verify=False)
    forged = jwt.encode(signing_keys[2], claims, header={"kid": "google-key"}).decode()
    with TestClient(secured_app) as client:
        response = client.get("/api/auth-check", headers={auth.ID_TOKEN_HEADER: forged})
    assert response.status_code == 401


@pytest.mark.parametrize("value", ["", "not-a-token", "a.b.c", "x" * (auth.MAX_TOKEN_BYTES + 1)])
def test_malformed_or_oversized_token_does_not_fetch_keys(secured_app, value):
    with TestClient(secured_app) as client:
        response = client.get("/api/auth-check", headers={auth.ID_TOKEN_HEADER: value})
    assert response.status_code == 401
    assert secured_app.state.certificate_requests == []


@pytest.mark.parametrize("header", [{"alg": "none"}, {"alg": "HS256"}, {"kid": ""}])
def test_unsupported_algorithm_or_missing_key_id(secured_app, token, signing_keys, header):
    encoded = jwt.encode(
        signing_keys[0],
        jwt.decode(token(), verify=False),
        header={"kid": "google-key", **header},
    ).decode()
    with TestClient(secured_app) as client:
        response = client.get("/api/auth-check", headers={auth.ID_TOKEN_HEADER: encoded})
    assert response.status_code == 401
    assert secured_app.state.certificate_requests == []


def test_duplicate_identity_headers_are_rejected(secured_app, token):
    with TestClient(secured_app) as client:
        response = client.get(
            "/api/auth-check",
            headers=[
                (auth.ID_TOKEN_HEADER, token()),
                (auth.ID_TOKEN_HEADER, token()),
            ],
        )
    assert response.status_code == 401
    assert secured_app.state.certificate_requests == []


def test_unknown_key_ids_only_refresh_once_per_cooldown(
    secured_app, token, signing_keys, monkeypatch
):
    clock = [100.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])
    with TestClient(secured_app) as client:
        for elapsed, expected_calls in (
            (0, 1),
            (auth.CERT_RETRY_SECONDS, 2),
            (auth.CERT_RETRY_SECONDS - 1, 2),
            (1, 3),
        ):
            clock[0] += elapsed
            for key_id in ("unknown-1", "unknown-2", "unknown-3"):
                encoded = jwt.encode(
                    signing_keys[0],
                    jwt.decode(token(), verify=False),
                    header={"kid": key_id},
                ).decode()
                response = client.get("/api/auth-check", headers={auth.ID_TOKEN_HEADER: encoded})
                assert response.status_code == 401
            assert len(secured_app.state.certificate_requests) == expected_calls


def test_rotated_key_is_accepted_after_refresh_cooldown(
    secured_app, token, signing_keys, monkeypatch
):
    clock = [100.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])
    encoded = token()
    rotated = jwt.encode(
        signing_keys[2], jwt.decode(encoded, verify=False), header={"kid": "rotated-key"}
    ).decode()
    verifier = auth.get_identity_verifier()
    verifier.verify(encoded)
    calls = []

    def certificates(url, **kwargs):
        calls.append(url)
        return httpx.Response(
            200,
            json={"google-key": signing_keys[1], "rotated-key": signing_keys[3]},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(auth.httpx, "get", certificates)
    with pytest.raises(HTTPException) as exc:
        verifier.verify(rotated)
    assert exc.value.status_code == 401
    assert calls == []
    clock[0] += auth.CERT_RETRY_SECONDS
    verifier.verify(rotated)
    verifier.verify(encoded)
    verifier.verify(rotated)
    assert calls == [auth.GOOGLE_CERTS_URL]
    assert len(secured_app.state.certificate_requests) == 1


def test_failed_rotation_refresh_keeps_valid_keys_and_respects_cooldown(
    secured_app, token, signing_keys, monkeypatch
):
    clock = [100.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])
    encoded = token()
    unknown = jwt.encode(
        signing_keys[0], jwt.decode(encoded, verify=False), header={"kid": "unknown"}
    ).decode()
    verifier = auth.get_identity_verifier()
    verifier.verify(encoded)
    calls = []

    def unavailable(url, **kwargs):
        calls.append(url)
        raise httpx.ConnectError("down")

    monkeypatch.setattr(auth.httpx, "get", unavailable)
    clock[0] += auth.CERT_RETRY_SECONDS
    for status in (503, 401, 401):
        with pytest.raises(HTTPException) as exc:
            verifier.verify(unknown)
        assert exc.value.status_code == status
        verifier.verify(encoded)
    assert len(calls) == 1
    clock[0] += auth.CERT_RETRY_SECONDS
    with pytest.raises(HTTPException) as exc:
        verifier.verify(unknown)
    assert exc.value.status_code == 503
    assert len(calls) == 2


def test_certificates_refresh_after_cache_expiry(secured_app, token, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])
    verifier = auth.get_identity_verifier()
    verifier.verify(token())
    clock[0] += auth.CERT_CACHE_SECONDS + 1
    verifier.verify(token())
    assert len(secured_app.state.certificate_requests) == 2


@pytest.mark.parametrize(
    "max_age,lifetime", [("0", 60), ("1", 60), ("60", 60), ("7200", auth.CERT_CACHE_SECONDS)]
)
def test_certificate_cache_respects_provider_lifetime(
    secured_app,
    token,
    monkeypatch,
    signing_keys,
    max_age,
    lifetime,
):
    clock = [100.0]
    calls = []
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])

    def certificates(url, **kwargs):
        calls.append(url)
        return httpx.Response(
            200,
            json={"google-key": signing_keys[1]},
            headers={"Cache-Control": f"public, max-age={max_age}, must-revalidate"},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(auth.httpx, "get", certificates)
    verifier = auth.get_identity_verifier()
    verifier.verify(token())
    clock[0] += lifetime - 1
    verifier.verify(token())
    assert len(calls) == 1
    clock[0] += 2
    verifier.verify(token())
    assert len(calls) == 2


def test_expired_cached_keys_are_not_used_during_outage(secured_app, token, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])
    verifier = auth.get_identity_verifier()
    verifier.verify(token())
    clock[0] += auth.CERT_CACHE_SECONDS + 1

    def unavailable(*args, **kwargs):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(auth.httpx, "get", unavailable)
    with pytest.raises(Exception) as exc:
        verifier.verify(token())
    assert exc.value.status_code == 503


def test_concurrent_verification_fetches_certificates_once(secured_app, token):
    verifier = auth.get_identity_verifier()
    encoded = token()
    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(verifier.verify, [encoded] * 16))
    assert len(secured_app.state.certificate_requests) == 1


def test_slow_certificate_fetch_does_not_block_other_verifications(secured_app, token, monkeypatch):
    fetching = Event()
    release = Event()
    original = auth.httpx.get

    def certificates(url, **kwargs):
        fetching.set()
        assert release.wait(timeout=5)
        return original(url, **kwargs)

    monkeypatch.setattr(auth.httpx, "get", certificates)
    verifier = auth.get_identity_verifier()
    encoded = token()
    with ThreadPoolExecutor(max_workers=2) as executor:
        leader = executor.submit(verifier.verify, encoded)
        try:
            assert fetching.wait(timeout=1)
            follower = executor.submit(verifier.verify, encoded)
            with pytest.raises(HTTPException) as exc:
                follower.result(timeout=1)
            assert exc.value.status_code == 503
            assert not leader.done()
        finally:
            release.set()
        leader.result(timeout=1)
    verifier.verify(encoded)
    assert len(secured_app.state.certificate_requests) == 1


def test_unknown_key_refresh_does_not_block_valid_cached_identities(
    secured_app,
    token,
    signing_keys,
    monkeypatch,
):
    clock = [100.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])
    verifier = auth.get_identity_verifier()
    encoded = token()
    verifier.verify(encoded)
    clock[0] += auth.CERT_RETRY_SECONDS
    unknown = jwt.encode(
        signing_keys[0],
        jwt.decode(encoded, verify=False),
        header={"kid": "unknown"},
    ).decode()
    fetching, release = Event(), Event()
    original = auth.httpx.get

    def certificates(url, **kwargs):
        fetching.set()
        assert release.wait(timeout=5)
        return original(url, **kwargs)

    monkeypatch.setattr(auth.httpx, "get", certificates)
    with ThreadPoolExecutor(max_workers=2) as executor:
        refresh = executor.submit(verifier.verify, unknown)
        try:
            assert fetching.wait(timeout=1)
            executor.submit(verifier.verify, encoded).result(timeout=1)
            assert not refresh.done()
        finally:
            release.set()
        with pytest.raises(HTTPException) as exc:
            refresh.result(timeout=1)
        assert exc.value.status_code == 401


@pytest.mark.parametrize("failure", ["timeout", "http", "json", "schema", "empty", "pem"])
def test_key_fetch_failure_is_closed_and_rate_limited(
    secured_app, token, monkeypatch, failure, caplog
):
    calls = []

    def unavailable(url, **kwargs):
        calls.append(url)
        if failure == "timeout":
            raise httpx.ConnectTimeout("private diagnostic must not leak")
        response = httpx.Response(
            503 if failure == "http" else 200,
            content=b"not-json" if failure == "json" else None,
            json=(
                {"kid": []}
                if failure == "schema"
                else {"google-key": "not-a-certificate"}
                if failure == "pem"
                else {}
            ),
            request=httpx.Request("GET", url),
        )
        return response

    monkeypatch.setattr(auth.httpx, "get", unavailable)
    with TestClient(secured_app) as client:
        for _ in range(2):
            response = client.get("/api/auth-check", headers={auth.ID_TOKEN_HEADER: token()})
            assert response.status_code == 503
            assert response.json() == {"detail": "authentication unavailable"}
    assert len(calls) == 1
    assert "private diagnostic" not in caplog.text


def test_failed_key_fetch_is_retried_after_cooldown(secured_app, token, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])
    original = auth.httpx.get
    monkeypatch.setattr(
        auth.httpx, "get", lambda *a, **kw: (_ for _ in ()).throw(httpx.ConnectError("down"))
    )
    verifier = auth.get_identity_verifier()
    with pytest.raises(Exception) as exc:
        verifier.verify(token())
    assert exc.value.status_code == 503
    monkeypatch.setattr(auth.httpx, "get", original)
    clock[0] += auth.CERT_RETRY_SECONDS + 1
    verifier.verify(token())


@pytest.mark.parametrize(
    "variable,value",
    [
        ("CI_DASHBOARD_OIDC_CLIENT_ID", ""),
        ("CI_DASHBOARD_OIDC_HOSTED_DOMAINS", ""),
        ("CI_DASHBOARD_OIDC_HOSTED_DOMAINS", "*"),
    ],
)
def test_bad_configuration_is_closed(secured_app, monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    with TestClient(secured_app) as client:
        assert client.get("/api/auth-check").status_code == 503
        assert client.get("/readyz").status_code == 503
        assert client.get("/livez").status_code == 200
        assert client.get("/healthz").status_code == 200
    assert secured_app.state.certificate_requests == []


@pytest.mark.parametrize(
    "variable,value",
    [
        ("CI_DASHBOARD_OIDC_CLIENT_ID", ""),
        ("CI_DASHBOARD_OIDC_HOSTED_DOMAINS", "*.private-company-domain.example"),
    ],
)
def test_configuration_failure_logs_variable_name_only_once(
    secured_app,
    monkeypatch,
    caplog,
    variable,
    value,
):
    monkeypatch.setenv(variable, value)
    with caplog.at_level("ERROR", logger="ci_dashboard.api.auth"):
        with TestClient(secured_app) as client:
            for path in ("/api/auth-check", "/api/auth-check", "/readyz"):
                assert client.get(path).status_code == 503
    records = [record for record in caplog.records if record.name == "ci_dashboard.api.auth"]
    assert len(records) == 1
    assert variable in records[0].getMessage()
    assert "private-" not in records[0].getMessage()


def test_unconfigured_default_is_not_anonymous(monkeypatch, local_api_auth):
    local_api_auth()
    for variable in (
        "CI_DASHBOARD_AUTH_DISABLED",
        "CI_DASHBOARD_OIDC_CLIENT_ID",
        "CI_DASHBOARD_OIDC_HOSTED_DOMAINS",
    ):
        monkeypatch.delenv(variable, raising=False)
    with TestClient(create_app()) as client:
        assert client.get("/api/v1/pages/cost-sources").status_code == 503


@pytest.mark.parametrize("value", ["true", "TRUE", " true ", "false", "yes", ""])
@pytest.mark.parametrize("configured", [True, False])
def test_environment_cannot_disable_production_authentication(
    secured_app, monkeypatch, value, configured,
):
    monkeypatch.setenv("CI_DASHBOARD_AUTH_DISABLED", value)
    if not configured:
        monkeypatch.delenv("CI_DASHBOARD_OIDC_CLIENT_ID")
    secured_app.dependency_overrides[get_engine] = lambda: pytest.fail("anonymous request reached DB")
    with TestClient(secured_app) as client:
        for path in ("/api/v1/pages/cost-sources", "/openapi.json", "/", "/assets/app.js"):
            assert client.get(path).status_code == (401 if configured else 503)
        if not configured:
            assert client.get("/readyz").status_code == 503
        assert client.get("/livez").status_code == 200
    assert secured_app.state.certificate_requests == []


def test_probes_are_available_without_identity(secured_app, sqlite_engine, monkeypatch):
    monkeypatch.setattr("ci_dashboard.api.main.get_engine", lambda: sqlite_engine)
    with TestClient(secured_app) as client:
        for path in auth.PROBE_PATHS:
            assert client.get(path).status_code == 200
    assert secured_app.state.certificate_requests == []


@pytest.mark.parametrize("path", FLAKY_API_PATHS)
def test_api_key_reads_full_flaky_data_with_existing_query_contract(
    secured_app, api_key_settings, sqlite_engine, token, path,
):
    secured_app.dependency_overrides[get_engine] = lambda: sqlite_engine
    params = {"start_date": "2026-01-01", "end_date": "2026-01-03"}
    if path == "/api/v1/flaky/period-comparison":
        params = {"period_a_start": "2026-01-01", "period_a_end": "2026-01-03",
                  "period_b_start": "2026-01-04", "period_b_end": "2026-01-06"}
    with TestClient(secured_app) as client:
        response = client.get(path, params=params, headers={API_KEY_HEADER: API_KEY})
        assert response.status_code == 200
        assert secured_app.state.certificate_requests == []
        company = client.get(path, params=params, headers={auth.ID_TOKEN_HEADER: token()})
    assert company.status_code == 200
    assert response.json() == company.json()
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("headers", [
    {API_KEY_HEADER: ""}, {API_KEY_HEADER: "A" * 42}, {API_KEY_HEADER: "A" * 44},
    {API_KEY_HEADER: " A" + "A" * 41}, {API_KEY_HEADER: "A" * 42 + ","},
    {API_KEY_HEADER: "B" * 43}, {API_KEY_HEADER: "A" * 16385},
    [(API_KEY_HEADER, API_KEY), (API_KEY_HEADER.lower(), API_KEY)],
])
def test_invalid_api_key_cannot_fall_back_to_company_identity(
    secured_app, api_key_settings, token, headers,
):
    secured_app.dependency_overrides[get_engine] = lambda: pytest.fail("authentication reached DB")
    pairs = list(headers.items()) if isinstance(headers, dict) else headers
    pairs.append((auth.ID_TOKEN_HEADER, token()))
    with TestClient(secured_app) as client:
        response = client.get("/api/v1/flaky/top-jobs?limit=invalid", headers=pairs)
    assert response.status_code == 401
    assert response.headers["cache-control"] == "private, no-store"
    assert secured_app.state.certificate_requests == []


@pytest.mark.parametrize("path", [
    "/api/v1/pages/cost", "/api/v1/pages/overview", "/api/v1/filters/jobs",
    "/api/v1/status/freshness", "/api/v1/utilization/access", "/api/v1/utilization/daily",
    "/", "/assets/app.js", "/docs", "/openapi.json", "/unknown",
    "/api/v1/flaky/trend/", "/api/v1/flaky//trend", "/api/v1/flaky%2Ftrend",
    "/api/v1/flaky/%74rend", "/api/v1/flaky/%2e%2e/flaky/trend",
])
def test_api_key_cannot_expand_endpoint_scope_or_redirect_into_it(
    secured_app, api_key_settings, token, path,
):
    secured_app.dependency_overrides[get_engine] = lambda: pytest.fail("denied request reached DB")
    with TestClient(secured_app, follow_redirects=False) as client:
        response = client.get(path, headers={API_KEY_HEADER: API_KEY, auth.ID_TOKEN_HEADER: token()})
    assert response.status_code == 403
    assert "location" not in response.headers
    assert response.headers["cache-control"] == "private, no-store"
    assert secured_app.state.certificate_requests == []


@pytest.mark.parametrize("method", ["HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def test_api_key_is_get_only_before_routing(secured_app, api_key_settings, method):
    secured_app.dependency_overrides[get_engine] = lambda: pytest.fail("denied request reached DB")
    with TestClient(secured_app) as client:
        response = client.request(method, "/api/v1/flaky/trend", headers={API_KEY_HEADER: API_KEY})
    assert response.status_code == 403
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("raw", [None, "[]"])
def test_missing_or_revoked_api_key_configuration_is_not_anonymous(secured_app, monkeypatch, raw):
    if raw is not None:
        monkeypatch.setenv("CI_DASHBOARD_API_CLIENTS_JSON", raw)
    with TestClient(secured_app) as client:
        response = client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: API_KEY})
    assert response.status_code == 401


@pytest.mark.parametrize("field,value", [
    ("client_id", ""), ("client_id", "x" * 65), ("client_id", "bad\nname"),
    ("client_id", 123), ("client_id", "中文"), ("unknown", "secret-config-value"),
    ("allowed_paths", []), ("allowed_paths", "/api/v1/flaky/trend"),
    ("allowed_paths", ["/api/v1/pages/cost"]), ("allowed_paths", ["/api/v1/utilization/daily"]),
    ("allowed_paths", ["/api/v1/flaky/*"]), ("allowed_paths", ["/api/v1/pages/flaky/{section}"]),
    ("allowed_paths", ["/api/v1/flaky/unknown"]), ("allowed_paths", [False]),
    ("keys", []), ("keys", {}), ("keys", [None]),
])
def test_invalid_api_client_configuration_fails_closed(
    secured_app, api_key_settings, field, value,
):
    record, configure = api_key_settings
    record[field] = value
    configure([record])
    secured_app.dependency_overrides[get_engine] = lambda: pytest.fail("bad config reached DB")
    with TestClient(secured_app) as client:
        response = client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: API_KEY})
    assert response.status_code == 503
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("field,value", [
    ("sha256", "g" * 64), ("sha256", "A" * 64), ("sha256", 123),
    ("expires_at", "2099-02-30T00:00:00Z"), ("expires_at", "2099-01-01"),
    ("expires_at", "2099-01-01T00:00:00"), ("expires_at", "2099-01-01T00:00:00+01:00"),
    ("expires_at", 9999999999), ("extra", True),
])
def test_invalid_key_metadata_fails_closed(secured_app, api_key_settings, field, value):
    record, configure = api_key_settings
    record["keys"][0][field] = value
    configure([record])
    with TestClient(secured_app) as client:
        assert client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: API_KEY}).status_code == 503


@pytest.mark.parametrize("raw", ["", "{", "null", "true", "1", "{}", '"text"', "[null]"])
def test_malformed_api_configuration_does_not_take_down_google_or_readiness(
    secured_app, sqlite_engine, monkeypatch, token, caplog, raw,
):
    monkeypatch.setenv("CI_DASHBOARD_API_CLIENTS_JSON", raw)
    monkeypatch.setattr("ci_dashboard.api.main.get_engine", lambda: sqlite_engine)
    with caplog.at_level("ERROR", logger="ci_dashboard.api.auth"), TestClient(secured_app) as client:
        for _ in range(2):
            response = client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: API_KEY})
            assert response.status_code == 503
        assert client.get("/api/auth-check", headers={auth.ID_TOKEN_HEADER: token()}).status_code == 200
        assert client.get("/readyz").status_code == 200
        assert client.get("/livez").status_code == 200
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors == ["Missing or invalid authentication configuration: CI_DASHBOARD_API_CLIENTS_JSON"]


@pytest.mark.parametrize("duplicate", ["client_id", "digest", "json_field", "three_keys"])
def test_ambiguous_or_excess_rotation_configuration_is_rejected(
    secured_app, api_key_settings, monkeypatch, duplicate,
):
    record, configure = api_key_settings
    other = {**record, "client_id": "other", "keys": [dict(record["keys"][0])]}
    if duplicate == "client_id":
        other["client_id"] = record["client_id"]
        other["keys"][0]["sha256"] = sha256(b"B" * 43).hexdigest()
    if duplicate in {"client_id", "digest"}:
        configure([record, other])
    elif duplicate == "three_keys":
        record["keys"] = [record["keys"][0],
                          {**record["keys"][0], "sha256": sha256(b"B" * 43).hexdigest()},
                          {**record["keys"][0], "sha256": sha256(b"C" * 43).hexdigest()}]
        configure([record])
    else:
        raw = json.dumps([record]).replace('"client_id": "flaky"', '"client_id": "bad", "client_id": "flaky"')
        monkeypatch.setenv("CI_DASHBOARD_API_CLIENTS_JSON", raw)
        auth.get_api_clients.cache_clear()
    with TestClient(secured_app) as client:
        assert client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: API_KEY}).status_code == 503


@pytest.mark.parametrize("offset,status", [(-1, 200), (0, 401), (1, 401)])
def test_api_key_expiry_checked_on_each_request_with_cached_config(
    secured_app, api_key_settings, sqlite_engine, monkeypatch, offset, status,
):
    record, configure = api_key_settings
    record["keys"][0]["expires_at"] = "2030-01-01T00:00:00Z"
    configure([record])
    secured_app.dependency_overrides[get_engine] = lambda: sqlite_engine
    monkeypatch.setattr(auth.time, "time", lambda: 1893455999)
    with TestClient(secured_app) as client:
        assert client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: API_KEY}).status_code == 200
        monkeypatch.setattr(auth.time, "time", lambda: 1893456000 + offset)
        assert client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: API_KEY}).status_code == status


def test_key_rotation_and_client_permissions_do_not_merge(secured_app, api_key_settings, sqlite_engine):
    record, configure = api_key_settings
    record["allowed_paths"] = ["/api/v1/flaky/trend"]
    second_key = "B" * 43
    record["keys"].append({**record["keys"][0], "sha256": sha256(second_key.encode()).hexdigest()})
    other_key = "C" * 43
    other = {"client_id": "other", "allowed_paths": ["/api/v1/flaky/composition"],
             "keys": [{**record["keys"][0], "sha256": sha256(other_key.encode()).hexdigest()}]}
    configure([record, other])
    secured_app.dependency_overrides[get_engine] = lambda: sqlite_engine
    with TestClient(secured_app) as client:
        for key in (API_KEY, second_key):
            assert client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: key}).status_code == 200
            assert client.get("/api/v1/flaky/composition", headers={API_KEY_HEADER: key}).status_code == 403
        assert client.get("/api/v1/flaky/composition", headers={API_KEY_HEADER: other_key}).status_code == 200
        assert client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: other_key}).status_code == 403
        record["keys"].pop(0)
        configure([record, other])  # New process configuration after an operator restart.
        assert client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: API_KEY}).status_code == 401
        assert client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: second_key}).status_code == 200


def test_key_identity_is_audited_without_secrets_or_google_impersonation(
    secured_app, api_key_settings, sqlite_engine, caplog, token, monkeypatch,
):
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ALLOWED_EMAILS", "employee@pingcap.com")
    secured_app.dependency_overrides[get_engine] = lambda: sqlite_engine
    with caplog.at_level("INFO", logger="ci_dashboard.api.auth"), TestClient(secured_app) as client:
        assert client.get("/api/v1/flaky/trend?repo=private-query", headers={API_KEY_HEADER: API_KEY}).status_code == 200
        assert client.get("/api/v1/utilization/daily", headers={API_KEY_HEADER: API_KEY, auth.ID_TOKEN_HEADER: token()}).status_code == 403
        assert client.get("/unknown-private-path", headers={API_KEY_HEADER: "B" * 43}).status_code == 401
    records = [json.loads(r.getMessage()) for r in caplog.records if r.name == "ci_dashboard.api.auth"]
    assert [r["client_id"] for r in records] == ["flaky", "flaky", None]
    assert [r["result"] for r in records] == ["allow", "deny", "deny"]
    assert records[-1]["path"] == "<unregistered>"
    for sensitive in (API_KEY, "B" * 43, sha256(API_KEY.encode()).hexdigest(), "private-query", "unknown-private-path"):
        assert sensitive not in caplog.text


def test_query_cookie_and_claimed_client_id_are_not_api_credentials(secured_app, api_key_settings):
    with TestClient(secured_app) as client:
        response = client.get("/api/v1/flaky/trend", params={"api_key": API_KEY},
                              headers={"Cookie": f"api_key={API_KEY}", "X-API-Client-ID": "flaky"})
    assert response.status_code == 401


def test_uvicorn_emits_api_key_audit_without_test_logging_configuration(api_key_settings):
    record, _ = api_key_settings
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "ci_dashboard.api.main:app", "--host", "127.0.0.1",
         "--port", str(port)],
        env={"PYTHONPATH": str(Path(auth.__file__).parents[2]),
             "CI_DASHBOARD_API_CLIENTS_JSON": json.dumps([record])},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if process.poll() is not None:
                pytest.fail("test API server exited before accepting requests")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.fail("test API server did not start")
        response = httpx.get(
            f"http://127.0.0.1:{port}/api/v1/pages/cost?repo=private-query&api_key={API_KEY}",
            headers={API_KEY_HEADER: API_KEY}, timeout=5,
        )
        assert response.status_code == 403
    finally:
        process.terminate()
        try:
            output, _ = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            output, _ = process.communicate(timeout=5)
    assert '"auth_type": "api_key"' in output
    assert '"client_id": "flaky"' in output
    assert 'GET /api/v1/pages/cost HTTP/1.1' in output
    assert "private-query" not in output
    assert API_KEY not in output


def test_api_key_unhandled_business_errors_are_still_private(secured_app, api_key_settings):
    def broken_database():
        raise RuntimeError("private internal error")

    secured_app.dependency_overrides[get_engine] = broken_database
    with TestClient(secured_app, raise_server_exceptions=False) as client:
        response = client.get("/api/v1/flaky/trend", headers={API_KEY_HEADER: API_KEY})
    assert response.status_code == 500
    assert response.headers["cache-control"] == "private, no-store"
    assert "private internal error" not in response.text


def test_api_key_business_validation_errors_are_still_private(secured_app, api_key_settings, sqlite_engine):
    secured_app.dependency_overrides[get_engine] = lambda: sqlite_engine
    with TestClient(secured_app) as client:
        response = client.get("/api/v1/flaky/top-jobs?limit=not-an-integer", headers={API_KEY_HEADER: API_KEY})
    assert response.status_code == 422
    assert response.headers["cache-control"] == "private, no-store"
