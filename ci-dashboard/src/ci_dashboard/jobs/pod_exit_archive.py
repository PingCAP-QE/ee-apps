"""Durable container exit evidence, independent of Pod cleanup events."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import ssl
import threading
from datetime import UTC, datetime
from urllib import error, parse, request

from sqlalchemy import text

from ci_dashboard.jobs.sync_pods import _parse_datetime

logger = logging.getLogger(__name__)
TABLE = "ci_l1_pod_container_exits"
LOG_TAIL_LINES = 200
LOG_LIMIT_BYTES = 65536
REQUEST_TIMEOUT = 3
MAX_LOG_ATTEMPTS = 3
STATUS_FIELDS = {
    "containerStatuses": "regular",
    "initContainerStatuses": "init",
    "ephemeralContainerStatuses": "ephemeral",
}


def enabled() -> bool:
    value = os.getenv("CI_DASHBOARD_POD_EXIT_ARCHIVE_ENABLED", "false").lower()
    if value not in {"true", "false"}:
        raise ValueError("CI_DASHBOARD_POD_EXIT_ARCHIVE_ENABLED must be true or false")
    return value == "true"


def container_exits(pod: dict, *, source_project: str) -> list[dict]:
    metadata = pod.get("metadata") or {}
    if not all(metadata.get(k) for k in ("namespace", "name", "uid")):
        return []
    rows = []
    for field, kind in STATUS_FIELDS.items():
        for status in (pod.get("status") or {}).get(field) or []:
            if not status.get("name"):
                continue
            for state_field in ("state", "lastState"):
                terminated = (status.get(state_field) or {}).get("terminated")
                if not isinstance(terminated, dict):
                    continue
                previous = state_field == "lastState"
                restart_count = max(0, int(status.get("restartCount") or 0) - int(previous))
                # Current and lastState representations of one exit share the same key.
                identity = [
                    source_project,
                    metadata["namespace"],
                    metadata["uid"],
                    kind,
                    status["name"],
                    restart_count,
                    terminated.get("finishedAt"),
                ]
                exit_code = terminated.get("exitCode")
                reason = terminated.get("reason")
                failed = exit_code != 0 or reason not in {None, "Completed"}
                rows.append(
                    {
                        "archive_key": hashlib.sha256(json.dumps(identity).encode()).hexdigest(),
                        "source_project": source_project,
                        "namespace_name": metadata["namespace"],
                        "pod_name": metadata["name"],
                        "pod_uid": metadata["uid"],
                        "node_name": (pod.get("spec") or {}).get("nodeName"),
                        "container_name": status["name"],
                        "container_kind": kind,
                        "container_id": terminated.get("containerID")
                        or (None if previous else status.get("containerID")),
                        "restart_count": restart_count,
                        "exit_code": exit_code,
                        "exit_signal": terminated.get("signal"),
                        "reason": (reason or "")[:128] or None,
                        "message": (terminated.get("message") or "")[:4096] or None,
                        "started_at": _parse_datetime(terminated.get("startedAt")),
                        "finished_at": _parse_datetime(terminated.get("finishedAt")),
                        "observed_at": datetime.now(UTC).replace(tzinfo=None),
                        "failed": int(failed),
                        "log_status": "PENDING" if failed else "NOT_REQUESTED",
                        "previous": previous,
                    }
                )
    return rows


class LogUnavailable(Exception):
    """A short status only; never persist an HTTP error body or bearer token."""


class ContainerLogReader:
    def __init__(self, *, base_url, token_provider, ca_file):
        self.base_url = base_url.rstrip("/")
        self.token_provider = token_provider
        self.ssl_context = ssl.create_default_context(cafile=ca_file)

    def _read(self, path, *, limit):
        for attempt in range(2):
            req = request.Request(
                self.base_url + path,
                headers={
                    "Authorization": f"Bearer {self.token_provider().strip()}",
                    "User-Agent": "ci-dashboard-container-exit-archive",
                },
            )
            try:
                with request.urlopen(
                    req, context=self.ssl_context, timeout=REQUEST_TIMEOUT
                ) as response:
                    return response.read(limit + 1)
            except error.HTTPError as exc:
                code = exc.code
                exc.close()
                if code == 401 and attempt == 0:
                    continue  # projected service-account tokens rotate
                raise LogUnavailable(f"HTTP_{code}") from None
            except TimeoutError:
                raise LogUnavailable("TIMEOUT") from None
            except error.URLError as exc:
                status = "TIMEOUT" if isinstance(exc.reason, TimeoutError) else "READ_ERROR"
                raise LogUnavailable(status) from None
            except OSError:
                raise LogUnavailable("READ_ERROR") from None
        raise LogUnavailable("HTTP_401")

    def _attempt(self, path, row):
        raw = self._read(path, limit=4 * 1024 * 1024)
        if len(raw) > 4 * 1024 * 1024:
            raise LogUnavailable("POD_RESPONSE_TOO_LARGE")
        try:
            pod = json.loads(raw)
        except (ValueError, TypeError):
            raise LogUnavailable("INVALID_POD_RESPONSE") from None
        if (pod.get("metadata") or {}).get("uid") != row["pod_uid"]:
            raise LogUnavailable("POD_REPLACED")
        for candidate in container_exits(pod, source_project=row["source_project"]):
            if candidate["archive_key"] == row["archive_key"]:
                return candidate["previous"]
        raise LogUnavailable("ATTEMPT_GONE")

    def read(self, row):
        # Revalidate the Pod UID and exit before and after reading. A restart can
        # otherwise silently attach the next attempt's logs to this exit.
        path = "/api/v1/namespaces/{}/pods/{}".format(
            parse.quote(row["namespace_name"], safe=""), parse.quote(row["pod_name"], safe="")
        )
        previous = self._attempt(path, row)
        query = parse.urlencode(
            {
                "container": row["container_name"],
                "previous": str(previous).lower(),
                "follow": "false",
                "timestamps": "true",
                "tailLines": LOG_TAIL_LINES,
                "limitBytes": LOG_LIMIT_BYTES,
            }
        )
        raw = self._read(path + "/log?" + query, limit=LOG_LIMIT_BYTES)
        if self._attempt(path, row) != previous:
            raise LogUnavailable("ATTEMPT_CHANGED")
        return raw[:LOG_LIMIT_BYTES].decode("utf-8", errors="replace"), len(raw) >= LOG_LIMIT_BYTES


class ContainerExitArchive:
    def __init__(self, *, engine, context, reader, workers=2, queue_size=256):
        self.engine = engine
        self.context = context
        self.reader = reader
        self.pending = queue.Queue(maxsize=queue_size)
        self.inflight = set()
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        # Fail before enabling a watcher with a missing migration; never CREATE at runtime.
        with engine.connect() as connection:
            connection.execute(text(f"SELECT archive_key FROM {TABLE} LIMIT 0"))
        self.threads = [
            threading.Thread(target=self._worker, daemon=True, name=f"container-exit-logs:{i}")
            for i in range(workers)
        ]
        for thread in self.threads:
            thread.start()

    def observe_pod(self, pod):
        for row in container_exits(pod, source_project=self.context.source_project):
            row.update(cluster_name=self.context.cluster_name, location=self.context.location)
            previous = row.pop("previous")
            # Metadata commits before log I/O or queue admission, including for a
            # DELETED watch object. Cleanup can never overwrite a previous exit.
            with self.engine.begin() as connection:
                columns = list(row)
                conflict = (
                    "ON CONFLICT(archive_key) DO NOTHING"
                    if connection.dialect.name == "sqlite"
                    else "ON DUPLICATE KEY UPDATE archive_key = archive_key"
                )
                connection.execute(
                    text(
                        f"INSERT INTO {TABLE} ({', '.join(columns)}) VALUES "
                        f"({', '.join(':' + col for col in columns)}) {conflict}"
                    ),
                    row,
                )
                existing = (
                    connection.execute(
                        text(
                            f"SELECT failed, log_status, log_attempts FROM {TABLE} WHERE archive_key=:key"
                        ),
                        {"key": row["archive_key"]},
                    )
                    .mappings()
                    .one()
                )
            if (
                not existing["failed"]
                or existing["log_status"] == "CAPTURED"
                or existing["log_attempts"] >= MAX_LOG_ATTEMPTS
            ):
                continue
            row["previous"] = previous
            with self.lock:
                if row["archive_key"] in self.inflight:
                    continue
                self.inflight.add(row["archive_key"])
                try:
                    self.pending.put_nowait(row)
                except queue.Full:
                    self.inflight.remove(row["archive_key"])
                    self._update(row, status="QUEUE_FULL")

    def _update(self, row, *, status, logs=None, truncated=False):
        with self.engine.begin() as connection:
            connection.execute(
                text(f"""
                UPDATE {TABLE} SET log_status=:status, log_text=:logs,
                  log_truncated=:truncated, log_tail_lines=:lines, log_limit_bytes=:bytes,
                  log_observed_at=:now
                WHERE archive_key=:key AND log_status <> 'CAPTURED'
            """),
                {
                    "status": status,
                    "logs": logs,
                    "truncated": int(truncated),
                    "lines": LOG_TAIL_LINES,
                    "bytes": LOG_LIMIT_BYTES,
                    "now": datetime.now(UTC).replace(tzinfo=None),
                    "key": row["archive_key"],
                },
            )

    def _capture(self, row):
        # Reserve durably before I/O. Relists racing a completed worker (or a
        # process restart) must not exceed the retry cap or refetch captured logs.
        with self.engine.begin() as connection:
            result = connection.execute(
                text(f"""
                UPDATE {TABLE} SET log_attempts=log_attempts+1, log_status='CAPTURING'
                WHERE archive_key=:key AND log_status <> 'CAPTURED'
                  AND log_attempts < :attempts
            """),
                {"key": row["archive_key"], "attempts": MAX_LOG_ATTEMPTS},
            )
            if not result.rowcount:
                return
        try:
            logs, truncated = self.reader.read(row)
            self._update(row, status="CAPTURED", logs=logs, truncated=truncated)
        except LogUnavailable as exc:
            self._update(row, status=str(exc))
        except Exception as exc:  # noqa: BLE001 -- isolate optional log collection
            # Do not log SQL parameters, response bodies, or application log contents.
            logger.warning("container exit log capture failed (%s)", type(exc).__name__)
            self._update(row, status="CAPTURE_ERROR")

    def _worker(self):
        while not self.stopping.is_set() or not self.pending.empty():
            try:
                row = self.pending.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._capture(row)
            except Exception as exc:  # noqa: BLE001 -- keep archive workers alive
                logger.warning("container exit archive write failed (%s)", type(exc).__name__)
            finally:
                with self.lock:
                    self.inflight.discard(row["archive_key"])
                self.pending.task_done()

    def close(self):
        self.stopping.set()
        for thread in self.threads:
            thread.join(timeout=5)
