import hashlib
import json
import re
from datetime import date

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError

from cost_insight.common import db_retry
from cost_insight.jobs import refresh_attribution_daily, state_store
from cost_insight.jobs.job_keys import source_job_name
from cost_insight.jobs.refresh_attribution_daily import (
    _INSERT_ATTRIBUTION_DAILY_FROM_SUMMARY,
    SUMMARY_JOB_NAME,
    CostAttributionSource,
    _positive_rowcount,
    _quote_table_identifier,
    _summary_insert_statements,
    _watermark,
    normalized_identity_sql,
    run_refresh_cost_attribution_from_summary,
)

SOURCE = CostAttributionSource(vendor="gcp", account_id="pingcap-testing-account")
_JOIN_ON_CLAUSE = re.compile(
    r"\bON\b(.*?)(?=\b(?:LEFT\s+JOIN|JOIN|WHERE|GROUP\s+BY|HAVING)\b)",
    re.DOTALL | re.IGNORECASE,
)
_SUBQUERY_IN_JOIN_ON = re.compile(r"\b(?:SELECT|EXISTS)\b", re.IGNORECASE)


def _sqlite_engine():
    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)
    with engine.begin() as connection:
        _register_mysqlish_sqlite_functions(connection)
        connection.execute(
            text(
                """
                CREATE TABLE cost_job_state (
                  job_name TEXT PRIMARY KEY,
                  watermark_json TEXT,
                  last_started_at TEXT,
                  last_succeeded_at TEXT,
                  last_status TEXT,
                  last_error TEXT,
                  updated_at TEXT
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE cost_kubernetes_pvc_pod_mapping (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  vendor TEXT NOT NULL,
                  account_id TEXT NOT NULL,
                  persistent_volume_name TEXT NOT NULL,
                  pod_uid TEXT NOT NULL,
                  author TEXT,
                  org TEXT,
                  repo TEXT,
                  UNIQUE(vendor, account_id, persistent_volume_name, pod_uid)
                )
                """
            )
        )
    return engine


def _register_mysqlish_sqlite_functions(connection) -> None:
    raw_connection = connection.connection.driver_connection
    json_null = "__JSON_NULL__"

    def concat(*values):
        return "".join("" if value is None else str(value) for value in values)

    def concat_ws(separator, *values):
        return str(separator).join(str(value) for value in values if value is not None)

    def date_format(value, pattern):
        if value is None:
            return None
        if pattern == "%Y-%m-%d":
            return str(value)[:10]
        return str(value)

    def sha2(value, bits):
        if value is None:
            value = ""
        if int(bits) != 256:
            raise ValueError("test SHA2 only supports 256 bits")
        return hashlib.sha256(str(value).encode("utf-8")).hexdigest()

    def substring_index(value, delimiter, count):
        if value is None:
            return ""
        parts = str(value).split(str(delimiter))
        count = int(count)
        if count >= 0:
            return str(delimiter).join(parts[:count])
        return str(delimiter).join(parts[count:])

    def json_unquote(value):
        if value == json_null:
            return None
        if isinstance(value, str) and value.startswith('"'):
            return json.loads(value)
        return value

    def json_key(path):
        if not path.startswith("$."):
            return None
        key = path[2:]
        return json.loads(key) if key.startswith('"') and key.endswith('"') else key

    def json_extract(value, path):
        if value is None:
            return None
        parsed = json.loads(value)
        key = json_key(path)
        if not isinstance(parsed, dict) or key not in parsed:
            return None
        extracted = parsed[key]
        if extracted is None:
            return json_null
        return json.dumps(extracted, sort_keys=True, separators=(",", ":"))

    def json_type(value):
        if value is None:
            return None
        if value == json_null:
            return "NULL"
        parsed = json.loads(value) if isinstance(value, str) else value
        return {
            dict: "OBJECT", list: "ARRAY", type(None): "NULL", bool: "BOOLEAN",
            int: "INTEGER", float: "DOUBLE", str: "STRING",
        }[type(parsed)]

    def json_remove(value, *paths):
        if value is None:
            return None
        parsed = json.loads(value)
        if not isinstance(parsed, dict):
            return value
        for path in paths:
            key = json_key(path)
            if key is not None:
                parsed.pop(key, None)
        return json.dumps(parsed, sort_keys=True, separators=(",", ":"))

    def json_set(value, *path_values):
        parsed = json.loads(value)
        for path, replacement in zip(path_values[::2], path_values[1::2], strict=True):
            key = json_key(path)
            if key is not None:
                parsed[key] = replacement
        return json.dumps(parsed, sort_keys=True, separators=(",", ":"))

    def json_contains(target, candidate):
        if target is None or candidate is None:
            return 0
        target_json = json.loads(target)
        candidate_json = json.loads(candidate)
        return int(
            all(
                key in target_json and target_json[key] == value
                for key, value in candidate_json.items()
            )
        )

    def json_length(value):
        if value is None:
            return None
        parsed = json.loads(value)
        return len(parsed) if isinstance(parsed, dict) else 0

    raw_connection.create_function("CONCAT", -1, concat)
    raw_connection.create_function("CONCAT_WS", -1, concat_ws)
    raw_connection.create_function("DATE_FORMAT", 2, date_format)
    raw_connection.create_function("JSON_CONTAINS", 2, json_contains)
    raw_connection.create_function("JSON_EXTRACT", 2, json_extract)
    raw_connection.create_function("JSON_LENGTH", 1, json_length)
    raw_connection.create_function("JSON_REMOVE", -1, json_remove)
    raw_connection.create_function("JSON_SET", -1, json_set)
    raw_connection.create_function("JSON_TYPE", 1, json_type)
    raw_connection.create_function("JSON_UNQUOTE", 1, json_unquote)
    raw_connection.create_function("SHA2", 2, sha2)
    raw_connection.create_function("SUBSTRING_INDEX", 3, substring_index)


@pytest.mark.parametrize("value,expected_type", (
    (None, None), ('{}', 'OBJECT'), (' {}', 'OBJECT'),
    ('[]', 'ARRAY'), ('[1]', 'ARRAY'), ('null', 'NULL'),
    ('123', 'INTEGER'), ('1.25', 'DOUBLE'), ('true', 'BOOLEAN'),
    ('false', 'BOOLEAN'), ('"label"', 'STRING'),
))
def test_sqlite_json_type_matches_mysql(value, expected_type) -> None:
    engine = _sqlite_engine()
    try:
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT JSON_TYPE(:value)"), {"value": value},
            ).scalar_one() == expected_type
            if value is not None:
                assert connection.execute(
                    text("SELECT JSON_TYPE(JSON_EXTRACT(:document, '$.value'))"),
                    {"document": '{"value":' + value + '}'},
                ).scalar_one() == expected_type
    finally:
        engine.dispose()


def test_allocation_tag_match_prefers_underscore_shared_pool() -> None:
    engine = _sqlite_engine()
    expression = refresh_attribution_daily._allocation_tags_for_match_sql(":vendor_tags_json")
    try:
        with engine.connect() as connection:
            matched_tags = connection.execute(
                text(f"SELECT {expression}"),
                {
                    "vendor_tags_json": (
                        '{"tenant":"tenant-0858","shared_pool":"canonical-pool",'
                        '"shared-pool":"legacy-pool"}'
                    )
                },
            ).scalar_one()
    finally:
        engine.dispose()

    assert json.loads(matched_tags) == {"shared_pool": "canonical-pool"}


def test_summary_match_tags_restore_legacy_usedby_without_overwriting_explicit_tags() -> None:
    engine = _sqlite_engine()
    expression = refresh_attribution_daily._summary_tags_for_match_sql(
        ":vendor_tags_json",
        ":author",
        ":source_schema_version",
        ":owner",
    )
    try:
        with engine.connect() as connection:
            restored = connection.execute(
                text(f"SELECT {expression}"),
                {
                    "vendor_tags_json": '{"cluster":"cluster-1"}',
                    "author": "test-infra",
                    "source_schema_version": None,
                    "owner": None,
                },
            ).scalar_one()
            explicit = connection.execute(
                text(f"SELECT {expression}"),
                {
                    "vendor_tags_json": '{"usedby":"explicit"}',
                    "author": "test-infra",
                    "source_schema_version": None,
                    "owner": None,
                },
            ).scalar_one()
            split_owner = connection.execute(
                text(f"SELECT {expression}"),
                {
                    "vendor_tags_json": None,
                    "author": "owner@pingcap.com",
                    "source_schema_version": "aws_split_cost_v1",
                    "owner": "owner@pingcap.com",
                },
            ).scalar_one()
    finally:
        engine.dispose()

    assert json.loads(restored) == {"cluster": "cluster-1", "usedby": "test-infra"}
    assert json.loads(explicit) == {"usedby": "explicit"}
    assert split_owner is None


def test_watermark_formats_dates() -> None:
    assert _watermark(
        vendor="gcp",
        account_id="pingcap-testing-account",
        start_date=date(2026, 5, 9),
        end_date=date(2026, 5, 17),
    ) == {
        "vendor": "gcp",
        "account_id": "pingcap-testing-account",
        "start_date": "2026-05-09",
        "end_date": "2026-05-17",
    }


def test_positive_rowcount_normalizes_unknown_values() -> None:
    assert _positive_rowcount(None) == 0
    assert _positive_rowcount(-1) == 0
    assert _positive_rowcount(3) == 3


def test_normalized_identity_sql_replaces_label_unsafe_characters() -> None:
    sql = normalized_identity_sql("employee.email")

    assert "LOWER(COALESCE(employee.email, ''))" in sql
    assert "SUBSTRING_INDEX" in sql
    assert "'@'" in sql
    assert "'-'" in sql
    assert "'.'" in sql
    assert "'_'" in sql
    assert "' '" in sql


def test_run_refresh_attribution_from_summary_dry_run_counts_summary_rows() -> None:
    engine = _sqlite_engine()
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    CREATE TABLE cost_bq_export_summary_daily (
                      usage_date DATE NOT NULL,
                      vendor TEXT NOT NULL,
                      account_id TEXT NOT NULL
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO cost_bq_export_summary_daily (usage_date, vendor, account_id)
                    VALUES
                      ('2026-05-09', 'gcp', 'pingcap-testing-account'),
                      ('2026-05-10', 'gcp', 'pingcap-testing-account'),
                      ('2026-05-10', 'aws', '123456789012')
                    """
                )
            )

        summary = run_refresh_cost_attribution_from_summary(
            engine,
            source=SOURCE,
            start_date=date(2026, 5, 9),
            end_date=date(2026, 5, 10),
            dry_run=True,
        )

        assert summary.summary_rows == 2
        assert summary.rows_deleted == 0
        assert summary.rows_inserted == 0
        assert summary.dry_run is True
        with engine.begin() as connection:
            assert (
                state_store.get_job_state(
                    connection,
                    source_job_name(
                        SUMMARY_JOB_NAME,
                        vendor=SOURCE.vendor,
                        account_id=SOURCE.account_id,
                    ),
                )
                is None
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("vendor", ["aws", "azure"])
def test_run_refresh_tag_allocated_vendor_requires_tcms_before_writing(vendor: str) -> None:
    engine = _sqlite_engine()
    source = CostAttributionSource(vendor=vendor, account_id="account-1")
    try:
        with pytest.raises(ValueError, match="tcms_allocation_table is required"):
            run_refresh_cost_attribution_from_summary(
                engine,
                source=source,
                start_date=date(2026, 8, 10),
                end_date=date(2026, 8, 10),
            )

        with engine.begin() as connection:
            assert (
                state_store.get_job_state(
                    connection,
                    source_job_name(
                        SUMMARY_JOB_NAME,
                        vendor=source.vendor,
                        account_id=source.account_id,
                    ),
                )
                is None
            )
    finally:
        engine.dispose()


def test_run_refresh_aws_attribution_requires_readable_tcms_before_writing() -> None:
    engine = _sqlite_engine()
    source = CostAttributionSource(vendor="aws", account_id="946646677266")
    try:
        with pytest.raises(OperationalError, match="no such table"):
            run_refresh_cost_attribution_from_summary(
                engine,
                source=source,
                start_date=date(2026, 8, 10),
                end_date=date(2026, 8, 10),
                tcms_allocation_table="missing_resource_allocation",
            )

        with engine.begin() as connection:
            assert (
                state_store.get_job_state(
                    connection,
                    source_job_name(
                        SUMMARY_JOB_NAME,
                        vendor=source.vendor,
                        account_id=source.account_id,
                    ),
                )
                is None
            )
    finally:
        engine.dispose()


def test_run_refresh_attribution_from_summary_marks_success(monkeypatch) -> None:
    engine = _sqlite_engine()
    executed = []
    materializer_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        refresh_attribution_daily,
        "run_materialize_resource_serving",
        lambda _engine, **kwargs: materializer_calls.append(kwargs),
    )

    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE cost_resource_serving_publication (
                  basis_key TEXT,
                  vendor TEXT,
                  account_id TEXT,
                  usage_date TEXT
                )
                """
            )
        )
        connection.execute(
            text(
                """
                INSERT INTO cost_resource_serving_publication VALUES
                  ('native', 'gcp', 'pingcap-testing-account', '2026-05-09'),
                  ('native', 'gcp', 'pingcap-testing-account', '2026-05-11'),
                  ('eq_allocated', 'gcp', 'pingcap-testing-account', '2026-05-09'),
                  ('native', 'aws', '946646677266', '2026-05-09')
                """
            )
        )

    def fake_execute(self, statement, params=None, *args, **kwargs):
        sql = str(statement)
        if "DELETE FROM cost_attribution_daily" in sql:
            executed.append(("delete", params))

            class Result:
                rowcount = 2

            return Result()
        if "FROM cost_bq_export_summary_daily summary" in sql:
            executed.append(("insert-summary", params))

            class Result:
                rowcount = 5

            return Result()
        return original_execute(self, statement, params, *args, **kwargs)

    original_execute = Connection.execute
    monkeypatch.setattr("sqlalchemy.engine.base.Connection.execute", fake_execute)

    try:
        summary = run_refresh_cost_attribution_from_summary(
            engine,
            source=SOURCE,
            start_date=date(2026, 5, 9),
            end_date=date(2026, 5, 10),
        )

        assert summary.rows_deleted == 2
        assert summary.rows_inserted == 5
        assert [kind for kind, _params in executed] == ["delete", "insert-summary"]
        assert materializer_calls == [
            {
                "start_date": date(2026, 5, 9),
                "end_date": date(2026, 5, 10),
                "vendor": "gcp",
                "account_id": "pingcap-testing-account",
            }
        ]
        with engine.begin() as connection:
            state = state_store.get_job_state(
                connection,
                source_job_name(
                    SUMMARY_JOB_NAME,
                    vendor=SOURCE.vendor,
                    account_id=SOURCE.account_id,
                ),
            )
            remaining_publications = connection.execute(
                text(
                    """
                    SELECT basis_key, vendor, account_id, usage_date
                    FROM cost_resource_serving_publication
                    ORDER BY basis_key, vendor, usage_date
                    """
                )
            ).all()
        assert state is not None
        assert state.last_status == "succeeded"
        assert remaining_publications == [
            ("eq_allocated", "gcp", "pingcap-testing-account", "2026-05-09"),
            ("native", "aws", "946646677266", "2026-05-09"),
            ("native", "gcp", "pingcap-testing-account", "2026-05-11"),
        ]
    finally:
        engine.dispose()


def test_refresh_failure_rolls_back_resource_serving_invalidation(monkeypatch) -> None:
    engine = _sqlite_engine()
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE cost_resource_serving_publication (
                  basis_key TEXT,
                  vendor TEXT,
                  account_id TEXT,
                  usage_date TEXT
                )
                """
            )
        )
        connection.execute(
            text(
                """
                INSERT INTO cost_resource_serving_publication VALUES
                  ('native', 'gcp', 'pingcap-testing-account', '2026-05-09')
                """
            )
        )

    original_execute = Connection.execute

    def fake_execute(self, statement, params=None, *args, **kwargs):
        sql = str(statement)
        if "DELETE FROM cost_attribution_daily" in sql or (
            "FROM cost_bq_export_summary_daily summary" in sql
        ):
            class Result:
                rowcount = 1

            return Result()
        return original_execute(self, statement, params, *args, **kwargs)

    def fail_after_invalidation(*args, **kwargs):
        raise RuntimeError("failed after publication invalidation")

    monkeypatch.setattr("sqlalchemy.engine.base.Connection.execute", fake_execute)
    monkeypatch.setattr(state_store, "mark_job_succeeded", fail_after_invalidation)

    try:
        with pytest.raises(RuntimeError, match="failed after publication invalidation"):
            run_refresh_cost_attribution_from_summary(
                engine,
                source=SOURCE,
                start_date=date(2026, 5, 9),
                end_date=date(2026, 5, 10),
            )

        with engine.begin() as connection:
            assert connection.execute(
                text("SELECT COUNT(*) FROM cost_resource_serving_publication")
            ).scalar_one() == 1
            state = state_store.get_job_state(
                connection,
                source_job_name(
                    SUMMARY_JOB_NAME,
                    vendor=SOURCE.vendor,
                    account_id=SOURCE.account_id,
                ),
            )
        assert state is not None
        assert state.last_status == "failed"
    finally:
        engine.dispose()


def test_summary_attribution_resolves_unambiguous_pvc_pod_owner() -> None:
    engine = _sqlite_engine()
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    CREATE TABLE cost_bq_export_summary_daily (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      usage_date TEXT NOT NULL,
                      vendor TEXT NOT NULL,
                      account_id TEXT NOT NULL,
                      service_name TEXT,
                      sku_name TEXT,
                      usage_type TEXT,
                      cost_driver_key TEXT,
                      region TEXT,
                      org TEXT,
                      repo TEXT,
                      target_branch TEXT,
                      resource_name TEXT,
                      vendor_tags_json TEXT,
                      source_allocation_scope TEXT NOT NULL DEFAULT 'direct',
                      namespace TEXT,
                      workload_name TEXT,
                      workload_type TEXT,
                      author TEXT,
                      owner TEXT,
                      service TEXT,
                      project TEXT,
                      service_exec_id TEXT,
                      source_row_hash TEXT,
                      list_cost REAL,
                      effective_cost REAL,
                      credit_amount REAL,
                      net_cost REAL,
                      currency TEXT NOT NULL DEFAULT 'USD'
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE cost_attribution_daily (
                      usage_date TEXT NOT NULL,
                      vendor TEXT NOT NULL,
                      account_id TEXT NOT NULL,
                      service_name TEXT,
                      sku_name TEXT,
                      usage_type TEXT,
                      cost_driver_key TEXT,
                      region TEXT,
                      org TEXT,
                      repo TEXT,
                      target_branch TEXT,
                      resource_name TEXT,
                      vendor_tags_json TEXT,
                      source_allocation_scope TEXT NOT NULL DEFAULT 'direct',
                      namespace TEXT,
                      workload_name TEXT,
                      workload_type TEXT,
                      author TEXT,
                      owner TEXT,
                      service TEXT,
                      project TEXT,
                      service_exec_id TEXT,
                      attribution_key TEXT,
                      attribution_source TEXT,
                      attribution_status TEXT,
                      employee_id INTEGER,
                      group_id INTEGER,
                      manager_id INTEGER,
                      usage_seconds REAL,
                      list_cost REAL,
                      effective_cost REAL,
                      credit_amount REAL,
                      net_cost REAL,
                      currency TEXT NOT NULL DEFAULT 'USD',
                      source_rows INTEGER,
                      dimension_hash TEXT,
                      source_summary_row_hash TEXT
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE roster_employees (
                      id INTEGER PRIMARY KEY,
                      email TEXT,
                      github_id TEXT,
                      en_name TEXT,
                      group_id INTEGER,
                      manager_id INTEGER
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE roster_groups (
                      id INTEGER PRIMARY KEY,
                      is_active INTEGER,
                      manager_id INTEGER
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO roster_employees (id, email, github_id, en_name, group_id, manager_id)
                    VALUES
                      (1, 'alice@pingcap.com', 'alice', 'Alice', 10, 100),
                      (2, 'bob@pingcap.com', 'bob', 'Bob', 20, 200),
                      (3, 'no-github-1@pingcap.com', NULL, 'No Github One', 30, 300),
                      (4, 'no-github-2@pingcap.com', NULL, 'No Github Two', 40, 400),
                      (5, 'shared@one.com', 'shared-one', 'Shared One', 30, 300),
                      (6, 'shared@two.com', 'shared-two', 'Shared Two', 40, 400),
                      (7, 'flare.zuo@pingcap.com', 'wuhui.zuo', 'Flare Zuo', 30, 300),
                      (8, 'local-only@pingcap.com', 'not-local-only', 'Local Only', 40, 400),
                      (9, 'yinsu@pingcap.com', 'yinsu', 'Yinsu', 10, 100),
                      (10, 'collision@pingcap.com', 'no_github_1', 'Collision', 40, 400)
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO roster_groups (id, is_active, manager_id)
                    VALUES (10, 1, 100), (20, 1, 200)
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO cost_kubernetes_pvc_pod_mapping (
                      vendor, account_id, persistent_volume_name, pod_uid, author, org, repo
                    ) VALUES
                      (
                        'gcp', 'pingcap-testing-account', 'pvc-unique', 'uid-unique',
                        'alice', 'pingcap', 'tidb'
                      ),
                      (
                        'gcp', 'pingcap-testing-account', 'pvc-shared', 'uid-shared-a',
                        'alice', 'pingcap', 'tidb'
                      ),
                      (
                        'gcp', 'pingcap-testing-account', 'pvc-shared', 'uid-shared-b',
                        'bob', 'pingcap', 'tidb'
                      ),
                      (
                        'gcp', 'pingcap-testing-account', 'pvc-direct-author', 'uid-direct',
                        'alice', 'pingcap', 'tidb'
                      ),
                      (
                        'gcp', 'pingcap-testing-account', 'pvc-override', 'uid-override',
                        'flaky-claw', 'pingcap', 'tidb'
                      )
                    """
                )
            )
            connection.execute(
                text(
                    """
                        INSERT INTO cost_bq_export_summary_daily (
                          usage_date, vendor, account_id, service_name, sku_name,
                          resource_name, author, owner, list_cost, effective_cost, credit_amount, net_cost,
                          source_row_hash
                    ) VALUES
                      (
                        '2026-08-16', 'gcp', 'pingcap-testing-account',
                            'Compute Engine', 'Persistent Disk', 'pvc-unique', NULL, NULL, 10, 10, 0, 10,
                            'summary-pvc-unique'
                      ),
                      (
                        '2026-08-16', 'gcp', 'pingcap-testing-account',
                            'Compute Engine', 'Persistent Disk', 'pvc-shared', NULL, NULL, 20, 20, 0, 20,
                            'summary-pvc-shared'
                      ),
                      (
                        '2026-08-16', 'gcp', 'pingcap-testing-account',
                            'Compute Engine', 'Persistent Disk', 'pvc-direct-author', 'bob', NULL, 30, 30, 0, 30,
                            'summary-pvc-direct-author'
                      ),
                      (
                        '2026-08-16', 'gcp', 'pingcap-testing-account',
                            'Compute Engine', 'Persistent Disk', 'unmatched-gcp-author', 'unknown-author', NULL, 35, 35, 0, 35,
                            'summary-unmatched-gcp-author'
                      ),
                      (
                        '2026-08-16', 'gcp', 'pingcap-testing-account',
                            'Compute Engine', 'Persistent Disk', 'pvc-override', '', NULL, 36, 36, 0, 36,
                            'summary-pvc-override'
                      ),
                      (
                        '2026-08-16', 'gcp', 'pingcap-testing-account',
                            'Compute Engine', 'Persistent Disk', 'direct-override', ' flaky-claw ', NULL, 37, 37, 0, 37,
                            'summary-direct-override'
                      ),
                      (
                        '2026-08-16', 'gcp', 'pingcap-testing-account',
                            'Compute Engine', 'Persistent Disk', 'email-author', 'alice@pingcap.com', NULL, 38, 38, 0, 38,
                            'summary-email-author'
                      ),
                      (
                        '2026-08-16', 'tencent', '100050658404',
                            '容器服务 TKE', 'native node', 'owner-label', 'bob', 'alice', 40, 40, 0, 40,
                            'summary-owner-label'
                      ),
                      (
                        '2026-08-16', 'tencent', '100050658404',
                            '容器服务 TKE', 'native node', 'owner-fallback', NULL, 'alice', 50, 50, 0, 50,
                            'summary-owner-fallback'
                      ),
                      (
                        '2026-08-16', 'tencent', '100050658404',
                            '容器服务 TKE', 'native node', 'owner-placeholder', NULL, '-', 60, 60, 0, 60,
                            'summary-owner-placeholder'
                      ),
                      (
                        '2026-08-16', 'tencent', '100050658404',
                            '容器服务 TKE', 'native node', 'owner-literal', NULL, 'data_at_rest', 70, 70, 0, 70,
                            'summary-owner-literal'
                      ),
                      (
                        '2026-08-16', 'tencent', '100050658404',
                            '容器服务 TKE', 'native node', 'ambiguous-author', 'shared', NULL, 80, 80, 0, 80,
                            'summary-ambiguous-author'
                      ),
                      (
                        '2026-08-16', 'tencent', '100050658404',
                            '容器服务 TKE', 'native node', 'empty-author', '', NULL, 90, 90, 0, 90,
                            'summary-empty-author'
                      ),
                      (
                        '2026-08-16', 'tencent', '100050658404',
                            '容器服务 TKE', 'native node', 'author-wins', 'unknown-author', 'alice', 100, 100, 0, 100,
                            'summary-author-wins'
                      ),
                      (
                        '2026-08-16', 'tencent', '100050658404',
                            '容器服务 TKE', 'native node', 'owner-email', NULL, 'local-only', 110, 110, 0, 110,
                            'summary-owner-email'
                      ),
                      (
                        '2026-08-16', 'tencent', '100050658404',
                            '容器服务 TKE', 'native node', 'owner-normalized', NULL, 'flare_zuo', 120, 120, 0, 120,
                            'summary-owner-normalized'
                      ),
                      (
                        '2026-08-16', 'tencent', '100050658404',
                            '容器服务 TKE', 'native node', 'email-normalized-collision', 'no-github-1', NULL, 130, 130, 0, 130,
                            'summary-email-normalized-collision'
                      )
                    """
                )
            )

        summary = run_refresh_cost_attribution_from_summary(
            engine,
            source=SOURCE,
            start_date=date(2026, 8, 16),
            end_date=date(2026, 8, 16),
        )

        assert summary.rows_inserted == 7
        with engine.begin() as connection:
            rows = {
                row["resource_name"]: dict(row)
                for row in connection.execute(
                    text(
                        """
                        SELECT resource_name, author, org, repo, owner, attribution_source,
                               attribution_status, employee_id, net_cost, source_summary_row_hash
                        FROM cost_attribution_daily
                        WHERE vendor = 'gcp'
                        """
                    )
                ).mappings()
            }

        assert rows["pvc-unique"] == {
            "resource_name": "pvc-unique",
            "author": "alice",
            "org": "pingcap",
            "repo": "tidb",
            "owner": "alice@pingcap.com",
            "attribution_source": "pvc_pod_github",
            "attribution_status": "matched",
            "employee_id": 1,
            "net_cost": 10.0,
            "source_summary_row_hash": "summary-pvc-unique",
        }
        assert rows["pvc-shared"] == {
            "resource_name": "pvc-shared",
            "author": None,
            "org": None,
            "repo": None,
            "owner": None,
            "attribution_source": "missing_author",
            "attribution_status": "unattributed",
            "employee_id": None,
            "net_cost": 20.0,
            "source_summary_row_hash": "summary-pvc-shared",
        }
        assert rows["pvc-direct-author"] == {
            "resource_name": "pvc-direct-author",
            "author": "bob",
            "org": None,
            "repo": None,
            "owner": "bob@pingcap.com",
            "attribution_source": "author_github",
            "attribution_status": "matched",
            "employee_id": 2,
            "net_cost": 30.0,
            "source_summary_row_hash": "summary-pvc-direct-author",
        }
        assert rows["unmatched-gcp-author"] == {
            "resource_name": "unmatched-gcp-author",
            "author": "unknown-author",
            "org": None,
            "repo": None,
            "owner": None,
            "attribution_source": "author_label",
            "attribution_status": "unmatched",
            "employee_id": None,
            "net_cost": 35.0,
            "source_summary_row_hash": "summary-unmatched-gcp-author",
        }
        assert rows["pvc-override"] == {
            "resource_name": "pvc-override",
            "author": "flaky-claw",
            "org": "pingcap",
            "repo": "tidb",
            "owner": "yinsu@pingcap.com",
            "attribution_source": "pvc_pod_override",
            "attribution_status": "matched",
            "employee_id": 9,
            "net_cost": 36.0,
            "source_summary_row_hash": "summary-pvc-override",
        }
        assert rows["direct-override"] == {
            "resource_name": "direct-override",
            "author": "flaky-claw",
            "org": None,
            "repo": None,
            "owner": "yinsu@pingcap.com",
            "attribution_source": "author_override",
            "attribution_status": "matched",
            "employee_id": 9,
            "net_cost": 37.0,
            "source_summary_row_hash": "summary-direct-override",
        }
        assert rows["email-author"] == {
            "resource_name": "email-author",
            "author": "alice@pingcap.com",
            "org": None,
            "repo": None,
            "owner": "alice@pingcap.com",
            "attribution_source": "author_email",
            "attribution_status": "matched",
            "employee_id": 1,
            "net_cost": 38.0,
            "source_summary_row_hash": "summary-email-author",
        }
        tencent_source = CostAttributionSource(vendor="tencent", account_id="100050658404")
        summary = run_refresh_cost_attribution_from_summary(
            engine,
            source=tencent_source,
            start_date=date(2026, 8, 16),
            end_date=date(2026, 8, 16),
        )

        assert summary.rows_inserted == 10
        with engine.begin() as connection:
            attribution_rows = [
                dict(row)
                for row in connection.execute(
                    text(
                        """
                        SELECT resource_name, author, org, repo, owner, attribution_source,
                               attribution_status, employee_id, net_cost, source_summary_row_hash
                        FROM cost_attribution_daily
                        WHERE vendor = 'tencent'
                        """
                    )
                ).mappings()
            ]
        rows = {row["resource_name"]: row for row in attribution_rows}
        assert sum(row["resource_name"] == "owner-placeholder" for row in attribution_rows) == 1
        assert rows["owner-label"] == {
            "resource_name": "owner-label",
            "author": "bob",
            "org": None,
            "repo": None,
            "owner": "bob@pingcap.com",
            "attribution_source": "author_github",
            "attribution_status": "matched",
            "employee_id": 2,
            "net_cost": 40.0,
            "source_summary_row_hash": "summary-owner-label",
        }
        assert rows["owner-fallback"] == {
            "resource_name": "owner-fallback",
            "author": None,
            "org": None,
            "repo": None,
            "owner": "alice@pingcap.com",
            "attribution_source": "owner_github",
            "attribution_status": "matched",
            "employee_id": 1,
            "net_cost": 50.0,
            "source_summary_row_hash": "summary-owner-fallback",
        }
        assert rows["owner-placeholder"] == {
            "resource_name": "owner-placeholder",
            "author": None,
            "org": None,
            "repo": None,
            "owner": None,
            "attribution_source": "owner_label",
            "attribution_status": "unmatched",
            "employee_id": None,
            "net_cost": 60.0,
            "source_summary_row_hash": "summary-owner-placeholder",
        }
        assert rows["owner-literal"] == {
            "resource_name": "owner-literal",
            "author": None,
            "org": None,
            "repo": None,
            "owner": None,
            "attribution_source": "owner_label",
            "attribution_status": "unmatched",
            "employee_id": None,
            "net_cost": 70.0,
            "source_summary_row_hash": "summary-owner-literal",
        }
        assert rows["ambiguous-author"] == {
            "resource_name": "ambiguous-author",
            "author": "shared",
            "org": None,
            "repo": None,
            "owner": None,
            "attribution_source": "author_label",
            "attribution_status": "unmatched",
            "employee_id": None,
            "net_cost": 80.0,
            "source_summary_row_hash": "summary-ambiguous-author",
        }
        assert rows["email-normalized-collision"] == {
            "resource_name": "email-normalized-collision",
            "author": "no-github-1",
            "org": None,
            "repo": None,
            "owner": None,
            "attribution_source": "author_label",
            "attribution_status": "unmatched",
            "employee_id": None,
            "net_cost": 130.0,
            "source_summary_row_hash": "summary-email-normalized-collision",
        }
        assert rows["empty-author"] == {
            "resource_name": "empty-author",
            "author": None,
            "org": None,
            "repo": None,
            "owner": None,
            "attribution_source": "missing_author",
            "attribution_status": "unattributed",
            "employee_id": None,
            "net_cost": 90.0,
            "source_summary_row_hash": "summary-empty-author",
        }
        assert rows["author-wins"] == {
            "resource_name": "author-wins",
            "author": "unknown-author",
            "org": None,
            "repo": None,
            "owner": None,
            "attribution_source": "author_label",
            "attribution_status": "unmatched",
            "employee_id": None,
            "net_cost": 100.0,
            "source_summary_row_hash": "summary-author-wins",
        }
        assert rows["owner-email"] == {
            "resource_name": "owner-email",
            "author": None,
            "org": None,
            "repo": None,
            "owner": "local-only@pingcap.com",
            "attribution_source": "owner_email",
            "attribution_status": "matched",
            "employee_id": 8,
            "net_cost": 110.0,
            "source_summary_row_hash": "summary-owner-email",
        }
        assert rows["owner-normalized"] == {
            "resource_name": "owner-normalized",
            "author": None,
            "org": None,
            "repo": None,
            "owner": "flare.zuo@pingcap.com",
            "attribution_source": "owner_normalized",
            "attribution_status": "matched",
            "employee_id": 7,
            "net_cost": 120.0,
            "source_summary_row_hash": "summary-owner-normalized",
        }
    finally:
        engine.dispose()


def test_run_refresh_aws_summary_with_tcms_preserves_author_and_allocates_shared() -> None:
    engine = _sqlite_engine()
    source = CostAttributionSource(vendor="aws", account_id="946646677266")
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    CREATE TABLE cost_bq_export_summary_daily (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      usage_date TEXT NOT NULL,
                      vendor TEXT NOT NULL,
                      account_id TEXT NOT NULL,
                      service_name TEXT,
                      sku_name TEXT,
                      usage_type TEXT,
                      cost_driver_key TEXT,
                      region TEXT,
                      org TEXT,
                      repo TEXT,
                      target_branch TEXT,
                      resource_name TEXT,
                      vendor_tags_json TEXT,
                      source_schema_version TEXT,
                      source_allocation_scope TEXT NOT NULL DEFAULT 'direct',
                      namespace TEXT,
                      workload_name TEXT,
                      workload_type TEXT,
                      author TEXT,
                      owner TEXT,
                      service TEXT,
                      project TEXT,
                      service_exec_id TEXT,
                      source_row_hash TEXT,
                      list_cost REAL,
                      effective_cost REAL,
                      credit_amount REAL,
                      net_cost REAL,
                      currency TEXT NOT NULL DEFAULT 'USD'
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE cost_attribution_daily (
                      usage_date TEXT NOT NULL,
                      vendor TEXT NOT NULL,
                      account_id TEXT NOT NULL,
                      service_name TEXT,
                      sku_name TEXT,
                      usage_type TEXT,
                      cost_driver_key TEXT,
                      region TEXT,
                      org TEXT,
                      repo TEXT,
                      target_branch TEXT,
                      resource_name TEXT,
                      vendor_tags_json TEXT,
                      source_allocation_scope TEXT NOT NULL DEFAULT 'direct',
                      namespace TEXT,
                      workload_name TEXT,
                      workload_type TEXT,
                      author TEXT,
                      owner TEXT,
                      service TEXT,
                      project TEXT,
                      service_exec_id TEXT,
                      attribution_key TEXT,
                      attribution_source TEXT,
                      attribution_status TEXT,
                      allocate_method TEXT,
                      employee_id INTEGER,
                      group_id INTEGER,
                      manager_id INTEGER,
                      usage_seconds REAL,
                      list_cost REAL,
                      effective_cost REAL,
                      credit_amount REAL,
                      net_cost REAL,
                      currency TEXT NOT NULL DEFAULT 'USD',
                      source_rows INTEGER,
                      dimension_hash TEXT,
                      source_summary_row_hash TEXT
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE roster_employees (
                      id INTEGER PRIMARY KEY,
                      email TEXT,
                      github_id TEXT,
                      en_name TEXT,
                      group_id INTEGER,
                      manager_id INTEGER
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE roster_groups (
                      id INTEGER PRIMARY KEY,
                      is_active INTEGER,
                      manager_id INTEGER
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE resource_allocation (
                      id INTEGER PRIMARY KEY,
                      vendor TEXT NOT NULL,
                      account_id TEXT,
                      vendor_tags_json TEXT NOT NULL,
                      icost_owner_email TEXT,
                      icost_service TEXT,
                      icost_project TEXT,
                      icost_service_exec_id TEXT,
                      valid_from TEXT,
                      valid_to TEXT
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO roster_employees (
                      id, email, github_id, en_name, group_id, manager_id
                    ) VALUES
                      (1, 'alice@pingcap.com', 'alice', 'Alice', 10, 100),
                      (2, 'bob@pingcap.com', 'bob', 'Bob', 20, 200),
                      (3, 'carol@pingcap.com', 'carol', 'Carol', 30, 300),
                      (4, 'dave@pingcap.com', 'dave', 'Dave', 40, 400)
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO roster_groups (id, is_active, manager_id)
                    VALUES (10, 1, 100), (20, 1, 200), (30, 1, 300), (40, 1, 400)
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO resource_allocation (
                      id, vendor, account_id, vendor_tags_json, icost_owner_email,
                      icost_service, icost_project, icost_service_exec_id, valid_from, valid_to
                    ) VALUES
                      (
                        1, 'aws', '946646677266',
                        '{"cluster":"cluster-1","shared_pool":"pool-1"}', 'bob@pingcap.com',
                        'TestInfra', 'project-x', 'exec-1', NULL, NULL
                      ),
                      (
                        2, 'aws', '946646677266',
                        '{"cluster":"cluster-2","shared_pool":"pool-1"}', 'carol@pingcap.com',
                        'TestInfra', 'project-y', 'exec-2', NULL, NULL
                      ),
                      (
                        4, 'aws', '946646677266',
                        '{"cluster":"cluster-source-label"}', 'bob@pingcap.com',
                        'TestInfra', 'project-x', 'exec-1', NULL, NULL
                      ),
                      (
                        5, 'aws', '946646677266',
                        '{"tenant":"tenant-0858"}', 'dave@pingcap.com',
                        'TestInfra', 'project-tenant', 'exec-tenant', NULL, NULL
                      ),
                      (
                        6, 'aws', '946646677266',
                        '{"tenant":"tenant-0858","shared-pool":"pool-tenant"}',
                        'carol@pingcap.com', 'TestInfra', 'project-tenant-pool',
                        'exec-tenant-pool', NULL, NULL
                      ),
                      (
                        7, 'aws', NULL, '{"cluster":"cluster-tenant"}',
                        'bob@pingcap.com', 'ClusterService', '   ',
                        'exec-global-cluster', NULL, NULL
                      )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO cost_bq_export_summary_daily (
                      usage_date, vendor, account_id, service_name, sku_name, region, org, repo,
                      usage_type, cost_driver_key, target_branch, vendor_tags_json, author,
                      source_schema_version, owner, service, project, service_exec_id, list_cost,
                      effective_cost, credit_amount, net_cost
                    ) VALUES
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'BoxUsage', 'us-east-1', 'pingcap', 'tidb',
                        'USE1-BoxUsage:m6i.large', 'compute', 'master', NULL,
                        'alice', NULL, NULL, NULL, NULL, NULL, 10, 10, 0, 10
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'ClusterUsage', 'us-east-1', NULL, NULL,
                        'USE1-BoxUsage:m6i.large', 'compute', NULL,
                        '{"cluster":"cluster-1","shared_pool":"pool-1"}',
                        NULL, NULL, NULL, NULL, NULL, NULL, 20, 20, 0, 20
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'AuthClusterUsage', 'us-east-1', NULL, NULL,
                        'USE1-BoxUsage:m6i.large', 'compute', NULL,
                        '{"cluster":"cluster-1","shared_pool":"pool-1"}',
                        'alice', NULL, NULL, NULL, NULL, NULL, 7, 7, 0, 7
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'FakeAuthorClusterUsage', 'us-east-1', NULL, NULL,
                        'USE1-BoxUsage:m6i.large', 'compute', NULL,
                        '{"cluster":"cluster-no-allocation","shared_pool":"pool-1"}',
                        'alice', NULL, NULL, NULL, NULL, NULL, 11, 11, 0, 11
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'ClusterUsage', 'us-east-1', NULL, NULL,
                        'USE1-BoxUsage:m6i.large', 'compute', NULL,
                        '{"cluster":"cluster-2","shared_pool":"pool-1"}',
                        NULL, NULL, NULL, NULL, NULL, NULL, 30, 30, 0, 30
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'SharedUsage', 'us-east-1', NULL, NULL,
                        'USE1-DataTransfer-Out-Bytes', 'data_transfer', NULL,
                        '{"shared_pool":"pool-1"}',
                        NULL, NULL, NULL, NULL, NULL, NULL, 5, 5, 0, 5
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'SplitLabelUsage', 'us-east-1', NULL, NULL,
                        'USE1-BoxUsage:m6i.large', 'compute', NULL,
                        '{"cluster":"cluster-source-label"}',
                        NULL, 'aws_split_cost_v1', 'dave@pingcap.com', 'direct-service',
                        'direct-project', 'direct-exec', 13, 13, 0, 13
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'LegacyLabelUsage', 'us-east-1', NULL, NULL,
                        'USE1-BoxUsage:m6i.large', 'compute', NULL,
                        '{"cluster":"cluster-source-label"}',
                        NULL, NULL, 'dave@pingcap.com', 'direct-service',
                        'direct-project', 'direct-exec', 17, 17, 0, 17
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'TenantUsage', 'us-east-1', 'tenant-0858', NULL,
                        'USE1-BoxUsage:m6i.large', 'compute', NULL, NULL,
                        'alice', NULL, NULL, NULL, NULL, NULL, 19, 19, 0, 19
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'TenantPoolUsage', 'us-east-1', 'tenant-0858', NULL,
                        'USE1-BoxUsage:m6i.large', 'compute', NULL,
                        '{"shared_pool":"pool-tenant"}', 'alice', NULL, NULL, NULL, NULL, NULL,
                        23, 23, 0, 23
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'MissingTenantPoolUsage', 'us-east-1', NULL, NULL,
                        'USE1-BoxUsage:m6i.large', 'compute', NULL,
                        '{"shared_pool":"pool-tenant"}', 'alice', NULL, NULL, NULL, NULL, NULL,
                        29, 29, 0, 29
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'TenantClusterUsage', 'us-east-1', 'tenant-0858', NULL,
                        'USE1-BoxUsage:m6i.large', 'compute', NULL,
                        '{"cluster":"cluster-tenant"}', 'alice', NULL, NULL, NULL, NULL, NULL,
                        31, 31, 0, 31
                      )
                    """
                )
            )
            connection.execute(
                text("UPDATE cost_bq_export_summary_daily SET source_row_hash = 'summary-' || id")
            )
            connection.execute(
                text(
                    """
                    INSERT INTO cost_bq_export_summary_daily (
                      usage_date, vendor, account_id, service_name, sku_name, region,
                      usage_type, cost_driver_key, source_row_hash, list_cost,
                      effective_cost, credit_amount, net_cost
                    ) VALUES
                      ('2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                       'CollisionUsage', 'us-east-1', 'USE1-BoxUsage:m6i.large', 'compute',
                       'summary-collision-a', 2, 2, 0, 2),
                      ('2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                       'CollisionUsage', 'us-east-1', 'USE1-BoxUsage:m6i.large', 'compute',
                       'summary-collision-b', 3, 3, 0, 3)
                    """
                )
            )

        summary = run_refresh_cost_attribution_from_summary(
            engine,
            source=source,
            start_date=date(2026, 7, 14),
            end_date=date(2026, 7, 14),
            tcms_allocation_table="resource_allocation",
        )

        assert summary.rows_inserted == 14
        with engine.begin() as connection:
            rows = connection.execute(
                text(
                    """
                    SELECT
                      sku_name,
                      region,
                      usage_type,
                      cost_driver_key,
                      author,
                      owner,
                      service,
                      project,
                      service_exec_id,
                      attribution_source,
                      attribution_status,
                      allocate_method,
                      employee_id,
                      source_summary_row_hash,
                      dimension_hash,
                      ROUND(net_cost, 2) AS net_cost
                    FROM cost_attribution_daily
                    ORDER BY COALESCE(allocate_method, ''), sku_name, project
                    """
                )
            ).mappings().all()
            total_net_cost = connection.execute(
                text("SELECT ROUND(SUM(net_cost), 2) FROM cost_attribution_daily")
            ).scalar_one()

        def find_row(*, sku_name, project=None, author=None, allocate_method=None):
            for row in rows:
                if (
                    row["sku_name"] == sku_name
                    and row["project"] == project
                    and row["author"] == author
                    and row["allocate_method"] == allocate_method
                ):
                    return row
            raise AssertionError(f"row not found: {sku_name=} {project=} {author=}")

        author_row = find_row(sku_name="BoxUsage", author="alice")
        cluster_x_row = find_row(
            sku_name="ClusterUsage", project="project-x", allocate_method="logical"
        )
        authored_cluster_row = find_row(
            sku_name="AuthClusterUsage",
            project="project-x",
            author="alice",
            allocate_method="logical",
        )
        cluster_y_row = find_row(
            sku_name="ClusterUsage", project="project-y", allocate_method="logical"
        )
        shared_row = find_row(sku_name="SharedUsage")
        split_label_row = find_row(
            sku_name="SplitLabelUsage", project="direct-project", allocate_method="direct_label"
        )
        legacy_label_row = find_row(
            sku_name="LegacyLabelUsage", project="project-x", allocate_method="logical"
        )

        fake_author_row = find_row(sku_name="FakeAuthorClusterUsage", author="alice")
        tenant_row = find_row(
            sku_name="TenantUsage", project="project-tenant", author="alice", allocate_method="vendor_tag"
        )
        tenant_pool_row = find_row(
            sku_name="TenantPoolUsage",
            project="project-tenant-pool",
            author="alice",
            allocate_method="vendor_tag",
        )
        missing_tenant_pool_row = find_row(sku_name="MissingTenantPoolUsage", author="alice")
        tenant_cluster_row = find_row(
            sku_name="TenantClusterUsage",
            project="project-tenant",
            author="alice",
            allocate_method="logical",
        )

        assert total_net_cost == 220.0
        assert {row["region"] for row in rows} == {"us-east-1"}
        collision_rows = [row for row in rows if row["sku_name"] == "CollisionUsage"]
        assert {row["source_summary_row_hash"] for row in collision_rows} == {
            "summary-collision-a",
            "summary-collision-b",
        }
        assert len({row["dimension_hash"] for row in collision_rows}) == 2
        assert cluster_x_row["usage_type"] == "USE1-BoxUsage:m6i.large"
        assert cluster_x_row["cost_driver_key"] == "compute"
        assert shared_row["usage_type"] == "USE1-DataTransfer-Out-Bytes"
        assert shared_row["cost_driver_key"] == "data_transfer"
        assert author_row["owner"] is None
        assert author_row["attribution_source"] == "missing_author"
        assert author_row["attribution_status"] == "unattributed"
        assert author_row["employee_id"] is None
        assert fake_author_row["owner"] is None
        assert fake_author_row["attribution_source"] == "missing_label_allocation"
        assert fake_author_row["attribution_status"] == "unattributed"
        assert fake_author_row["employee_id"] is None
        assert tenant_row["owner"] == "dave@pingcap.com"
        assert tenant_row["attribution_source"] == "owner_email"
        assert tenant_row["attribution_status"] == "matched"
        assert tenant_row["employee_id"] == 4
        assert tenant_pool_row["owner"] == "carol@pingcap.com"
        assert tenant_pool_row["attribution_source"] == "owner_email"
        assert tenant_pool_row["attribution_status"] == "matched"
        assert tenant_pool_row["employee_id"] == 3
        assert missing_tenant_pool_row["owner"] is None
        assert missing_tenant_pool_row["attribution_source"] == "missing_author"
        assert missing_tenant_pool_row["attribution_status"] == "unattributed"
        assert missing_tenant_pool_row["employee_id"] is None
        assert tenant_cluster_row["owner"] == "bob@pingcap.com"
        assert tenant_cluster_row["service"] == "ClusterService"
        assert tenant_cluster_row["service_exec_id"] == "exec-global-cluster"
        assert tenant_cluster_row["attribution_source"] == "owner_email"
        assert tenant_cluster_row["attribution_status"] == "matched"
        assert tenant_cluster_row["employee_id"] == 2
        assert cluster_x_row["owner"] == "bob@pingcap.com"
        assert split_label_row["owner"] == "dave@pingcap.com"
        assert split_label_row["service"] == "direct-service"
        assert split_label_row["attribution_source"] == "source_label"
        assert split_label_row["employee_id"] == 4
        assert legacy_label_row["owner"] == "bob@pingcap.com"
        assert legacy_label_row["service"] == "TestInfra"
        assert legacy_label_row["attribution_source"] == "owner_email"
        assert cluster_x_row["service"] == "TestInfra"
        assert cluster_x_row["attribution_source"] == "owner_email"
        assert cluster_x_row["attribution_status"] == "matched"
        assert cluster_x_row["employee_id"] == 2
        assert authored_cluster_row["owner"] == "bob@pingcap.com"
        assert authored_cluster_row["attribution_source"] == "owner_email"
        assert authored_cluster_row["attribution_status"] == "matched"
        assert authored_cluster_row["employee_id"] == 2
        assert authored_cluster_row["net_cost"] == 7.0
        assert cluster_y_row["owner"] == "carol@pingcap.com"
        assert cluster_y_row["service"] == "TestInfra"
        assert cluster_y_row["attribution_source"] == "owner_email"
        assert cluster_y_row["attribution_status"] == "matched"
        assert cluster_y_row["employee_id"] == 3
        assert shared_row["service"] is None
        assert shared_row["attribution_source"] == "missing_author"
        assert shared_row["attribution_status"] == "unattributed"
        assert shared_row["net_cost"] == 5.0

        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO resource_allocation (
                      id, vendor, account_id, vendor_tags_json, icost_owner_email,
                      icost_service, icost_project, icost_service_exec_id, valid_from, valid_to
                    ) VALUES (
                      3, 'aws', '946646677266', :vendor_tags_json,
                      'dave@pingcap.com', 'TestInfra', 'project-pool', 'exec-pool',
                      NULL, NULL
                    )
                    """
                ),
                {"vendor_tags_json": '{"cluster":null,"shared_pool":"pool-1"}'},
            )

        subset_summary = run_refresh_cost_attribution_from_summary(
            engine,
            source=source,
            start_date=date(2026, 7, 14),
            end_date=date(2026, 7, 14),
            tcms_allocation_table="resource_allocation",
        )

        assert subset_summary.rows_inserted == 14
        with engine.begin() as connection:
            subset_rows = connection.execute(
                text(
                    """
                    SELECT
                      sku_name,
                      owner,
                      project,
                      attribution_source,
                      attribution_status,
                      allocate_method,
                      employee_id,
                      ROUND(net_cost, 2) AS net_cost
                    FROM cost_attribution_daily
                    ORDER BY COALESCE(allocate_method, ''), sku_name, project
                    """
                )
            ).mappings().all()
            subset_total_net_cost = connection.execute(
                text("SELECT ROUND(SUM(net_cost), 2) FROM cost_attribution_daily")
            ).scalar_one()

        assert subset_total_net_cost == 220.0
        subset_authored_cluster = next(
            row
            for row in subset_rows
            if row["sku_name"] == "AuthClusterUsage" and row["project"] == "project-x"
        )
        subset_cluster_x = next(
            row
            for row in subset_rows
            if row["sku_name"] == "ClusterUsage" and row["project"] == "project-x"
        )
        subset_cluster_y = next(
            row
            for row in subset_rows
            if row["sku_name"] == "ClusterUsage" and row["project"] == "project-y"
        )
        subset_shared = next(row for row in subset_rows if row["sku_name"] == "SharedUsage")
        subset_fake_author = next(
            row for row in subset_rows if row["sku_name"] == "FakeAuthorClusterUsage"
        )

        assert subset_authored_cluster["net_cost"] == 7.0
        assert subset_cluster_x["net_cost"] == 20.0
        assert subset_cluster_y["net_cost"] == 30.0
        assert subset_fake_author["owner"] == "dave@pingcap.com"
        assert subset_fake_author["attribution_source"] == "owner_email"
        assert subset_fake_author["attribution_status"] == "matched"
        assert subset_shared["owner"] == "dave@pingcap.com"
        assert subset_shared["project"] == "project-pool"
        assert subset_shared["attribution_source"] == "owner_email"
        assert subset_shared["attribution_status"] == "matched"
        assert subset_shared["allocate_method"] == "vendor_tag"
        assert subset_shared["employee_id"] == 4
        assert subset_shared["net_cost"] == 5.0

        with engine.begin() as connection:
            connection.execute(text("DELETE FROM resource_allocation"))
            connection.execute(
                text(
                    """
                    INSERT INTO resource_allocation (
                      id, vendor, account_id, vendor_tags_json, icost_owner_email,
                      icost_service, icost_project, icost_service_exec_id, valid_from, valid_to
                    ) VALUES (
                      4, 'aws', '946646677266',
                      '{"cluster":"cluster-1","shared_pool":"pool-1"}',
                      'bob@pingcap.com', 'TestInfra', 'expired-project', 'expired-exec',
                      NULL, '2026-06-30'
                    )
                    """
                )
            )

        expired_tcms_summary = run_refresh_cost_attribution_from_summary(
            engine,
            source=source,
            start_date=date(2026, 7, 14),
            end_date=date(2026, 7, 14),
            tcms_allocation_table="resource_allocation",
        )

        assert expired_tcms_summary.rows_inserted == 14
        with engine.begin() as connection:
            fallback_rows = connection.execute(
                text(
                    """
                    SELECT
                      sku_name,
                      attribution_source,
                      attribution_status,
                      allocate_method,
                      service,
                      project,
                      ROUND(SUM(net_cost), 2) AS net_cost
                    FROM cost_attribution_daily
                    GROUP BY
                      sku_name,
                      attribution_source,
                      attribution_status,
                      allocate_method,
                      service,
                      project
                    ORDER BY sku_name
                    """
                )
            ).mappings().all()
            fallback_total_net_cost = connection.execute(
                text("SELECT ROUND(SUM(net_cost), 2) FROM cost_attribution_daily")
            ).scalar_one()

        assert fallback_total_net_cost == 220.0
        fallback_auth = next(row for row in fallback_rows if row["sku_name"] == "BoxUsage")
        fallback_auth_cluster = next(
            row for row in fallback_rows if row["sku_name"] == "AuthClusterUsage"
        )
        fallback_cluster = next(row for row in fallback_rows if row["sku_name"] == "ClusterUsage")
        fallback_shared = next(row for row in fallback_rows if row["sku_name"] == "SharedUsage")

        assert fallback_auth["attribution_status"] == "matched"
        assert fallback_auth_cluster["attribution_status"] == "matched"
        assert fallback_cluster["attribution_source"] == "missing_label_allocation"
        assert fallback_cluster["attribution_status"] == "unattributed"
        assert fallback_cluster["service"] is None
        assert fallback_cluster["project"] is None
        assert fallback_cluster["net_cost"] == 50.0
        assert fallback_shared["attribution_source"] == "missing_author"
        assert fallback_shared["attribution_status"] == "unattributed"
        assert fallback_shared["allocate_method"] is None
        assert fallback_shared["net_cost"] == 5.0
    finally:
        engine.dispose()


def test_run_refresh_aws_summary_with_tcms_keeps_non_roster_owner_email() -> None:
    engine = _sqlite_engine()
    source = CostAttributionSource(vendor="aws", account_id="946646677266")
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    CREATE TABLE cost_bq_export_summary_daily (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      usage_date TEXT NOT NULL,
                      vendor TEXT NOT NULL,
                      account_id TEXT NOT NULL,
                      service_name TEXT,
                      sku_name TEXT,
                      usage_type TEXT,
                      cost_driver_key TEXT,
                      region TEXT,
                      org TEXT,
                      repo TEXT,
                      target_branch TEXT,
                      resource_name TEXT,
                      vendor_tags_json TEXT,
                      source_schema_version TEXT,
                      source_allocation_scope TEXT NOT NULL DEFAULT 'direct',
                      namespace TEXT,
                      workload_name TEXT,
                      workload_type TEXT,
                      author TEXT,
                      owner TEXT,
                      service TEXT,
                      project TEXT,
                      service_exec_id TEXT,
                      source_row_hash TEXT,
                      list_cost REAL,
                      effective_cost REAL,
                      credit_amount REAL,
                      net_cost REAL,
                      currency TEXT NOT NULL DEFAULT 'USD'
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE cost_attribution_daily (
                      usage_date TEXT NOT NULL,
                      vendor TEXT NOT NULL,
                      account_id TEXT NOT NULL,
                      service_name TEXT,
                      sku_name TEXT,
                      usage_type TEXT,
                      cost_driver_key TEXT,
                      region TEXT,
                      org TEXT,
                      repo TEXT,
                      target_branch TEXT,
                      resource_name TEXT,
                      vendor_tags_json TEXT,
                      source_allocation_scope TEXT NOT NULL DEFAULT 'direct',
                      namespace TEXT,
                      workload_name TEXT,
                      workload_type TEXT,
                      author TEXT,
                      owner TEXT,
                      service TEXT,
                      project TEXT,
                      service_exec_id TEXT,
                      attribution_key TEXT,
                      attribution_source TEXT,
                      attribution_status TEXT,
                      allocate_method TEXT,
                      employee_id INTEGER,
                      group_id INTEGER,
                      manager_id INTEGER,
                      usage_seconds REAL,
                      list_cost REAL,
                      effective_cost REAL,
                      credit_amount REAL,
                      net_cost REAL,
                      currency TEXT NOT NULL DEFAULT 'USD',
                      source_rows INTEGER,
                      dimension_hash TEXT,
                      source_summary_row_hash TEXT
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE roster_employees (
                      id INTEGER PRIMARY KEY,
                      email TEXT,
                      github_id TEXT,
                      en_name TEXT,
                      group_id INTEGER,
                      manager_id INTEGER
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE roster_groups (
                      id INTEGER PRIMARY KEY,
                      is_active INTEGER,
                      manager_id INTEGER
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE resource_allocation (
                      id INTEGER PRIMARY KEY,
                      vendor TEXT NOT NULL,
                      account_id TEXT,
                      vendor_tags_json TEXT NOT NULL,
                      icost_owner_email TEXT,
                      icost_service TEXT,
                      icost_project TEXT,
                      icost_service_exec_id TEXT,
                      valid_from TEXT,
                      valid_to TEXT
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO roster_employees (
                      id, email, github_id, en_name, group_id, manager_id
                    ) VALUES
                      (2, 'bob@pingcap.com', 'bob', 'Bob', 20, 200),
                      (3, 'tiworkload@pingcap.com', 'tiworkload', 'TiWorkload', 30, 300)
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO roster_groups (id, is_active, manager_id)
                    VALUES (20, 1, 200), (30, 1, 300)
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO resource_allocation (
                      id, vendor, account_id, vendor_tags_json, icost_owner_email,
                      icost_service, icost_project, icost_service_exec_id, valid_from, valid_to
                    ) VALUES
                      (
                        1, 'aws', '946646677266',
                        '{"cluster":"cluster-external"}', 'external@vendor.com',
                        'TestInfra', 'project-external', 'exec-external', NULL, NULL
                      ),
                      (
                        2, 'aws', '946646677266',
                        '{"cluster":"cluster-internal"}', 'bob@pingcap.com',
                        'TestInfra', 'project-internal', 'exec-internal', NULL, NULL
                      ),
                      (
                        3, 'aws', '946646677266',
                        '{"usedby":"test-infra"}', 'bob@pingcap.com',
                        'TestInfra', 'project-usedby', 'exec-usedby', NULL, NULL
                      ),
                      (
                        4, 'azure', 'subscription-1',
                        '{"usedby":"test-infra"}', 'bob@pingcap.com',
                        'TestInfra', 'project-azure', 'exec-azure', NULL, NULL
                      )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO cost_bq_export_summary_daily (
                      usage_date, vendor, account_id, service_name, sku_name, region, org, repo,
                      target_branch, resource_name, vendor_tags_json, author, source_schema_version, owner, list_cost,
                      effective_cost, credit_amount, net_cost
                    ) VALUES
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'ExternalOwnerUsage', 'us-east-1', NULL, NULL, NULL, NULL,
                        '{"cluster":"cluster-external"}',
                        NULL, NULL, NULL, 10, 10, 0, 10
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'InternalOwnerUsage', 'us-east-1', NULL, NULL, NULL, NULL,
                        '{"cluster":"cluster-internal"}',
                        NULL, NULL, NULL, 20, 20, 0, 20
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'EncodedOwnerUsage', 'us-east-1', NULL, NULL, NULL, NULL,
                        NULL,
                        NULL, 'aws_split_cost_v1', 'tiworkload_at_pingcap.com',
                        30, 30, 0, 30
                      ),
                      (
                        '2026-07-14', 'aws', '946646677266', 'AmazonEC2',
                        'LegacyUsedbyUsage', 'us-east-1', NULL, NULL, NULL, NULL,
                        NULL,
                        'test-infra', NULL, NULL,
                        40, 40, 0, 40
                      ),
                      (
                        '2026-07-14', 'azure', 'subscription-1', 'Microsoft.Compute',
                        'Virtual Machine', 'westus2', NULL, NULL, NULL,
                        '/subscriptions/subscription-1/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm-1',
                        '{"usedby":"test-infra"}',
                        NULL, NULL, NULL,
                        50, 50, 0, 50
                      )
                    """
                )
            )

        summary = run_refresh_cost_attribution_from_summary(
            engine,
            source=source,
            start_date=date(2026, 7, 14),
            end_date=date(2026, 7, 14),
            tcms_allocation_table="resource_allocation",
        )

        assert summary.rows_inserted == 4
        with engine.begin() as connection:
            rows = connection.execute(
                text(
                    """
                    SELECT
                      sku_name,
                      owner,
                      service,
                      project,
                      allocate_method,
                      attribution_key,
                      attribution_source,
                      attribution_status,
                      employee_id,
                      group_id,
                      manager_id
                    FROM cost_attribution_daily
                    ORDER BY sku_name
                    """
                )
            ).mappings().all()

        external_row = next(
            row for row in rows if row["sku_name"] == "ExternalOwnerUsage"
        )
        internal_row = next(
            row for row in rows if row["sku_name"] == "InternalOwnerUsage"
        )
        encoded_row = next(
            row for row in rows if row["sku_name"] == "EncodedOwnerUsage"
        )
        usedby_row = next(
            row for row in rows if row["sku_name"] == "LegacyUsedbyUsage"
        )

        assert usedby_row["owner"] == "bob@pingcap.com"
        assert usedby_row["service"] == "TestInfra"
        assert usedby_row["project"] == "project-usedby"
        assert usedby_row["allocate_method"] == "vendor_tag"
        assert usedby_row["attribution_source"] == "owner_email"
        assert usedby_row["attribution_status"] == "matched"
        assert external_row["owner"] == "external@vendor.com"
        assert external_row["attribution_key"] == "owner_email:external@vendor.com"
        assert external_row["attribution_source"] == "owner_email"
        assert external_row["attribution_status"] == "unmatched"
        assert external_row["employee_id"] is None
        assert external_row["group_id"] is None
        assert external_row["manager_id"] is None
        assert internal_row["owner"] == "bob@pingcap.com"
        assert internal_row["attribution_key"] == "employee:2"
        assert internal_row["attribution_source"] == "owner_email"
        assert internal_row["attribution_status"] == "matched"
        assert internal_row["employee_id"] == 2
        assert internal_row["group_id"] == 20
        assert internal_row["manager_id"] == 200
        assert encoded_row["owner"] == "tiworkload@pingcap.com"
        assert encoded_row["attribution_key"] == "employee:3"
        assert encoded_row["attribution_source"] == "source_label"
        assert encoded_row["attribution_status"] == "matched"
        assert encoded_row["employee_id"] == 3

        azure_summary = run_refresh_cost_attribution_from_summary(
            engine,
            source=CostAttributionSource(vendor="azure", account_id="subscription-1"),
            start_date=date(2026, 7, 14),
            end_date=date(2026, 7, 14),
            tcms_allocation_table="resource_allocation",
        )
        assert azure_summary.rows_inserted == 1
        with engine.begin() as connection:
            azure_row = connection.execute(
                text(
                    """
                    SELECT resource_name, owner, service, project, allocate_method,
                           attribution_source, attribution_status
                    FROM cost_attribution_daily
                    WHERE vendor = 'azure'
                    """
                )
            ).mappings().one()
        assert dict(azure_row) == {
            "resource_name": (
                "/subscriptions/subscription-1/resourceGroups/rg/"
                "providers/Microsoft.Compute/virtualMachines/vm-1"
            ),
            "owner": "bob@pingcap.com",
            "service": "TestInfra",
            "project": "project-azure",
            "allocate_method": "vendor_tag",
            "attribution_source": "owner_email",
            "attribution_status": "matched",
        }
    finally:
        engine.dispose()


def test_summary_insert_sql_uses_summary_source_and_nullable_resource_columns() -> None:
    sql = str(_INSERT_ATTRIBUTION_DAILY_FROM_SUMMARY)

    assert "FROM cost_bq_export_summary_daily summary" in sql
    assert "summary.service_name" in sql
    assert "summary.sku_name" in sql
    assert "summary.usage_type" in sql
    assert "summary.cost_driver_key" in sql
    assert "summary.resource_name" in sql
    assert "NULL AS usage_seconds" in sql
    assert "summary.vendor_tags_json" in sql
    assert "COALESCE(summary.source_allocation_scope, 'direct')" in sql
    assert "summary.namespace" in sql
    assert "summary.workload_name" in sql
    assert "summary.workload_type" in sql
    assert "target_branch" in sql
    assert "LEFT JOIN roster_employees github_employee" in sql
    assert "LEFT JOIN roster_employees override_employee" in sql
    assert "override_employee.is_active" not in sql
    assert "github_employee.is_active" not in sql
    assert "email_employee.is_active" not in sql
    assert "normalized_employee.is_active" not in sql
    summary_identity = (
        "COALESCE(NULLIF(TRIM(summary.author), ''), "
        "NULLIF(TRIM(pvc_mapping.author), ''), NULLIF(TRIM(summary.owner), ''))"
    )
    assert f"LOWER(github_employee.github_id) = LOWER({summary_identity})" in sql
    assert f"AND {normalized_identity_sql(summary_identity)} <> ''" in sql
    assert "FROM roster_employees\n    UNION ALL" in sql
    assert "HAVING COUNT(DISTINCT candidates.employee_id) = 1" in sql
    assert "owner_github" in sql
    assert "FROM cost_kubernetes_pvc_pod_mapping" in sql
    assert "HAVING COUNT(DISTINCT pod_uid) = 1" in sql
    assert "pvc_pod_github" in sql
    assert "author_override" in sql
    assert "author_normalized" in sql
    assert "SHA2(" in sql
    assert "{normalized_" not in sql


def test_tcms_table_identifier_is_quoted_and_validated() -> None:
    assert _quote_table_identifier("tcms_cost.resource_allocation") == (
        "`tcms_cost`.`resource_allocation`"
    )

    with pytest.raises(ValueError, match="Invalid tcms allocation table identifier"):
        _quote_table_identifier("tcms-cost.resource_allocation")


def test_aws_summary_insert_statement_keeps_tcms_matching_without_pool_weighting() -> None:
    statements = _summary_insert_statements(
        source=CostAttributionSource(vendor="aws", account_id="946646677266"),
        tcms_allocation_table="tcms_cost.resource_allocation",
    )

    assert len(statements) == 1
    logical_sql = str(statements[0])

    assert "`tcms_cost`.`resource_allocation` allocation_raw" in logical_sql
    assert "summary.vendor_tags_json" in logical_sql
    assert "JSON_SET(COALESCE(summary.vendor_tags_json, JSON_OBJECT()), '$.usedby'" in logical_sql
    assert "match_tags_json" in logical_sql
    assert "JSON_REMOVE" in logical_sql
    assert "missing_label_allocation" in logical_sql
    assert "allocation_raw.icost_owner_email AS owner_email" in logical_sql
    assert "allocation_raw.icost_service_exec_id AS service_exec_id" in logical_sql
    assert "allocate_method" in logical_sql
    assert "REPLACE(summary.owner, '_at_', '@')" in logical_sql
    assert "summary.owner IS NOT NULL THEN 'direct_label'" in logical_sql
    assert "vendor_tag" in logical_sql
    assert "source_allocation_scope" in logical_sql
    assert "workload_name" in logical_sql
    assert "workload_type" in logical_sql
    assert "summary.owner IS NOT NULL THEN 'source_label'" in logical_sql
    assert "shared_weighted" not in logical_sql
    assert "label_shared" not in logical_sql


def test_azure_summary_insert_uses_tcms_matching() -> None:
    statements = _summary_insert_statements(
        source=CostAttributionSource(vendor="azure", account_id="subscription-1"),
        tcms_allocation_table="tcms_cost.resource_allocation",
    )

    assert len(statements) == 1
    logical_sql = str(statements[0])
    assert "`tcms_cost`.`resource_allocation` allocation_raw" in logical_sql
    assert "attributed.resource_name" in logical_sql
    assert "COALESCE(attributed.resource_name, '')" in logical_sql


def test_gcp_summary_insert_uses_existing_statement() -> None:
    statements = _summary_insert_statements(
        source=CostAttributionSource(vendor="gcp", account_id="pingcap-testing-account"),
        tcms_allocation_table="tcms_cost.resource_allocation",
    )

    assert statements == (_INSERT_ATTRIBUTION_DAILY_FROM_SUMMARY,)


@pytest.mark.parametrize(
    ("source", "tcms_allocation_table", "expected_on_clause_count"),
    (
        (SOURCE, None, 7),
        (CostAttributionSource(vendor="aws", account_id="946646677266"), "tcms_cost.resource_allocation", 11),
        (CostAttributionSource(vendor="azure", account_id="subscription-1"), "tcms_cost.resource_allocation", 11),
    ),
    ids=("standard", "aws-tcms", "azure-tcms"),
)
def test_summary_insert_variants_do_not_use_tidb_unsupported_on_subqueries(
    source: CostAttributionSource,
    tcms_allocation_table: str | None,
    expected_on_clause_count: int,
) -> None:
    statements = _summary_insert_statements(
        source=source,
        tcms_allocation_table=tcms_allocation_table,
    )

    assert len(statements) == 1
    for statement in statements:
        on_clauses = _JOIN_ON_CLAUSE.findall(str(statement))
        assert len(on_clauses) == expected_on_clause_count
        for on_clause in on_clauses:
            assert _SUBQUERY_IN_JOIN_ON.search(on_clause) is None, on_clause.strip()


@pytest.fixture
def account_default_connection():
    engine = _sqlite_engine()
    try:
        with engine.begin() as connection:
            connection.execute(text("""
                CREATE TABLE cost_bq_export_summary_daily (
                  id INTEGER PRIMARY KEY, usage_date TEXT, vendor TEXT, account_id TEXT,
                  service_name TEXT, sku_name TEXT, usage_type TEXT, cost_driver_key TEXT,
                  region TEXT, org TEXT, repo TEXT, target_branch TEXT, resource_name TEXT,
                  vendor_tags_json TEXT, source_schema_version TEXT,
                  source_allocation_scope TEXT DEFAULT 'direct', namespace TEXT,
                  workload_name TEXT, workload_type TEXT, author TEXT, owner TEXT,
                  service TEXT, project TEXT, service_exec_id TEXT, source_row_hash TEXT,
                  list_cost REAL, effective_cost REAL, credit_amount REAL, net_cost REAL,
                  currency TEXT DEFAULT 'USD'
                )
            """))
            connection.execute(text("""
                CREATE TABLE resource_allocation (
                  id INTEGER PRIMARY KEY, vendor TEXT, account_id TEXT, vendor_tags_json TEXT,
                  icost_owner_email TEXT, icost_service TEXT, icost_project TEXT,
                  icost_service_exec_id TEXT, valid_from TEXT, valid_to TEXT
                )
            """))
            connection.execute(text("""
                CREATE TABLE roster_employees (
                  id INTEGER PRIMARY KEY, email TEXT, github_id TEXT, en_name TEXT,
                  group_id INTEGER, manager_id INTEGER
                )
            """))
            connection.execute(text("""
                CREATE TABLE roster_groups (
                  id INTEGER PRIMARY KEY, is_active INTEGER, manager_id INTEGER
                )
            """))
            connection.execute(text("""
                INSERT INTO roster_employees (id, email) VALUES (1, 'tcms@pingcap.cn')
            """))
            yield connection
    finally:
        engine.dispose()


def _seed_split_day(connection, duplicate_hash=False):
    day = date(2026, 9, 1)
    params = {"vendor": "aws", "account_id": "account-1", "start_date": day, "end_date": day}
    connection.execute(text("""
        INSERT INTO cost_bq_export_summary_daily (
          id, usage_date, vendor, account_id, source_row_hash, org, owner,
          source_schema_version, list_cost, effective_cost, credit_amount, net_cost
        ) VALUES
          (1, '2026-09-01', 'aws', 'account-1', 'h1', 'tenant-a', NULL,
           'aws_split_cost_v1', 12, 10, -2, 8),
          (2, '2026-09-01', 'aws', 'other', 'h2', 'tenant-a', NULL,
           'aws_split_cost_v1', 12, 10, -2, 8),
          (5, '2026-09-01', 'aws', 'account-1', 'h5', 'tenant-a', 'native@pingcap.com',
           'aws_split_cost_v1', 6, 4, -1, 3),
          (9, '2026-09-01', 'aws', 'account-1', :last_hash, 'tenant-a', NULL,
           'aws_split_cost_v1', 24, 20, -4, 16),
          (10, '2026-09-02', 'aws', 'account-1', 'h10', 'tenant-a', NULL,
           'aws_split_cost_v1', 12, 10, -2, 8)
    """), {"last_hash": "h1" if duplicate_hash else "h9"})
    connection.execute(text("""
        INSERT INTO resource_allocation (
          id, vendor, account_id, vendor_tags_json, icost_owner_email, icost_project
        ) VALUES (1, 'aws', 'account-1', '{}', 'tcms@pingcap.cn', 'tcms-project')
    """))
    source = CostAttributionSource("aws", "account-1", "aws_split_cost_v1")
    statement, = _summary_insert_statements(
        source=source, tcms_allocation_table="resource_allocation",
    )
    _, _, select_body = str(statement).partition("\n        SELECT\n")
    connection.execute(text("CREATE TABLE cost_attribution_daily AS SELECT\n" + select_body), params)
    # Match publication and state effects of a real refresh; serving itself is tested separately.
    connection.execute(text("""CREATE TABLE cost_resource_serving_publication (
        basis_key TEXT, vendor TEXT, account_id TEXT, usage_date TEXT
    )"""))
    connection.execute(text("""INSERT INTO cost_resource_serving_publication
        VALUES ('native', 'aws', 'account-1', '2026-09-01')
    """))
    select_rows = text("SELECT * FROM cost_attribution_daily ORDER BY dimension_hash")
    initial_rows = connection.execute(select_rows).all()
    assert len(initial_rows) == (2 if duplicate_hash else 3)
    connection.commit()
    return initial_rows


def _refresh_split(engine):
    return run_refresh_cost_attribution_from_summary(
        engine, source=CostAttributionSource("aws", "account-1", "aws_split_cost_v1"),
        start_date=date(2026, 9, 1), end_date=date(2026, 9, 1),
        tcms_allocation_table="resource_allocation",
    )


@pytest.mark.parametrize("duplicate_hash,fail_second_batch", [(False, False), (True, False), (False, True)])
def test_split_attribution_batches_preserve_full_rows_and_atomicity(
    account_default_connection, monkeypatch, duplicate_hash, fail_second_batch,
):
    initial_rows = _seed_split_day(account_default_connection, duplicate_hash)
    engine = account_default_connection.engine
    monkeypatch.setattr(refresh_attribution_daily, "_SPLIT_ATTRIBUTION_BATCH_SIZE", 2)
    publication_calls = []
    monkeypatch.setattr(
        refresh_attribution_daily, "run_materialize_resource_serving",
        lambda *args, **kwargs: publication_calls.append(kwargs),
    )
    events = []

    @event.listens_for(engine, "before_cursor_execute")
    def record_batches(_conn, _cursor, sql, parameters, _context, _executemany):
        if "summary.id IN" in sql:
            assert sql.lstrip().startswith("SELECT") and sql.count("summary.id IN") == 3
            events.append("read")
            if fail_second_batch and len(events) == 2:
                raise RuntimeError("second batch failed")
        elif "DELETE FROM cost_attribution_daily" in sql:
            events.append("delete")
        elif sql.lstrip().startswith("INSERT INTO cost_attribution_daily"):
            assert "VALUES" in sql and "SELECT" not in sql
            events.append("insert")

    if fail_second_batch:
        with pytest.raises(RuntimeError, match="second batch failed"):
            _refresh_split(engine)
    else:
        assert _refresh_split(engine).rows_inserted == len(initial_rows)
    assert events == ["read", "read"] + ([] if fail_second_batch else ["delete", "insert"])
    assert len(publication_calls) == (0 if fail_second_batch else 1)
    with engine.connect() as readback:
        assert readback.execute(text("SELECT * FROM cost_attribution_daily ORDER BY dimension_hash")).all() == initial_rows
        publication_rows = readback.execute(text(
            "SELECT COUNT(*) FROM cost_resource_serving_publication"
        )).scalar_one()
    assert publication_rows == int(fail_second_batch)


def _split_state(engine):
    with engine.connect() as conn:
        return state_store.get_job_state(conn, source_job_name(SUMMARY_JOB_NAME, vendor="aws", account_id="account-1"))


@pytest.mark.parametrize("persisted,competing", [(False, False), (True, False), (False, True), (True, True)])
def test_split_publish_lost_ack_fences_replay(account_default_connection, monkeypatch, persisted, competing):
    from test_db_resilience import CommitFaultEngine

    initial = _seed_split_day(account_default_connection)
    engine = account_default_connection.engine
    materialized = []
    monkeypatch.setattr(refresh_attribution_daily, "run_materialize_resource_serving",
                        lambda *args, **kwargs: materialized.append(1))
    # validate, start, capture, calculate, then publish (fault before/after real COMMIT).
    faulty = CommitFaultEngine(engine, ack_at=5 if persisted else None,
                              fail_commit=() if persisted else (5,))
    winner = []

    def retry(_delay):
        if competing:
            with engine.begin() as conn:
                conn.execute(text("UPDATE resource_allocation SET icost_project='new winner'"))
            _refresh_split(engine)
            winner.append(_split_state(engine))

    monkeypatch.setattr(db_retry.time, "sleep", retry)
    if competing:
        with pytest.raises(RuntimeError, match="superseded"):
            _refresh_split(faulty)
        assert _split_state(engine) == winner[0]
    else:
        result = _refresh_split(faulty)
        assert result.rows_deleted == result.rows_inserted == len(initial)
    assert len(materialized) == 1 and _split_state(engine).last_status == "succeeded"
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT * FROM cost_attribution_daily ORDER BY dimension_hash")).all()
        assert conn.execute(text("SELECT COUNT(*) FROM cost_resource_serving_publication")).scalar_one() == 0
    if competing:
        assert len(rows) == len(initial) and {row.project for row in rows} == {"new winner"}
    else:
        assert rows == initial


def test_split_publish_disconnect_between_spool_chunks_rewinds(account_default_connection, monkeypatch):
    from test_db_resilience import disconnect

    initial = _seed_split_day(account_default_connection)
    engine = account_default_connection.engine
    monkeypatch.setattr(refresh_attribution_daily, "_SPLIT_INSERT_BYTES", 512)
    monkeypatch.setattr(refresh_attribution_daily, "run_materialize_resource_serving", lambda *a, **kw: None)
    monkeypatch.setattr(db_retry.time, "sleep", lambda *_: None)
    inserts = []

    @event.listens_for(engine, "before_cursor_execute")
    def disconnect_second_chunk(_conn, _cursor, sql, params, *_):
        if sql.lstrip().startswith("INSERT INTO cost_attribution_daily"):
            inserts.append(params)
            if len(inserts) == 2:
                raise disconnect()

    assert _refresh_split(engine).rows_inserted == len(initial)
    assert len(inserts) == 2 + len(initial) and inserts[:2] == inserts[2:4]
    with engine.connect() as conn:
        assert conn.execute(text("SELECT * FROM cost_attribution_daily ORDER BY dimension_hash")).all() == initial


def test_split_disconnected_read_replays_only_its_verified_segment(account_default_connection, monkeypatch):
    from test_db_resilience import disconnect

    initial = _seed_split_day(account_default_connection)
    engine = account_default_connection.engine
    monkeypatch.setattr(refresh_attribution_daily, "_SPLIT_ATTRIBUTION_BATCH_SIZE", 1)
    monkeypatch.setattr(refresh_attribution_daily, "_SPLIT_BATCHES_PER_SNAPSHOT", 1)
    monkeypatch.setattr(refresh_attribution_daily, "run_materialize_resource_serving", lambda *a, **kw: None)
    monkeypatch.setattr(db_retry.time, "sleep", lambda *_: None)
    reads = []

    @event.listens_for(engine, "before_cursor_execute")
    def record_reads(_conn, _cursor, sql, parameters, *_):
        if "summary.id IN" in sql:
            reads.append(parameters)

    dump = refresh_attribution_daily._dump_spooled_row

    def disconnect_after_partial_stage(spool, row):
        dump(spool, row)
        if "source_rows" in row and len(reads) == 2:
            raise disconnect()

    monkeypatch.setattr(refresh_attribution_daily, "_dump_spooled_row", disconnect_after_partial_stage)
    result = _refresh_split(engine)
    assert len(reads) == 4 and reads[0] != reads[1] == reads[2] != reads[3]
    assert result.rows_inserted == len(initial)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT * FROM cost_attribution_daily ORDER BY dimension_hash")).all() == initial


@pytest.mark.parametrize("failure", ["gc", "disconnect_changed_rule", "disconnect_changed_summary", "late_write", "materialize"])
def test_split_failed_stage_or_publish_preserves_complete_day(
    account_default_connection, monkeypatch, failure,
):
    from test_db_resilience import disconnect

    initial = _seed_split_day(account_default_connection)
    engine = account_default_connection.engine
    with engine.begin() as conn:
        conn.execute(text("UPDATE cost_bq_export_summary_daily SET net_cost=42 WHERE id=5"))
    monkeypatch.setattr(refresh_attribution_daily, "_SPLIT_ATTRIBUTION_BATCH_SIZE", 1)
    monkeypatch.setattr(refresh_attribution_daily, "_SPLIT_BATCHES_PER_SNAPSHOT", 1)
    reads = []

    @event.listens_for(engine, "before_cursor_execute")
    def fail_read(_conn, _cursor, sql, *_):
        if "summary.id IN" in sql:
            reads.append(1)
            if len(reads) == 2 and failure in {"gc", "disconnect_changed_rule", "disconnect_changed_summary"}:
                raise (disconnect(9006, "GC life time is shorter than transaction duration")
                       if failure == "gc" else disconnect())

    def change_rule(_delay):
        with engine.begin() as conn:
            if failure == "disconnect_changed_summary":
                # Same ID/hash and amounts, but the preceding snapshot's attribution is stale.
                conn.execute(text("UPDATE cost_bq_export_summary_daily SET owner='changed@example.org' WHERE id=5"))
            else:
                assert failure == "disconnect_changed_rule"
                conn.execute(text("UPDATE resource_allocation SET icost_owner_email='changed@example.org'"))

    monkeypatch.setattr(db_retry.time, "sleep", change_rule)

    def abort(*args, **kwargs):
        raise RuntimeError(failure)

    if failure == "late_write":
        monkeypatch.setattr(state_store, "mark_job_succeeded", abort)
    monkeypatch.setattr(refresh_attribution_daily, "run_materialize_resource_serving", abort)
    error = OperationalError if failure == "gc" else RuntimeError
    expected_error = "inputs changed" if failure.startswith("disconnect_changed_") else ("9006" if failure == "gc" else failure)
    with pytest.raises(error, match=expected_error):
        _refresh_split(engine)
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT * FROM cost_attribution_daily ORDER BY dimension_hash")).all()
        publications = conn.execute(text("SELECT count(*) FROM cost_resource_serving_publication")).scalar_one()
    if failure == "materialize":
        assert publications == 0 and len(rows) == len(initial) and rows != initial
    else:
        assert publications == 1 and rows == initial
    assert _split_state(engine).last_status == "failed"


def test_split_capacity_is_per_hash_group_not_per_day(account_default_connection, monkeypatch):
    conn = account_default_connection
    initial = _seed_split_day(conn, duplicate_hash=True)
    monkeypatch.setattr(refresh_attribution_daily, "_SPLIT_MAX_HASH_GROUP_IDS", 2)
    monkeypatch.setattr(refresh_attribution_daily, "_SPLIT_ATTRIBUTION_BATCH_SIZE", 2)
    monkeypatch.setattr(refresh_attribution_daily, "_SPLIT_BATCHES_PER_SNAPSHOT", 1)
    monkeypatch.setattr(refresh_attribution_daily, "run_materialize_resource_serving", lambda *a, **kw: None)
    # The day exceeds both bounded working sets: two IDs per group, 512 bytes
    # per INSERT batch (a single wider row is written on its own).
    monkeypatch.setattr(refresh_attribution_daily, "_SPLIT_INSERT_BYTES", 512)
    inserts = []

    @event.listens_for(conn.engine, "before_cursor_execute")
    def record_inserts(_conn, _cursor, sql, *_):
        if sql.lstrip().startswith("INSERT INTO cost_attribution_daily"):
            inserts.append(1)

    assert _refresh_split(conn.engine).rows_inserted == len(initial)
    assert len(inserts) == len(initial)
    with conn.engine.begin() as writer:
        writer.execute(text("INSERT INTO cost_resource_serving_publication VALUES ('native','aws','account-1','2026-09-01')"))
        writer.execute(text("""INSERT INTO cost_bq_export_summary_daily
            (id,usage_date,vendor,account_id,source_row_hash) VALUES (11,'2026-09-01','aws','account-1','h1')"""))
    with pytest.raises(RuntimeError, match="hash group"):
        _refresh_split(conn.engine)
    assert len(inserts) == len(initial)  # Oversized group never reached publish.
    with conn.engine.connect() as reader:
        assert reader.execute(text("SELECT * FROM cost_attribution_daily ORDER BY dimension_hash")).all() == initial
        assert reader.execute(text("SELECT count(*) FROM cost_resource_serving_publication")).scalar_one() == 1


@pytest.mark.parametrize("corrupt", ["currency", "lineage", "source_rows", "offset_costs", "null_to_zero"])
def test_split_reconciliation_fails_closed(account_default_connection, monkeypatch, corrupt):
    initial = _seed_split_day(account_default_connection, duplicate_hash=True)
    engine = account_default_connection.engine
    with engine.begin() as conn:
        conn.execute(text("UPDATE cost_bq_export_summary_daily SET effective_cost=NULL"))
    output = refresh_attribution_daily._split_output_rows

    def tamper(*args):
        rows = list(output(*args))
        if corrupt == "offset_costs":  # Same grand total, wrong money per source.
            rows[0]["credit_amount"] += 1
            rows[1]["credit_amount"] -= 1
        elif corrupt == "source_rows":
            rows[0]["source_rows"] += 1
        elif corrupt == "lineage":
            rows[0]["source_summary_row_hash"] = "missing"
        elif corrupt == "currency":
            rows[0]["currency"] = "CNY"
        elif corrupt == "null_to_zero":
            assert rows[0]["effective_cost"] is None
            rows[0]["effective_cost"] = 0
        return rows

    monkeypatch.setattr(refresh_attribution_daily, "_split_output_rows", tamper)
    with pytest.raises(RuntimeError, match="do not reconcile"):
        _refresh_split(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT * FROM cost_attribution_daily ORDER BY dimension_hash")).all() == initial
        assert conn.execute(text("SELECT count(*) FROM cost_resource_serving_publication")).scalar_one() == 1


@pytest.mark.parametrize("mutation", [
    "UPDATE cost_bq_export_summary_daily SET owner='moved' WHERE id=1",
    "UPDATE roster_employees SET group_id=99 WHERE id=1",
    "INSERT INTO roster_groups (id,manager_id,is_active) VALUES (99,100,1)",
    ("INSERT INTO cost_bq_export_summary_daily (id,usage_date,vendor,account_id,source_row_hash) "
     "VALUES (99,'2026-09-01','aws','account-1','added')"),
])
def test_split_rejects_inputs_changed_after_staging(account_default_connection, monkeypatch, mutation):
    initial = _seed_split_day(account_default_connection)
    engine = account_default_connection.engine
    stage = refresh_attribution_daily._stage_split_day

    def change_inputs(*args):
        plan = stage(*args)
        with engine.begin() as conn:
            conn.execute(text(mutation))
        return plan

    monkeypatch.setattr(refresh_attribution_daily, "_stage_split_day", change_inputs)
    with pytest.raises(RuntimeError, match="inputs changed before publication"):
        _refresh_split(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT * FROM cost_attribution_daily ORDER BY dimension_hash")).all() == initial
        assert conn.execute(text("SELECT count(*) FROM cost_resource_serving_publication")).scalar_one() == 1


def _preview_account_default(
    connection, *, vendor="azure", author=None, tags=None, source_schema_version=None, owner=None,
):
    connection.execute(text("""
        INSERT INTO cost_bq_export_summary_daily (
          id, usage_date, vendor, account_id, org, author, vendor_tags_json,
          source_schema_version, owner, source_row_hash,
          list_cost, effective_cost, credit_amount, net_cost
        ) VALUES (
          1, '2026-09-01', :vendor, 'account-1', 'tenant-a', :author, :tags,
          :source_schema_version, :owner, 'summary-1', 12, 10, -2, 8
        )
    """), {
        "vendor": vendor, "author": author, "tags": tags,
        "source_schema_version": source_schema_version, "owner": owner,
    })
    statement, = _summary_insert_statements(
        source=CostAttributionSource(vendor=vendor, account_id="account-1"),
        tcms_allocation_table="resource_allocation",
    )
    _, separator, select_body = str(statement).partition("\n        SELECT\n")
    assert separator
    return connection.execute(text("SELECT\n" + select_body), {
        "vendor": vendor, "account_id": "account-1",
        "start_date": "2026-09-01", "end_date": "2026-09-01",
    }).mappings().one()


@pytest.mark.parametrize("vendor", ("aws", "azure"))
@pytest.mark.parametrize("author,tags", (
    (None, None), ("alice", None), (None, '{"cluster":"cluster-a"}'),
    ("alice", '{"cluster":"cluster-a"}'),
))
def test_explicit_account_default_assigns_all_cost(account_default_connection, vendor, author, tags):
    connection = account_default_connection
    connection.execute(text("""
        INSERT INTO resource_allocation (
          id, vendor, account_id, vendor_tags_json, icost_owner_email,
          icost_service, icost_project
        ) VALUES (1030863, :vendor, 'account-1', '{}', 'tcms@pingcap.cn',
                  'TestInfra', 'TestInfra OP Test')
    """), {"vendor": vendor})
    row = _preview_account_default(connection, vendor=vendor, author=author, tags=tags)
    assert (row["owner"], row["service"], row["project"]) == (
        "tcms@pingcap.cn", "TestInfra", "TestInfra OP Test",
    )
    assert row["employee_id"] == 1
    assert row["attribution_status"] == "matched"
    assert row["allocate_method"] == "vendor_tag"
    assert row["author"] == author
    assert tuple(row[key] for key in ("list_cost", "effective_cost", "credit_amount", "net_cost")) == (
        12, 10, -2, 8,
    )
    assert row["currency"] == "USD" and row["source_rows"] == 1


@pytest.mark.parametrize("vendor", ("aws", "azure"))
@pytest.mark.parametrize("tags", (None, '{"cluster":"cluster-a"}'))
def test_ownerless_account_default_preserves_author_fallback(
    account_default_connection, vendor, tags,
):
    connection = account_default_connection
    connection.execute(text("""
        INSERT INTO resource_allocation (
          id, vendor, account_id, vendor_tags_json, icost_owner_email,
          icost_service, icost_project
        ) VALUES (1, :vendor, 'account-1', '{}', NULL, 'TestInfra', 'default')
    """), {"vendor": vendor})
    connection.execute(text("""
        INSERT INTO roster_employees (id, email, github_id)
        VALUES (2, 'alice@pingcap.com', 'alice')
    """))
    row = _preview_account_default(connection, vendor=vendor, author="alice", tags=tags)
    assert row["owner"] == "alice@pingcap.com"
    assert row["employee_id"] == 2
    assert row["attribution_key"] == "employee:2"
    assert row["attribution_source"] == "author_github"
    assert row["attribution_status"] == "matched"
    assert row["allocate_method"] is None
    assert row["service"] is None and row["project"] is None
    assert row["net_cost"] == 8 and row["source_rows"] == 1


def test_account_default_preserves_aws_split_cost_native_owner(account_default_connection):
    connection = account_default_connection
    connection.execute(text("""
        INSERT INTO resource_allocation (
          id, vendor, account_id, vendor_tags_json, icost_owner_email,
          icost_service, icost_project
        ) VALUES (1, 'aws', 'account-1', '{}', 'tcms@pingcap.cn', 'TestInfra', 'default')
    """))
    row = _preview_account_default(
        connection, vendor="aws", author="alice",
        source_schema_version="aws_split_cost_v1", owner="dave@pingcap.com",
    )
    assert row["owner"] == "dave@pingcap.com"
    assert row["allocate_method"] == "direct_label"
    assert row["attribution_key"] == "owner_email:dave@pingcap.com"
    assert row["attribution_source"] == "source_label"
    assert row["net_cost"] == 8 and row["source_rows"] == 1


@pytest.mark.parametrize("account,tags,valid_from,valid_to,expected_owner", (
    (None, '{}', None, None, None),
    ('another-account', '{}', None, None, None),
    ('account-1', '{"tenant":null}', None, None, None),
    ('account-1', '{"cluster":null}', None, None, None),
    ('account-1', '{"shared_pool":null}', None, None, None),
    ('account-1', '[]', None, None, None),
    ('account-1', 'null', None, None, None),
    ('account-1', '{}', '2026-09-02', None, None),
    ('account-1', '{}', None, '2026-08-31', None),
    ('account-1', '{}', '2026-09-01', '2026-09-01', 'tcms@pingcap.cn'),
))
def test_account_default_requires_explicit_empty_object_account_and_validity(
    account_default_connection, account, tags, valid_from, valid_to, expected_owner,
):
    connection = account_default_connection
    connection.execute(text("""
        INSERT INTO resource_allocation (
          id, vendor, account_id, vendor_tags_json, icost_owner_email,
          icost_service, icost_project, valid_from, valid_to
        ) VALUES (1, 'azure', :account, :tags, 'tcms@pingcap.cn', 'TestInfra',
                  'TestInfra OP Test', :valid_from, :valid_to)
    """), {"account": account, "tags": tags, "valid_from": valid_from, "valid_to": valid_to})
    row = _preview_account_default(connection)
    assert row["owner"] == expected_owner
    assert row["project"] == ("TestInfra OP Test" if expected_owner else None)
    assert tuple(row[key] for key in ("list_cost", "effective_cost", "credit_amount", "net_cost")) == (
        12, 10, -2, 8,
    )


@pytest.mark.parametrize("specific_tags", (
    '{"tenant":"tenant-a"}', '{"cluster":"cluster-a"}',
    '{"tenant":"tenant-a","cluster":"cluster-a"}',
))
def test_specific_allocation_beats_newer_account_default(account_default_connection, specific_tags):
    connection = account_default_connection
    connection.execute(text("""
        INSERT INTO resource_allocation (
          id, vendor, account_id, vendor_tags_json, icost_owner_email,
          icost_service, icost_project
        ) VALUES
          (1030863, 'azure', 'account-1', '{}', 'tcms@pingcap.cn', 'TestInfra', 'default'),
          (1, 'azure', NULL, :tags, 'specific@pingcap.cn', 'SpecificService', 'specific')
    """), {"tags": specific_tags})
    row = _preview_account_default(connection, tags='{"cluster":"cluster-a"}')
    assert (row["owner"], row["service"], row["project"]) == (
        "specific@pingcap.cn", "SpecificService", "specific",
    )
    assert row["net_cost"] == 8 and row["source_rows"] == 1


def test_attribution_carries_currency_and_separates_dimension_hashes() -> None:
    engine = _sqlite_engine()
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    CREATE TABLE roster_employees (
                      id INTEGER PRIMARY KEY, email TEXT, github_id TEXT,
                      en_name TEXT, group_id INTEGER, manager_id INTEGER
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE roster_groups (
                      id INTEGER PRIMARY KEY, is_active INTEGER, manager_id INTEGER
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE cost_bq_export_summary_daily (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      usage_date TEXT NOT NULL,
                      vendor TEXT NOT NULL,
                      account_id TEXT NOT NULL,
                      service_name TEXT,
                      sku_name TEXT,
                      usage_type TEXT,
                      cost_driver_key TEXT,
                      region TEXT,
                      org TEXT,
                      repo TEXT,
                      target_branch TEXT,
                      resource_name TEXT,
                      vendor_tags_json TEXT,
                      source_allocation_scope TEXT NOT NULL DEFAULT 'direct',
                      namespace TEXT,
                      workload_name TEXT,
                      workload_type TEXT,
                      author TEXT,
                      owner TEXT,
                      service TEXT,
                      project TEXT,
                      service_exec_id TEXT,
                      source_row_hash TEXT,
                      list_cost REAL,
                      effective_cost REAL,
                      credit_amount REAL,
                      net_cost REAL,
                      currency TEXT NOT NULL DEFAULT 'USD'
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE cost_attribution_daily (
                      usage_date TEXT NOT NULL,
                      vendor TEXT NOT NULL,
                      account_id TEXT NOT NULL,
                      service_name TEXT,
                      sku_name TEXT,
                      usage_type TEXT,
                      cost_driver_key TEXT,
                      region TEXT,
                      org TEXT,
                      repo TEXT,
                      target_branch TEXT,
                      resource_name TEXT,
                      vendor_tags_json TEXT,
                      source_allocation_scope TEXT NOT NULL DEFAULT 'direct',
                      namespace TEXT,
                      workload_name TEXT,
                      workload_type TEXT,
                      author TEXT,
                      owner TEXT,
                      service TEXT,
                      project TEXT,
                      service_exec_id TEXT,
                      attribution_key TEXT,
                      attribution_source TEXT,
                      attribution_status TEXT,
                      employee_id INTEGER,
                      group_id INTEGER,
                      manager_id INTEGER,
                      usage_seconds REAL,
                      list_cost REAL,
                      effective_cost REAL,
                      credit_amount REAL,
                      net_cost REAL,
                      currency TEXT NOT NULL DEFAULT 'USD',
                      source_rows INTEGER,
                      dimension_hash TEXT,
                      source_summary_row_hash TEXT
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO cost_bq_export_summary_daily (
                      usage_date, vendor, account_id, author, list_cost,
                      effective_cost, credit_amount, net_cost, currency, source_row_hash
                    ) VALUES
                      ('2026-08-16', 'gcp', 'pingcap-testing-account', 'alice',
                       10, 10, 0, 10, 'CNY', 'summary-cny'),
                      ('2026-08-16', 'gcp', 'pingcap-testing-account', 'alice',
                       10, 10, 0, 10, 'USD', 'summary-usd')
                    """
                )
            )

        summary = run_refresh_cost_attribution_from_summary(
            engine,
            source=SOURCE,
            start_date=date(2026, 8, 16),
            end_date=date(2026, 8, 16),
        )
        assert summary.rows_inserted == 2

        with engine.begin() as connection:
            rows = connection.execute(
                text(
                    "SELECT currency, net_cost, dimension_hash FROM cost_attribution_daily "
                    "ORDER BY currency"
                )
            ).mappings().all()
        assert [row["currency"] for row in rows] == ["CNY", "USD"]
        assert [row["net_cost"] for row in rows] == [10.0, 10.0]
        assert len({row["dimension_hash"] for row in rows}) == 2
    finally:
        engine.dispose()
