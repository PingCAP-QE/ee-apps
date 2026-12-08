"""Opt-in SQL/concurrency checks on a disposable local TiDB, not a shared DB.

Install TiDB v8.5.3 with TiUP. From cost-insight/ in the project's dev venv:
    COST_TEST_LOCAL_TIDB=1 PYTHONPATH=src python -m pytest --no-cov -q tests/test_split_refresh_tidb.py

The client only connects to a private Unix socket. No DSN or credentials from
application configuration are used; deleting the temporary directory removes the DB.
"""

import os
import re
import socket
import subprocess
import tempfile
import time
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import URL, create_engine, event, text
from sqlalchemy.exc import DBAPIError, OperationalError

from cost_insight.jobs import refresh_attribution_daily as job
from cost_insight.jobs import state_store

pytestmark = pytest.mark.skipif(
    os.environ.get("COST_TEST_LOCAL_TIDB") != "1", reason="local TiDB opt-in"
)

DAY = date(2026, 9, 1)
SOURCE = job.CostAttributionSource("aws", "account-1", "aws_split_cost_v1")
PARAMS = {"vendor": "aws", "account_id": SOURCE.account_id, "start_date": DAY, "end_date": DAY}
JOB_NAME = job.source_job_name(
    job.SUMMARY_JOB_NAME, vendor=SOURCE.vendor, account_id=SOURCE.account_id
)
WINNER_PUBLICATION = text("""INSERT INTO cost_resource_serving_publication
    (basis_key, vendor, account_id, usage_date, active_materialization_version)
    VALUES ('native', 'aws', 'account-1', :start_date, 'winner')
    ON DUPLICATE KEY UPDATE active_materialization_version='winner'""")


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def tidb():
    binary = Path.home() / ".tiup/components/tidb/v8.5.3/tidb-server"
    # Use a short, private path (macOS limits Unix socket paths to 103 bytes).
    with tempfile.TemporaryDirectory(prefix="split-tidb-", dir="/tmp") as tmp:
        sock = f"{tmp}/mysql.sock"
        engine = create_engine(
            URL.create(
                "mysql+pymysql", username="root", database="test", query={"unix_socket": sock}
            ),
            connect_args={
                "init_command": "SET tidb_txn_mode='optimistic', tidb_retry_limit=0, innodb_lock_wait_timeout=3",
            },
        )
        log = Path(tmp, "server.log")
        with log.open("w") as output:
            server = subprocess.Popen(
                [
                    binary,
                    "--store=unistore",
                    f"--path={tmp}/store",
                    f"--temp-dir={tmp}/temp",
                    "--host=127.0.0.1",
                    "--advertise-address=127.0.0.1",
                    f"-P={_free_port()}",
                    "--status-host=127.0.0.1",
                    "--report-status=false",
                    f"--socket={sock}",
                    "-L=warn",
                ],
                cwd=tmp,
                stdout=output,
                stderr=subprocess.STDOUT,
            )
            try:
                deadline = time.monotonic() + 60
                while server.poll() is None and time.monotonic() < deadline:
                    try:
                        with engine.connect() as conn:
                            assert (
                                "TiDB-v8.5.3"
                                in conn.exec_driver_sql("SELECT VERSION()").scalar_one()
                            )
                        break
                    except OperationalError as exc:
                        if exc.orig.args[0] != 2003:
                            raise
                        time.sleep(0.1)
                else:
                    pytest.fail(f"private TiDB did not start: {log.read_text()[-4000:]}")
                yield engine
            finally:
                engine.dispose()
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()


def _create_tables(conn, *, extra_tables=()):
    # Reuse actual table DDL: JSON collation, DECIMAL precision, unique lineage
    # keys etc. matter for parity. Only execute DDL for the tables under test.
    project = Path(__file__).resolve().parents[1]
    tables = (
        "cost_bq_export_summary_daily|cost_attribution_daily|cost_resource_serving_publication|"
        "cost_job_state|roster_employees|roster_groups|tcms_cost.resource_allocation"
    )
    if extra_tables:
        tables += "|" + "|".join(re.escape(table) for table in extra_tables)
    ddl = re.compile(rf"(?:CREATE TABLE (?:IF NOT EXISTS )?|ALTER TABLE )(?:{tables})\b")
    migrations = [
        *sorted((project / "sql").glob("*.sql")),
        project.parent / "roster/sql/001_create_roster_tables.sql",
        project / "docs/tcms-resource-allocation-setup.sql",
    ]
    for path in migrations:
        sql = "\n".join(
            line for line in path.read_text().splitlines() if not line.lstrip().startswith("--")
        )
        for stmt in sql.split(";"):
            if ddl.match(stmt.strip()):
                # TiDB 8.5.3 can't position a column AFTER another introduced by
                # the same ALTER (historical 006/016). Position does not affect named SQL.
                stmt = re.sub(r" AFTER \w+", "", stmt)
                conn.exec_driver_sql(
                    stmt.strip().replace("tcms_cost.resource_allocation", "resource_allocation")
                )


@pytest.fixture
def seeded(tidb):
    with tidb.begin() as conn:
        _create_tables(conn)
        conn.exec_driver_sql("""
            INSERT INTO roster_employees (id, lark_id, name, email, group_id)
            VALUES (12, 'user', 'TCMS owner', 'tcms@example.com', 23)
        """)
        conn.exec_driver_sql("""
            INSERT INTO roster_groups (id, lark_group_id, name, manager_id)
            VALUES (23, 'team', 'Team', 34)
        """)
        conn.exec_driver_sql("""
            INSERT INTO resource_allocation (vendor, account_id, vendor_tags_json,
                icost_owner_email, icost_service, icost_project, icost_service_exec_id)
            VALUES ('aws', 'account-1', '{"resource": "build"}',
                    'tcms@example.com', 'ci', 'billing', 'execution-12')
        """)
        # IDs 1 and 9 have identical grouping dimensions but occur in different
        # export partitions, separated by more than the test's two-ID batch size.
        insert = text("""
            INSERT INTO cost_bq_export_summary_daily (id, export_partition_date, usage_date,
              vendor, account_id, source_row_hash, owner, source_schema_version, source_allocation_scope,
              service_name, sku_name, usage_type, cost_driver_key, region, org, repo, target_branch,
              resource_name, vendor_tags_json, namespace, workload_name, workload_type, author, currency,
              list_cost, effective_cost, credit_amount, net_cost)
            VALUES (:id, :partition, :day, 'aws', :account, :hash, :owner, 'aws_split_cost_v1', 'pod',
              'compute', 'cpu', 'hours', 'compute', 'us-east-1', 'tenant', 'repo', 'main', 'pod-a',
              '{"resource": "build"}', 'ci', 'worker', 'Job', 'builder', 'EUR',
              12.123456789, 10.100000001, -0.345678901, 9.754321100)
        """)
        for row_id, account, day, partition, hash_, owner in [
            (1, "account-1", DAY, DAY, "hash-1", None),
            (2, "other", DAY, DAY, "other-hash", None),
            (4, "account-1", DAY, DAY, "hash-4", "native@example.com"),
            (5, "account-1", DAY, DAY, "hash-5", None),
            (9, "account-1", DAY, "2026-09-02", "hash-1", None),
            (10, "account-1", "2026-09-02", "2026-09-02", "next-day", None),
        ]:
            conn.execute(
                insert,
                {
                    "id": row_id,
                    "partition": partition,
                    "day": day,
                    "account": account,
                    "hash": hash_,
                    "owner": owner,
                },
            )
        oracle = job._build_insert_attribution_daily_from_summary_with_tcms("resource_allocation")
        for account, day in [
            (SOURCE.account_id, DAY),
            ("other", DAY),
            (SOURCE.account_id, date(2026, 9, 2)),
        ]:
            conn.execute(
                oracle, {**PARAMS, "account_id": account, "start_date": day, "end_date": day}
            )
        expected = _rows(conn)
    return tidb, expected


def _rows(conn):
    rows = conn.exec_driver_sql(
        "SELECT * FROM cost_attribution_daily ORDER BY dimension_hash"
    ).mappings()
    # Only this scope is replaced. Retain physical IDs/timestamps for control rows
    # so that delete-and-reinsert of an unrelated scope cannot pass unnoticed.
    return [
        {
            k: v
            for k, v in row.items()
            if k not in {"id", "updated_at"}
            or (row["account_id"], row["usage_date"]) != (SOURCE.account_id, DAY)
        }
        for row in rows
    ]


def _refresh(engine):
    return job.run_refresh_cost_attribution_from_summary(
        engine,
        source=SOURCE,
        start_date=DAY,
        end_date=DAY,
        tcms_allocation_table="resource_allocation",
    )


def test_split_rows_match_unbatched_tidb_grouping(seeded, monkeypatch):
    engine, expected = seeded
    by_hash = {r["source_summary_row_hash"]: r for r in expected}
    row = by_hash["hash-1"]
    assert (row["source_rows"], row["employee_id"], row["group_id"], row["manager_id"]) == (
        2,
        12,
        23,
        34,
    )
    assert (row["owner"], row["project"], row["allocate_method"]) == (
        "tcms@example.com",
        "billing",
        "vendor_tag",
    )
    assert (row["list_cost"], row["effective_cost"], row["credit_amount"], row["net_cost"]) == (
        Decimal("24.246913578"),
        Decimal("20.200000002"),
        Decimal("-0.691357802"),
        Decimal("19.508642200"),
    )
    assert by_hash["hash-4"]["owner"] == "native@example.com"
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE cost_attribution_daily SET project='old' "
                "WHERE usage_date=:start_date AND account_id=:account_id"
            ),
            PARAMS,
        )
        conn.exec_driver_sql("""INSERT INTO cost_resource_serving_publication
            (basis_key, vendor, account_id, usage_date, active_materialization_version) VALUES
            ('native', 'aws', 'account-1', '2026-09-01', 'replace'),
            ('native', 'aws', 'other', '2026-09-01', 'keep-other-account'),
            ('native', 'aws', 'account-1', '2026-09-02', 'keep-other-day')""")
    monkeypatch.setattr(job, "_SPLIT_ATTRIBUTION_BATCH_SIZE", 2)
    monkeypatch.setattr(job, "_SPLIT_BATCHES_PER_SNAPSHOT", 1)
    monkeypatch.setattr(job, "run_materialize_resource_serving", lambda *args, **kwargs: None)
    groups = []

    def record_grouping(_conn, _cursor, sql, *_):
        if "SUM(attributed.list_cost)" in sql:
            groups.append(sql.lstrip().upper())

    event.listen(engine, "before_cursor_execute", record_grouping)
    try:
        assert _refresh(engine).rows_inserted == 3
    finally:
        event.remove(engine, "before_cursor_execute", record_grouping)
    assert len(groups) >= 2, (
        "duplicate lineage must use bounded grouped batches, not a whole-day fallback"
    )
    assert all(sql.startswith("SELECT") for sql in groups)
    with engine.connect() as conn:
        assert _rows(conn) == expected
        versions = conn.exec_driver_sql(
            "SELECT active_materialization_version FROM cost_resource_serving_publication"
        ).scalars()
        assert set(versions) == {"keep-other-account", "keep-other-day"}


def test_repeatable_read_stages_old_rule_then_rejects_stale_publication(seeded, monkeypatch):
    engine, _ = seeded
    # Exercise the application's per-transaction RR, not just TiDB's session default.
    engine = engine.execution_options(isolation_level="READ COMMITTED")
    live = "SELECT * FROM cost_attribution_daily ORDER BY id"
    with engine.begin() as conn:
        conn.exec_driver_sql("SET SESSION tidb_txn_mode='pessimistic'")
        conn.exec_driver_sql("UPDATE cost_attribution_daily SET project='previous publication'")
        conn.execute(WINNER_PUBLICATION, PARAMS)
        state_store.mark_job_succeeded(conn, JOB_NAME, {"run_id": "previous"})
        conn.exec_driver_sql("UPDATE cost_job_state SET last_succeeded_at='2026-01-01'")
        previous = state_store.get_job_state(conn, JOB_NAME)
        old_rows = conn.exec_driver_sql(live).all()

    transactions = []

    def change_rule_after_first_query(conn, _cursor, sql, *_):
        if "SUM(attributed.list_cost)" not in sql:
            return
        transactions.append(conn.get_transaction())
        if len(transactions) == 1:
            with engine.begin() as other:
                other.exec_driver_sql("UPDATE resource_allocation SET icost_project='changed'")

    stage = job._stage_split_day
    staged_projects = {}

    def capture_staged(engine, params, table, spool):
        plan = stage(engine, params, table, spool)
        staged_projects.update((row["source_summary_row_hash"], row["project"]) for row in job._iter_spooled_rows(spool))
        return plan

    monkeypatch.setattr(job, "_SPLIT_ATTRIBUTION_BATCH_SIZE", 2)
    monkeypatch.setattr(job, "_SPLIT_BATCHES_PER_SNAPSHOT", 2)
    monkeypatch.setattr(job, "_stage_split_day", capture_staged)
    monkeypatch.setattr(
        job, "run_materialize_resource_serving", lambda *a, **kw: pytest.fail("stale publish")
    )
    event.listen(engine, "after_cursor_execute", change_rule_after_first_query)
    try:
        with pytest.raises(RuntimeError, match="inputs changed before publication"):
            _refresh(engine)
    finally:
        event.remove(engine, "after_cursor_execute", change_rule_after_first_query)

    first, second = transactions
    assert first is not None and first is second
    assert staged_projects == {key: "billing" for key in ("hash-1", "hash-4", "hash-5")}
    with engine.connect() as conn:
        assert (
            conn.exec_driver_sql("SELECT icost_project FROM resource_allocation").scalar_one()
            == "changed"
        )
        assert conn.exec_driver_sql(live).all() == old_rows
        assert (
            conn.exec_driver_sql(
                "SELECT active_materialization_version FROM cost_resource_serving_publication"
            ).scalar_one()
            == "winner"
        )
        state = state_store.get_job_state(conn, JOB_NAME)
        assert (
            state.last_status == "failed"
            and "inputs changed before publication" in state.last_error
        )
        assert state.last_succeeded_at == previous.last_succeeded_at


def test_optimistic_publish_conflict_preserves_other_writer(seeded, monkeypatch):
    engine, _ = seeded
    winner = {**job._watermark(**PARAMS), "run_id": "competing-refresh"}
    injected = False
    published = []

    def commit_winner(_conn, _cursor, sql, *_):
        # Interleave real, independent optimistic transactions deterministically:
        # A buffered its deletes; B commits before A's same-key prewrite/commit.
        nonlocal injected
        if not injected and sql.lstrip().upper().startswith("DELETE FROM COST_ATTRIBUTION_DAILY"):
            injected = True
            with engine.begin() as other:
                other.execute(
                    text(
                        "UPDATE cost_attribution_daily SET project='winner' "
                        "WHERE usage_date=:start_date AND account_id=:account_id"
                    ),
                    PARAMS,
                )
                other.execute(WINNER_PUBLICATION, PARAMS)
                state_store.mark_job_succeeded(other, JOB_NAME, winner)

    monkeypatch.setattr(
        job, "run_materialize_resource_serving", lambda *a, **kw: published.append(kw)
    )
    event.listen(engine, "after_cursor_execute", commit_winner)
    try:
        with pytest.raises(DBAPIError) as error:
            _refresh(engine)
    finally:
        event.remove(engine, "after_cursor_execute", commit_winner)
    assert error.value.orig.args[0] == 9007, "expected TiDB write conflict, not a mock or GC error"
    assert injected and not published
    with engine.connect() as conn:
        assert conn.execute(
            text(
                "SELECT DISTINCT project FROM cost_attribution_daily "
                "WHERE usage_date=:start_date AND account_id=:account_id"
            ),
            PARAMS,
        ).scalars().all() == ["winner"]
        assert conn.exec_driver_sql(
            "SELECT active_materialization_version FROM cost_resource_serving_publication"
        ).scalars().all() == ["winner"]
        state = state_store.get_job_state(conn, JOB_NAME)
        assert (state.last_status, state.watermark) == ("succeeded", winner)


def test_refresh_superseded_after_staging_preserves_winner(seeded, monkeypatch):
    engine, _ = seeded
    materializations = []
    stage = job._stage_split_day

    def publish_marker(*args, **kwargs):
        with engine.begin() as conn:
            conn.execute(WINNER_PUBLICATION, PARAMS)
            materializations.append(state_store.get_job_state(conn, JOB_NAME))

    def newer_refresh(*args, **kwargs):
        stale_plan = stage(*args, **kwargs)
        monkeypatch.setattr(job, "_stage_split_day", stage)
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE resource_allocation SET icost_project='new rule'")
        assert _refresh(engine).rows_inserted == 3
        return stale_plan

    monkeypatch.setattr(job, "run_materialize_resource_serving", publish_marker)
    monkeypatch.setattr(job, "_stage_split_day", newer_refresh)
    with pytest.raises(RuntimeError, match="superseded"):
        _refresh(engine)
    with engine.connect() as conn:
        (winner,) = materializations
        assert winner.last_status == "succeeded" and winner.watermark["run_id"]
        assert state_store.get_job_state(conn, JOB_NAME) == winner
        assert (
            conn.exec_driver_sql(
                "SELECT active_materialization_version FROM cost_resource_serving_publication"
            ).scalar_one()
            == "winner"
        )
        assert (
            conn.exec_driver_sql(
                "SELECT project FROM cost_attribution_daily WHERE source_summary_row_hash='hash-1'"
            ).scalar_one()
            == "new rule"
        )
