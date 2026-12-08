"""Real TiDB recovery checks for bounded resource-serving publication."""

import os
import re
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pymysql.err import OperationalError
from sqlalchemy import event, text

from cost_insight.common import db_retry
from cost_insight.jobs.materialize_resource_serving import run_materialize_resource_serving
from test_split_refresh_tidb import _create_tables

pytest_plugins = ["test_split_refresh_tidb"]
pytestmark = pytest.mark.skipif(
    os.environ.get("COST_TEST_LOCAL_TIDB") != "1", reason="local TiDB opt-in"
)

DAY = date(2026, 12, 4)
ACCOUNT_ID = "100050658403"
RESOURCE_COUNT = 1001
NOW = datetime(2026, 12, 8, tzinfo=UTC)
OPTIONS = {
    "start_date": DAY,
    "end_date": DAY,
    "vendor": "tencent",
    "account_id": ACCOUNT_ID,
    "batch_size": 5_000,
}
EXPECTED_TOTALS = (
    RESOURCE_COUNT,
    Decimal(2002),
    Decimal("1501.5"),
    Decimal("-250.25"),
    Decimal("1251.25"),
)


def _create_missing_serving_tables(connection) -> None:
    project = Path(__file__).resolve().parents[1]
    target = re.compile(
        r"(?:CREATE TABLE (?:IF NOT EXISTS )?|ALTER TABLE )"
        r"(?:cost_unmatched_resource_daily|cost_resource_serving_daily)\b"
    )
    for path in sorted((project / "sql").glob("*.sql")):
        sql = "\n".join(
            line for line in path.read_text().splitlines() if not line.lstrip().startswith("--")
        )
        for statement in sql.split(";"):
            statement = statement.strip()
            if target.match(statement):
                connection.exec_driver_sql(re.sub(r" AFTER \w+", "", statement))


def _hash(index: int, *, offset: int = 0) -> str:
    return f"{index + offset:064x}"


@pytest.fixture
def serving_tidb(tidb):
    with tidb.begin() as connection:
        _create_tables(connection)
        _create_missing_serving_tables(connection)
        attribution = text("""
            INSERT INTO cost_attribution_daily (
              usage_date, vendor, account_id, service_name, service, project, target_branch,
              resource_name, vendor_tags_json, source_allocation_scope, owner,
              attribution_source, attribution_status, list_cost, effective_cost,
              credit_amount, net_cost, currency, source_rows, source_summary_row_hash,
              dimension_hash
            ) VALUES (
              :day, 'tencent', :account, 'CBS', 'cicd', 'recovery', NULL,
              :resource, :labels, 'direct', '', 'tencent_ci', 'matched',
              2, 1.5, -0.25, 1.25, 'CNY', 1, :summary_hash, :dimension_hash
            )
        """)
        summary = text("""
            INSERT INTO cost_bq_export_summary_daily (
              export_partition_date, usage_date, vendor, account_id, service_name,
              resource_name, vendor_tags_json, service, project, target_branch,
              source_allocation_scope, list_cost, effective_cost, credit_amount,
              net_cost, currency, source_row_hash
            ) VALUES (
              :day, :day, 'tencent', :account, 'CBS', :resource, :labels,
              'cicd', 'recovery', NULL, 'direct', 2, 1.5, -0.25, 1.25,
              'CNY', :summary_hash
            )
        """)
        rows = [
            {
                "day": DAY,
                "account": ACCOUNT_ID,
                "resource": f"disk-{index}",
                "labels": f'{{"resource":"disk-{index}"}}',
                "summary_hash": _hash(index, offset=10_000),
                "dimension_hash": _hash(index, offset=20_000),
            }
            for index in range(RESOURCE_COUNT)
        ]
        connection.execute(attribution, rows)
        connection.execute(summary, rows)
    return tidb


class ResourceInsertTransactions:
    def __init__(self, engine):
        self.committed_rows = []
        self.cleanup_rows = []
        event.listen(engine, "before_cursor_execute", self._before)
        event.listen(engine, "after_cursor_execute", self._after)
        event.listen(engine, "commit", self._commit)
        event.listen(engine, "rollback", self._rollback)

    @staticmethod
    def _is_resource_insert(statement: str) -> bool:
        return statement.replace("`", "").lstrip().upper().startswith(
            "INSERT INTO COST_RESOURCE_SERVING_DAILY"
        )

    def _before(self, connection, cursor, statement, parameters, context, many):
        if self._is_resource_insert(statement):
            connection.info["resource_insert_rows"] = connection.info.get(
                "resource_insert_rows", 0
            ) + (len(parameters) if many else 1)

    def _after(self, connection, cursor, statement, parameters, context, many):
        normalized = statement.replace("`", "").upper()
        if (
            normalized.lstrip().startswith("DELETE FROM COST_RESOURCE_SERVING_DAILY")
            and " ID IN " in normalized
            and cursor.rowcount > 0
        ):
            self.cleanup_rows.append(cursor.rowcount)

    def _commit(self, connection):
        rows = connection.info.pop("resource_insert_rows", 0)
        if rows:
            self.committed_rows.append(rows)

    @staticmethod
    def _rollback(connection):
        connection.info.pop("resource_insert_rows", None)


class InsertTransactionFaultEngine:
    """Inject only at a transaction that actually wrote serving rows."""

    def __init__(self, engine, *, lost_first_commit=False, exhaust_after_commits=None):
        self.engine = engine
        self.connect = engine.connect
        self.lost_first_commit = lost_first_commit
        self.exhaust_after_commits = exhaust_after_commits
        self.committed_insert_transactions = 0
        self.failed_insert_transactions = 0
        self.lost_ack_injected = False

    @contextmanager
    def begin(self):
        wrote = 0
        with self.engine.begin() as connection:
            connection.info["resource_insert_rows"] = 0
            yield connection
            wrote = connection.info.get("resource_insert_rows", 0)
            if (
                wrote
                and self.exhaust_after_commits is not None
                and self.committed_insert_transactions >= self.exhaust_after_commits
            ):
                self.failed_insert_transactions += 1
                raise OperationalError(2013, "injected resource chunk transport failure")
        if wrote:
            self.committed_insert_transactions += 1
            if self.lost_first_commit and not self.lost_ack_injected:
                self.lost_ack_injected = True
                raise OperationalError(2013, "injected lost resource commit acknowledgement")


def _publication(engine):
    with engine.connect() as connection:
        return connection.execute(
            text("""
                SELECT active_materialization_version, detail_list_cost, total_list_cost,
                       currency, source_row_count
                FROM cost_resource_serving_publication
                WHERE basis_key='native' AND vendor='tencent'
                  AND account_id=:account AND usage_date=:day
            """),
            {"account": ACCOUNT_ID, "day": DAY},
        ).one()


def _serving_totals(engine, version):
    with engine.connect() as connection:
        return connection.execute(
            text("""
                SELECT COUNT(*), SUM(list_cost), SUM(effective_cost),
                       SUM(credit_amount), SUM(net_cost)
                FROM cost_resource_serving_daily
                WHERE materialization_version=:version AND basis_key='native'
                  AND vendor='tencent' AND account_id=:account AND usage_date=:day
            """),
            {"version": version, "account": ACCOUNT_ID, "day": DAY},
        ).one()


def _assert_full_candidate(engine, version):
    assert _serving_totals(engine, version) == EXPECTED_TOTALS
    with engine.connect() as connection:
        metadata = connection.execute(
            text("""
                SELECT MIN(currency), MAX(currency), SUM(source_row_count),
                       SUM(target_branch IS NULL), COUNT(DISTINCT resource_id),
                       MIN(list_cost), MAX(list_cost), MIN(effective_cost), MAX(effective_cost),
                       MIN(credit_amount), MAX(credit_amount), MIN(net_cost), MAX(net_cost)
                FROM cost_resource_serving_daily
                WHERE materialization_version=:version AND basis_key='native'
                  AND vendor='tencent' AND account_id=:account AND usage_date=:day
            """),
            {"version": version, "account": ACCOUNT_ID, "day": DAY},
        ).one()
    assert metadata == (
        "CNY",
        "CNY",
        RESOURCE_COUNT,
        RESOURCE_COUNT,
        RESOURCE_COUNT,
        Decimal(2),
        Decimal(2),
        Decimal("1.5"),
        Decimal("1.5"),
        Decimal("-0.25"),
        Decimal("-0.25"),
        Decimal("1.25"),
        Decimal("1.25"),
    )


def test_private_candidate_commits_at_most_1000_real_tidb_rows(serving_tidb):
    monitor = ResourceInsertTransactions(serving_tidb)

    result = run_materialize_resource_serving(serving_tidb, now=NOW, **OPTIONS)

    assert monitor.committed_rows == [1000, 1]
    assert max(monitor.committed_rows) <= 1000
    assert result.rows_written == RESOURCE_COUNT and result.windows_published == 1
    assert _publication(serving_tidb) == (
        result.materialization_version,
        Decimal(2002),
        Decimal(2002),
        "CNY",
        RESOURCE_COUNT,
    )
    _assert_full_candidate(serving_tidb, result.materialization_version)


def test_lost_first_real_tidb_write_commit_ack_does_not_duplicate_money(
    serving_tidb, monkeypatch
):
    monkeypatch.setattr(db_retry.time, "sleep", lambda _seconds: None)
    monitor = ResourceInsertTransactions(serving_tidb)
    faulty = InsertTransactionFaultEngine(serving_tidb, lost_first_commit=True)

    result = run_materialize_resource_serving(faulty, now=NOW, **OPTIONS)

    assert faulty.lost_ack_injected
    assert faulty.committed_insert_transactions == 2
    assert monitor.committed_rows == [1000, 1]
    _assert_full_candidate(serving_tidb, result.materialization_version)
    assert _publication(serving_tidb)[0] == result.materialization_version


def test_second_chunk_transport_exhaustion_preserves_old_and_cleans_owned_candidate(
    serving_tidb, monkeypatch
):
    monkeypatch.setattr(db_retry.time, "sleep", lambda _seconds: None)
    old = run_materialize_resource_serving(
        serving_tidb, materialization_version="old", **OPTIONS
    )
    assert old.rows_written == RESOURCE_COUNT
    old_publication = _publication(serving_tidb)
    _assert_full_candidate(serving_tidb, "old")

    candidate = NOW.strftime("resource_%Y%m%dT%H%M%S%f")
    with serving_tidb.begin() as connection:
        connection.execute(
            text("""
                INSERT INTO cost_resource_serving_daily (
                  materialization_version, basis_key, usage_date, vendor, account_id,
                  owner_key, owner, resource_group_key, resource_key, resource_name,
                  resource_id, resource_identity_kind, list_cost, effective_cost,
                  credit_amount, net_cost, currency, source_row_count
                ) VALUES (
                  :version, 'native', :day, 'tencent', 'foreign-account',
                  :owner_key, '', :group_key, :resource_key, 'foreign', 'foreign',
                  'resource_detail', 7, 7, 0, 7, 'CNY', 1
                )
            """),
            {
                "version": candidate,
                "day": DAY,
                "owner_key": "a" * 64,
                "group_key": "b" * 64,
                "resource_key": "c" * 64,
            },
        )

    monitor = ResourceInsertTransactions(serving_tidb)
    faulty = InsertTransactionFaultEngine(serving_tidb, exhaust_after_commits=1)
    with pytest.raises(RuntimeError, match="Cannot confirm resource serving chunk commit"):
        run_materialize_resource_serving(faulty, now=NOW, **OPTIONS)

    assert faulty.committed_insert_transactions == 1
    assert faulty.failed_insert_transactions == 1
    assert _publication(serving_tidb) == old_publication
    _assert_full_candidate(serving_tidb, "old")
    assert monitor.cleanup_rows == [400, 400, 200]
    with serving_tidb.connect() as connection:
        assert connection.execute(
            text("""
                SELECT COUNT(*) FROM cost_resource_serving_daily
                WHERE materialization_version=:version AND vendor='tencent'
                  AND account_id=:account AND usage_date=:day
            """),
            {"version": candidate, "account": ACCOUNT_ID, "day": DAY},
        ).scalar_one() == 0
        assert connection.execute(
            text("""
                SELECT COUNT(*) FROM cost_resource_serving_daily
                WHERE materialization_version=:version AND account_id='foreign-account'
            """),
            {"version": candidate},
        ).scalar_one() == 1

    fresh = run_materialize_resource_serving(
        serving_tidb, now=NOW + timedelta(seconds=1), **OPTIONS
    )
    assert _publication(serving_tidb)[0] == fresh.materialization_version
    _assert_full_candidate(serving_tidb, fresh.materialization_version)
    _assert_full_candidate(serving_tidb, "old")
