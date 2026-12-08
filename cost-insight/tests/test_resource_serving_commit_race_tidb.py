"""A delayed server publication outcome must not race with candidate cleanup."""

import os
from contextlib import contextmanager
from datetime import timedelta

import pytest
from pymysql.err import OperationalError
from sqlalchemy import event, text

from cost_insight.common import db_retry
from cost_insight.jobs.materialize_resource_serving import run_materialize_resource_serving
from test_resource_serving_tidb_recovery import (
    EXPECTED_TOTALS,
    NOW,
    OPTIONS,
    ResourceInsertTransactions,
    _publication,
    _serving_totals,
)

pytest_plugins = ["test_resource_serving_tidb_recovery"]
pytestmark = pytest.mark.skipif(
    os.environ.get("COST_TEST_LOCAL_TIDB") != "1", reason="local TiDB opt-in"
)


class DelayedPublicationOutcome:
    """Keep one real server transaction pending after the client's outcome is lost.

    This models the unknown-outcome boundary, not a second/manual writer. Product
    SQL, snapshot reads, publication COMMIT and cleanup DELETEs are all real TiDB.
    """

    def __init__(self, engine):
        self.engine = engine
        self.connect = engine.connect
        self.pending = None
        self.reject_readbacks = 0
        self.candidate = None
        self.pointer_before_delayed_commit = None
        self.committed_during_cleanup = False
        event.listen(engine, "after_cursor_execute", self.after_sql)

    def after_sql(self, connection, cursor, statement, parameters, context, many):
        sql = " ".join(statement.replace("`", "").upper().split())
        if sql.startswith("UPDATE COST_RESOURCE_SERVING_PUBLICATION"):
            connection.info["delayed_publication_write"] = True
            self.candidate = context.compiled_parameters[0]["materialization_version"]
        if (
            self.pending is not None
            and sql.startswith("SELECT 1 FROM COST_RESOURCE_SERVING_PUBLICATION")
            and "ACTIVE_MATERIALIZATION_VERSION" in sql
        ):
            # Cleanup's SELECT has already returned the old snapshot. The same
            # publication attempt's server transaction now finishes before DELETE.
            self.pointer_before_delayed_commit = _publication(self.engine)[0]
            pending_connection, transaction = self.pending
            transaction.commit()
            pending_connection.close()
            self.pending = None
            self.committed_during_cleanup = True

    @contextmanager
    def begin(self):
        if self.reject_readbacks:
            self.reject_readbacks -= 1
            raise OperationalError(2013, "injected unavailable publication readback")
        connection = self.engine.connect()
        transaction = connection.begin()
        connection.info["delayed_publication_write"] = False
        try:
            yield connection
        except BaseException:
            transaction.rollback()
            connection.close()
            raise
        else:
            if connection.info.pop("delayed_publication_write", False):
                # Do not roll back a simulated server-side commit still in flight.
                self.pending = (connection, transaction)
                self.reject_readbacks = 2
                raise OperationalError(2013, "injected unknown publication COMMIT outcome")
            transaction.commit()
            connection.close()

    def finish_pending(self):
        if self.pending is not None:
            self.pointer_before_delayed_commit = _publication(self.engine)[0]
            connection, transaction = self.pending
            transaction.commit()
            connection.close()
            self.pending = None

    def close(self):
        event.remove(self.engine, "after_cursor_execute", self.after_sql)
        if self.pending is not None:
            connection, transaction = self.pending
            transaction.rollback()
            connection.close()
            self.pending = None


def test_delayed_publication_commit_cannot_lose_active_rows_to_cleanup(serving_tidb, monkeypatch):
    engine = serving_tidb
    monkeypatch.setattr(db_retry.time, "sleep", lambda _: None)
    run_materialize_resource_serving(engine, materialization_version="old", **OPTIONS)
    previous = _publication(engine)
    tracker = ResourceInsertTransactions(engine)
    delayed = DelayedPublicationOutcome(engine)
    try:
        with pytest.raises(OperationalError, match="unavailable publication readback"):
            run_materialize_resource_serving(delayed, now=NOW, **OPTIONS)
        assert delayed.candidate
        if delayed.pending is not None:
            assert _publication(engine) == previous
            assert _serving_totals(engine, delayed.candidate) == EXPECTED_TOTALS
            delayed.finish_pending()
        actual = _serving_totals(engine, delayed.candidate)
        print({
            "commit_during_cleanup": delayed.committed_during_cleanup,
            "pointer_before_delayed_commit": delayed.pointer_before_delayed_commit,
            "cleanup_rows": tracker.cleanup_rows,
            "actual_candidate_totals": tuple(str(value) for value in actual),
        })
        assert actual == EXPECTED_TOTALS
        assert tracker.cleanup_rows == []
        assert _publication(engine)[0] == delayed.candidate
        assert _publication(engine)[1:] == previous[1:]
        assert _serving_totals(engine, "old") == EXPECTED_TOTALS
    finally:
        delayed.close()


class DelayedChunkOutcome:
    """Allow a pending chunk to finish only after validation reaches publication."""

    def __init__(self, engine):
        self.engine = engine
        self.connect = engine.connect
        self.pending = None
        self.held_once = False
        self.publication_attempted = False
        self.candidate = None
        event.listen(engine, "after_cursor_execute", self.after_sql)

    def after_sql(self, connection, cursor, statement, parameters, context, many):
        sql = " ".join(statement.replace("`", "").upper().split())
        if sql.startswith("INSERT INTO COST_RESOURCE_SERVING_DAILY"):
            connection.info["delayed_chunk_write"] = True
            if self.candidate is None:
                self.candidate = context.compiled_parameters[0]["materialization_version"]
        if sql.startswith("UPDATE COST_RESOURCE_SERVING_PUBLICATION"):
            self.publication_attempted = True
            self.finish_pending()

    @contextmanager
    def begin(self):
        connection = self.engine.connect()
        transaction = connection.begin()
        connection.info["delayed_chunk_write"] = False
        try:
            yield connection
        except BaseException:
            transaction.rollback()
            connection.close()
            raise
        else:
            if connection.info.pop("delayed_chunk_write", False) and not self.held_once:
                self.held_once = True
                self.pending = (connection, transaction)
                raise OperationalError(2013, "injected unknown resource chunk COMMIT outcome")
            transaction.commit()
            connection.close()

    def finish_pending(self):
        if self.pending is not None:
            connection, transaction = self.pending
            transaction.commit()
            connection.close()
            self.pending = None

    def close(self):
        event.remove(self.engine, "after_cursor_execute", self.after_sql)
        if self.pending is not None:
            connection, transaction = self.pending
            transaction.rollback()
            connection.close()
            self.pending = None


@pytest.mark.parametrize("explicit_version,preexisting", ((False, False), (True, False), (True, True)))
def test_unknown_chunk_missing_readback_abandons_version_before_publication(
    serving_tidb, monkeypatch, explicit_version, preexisting,
):
    engine = serving_tidb
    monkeypatch.setattr(db_retry.time, "sleep", lambda _: None)
    run_materialize_resource_serving(engine, materialization_version="old", **OPTIONS)
    previous = _publication(engine)
    if preexisting:
        run_materialize_resource_serving(engine, materialization_version="caller-owned", **OPTIONS)
        with engine.begin() as connection:
            connection.execute(text("UPDATE cost_resource_serving_publication SET active_materialization_version='old'"))
    delayed = DelayedChunkOutcome(engine)
    version_options = {"materialization_version": "caller-owned"} if explicit_version else {}
    error = None
    try:
        try:
            run_materialize_resource_serving(delayed, now=NOW, **OPTIONS, **version_options)
        except RuntimeError as exc:
            error = exc
        delayed.finish_pending()
        actual = _serving_totals(engine, delayed.candidate)
        print({"publication_attempted": delayed.publication_attempted,
               "candidate_totals_after_delayed_chunk": tuple(str(value) for value in actual)})
        assert not delayed.publication_attempted
        assert error is not None and "Cannot confirm" in str(error)
        assert _publication(engine) == previous
        assert _serving_totals(engine, "old") == EXPECTED_TOTALS
        fresh = run_materialize_resource_serving(engine, now=NOW + timedelta(seconds=1), **OPTIONS)
        assert _publication(engine)[0] == fresh.materialization_version != delayed.candidate
        assert _serving_totals(engine, fresh.materialization_version) == EXPECTED_TOTALS
    finally:
        delayed.close()
