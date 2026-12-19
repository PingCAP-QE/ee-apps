"""Failure-only, best-effort DB endpoint metadata. Never format exceptions or SQL."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
from datetime import datetime, timezone
from functools import wraps
from time import monotonic
from uuid import uuid4

logger = logging.getLogger(__name__)
RECORD_KEY = "ci_dashboard_connection_diagnostics"
_ERROR_CLASSES = {
    "OperationalError",
    "InterfaceError",
    "InternalError",
    "ProgrammingError",
    "IntegrityError",
    "DataError",
    "NotSupportedError",
    "TimeoutError",
    "OSError",
    "ConnectionRefusedError",
    "ConnectionResetError",
    "SSLError",
    "InvalidatePoolError",
    "DisconnectionError",
}


def best_effort(function):
    @wraps(function)
    def protected(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except Exception:
            return None  # Observability must not replace a result or the original error.

    return protected


@best_effort
def _utc():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@best_effort
def _clock():
    return monotonic()


@best_effort
def _endpoint(value):
    if not isinstance(value, tuple) or len(value) not in (2, 4):
        return None
    ip, port = value[:2]
    if (
        type(ip) is not str
        or len(ip) > 45
        or "%" in ip
        or type(port) is not int
        or not 0 <= port <= 65535
    ):
        return None
    # Never substitute a hostname, DNS answer, config value or Unix socket path.
    return (str(ipaddress.ip_address(ip)), port)


@best_effort
def _socket_endpoint(sock, getter):
    return _endpoint(getattr(sock, getter)())


class ConnectionDiagnostics:
    def __init__(self, attempt):
        self.attempt = attempt
        self.dial = 0
        self.connection_id = uuid4().hex
        self.started = _clock()
        self.captured_at = None
        self.local = None
        self.connected_peer = None
        self.attempted_peer = None
        self.phase = "mysql_connect_setup_unknown"
        self.reported = False

    @best_effort
    def set_phase(self, phase):
        self.phase = phase

    @best_effort
    def start_dial(self, peer):
        self.dial += 1
        self.connection_id = uuid4().hex
        self.local = self.connected_peer = self.captured_at = None
        self.attempted_peer = _endpoint(peer)
        self.phase = "tcp_connect"
        self.reported = False

    @best_effort
    def capture(self, sock, *, connected=True):
        self.local = _socket_endpoint(sock, "getsockname")
        self.connected_peer = _socket_endpoint(sock, "getpeername") if connected else None
        self.captured_at = _utc()

    @best_effort
    def failure(self, error, phase=None):
        if self.reported:
            return
        self.reported = True  # A sink that writes and then raises must not cause duplicates.
        now = _clock()
        code = error.args[0] if error.args else None
        error_class = type(error).__name__
        payload = {
            "connection_id": self.connection_id,
            "process_id": os.getpid(),
            "attempt": self.attempt,
            "dial": self.dial,
            "phase": phase or self.phase,
            "local": self.local,
            "connected_peer": self.connected_peer,
            "attempted_peer": self.attempted_peer,
            "captured_at_utc": self.captured_at,
            "observed_at_utc": _utc(),
            "elapsed_seconds": (
                max(0, now - self.started) if now is not None and self.started is not None else None
            ),
            "error_class": error_class if error_class in _ERROR_CLASSES else "unknown",
            "error_code": code if type(code) is int and -(2**63) <= code < 2**63 else None,
            "commit_outcome": "unknown" if (phase or self.phase) == "commit" else None,
        }
        logger.warning("database_connection_failure %s", json.dumps(payload, separators=(",", ":")))


@best_effort
def new_diagnostics(attempt):
    return ConnectionDiagnostics(attempt)


@best_effort
def observe(diagnostics, method, *args, **kwargs):
    return getattr(diagnostics, method)(*args, **kwargs)


@best_effort
def capture_connection(diagnostics, connection):
    observe(diagnostics, "capture", getattr(connection, "_sock", None))


@best_effort
def mark_connection(connection, phase):
    # Connection.info can reconnect an invalidated Connection; never use it here.
    diagnostics = connection._dbapi_connection.info.get(RECORD_KEY)
    observe(diagnostics, "set_phase", phase)


@best_effort
def remember(record, diagnostics):
    record.info[RECORD_KEY] = diagnostics


@best_effort
def forget(record):
    record.info.pop(RECORD_KEY, None)


@best_effort
def set_phase(record, phase):
    diagnostics = record.info.get(RECORD_KEY)
    if diagnostics is not None:
        diagnostics.phase = phase


@best_effort
def set_pending(pending, diagnostics):
    pending.set(diagnostics)


@best_effort
def connection_failure(context, pending):
    diagnostics = pending.get()
    if diagnostics is not None:
        pending.set(None)
        observe(diagnostics, "failure", context.original_exception)
    # Pre-ping has neither a pending connect nor a Connection: invalidation owns it.
    elif context.connection is not None and context.is_disconnect:
        diagnostics = context.connection._dbapi_connection.info.get(RECORD_KEY)
        phase = "statement" if context.execution_context is not None else None
        observe(diagnostics, "failure", context.original_exception, phase)


@best_effort
def pool_failure(connection, record, error):
    if error is not None:
        diagnostics = record.info.get(RECORD_KEY)
        phase = "pool_reset" if diagnostics.phase == "pool_reset" else "pool_invalidation"
        observe(diagnostics, "failure", error, phase)
