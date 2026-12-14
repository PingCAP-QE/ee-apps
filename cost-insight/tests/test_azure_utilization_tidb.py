"""Opt-in local TiDB checks: existing account-width migration and taskless writer.

The existing fixture owns a disposable unistore; no application DSN is used.
"""
import os
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from cost_insight.utilization import azure, azure_queue, policy
from cost_insight.utilization.schema import contexts, machines, tasks, workloads
from test_azure_queue import NOW, message, source
from test_azure_utilization import VMSS, native_response

pytest_plugins = ["test_split_refresh_tidb"]
local_tidb = pytest.mark.skipif(os.environ.get("COST_TEST_LOCAL_TIDB") != "1", reason="local TiDB opt-in")
PROJECT = Path(__file__).resolve().parents[1]
DAY = date(2026, 12, 7)


def apply_sql(connection, filename):
    sql = "\n".join(line for line in (PROJECT / "sql" / filename).read_text().splitlines()
                    if not line.lstrip().startswith("--"))
    statements = [statement.strip() for statement in sql.split(";") if statement.strip()]
    for statement in statements:
        connection.exec_driver_sql(statement)
    return statements


def machine(account, machine_id, *, kind="ec2", **changes):
    return {"account_id": account, "region": "westus3", "cluster_id": "", "machine_id": machine_id,
            "usage_date": DAY, "resource_class": kind,
            "cpu_percent_sum": 12.5, "cpu_sample_minutes": 720, "cpu_peak_percent": 80,
            "memory_percent_sum": 0, "memory_sample_minutes": 0, "memory_peak_percent": None,
            **changes}


def task(account, task_id):
    return {"id": task_id, "account_id": account, "kind": "machine", "payload_json": {},
            "window_start": datetime(2026, 12, 6, 16, tzinfo=UTC),
            "window_end": datetime(2026, 12, 7, 16, tzinfo=UTC),
            "due_at": datetime(2026, 12, 9, tzinfo=UTC),
            "deadline_at": datetime(2026, 12, 10, tzinfo=UTC), "status": "pending"}


def rows(connection, table):
    return [dict(row) for row in connection.execute(select(table).order_by(table.c.id)).mappings()]


def schema_evidence(connection, table):
    indexes = connection.exec_driver_sql(f"SHOW INDEX FROM {table}").mappings()
    return sorted((row["Key_name"], row["Seq_in_index"], row["Column_name"], row["Sub_part"], row["Non_unique"])
                  for row in indexes)


def test_orm_preserves_existing_account_widths():
    assert machines.c.account_id.type.length == 36
    assert tasks.c.account_id.type.length == 36
    assert contexts.c.account_id.type.length == 32
    assert workloads.c.account_id.type.length == 32


@local_tidb
def test_existing_forward_migration_preserves_other_cloud_rows_and_indexes(tidb):
    with tidb.begin() as connection:
        apply_sql(connection, "031_create_utilization.sql")
        connection.execute(machines.insert(), [machine("946646677266", "i-0123456789abcdef0"),
            machine(policy.ACCOUNT_ID, "ins-tencent", kind="cvm", cpu_percent_sum=9000,
                    cpu_sample_minutes=600, memory_percent_sum=30000,
                    memory_sample_minutes=600, memory_peak_percent=95)])
        connection.execute(tasks.insert(), [task("946646677266", "old-aws"), task(policy.ACCOUNT_ID, "old-tencent")])
        old_machines, old_tasks = rows(connection, machines), rows(connection, tasks)
        before_indexes = {table.name: schema_evidence(connection, table.name)
                          for table in (machines, tasks, contexts, workloads)}
    with tidb.begin() as connection:
        assert apply_sql(connection, "033_expand_utilization_account_id.sql") == [
            "ALTER TABLE machine_utilization_daily MODIFY account_id VARCHAR(36) NOT NULL",
            "ALTER TABLE utilization_task MODIFY account_id VARCHAR(36) NOT NULL"]
        assert rows(connection, machines) == old_machines
        assert rows(connection, tasks) == old_tasks
        for table, width in ((machines, 36), (tasks, 36), (contexts, 32), (workloads, 32)):
            account = next(column for column in inspect(connection).get_columns(table.name)
                           if column["name"] == "account_id")
            assert account["type"].length == width and account["nullable"] is False
            assert schema_evidence(connection, table.name) == before_indexes[table.name]
        connection.execute(machines.insert(), machine(azure.ACCOUNT_ID, VMSS, kind="azure_vmss"))
    with pytest.raises(IntegrityError, match="Duplicate"), tidb.begin() as connection:
        connection.execute(machines.insert(), machine(azure.ACCOUNT_ID, VMSS, kind="azure_vmss"))


@local_tidb
def test_taskless_writer_repeats_and_explicitly_recomputes_on_real_tidb(tidb):
    machines.create(tidb)
    for _ in range(2):
        assert azure_queue.handle_message(tidb, message(), source(), now=NOW) == "done"
    payload = native_response()
    payload["values"][0]["value"][0]["timeseries"][0]["data"][0].update(minimum=0, average=0, maximum=0)
    assert azure_queue.handle_message(tidb, message(recompute=True, billed_minutes=660), source(payload), now=NOW) == "done"
    with tidb.connect() as connection:
        row = connection.execute(select(machines)).mappings().one()
        assert (row["cpu_percent_sum"], row["cpu_peak_percent"], row["memory_percent_sum"],
                row["memory_peak_percent"], row["cpu_sample_minutes"]) == (0, 0, 14, 14, 660)
    assert inspect(tidb).get_table_names() == ["machine_utilization_daily"]
