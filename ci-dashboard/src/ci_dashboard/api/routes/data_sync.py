from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Condition, Thread
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from ci_dashboard.api.dependencies import get_engine
from ci_dashboard.api.queries import utilization as utilization_queries
from ci_dashboard.api.queries.data_sync import get_catalog, get_progress
from ci_dashboard.api.queries.data_sync_execution import get_execution
from ci_dashboard.api.routes.utilization import utilization_allowed

router = APIRouter(prefix="/api/v1/admin/data-sync", tags=["data-sync"])
LOG = logging.getLogger(__name__)
Section = Literal["catalog", "progress", "execution"]
_HEADERS = {"Cache-Control": "private, no-store"}
_TTLS = {"catalog": 600, "progress": 300, "execution": 60}
_REFRESH_FLOOR = 15
_WAIT_SECONDS = 4


def _read_section(section: Section) -> tuple[list[dict], bool]:
    if section == "execution":
        return get_execution()
    engine = get_engine()
    return get_catalog(engine) if section == "catalog" else get_progress(engine)


def _ttl(section: Section, rows: list[dict]) -> int:
    if section == "execution" and any(
        row.get("status") == "running"
        or any(step.get("active") or step.get("status") == "running"
               for step in row.get("steps", []))
        for row in rows
    ):
        return 15
    return _TTLS[section]


@dataclass(frozen=True)
class _Snapshot:
    rows: list[dict]
    partial: bool
    observed_at: str
    sampled_at: float
    ttl: int


@dataclass
class _Entry:
    condition: Condition = field(default_factory=Condition)
    snapshot: _Snapshot | None = None
    inflight: bool = False
    retry_at: float = float("-inf")
    failed: bool = False


class _SectionCache:
    def __init__(self, *, clock=time.monotonic, utc_now=lambda: datetime.now(UTC)):
        self._clock = clock
        self._utc_now = utc_now
        # Fixed keys: neither users nor query parameters can grow the cache.
        self._entries = {section: _Entry() for section in _TTLS}

    def _usable(self, entry: _Entry) -> bool:
        snapshot = entry.snapshot
        return snapshot is not None and self._clock() - snapshot.sampled_at < 2 * snapshot.ttl

    def _response(self, section: Section, entry: _Entry) -> dict:
        snapshot = entry.snapshot
        if not self._usable(entry):
            raise HTTPException(status_code=503, detail="data sync section unavailable", headers=_HEADERS)
        return {
            "section": section,
            "observedAt": snapshot.observed_at,
            "stale": entry.inflight or entry.failed or self._clock() - snapshot.sampled_at >= snapshot.ttl,
            "partial": snapshot.partial,
            "rows": snapshot.rows,
        }

    def _load(self, section: Section, entry: _Entry) -> None:
        try:
            sampled_at = self._clock()
            observed_at = self._utc_now().astimezone(UTC).isoformat()
            rows, partial = _read_section(section)
            snapshot = _Snapshot(rows, partial, observed_at, sampled_at, _ttl(section, rows))
        except Exception:
            # Source exceptions may contain SQL, templates or credentials; never expose them.
            LOG.warning("data sync %s read unavailable", section)
            with entry.condition:
                entry.failed = True
        else:
            with entry.condition:
                entry.snapshot = snapshot
                entry.failed = False
        finally:
            with entry.condition:
                entry.inflight = False
                entry.condition.notify_all()

    def get(self, section: Section, *, refresh: bool = False) -> dict:
        entry = self._entries[section]
        with entry.condition:
            now = self._clock()
            snapshot = entry.snapshot
            if (
                snapshot is not None and not entry.failed and not refresh
                and now - snapshot.sampled_at < snapshot.ttl
            ):
                return self._response(section, entry)
            if not entry.inflight:
                if now < entry.retry_at:
                    return self._response(section, entry)
                entry.inflight = True
                entry.retry_at = now + _REFRESH_FLOOR
                # Cold owners also wait on a bounded thread result, never on the DB pool itself.
                try:
                    Thread(target=self._load, args=(section, entry), daemon=True).start()
                except RuntimeError:
                    entry.inflight = False
                    entry.failed = True
                    entry.condition.notify_all()
            if refresh or not self._usable(entry):
                entry.condition.wait_for(lambda: not entry.inflight, timeout=_WAIT_SECONDS)
            return self._response(section, entry)


_cache = _SectionCache()


def _require_access(request: Request) -> None:
    if not utilization_allowed(request) or not utilization_queries.is_enabled():
        raise HTTPException(status_code=403, detail="resource utilization access required", headers=_HEADERS)


@router.get("")
def data_sync(request: Request, section: Section, refresh: bool = False) -> JSONResponse:
    _require_access(request)
    if set(request.query_params) - {"section", "refresh"} or any(
        len(request.query_params.getlist(key)) != 1 for key in request.query_params
    ):
        raise HTTPException(status_code=422, detail="unsupported data sync filter", headers=_HEADERS)
    payload = _cache.get(section, refresh=refresh)
    _require_access(request)
    return JSONResponse(payload, headers=_HEADERS)
