"""Offline reconciliation and rollback contract for Tencent's native day writer."""

from datetime import timedelta
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import event, select
from sqlalchemy.dialects.mysql import dialect as mysql_dialect

from cost_insight.utilization import aws, policy, store
from cost_insight.utilization.aggregate import summarize_window
from cost_insight.utilization.schema import MACHINE_STATS, machines
from test_utilization_store import NOW, points, target
from test_utilization_store import empty_engine as empty_engine  # noqa: PLC0414 (pytest fixture)
from test_utilization_store import engine as engine  # noqa: PLC0414 (pytest fixture)

DAY = policy.usage_date(NOW) - timedelta(days=2)
CVM = target()
NODE = target(machine_id="np-a", cluster_id="cls-test", resource_class="tke_native")


def key(t):
    return (t["region"], t["cluster_id"], t["machine_id"])


def read(engine):
    with engine.connect() as conn:
        return {row.machine_id: row for row in conn.execute(select(machines))}


def legacy_sample(engine):
    start = policy.day_start(DAY)
    end = start + timedelta(minutes=10)
    task = {"kind": "machine", "payload_json": CVM, "window_start": start, "window_end": end}
    with store.transaction(engine) as conn:
        store._apply(conn, task, summarize_window(points(CVM, start=start), CVM, start, end), NOW)


def test_replaces_only_native_values_and_preserves_legacy_writes(engine):
    store.seed_billed_machines(engine, DAY, [CVM], now=NOW)
    legacy_sample(engine)
    before = read(engine)[CVM["machine_id"]]
    assert (before.tencent_daily_imported, before.cpu_daily_avg_percent) == (False, None)
    with engine.begin() as conn:
        other = {**before._mapping, "machine_id": "i-aws", "account_id": aws.ACCOUNT_ID, "resource_class": "ec2"}
        other.pop("id")
        conn.execute(machines.insert().values(other))
    aws_before = read(engine)["i-aws"]
    rows = {key(CVM): {"cpu": 25.81234567890123, "memory": 0}, key(NODE): {"cpu": None, "memory": None}}
    for _ in range(2):
        store.replace_tencent_machine_day(engine, DAY, [CVM, NODE], rows, now=NOW)
        facts = read(engine)
        cvm, node = facts[CVM["machine_id"]], facts[NODE["machine_id"]]
        assert cvm.id == before.id and facts["i-aws"] == aws_before
        assert [cvm._mapping[k] for k in MACHINE_STATS] == [before._mapping[k] for k in MACHINE_STATS]
        assert (cvm.tencent_daily_imported, cvm.cpu_daily_avg_percent, cvm.memory_daily_avg_percent) == (True, rows[key(CVM)]["cpu"], 0)
        assert (node.tencent_daily_imported, node.cpu_daily_avg_percent, node.memory_daily_avg_percent) == (True, None, None)
        assert node.cpu_sample_minutes == 0 and node.cpu_peak_percent is None
        assert store.load_state(engine)["retained_rows"] == 2

    rows[key(CVM)] = {"cpu": None, "memory": 3.5}
    store.replace_tencent_machine_day(engine, DAY, [CVM, NODE], rows, now=NOW)
    assert store.seed_billed_machines(engine, DAY, [CVM, NODE], now=NOW) == 0
    legacy_sample(engine)
    cvm = read(engine)[CVM["machine_id"]]
    assert cvm.cpu_sample_minutes == 20
    assert (cvm.tencent_daily_imported, cvm.cpu_daily_avg_percent, cvm.memory_daily_avg_percent) == (True, None, 3.5)


@pytest.mark.parametrize("mutation", ["absent", "class"])
def test_would_remove_or_reclassify_legacy_fact_rolls_back(engine, mutation):
    previous = CVM if mutation == "absent" else {**NODE, "resource_class": "cvm"}
    store.seed_billed_machines(engine, DAY, [previous], now=NOW)
    before = read(engine)
    with pytest.raises(ValueError, match="remove or reclassify"):
        store.replace_tencent_machine_day(engine, DAY, [NODE], {key(NODE): {"cpu": 8, "memory": None}}, now=NOW)
    assert read(engine) == before


@pytest.mark.parametrize("corruption", ["cpu_daily_avg_percent = 0", "memory_daily_avg_percent = NULL",
                                        "machine_id = 'ins-wrong'", "tencent_daily_imported = 0",
                                        "tencent_daily_imported = 2"])
def test_exact_readback_aborts_entire_day_not_just_bad_row(engine, corruption):
    store.seed_billed_machines(engine, DAY, [CVM], now=NOW)
    before = read(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE TRIGGER corrupt_insert AFTER INSERT ON machine_utilization_daily "
                             f"BEGIN UPDATE machine_utilization_daily SET {corruption} WHERE id=NEW.id; END")
    values = {key(t): {"cpu": 9, "memory": 0} for t in (CVM, NODE)}
    with pytest.raises(ValueError, match="read-back"):
        store.replace_tencent_machine_day(engine, DAY, [CVM, NODE], values, now=NOW)
    assert read(engine) == before and store.load_state(engine)["retained_rows"] == 1


@pytest.mark.parametrize("ts,day", [(NOW, policy.usage_date(NOW)), (NOW, DAY - timedelta(days=27)),
                                     (NOW, DAY - timedelta(days=364)), (NOW, "2026-11-23"),
                                     (NOW + timedelta(hours=5), DAY)])
def test_guard_rejects_open_old_invalid_or_stale_day(engine, ts, day):
    with pytest.raises(ValueError, match="completed Beijing usage day|stale"):
        store.replace_tencent_machine_day(engine, day, [CVM], {key(CVM): {"cpu": 0, "memory": None}}, now=ts)
    assert not read(engine)


@pytest.mark.parametrize("targets,averages", [
    ([], {}), ([CVM] * 5001, {}), ([CVM, CVM], {key(CVM): {}, key(NODE): {}}),
    ([CVM], {key(NODE): {"cpu": 10, "memory": 10}}), ([CVM], {key(CVM): {"cpu": 10}}),
    ([CVM], {key(CVM): {"cpu": 101, "memory": 0}}), ([CVM], {key(CVM): {"cpu": None, "memory": float("nan")}}),
    ([{**CVM, "account_id": aws.ACCOUNT_ID}], {key(CVM): {"cpu": 2, "memory": 4}}),
    ([{**NODE, "region": "ap-hongkong"}], {key(NODE): {"cpu": 2, "memory": 4}}),
])
def test_invalid_population_or_metric_never_writes(engine, targets, averages):
    with pytest.raises(ValueError):
        store.replace_tencent_machine_day(engine, DAY, targets, averages, now=NOW)
    assert not read(engine)


def test_5000_candidates_use_five_statements_for_inserts_and_updates(engine):
    targets = [{**CVM, "machine_id": f"ins-{i}"} for i in range(5000)]
    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def count_fact_writes(conn, cursor, sql, params, ctx, many):
        if sql.startswith(("INSERT INTO machine_utilization_daily", "UPDATE machine_utilization_daily")):
            statements.append(many)

    for cpu in (25, None):
        statements.clear()
        averages = {key(t): {"cpu": cpu, "memory": None} for t in targets}
        store.replace_tencent_machine_day(engine, DAY, targets, averages, now=NOW)
        assert statements == [False] * 5  # bound server round trips, even for replacements
    assert store.load_state(engine)["retained_rows"] == 5000


def test_mysql_upsert_batches_rows_and_updates_only_native_columns(engine):
    clock = Mock(scalar_one=Mock(return_value=NOW))
    connection = Mock(dialect=mysql_dialect())
    mysql_engine = MagicMock()
    mysql_engine.connect.return_value.__enter__.return_value = connection
    averages = {key(CVM): {"cpu": 0.0, "memory": None}, key(NODE): {"cpu": None, "memory": 27.5}}
    connection.execute.side_effect = [
        Mock(scalar=Mock(return_value=store.load_state(engine))),
        clock,
        [(*key(CVM), "cvm", None, None, 0)],  # Before: legacy CVM row, no TKE row.
        None,  # Upsert.
        [(*key(CVM), "cvm", 0.0, None, 1), (*key(NODE), "tke_native", None, 27.5, 1)],
        clock,
        Mock(rowcount=1),  # State checkpoint.
    ]

    store.replace_tencent_machine_day(mysql_engine, DAY, [CVM, NODE], averages)

    upsert, = [call for call in connection.execute.call_args_list if call.args[0].is_insert]
    assert len(upsert.args) == 1 and not upsert.kwargs  # One multi-value statement, not executemany.
    compiled = upsert.args[0].compile(dialect=connection.dialect)
    insert_sql, update_sql = str(compiled).split(" ON DUPLICATE KEY UPDATE ")
    assert insert_sql.startswith("INSERT INTO machine_utilization_daily ")
    assert insert_sql.split(" VALUES ")[1].count("), (") == 1
    assert [compiled.params[f"machine_id_m{i}"] for i in range(2)] == [CVM["machine_id"], NODE["machine_id"]]
    assert set(update_sql.split(", ")) == {
        "cpu_daily_avg_percent = VALUES(cpu_daily_avg_percent)",
        "memory_daily_avg_percent = VALUES(memory_daily_avg_percent)",
        "tencent_daily_imported = VALUES(tencent_daily_imported)",
    }
    connection.commit.assert_called_once_with()


def test_legacy_minute_writer_still_works_on_physical_031(engine):
    with engine.begin() as conn:
        for column in ("tencent_daily_imported", "cpu_daily_avg_percent", "memory_daily_avg_percent"):
            conn.exec_driver_sql(f"ALTER TABLE machine_utilization_daily DROP COLUMN {column}")
    store.seed_billed_machines(engine, DAY, [CVM], now=NOW)
    legacy_sample(engine)
    with engine.connect() as conn:
        assert conn.execute(select(machines.c.cpu_sample_minutes)).scalar_one() == 10
