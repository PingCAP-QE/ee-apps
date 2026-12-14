"""Formal CLI acceptance on an externally owned private TiDB fixture, never clouds.

The author/reviewer owns the server and shared service-time ledger. This module
cannot start services, use app DSNs, or apply the formal migration. Test tables
are built from metadata, then their definitions are compared with the DDL text.
"""

import io
import json
import os
import re
import threading
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import URL, create_engine, event, inspect

from cost_insight.jobs import cli
from cost_insight.utilization import azure, policy, store
from cost_insight.utilization.schema import metadata

pytestmark = pytest.mark.skipif(
    os.environ.get("AZURE_FORMAL_SOCKET") is None, reason="owned private TiDB socket required"
)
PROJECT = Path(__file__).resolve().parents[1]


@pytest.fixture
def formal_tidb(monkeypatch):
    sock = os.environ["AZURE_FORMAL_SOCKET"]
    assert re.fullmatch(r"/tmp/azf-[0-9a-f]{12}\.sock", sock)
    engine = create_engine(
        URL.create("mysql+pymysql", username="root", database="test", query={"unix_socket": sock}),
        pool_size=4,
        max_overflow=0,
        pool_timeout=2,
        connect_args={
            "connect_timeout": 3,
            "read_timeout": 5,
            "write_timeout": 5,
            "init_command": "SET tidb_retry_limit=0, innodb_lock_wait_timeout=3",
        },
    )
    # Track the connection owned by this source thread, not other concurrent slots.
    held = threading.local()

    def checkout(*args):
        held.count = getattr(held, "count", 0) + 1

    def checkin(*args):
        held.count -= 1

    def track(candidate):
        event.listen(candidate, "checkout", checkout)
        event.listen(candidate, "checkin", checkin)

    track(engine)
    engine._formal_held = held
    engine._formal_cli_engines = []
    real_build = cli.build_engine

    def bounded_build(*args, **kwargs):
        candidate = real_build(*args, **kwargs)
        assert candidate.pool.size() == kwargs["pool_size"]
        assert candidate.pool._max_overflow == 0 and candidate.pool.timeout() == 30
        track(candidate)
        engine._formal_cli_engines.append(candidate)
        return candidate

    monkeypatch.setattr(cli, "build_engine", bounded_build)
    # Fixture schema creation is NOT execution/validation of production migration 034.
    metadata.drop_all(engine)
    metadata.create_all(engine)
    with engine.begin() as c:
        assert "TiDB-v8.5.3" in c.exec_driver_sql("SELECT VERSION()").scalar_one()
        c.exec_driver_sql("DROP TABLE IF EXISTS cost_job_state")
        c.exec_driver_sql("""CREATE TABLE cost_job_state(job_name VARCHAR(128) PRIMARY KEY,
            watermark_json JSON NOT NULL, last_started_at DATETIME NULL, last_succeeded_at DATETIME NULL,
            last_status VARCHAR(16) NOT NULL DEFAULT 'never', last_error TEXT NULL,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP)
            CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci""")
        day = policy.usage_date(store.database_now(c)) - timedelta(days=2)
    url = engine.url.render_as_string(hide_password=False)
    monkeypatch.setenv("COST_INSIGHT_DB_URL", url)
    monkeypatch.setenv("COST_INSIGHT_TIDB_SSL_MODE", "disabled")
    monkeypatch.setenv("COST_INSIGHT_DB_CONNECT_TIMEOUT_SECONDS", "3")
    monkeypatch.setenv("COST_INSIGHT_DB_READ_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("COST_INSIGHT_DB_WRITE_TIMEOUT_SECONDS", "5")
    yield engine, day
    engine.dispose()


def seed(engine, day, count=3):
    profile = {
        "account_id": azure.ACCOUNT_ID,
        "tenant_id": azure.TENANT_ID,
        "cloud": "AzureCloud",
        "credential": "workload_identity",
        "billing_timezone": "Asia/Shanghai",
        "billing_evidence_reference": "synthetic-only-not-cloud",
        "replay_days": 2,
        "metric_evidence_reference": "synthetic-only-not-cloud",
    }
    store.configure_azure(engine, profile, start_date=day, enabled=True)
    ids = [
        f"/subscriptions/{azure.ACCOUNT_ID}/resourcegroups/test/providers/"
        f"microsoft.compute/virtualmachines/node-{i:04}"
        for i in range(count)
    ]
    token = store.begin_azure_plan(engine, day)
    snapshot = {
        "account_id": azure.ACCOUNT_ID,
        "usage_date": str(day),
        "instances": [
            {
                "region": "westus3",
                "machine_id": machine,
                "resource_class": "azure_vm",
                "billed_minutes": 720,
                "memory_supported": True,
            }
            for machine in ids
        ],
    }
    store.plan_azure_day(engine, day, snapshot, token)
    store.release_azure_plan(engine, day, token)
    return ids


def synthetic_opener(engine, day, calls, *, empty=()):
    """FULL native response uses literal daily values, not store/aggregator helpers."""

    def open_response(request, *, timeout):
        assert getattr(engine._formal_held, "count", 0) == 0, "source thread owns a DB connection"
        assert "interval=FULL" in request.full_url and 0 < timeout <= 30
        ids = json.loads(request.data)["resourceids"]
        assert 1 <= len(ids) <= 3
        calls.append(ids)
        start = policy.day_start(day).isoformat() + "Z"
        end = policy.day_start(day + timedelta(days=1)).isoformat() + "Z"
        resources = []
        for machine in ids:
            metrics = []
            for name, avg, minimum, maximum in [
                ("Percentage CPU", 0, 0, 100),
                ("Available Memory Percentage", 80, 60, 90),
            ]:
                point = {"timeStamp": start, "average": avg, "minimum": minimum, "maximum": maximum}
                if machine in empty:
                    point = {"timeStamp": start}
                metrics.append(
                    {
                        "name": {"value": name},
                        "unit": "Percent",
                        "id": f"{machine}/providers/Microsoft.Insights/metrics/{name}",
                        "type": "Microsoft.Insights/metrics",
                        "timeseries": [{"metadatavalues": [], "data": [point]}],
                    }
                )
            resources.append(
                {
                    "resourceid": machine,
                    "namespace": "Microsoft.Compute/virtualMachines",
                    "resourceregion": "westus3",
                    "starttime": start,
                    "endtime": end,
                    "interval": "P1D",
                    "value": metrics,
                }
            )
        response = io.BytesIO(json.dumps({"values": resources}).encode())
        response.status = 200
        return response

    return open_response


def reader_seam(monkeypatch, engine, day, calls, *, empty=()):
    # Only credential acquisition and HTTP transport are synthetic. Reader,
    # native FULL parsing, CLI, pool, day executor and transactions are product.
    from azure import identity

    credential = Mock()
    credential.get_token.return_value.token = "synthetic-token-never-valid"
    monkeypatch.setattr(identity, "WorkloadIdentityCredential", lambda **kwargs: credential)
    monkeypatch.setattr(
        azure,
        "build_opener",
        lambda *args: type(
            "Opener", (), {"open": staticmethod(synthetic_opener(engine, day, calls, empty=empty))}
        )(),
    )
    return credential


def test_real_formal_cli_full_source_literal_sql_oracle(formal_tidb, monkeypatch, capsys):
    engine, day = formal_tidb
    seed(engine, day)
    calls = []
    credential = reader_seam(monkeypatch, engine, day, calls)
    from cost_insight.jobs import azure_utilization_day

    original_process = azure_utilization_day.process_day
    failures = []

    def checked_process(*args, **kwargs):
        try:
            return original_process(*args, **kwargs)
        except Exception as exc:
            failures.append(repr(exc))  # Synthetic DB only; never used in product logging.
            raise

    monkeypatch.setattr(azure_utilization_day, "process_day", checked_process)
    argv = [
        "drain-azure-utilization-day",
        "--account-id",
        azure.ACCOUNT_ID,
        "--usage-day",
        str(day),
    ]
    assert cli.main(argv) == 0, failures
    receipt = json.loads(capsys.readouterr().out)
    assert (
        receipt["processing_complete"]
        and receipt["measurement_complete"]
        and receipt["round_id"] == 1
    )
    assert receipt["population_hash"] and sum(map(len, calls)) == 3
    # Independent fixed literal SQL: do not reuse Rounds methods or product expressions.
    with engine.connect() as c:
        actual = c.exec_driver_sql(
            "SELECT cpu_percent_sum,cpu_peak_percent,memory_percent_sum,memory_peak_percent,"
            "cpu_sample_minutes,memory_sample_minutes FROM machine_utilization_daily ORDER BY machine_id"
        ).all()
        assert [tuple(row) for row in actual] == [(0.0, 100.0, 20.0, 40.0, 720, 720)] * 3
        assert (
            c.exec_driver_sql(
                "SELECT COUNT(*) FROM utilization_task WHERE status='done' AND lease_token IS NULL"
            ).scalar_one()
            == 3
        )
        assert (
            c.exec_driver_sql(
                "SELECT COUNT(*) FROM azure_utilization_member WHERE round_no=1 AND completed_op IS NOT NULL AND owner_op IS NULL"
            ).scalar_one()
            == 3
        )
        assert (
            c.exec_driver_sql(
                "SELECT COUNT(*) FROM azure_utilization_operation WHERE round_no=1 AND state='committed' AND kind IN ('claim','settle')"
            ).scalar_one()
            == 2
        )
    credential.close.assert_called_once()
    print(
        json.dumps(
            {
                "argv": argv,
                "exit": 0,
                "expected": [[0, 100, 20, 40, 720, 720]] * 3,
                "actual": [list(row) for row in actual],
                "receipt": receipt,
                "source": "synthetic FULL, no cloud",
            }
        )
    )


def test_fixture_metadata_and_authored_migration_indexes_agree(formal_tidb):
    engine, _ = formal_tidb
    ddl = (PROJECT / "sql/034_create_azure_round_evidence.sql").read_text()
    expected = {
        "azure_utilization_member": {
            "PRIMARY": ["round_no", "task_id"],
            "ix_azure_member_remaining": ["round_no", "completed_op", "task_id"],
        },
        "azure_utilization_operation": {
            "PRIMARY": ["operation_id"],
            "ix_azure_round_operations": ["round_no", "operation_id"],
            "ix_azure_unresolved": ["round_no", "state", "lease_until"],
        },
    }
    with engine.connect() as c:
        for table, indexes in expected.items():
            definition = c.exec_driver_sql(f"SHOW CREATE TABLE {table}").one()[1]
            actual = {}
            for row in c.exec_driver_sql(f"SHOW INDEX FROM {table}").mappings():
                actual.setdefault(row["Key_name"], []).append(
                    (row["Seq_in_index"], row["Column_name"])
                )
            assert {k: [name for _, name in sorted(v)] for k, v in actual.items()} == indexes
            block = ddl.split(f"CREATE TABLE {table} (")[1].split(";")[0]
            for name, columns in indexes.items():
                clause = "PRIMARY KEY" if name == "PRIMARY" else "KEY " + name
                assert f"{clause} ({', '.join(columns)})" in block
            for column in inspect(c).get_columns(table):
                assert re.search(r"\b" + column["name"] + r"\s+", block)
            print(
                json.dumps(
                    {
                        "table": table,
                        "metadata_show_create": definition,
                        "indexes": indexes,
                        "formal_migration_executed": False,
                    }
                )
            )
