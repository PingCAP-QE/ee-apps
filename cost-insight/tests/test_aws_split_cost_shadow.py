from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event

from cost_insight.common.config import AwsBillingSettings
from cost_insight.jobs import aws_split_cost_shadow as shadow
from cost_insight.jobs.aws_split_cost_shadow import (
    AWS_7266_ACCOUNT_ID,
    AWS_7266_SHADOW_TARGET,
    SHADOW_WINDOW_ID,
    _clone_usage_window,
    _ensure_table,
    _table_exists,
    resolve_aws_split_cost_shadow_target,
    run_aws_split_cost_shadow,
    snapshot_aws_split_cost_shadow_legacy,
)

_NO_TTL_DDL = "CREATE TABLE shadow (id BIGINT, note VARCHAR(255) COMMENT 'TTL is absent')"
_TTL_ON_DDL = (
    _NO_TTL_DDL + " /*T![ttl] TTL=`usage_date` + INTERVAL 3 MONTH */"
    " /*T![ttl] TTL_ENABLE='ON' */"
)
_TTL_OFF_DDL = _TTL_ON_DDL.replace("TTL_ENABLE='ON'", "TTL_ENABLE='OFF'")


class _FakeResult:
    def __init__(self, row=None) -> None:
        self.row = row

    def first(self):
        return self.row

    def one(self):
        if self.row is None:
            raise RuntimeError("expected one metadata row")
        return self.row


class _RecordingConnection:
    def __init__(
        self, *, target_exists: bool = False, fail_insert: bool = False,
        table_ddls: dict[str, str | None] | None = None, fail_prefix: str | None = None,
    ) -> None:
        self.target_exists = target_exists
        self.fail_insert = fail_insert
        self.fail_prefix = fail_prefix
        targets = (
            AWS_7266_SHADOW_TARGET.legacy_summary_snapshot_table,
            AWS_7266_SHADOW_TARGET.split_summary_shadow_table,
            AWS_7266_SHADOW_TARGET.legacy_unmatched_snapshot_table,
            AWS_7266_SHADOW_TARGET.split_unmatched_shadow_table,
        )
        self.table_ddls = {
            name: _NO_TTL_DDL for table in targets for name in (table, f"{table}_tmp")
        }
        self.table_ddls.update({
            "cost_bq_export_summary_daily": _NO_TTL_DDL,
            "cost_unmatched_resource_daily": _NO_TTL_DDL,
        })
        self.table_ddls.update(table_ddls or {})
        self.executions: list[tuple[str, object]] = []
        self.dialect = SimpleNamespace(name="mysql")

    def execute(self, statement, parameters=None):
        sql = str(statement)
        self.executions.append((sql, parameters))
        if self.fail_prefix and sql.startswith(self.fail_prefix):
            raise RuntimeError("statement failed")
        if "information_schema.tables" in sql:
            return _FakeResult((1,) if self.target_exists else None)
        if sql.startswith("SHOW CREATE TABLE "):
            table = sql.split("`")[1]
            ddl = self.table_ddls[table]
            return _FakeResult((table, ddl) if ddl is not None else None)
        if self.fail_insert and "INSERT INTO" in sql:
            raise RuntimeError("insert failed")
        return _FakeResult()


class _RecordingEngine:
    def __init__(self, connection: _RecordingConnection) -> None:
        self.connection = connection

    @contextmanager
    def begin(self):
        yield self.connection


def _summary_row():
    return {
        "vendor": "aws",
        "account_id": "946646677266",
        "billing_account_id": "payer",
        "export_partition_date": "2026-08-01",
        "usage_date": "2026-08-10",
        "service_name": "Amazon EC2",
        "sku_name": "BoxUsage",
        "usage_type": "USE1-BoxUsage",
        "region": "us-east-1",
        "source_allocation_scope": "eks_pod",
        "namespace": "ns",
        "workload_name": "workload",
        "workload_type": "deployment",
        "owner": "owner@pingcap.com",
        "service": "svc",
        "project": "project",
        "service_exec_id": "exec",
        "author": "owner@pingcap.com",
        "org": "tenant",
        "repo": "project",
        "list_cost": "0.01",
        "effective_cost": "0.01",
        "credit_amount": "0",
        "net_cost": "0.01",
        "source_export_time": "2026-08-11T00:00:00Z",
    }


def _resource_row():
    row = _summary_row()
    row.update(
        {
            "resource_name": ":pod/example",
            "parent_resource_name": "i-0ef88ef97606efb63",
            "usage_seconds": "1",
        }
    )
    return row


def test_shadow_targets_are_allowlisted_and_dry_run_does_not_write_production() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)
    try:
        assert resolve_aws_split_cost_shadow_target(SHADOW_WINDOW_ID) == AWS_7266_SHADOW_TARGET
        assert snapshot_aws_split_cost_shadow_legacy(engine, dry_run=True) == AWS_7266_SHADOW_TARGET
        with pytest.raises(ValueError, match="Unsupported AWS split-cost shadow window"):
            resolve_aws_split_cost_shadow_target("cost_bq_export_summary_daily; DROP TABLE x")

        result = run_aws_split_cost_shadow(
            engine,
            settings=AwsBillingSettings(account_id="946646677266"),
            dry_run=True,
            summary_fetch_rows=lambda **_kwargs: [_summary_row()],
            unmatched_fetch_rows=lambda **_kwargs: [_resource_row()],
        )
        assert result.summary_rows_seen == 1
        assert result.summary_rows_written == 0
        assert result.unmatched_rows_seen == 1
        assert result.unmatched_rows_written == 0
    finally:
        engine.dispose()


def test_clone_usage_window_uses_information_schema_and_publishes_after_insert() -> None:
    connection = _RecordingConnection()

    _clone_usage_window(
        connection,
        source_table="cost_bq_export_summary_daily",
        target_table=AWS_7266_SHADOW_TARGET.legacy_summary_snapshot_table,
        target=AWS_7266_SHADOW_TARGET,
    )

    statements = [sql for sql, _ in connection.executions]
    parameters = [params for _, params in connection.executions]
    temporary_table = f"{AWS_7266_SHADOW_TARGET.legacy_summary_snapshot_table}_tmp"
    assert "information_schema.tables" in statements[0]
    assert parameters[0] == {"table": AWS_7266_SHADOW_TARGET.legacy_summary_snapshot_table}
    assert f"DROP TABLE IF EXISTS `{temporary_table}`" in statements[1]
    create = f"CREATE TABLE `{temporary_table}` LIKE `cost_bq_export_summary_daily`"
    inspect = f"SHOW CREATE TABLE `{temporary_table}`"
    insert = next(sql for sql in statements if "INSERT INTO" in sql)
    publish = (
        f"RENAME TABLE `{temporary_table}` TO "
        f"`{AWS_7266_SHADOW_TARGET.legacy_summary_snapshot_table}`"
    )
    assert statements.index(create) < statements.index(inspect) < statements.index(insert)
    assert statements.index(insert) < statements.index(publish)
    assert parameters[statements.index(insert)] == {
        "account_id": AWS_7266_ACCOUNT_ID,
        "usage_start_date": AWS_7266_SHADOW_TARGET.usage_start_date,
        "usage_end_date": AWS_7266_SHADOW_TARGET.usage_end_date,
    }
    assert not any(sql.startswith("ALTER TABLE") for sql in statements)


def test_clone_usage_window_cleans_temporary_table_when_insert_fails() -> None:
    connection = _RecordingConnection(fail_insert=True)

    with pytest.raises(RuntimeError, match="insert failed"):
        _clone_usage_window(
            connection,
            source_table="cost_bq_export_summary_daily",
            target_table=AWS_7266_SHADOW_TARGET.legacy_summary_snapshot_table,
            target=AWS_7266_SHADOW_TARGET,
        )

    statements = [sql for sql, _ in connection.executions]
    temporary_table = f"{AWS_7266_SHADOW_TARGET.legacy_summary_snapshot_table}_tmp"
    assert sum(f"DROP TABLE IF EXISTS `{temporary_table}`" in sql for sql in statements) == 2
    assert not any("RENAME TABLE" in sql for sql in statements)


def test_shadow_non_dry_run_creates_targets_and_writes_rows() -> None:
    connection = _RecordingConnection(table_ddls={
        AWS_7266_SHADOW_TARGET.split_unmatched_shadow_table: _TTL_ON_DDL,
    })
    engine = _RecordingEngine(connection)

    result = run_aws_split_cost_shadow(
        engine,
        settings=AwsBillingSettings(account_id=AWS_7266_ACCOUNT_ID),
        summary_fetch_rows=lambda **_kwargs: [_summary_row()],
        unmatched_fetch_rows=lambda **_kwargs: [_resource_row()],
    )

    statements = [sql for sql, _ in connection.executions]
    assert result.summary_rows_written == 1
    assert result.unmatched_rows_written == 1
    assert (
        f"CREATE TABLE IF NOT EXISTS `{AWS_7266_SHADOW_TARGET.split_summary_shadow_table}` "
        "LIKE `cost_bq_export_summary_daily`"
    ) in statements
    assert (
        f"CREATE TABLE IF NOT EXISTS `{AWS_7266_SHADOW_TARGET.split_unmatched_shadow_table}` "
        "LIKE `cost_unmatched_resource_daily`"
    ) in statements
    assert any(
        "INSERT INTO" in sql and f"`{AWS_7266_SHADOW_TARGET.split_summary_shadow_table}`" in sql
        for sql in statements
    )
    assert any(
        "INSERT INTO" in sql
        and f"`{AWS_7266_SHADOW_TARGET.split_unmatched_shadow_table}`" in sql
        for sql in statements
    )
    unmatched_target = AWS_7266_SHADOW_TARGET.split_unmatched_shadow_table
    disable = f"ALTER TABLE `{unmatched_target}` TTL_ENABLE='OFF'"
    writes = [sql for sql in statements if unmatched_target in sql
              and ("DELETE FROM" in sql or "INSERT INTO" in sql)]
    assert writes
    assert all(statements.index(disable) < statements.index(sql) for sql in writes)
    assert [sql for sql in statements if sql.startswith("ALTER TABLE")] == [disable]


def test_snapshot_retry_skips_existing_immutable_snapshot() -> None:
    connection = _RecordingConnection(target_exists=True)
    engine = _RecordingEngine(connection)

    snapshot_aws_split_cost_shadow_legacy(
        engine,
        include_unmatched_resources=False,
    )

    assert _table_exists(connection, AWS_7266_SHADOW_TARGET.legacy_summary_snapshot_table)
    statements = [sql for sql, _ in connection.executions]
    assert all(not sql.startswith("CREATE TABLE") for sql in statements)
    assert all("INSERT INTO" not in sql for sql in statements)
    assert f"SHOW CREATE TABLE `{AWS_7266_SHADOW_TARGET.legacy_summary_snapshot_table}`" in statements


@pytest.mark.parametrize("ddl", [_TTL_ON_DDL, _TTL_OFF_DDL])
def test_new_clone_disables_inherited_ttl_before_copy_and_publish(ddl) -> None:
    target = AWS_7266_SHADOW_TARGET.legacy_unmatched_snapshot_table
    temporary = f"{target}_tmp"
    connection = _RecordingConnection(table_ddls={temporary: ddl})

    _clone_usage_window(
        connection, source_table="cost_unmatched_resource_daily",
        target_table=target, target=AWS_7266_SHADOW_TARGET,
    )

    statements = [sql for sql, _ in connection.executions]
    create = f"CREATE TABLE `{temporary}` LIKE `cost_unmatched_resource_daily`"
    inspect = f"SHOW CREATE TABLE `{temporary}`"
    disable = f"ALTER TABLE `{temporary}` TTL_ENABLE='OFF'"
    insert = next(sql for sql in statements if "INSERT INTO" in sql)
    publish = f"RENAME TABLE `{temporary}` TO `{target}`"
    assert statements.index(create) < statements.index(inspect) < statements.index(disable)
    assert statements.index(disable) < statements.index(insert) < statements.index(publish)
    assert [sql for sql in statements if sql.startswith("ALTER TABLE")] == [disable]


@pytest.mark.parametrize("ddl,has_ttl", [(_NO_TTL_DDL, False), (_TTL_ON_DDL, True),
                                        (_TTL_OFF_DDL, True)])
def test_existing_snapshot_only_protects_metadata_and_preserves_rows(ddl, has_ttl) -> None:
    target = AWS_7266_SHADOW_TARGET.legacy_unmatched_snapshot_table
    connection = _RecordingConnection(target_exists=True, table_ddls={target: ddl})

    _clone_usage_window(
        connection, source_table="cost_unmatched_resource_daily",
        target_table=target, target=AWS_7266_SHADOW_TARGET,
    )

    statements = [sql for sql, _ in connection.executions]
    assert f"SHOW CREATE TABLE `{target}`" in statements
    alters = [sql for sql in statements if sql.startswith("ALTER TABLE")]
    assert alters == ([f"ALTER TABLE `{target}` TTL_ENABLE='OFF'"] if has_ttl else [])
    assert not any(sql.startswith(("DROP", "CREATE", "RENAME")) or "INSERT INTO" in sql
                   for sql in statements)


@pytest.mark.parametrize("source_ddl,target_ddl,has_ttl", [
    (_TTL_ON_DDL, _NO_TTL_DDL, False),
    (_NO_TTL_DDL, _TTL_ON_DDL, True),
    (_TTL_ON_DDL, _TTL_OFF_DDL, True),
])
def test_ensure_checks_actual_target_not_source(source_ddl, target_ddl, has_ttl) -> None:
    target = AWS_7266_SHADOW_TARGET.split_unmatched_shadow_table
    connection = _RecordingConnection(target_exists=True, table_ddls={
        "cost_unmatched_resource_daily": source_ddl, target: target_ddl,
    })

    _ensure_table(connection, source_table="cost_unmatched_resource_daily", target_table=target)

    statements = [sql for sql, _ in connection.executions]
    assert statements[0] == (
        f"CREATE TABLE IF NOT EXISTS `{target}` LIKE `cost_unmatched_resource_daily`"
    )
    assert statements[1] == f"SHOW CREATE TABLE `{target}`"
    assert statements[2:] == ([f"ALTER TABLE `{target}` TTL_ENABLE='OFF'"] if has_ttl else [])


@pytest.mark.parametrize("path", ["new_snapshot", "existing_snapshot", "ensure"])
@pytest.mark.parametrize("fail_prefix", ["SHOW CREATE TABLE", "ALTER TABLE"])
def test_protection_failure_never_copies_or_publishes(path, fail_prefix) -> None:
    target = AWS_7266_SHADOW_TARGET.legacy_unmatched_snapshot_table
    temporary = f"{target}_tmp"
    connection = _RecordingConnection(
        target_exists=path == "existing_snapshot", fail_prefix=fail_prefix,
        table_ddls={target: _TTL_ON_DDL, temporary: _TTL_ON_DDL},
    )

    with pytest.raises(RuntimeError, match="statement failed"):
        if path == "ensure":
            _ensure_table(connection, source_table="cost_unmatched_resource_daily",
                          target_table=target)
        else:
            _clone_usage_window(
                connection, source_table="cost_unmatched_resource_daily",
                target_table=target, target=AWS_7266_SHADOW_TARGET,
            )

    statements = [sql for sql, _ in connection.executions]
    assert not any("INSERT INTO" in sql or sql.startswith("RENAME") for sql in statements)
    if path == "new_snapshot":
        assert statements[-1] == f"DROP TABLE IF EXISTS `{temporary}`"
    else:
        assert not any(sql.startswith("DROP") for sql in statements)


def test_missing_metadata_stops_new_clone_and_cleans_tmp() -> None:
    target = AWS_7266_SHADOW_TARGET.legacy_unmatched_snapshot_table
    temporary = f"{target}_tmp"
    connection = _RecordingConnection(table_ddls={temporary: None})
    with pytest.raises(RuntimeError, match="expected one metadata row"):
        _clone_usage_window(
            connection, source_table="cost_unmatched_resource_daily",
            target_table=target, target=AWS_7266_SHADOW_TARGET,
        )
    statements = [sql for sql, _ in connection.executions]
    assert statements[-1] == f"DROP TABLE IF EXISTS `{temporary}`"
    assert not any("INSERT INTO" in sql or sql.startswith("RENAME") for sql in statements)


@pytest.mark.parametrize("fail_prefix", ["SHOW CREATE TABLE", "ALTER TABLE"])
def test_run_stops_before_fetch_or_replacement_if_protection_fails(fail_prefix) -> None:
    connection = _RecordingConnection(fail_prefix=fail_prefix, table_ddls={
        AWS_7266_SHADOW_TARGET.split_summary_shadow_table: _TTL_ON_DDL,
    })
    def unexpected_fetch(**_kwargs):
        pytest.fail("fetch must not start before TTL protection succeeds")

    with pytest.raises(RuntimeError, match="statement failed"):
        run_aws_split_cost_shadow(
            _RecordingEngine(connection), settings=AwsBillingSettings(account_id=AWS_7266_ACCOUNT_ID),
            summary_fetch_rows=unexpected_fetch, unmatched_fetch_rows=unexpected_fetch,
        )
    assert not any("DELETE FROM" in sql or "INSERT INTO" in sql
                   for sql, _ in connection.executions)


def test_ttl_protection_is_noop_on_real_sqlite() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)
    statements = []
    try:
        with engine.connect() as connection:
            event.listen(connection, "before_cursor_execute",
                         lambda _c, _q, statement, *_a: statements.append(statement))
            shadow._disable_shadow_ttl(connection, "unused")
        assert statements == []
    finally:
        engine.dispose()


@pytest.mark.parametrize("dry_run", [True, False])
def test_skipping_unmatched_never_touches_or_fetches_it(dry_run) -> None:
    connection = _RecordingConnection()
    def unexpected_fetch(**_kwargs):
        pytest.fail("unmatched fetch must be skipped")

    result = run_aws_split_cost_shadow(
        _RecordingEngine(connection), settings=AwsBillingSettings(account_id=AWS_7266_ACCOUNT_ID),
        include_unmatched_resources=False, dry_run=dry_run,
        summary_fetch_rows=lambda **_kwargs: [_summary_row()],
        unmatched_fetch_rows=unexpected_fetch,
    )
    assert result.unmatched_rows_seen == result.unmatched_rows_written == 0
    assert not any("unmatched" in sql for sql, _ in connection.executions)
    if dry_run:
        assert connection.executions == []
