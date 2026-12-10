"""Verify company users or explicitly scoped API clients on every network path."""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from hashlib import sha256

import httpx
from fastapi import HTTPException
from google.auth import crypt, jwt
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.errors import ServerErrorMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

LOG = logging.getLogger(__name__)

ID_TOKEN_HEADER = "X-CI-Dashboard-ID-Token"
API_KEY_HEADER = "X-CI-Dashboard-API-Key"
# Adding an API is a reviewed code change, not a wildcard in a Secret.
API_KEY_ALLOWED_PATHS = frozenset({
    "/api/v1/flaky/trend", "/api/v1/flaky/composition",
    "/api/v1/flaky/distinct-case-counts", "/api/v1/flaky/case-flow-v2",
    "/api/v1/flaky/issue-weekly-rates", "/api/v1/flaky/top-cases",
    "/api/v1/flaky/top-jobs", "/api/v1/flaky/period-comparison",
    "/api/v1/pages/flaky", "/api/v1/pages/flaky/distinct_flaky_case_counts",
    "/api/v1/pages/flaky/issue_sections", "/api/v1/pages/flaky/issue_case_rates",
    "/api/v1/pages/flaky/chart_sections", "/api/v1/pages/flaky/top_jobs",
    "/api/v1/pages/flaky/failure_category_share", "/api/v1/pages/flaky/failure_category_trend",
    "/api/v1/pages/flaky/period_comparison",
})


@dataclass(frozen=True)
class _APIClient:
    client_id: str
    allowed_paths: frozenset[str]
    keys: tuple[tuple[str, float], ...]


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate configuration field")
    return value


@lru_cache(maxsize=1)
def get_api_clients() -> tuple[_APIClient, ...] | None:
    raw = os.environ.get("CI_DASHBOARD_API_CLIENTS_JSON")
    if raw is None:
        return ()
    try:
        records = json.loads(raw, object_pairs_hook=_unique_json_object)
        if not isinstance(records, list):
            raise ValueError("client list required")
        clients = []
        client_ids = set()
        digests = set()
        for record in records:
            if not isinstance(record, dict) or set(record) != {"client_id", "allowed_paths", "keys"}:
                raise ValueError("invalid client fields")
            client_id = record["client_id"]
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", client_id) or client_id in client_ids:
                raise ValueError("invalid client id")
            client_ids.add(client_id)
            paths = record["allowed_paths"]
            if not isinstance(paths, list) or not paths or any(
                not isinstance(path, str) or path not in API_KEY_ALLOWED_PATHS for path in paths
            ):
                raise ValueError("invalid API permissions")
            if not isinstance(record["keys"], list) or not 1 <= len(record["keys"]) <= 2:
                raise ValueError("one or two keys required")
            keys = []
            for key in record["keys"]:
                if not isinstance(key, dict) or set(key) != {"sha256", "expires_at"}:
                    raise ValueError("invalid key fields")
                digest, expires = key["sha256"], key["expires_at"]
                if not re.fullmatch(r"[0-9a-f]{64}", digest) or digest in digests:
                    raise ValueError("invalid key digest")
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", expires):
                    raise ValueError("UTC expiry required")
                digests.add(digest)
                keys.append((digest, datetime.fromisoformat(expires[:-1] + "+00:00").timestamp()))
            clients.append(_APIClient(client_id, frozenset(paths), tuple(keys)))
        return tuple(clients)
    except (ValueError, TypeError, OverflowError, RecursionError):
        _warn_configuration("CI_DASHBOARD_API_CLIENTS_JSON")
        # Cache failure too; Google requests/readiness must not depend on this configuration.
        return None


def _authenticate_api_key(tokens: list[str]) -> _APIClient:
    if len(tokens) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{43}", tokens[0]):
        raise HTTPException(status_code=401, detail="valid API key required")
    clients = get_api_clients()
    if clients is None:
        raise _unavailable()
    digest = sha256(tokens[0].encode("ascii")).hexdigest()
    now = time.time()
    for client in clients:
        if any(hmac.compare_digest(digest, key) and now < expires for key, expires in client.keys):
            return client
    raise HTTPException(status_code=401, detail="valid API key required")


GOOGLE_CERTS_URL = "https://www.googleapis.com/oauth2/v1/certs"
PROBE_PATHS = frozenset({"/healthz", "/livez", "/readyz"})
MAX_TOKEN_BYTES = 16384
CERT_CACHE_SECONDS = 3600
CERT_RETRY_SECONDS = 10
CERT_WAIT_SECONDS = 0.1
CLOCK_SKEW_SECONDS = 30


def _unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail="authentication unavailable")


def _unauthorized() -> HTTPException:
    return HTTPException(status_code=401, detail="valid company identity required")


class CompanyIdentityVerifier:
    def __init__(self, client_id: str, hosted_domains: frozenset[str]) -> None:
        self.client_id = client_id
        self.hosted_domains = hosted_domains
        self._cache: tuple[float, dict[str, str]] = (0.0, {})
        self._retry_at = 0.0
        self._lock = threading.Lock()

    def _get_certs(self, key_id: str) -> dict[str, str]:
        # A rotation probe must not disrupt identities whose cached keys are still valid.
        expires_at, certs = self._cache
        if time.monotonic() < expires_at and key_id in certs:
            return certs
        # Share fetches, but do not tie up worker threads behind a slow download.
        if not self._lock.acquire(timeout=CERT_WAIT_SECONDS):
            raise _unavailable()
        try:
            now = time.monotonic()
            expires_at, certs = self._cache
            if now < expires_at and (key_id in certs or now < self._retry_at):
                return certs
            if now < self._retry_at:
                raise _unavailable()
            try:
                response = httpx.get(GOOGLE_CERTS_URL, timeout=5.0, follow_redirects=False)
                response.raise_for_status()
                certs = response.json()
                max_age = re.search(
                    r"(?:^|,)\s*max-age=(\d+)", response.headers.get("Cache-Control", "")
                )
                lifetime = (
                    min(CERT_CACHE_SECONDS, max(60, int(max_age[1])))
                    if max_age
                    else CERT_CACHE_SECONDS
                )
                if (
                    not isinstance(certs, dict)
                    or not certs
                    or not all(
                        isinstance(key, str) and isinstance(value, str)
                        for key, value in certs.items()
                    )
                ):
                    raise ValueError("invalid certificate response")
                for certificate in certs.values():
                    crypt.RSAVerifier.from_string(certificate)
            except (httpx.HTTPError, ValueError, TypeError):
                self._retry_at = time.monotonic() + CERT_RETRY_SECONDS
                raise _unavailable() from None
            now = time.monotonic()
            self._cache = (now + lifetime, certs)
            # Rate-limit unknown-key refreshes after every download, including cold starts.
            self._retry_at = now + CERT_RETRY_SECONDS
            return certs
        finally:
            self._lock.release()

    def verify(self, token: str) -> str:
        if not token or len(token.encode("utf-8")) > MAX_TOKEN_BYTES:
            raise _unauthorized()
        try:
            header = jwt.decode_header(token)
            if (
                not isinstance(header, dict)
                or header.get("alg") != "RS256"
                or not isinstance(header.get("kid"), str)
                or not header["kid"]
            ):
                raise ValueError("invalid token header")
        except (ValueError, TypeError):
            raise _unauthorized() from None

        certs = self._get_certs(header["kid"])
        try:
            claims = jwt.decode(
                token,
                certs=certs,
                audience=self.client_id,
                clock_skew_in_seconds=CLOCK_SKEW_SECONDS,
            )
            if (
                claims.get("iss") not in ("accounts.google.com", "https://accounts.google.com")
                or type(claims.get("iat")) is not int
                or type(claims.get("exp")) is not int
                or claims["exp"] <= claims["iat"]
                or not isinstance(claims.get("sub"), str)
                or not claims["sub"]
                or not isinstance(claims.get("email"), str)
                or not claims["email"]
                or claims.get("azp", self.client_id) != self.client_id
            ):
                raise ValueError("invalid token claims")
        except (ValueError, TypeError, KeyError, AttributeError):
            # Do not expose library errors, claims or credentials in responses/logs.
            raise _unauthorized() from None
        if (
            claims.get("email_verified") is not True
            or not isinstance(claims.get("hd"), str)
            or claims["hd"] not in self.hosted_domains
        ):
            raise HTTPException(status_code=403, detail="company identity required")
        return claims["email"].strip().lower()


@lru_cache(maxsize=4)
def _warn_configuration(variable: str) -> None:
    LOG.error("Missing or invalid authentication configuration: %s", variable)


@lru_cache(maxsize=1)
def get_identity_verifier() -> CompanyIdentityVerifier | None:
    disabled = os.environ.get("CI_DASHBOARD_AUTH_DISABLED", "false").strip().lower()
    if disabled == "true":
        return None
    if disabled != "false":
        _warn_configuration("CI_DASHBOARD_AUTH_DISABLED")
        raise _unavailable()
    client_id = os.environ.get("CI_DASHBOARD_OIDC_CLIENT_ID", "").strip()
    domains = frozenset(
        domain.strip().lower()
        for domain in os.environ.get("CI_DASHBOARD_OIDC_HOSTED_DOMAINS", "").split(",")
        if domain.strip()
    )
    if not client_id:
        _warn_configuration("CI_DASHBOARD_OIDC_CLIENT_ID")
        raise _unavailable()
    if not domains or any("*" in domain for domain in domains):
        _warn_configuration("CI_DASHBOARD_OIDC_HOSTED_DOMAINS")
        raise _unavailable()
    return CompanyIdentityVerifier(client_id, domains)


def _audit_api_key(scope: Scope, result: str, reason: str) -> None:
    method = scope["method"]
    LOG.info("%s", json.dumps({
        "auth_type": "api_key", "client_id": scope["state"].get("api_client_id"),
        "method": method if method in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"} else "<other>",
        "path": scope["path"] if scope["path"] in API_KEY_ALLOWED_PATHS else "<unregistered>",
        "result": result, "reason": reason,
    }))


class CompanyIdentityMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        # Keep API-key error responses inside the no-store send wrapper, including uncaught 500s.
        self.machine_app = ServerErrorMiddleware(app)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or (
            scope["path"] in PROBE_PATHS and scope["method"] in {"GET", "HEAD"}
        ):
            await self.app(scope, receive, send)
            return
        tokens = Headers(scope=scope).getlist(API_KEY_HEADER)
        machine = bool(tokens)
        verifier = None
        state = scope.setdefault("state", {})
        state["verified_company_email"] = None
        state["api_client_id"] = None
        try:
            if machine:
                client = _authenticate_api_key(tokens)
                state["api_client_id"] = client.client_id
                if (
                    scope["method"] != "GET"
                    or scope["path"] not in client.allowed_paths
                    or scope.get("raw_path", scope["path"].encode()) != scope["path"].encode()
                ):
                    raise HTTPException(status_code=403, detail="API key access denied")
            else:
                verifier = get_identity_verifier()
                if verifier is not None:
                    tokens = Headers(scope=scope).getlist(ID_TOKEN_HEADER)
                    if len(tokens) != 1:
                        raise _unauthorized()
                    state["verified_company_email"] = await run_in_threadpool(
                        verifier.verify, tokens[0]
                    )
        except HTTPException as exc:
            if machine:
                _audit_api_key(scope, "deny", {401: "invalid_key", 403: "permission_denied", 503: "configuration_unavailable"}[exc.status_code])
            response = JSONResponse(
                {"detail": exc.detail},
                status_code=exc.status_code,
                headers={"Cache-Control": "private, no-store" if machine else "no-store"},
            )
            await response(scope, receive, send)
            return

        async def authenticated_send(message):
            if (
                (machine or verifier is not None and scope["path"].startswith("/api/"))
                and message["type"] == "http.response.start"
            ):
                MutableHeaders(scope=message)["Cache-Control"] = "private, no-store"
            await send(message)

        if machine:
            _audit_api_key(scope, "allow", "authorized")
        await (self.machine_app if machine else self.app)(scope, receive, authenticated_send)
