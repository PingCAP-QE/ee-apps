from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Barrier, Event, Lock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from ci_dashboard.api import auth
from ci_dashboard.api.main import create_app
from ci_dashboard.api.routes import data_sync as routes

PATH = "/api/v1/admin/data-sync"
SECTIONS = ("catalog", "progress", "execution")
NOW = datetime(2026, 12, 28, 4, tzinfo=UTC)
ROWS = [{"key": "ci/builds", "updatedThrough": None}]


class Clock:
    def __init__(self):
        self.seconds = 0

    def __call__(self):
        return self.seconds

    def utc_now(self):
        return NOW + timedelta(seconds=self.seconds)


@pytest.fixture
def cache(monkeypatch):
    clock = Clock()
    cache = routes._SectionCache(clock=clock, utc_now=clock.utc_now)
    monkeypatch.setattr(routes, "_cache", cache)
    return cache, clock


@pytest.fixture
def sources(monkeypatch):
    calls = []
    engine = object()

    def read(section):
        def source(*args):
            assert args == (() if section == "execution" else (engine,))
            calls.append(section)
            return [dict(row) for row in ROWS], False
        return source

    for section in SECTIONS:
        monkeypatch.setattr(routes, f"get_{section}", read(section))
    monkeypatch.setattr(routes, "get_engine", lambda: engine)
    return calls


@pytest.fixture
def secured_client(monkeypatch, local_api_auth, cache, sources):
    local_api_auth()
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ALLOWED_EMAILS", "ALLOWED@pingcap.com, other@pingcap.com")
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ENABLED", "true")

    class Verifier:
        def verify(self, token):
            if token == "unavailable":
                raise HTTPException(status_code=503, detail="authentication unavailable")
            if token not in {"allowed", "other", "outsider"}:
                raise HTTPException(status_code=401, detail="valid company identity required")
            return f"{token}@pingcap.com"

    monkeypatch.setattr(auth, "get_identity_verifier", lambda: Verifier())
    with TestClient(create_app()) as client:
        yield client


def get(client, section="catalog", identity="allowed", **kwargs):
    return client.get(
        PATH, params={"section": section, **kwargs},
        headers={auth.ID_TOKEN_HEADER: identity},
    )


@pytest.mark.parametrize("section", SECTIONS)
def test_sections_match_contract_and_share_only_authorized_snapshots(secured_client, sources, section):
    response = get(secured_client, section)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json() == {
        "section": section, "observedAt": NOW.isoformat(), "stale": False,
        "partial": False, "rows": ROWS,
    }
    assert get(secured_client, section, identity="other").json() == response.json()
    assert sources == [section]


@pytest.mark.parametrize("section", SECTIONS)
@pytest.mark.parametrize("restriction", ["outsider", "empty", "unset", "disabled"])
def test_authorization_precedes_even_warm_cache(
    secured_client, monkeypatch, cache, sources, section, restriction,
):
    assert get(secured_client, section).status_code == 200
    monkeypatch.setattr(cache[0], "get", lambda *_a, **_k: pytest.fail("must not touch warm cache"))
    identity = "allowed"
    if restriction == "outsider":
        identity = "outsider"
    elif restriction == "empty":
        monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ALLOWED_EMAILS", "")
    elif restriction == "unset":
        monkeypatch.delenv("CI_DASHBOARD_UTILIZATION_ALLOWED_EMAILS")
    else:
        monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ENABLED", "false")
    response = get(secured_client, section, identity=identity)
    assert response.status_code == 403
    assert response.headers["cache-control"] == "private, no-store"
    assert "rows" not in response.json()
    assert sources == [section]


@pytest.mark.parametrize("restriction", ["allowlist", "feature"])
def test_access_rechecked_after_source_read(secured_client, monkeypatch, restriction):
    def revoke():
        monkeypatch.setenv(
            "CI_DASHBOARD_UTILIZATION_ALLOWED_EMAILS" if restriction == "allowlist"
            else "CI_DASHBOARD_UTILIZATION_ENABLED", "",
        )
        return ROWS, False

    monkeypatch.setattr(routes, "get_execution", revoke)
    response = get(secured_client, "execution")
    assert response.status_code == 403
    assert "rows" not in response.json()


def test_local_unverified_identity_has_no_access(monkeypatch, cache, sources):
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ALLOWED_EMAILS", "allowed@pingcap.com")
    monkeypatch.setenv("CI_DASHBOARD_UTILIZATION_ENABLED", "true")
    with TestClient(create_app()) as client:
        assert client.get(PATH, params={"section": "catalog"}).status_code == 403
    assert sources == []


@pytest.mark.parametrize("identity,status", [(None, 401), ("invalid", 401), ("unavailable", 503)])
def test_production_auth_failures_do_not_read_sources(secured_client, sources, identity, status):
    headers = {} if identity is None else {auth.ID_TOKEN_HEADER: identity}
    response = secured_client.get(PATH, params={"section": "catalog"}, headers=headers)
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    assert sources == []


@pytest.mark.parametrize("section", SECTIONS)
def test_valid_api_key_is_denied_before_cache(secured_client, sources, monkeypatch, section):
    key = "A" * 43  # Non-secret test fixture, not a deployed key.
    monkeypatch.setenv("CI_DASHBOARD_API_CLIENTS_JSON", json.dumps([{
        "client_id": "flaky-test", "allowed_paths": ["/api/v1/flaky/trend"],
        "keys": [{"sha256": sha256(key.encode()).hexdigest(), "expires_at": "2099-01-01T00:00:00Z"}],
    }]))
    auth.get_api_clients.cache_clear()
    response = secured_client.get(
        PATH, params={"section": section},
        headers={auth.API_KEY_HEADER: key, auth.ID_TOKEN_HEADER: "allowed"},
    )
    assert response.status_code == 403
    assert response.headers["cache-control"] == "private, no-store"
    assert sources == []


@pytest.mark.parametrize("params", [
    {}, {"section": "freshness"}, {"section": "catalog", "refresh": "invalid"},
    {"section": "catalog", "account": "arbitrary"},
    [("section", "catalog"), ("section", "execution")],
    [("section", "catalog"), ("refresh", "true"), ("refresh", "false")],
])
def test_fixed_query_contract(secured_client, sources, params):
    response = secured_client.get(PATH, params=params, headers={auth.ID_TOKEN_HEADER: "allowed"})
    assert response.status_code == 422
    assert response.headers["cache-control"] == "private, no-store"
    assert sources == []


def test_read_only_endpoint_has_no_trigger(secured_client, sources):
    response = secured_client.post(PATH, params={"section": "execution"})
    assert response.status_code == 401
    response = secured_client.post(
        PATH, params={"section": "execution"}, headers={auth.ID_TOKEN_HEADER: "allowed"},
    )
    assert response.status_code == 405
    assert sources == []


def test_execution_does_not_build_database_engine(secured_client, monkeypatch, sources):
    monkeypatch.setattr(routes, "get_engine", lambda: pytest.fail("execution is DB-independent"))
    assert get(secured_client, "execution").status_code == 200
    assert sources == ["execution"]


@pytest.mark.parametrize("section", ["catalog", "progress"])
def test_engine_configuration_failure_is_unavailable(secured_client, monkeypatch, sources, section):
    def fail():
        raise ValueError("private database configuration")

    monkeypatch.setattr(routes, "get_engine", fail)
    response = get(secured_client, section)
    assert response.status_code == 503
    assert response.json() == {"detail": "data sync section unavailable"}
    assert sources == []


def test_section_failure_is_generic_and_does_not_block_other_sections(
    secured_client, monkeypatch, sources, caplog,
):
    secret = "sensitive SQL/template/token"

    def fail(_engine):
        raise RuntimeError(secret)

    monkeypatch.setattr(routes, "get_catalog", fail)
    response = get(secured_client)
    assert response.status_code == 503
    assert response.json() == {"detail": "data sync section unavailable"}
    assert response.headers["cache-control"] == "private, no-store"
    assert secret not in response.text and secret not in caplog.text
    assert get(secured_client, "progress").status_code == 200
    assert get(secured_client, "execution").status_code == 200
    assert sources == ["progress", "execution"]


def test_partial_and_empty_source_result_are_not_fabricated(secured_client, monkeypatch):
    monkeypatch.setattr(routes, "get_catalog", lambda _engine: ([], True))
    response = get(secured_client)
    assert response.status_code == 200
    assert response.json() == {
        "section": "catalog", "observedAt": NOW.isoformat(), "stale": False,
        "partial": True, "rows": [],
    }


def wait_for_refresh(cache, section):
    entry = cache._entries[section]
    with entry.condition:
        assert entry.condition.wait_for(lambda: not entry.inflight, timeout=3)


@pytest.mark.parametrize("section,ttl", [("catalog", 600), ("progress", 300), ("execution", 60)])
def test_ttl_boundary_and_async_stale_revalidation(cache, monkeypatch, section, ttl):
    cache, clock = cache
    started, release = Event(), Event()
    calls = []

    def read(which):
        assert which == section
        calls.append(which)
        if len(calls) == 2:
            started.set()
            assert release.wait(3)
        return [{"key": "sample", "status": "success", "version": len(calls)}], False

    monkeypatch.setattr(routes, "_read_section", read)
    first = cache.get(section)
    clock.seconds = ttl - 0.01
    assert cache.get(section) == first
    clock.seconds = ttl
    try:
        stale = cache.get(section)
        assert started.wait(3)
        assert stale == {**first, "stale": True}
        assert cache.get(section) == stale
        assert len(calls) == 2
    finally:
        release.set()
        wait_for_refresh(cache, section)
    fresh = cache.get(section)
    assert fresh["rows"][0]["version"] == 2 and not fresh["stale"]
    assert fresh["observedAt"] == (NOW + timedelta(seconds=ttl)).isoformat()


@pytest.mark.parametrize("active_row", [
    {"status": "running"},
    {"status": "failed", "steps": [{"active": True, "status": "failed"}]},
    {"status": "unknown", "steps": [{"status": "running"}]},
])
def test_execution_activity_uses_short_ttl_and_stale_bound(cache, monkeypatch, active_row):
    cache, clock = cache
    calls = []

    def read(_section):
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("unavailable")
        return [{"key": "ci/builds", **active_row}], False

    monkeypatch.setattr(routes, "_read_section", read)
    first = cache.get("execution")
    clock.seconds = 14.99
    assert cache.get("execution") == first
    clock.seconds = 15
    assert cache.get("execution")["stale"]
    wait_for_refresh(cache, "execution")
    clock.seconds = 29.99
    assert cache.get("execution")["stale"]
    clock.seconds = 30
    with pytest.raises(HTTPException) as error:
        cache.get("execution")
    assert error.value.status_code == 503


@pytest.mark.parametrize("section,ttl", [("catalog", 600), ("progress", 300), ("execution", 60)])
def test_failed_revalidation_retains_snapshot_only_until_two_ttls(cache, monkeypatch, section, ttl):
    cache, clock = cache
    calls = []

    def read(_section):
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("unavailable")
        return ROWS, True

    monkeypatch.setattr(routes, "_read_section", read)
    first = cache.get(section)
    clock.seconds = ttl
    assert cache.get(section)["stale"]
    wait_for_refresh(cache, section)
    assert cache.get(section) == {**first, "stale": True}
    assert len(calls) == 2  # Failed reads cannot hammer the source.
    clock.seconds = 2 * ttl
    with pytest.raises(HTTPException) as error:
        cache.get(section)
    assert error.value.status_code == 503
    assert len(calls) == 3
    assert cache._entries[section].snapshot.observed_at == first["observedAt"]


def test_manual_refresh_floor_and_failure_mark_old_snapshot_stale(cache, monkeypatch):
    cache, clock = cache
    calls = []

    def read(_section):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("unavailable")
        return [{"key": "sample", "version": len(calls)}], False

    monkeypatch.setattr(routes, "_read_section", read)
    first = cache.get("catalog")
    for second in (0, 1, 14.99):
        clock.seconds = second
        assert cache.get("catalog", refresh=True) == first
    assert len(calls) == 1
    clock.seconds = 15
    cache.get("catalog", refresh=True)
    wait_for_refresh(cache, "catalog")
    assert cache.get("catalog") == {**first, "stale": True}
    assert len(calls) == 2
    clock.seconds = 30
    cache.get("catalog", refresh=True)
    wait_for_refresh(cache, "catalog")
    fresh = cache.get("catalog")
    assert fresh["rows"] == [{"key": "sample", "version": 3}]
    assert fresh["stale"] is False


def test_manual_refresh_waits_for_new_result_inside_fresh_ttl(secured_client, monkeypatch, cache):
    _cache, clock = cache
    first = get(secured_client).json()
    clock.seconds = 15
    new_rows = [{"key": "ci/builds", "updatedThrough": "2026-12-27"}]
    monkeypatch.setattr(routes, "get_catalog", lambda _engine: (new_rows, False))
    response = get(secured_client, refresh=True)
    assert response.status_code == 200
    assert response.json() == {
        **first, "observedAt": (NOW + timedelta(seconds=15)).isoformat(), "rows": new_rows,
    }
    assert response.json()["stale"] is False


def test_manual_refreshes_wait_for_one_shared_result(cache, monkeypatch):
    cache, clock = cache
    started, release = Event(), Event()
    calls = []

    def read(_section):
        calls.append(1)
        if len(calls) == 2:
            started.set()
            assert release.wait(3)
        return [{"key": "sample", "version": len(calls)}], False

    monkeypatch.setattr(routes, "_read_section", read)
    first = cache.get("catalog")
    clock.seconds = 15
    with ThreadPoolExecutor(max_workers=4) as pool:
        owner = pool.submit(cache.get, "catalog", refresh=True)
        try:
            assert started.wait(3)
            assert not owner.done()
            # Other readers cannot mistake the pending manual refresh for a fresh snapshot.
            assert cache.get("catalog") == {**first, "stale": True}
            waiters = [pool.submit(cache.get, "catalog", refresh=True) for _ in range(3)]
        finally:
            release.set()
        responses = [future.result(timeout=3) for future in [owner, *waiters]]
    assert len(calls) == 2
    assert all(response == responses[0] for response in responses)
    assert responses[0]["rows"][0]["version"] == 2
    assert responses[0]["stale"] is False


def test_manual_refresh_wait_timeout_is_stale_and_respects_expiry(cache, monkeypatch):
    cache, clock = cache
    started, release = Event(), Event()
    calls = []

    def read(_section):
        calls.append(1)
        if len(calls) == 2:
            started.set()
            assert release.wait(3)
        return ROWS, False

    monkeypatch.setattr(routes, "_read_section", read)
    first = cache.get("catalog")
    monkeypatch.setattr(routes, "_WAIT_SECONDS", 0)
    clock.seconds = 15
    try:
        assert cache.get("catalog", refresh=True) == {**first, "stale": True}
        assert started.wait(3)
        assert cache.get("catalog", refresh=True)["stale"]
        clock.seconds = 1200
        with pytest.raises(HTTPException) as error:
            cache.get("catalog", refresh=True)
        assert error.value.status_code == 503
        assert len(calls) == 2
    finally:
        release.set()
        wait_for_refresh(cache, "catalog")


def test_cold_failures_are_rate_limited_even_with_manual_refresh(cache, monkeypatch):
    cache, clock = cache
    calls = []

    def fail(_section):
        calls.append(1)
        raise ValueError("not configured")

    monkeypatch.setattr(routes, "_read_section", fail)
    for second in (0, 0, 1, 14.99, 15):
        clock.seconds = second
        with pytest.raises(HTTPException) as error:
            cache.get("catalog", refresh=True)
        assert error.value.status_code == 503
    assert len(calls) == 2


def test_cold_concurrent_requests_coalesce(cache, monkeypatch):
    cache, _clock = cache
    workers = 8
    barrier, started, release = Barrier(workers), Event(), Event()
    calls = []
    lock = Lock()

    def read(_section):
        with lock:
            calls.append(1)
        started.set()
        assert release.wait(3)
        return ROWS, False

    def request():
        barrier.wait(timeout=3)
        return cache.get("catalog")

    monkeypatch.setattr(routes, "_read_section", read)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(request) for _ in range(workers)]
        try:
            assert started.wait(3)
        finally:
            release.set()
        results = [future.result(timeout=3) for future in futures]
    assert all(result == results[0] for result in results)
    assert calls == [1]


def test_first_cold_http_request_returns_within_four_second_budget(
    secured_client, cache, sources, monkeypatch,
):
    cache, clock = cache
    started, release = Event(), Event()
    calls = []
    original_engine = routes.get_engine

    def blocked_engine():
        calls.append(1)
        started.set()
        assert release.wait(12)
        return original_engine()

    monkeypatch.setattr(routes, "get_engine", blocked_engine)
    with ThreadPoolExecutor(max_workers=1) as pool:
        began = time.monotonic()
        request = pool.submit(get, secured_client)
        try:
            assert started.wait(1)
            response = request.result(timeout=4.7)
            assert time.monotonic() - began < 4.8
            assert response.status_code == 503
            assert response.headers["cache-control"] == "private, no-store"
            assert cache._entries["catalog"].inflight
            assert calls == [1] and sources == []
            # Even after the retry floor, follow-ups must join the original blocked read.
            clock.seconds = 16
            monkeypatch.setattr(routes, "_WAIT_SECONDS", 0)
            for refresh in (False, True):
                assert get(secured_client, refresh=refresh).status_code == 503
            assert calls == [1] and sources == []
        finally:
            release.set()
            wait_for_refresh(cache, "catalog")
    assert get(secured_client).status_code == 200
    assert calls == [1] and sources == ["catalog"]


@pytest.mark.parametrize("refresh", [False, True])
def test_cold_timeouts_keep_original_inflight_without_duplicate_read(cache, monkeypatch, refresh):
    cache, clock = cache
    started, release = Event(), Event()
    calls = []

    def read(_section):
        calls.append(1)
        started.set()
        assert release.wait(3)
        return ROWS, False

    monkeypatch.setattr(routes, "_read_section", read)
    monkeypatch.setattr(routes, "_WAIT_SECONDS", 0.02)
    try:
        with pytest.raises(HTTPException) as error:
            cache.get("catalog", refresh=refresh)
        assert error.value.status_code == 503
        assert started.wait(1)
        clock.seconds = 16
        for waiter_refresh in (False, True):
            with pytest.raises(HTTPException) as error:
                cache.get("catalog", refresh=waiter_refresh)
            assert error.value.status_code == 503
        assert calls == [1]
        assert cache._entries["catalog"].inflight
    finally:
        release.set()
        wait_for_refresh(cache, "catalog")
    assert cache.get("catalog")["rows"] == ROWS


def test_source_sections_have_independent_locks(cache, monkeypatch):
    cache, _clock = cache
    started, release = Event(), Event()

    def read(section):
        if section == "execution":
            started.set()
            assert release.wait(3)
        return ROWS, False

    monkeypatch.setattr(routes, "_read_section", read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        execution = pool.submit(cache.get, "execution")
        try:
            assert started.wait(3)
            assert cache.get("catalog")["rows"] == ROWS
            assert cache.get("progress")["rows"] == ROWS
        finally:
            release.set()
        assert execution.result(timeout=3)["rows"] == ROWS
    assert set(cache._entries) == set(SECTIONS)


def test_observation_age_includes_slow_read_time(cache, monkeypatch):
    cache, clock = cache

    def read(_section):
        clock.seconds += 601
        return ROWS, False

    monkeypatch.setattr(routes, "_read_section", read)
    response = cache.get("catalog")
    assert response["observedAt"] == NOW.isoformat()
    assert response["stale"] is True


def test_unusable_slow_result_is_not_returned_as_fresh(cache, monkeypatch):
    cache, clock = cache

    def read(_section):
        clock.seconds += 1200
        return ROWS, False

    monkeypatch.setattr(routes, "_read_section", read)
    with pytest.raises(HTTPException) as error:
        cache.get("catalog")
    assert error.value.status_code == 503


def test_thread_start_failure_keeps_stale_and_releases_singleflight(cache, monkeypatch):
    cache, clock = cache
    monkeypatch.setattr(routes, "_read_section", lambda _: (ROWS, False))
    first = cache.get("catalog")

    class UnavailableThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            raise RuntimeError("thread unavailable")

    monkeypatch.setattr(routes, "Thread", UnavailableThread)
    clock.seconds = 600
    assert cache.get("catalog") == {**first, "stale": True}
    assert cache._entries["catalog"].inflight is False
    assert cache.get("catalog")["stale"]
