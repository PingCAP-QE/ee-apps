"""Offline source-reader tests. No TiDB, network, or application engine is used."""

from datetime import UTC, date, datetime
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import SQLAlchemyError

from ci_dashboard.api.queries import data_sync as queries
from ci_dashboard.api.queries.utilization import ACCOUNTS, AWS_ACCOUNT_ID, AZURE_ACCOUNT_ID, ACCOUNT_ID

NOW = datetime(2026, 12, 28, 16, 30, tzinfo=UTC)  # Shanghai business date is December 29.


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    monkeypatch.setenv("CI_DASHBOARD_DB_URL", "sqlite+pysqlite:///:memory:")
    monkeypatch.setenv("CI_DASHBOARD_COST_MAINTENANCE", "false")
    monkeypatch.setenv("COST_RESOURCE_SERVING_MODE", "new")
    queries.get_settings.cache_clear()
    yield
    queries.get_settings.cache_clear()


@pytest.fixture
def engine(sqlite_engine, monkeypatch):
    monkeypatch.setattr(queries, "utc_now", lambda: NOW)
    with sqlite_engine.begin() as connection:
        connection.execute(text("""CREATE TABLE cost_resource_serving_current_publication (
            vendor TEXT, account_id TEXT, usage_date DATE, output_row_count INTEGER,
            PRIMARY KEY (vendor, account_id, usage_date))"""))
        connection.execute(text("""CREATE TABLE cost_resource_serving_publication (
            basis_key TEXT, vendor TEXT, account_id TEXT, usage_date DATE, source_row_count INTEGER,
            PRIMARY KEY (basis_key, vendor, account_id, usage_date))"""))
        connection.execute(text("""CREATE TABLE machine_utilization_daily (
            account_id TEXT, usage_date DATE, cpu_peak_percent REAL, memory_peak_percent REAL)"""))
    return sqlite_engine


def source(engine, vendor="aws", account="000012345678", name="Raw Name", purpose="Raw Purpose", active=1):
    with engine.begin() as connection:
        connection.execute(text("""INSERT INTO cost_sources
            (vendor, account_id, display_name, purpose, is_active) VALUES (:v, :a, :n, :p, :active)"""),
            {"v": vendor, "a": account, "n": name, "p": purpose, "active": active})


def summary(engine, vendor, account, day):
    with engine.begin() as connection:
        connection.execute(text("""INSERT INTO cost_bq_export_summary_daily
            (vendor, account_id, usage_date, export_partition_date, source_row_hash)
            VALUES (:v, :a, :d, :d, :d)"""), {"v": vendor, "a": account, "d": day})


def attribution(engine, vendor, account, day):
    with engine.begin() as connection:
        connection.execute(text("""INSERT INTO cost_attribution_daily
            (vendor, account_id, usage_date, attribution_source, attribution_status, dimension_hash)
            VALUES (:v, :a, :d, 'source', 'matched', :d)"""), {"v": vendor, "a": account, "d": day})


def publication(engine, vendor, account, day, count=1, *, old=False, basis="native"):
    with engine.begin() as connection:
        if old:
            connection.execute(text("INSERT INTO cost_resource_serving_publication VALUES (:b, :v, :a, :d, :c)"),
                               {"b": basis, "v": vendor, "a": account, "d": day, "c": count})
        else:
            connection.execute(text("INSERT INTO cost_resource_serving_current_publication VALUES (:v, :a, :d, :c)"),
                               {"v": vendor, "a": account, "d": day, "c": count})


def machine(engine, account, day, cpu=None, memory=None):
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO machine_utilization_daily VALUES (:a, :d, :cpu, :memory)"),
                           {"a": account, "d": day, "cpu": cpu, "memory": memory})


def by_key(result):
    rows, partial = result
    assert len({row["key"] for row in rows}) == len(rows)
    return {row["key"]: row for row in rows}, partial


def test_catalog_uses_active_sources_raw_metadata_and_static_accounts(engine):
    for account, config in ACCOUNTS.items():
        source(engine, config["vendor"], account, f"  {account} raw name  ", "  raw purpose  ")
    source(engine, account="000012345678", name="new active", purpose=None)
    source(engine, account="inactive", active=0)
    rows, partial = by_key(queries.get_catalog(engine))
    assert partial is False
    assert len(rows) == 4 + 3 + 5
    assert "cost/aws/inactive" not in rows
    assert rows["cost/aws/000012345678"] == {
        "key": "cost/aws/000012345678", "module": "Cloud Cost", "name": "new active",
        "accountId": "000012345678", "vendor": "AWS", "purpose": "",
    }
    for account, config in ACCOUNTS.items():
        cost = rows[f"cost/{config['vendor']}/{account}"]
        utilization = rows[f"utilization/{config['vendor']}/{account}"]
        assert utilization["module"] == "Cloud Utilization"
        assert {key: cost[key] for key in ("name", "accountId", "vendor", "purpose")} == {
            key: utilization[key] for key in ("name", "accountId", "vendor", "purpose")}
        assert cost["name"].startswith("  ")
    assert {row["module"] for row in rows.values()} == {"Cloud Cost", "Cloud Utilization", "CI", "Roster"}
    assert all(isinstance(value, str) for row in rows.values() for value in row.values())


def test_catalog_is_dynamic_and_preserves_new_unmapped_accounts(engine):
    for number in range(16):
        source(engine, vendor="gcp", account=f"project-{number}", name="" if number == 0 else "Raw")
    rows, partial = by_key(queries.get_catalog(engine))
    assert partial is False and len(rows) == 16 + 3 + 5
    assert rows["cost/gcp/project-0"]["name"] == "project-0"
    assert rows[f"utilization/tencent/{ACCOUNT_ID}"]["name"] == ACCOUNTS[ACCOUNT_ID]["label"]


def test_catalog_preserves_ci_roster_and_utilization_when_cost_sources_fail(engine):
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE cost_sources"))
    rows, partial = by_key(queries.get_catalog(engine))
    assert partial is True and len(rows) == 8
    assert "roster" in rows and "ci/builds" in rows


def test_maintenance_skips_cost_sources_and_all_cost_tables_preserving_other_modules(engine, monkeypatch):
    source(engine, vendor="aws", account=AWS_ACCOUNT_ID, name="Must not read cost metadata")
    attribution(engine, "aws", AWS_ACCOUNT_ID, "2026-12-24")
    machine(engine, AWS_ACCOUNT_ID, "2026-12-26", cpu=0)
    with engine.begin() as connection:
        connection.execute(text("""INSERT INTO roster_employees (name, last_seen_at)
            VALUES ('employee', '2026-12-28 03:00:00')"""))
        connection.execute(text("""INSERT INTO roster_groups (lark_group_id, name, last_seen_at)
            VALUES ('group', 'group', '2026-12-28 02:00:00')"""))
    monkeypatch.setenv("CI_DASHBOARD_COST_MAINTENANCE", "true")
    queries.get_settings.cache_clear()
    statements = []

    def forbid_cost_sql(_connection, _cursor, statement, *_args):
        assert "cost_" not in statement.lower()
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", forbid_cost_sql)
    catalog, partial = by_key(queries.get_catalog(engine))
    assert partial is True and len(catalog) == 8
    assert statements == []
    assert catalog[f"utilization/aws/{AWS_ACCOUNT_ID}"]["name"] == ACCOUNTS[AWS_ACCOUNT_ID]["label"]
    progress, partial = by_key(queries.get_progress(engine))
    assert partial is True and len(progress) == 8
    assert not any(key.startswith("cost/") for key in progress)
    assert progress[f"utilization/aws/{AWS_ACCOUNT_ID}"]["updatedThrough"] == "2026-12-26"
    assert progress["roster"]["updatedThrough"] == "2026-12-28T02:00:00+00:00"
    assert all(key in progress and key in catalog for key, _, _ in queries.STATIC_OBJECTS)
    assert len(statements) == 3  # One utilization batch and two roster reads, no fee queries.


def test_progress_stages_do_not_claim_complete_publication_or_infer_ci_dates(engine):
    account = "000012345678"
    source(engine, account=account)
    source(engine, vendor="gcp", account=account)
    source(engine, account="missing")
    summary(engine, "aws", account, "2026-12-27")
    summary(engine, "aws", account, "2026-12-25")
    attribution(engine, "aws", account, "2026-12-24")
    publication(engine, "aws", account, "2026-12-23")
    attribution(engine, "gcp", account, "2026-12-26")
    with engine.begin() as connection:
        connection.execute(text("""INSERT INTO ci_job_state
            (job_name, watermark_json, last_succeeded_at) VALUES
            ('ci-sync-builds', '{"last_source_prow_row_id": 123}', '2026-12-28 10:00:00')"""))
    rows, partial = by_key(queries.get_progress(engine))
    assert partial is False
    assert rows[f"cost/aws/{account}"] == {
        "key": f"cost/aws/{account}", "updatedThrough": "2026-12-24",
        "summaryDate": "2026-12-27", "attributionDate": "2026-12-24", "publicationDate": "2026-12-23",
    }
    assert rows[f"cost/gcp/{account}"]["updatedThrough"] == "2026-12-26"
    assert rows["cost/aws/missing"]["updatedThrough"] is None
    assert all(rows[key]["updatedThrough"] is None for key, _, _ in queries.STATIC_OBJECTS)
    assert not any("lag" in field.lower() or "success" in field.lower() for row in rows.values() for field in row)


@pytest.mark.parametrize("old", [False, True])
def test_empty_latest_publication_cannot_promote_data_date(engine, monkeypatch, old):
    source(engine)
    monkeypatch.setenv("COST_RESOURCE_SERVING_MODE", "old" if old else "new")
    publication(engine, "aws", "000012345678", "2026-12-24", old=old)
    publication(engine, "aws", "000012345678", "2026-12-27", count=0, old=old)
    rows, partial = by_key(queries.get_progress(engine))
    row = rows["cost/aws/000012345678"]
    assert partial is False
    assert row["publicationDate"] is None and row["updatedThrough"] is None


def test_publication_mode_is_explicit_not_inferred_from_table_presence(engine, monkeypatch):
    source(engine)
    publication(engine, "aws", "000012345678", "2026-12-26")
    publication(engine, "aws", "000012345678", "2026-12-22", old=True)
    publication(engine, "aws", "000012345678", "2026-12-28", old=True, basis="other")
    monkeypatch.setenv("COST_RESOURCE_SERVING_MODE", "old")
    rows, partial = by_key(queries.get_progress(engine))
    assert partial is False and rows["cost/aws/000012345678"]["publicationDate"] == "2026-12-22"
    monkeypatch.setenv("COST_RESOURCE_SERVING_MODE", "new")
    rows, partial = by_key(queries.get_progress(engine))
    assert partial is False and rows["cost/aws/000012345678"]["publicationDate"] == "2026-12-26"


def test_machine_progress_uses_shanghai_30_day_window_and_existing_vendor_metrics(engine):
    # Valid CPU zero is data; provider placeholder rows with NULL peaks are not.
    machine(engine, AWS_ACCOUNT_ID, "2026-12-29", cpu=0)
    machine(engine, AWS_ACCOUNT_ID, "2026-12-30", cpu=80)
    machine(engine, AZURE_ACCOUNT_ID, "2026-12-27", memory=0)
    machine(engine, AZURE_ACCOUNT_ID, "2026-12-29")
    machine(engine, ACCOUNT_ID, "2026-11-29")  # Outside the inclusive 30-day window.
    machine(engine, ACCOUNT_ID, "2026-11-30")  # Tencent native daily has no peak.
    rows, partial = by_key(queries.get_progress(engine))
    assert partial is False
    assert rows[f"utilization/aws/{AWS_ACCOUNT_ID}"]["updatedThrough"] == "2026-12-29"
    assert rows[f"utilization/azure/{AZURE_ACCOUNT_ID}"]["updatedThrough"] == "2026-12-27"
    assert rows[f"utilization/tencent/{ACCOUNT_ID}"]["updatedThrough"] == "2026-11-30"


@pytest.mark.parametrize("missing", ["employees", "groups", None])
def test_roster_uses_earlier_of_independent_observations_not_updated_at(engine, missing):
    with engine.begin() as connection:
        if missing != "employees":
            connection.execute(text("""INSERT INTO roster_employees (name, last_seen_at, updated_at)
                VALUES ('employee', '2026-12-28 03:00:00', '2026-12-29 12:00:00')"""))
        if missing != "groups":
            connection.execute(text("""INSERT INTO roster_groups (lark_group_id, name, last_seen_at)
                VALUES ('group', 'group', '2026-12-28 02:00:00')"""))
    rows, partial = by_key(queries.get_progress(engine))
    roster = rows["roster"]
    assert partial is False
    assert roster["employeesLastSeenAt"] == (None if missing == "employees" else "2026-12-28T03:00:00+00:00")
    assert roster["groupsLastSeenAt"] == (None if missing == "groups" else "2026-12-28T02:00:00+00:00")
    assert roster["updatedThrough"] == (None if missing else "2026-12-28T02:00:00+00:00")


def test_roster_table_failure_preserves_other_observation(engine):
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE roster_employees"))
        connection.execute(text("""INSERT INTO roster_groups (lark_group_id, name, last_seen_at)
            VALUES ('group', 'group', '2026-12-28 02:00:00')"""))
    rows, partial = by_key(queries.get_progress(engine))
    assert partial is True and rows["roster"]["updatedThrough"] is None
    assert rows["roster"]["groupsLastSeenAt"] == "2026-12-28T02:00:00+00:00"


@pytest.mark.parametrize("failed_table", ["cost_attribution_daily", "machine_utilization_daily", "cost_sources"])
def test_progress_group_failure_preserves_other_groups_without_fallback_reads(engine, failed_table):
    source(engine)
    attribution(engine, "aws", "000012345678", "2026-12-24")
    machine(engine, AWS_ACCOUNT_ID, "2026-12-26", cpu=1)
    with engine.begin() as connection:
        connection.execute(text(f"DROP TABLE {failed_table}"))
    statements = []
    event.listen(engine, "before_cursor_execute", lambda _c, _u, sql, *_a: statements.append(sql))
    rows, partial = by_key(queries.get_progress(engine))
    assert partial is True
    if failed_table == "machine_utilization_daily":
        assert rows["cost/aws/000012345678"]["updatedThrough"] == "2026-12-24"
        assert rows[f"utilization/aws/{AWS_ACCOUNT_ID}"]["updatedThrough"] is None
    else:
        assert rows[f"utilization/aws/{AWS_ACCOUNT_ID}"]["updatedThrough"] == "2026-12-26"
    # One config read, at most one cost batch, one utilization batch, and two roster reads.
    assert len(statements) <= 5
    assert all(sql.lstrip().startswith("SELECT") for sql in statements)
    assert sum("FROM cost_attribution_daily" in sql for sql in statements) <= 1


def test_progress_total_database_failure_raises_generic_error():
    engine = create_engine("sqlite://")
    try:
        with pytest.raises(RuntimeError, match="^data sync progress unavailable$"):
            queries.get_progress(engine)
    finally:
        engine.dispose()


def test_timeout_does_not_issue_any_more_sql_after_shared_budget(engine, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(queries, "monotonic", lambda: clock[0])
    statements = []

    def expire_after_source(_connection, _cursor, statement, *_args):
        statements.append(statement)
        clock[0] = queries.SOURCE_BUDGET_SECONDS + 1

    event.listen(engine, "after_cursor_execute", expire_after_source)
    with pytest.raises(RuntimeError, match="unavailable"):
        queries.get_progress(engine)
    assert len(statements) == 1


def test_mysql_queries_keep_approved_bounded_descending_indexes():
    sources = [{"vendor": "aws", "account_id": f"{number:012d}"} for number in range(15)]
    groups, params = queries._progress_queries(sources, False, date(2026, 12, 29))
    assert len(groups["cost"]) == 45 and len(groups["machine"]) == 3
    sql = " UNION ALL ".join(groups["cost"] + groups["machine"])
    assert sql.count("ORDER BY usage_date DESC LIMIT 1") == 48
    assert sql.count("USE INDEX(idx_cost_summary_source_day_hash)") == 15
    assert sql.count("USE INDEX(idx_cost_attribution_source_date_employee)") == 15
    assert sql.count("USE INDEX(PRIMARY)") == 15
    assert sql.count("USE INDEX(ix_machine_utilization_date)") == 3
    assert "MAX(usage_date)" not in sql and "cost_job_state" not in sql
    assert all("account_id=:account_" in query for group in groups.values() for query in group)
    assert sum("usage_date BETWEEN" in query for query in groups["machine"]) == 3
    assert "2026-11-30" in params.values()


def test_read_adds_bounded_timeout_and_is_parameterized(monkeypatch):
    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value
    connection.execute.return_value.mappings.return_value = [{"value": 1}]
    monkeypatch.setattr(queries, "monotonic", lambda: 1.0)
    assert queries._read(engine, "SELECT :value AS value", {"value": "sensitive"}, 1.5) == [{"value": 1}]
    statement, params = connection.execute.call_args.args
    assert str(statement) == "SELECT /*+ MAX_EXECUTION_TIME(500) */ :value AS value"
    assert params == {"value": "sensitive"} and "sensitive" not in str(statement)


def test_checkout_consumes_shared_budget_and_does_not_send_late_sql(monkeypatch):
    clock = [0.0]
    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value

    def connect():
        clock[0] = 5.0
        return connection

    engine.connect.return_value.__enter__.side_effect = connect
    monkeypatch.setattr(queries, "monotonic", lambda: clock[0])
    with pytest.raises(TimeoutError, match="budget exhausted"):
        queries._read(engine, "SELECT 1", {}, 4.0)
    connection.execute.assert_not_called()


def test_invalid_cost_mode_does_not_hide_utilization(engine, monkeypatch):
    source(engine)
    machine(engine, AWS_ACCOUNT_ID, "2026-12-26", cpu=1)
    monkeypatch.setenv("COST_RESOURCE_SERVING_MODE", "invalid")
    rows, partial = by_key(queries.get_progress(engine))
    assert partial is True
    assert rows["cost/aws/000012345678"]["updatedThrough"] is None
    assert rows[f"utilization/aws/{AWS_ACCOUNT_ID}"]["updatedThrough"] == "2026-12-26"


def test_connection_failure_is_partial_catalog_not_database_error_text():
    engine = Mock()
    engine.connect.side_effect = SQLAlchemyError("secret connection information")
    rows, partial = queries.get_catalog(engine)
    assert partial is True and len(rows) == 8
    assert "secret" not in str(rows)


def test_timestamp_normalizes_offsets_and_naive_values():
    assert queries._timestamp(None) is None
    assert queries._timestamp(datetime(2026, 12, 28, 3)) == "2026-12-28T03:00:00+00:00"
    assert queries._timestamp("2026-12-28T11:00:00+08:00") == "2026-12-28T03:00:00+00:00"
