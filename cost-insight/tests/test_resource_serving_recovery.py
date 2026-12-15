"""Public materialization behavior at the published SQL read-model boundary."""

from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta

import pytest
from pymysql.err import OperationalError
from sqlalchemy import create_engine, event, text

from cost_insight.common import db_retry
from cost_insight.jobs.materialize_resource_serving import run_materialize_resource_serving
from test_materialize_resource_serving import _SCHEMA

DAY = date(2026, 12, 4)
OPTIONS = {
    "start_date": DAY, "end_date": DAY,
    "vendor": "gcp", "account_id": "recovery-test",
}


@pytest.fixture
def serving_engine():
    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)
    with engine.begin() as connection:
        for statement in _SCHEMA:
            connection.execute(text(statement))
        connection.execute(text("""
            INSERT INTO cost_attribution_daily
              (usage_date, vendor, account_id, service_name, project, target_branch,
               list_cost, effective_cost, credit_amount, net_cost, currency,
               source_rows, source_summary_row_hash, dimension_hash)
            VALUES ('2026-12-04', 'gcp', 'recovery-test', 'Compute', 'test', NULL,
                    2, 1.5, -0.25, 1.25, 'CNY', 1, :summary, :fact)
        """), [{"summary": f"summary-{i}", "fact": f"fact-{i}"} for i in range(1001)])
    try:
        yield engine
    finally:
        engine.dispose()


def _publication(engine):
    with engine.connect() as connection:
        return connection.execute(text("""
            SELECT active_materialization_version, currency, source_row_count, total_list_cost
            FROM cost_resource_serving_publication
            WHERE vendor='gcp' AND account_id='recovery-test'
        """)).one()


def _assert_candidate(engine, version):
    with engine.connect() as connection:
        amounts = connection.execute(text("""
            SELECT COUNT(*), SUM(list_cost), SUM(effective_cost), SUM(credit_amount), SUM(net_cost)
            FROM cost_resource_serving_daily WHERE materialization_version=:version
        """), {"version": version}).one()
    assert amounts == (1001, 2002, 1501.5, -250.25, 1251.25)


@pytest.mark.parametrize("batch_size", (7, 1000, 5000))
def test_generated_candidate_commits_bounded_transactions_before_complete_publication(
    serving_engine, batch_size,
):
    engine = serving_engine
    transactions = []

    @event.listens_for(engine, "begin")
    def begin(connection):
        connection.info["serving_rows"] = 0

    @event.listens_for(engine, "before_cursor_execute")
    def insert(connection, cursor, statement, parameters, context, many):
        if statement.lstrip().startswith("INSERT INTO cost_resource_serving_daily"):
            connection.info["serving_rows"] += len(parameters) if many else 1

    @event.listens_for(engine, "commit")
    def commit(connection):
        count = connection.info.pop("serving_rows", 0)
        if count:
            transactions.append(count)

    summary = run_materialize_resource_serving(
        engine, now=datetime(2026, 12, 8, tzinfo=UTC), batch_size=batch_size, **OPTIONS,
    )

    assert transactions and max(transactions) <= 1000
    assert sum(transactions) == 1001
    assert summary.rows_written == 1001 and summary.windows_published == 1
    assert _publication(engine) == (summary.materialization_version, "CNY", 1001, 2002)
    _assert_candidate(engine, summary.materialization_version)


@pytest.mark.parametrize("fault", ("lost_ack", "rolled_back", "exhausted"))
@pytest.mark.parametrize("explicit_version", (False, True))
def test_materialization_recovers_transaction_faults_without_duplicate_money(
    serving_engine, monkeypatch, fault, explicit_version,
):
    engine = serving_engine
    monkeypatch.setattr(db_retry.time, "sleep", lambda _: None)
    run_materialize_resource_serving(engine, materialization_version="old", **OPTIONS)
    writes = 0
    disconnects = 0

    @event.listens_for(engine, "before_cursor_execute")
    def count_insert(connection, cursor, statement, parameters, context, many):
        nonlocal writes, disconnects
        if statement.lstrip().startswith("INSERT INTO cost_resource_serving_daily"):
            writes += 1
            if fault == "exhausted" and len(context.compiled_parameters) == 1:
                disconnects += 1
                raise OperationalError(2013, "injected last-chunk disconnect")

    class FaultEngine:
        connect = engine.connect
        injected = False

        @contextmanager
        def begin(self):
            before = writes
            with engine.begin() as connection:
                yield connection
                wrote = writes > before
                if wrote and not self.injected and fault == "rolled_back":
                    self.injected = True
                    raise OperationalError(2013, "injected failure before COMMIT")
            if wrote and not self.injected and fault == "lost_ack":
                self.injected = True
                raise OperationalError(2013, "injected lost COMMIT acknowledgement")

    now = datetime(2026, 12, 8, tzinfo=UTC)
    version_options = {"materialization_version": "caller-owned"} if explicit_version else {}
    if fault in ("exhausted", "rolled_back"):
        error, message = (
            (OperationalError, "last-chunk disconnect") if fault == "exhausted"
            else (RuntimeError, "Cannot confirm resource serving")
        )
        with pytest.raises(error, match=message):
            run_materialize_resource_serving(FaultEngine(), now=now, **OPTIONS, **version_options)
        assert _publication(engine)[0] == "old"
        if fault == "exhausted":
            assert disconnects == 3
        with engine.connect() as connection:
            assert connection.execute(text("""
                SELECT COUNT(*) FROM cost_resource_serving_daily
                WHERE materialization_version <> 'old'
            """)).scalar_one() == 0
        event.remove(engine, "before_cursor_execute", count_insert)
        retry_options = {"materialization_version": "caller-owned-retry"} if explicit_version else {}
        result = run_materialize_resource_serving(
            engine, now=now + timedelta(seconds=1), **OPTIONS, **retry_options,
        )
    else:
        result = run_materialize_resource_serving(FaultEngine(), now=now, **OPTIONS, **version_options)

    assert result.rows_written == 1001 and result.windows_published == 1
    assert _publication(engine) == (result.materialization_version, "CNY", 1001, 2002)
    _assert_candidate(engine, result.materialization_version)


def test_failed_private_candidate_is_cleaned_without_changing_active_or_foreign_rows(serving_engine):
    engine = serving_engine
    run_materialize_resource_serving(engine, materialization_version="old", **OPTIONS)
    with engine.begin() as connection:
        old_rows = connection.execute(text("""
            SELECT * FROM cost_resource_serving_daily
            WHERE materialization_version='old' ORDER BY id
        """)).all()
        connection.execute(text("""
            INSERT INTO cost_resource_serving_daily
              (materialization_version, basis_key, vendor, account_id, usage_date, list_cost)
            VALUES ('foreign', 'native', 'gcp', 'other', '2026-12-04', 7)
        """))
    old_publication = _publication(engine)
    inserts = 0

    @event.listens_for(engine, "after_cursor_execute")
    def fail_second_insert(connection, cursor, statement, parameters, context, many):
        nonlocal inserts
        if statement.lstrip().startswith("INSERT INTO cost_resource_serving_daily"):
            inserts += 1
            if inserts == 2:
                raise RuntimeError("injected second-batch failure")

    with pytest.raises(RuntimeError, match="second-batch failure"):
        run_materialize_resource_serving(
            engine, now=datetime(2026, 12, 8, tzinfo=UTC), **OPTIONS,
        )

    assert _publication(engine) == old_publication
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT * FROM cost_resource_serving_daily
            WHERE materialization_version='old' ORDER BY id
        """)).all() == old_rows
        assert connection.execute(text("""
            SELECT COUNT(*) FROM cost_resource_serving_daily
            WHERE materialization_version NOT IN ('old', 'foreign')
        """)).scalar_one() == 0
        assert connection.execute(text("""
            SELECT COUNT(*) FROM cost_resource_serving_daily WHERE materialization_version='foreign'
        """)).scalar_one() == 1


def test_generated_version_collision_cannot_take_over_preexisting_staged_rows(serving_engine):
    engine = serving_engine
    now = datetime(2026, 12, 8, tzinfo=UTC)
    run_materialize_resource_serving(engine, materialization_version="old", **OPTIONS)
    candidate = run_materialize_resource_serving(engine, now=now, dry_run=True, **OPTIONS)
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO cost_resource_serving_daily
              (materialization_version, basis_key, vendor, account_id, usage_date, list_cost)
            VALUES (:version, 'native', 'gcp', 'recovery-test', '2026-12-04', 7)
        """), {"version": candidate.materialization_version})
        before = connection.execute(text("""
            SELECT * FROM cost_resource_serving_daily WHERE materialization_version=:version
        """), {"version": candidate.materialization_version}).all()
    with pytest.raises(ValueError, match="candidate already exists"):
        run_materialize_resource_serving(engine, now=now, **OPTIONS)
    assert _publication(engine)[0] == "old"
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT * FROM cost_resource_serving_daily WHERE materialization_version=:version
        """), {"version": candidate.materialization_version}).all() == before


def test_uncertain_publication_commit_never_cleans_the_now_active_candidate(serving_engine, monkeypatch):
    engine = serving_engine
    monkeypatch.setattr(db_retry.time, "sleep", lambda _: None)
    run_materialize_resource_serving(engine, materialization_version="old", **OPTIONS)
    failures_left = 0

    @event.listens_for(engine, "after_cursor_execute")
    def arm_after_publication(connection, cursor, statement, parameters, context, many):
        nonlocal failures_left
        if statement.lstrip().startswith("UPDATE cost_resource_serving_publication"):
            failures_left = 3

    class LostPublicationAck:
        connect = engine.connect

        @contextmanager
        def begin(self):
            nonlocal failures_left
            with engine.begin() as connection:
                yield connection
            if failures_left:
                failures_left -= 1
                raise OperationalError(2013, "publication acknowledgement is unavailable")

    with pytest.raises(OperationalError, match="publication acknowledgement"):
        run_materialize_resource_serving(
            LostPublicationAck(), now=datetime(2026, 12, 8, tzinfo=UTC), **OPTIONS,
        )
    publication = _publication(engine)
    assert publication[0] != "old" and publication[1:] == ("CNY", 1001, 2002)
    _assert_candidate(engine, publication[0])


@pytest.mark.parametrize("switch_at", ("after_load", "after_first_chunk", "lost_chunk_ack"))
def test_private_legacy_chunks_recheck_cutover_before_writing(
    serving_engine, monkeypatch, switch_at,
):
    engine = serving_engine
    monkeypatch.setattr(db_retry.time, "sleep", lambda _: None)
    run_materialize_resource_serving(engine, materialization_version="old", **OPTIONS)
    before = _publication(engine)
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE cost_sources (
                vendor TEXT, account_id TEXT, source_schema_version TEXT,
                billing_cutover_usage_date TEXT
            )
        """))
        connection.execute(text("""
            INSERT INTO cost_sources VALUES ('gcp', 'recovery-test', 'legacy', NULL)
        """))
        old_rows = connection.execute(text("""
            SELECT * FROM cost_resource_serving_daily ORDER BY id
        """)).all()
    loaded = False
    writes = 0
    switched = False

    @event.listens_for(engine, "before_cursor_execute")
    def observe(connection, cursor, statement, parameters, context, many):
        nonlocal loaded, writes
        if "dimension_hash AS source_fact_hash" in statement:
            loaded = True
        if statement.lstrip().startswith("INSERT INTO cost_resource_serving_daily"):
            writes += 1

    class CutoverEngine:
        connect = engine.connect

        @contextmanager
        def begin(self):
            nonlocal switched
            with engine.begin() as connection:
                yield connection
            if not switched and (
                (switch_at == "after_load" and loaded)
                or (switch_at != "after_load" and writes)
            ):
                switched = True
                with engine.begin() as connection:
                    connection.execute(text("""
                        UPDATE cost_sources SET source_schema_version='pub_ci_qa_usd_v1',
                            billing_cutover_usage_date='2026-12-01'
                    """))
                if switch_at == "lost_chunk_ack":
                    raise OperationalError(2013, "lost chunk acknowledgement after cutover")

    with pytest.raises(ValueError, match="cutover"):
        run_materialize_resource_serving(
            CutoverEngine(), now=datetime(2026, 12, 8, tzinfo=UTC), **OPTIONS,
        )

    assert switched
    assert writes == (0 if switch_at == "after_load" else 1)
    assert _publication(engine) == before
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT * FROM cost_resource_serving_daily ORDER BY id
        """)).all() == old_rows


@pytest.mark.parametrize("lost_ack", (False, True))
def test_private_binding_guard_runs_in_every_insert_transaction_and_publication(
    serving_engine, monkeypatch, lost_ack,
):
    engine = serving_engine
    monkeypatch.setattr(db_retry.time, "sleep", lambda _: None)
    guarded = []
    completed = []
    inserts = []

    @event.listens_for(engine, "begin")
    def begin(connection):
        connection.info["binding_checked"] = False

    def guard(connection):
        assert connection.in_transaction()
        connection.execute(text("SELECT 1"))
        connection.info["binding_checked"] = True
        guarded.append(connection)

    @event.listens_for(engine, "before_cursor_execute")
    def insert(connection, cursor, statement, parameters, context, many):
        if statement.lstrip().startswith("INSERT INTO cost_resource_serving_daily"):
            assert connection.info["binding_checked"], "chunk INSERT lacks same-transaction binding guard"
            inserts.append(connection)

    def complete(connection):
        assert connection.info["binding_checked"]
        completed.append(connection)

    class LostChunkAck:
        connect = engine.connect
        injected = False

        @contextmanager
        def begin(self):
            before = len(inserts)
            with engine.begin() as connection:
                yield connection
            if lost_ack and len(inserts) > before and not self.injected:
                self.injected = True
                raise OperationalError(2013, "lost guarded chunk acknowledgement")

    result = run_materialize_resource_serving(
        LostChunkAck(), now=datetime(2026, 12, 8, tzinfo=UTC), transaction_guard=guard,
        publication_complete=complete, **OPTIONS,
    )
    # Source read, two bounded chunks, publication, and any ACK readback retry.
    assert len(guarded) == 4 + int(lost_ack)
    assert len(inserts) == 2 and len(completed) == 1
    assert all(connection in guarded for connection in (*inserts, *completed))
    assert _publication(engine) == (result.materialization_version, "CNY", 1001, 2002)
    _assert_candidate(engine, result.materialization_version)


def test_private_candidate_checks_stored_money_before_switching_pointer(serving_engine):
    engine = serving_engine
    run_materialize_resource_serving(engine, materialization_version="old", **OPTIONS)
    before = _publication(engine)
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TRIGGER corrupt_candidate AFTER INSERT ON cost_resource_serving_daily
            WHEN NEW.materialization_version <> 'old'
            BEGIN
                UPDATE cost_resource_serving_daily SET net_cost=net_cost+0.01 WHERE id=NEW.id;
            END
        """))

    with pytest.raises(RuntimeError, match="does not conserve"):
        run_materialize_resource_serving(
            engine, now=datetime(2026, 12, 8, tzinfo=UTC), **OPTIONS,
        )

    assert _publication(engine) == before
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT COUNT(*) FROM cost_resource_serving_daily WHERE materialization_version <> 'old'
        """)).scalar_one() == 0
