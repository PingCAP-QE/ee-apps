"""Opt-in Azure account-width migration checks on private local TiDB v8.5.3.

No application DSN/credentials are used. The reused fixture owns a disposable
unistore and short /tmp Unix socket; this is not a serverless/production test.
Run from cost-insight: COST_TEST_LOCAL_TIDB=1 PYTHONPATH=src python -m pytest
    -o addopts='' -s tests/test_azure_utilization_tidb.py
"""
import json
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import event, inspect, select
from sqlalchemy.exc import IntegrityError

from cost_insight.utilization import azure, policy, runner, store
from cost_insight.utilization.aggregate import identity
from cost_insight.utilization.schema import contexts, machines, tasks, workloads

pytest_plugins = ["test_split_refresh_tidb"]
pytestmark = pytest.mark.skipif(
    os.environ.get("COST_TEST_LOCAL_TIDB") != "1", reason="local TiDB opt-in"
)
PROJECT = Path(__file__).resolve().parents[1]
DAY = date(2026, 12, 7)
ARM_ID = (
    "/subscriptions/aaa5414d-7537-4e24-99bd-a7a841221810/resourcegroups/"
    "test-infra-westus3-node-rg/providers/microsoft.compute/virtualmachinescalesets/"
    "aks-w3pr74296e1-36777150-vmss/virtualmachines/0"
)


def apply_sql(conn, filename, *, only_table=None):
    sql = "\n".join(line for line in (PROJECT / "sql" / filename).read_text().splitlines()
                    if not line.lstrip().startswith("--"))
    statements = [stmt.strip() for stmt in sql.split(";") if stmt.strip()
                  and (only_table is None or stmt.strip().startswith(f"CREATE TABLE IF NOT EXISTS {only_table} ("))]
    for statement in statements:
        conn.exec_driver_sql(statement)
    return statements


def machine(account, machine_id, *, kind="ec2", **changes):
    return {"account_id": account, "region": "westus3", "cluster_id": "", "machine_id": machine_id,
            "usage_date": DAY, "resource_class": kind,
            "cpu_percent_sum": 12.5, "cpu_sample_minutes": 720, "cpu_peak_percent": 80,
            "memory_percent_sum": 0, "memory_sample_minutes": 0, "memory_peak_percent": None,
            **changes}


def task(account, task_id, payload):
    return {"id": task_id, "account_id": account, "kind": "machine", "payload_json": payload,
            "window_start": datetime(2026, 12, 6, 16, tzinfo=UTC),
            "window_end": datetime(2026, 12, 7, 16, tzinfo=UTC),
            "due_at": datetime(2026, 12, 9, tzinfo=UTC),
            "deadline_at": datetime(2026, 12, 10, tzinfo=UTC), "status": "pending"}


def rows(conn, table):
    return [dict(row) for row in conn.execute(select(table).order_by(table.c.id)).mappings()]


def schema_evidence(conn, table):
    ddl = conn.exec_driver_sql(f"SHOW CREATE TABLE {table}").one()[1]
    indexes = [dict(row) for row in conn.exec_driver_sql(f"SHOW INDEX FROM {table}").mappings()]
    # Cardinality is an optimizer estimate, not an index-definition property.
    definition = sorted((row["Key_name"], row["Seq_in_index"], row["Column_name"],
                         row["Sub_part"], row["Non_unique"]) for row in indexes)
    return ddl, definition


def test_orm_expands_only_machine_and_task_account_ids():
    assert machines.c.account_id.type.length == 36
    assert tasks.c.account_id.type.length == 36
    assert contexts.c.account_id.type.length == 32
    assert workloads.c.account_id.type.length == 32


def test_forward_migration_preserves_old_rows_and_full_guid_arm_identity(tidb):
    with tidb.begin() as conn:
        version = conn.exec_driver_sql("SELECT VERSION()").scalar_one()
        assert "TiDB-v8.5.3" in version
        apply_sql(conn, "031_create_utilization.sql")
        before_lengths = {table.name: next(c for c in inspect(conn).get_columns(table.name)
                                          if c["name"] == "account_id")["type"].length
                          for table in (machines, tasks, contexts, workloads)}
        assert set(before_lengths.values()) == {32}
        conn.execute(machines.insert(), [
            machine("946646677266", "i-0123456789abcdef0"),
            machine(policy.ACCOUNT_ID, "ins-tencent", kind="cvm", cpu_percent_sum=9000,
                    cpu_sample_minutes=600, memory_percent_sum=30000,
                    memory_sample_minutes=600, memory_peak_percent=95),
        ])
        conn.execute(tasks.insert(), [task("946646677266", "old-aws", {"contract_version": "old-aws"}),
                                      task(policy.ACCOUNT_ID, "old-tencent", {"contract_version": "old-tencent"})])
        old_machines, old_tasks = rows(conn, machines), rows(conn, tasks)
        before_indexes = {table.name: schema_evidence(conn, table.name)[1]
                          for table in (machines, tasks, contexts, workloads)}

    # TiDB DDL commits independently. Verify both statements, not an assumed atomic ALTER bundle.
    with tidb.begin() as conn:
        statements = apply_sql(conn, "033_expand_utilization_account_id.sql")
        assert statements == [
            "ALTER TABLE machine_utilization_daily MODIFY account_id VARCHAR(36) NOT NULL",
            "ALTER TABLE utilization_task MODIFY account_id VARCHAR(36) NOT NULL",
        ]
        assert rows(conn, machines) == old_machines
        assert rows(conn, tasks) == old_tasks
        for table, width in ((machines, 36), (tasks, 36), (contexts, 32), (workloads, 32)):
            account = next(c for c in inspect(conn).get_columns(table.name) if c["name"] == "account_id")
            assert account["type"].length == width and account["nullable"] is False
            ddl, indexes = schema_evidence(conn, table.name)
            assert indexes == before_indexes[table.name]
            assert f"`account_id` varchar({width})" in ddl.lower()
            print(json.dumps({"version": version, "table": table.name, "show_create": ddl,
                              "show_index": indexes}, default=str))

        assert len(azure.ACCOUNT_ID) == 36 and len(ARM_ID) == 193
        payload = {"contract_version": azure.CONTRACT, "region": "westus3", "cluster_id": "",
                   "machine_id": ARM_ID, "resource_class": "azure_vmss", "memory_supported": True}
        conn.execute(machines.insert(), machine(azure.ACCOUNT_ID, ARM_ID, kind="azure_vmss"))
        conn.execute(tasks.insert(), task(azure.ACCOUNT_ID, "azure-guid-task", payload))
    with tidb.connect() as conn:
        actual = conn.execute(select(machines).where(machines.c.account_id == azure.ACCOUNT_ID)).mappings().one()
        assert actual["machine_id"] == ARM_ID
        saved = conn.execute(select(tasks).where(tasks.c.id == "azure-guid-task")).mappings().one()
        assert saved["account_id"] == azure.ACCOUNT_ID and saved["payload_json"] == payload

    with pytest.raises(IntegrityError, match="Duplicate"), tidb.begin() as conn:
        conn.execute(machines.insert(), machine(azure.ACCOUNT_ID, ARM_ID, kind="azure_vmss"))
    with tidb.connect() as conn:
        assert len(conn.execute(select(machines).where(machines.c.account_id == azure.ACCOUNT_ID)).all()) == 1


def test_offline_billing_reader_planner_worker_commit_on_real_tidb_clock(tidb):
    # Reuse public-seam external adapters, not source/store private collaborators.
    from test_azure_utilization import (
        HTTP,
        Billing,
        Credential,
        billing_row,
        native_response,
        profile,
    )

    with tidb.begin() as conn:
        apply_sql(conn, "031_create_utilization.sql")
        apply_sql(conn, "033_expand_utilization_account_id.sql")
        apply_sql(conn, "001_create_cost_tables.sql", only_table="cost_job_state")
        clock = store.database_now(conn)  # UTC_TIMESTAMP(6), no SQLite-only injected clock.
    day = policy.usage_date(clock) - timedelta(days=2)
    local_profile = profile(
        billing_timezone="Asia/Shanghai", replay_days=2,
        billing_evidence_reference="offline-fixture-only; not real-source timezone evidence",
    )
    state = store.configure_azure(tidb, local_profile, start_date=day, enabled=True)
    assert state["enabled"] is True
    token = store.begin_azure_plan(tidb, day, profile=state["profile"])
    parent = ARM_ID.rsplit("/virtualmachines/", 1)[0]
    snapshot = azure.fetch_inventory(day, local_profile, client=Billing([
        billing_row(date=day, resource_id=parent, quantity="12", meterName="D4s v6",
                    meterSubCategory="Virtual Machines Dsv6 Series",
                    additionalInfo=json.dumps({"ServiceType": "Standard_D4s_v6",
                                               "VMName": "aks-w3pr74296e1-36777150-vmss_0"})),
    ]))
    assert snapshot["instances"][0]["machine_id"] == ARM_ID
    assert store.plan_azure_day(tidb, day, snapshot, token) == {
        "usage_date": str(day), "candidates": 1, "planned": 1}
    with tidb.connect() as conn:
        seeded = conn.execute(select(machines)).mappings().one()
        queued = conn.execute(select(tasks)).mappings().one()
        assert seeded["cpu_sample_minutes"] == seeded["memory_sample_minutes"] == 720
        assert seeded["cpu_peak_percent"] is seeded["memory_peak_percent"] is None
        assert queued["status"] == "pending" and queued["payload_json"]["contract_version"] == azure.CONTRACT
        assert queued["deadline_at"] > store.database_now(conn)

    # Metrics transport is a local fixture; reader + worker + persistence are real product code.
    response = native_response()
    resource = response["values"][0]
    old_id = resource["resourceid"]
    start = policy.day_start(day).isoformat() + "Z"
    end = policy.day_start(day + timedelta(days=1)).isoformat() + "Z"
    resource.update(resourceid=ARM_ID, starttime=start, endtime=end)
    for metric in resource["value"]:
        metric["id"] = metric["id"].replace(old_id, ARM_ID)
        metric["timeseries"][0]["data"][0]["timeStamp"] = start
    reader = azure.AzureReader(local_profile, credential=Credential(), opener=HTTP(response))
    assert runner.work_batch(tidb, None, [queued["id"]], azure_reader=reader) == ["done"]
    with tidb.connect() as conn:
        measured = conn.execute(select(machines)).mappings().one()
        completed = conn.execute(select(tasks)).mappings().one()
        assert measured["account_id"] == azure.ACCOUNT_ID and measured["machine_id"] == ARM_ID
        assert measured["cpu_percent_sum"] == 2.2132847222222223
        assert measured["cpu_peak_percent"] == 3.5
        assert measured["memory_percent_sum"] == measured["memory_peak_percent"] == 14
        assert measured["cpu_sample_minutes"] == measured["memory_sample_minutes"] == 720
        assert completed["status"] == "done" and completed["lease_token"] is None
    assert runner.work_batch(tidb, None, [queued["id"]], azure_reader=reader) == ["ignored"]
    assert store.load_azure_state(tidb)["days"][str(day)]["candidates"] == 1


def test_azure_date_status_reads_only_its_expiry_slice_with_cold_and_analyzed_stats(tidb):
    with tidb.begin() as conn:
        apply_sql(conn, "031_create_utilization.sql")
        apply_sql(conn, "033_expand_utilization_account_id.sql")
        apply_sql(conn, "001_create_cost_tables.sql", only_table="cost_job_state")
        now = store.database_now(conn)
    day = policy.usage_date(now) - timedelta(days=2)
    profile = {**azure.load_profile("config/azure-utilization.example.json"),
               "billing_timezone": "UTC", "billing_evidence_reference": "isolated fixture only"}
    store.configure_azure(tidb, profile, start_date=day - timedelta(days=63), enabled=True)
    ids = [f"/subscriptions/{azure.ACCOUNT_ID}/resourcegroups/test/providers/microsoft.compute/virtualmachines/v{i}"
           for i in range(256)]
    token = store.begin_azure_plan(tidb, day, profile=profile)
    store.plan_azure_day(tidb, day, {
        "account_id": azure.ACCOUNT_ID, "usage_date": str(day), "instances": [
            {"region": "westus3", "machine_id": machine_id, "resource_class": "azure_vm",
             "memory_supported": True, "billed_minutes": None} for machine_id in ids[:32]],
    }, token)
    for back in range(1, 64):
        old = day - timedelta(days=back)
        start = policy.day_start(old)
        with tidb.begin() as conn:
            conn.execute(tasks.insert(), [{
                "id": identity("historical-fixture", str(old), machine_id),
                "account_id": azure.ACCOUNT_ID, "kind": "machine", "payload_json": {},
                "window_start": start, "window_end": start + timedelta(days=1),
                "due_at": now - timedelta(days=back), "deadline_at": start + timedelta(days=3),
                "status": "done",
            } for machine_id in ids])

    for analyzed in (False, True):
        if analyzed:
            with tidb.begin() as conn:
                conn.exec_driver_sql("ANALYZE TABLE utilization_task ALL COLUMNS")
        captured = []

        def capture(connection, cursor, sql, parameters, context, many, captured=captured):
            if "FROM utilization_task" in sql and "GROUP BY utilization_task.status" in sql:
                captured.append((sql, parameters))

        event.listen(tidb, "before_cursor_execute", capture)
        try:
            refs, counts = store.machine_backfill_tasks(tidb, [day], account_id=azure.ACCOUNT_ID)
        finally:
            event.remove(tidb, "before_cursor_execute", capture)
        assert len(refs) == 32 and counts == {"pending": 32}
        [(sql, parameters)] = captured
        with tidb.connect() as conn:
            assert dict(conn.exec_driver_sql(sql, parameters).all()) == {"pending": 32}
            rows = conn.exec_driver_sql("EXPLAIN ANALYZE FORMAT=\"brief\" " + sql, parameters).mappings().all()
        scans = [row for row in rows if "Scan" in row["id"]]
        print({"analyzed": analyzed, "target_rows": 32, "retained_rows": 16160,
               "scans": [(row["id"], row["actRows"], row["access object"]) for row in scans]})
        assert scans and all(int(row["actRows"]) <= 32 for row in scans), scans
        assert "USE INDEX (ix_utilization_task_expiry)" in sql
