"""Offline product wiring tests: real engines/driver, controlled socket or DBAPI boundary."""

from __future__ import annotations

import io
import json
import logging
import socket
from types import SimpleNamespace

import pymysql
import pytest

from ci_dashboard.common import db
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from unittest.mock import MagicMock
from ci_dashboard.common.config import load_settings


def failures(caplog):
    return [
        json.loads(r.getMessage().split(" ", 1)[1])
        for r in caplog.records
        if r.getMessage().startswith("database_connection_failure ")
    ]


class Peer:
    def __init__(self, port=41001):
        self.port = port
        self.closed = False

    def connect(self, peer):
        self.peer = peer

    def settimeout(self, seconds):
        self.timeout = seconds

    def setsockopt(self, *args):
        pass

    def getsockname(self):
        if self.closed:
            raise OSError("closed")
        return ("192.0.2.10", self.port)

    def getpeername(self):
        if self.closed:
            raise OSError("closed")
        return self.peer

    def makefile(self, mode):
        return io.BytesIO()  # real PyMySQL fails while reading the greeting

    def close(self):
        self.closed = True


def api_engine(monkeypatch, peers):
    engine = db.build_engine(
        load_settings(
            {
                "CI_DASHBOARD_DB_URL": "mysql+pymysql://ci@db.invalid/dashboard",
            }
        ),
        retry_connect_timeout=True,
    )
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.51.100.21", 3306)),
        ],
    )
    sockets = iter(peers)
    monkeypatch.setattr(socket, "socket", lambda *a: next(sockets))
    monkeypatch.setattr(db.time, "sleep", lambda _: None)
    return engine


def test_setup_failure_keeps_endpoints_after_real_driver_clears_socket(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    peers = [Peer(41001), Peer(41002)]
    engine = api_engine(monkeypatch, peers)
    try:
        with pytest.raises(pymysql.OperationalError) as raised:
            engine.pool._creator(None)
        assert raised.value.args[0] == 2013
        assert all(p.closed for p in peers)
        rows = failures(caplog)
        assert len(rows) == 2
        assert rows[0]["local"] == ["192.0.2.10", 41001]
        assert rows[1]["local"] == ["192.0.2.10", 41002]
        assert rows[0]["connected_peer"] == ["198.51.100.21", 3306]
        assert rows[0]["phase"] == "mysql_connect_setup_unknown"
        assert [r["attempt"] for r in rows] == [1, 2]
        assert rows[0]["connection_id"] != rows[1]["connection_id"]
        assert rows[0]["error_code"] == 2013
        assert rows[0]["error_class"] == "OperationalError"
        assert rows[0]["observed_at_utc"].endswith("+00:00")
        assert rows[0]["captured_at_utc"].endswith("+00:00")
        assert rows[0]["elapsed_seconds"] >= 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("getter_fails", [False, True])
def test_tcp_failure_never_fabricates_connected_peer(monkeypatch, caplog, getter_fails):
    class Refused(Peer):
        def connect(self, peer):
            raise ConnectionRefusedError(61, "sensitive-error-marker")

        def getsockname(self):
            if getter_fails:
                raise OSError("metadata unavailable")
            return super().getsockname()

    peers = [Refused(41101), Refused(41102)]
    engine = api_engine(monkeypatch, peers)
    try:
        with pytest.raises(pymysql.OperationalError) as raised:
            engine.pool._creator(None)
        assert raised.value.args[0] == 2003
        rows = failures(caplog)
        assert len(rows) == 2
        assert all(r["connected_peer"] is None for r in rows)
        assert all(r["attempted_peer"] == ["198.51.100.21", 3306] for r in rows)
        assert all(r["phase"] == "tcp_connect" for r in rows)
        assert rows[0]["local"] == (None if getter_fails else ["192.0.2.10", 41101])
        assert "sensitive-error-marker" not in json.dumps(rows)
        assert all(p.closed for p in peers)
    finally:
        engine.dispose()


def pooled_engine(monkeypatch, *connections):
    engine = db.build_engine(
        load_settings(
            {
                "CI_DASHBOARD_DB_URL": "mysql+pymysql://ci@db.invalid/dashboard",
            }
        )
    )
    monkeypatch.setattr(engine.dialect.loaded_dbapi, "connect", MagicMock(side_effect=connections))
    monkeypatch.setattr(engine.dialect, "initialize", lambda _: None)
    return engine


def connection(port):
    conn = MagicMock()
    conn.character_set_name.return_value = "utf8mb4"
    conn._sock = Peer(port)
    conn._sock.connect(("198.51.100.21", 3306))
    conn.cursor.return_value.description = None
    conn.cursor.return_value.rowcount = 1
    return conn


def disconnect(conn, error):
    conn._sock.close()
    conn._sock = None  # what real PyMySQL does before SQLAlchemy sees an I/O failure
    raise error


def test_pool_reuse_reconnect_and_statement_failure_do_not_reuse_old_epoch(monkeypatch, caplog):
    first, second = connection(42001), connection(42002)
    engine = pooled_engine(monkeypatch, first, second)
    error = pymysql.OperationalError(2013, "private sql password marker")
    try:
        with engine.connect() as c:
            assert c.connection.driver_connection is first
        assert failures(caplog) == []  # no success log per connection or request
        first.ping.side_effect = lambda *a: disconnect(first, error)
        with engine.connect() as c:
            assert c.connection.driver_connection is second
            second.cursor.return_value.execute.side_effect = lambda *a: disconnect(second, error)
            with pytest.raises(DBAPIError) as raised:
                c.execute(text("SELECT :private_parameter"), {"private_parameter": "secret-marker"})
            assert raised.value.orig is error
        rows = failures(caplog)
        assert len(rows) == 2
        assert rows[0]["phase"] == "pool_invalidation"
        assert rows[0]["error_class"] == "InvalidatePoolError"
        assert rows[0]["error_code"] is None  # pool's synthetic error has no driver code
        assert rows[1]["phase"] == "statement"
        assert rows[0]["local"] == ["192.0.2.10", 42001]
        assert rows[1]["local"] == ["192.0.2.10", 42002]
        assert rows[0]["connection_id"] != rows[1]["connection_id"]
        assert "private" not in json.dumps(rows)
        assert "secret-marker" not in json.dumps(rows)
    finally:
        engine.dispose()


def test_commit_failure_is_unknown_and_is_never_replayed(monkeypatch, caplog):
    conn = connection(43001)
    engine = pooled_engine(monkeypatch, conn)
    error = pymysql.OperationalError(2013, "commit response lost")
    try:
        with engine.connect() as c:
            transaction = c.begin()
            conn.commit.side_effect = lambda: disconnect(conn, error)
            with pytest.raises(DBAPIError) as raised:
                transaction.commit()
            assert raised.value.orig is error
        (row,) = failures(caplog)
        assert row["phase"] == "commit"
        assert row["commit_outcome"] == "unknown"
        assert row["local"] == ["192.0.2.10", 43001]
        assert conn.commit.call_count == 1
        assert engine.dialect.loaded_dbapi.connect.call_count == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("phase", ["commit", "rollback"])
def test_transaction_phase_does_not_leak_into_next_statement(monkeypatch, caplog, phase):
    conn = connection(43002)
    engine = pooled_engine(monkeypatch, conn)
    error = pymysql.OperationalError(2013, "statement response lost")
    try:
        with engine.connect() as c:
            c.begin()
            getattr(c, phase)()
            conn.cursor.return_value.execute.side_effect = lambda *a: disconnect(conn, error)
            with pytest.raises(DBAPIError) as raised:
                c.execute(text("SELECT 1"))
            assert raised.value.orig is error
        (row,) = failures(caplog)
        assert row["phase"] == "statement"
        assert row["commit_outcome"] is None
    finally:
        engine.dispose()


def test_non_disconnect_statement_error_does_not_hide_later_disconnect(monkeypatch, caplog):
    conn = connection(43003)
    engine = pooled_engine(monkeypatch, conn)
    syntax = pymysql.ProgrammingError(1064, "secret SQL")
    lost = pymysql.OperationalError(2013, "response lost")
    try:
        with engine.connect() as c:
            conn.cursor.return_value.execute.side_effect = syntax
            with pytest.raises(DBAPIError) as raised:
                c.execute(text("bad statement"))
            assert raised.value.orig is syntax
            assert failures(caplog) == []
            conn.cursor.return_value.execute.side_effect = lambda *a: disconnect(conn, lost)
            with pytest.raises(DBAPIError) as raised:
                c.execute(text("SELECT 1"))
            assert raised.value.orig is lost
        (row,) = failures(caplog)
        assert row["error_code"] == 2013
    finally:
        engine.dispose()


@pytest.mark.parametrize("fault", ["clock", "utc", "getter", "logger", "id"])
def test_metadata_failure_cannot_change_product_results_or_original_error(
    monkeypatch, caplog, fault
):
    from ci_dashboard.common import db_diagnostics

    conn = connection(44002)
    engine = pooled_engine(monkeypatch, conn)
    original = pymysql.OperationalError(2013, "original-error-marker")

    def broken(*args, **kwargs):
        raise RuntimeError("metadata-failure-marker")

    if fault == "clock":
        monkeypatch.setattr(db_diagnostics, "monotonic", broken)
    elif fault == "utc":
        monkeypatch.setattr(db_diagnostics, "datetime", SimpleNamespace(now=broken))
    elif fault == "getter":
        conn._sock.getsockname = broken
        conn._sock.getpeername = broken
    elif fault == "logger":
        monkeypatch.setattr(db_diagnostics.logger, "warning", broken)
    else:
        monkeypatch.setattr(db_diagnostics, "uuid4", broken)
    try:
        with engine.connect() as c:
            assert c.connection.driver_connection is conn
            result = c.execute(text("SELECT 1"))
            assert result.rowcount == 1
            conn.cursor.return_value.execute.side_effect = lambda *a: disconnect(conn, original)
            with pytest.raises(DBAPIError) as raised:
                c.execute(text("SELECT 2"))
            assert raised.value.orig is original
        assert engine.dialect.loaded_dbapi.connect.call_count == 1
        rows = failures(caplog)
        if fault in {"logger", "id"}:
            assert rows == []
        else:
            (row,) = rows
            if fault == "clock":
                assert row["elapsed_seconds"] is None
            elif fault == "utc":
                assert row["captured_at_utc"] is row["observed_at_utc"] is None
            else:
                assert row["local"] is row["connected_peer"] is None
    finally:
        engine.dispose()


@pytest.mark.parametrize("code", ["sensitive-marker", 2**100, None, True])
def test_new_logs_are_whitelisted_and_bounded_even_with_huge_exception_text(
    monkeypatch, caplog, code
):
    error = pymysql.OperationalError(code, "sensitive-marker" * 10000)
    engine = pooled_engine(monkeypatch, error)
    try:
        with pytest.raises(pymysql.OperationalError) as raised:
            engine.pool._creator(None)
        assert raised.value is error
        (row,) = failures(caplog)
        assert set(row) == {
            "connection_id",
            "process_id",
            "attempt",
            "dial",
            "phase",
            "local",
            "connected_peer",
            "attempted_peer",
            "captured_at_utc",
            "observed_at_utc",
            "elapsed_seconds",
            "error_class",
            "error_code",
            "commit_outcome",
        }
        assert row["error_code"] is None
        assert row["local"] is row["connected_peer"] is row["attempted_peer"] is None
        assert "sensitive-marker" not in json.dumps(row)
        assert len(json.dumps(row).encode()) < 2048
        assert engine.dialect.loaded_dbapi.connect.call_count == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("setup", ["set_names", "initialize"])
def test_sqlalchemy_connection_setup_failure_has_captured_identity(monkeypatch, caplog, setup):
    conn = connection(44003)
    engine = pooled_engine(monkeypatch, conn)
    error = pymysql.OperationalError(2013, "setup response lost")
    if setup == "set_names":
        conn.cursor.return_value.execute.side_effect = lambda *a: disconnect(conn, error)
    else:

        def initialize(c):
            conn.cursor.return_value.execute.side_effect = lambda *a: disconnect(conn, error)
            c.exec_driver_sql("SELECT VERSION()")

        monkeypatch.setattr(engine.dialect, "initialize", initialize)
    try:
        with pytest.raises(DBAPIError) as raised:
            engine.connect()
        assert raised.value.orig is error
        (row,) = failures(caplog)
        assert row["phase"] == "pool_connection_setup"
        assert row["error_code"] == 2013
        assert row["local"] == ["192.0.2.10", 44003]
        assert row["connected_peer"] == ["198.51.100.21", 3306]
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "endpoint",
    [
        ("db.invalid", 3306),
        ("x" * 200, 3306),
        ("192.0.2.10", -1),
        ("192.0.2.10", "private-marker"),
        ("fe80::1%private-marker", 3306),
        ["192.0.2.10", 3306],
        None,
    ],
)
def test_invalid_socket_metadata_is_unknown_not_arbitrary_text(monkeypatch, caplog, endpoint):
    conn = connection(44004)
    conn._sock.getsockname = lambda: endpoint
    conn._sock.getpeername = lambda: endpoint
    engine = pooled_engine(monkeypatch, conn)
    error = pymysql.OperationalError(2013, "lost")
    try:
        with engine.connect() as c:
            conn.commit.side_effect = lambda: disconnect(conn, error)
            c.begin()
            with pytest.raises(DBAPIError):
                c.commit()
        (row,) = failures(caplog)
        assert row["local"] is row["connected_peer"] is None
        assert "private-marker" not in json.dumps(row)
    finally:
        engine.dispose()


def test_logger_that_writes_then_raises_still_emits_once(monkeypatch, caplog):
    from ci_dashboard.common import db_diagnostics

    conn = connection(44005)
    engine = pooled_engine(monkeypatch, conn)
    error = pymysql.OperationalError(2013, "private-marker")
    warning = db_diagnostics.logger.warning

    def write_then_raise(*args, **kwargs):
        warning(*args, **kwargs)
        raise RuntimeError("sink failed after writing")

    monkeypatch.setattr(db_diagnostics.logger, "warning", write_then_raise)
    try:
        with engine.connect() as c:
            conn.commit.side_effect = lambda: disconnect(conn, error)
            c.begin()
            with pytest.raises(DBAPIError) as raised:
                c.commit()
            assert raised.value.orig is error
        assert len(failures(caplog)) == 1
    finally:
        engine.dispose()


def test_failure_volume_is_one_bounded_line_per_physical_failure(monkeypatch, caplog):
    connections = [connection(45000 + i) for i in range(20)]
    engine = pooled_engine(monkeypatch, *connections)
    try:
        for conn in connections:
            with engine.connect() as c:
                error = pymysql.OperationalError(2013, "private-marker" * 1000)
                conn.commit.side_effect = lambda c=conn, e=error: disconnect(c, e)
                c.begin()
                with pytest.raises(DBAPIError):
                    c.commit()
        rows = failures(caplog)
        assert len(rows) == 20
        assert len({r["connection_id"] for r in rows}) == 20
        assert [r["local"][1] for r in rows] == list(range(45000, 45020))
        assert max(len(json.dumps(r).encode()) for r in rows) < 2048
        assert "private-marker" not in json.dumps(rows)
        assert engine.dialect.loaded_dbapi.connect.call_count == 20
    finally:
        engine.dispose()


def test_explicit_pool_invalidation_without_error_does_not_log_failure(monkeypatch, caplog):
    conn = connection(44006)
    engine = pooled_engine(monkeypatch, conn)
    try:
        with engine.connect() as c:
            c.invalidate()
        assert failures(caplog) == []
        assert engine.dialect.loaded_dbapi.connect.call_count == 1
    finally:
        engine.dispose()


def test_pool_reset_failure_is_not_a_statement_failure(monkeypatch, caplog):
    conn = connection(44001)
    engine = pooled_engine(monkeypatch, conn)
    error = pymysql.OperationalError(2013, "reset response lost")
    try:
        c = engine.connect()
        conn.rollback.side_effect = lambda: disconnect(conn, error)
        c.close()
        (row,) = failures(caplog)
        assert row["phase"] == "pool_reset"
        assert row["commit_outcome"] is None
    finally:
        engine.dispose()
