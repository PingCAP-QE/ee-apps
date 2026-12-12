"""Opt-in Azure account-width migration checks on private local TiDB v8.5.3.

No application DSN/credentials are used. The reused fixture owns a disposable
unistore and short /tmp Unix socket; this is not a serverless/production test.
Run from cost-insight: COST_TEST_LOCAL_TIDB=1 PYTHONPATH=src python -m pytest
    -o addopts='' -s tests/test_azure_utilization_tidb.py
"""
import json
import os
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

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


@pytest.fixture
def azure_retry_day(tidb):
    from test_azure_utilization import profile
    with tidb.begin() as connection:
        apply_sql(connection, "031_create_utilization.sql")
        apply_sql(connection, "033_expand_utilization_account_id.sql")
        apply_sql(connection, "001_create_cost_tables.sql", only_table="cost_job_state")
        day = policy.usage_date(store.database_now(connection)) - timedelta(days=2)
    p = profile(billing_timezone="UTC", replay_days=2,
                billing_evidence_reference="isolated fixture, not real timezone evidence")
    store.configure_azure(tidb, p, start_date=day, enabled=True)
    snapshot = {"account_id": azure.ACCOUNT_ID, "usage_date": str(day), "instances": [
        {"region": "westus3", "machine_id": ARM_ID, "resource_class": "azure_vmss",
         "billed_minutes": None, "memory_supported": True}]}
    return day, p, snapshot


@pytest.fixture
def azure_group(tidb, azure_retry_day):
    day, profile, snapshot = azure_retry_day
    instance = snapshot["instances"][0]
    snapshot["instances"] = [{**instance, "machine_id": ARM_ID[:-1] + str(i)} for i in range(3)]
    store.plan_azure_day(tidb, day, snapshot, store.begin_azure_plan(tidb, day))
    progress = store.azure_day_progress(tidb, day)
    return day, profile, progress["task_ids"], progress["lease_epoch"]


@pytest.mark.parametrize("entrypoint", ["store", "worker"])
@pytest.mark.parametrize("damage", ["duplicate_arm", "invalid_arm"])
def test_invalid_native_identity_rejected_before_any_sibling_lease(tidb, azure_group, entrypoint, damage):
    _, _, ids, epoch = azure_group
    with tidb.begin() as conn:
        group = rows(conn, tasks)
        target = dict(group[-1]["payload_json"])
        target["machine_id"] = (group[0]["payload_json"]["machine_id"]
                                if damage == "duplicate_arm" else "not-an-arm-id")
        conn.execute(tasks.update().where(tasks.c.id == ids[-1]).values(payload_json=target))
        before = rows(conn, tasks)
    reader = azure.AzureReader(credential=Mock(), opener=Mock())
    updates = []
    def watch(connection, cursor, statement, parameters, context, many):
        if statement.strip().upper().startswith("UPDATE UTILIZATION_TASK "):
            updates.append(statement)
    event.listen(tidb, "before_cursor_execute", watch)
    try:
        with pytest.raises(ValueError):
            if entrypoint == "store":
                store.claim_azure_tasks(tidb, ids, expected_epoch=epoch)
            else:
                runner.work_batch(tidb, None, ids, azure_epoch=epoch, azure_reader=reader)
    finally:
        event.remove(tidb, "before_cursor_execute", watch)
    assert updates == []
    reader.credential.get_token.assert_not_called()
    reader.opener.assert_not_called()
    with tidb.connect() as conn:
        assert rows(conn, tasks) == before


def test_native_group_preserves_unknown_references_and_duplicate_delivery(tidb, azure_group):
    _, _, ids, epoch = azure_group
    unknown = "f" * 64
    assert unknown not in ids
    claims = store.claim_azure_tasks(tidb, [ids[0], unknown, ids[0]], expected_epoch=epoch)
    assert claims[0]["id"] == ids[0] and claims[1:] == [None, None]
    assert store.claim_task(tidb, unknown, account_id=azure.ACCOUNT_ID, expected_epoch=epoch) is None
    assert store.claim_task(tidb, ids[0], account_id=azure.ACCOUNT_ID, expected_epoch=epoch) is None
    with tidb.connect() as conn:
        group = rows(conn, tasks)
    assert [row["status"] for row in group] == ["running", "pending", "pending"]
    assert group[0]["lease_token"] == claims[0]["lease_token"]


@pytest.mark.parametrize("phase", ["before_commit", "after_commit"])
def test_native_group_recovers_all_original_tokens_and_mixed_results(tidb, azure_group, phase):
    from test_azure_db_retry import VALUES, FaultEngine
    day, _, ids, epoch = azure_group
    faulty = FaultEngine(tidb, phase=phase)
    claims = store.claim_azure_tasks(faulty, ids, expected_epoch=epoch)
    tokens = [task['lease_token'] for task in claims]
    assert faulty.fired == 1 and len(set(tokens)) == 3 and all(t.startswith(epoch) for t in tokens)
    with tidb.connect() as conn:
        assert conn.execute(select(tasks.c.lease_token).order_by(tasks.c.id)).scalars().all() == tokens
    values = [{key: 0 for key in VALUES}, {'cpu_avg_percent': 3, 'cpu_peak_percent': 4}, None]
    entries = {ref: (token, value) for ref, token, value in zip(ids, tokens, values, strict=True)}
    if phase == 'after_commit':
        with tidb.begin() as conn:
            until = store.database_now(conn) + timedelta(seconds=2)
            conn.execute(tasks.update().where(tasks.c.id.in_(ids)).values(lease_until=until))
    faulty = FaultEngine(tidb, phase=phase, after_fault=(lambda: time.sleep(2.2)) if phase == 'after_commit' else None)
    assert store.settle_azure_tasks(faulty, entries, expected_epoch=epoch) == [True, 'retry', 'retry']
    progress = store.azure_day_progress(tidb, day)
    assert faulty.fired == 1 and progress['checkpoint_counts'] == {'done': 1, 'retry': 2}
    assert (progress['cpu_measured'], progress['memory_measured']) == (2, 1)
    assert [progress['task_details'][ref]['cpu_avg_percent'] for ref in ids] == [0, 3, None]
    assert [progress['task_details'][ref]['memory_peak_percent'] for ref in ids] == [0, None, None]


@pytest.mark.parametrize('change', ['intermediate', 'billing', 'owner', 'epoch'])
def test_changed_native_group_is_not_replayed(tidb, azure_group, change, monkeypatch):
    from test_azure_db_retry import VALUES, FaultEngine
    day, profile, ids, epoch = azure_group
    claims = store.claim_azure_tasks(tidb, ids, expected_epoch=epoch)
    entries = {task['id']: (task['lease_token'], VALUES) for task in claims}
    def change_sibling():
        if change == 'epoch':
            store.configure_azure(tidb, profile, start_date=day, enabled=False, expected_epoch=epoch)
            store.configure_azure(tidb, profile, start_date=day, enabled=True)
        else:
            with tidb.begin() as conn:
                if change == 'billing':
                    conn.execute(machines.update().where(machines.c.machine_id == claims[-1]['payload_json']['machine_id'])
                                 .values(cpu_sample_minutes=90, memory_sample_minutes=90))
                else:
                    conn.execute(tasks.update().where(tasks.c.id == ids[-1]).values(lease_token='other-owner'))
    if change == 'intermediate':
        faulty = FaultEngine(tidb, phase='after_write')  # Durable subset is neither BEFORE nor AFTER.
    else:
        faulty = FaultEngine(tidb, phase='before_commit')
        monkeypatch.setattr(time, 'sleep', lambda _: change_sibling())  # Only after BEFORE readback.
    with pytest.raises(store.AzureCollectionDisabled if change == 'epoch' else store.AzureWriteUncertain):
        store.settle_azure_tasks(faulty, entries, expected_epoch=epoch)
    assert faulty.fired == 1
    progress = store.azure_day_progress(tidb, day)
    assert progress['checkpoint_counts'] == {'running': 3}
    assert progress['cpu_measured'] == int(change == 'intermediate')
    with tidb.connect() as conn:
        if change == 'owner':
            assert conn.execute(select(tasks.c.lease_token).where(tasks.c.id == ids[-1])).scalar_one() == 'other-owner'
        elif change == 'billing':
            assert conn.execute(select(machines.c.cpu_sample_minutes).where(
                machines.c.machine_id == claims[-1]['payload_json']['machine_id'])).scalar_one() == 90
        elif change == 'epoch':
            assert progress['lease_epoch'] != epoch


def test_native_group_earliest_expiry_after_proof_rolls_back_every_member(tidb, azure_group):
    from test_azure_db_retry import VALUES, ProofBoundary
    day, _, ids, epoch = azure_group
    claims = store.claim_azure_tasks(tidb, ids, expected_epoch=epoch)
    entries = {c['id']: (c['lease_token'], VALUES) for c in claims}
    with tidb.begin() as conn:
        until = store.database_now(conn) + timedelta(seconds=2)
        conn.execute(tasks.update().where(tasks.c.id == ids[-1]).values(lease_until=until))
    with ProofBoundary(tidb, lambda: time.sleep(2.2)) as proof, pytest.raises(ValueError, match='lease/deadline'):
        store.settle_azure_tasks(tidb, entries, expected_epoch=epoch)
    progress = store.azure_day_progress(tidb, day)
    assert proof.fired and progress['cpu_measured'] == 0 and progress['checkpoint_counts'] == {'running': 3}
    assert store.settle_azure_tasks(tidb, entries, expected_epoch=epoch) == [True, True, False]


def test_resumed_full_day_preserves_done_and_revisits_due_missing_only_once(tidb, azure_retry_day):
    from cost_insight.jobs.azure_utilization_day import process_day
    from test_azure_db_retry import VALUES
    day, profile, snapshot = azure_retry_day
    epoch = store.configure_azure(tidb, {**profile, 'credential': 'workload_identity'},
                                  start_date=day, enabled=True)['lease_epoch']
    base = ARM_ID.rsplit('/', 1)[0]
    snapshot['instances'] = [dict(snapshot['instances'][0], machine_id=f'{base}/{i}',
                                  region='westus3' if i < 988 else 'japaneast') for i in range(1336)]
    store.plan_azure_day(tidb, day, snapshot, store.begin_azure_plan(tidb, day, expected_epoch=epoch))
    progress = store.azure_day_progress(tidb, day)
    refs = {int(d['machine_id'].rsplit('/', 1)[1]): ref for ref, d in progress['task_details'].items()}
    done = set(range(516)) | set(range(988, 1021))
    remaining = sorted(refs.keys() - done)
    missing = set(remaining[:535])
    with tidb.begin() as conn:
        conn.execute(tasks.update().where(tasks.c.id.in_([refs[i] for i in done])).values(status='done'))
        conn.execute(machines.update().where(machines.c.machine_id.in_([f'{base}/{i}' for i in done])).values(
            cpu_percent_sum=12, cpu_peak_percent=32, memory_percent_sum=15, memory_peak_percent=70))
        conn.execute(tasks.update().where(tasks.c.id.in_([refs[i] for i in missing])).values(status='retry'))
    assert store.azure_day_progress(tidb, day)['checkpoint_counts'] == {'done': 549, 'retry': 535, 'pending': 252}
    seen = []
    class Reader:
        def daily(self, date, region, kind, machines):
            ids = [int(mid.rsplit('/', 1)[1]) for mid in machines]
            assert 1 <= len(ids) <= 3 and all(region == ('westus3' if i < 988 else 'japaneast') for i in ids)
            seen.extend(ids)
            return {mid: {} if i in missing else VALUES for mid, i in zip(machines, ids, strict=True)}
    receipt = process_day(tidb, day, reader=Reader(), expected_epoch=epoch)
    assert sorted(seen) == remaining
    assert receipt['processing_complete'] and not receipt['measurement_complete']
    assert receipt['checkpoint_counts'] == {'done': 801, 'retry': 535}
    assert (receipt['cpu_measured'], receipt['memory_measured'], receipt['missing_tasks']) == (801, 801, 535)
    details = store.azure_day_progress(tidb, day)['task_details']
    assert all(details[refs[i]]['cpu_avg_percent'] == 12 and details[refs[i]]['memory_peak_percent'] == 70 for i in done)


@pytest.mark.parametrize("action", ["configure", "begin", "release", "publish", "claim", "complete", "partial", "fail"])
def test_real_tidb_commit_ack_loss_returns_original_public_result(tidb, azure_retry_day, action):
    from test_azure_db_retry import VALUES, FaultEngine
    day, p, snapshot = azure_retry_day
    faulty = FaultEngine(tidb)
    if action == "configure":
        result = store.configure_azure(faulty, p, start_date=day, enabled=False)
        assert result == store.load_azure_state(tidb) and result["enabled"] is False
    else:
        token = store.begin_azure_plan(faulty if action == "begin" else tidb, day)
        if action == "begin":
            assert store.load_azure_state(tidb)["planning"][str(day)]["token"] == token
        elif action == "release":
            assert store.release_azure_plan(faulty, day, token) is True
            assert store.load_azure_state(tidb)["planning"] == {}
        else:
            published = store.plan_azure_day(faulty if action == "publish" else tidb, day, snapshot, token)
            assert published == {"usage_date": str(day), "candidates": 1, "planned": 1}
            task_id = store.azure_day_progress(tidb, day)["task_ids"][0]
            if action != "publish":
                claimed = store.claim_task(faulty if action == "claim" else tidb, task_id,
                                           account_id=azure.ACCOUNT_ID)
                assert claimed["status"] == "running"
                if action in ("claim", "complete", "partial"):
                    values = VALUES if action != "partial" else {
                        **VALUES, "memory_avg_percent": None, "memory_peak_percent": None}
                    assert store.complete_task(faulty if action != "claim" else tidb, task_id,
                        claimed["lease_token"], values, account_id=azure.ACCOUNT_ID) == (
                            "retry" if action == "partial" else True)
                    progress = store.azure_day_progress(tidb, day)
                    assert progress["cpu_measured"] == 1
                    assert progress["memory_measured"] == (0 if action == "partial" else 1)
                else:
                    assert store.fail_task(faulty, task_id, claimed["lease_token"], account_id=azure.ACCOUNT_ID) is True
                    assert store.azure_day_progress(tidb, day)["checkpoint_counts"] == {"retry": 1}
    assert faulty.fired == 1


@pytest.mark.parametrize("change", ["freeze", "billing", "owner"])
def test_real_tidb_changed_scope_after_ack_loss_stops_without_restoring_stale_state(tidb, azure_retry_day, change):
    from test_azure_db_retry import VALUES, FaultEngine
    day, p, snapshot = azure_retry_day
    token = store.begin_azure_plan(tidb, day)
    store.plan_azure_day(tidb, day, snapshot, token)
    task_id = store.azure_day_progress(tidb, day)["task_ids"][0]
    claimed = store.claim_task(tidb, task_id, account_id=azure.ACCOUNT_ID)
    def changed_scope():
        if change == "freeze":
            store.configure_azure(tidb, p, start_date=day, enabled=False)
        else:
            with tidb.begin() as connection:
                if change == "billing":
                    connection.execute(machines.update().values(cpu_sample_minutes=90, memory_sample_minutes=90))
                else:
                    connection.execute(tasks.update().values(status="running", lease_token="unknown-owner"))
    faulty = FaultEngine(tidb, after_fault=changed_scope)
    with pytest.raises(store.AzureWriteUncertain, match="refusing replay"):
        store.complete_task(faulty, task_id, claimed["lease_token"], VALUES, account_id=azure.ACCOUNT_ID)
    assert faulty.fired == 1
    if change == "freeze":
        assert store.load_azure_state(tidb)["enabled"] is False
    else:
        with tidb.connect() as connection:
            if change == "billing":
                assert connection.execute(select(machines.c.cpu_sample_minutes)).scalar_one() == 90
            else:
                assert connection.execute(select(tasks.c.lease_token)).scalar_one() == "unknown-owner"


def test_real_tidb_freeze_between_readback_and_replay_remains_frozen(tidb, azure_retry_day, monkeypatch):
    from test_azure_db_retry import FaultEngine
    day, p, _ = azure_retry_day
    frozen = []
    def freeze_during_backoff(seconds):
        if not frozen:
            frozen.append(store.configure_azure(tidb, p, start_date=day, enabled=False))
    monkeypatch.setattr("time.sleep", freeze_during_backoff)
    faulty = FaultEngine(tidb, phase="before_commit")
    with pytest.raises(store.AzureWriteUncertain, match="before retry; refusing replay"):
        store.configure_azure(faulty, {**p, "metric_evidence_reference": "updated fixture evidence"},
                              start_date=day, enabled=True)
    assert len(frozen) == faulty.fired == 1 and store.load_azure_state(tidb)["enabled"] is False


@pytest.mark.parametrize("seam", ["configure", "begin", "claim", "progress"])
def test_real_tidb_stale_run_epoch_cannot_mutate_or_claim_a_resumed_account(tidb, azure_retry_day, seam):
    day, p, snapshot = azure_retry_day
    epoch = store.load_azure_state(tidb)["lease_epoch"]
    token = store.begin_azure_plan(tidb, day, expected_epoch=epoch)
    store.plan_azure_day(tidb, day, snapshot, token)
    task_id = store.azure_day_progress(tidb, day, expected_epoch=epoch)["task_ids"][0]
    store.configure_azure(tidb, p, start_date=day, enabled=False, expected_epoch=epoch)
    current = store.configure_azure(tidb, p, start_date=day, enabled=True)
    with pytest.raises(store.AzureCollectionDisabled):
        if seam == "configure":
            store.configure_azure(tidb, p, start_date=day, enabled=False, expected_epoch=epoch)
        elif seam == "begin":
            store.begin_azure_plan(tidb, day, expected_epoch=epoch)
        elif seam == "claim":
            store.claim_task(tidb, task_id, account_id=azure.ACCOUNT_ID, expected_epoch=epoch)
        else:
            store.azure_day_progress(tidb, day, expected_epoch=epoch)
    assert store.load_azure_state(tidb) == current
    assert store.azure_day_progress(tidb, day, expected_epoch=current["lease_epoch"])["checkpoint_counts"] == {"pending": 1}


@pytest.mark.parametrize("seam", ["publish", "complete"])
def test_real_tidb_clock_crossing_after_proof_rolls_back_original_lease(tidb, azure_retry_day, seam):
    from test_azure_db_retry import VALUES, ProofBoundary
    day, _, snapshot = azure_retry_day
    token = store.begin_azure_plan(tidb, day)
    if seam == "complete":
        store.plan_azure_day(tidb, day, snapshot, token)
        task_id = store.azure_day_progress(tidb, day)["task_ids"][0]
        claim = store.claim_task(tidb, task_id, account_id=azure.ACCOUNT_ID)
        token = claim["lease_token"]
    # Only a disposable fixture lease is shortened; all clock reads remain actual UTC_TIMESTAMP(6).
    with tidb.begin() as connection:
        until = store.database_now(connection) + timedelta(seconds=3)
        if seam == "complete":
            connection.execute(tasks.update().where(tasks.c.id == task_id).values(lease_until=until))
        else:
            state = store.load_azure_state(tidb)
            state["planning"][str(day)]["lease_until"] = until.isoformat()
            connection.exec_driver_sql("UPDATE cost_job_state SET watermark_json=CAST(%s AS JSON) WHERE job_name=%s",
                                       (json.dumps(state), store.AZURE_GUARD))
    with (ProofBoundary(tidb, lambda: time.sleep(3.3)) as proof,
          pytest.raises(ValueError, match="lease/deadline")):
        if seam == "publish":
            store.plan_azure_day(tidb, day, snapshot, token)
        else:
            store.complete_task(tidb, task_id, token, VALUES, account_id=azure.ACCOUNT_ID)
    assert proof.fired
    with tidb.connect() as connection:
        assert store.database_now(connection) >= until
    if seam == "publish":
        state = store.load_azure_state(tidb)
        assert state["planning"][str(day)]["token"] == token and state["days"] == {}
        assert store.due_tasks(tidb, account_id=azure.ACCOUNT_ID) == []
    else:
        progress = store.azure_day_progress(tidb, day)
        assert progress["checkpoint_counts"] == {"running": 1} and progress["cpu_measured"] == 0


@pytest.mark.parametrize("metric", ["cpu", "memory"])
def test_real_tidb_progress_rejects_nonzero_null_peak_sentinel(tidb, azure_retry_day, metric):
    day, _, snapshot = azure_retry_day
    token = store.begin_azure_plan(tidb, day)
    store.plan_azure_day(tidb, day, snapshot, token)
    with tidb.begin() as connection:
        connection.execute(machines.update().values(**{f"{metric}_percent_sum": 76}))
    with pytest.raises(ValueError, match="sentinel"):
        store.azure_day_progress(tidb, day)


@pytest.mark.parametrize("phase", ["before_commit", "after_commit"])
def test_real_tidb_3556_candidate_seed_and_progress_remain_bounded_under_disconnect(tidb, azure_retry_day, phase):
    from test_azure_db_retry import FaultEngine
    day, _, snapshot = azure_retry_day
    snapshot["instances"] = [{"region": "westus3", "machine_id": (
        f"/subscriptions/{azure.ACCOUNT_ID}/resourcegroups/offline-capacity/"
        f"providers/microsoft.compute/virtualmachines/v{i}"), "resource_class": "azure_vm",
        "billed_minutes": None, "memory_supported": True} for i in range(3556)]
    token = store.begin_azure_plan(tidb, day)
    inserts = []
    def track(connection, cursor, statement, parameters, context, many):
        if statement.startswith(("INSERT INTO machine_utilization_daily", "INSERT INTO utilization_task")):
            inserts.append(len(parameters) if many else 1)
    event.listen(tidb, "before_cursor_execute", track)
    try:
        result = store.plan_azure_day(FaultEngine(tidb, phase=phase), day, snapshot, token)
    finally:
        event.remove(tidb, "before_cursor_execute", track)
    assert result == {"usage_date": str(day), "candidates": 3556, "planned": 3556}
    assert max(inserts) == 1000 and min(inserts) == 556
    assert len(inserts) == (16 if phase == "before_commit" else 8)
    progress = store.azure_day_progress(FaultEngine(tidb, phase="read"), day)
    assert len(progress["task_ids"]) == len(set(progress["task_ids"])) == 3556
    assert progress["task_ids"] == sorted(progress["task_ids"])
    assert progress["checkpoint_counts"] == {"pending": 3556}
    assert (progress["cpu_measured"], progress["memory_measured"], progress["memory_supported"]) == (0, 0, 3556)
    assert len(progress["task_details"]) == 3556
    assert all(row["cpu_avg_percent"] is None for row in progress["task_details"].values())
    print(json.dumps({"case": "3556_candidate_transport_recovery", "phase": phase,
                      "candidates": progress["candidates"], "insert_batches": inserts,
                      "measured_cpu": progress["cpu_measured"], "measured_memory": progress["memory_measured"]}))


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
