"""Offline V3 planner -> Kafka reference -> result tests."""
# ruff: noqa: DTZ001

import importlib.util
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, select, text

from cost_insight.jobs import cli
from cost_insight.utilization import aws, policy, runner, store, tencent, transport
from cost_insight.utilization.schema import contexts, machines, metadata, tasks, workloads
from test_utilization_collection import api_call, bill

NOW = datetime(2026, 11, 25, 4, 30)


@pytest.fixture
def configured(tmp_path, request):
    raw = json.loads(
        (Path(__file__).parents[1] / "config/tencent-utilization.example.json").read_text()
    )
    raw["measurement"].update(
        verified_horizon_seconds=14 * 86400,
        safety_margin_seconds=3600,
        timestamp_alignment_verified=True,
        horizon_verified_at="2026-11-25T00:00:00+00:00",
        evidence_reference="offline-only",
        source_scales={kind: {"cpu": 1, "memory": 1} for kind in ("cvm", "tke_native", "pod")},
    )
    raw["pod_collection_enabled"] = True
    if replay_windows := getattr(request, "param", None):
        measurement = raw["measurement"]
        measurement["machine_replay_windows"] = {
            source: {"verified_horizon_seconds": days * 86400,
                     "safety_margin_seconds": measurement["safety_margin_seconds"],
                     "timestamp_alignment_verified": True,
                     "horizon_verified_at": measurement["horizon_verified_at"],
                     "evidence_reference": f"offline evidence: {source}"}
            for source, days in replay_windows.items()
        }
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(raw))
    profile = tencent.load_profile(str(path))
    engine = create_engine(f"sqlite:///{tmp_path}/pipeline.db")
    metadata.create_all(engine)
    with engine.begin() as c:
        c.execute(
            text(
                "CREATE TABLE cost_job_state (job_name VARCHAR(255) PRIMARY KEY,watermark_json JSON,last_status TEXT,updated_at DATETIME)"
            )
        )
    store.configure(
        engine, profile, start_date=NOW.date() - timedelta(days=10), enabled=True, now=NOW
    )
    store.maintain(engine, now=NOW)
    yield engine, profile, path
    engine.dispose()


def candidate(day):
    start = policy.day_start(day)
    return {
        "machine_id": "ins-one",
        "region": "ap-beijing",
        "cluster_id": "",
        "resource_class": "cvm",
        "observed_from": start,
        "observed_until": start + timedelta(minutes=30),
    }


@pytest.mark.parametrize("configured", [{"cvm": 4, "tke_native": 2}], indirect=True)
def test_native_daily_ignores_minute_horizon_and_reconciles_only_billed_day(configured):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=8)
    start = policy.day_start(day)
    cvm = candidate(day)
    native = {**cvm, "machine_id": "np-one", "cluster_id": profile["cluster_id"], "resource_class": "tke_native",
              "observed_from": start - timedelta(hours=2), "observed_until": start + timedelta(seconds=1)}
    extra = day + timedelta(days=3)
    source = Mock(spec=tencent.TencentReader)
    source.billing_candidates.side_effect = lambda part, *, merge: {
        day: [cvm, cvm, {**candidate(day + timedelta(days=1)), "machine_id": "ins-next"},
              {**candidate(day - timedelta(days=1)), "machine_id": "ins-before", "observed_until": start}],
        extra: [native],
    }.get(part, [])
    source.machine_daily.return_value = {
        ("ap-beijing", "", "ins-one"): {"cpu": None, "memory": None},
        ("ap-beijing", profile["cluster_id"], "np-one"): {"cpu": 0.0, "memory": 27.5},
    }
    for dry_run in (True, False, False):
        result = runner.sync_machine_daily(engine, profile, usage_day=day, bill_days=[extra],
                                           reader=source, dry_run=dry_run, now=NOW)
        assert result["bill_days"] == [str(d) for d in (day - timedelta(days=1), day, day + timedelta(days=1), extra)]
        assert result["billed_machines"] == 2 and result["observed"] == result["missing"] == {"cpu": 1, "memory": 1}
        assert result["verified_rows"] == (0 if dry_run else 2)
        with engine.connect() as c:
            facts = c.execute(select(machines.c.machine_id, machines.c.cpu_percent_sum, machines.c.cpu_sample_minutes,
                                     machines.c.memory_percent_sum, machines.c.memory_sample_minutes,
                                     machines.c.cpu_peak_percent, machines.c.memory_peak_percent).order_by(machines.c.machine_id)).all()
            assert facts == ([] if dry_run else [("ins-one", 0, 0, 0, 0, None, None), ("np-one", 0, -1, 27.5, -1, None, None)])
            assert c.execute(select(tasks.c.id)).first() is None
    assert len(source.machine_daily.call_args.args[1]) == 2
    source.window.assert_not_called()
    # Failed source data cannot replace good daily facts, even after reading all billing partitions.
    source.machine_daily.side_effect = ValueError("truncated source")
    with pytest.raises(ValueError, match="truncated"):
        runner.sync_machine_daily(engine, profile, usage_day=day, bill_days=[extra], reader=source, now=NOW)
    with engine.connect() as c:
        assert c.execute(select(machines.c.memory_percent_sum).where(machines.c.machine_id == "np-one")).scalar_one() == 27.5


def test_native_day_and_old_minute_tasks_cannot_overwrite_each_other(configured):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=2)
    old = dict(candidate(day), kind="machine")
    other = dict(old, machine_id="ins-two")
    source = Mock(spec=tencent.TencentReader)
    source.billing_candidates.return_value = [old, other]
    source.machine_daily.return_value = {("ap-beijing", "", "ins-one"): {"cpu": 30, "memory": 0},
                                         ("ap-beijing", "", "ins-two"): {"cpu": None, "memory": None}}
    minutes = {f"{m}_{key}": value for m in policy.METRICS for key, value in
               (("percent_sum", 20), ("sample_minutes", 1), ("peak_percent", 20))}

    def claim(target):
        store.enqueue_windows(engine, [(target, old["observed_from"], old["observed_until"])], now=NOW)
        task, = store.due_tasks(engine, now=NOW)
        return task["id"], store.claim_task(engine, task["id"], now=NOW)["lease_token"]

    task = claim(old)
    with pytest.raises(ValueError, match="unsettled minute"):
        runner.sync_machine_daily(engine, profile, usage_day=day, reader=source, now=NOW)
    assert store.complete_task(engine, *task, minutes, now=NOW)
    runner.sync_machine_daily(engine, profile, usage_day=day, reader=source, now=NOW)
    with engine.connect() as c:
        before = c.execute(select(machines).order_by(machines.c.id)).all()
    with pytest.raises(ValueError, match="cannot add minutes"):
        store.complete_task(engine, *claim(other), minutes, now=NOW)
    with engine.connect() as c:
        assert c.execute(select(machines).order_by(machines.c.id)).all() == before


def test_native_daily_refuses_empty_bills_or_unaccounted_id_and_defaults_to_beijing_d_minus_three(configured):
    engine, profile, _ = configured
    source = Mock(spec=tencent.TencentReader)
    # UTC Nov 24 16:00 is already Nov 25 in Beijing.
    now = datetime(2026, 11, 24, 16)
    day = date(2026, 11, 22)
    source.billing_candidates.return_value = []
    with pytest.raises(ValueError, match="inventory"):
        runner.sync_machine_daily(engine, profile, dry_run=True, now=now, reader=source)
    assert [call.args[0] for call in source.billing_candidates.call_args_list] == [
        date(2026, 11, i) for i in (21, 22, 23)
    ]
    source.machine_daily.assert_not_called()
    source.billing_candidates.return_value = [candidate(day)]
    source.machine_daily.return_value = {}
    with pytest.raises(ValueError, match="identity"):
        runner.sync_machine_daily(engine, profile, dry_run=True, now=now, reader=source)
    with pytest.raises(ValueError, match="requires an explicit"):
        runner.sync_machine_daily(engine, profile, bill_days=[day], dry_run=True, now=now, reader=source)
    for invalid in (date(2026, 11, 25), date(2026, 11, 14)):
        with pytest.raises(ValueError, match="completed Beijing usage day"):
            runner.sync_machine_daily(engine, profile, usage_day=invalid, dry_run=True, now=now, reader=source)
    with pytest.raises(ValueError, match="BillDays"):
        runner.sync_machine_daily(engine, profile, usage_day=day, bill_days=[date(2026, 11, 26)],
                                  dry_run=True, now=now, reader=source)


@pytest.mark.parametrize("dry_run", [False, True])
def test_native_daily_rejects_an_all_missing_day_without_replacing_legacy_facts(configured, dry_run):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=3)
    cvm = candidate(day)
    identity = (cvm["region"], cvm["cluster_id"], cvm["machine_id"])
    store.seed_billed_machines(engine, day, [cvm], now=NOW)
    source = Mock(spec=tencent.TencentReader)
    source.billing_candidates.return_value = [cvm]
    source.machine_daily.return_value = {identity: {"cpu": None, "memory": None}}

    with engine.connect() as c:
        before = c.execute(select(machines)).one()
    with pytest.raises(ValueError, match="no CPU or memory readings"):
        runner.sync_machine_daily(engine, profile, usage_day=day, reader=source, dry_run=dry_run, now=NOW)
    with engine.connect() as c:
        assert c.execute(select(machines)).one() == before

    source.machine_daily.return_value[identity]["cpu"] = 0.0
    report = runner.sync_machine_daily(engine, profile, usage_day=day, reader=source, dry_run=dry_run, now=NOW)
    assert report["observed"] == {"cpu": 1, "memory": 0}
    assert report["missing"] == {"cpu": 0, "memory": 1}
    assert report["verified_rows"] == (0 if dry_run else 1)


@pytest.mark.parametrize("configured", [{"cvm": 32, "tke_native": 4}], indirect=True)
def test_split_machine_replay_plans_cvm_while_older_native_day_is_closed(configured):
    engine, profile, _ = configured
    old_day = NOW.date() - timedelta(days=8)
    recent_day = NOW.date() - timedelta(days=2)

    def call(service, action, region, params):
        if service != "billing":
            return api_call(service, action, region, params)
        day = params["BeginTime"][:10]
        rows = [bill(params["BusinessCode"], BillDay=f"{day} 00:00:00",
                     FeeBeginTime=f"{day} 12:00:00", FeeEndTime=f"{day} 12:30:00")]
        return {"DetailSet": rows, "Total": 1}

    reader = tencent.TencentReader(profile, call=call, sleep=lambda _: None)
    for expected in ((1, 2), (0, 0)):
        result = runner.plan_machines(engine, profile, bill_days=[old_day, recent_day], now=NOW, reader=reader)
        assert [day["planned"] for day in result["days"]] == list(expected)
        assert [day["horizon_gaps"] for day in result["days"]] == [1, 0]
        assert not any(day["errors"] for day in result["days"])
    registered = store.load_state(engine)["contracts"]
    for kind, days in (("cvm", 32), ("tke_native", 4), ("pod", 14)):
        assert {entry["verified_horizon_seconds"] for entry in registered[kind].values()} == {days * 86400}
        if kind != "pod":
            assert {entry["evidence_reference"] for entry in registered[kind].values()} == {f"offline evidence: {kind}"}
    with engine.connect() as connection:
        rows = connection.execute(select(tasks)).mappings().all()
    assert len(rows) == 3
    assert sorted((policy.usage_date(row["window_start"]), row["payload_json"]["resource_class"],
                   row["deadline_at"] - row["window_start"]) for row in rows) == [
        (old_day, "cvm", timedelta(days=32, hours=-1)),
        (recent_day, "cvm", timedelta(days=32, hours=-1)),
        (recent_day, "tke_native", timedelta(days=4, hours=-1)),
    ]


@pytest.mark.parametrize("configured", [{"cvm": 32, "tke_native": 4}], indirect=True)
def test_billed_machine_days_present_even_when_minute_replay_is_closed(configured):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=6)
    start = policy.day_start(day)
    cvm = candidate(day)
    node = {**cvm, "machine_id": "np-brief", "cluster_id": profile["cluster_id"],
            "resource_class": "tke_native", "observed_until": start + timedelta(minutes=10)}
    source = Mock(stats={})
    source.billing_candidates.return_value = [cvm, node, node]
    for count in (1, 0):
        result = runner.plan_machines(engine, profile, bill_day=day, now=NOW, reader=source)
        report, = result["days"]
        assert report["planned"] == count and result["billed_machine_days"] == {str(day): 2}
        assert result["billed_complete_minutes"] == {str(day): 30 + 10}
        with engine.connect() as conn:
            assert conn.execute(select(machines.c.machine_id, machines.c.cpu_sample_minutes,
                                       machines.c.cpu_peak_percent).order_by(machines.c.machine_id)).all() == [
                ("ins-one", 0, None), ("np-brief", 0, None),
            ]


@pytest.mark.parametrize("configured", [{"cvm": 32, "tke_native": 4}], indirect=True)
def test_replays_the_incident_population_instead_of_only_four_long_lived_machines(configured):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=6)
    start = policy.day_start(day)
    cvms = [{**candidate(day), "machine_id": f"ins-{i}"} for i in range(4)]
    nodes = [{**candidate(day), "machine_id": f"np-{i}", "cluster_id": profile["cluster_id"],
              "resource_class": "tke_native", "observed_until": start + timedelta(minutes=10)} for i in range(441)]
    source = Mock(stats={})
    source.billing_candidates.return_value = [*cvms, *nodes, *nodes]
    for planned in (4, 0):
        result = runner.plan_machines(engine, profile, bill_day=day, now=NOW, reader=source)
        assert result["billed_machine_days"] == {str(day): 445}
        assert result["billed_complete_minutes"] == {str(day): 4 * 30 + 441 * 10}
        assert result["days"][0]["planned"] == planned
        with engine.connect() as conn:
            rows = {row.machine_id: row for row in conn.execute(select(machines))}
        assert set(rows) == {row["machine_id"] for row in [*nodes, *cvms]}
        assert len(rows) == 445
        assert all(row.cpu_sample_minutes == 0 and row.cpu_peak_percent is None for row in rows.values())


def test_short_billed_machine_keeps_all_ten_minutes_and_true_zero(configured):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=1)
    start = policy.day_start(day) + timedelta(minutes=2)
    end = start + timedelta(minutes=10)
    node = {**candidate(day), "machine_id": "np-short", "cluster_id": profile["cluster_id"],
            "resource_class": "tke_native", "observed_from": start, "observed_until": end}
    other = {**node, "machine_id": "np-missing"}
    source = Mock(stats={})
    source.billing_candidates.return_value = [node, other, node]
    source.window.return_value = [
        {"entity": "np-short", "metric": metric, "timestamp": start + timedelta(minutes=i),
         "value": 0 if metric == "cpu" else i, "unit": "percent"}
        for i in range(10) for metric in ("cpu", "memory")
    ]
    plan = runner.plan_machines(engine, profile, bill_day=day, now=NOW, reader=source)
    assert plan["billed_machine_days"] == {str(day): 2}
    assert plan["billed_complete_minutes"] == {str(day): 20}
    result = runner.collect_machine_backfill(engine, profile, [day], now=NOW, reader=source)
    assert (result["done"], result["retry"]) == (1, 1)
    with engine.connect() as conn:
        rows = {row.machine_id: row for row in conn.execute(select(machines))}
    assert set(rows) == {"np-short", "np-missing"}
    short = rows["np-short"]
    assert (short.cpu_sample_minutes, short.cpu_percent_sum, short.cpu_peak_percent) == (10, 0, 0)
    assert (short.memory_sample_minutes, short.memory_percent_sum, short.memory_peak_percent) == (10, 45, 9)
    assert rows["np-missing"].cpu_sample_minutes == 0 and rows["np-missing"].cpu_peak_percent is None


def test_billed_time_and_observed_minutes_reconcile_per_machine_and_day(configured):
    engine, profile, _ = configured
    second = NOW.date() - timedelta(days=2)
    first = second - timedelta(days=1)
    midnight = policy.day_start(second)
    base = {**candidate(first), "resource_class": "tke_native", "cluster_id": profile["cluster_id"]}
    across = {**base, "machine_id": "np-across", "observed_from": midnight - timedelta(minutes=6, seconds=25),
              "observed_until": midnight + timedelta(minutes=4, seconds=30)}
    duplicate = {**across, "observed_from": midnight - timedelta(minutes=3)}
    later = {**across, "observed_from": midnight + timedelta(minutes=8),
             "observed_until": midnight + timedelta(minutes=10)}
    subminute = {**base, "machine_id": "np-seconds", "observed_from": midnight + timedelta(seconds=10),
                 "observed_until": midnight + timedelta(seconds=42)}
    source = Mock(stats={})
    source.billing_candidates.side_effect = lambda day, **_: (
        [across, subminute] if day == first else [duplicate, later]
    )

    def monitor(start, end, targets):
        return [{"entity": t["machine_id"], "metric": metric, "timestamp": start + timedelta(minutes=i),
                 "value": 20, "unit": "percent"}
                for t in targets for metric in ("cpu", "memory")
                for i in range((end - start) // timedelta(minutes=1) + 1)]

    source.window.side_effect = monitor
    report = runner.plan_machines(engine, profile, bill_days=[first, second], now=NOW, reader=source)
    assert report["billed_machine_days"] == {str(first): 1, str(second): 2}
    assert report["billed_complete_minutes"] == {str(first): 6, str(second): 6}
    assert runner.collect_machine_backfill(engine, profile, [first, second], now=NOW, reader=source)["done"] == 2
    assert runner.plan_machines(engine, profile, bill_days=[first, second], now=NOW,
                                reader=source)["billed_complete_minutes"] == report["billed_complete_minutes"]
    assert runner.collect_machine_backfill(engine, profile, [first, second], now=NOW,
                                           reader=source)["selected_ready_tasks"] == 0
    with engine.connect() as conn:
        assert conn.execute(select(machines.c.usage_date, machines.c.machine_id, machines.c.cpu_sample_minutes,
                                   machines.c.memory_sample_minutes, machines.c.cpu_peak_percent)
                            .order_by(machines.c.usage_date, machines.c.machine_id)).all() == [
            (first, "np-across", 6, 6, 20), (second, "np-across", 6, 6, 20),
            (second, "np-seconds", 0, 0, None),
        ]


@pytest.mark.parametrize(
    ("days_later", "first_day_offset"), [(0, -10), (365, 1)],
    ids=["configured-start", "retention"],
)
def test_billed_inventory_clips_to_first_allowed_usage_day(configured, days_later, first_day_offset):
    engine, profile, _ = configured
    now = NOW + timedelta(days=days_later)
    store.maintain(engine, now=now)
    day = NOW.date() + timedelta(days=first_day_offset)
    midnight = policy.day_start(day)
    source = Mock(stats={})
    source.billing_candidates.return_value = [{
        **candidate(day),
        "observed_from": midnight - timedelta(minutes=5),
        "observed_until": midnight + timedelta(minutes=7),
    }]

    result = runner.plan_machines(engine, profile, bill_day=day, now=now, reader=source)

    assert result["billed_machine_days"] == {str(day): 1}
    assert result["billed_complete_minutes"] == {str(day): 7}
    with engine.connect() as conn:
        assert conn.execute(select(machines.c.usage_date)).scalars().all() == [day]


def test_historical_plan_dispatch_consume_is_idempotent(configured):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=5)
    reader = Mock(stats={"calls": 1})
    reader.billing_candidates.return_value = [candidate(day)]
    for expected in (1, 0):
        result = runner.plan_machines(engine, profile, bill_day=day, now=NOW, reader=reader)
        assert result["days"][0]["planned"] == expected
    producer = Mock()
    assert runner.dispatch(engine, profile, producer, now=NOW)["sent"] == 1
    message = producer.publish.call_args.args[0]
    start = policy.day_start(day)
    reader.window.return_value = [
        {
            "entity": "ins-one",
            "metric": metric,
            "timestamp": start + timedelta(minutes=i),
            "value": 25,
            "unit": "percent",
        }
        for i in range(30)
        for metric in ("cpu", "memory")
    ]
    consumer = Mock()
    consumer.poll.side_effect = [{0: [Mock(value=json.dumps(message).encode())]}, {}]
    assert runner.consume(engine, profile, consumer, reader=reader, now=NOW)["done"] == 1
    consumer.commit.assert_called_once()
    assert runner.work_one(engine, profile, message["task_id"], now=NOW, reader=reader) == "ignored"
    with engine.connect() as c:
        row = c.execute(select(machines)).mappings().one()
        assert row["machine_id"] == "ins-one" and row["usage_date"] == day
        assert row["cpu_percent_sum"] == 750 and row["cpu_sample_minutes"] == 30
        assert row["cpu_peak_percent"] == 25
    # Query tasks are short-lived; their expiry never deletes a machine fact.
    store.maintain(engine, now=NOW + timedelta(days=20))
    with engine.connect() as c:
        assert c.execute(select(machines)).first() is not None
        assert c.execute(select(tasks)).first() is None


def test_late_bill_partition_enqueues_prior_usage_day_and_replay_is_idempotent(configured):
    engine, profile, _ = configured
    bill_day = NOW.date() - timedelta(days=3)
    usage_day = bill_day - timedelta(days=1)
    midnight = policy.day_start(bill_day)
    reader = Mock(stats={})
    fee = {
        **candidate(usage_day),
        "observed_from": midnight - timedelta(minutes=10),
        "observed_until": midnight + timedelta(minutes=10),
    }
    reader.billing_candidates.side_effect = lambda day, **_: [fee] if day == bill_day else []

    for expected in (2, 0):
        result = runner.plan_machines(engine, profile, now=NOW, reader=reader)
        assert sum(day["planned"] for day in result["days"]) == expected
    with engine.connect() as connection:
        assert connection.execute(
            select(tasks.c.window_start, tasks.c.window_end).order_by(tasks.c.window_start)
        ).all() == [
            (midnight - timedelta(minutes=10), midnight),
            (midnight, midnight + timedelta(minutes=10)),
        ]


@pytest.mark.parametrize("revision", ["interval_extension", "overlap"])
def test_machine_bill_revision_deduplicates_unchanged_windows_and_isolates_conflicts(
    configured, revision
):
    engine, profile, _ = configured
    reader = Mock(stats={})
    reader.billing_candidates.side_effect = lambda day, **_: [candidate(day)]
    assert all(
        day["planned"] == 1
        for day in runner.plan_machines(engine, profile, now=NOW, reader=reader)["days"]
    )

    def revised_candidates(day, **_):
        original = candidate(day)
        revised = {**original}
        if revision == "interval_extension":
            revised["observed_until"] += timedelta(minutes=30)
        else:
            revised["observed_from"] += timedelta(minutes=1)
            revised["observed_until"] -= timedelta(minutes=1)
        return [revised, {**original, "machine_id": "ins-unaffected"}]

    reader.billing_candidates.side_effect = revised_candidates
    result = runner.plan_machines(engine, profile, now=NOW, reader=reader)
    assert len(result["days"]) == 2
    for day in result["days"]:
        if revision == "interval_extension":
            assert day["planned"] == 2 and not day["errors"]
        else:
            assert day["planned"] == 1 and len(day["errors"]) == 1
            error = day["errors"][0]
            assert error["machine_id"] == "ins-one" and error["region"] == "ap-beijing"
            assert "overlapping" in error["error"]
    with engine.connect() as connection:
        rows = connection.execute(select(tasks)).mappings().all()
        assert len(rows) == (6 if revision == "interval_extension" else 4)
        tails = [row for row in rows if row["window_start"].minute == 30]
        assert len(tails) == (2 if revision == "interval_extension" else 0)
        assert all(row["payload_json"]["machine_id"] == "ins-one" for row in tails)
        assert all(row["window_end"] - row["window_start"] == timedelta(minutes=30) for row in rows)


def test_cross_bill_day_replay_only_enqueues_uncovered_tail(configured):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=4)
    next_day = day + timedelta(days=1)
    start = policy.day_start(day)
    charges = {
        str(day): bill(BillDay=str(day), FeeBeginTime=f"{day} 00:00:00", FeeEndTime=f"{day} 00:10:00"),
        str(next_day): bill(BillDay=str(next_day), FeeBeginTime=f"{day} 00:05:00", FeeEndTime=f"{day} 00:25:00"),
    }

    def call(service, action, region, params):
        if service != "billing":
            return api_call(service, action, region, params)
        rows = [charges[params["BeginTime"][:10]]] if params["BusinessCode"] == "p_cvm" else []
        return {"DetailSet": rows, "Total": len(rows)}

    reader = tencent.TencentReader(profile, call=call, sleep=Mock())
    for bill_days, expected in (([day], 1), ([day, next_day], 1), ([day, next_day], 0)):
        result = runner.plan_machines(engine, profile, bill_days=bill_days, now=NOW, reader=reader)
        report, = result["days"]
        assert report["planned"] == expected and not report["errors"]
    with engine.connect() as connection:
        rows = connection.execute(select(tasks).order_by(tasks.c.window_start)).mappings().all()
    tail, end = start + timedelta(minutes=10), start + timedelta(minutes=25)
    assert [(row["window_start"], row["window_end"]) for row in rows] == [(start, tail), (tail, end)]
    assert [row["status"] for row in rows] == ["pending", "pending"]
    assert [row["payload_json"]["intervals"] for row in rows] == [
        [[start.isoformat(), tail.isoformat()]], [[tail.isoformat(), end.isoformat()]],
    ]


def test_machine_replay_scans_both_billing_products_and_writes_only_the_selected_day(configured):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=4)
    next_day = day + timedelta(days=1)
    previous_day = day - timedelta(days=1)
    calls = []

    def sdk(service, action, region, params):
        if service != "billing":
            return api_call(service, action, region, params)
        product = params["BusinessCode"]
        calls.append(product)
        assert params["BeginTime"] == f"{next_day} 00:00:00"
        row = bill(product, BillDay=f"{next_day} 00:00:00", FeeBeginTime=f"{previous_day} 23:30:00",
                   FeeEndTime=f"{next_day} 00:30:00")
        return {"DetailSet": [row], "Total": 1}

    source = tencent.TencentReader(profile, call=sdk, sleep=Mock())
    scope = {"bill_days": [next_day], "usage_day": day}
    assert runner.plan_machines(engine, profile, now=NOW, reader=source, dry_run=True, **scope)["days"][0]["planned"] == 2
    with engine.connect() as connection:
        assert connection.execute(select(tasks)).first() is None
    for planned in (2, 0):
        result = runner.plan_machines(engine, profile, now=NOW, reader=source, **scope)
        assert result["days"] == [{"usage_date": str(day), "candidates": 2, "planned": planned,
                                   "horizon_gaps": 0, "errors": []}]
        assert not result["deferred"]
    start = policy.day_start(day)
    with engine.connect() as connection:
        rows = connection.execute(select(tasks)).mappings().all()
    assert {(row["window_start"], row["window_end"]) for row in rows} == {(start, policy.day_start(next_day))}
    assert {row["payload_json"]["resource_class"] for row in rows} == {"cvm", "tke_native"}
    assert calls == ["p_cvm", "p_011691"] * 3


def test_cli_rejects_retired_machine_class_selector():
    parser = cli.build_parser()
    with pytest.raises(SystemExit, match="2"):
        parser.parse_args(["sync-tencent-utilization", "--profile", "test.json", "--resource-class", "cvm"])


def test_machine_day_cutover_retains_facts_and_supersedes_unfinished_legacy_windows(configured):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=5)
    target = {**candidate(day), "kind": "machine"}
    start = target["observed_from"]
    a, b, d, e = [start + timedelta(minutes=i) for i in (30, 60, 120, 150)]
    store.enqueue_windows(engine, [(target, start, a), (target, a, b), (target, d, e)], now=NOW)
    old = sorted(store.due_tasks(engine, now=NOW), key=lambda task: task["window_start"])
    reader = Mock(stats={})

    def read(left, right, _targets):
        stamps = [left + timedelta(minutes=i) for i in range((right - left) // timedelta(minutes=1))]
        return [{"entity": "ins-one", "metric": metric, "timestamp": stamp,
                 "value": 25 if stamp < b else 90 if stamp < d else 0, "unit": "percent"}
                for stamp in stamps for metric in ("cpu", "memory")]

    reader.window.side_effect = read
    assert runner.work_one(engine, profile, old[1]["id"], now=NOW, reader=reader) == "done"
    old_lease = store.claim_task(engine, old[0]["id"], now=NOW)
    reader.billing_candidates.return_value = [
        {**target, "observed_until": b}, {**target, "observed_from": d, "observed_until": e},
    ]
    for expected in (1, 0):
        report, = runner.plan_machines(engine, profile, reader=reader, now=NOW, bill_day=day)["days"]
        assert (report["candidates"], report["planned"], report["errors"]) == (1, expected, [])
    with engine.connect() as conn:
        assert conn.execute(select(machines.c.cpu_sample_minutes)).scalar_one() == 30
    assert not store.complete_task(engine, old_lease["id"], old_lease["lease_token"], {}, now=NOW)
    assert runner.work_one(engine, profile, old[2]["id"], now=NOW, reader=reader) == "ignored"
    day_task, = store.due_tasks(engine, now=NOW)
    assert day_task["payload_json"]["intervals"] == [[start.isoformat(), a.isoformat()],
                                                      [d.isoformat(), e.isoformat()]]
    with engine.connect() as conn:
        assert dict(conn.execute(select(tasks.c.id, tasks.c.status)).all()) == {
            old[1]["id"]: "done", day_task["id"]: "pending",
        }
    before_failure = reader.window.call_count
    reader.window.side_effect = RuntimeError("source failed after reading a chunk")
    assert runner.work_one(engine, profile, day_task["id"], now=NOW, reader=reader) == "retry"
    with engine.connect() as conn:
        assert conn.execute(select(machines.c.cpu_sample_minutes)).scalar_one() == 30
    reader.window.side_effect = read
    retry_at = NOW + policy.RETRY_INTERVAL
    assert runner.work_one(engine, profile, day_task["id"], now=retry_at, reader=reader) == "done"
    assert runner.work_one(engine, profile, day_task["id"], now=retry_at, reader=reader) == "ignored"
    assert reader.window.call_count == before_failure + 2
    assert reader.window.call_args.args[:2] == (start, e)
    assert store.load_state(engine)["retained_rows"] == 3
    with engine.connect() as conn:
        row = conn.execute(select(machines)).mappings().one()
        for metric in ("cpu", "memory"):
            assert (row[f"{metric}_sample_minutes"], row[f"{metric}_percent_sum"],
                    row[f"{metric}_peak_percent"]) == (90, 1500, 25)


@pytest.mark.parametrize("conflict", ["partial_legacy", "changed_day_contract"])
def test_machine_day_rejects_conflicting_checkpoints(configured, conflict):
    engine, _, _ = configured
    target = {**candidate(NOW.date() - timedelta(days=5)), "kind": "machine"}
    start, end = target["observed_from"], target["observed_until"]
    if conflict == "partial_legacy":
        store.enqueue_windows(engine, [(target, start, end)], now=NOW)
        start += timedelta(minutes=1)
    else:
        store.enqueue_machine_day(engine, target, [(start, end)], now=NOW)
        task, = store.due_tasks(engine, now=NOW)
        # Model a retained checkpoint with a different contract; the registry is immutable.
        with engine.begin() as connection:
            connection.execute(tasks.update().values(payload_json={
                **task["payload_json"], "contract_version": "stale-contract",
            }))
    before = store.due_tasks(engine, now=NOW)
    with pytest.raises(ValueError, match="overlapping task windows"):
        store.enqueue_machine_day(engine, target, [(start, end + timedelta(minutes=30))], now=NOW)
    assert store.due_tasks(engine, now=NOW) == before
    assert store.load_state(engine)["retained_rows"] == 1


def test_machine_day_with_points_only_in_a_billing_gap_retries(configured, caplog):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=5)
    start = policy.day_start(day)
    first = candidate(day)
    second = {**first, "observed_from": start + timedelta(hours=1),
              "observed_until": start + timedelta(hours=2)}
    reader = Mock(stats={})
    reader.billing_candidates.return_value = [first, second]
    runner.plan_machines(engine, profile, bill_day=day, now=NOW, reader=reader)
    job, = store.due_tasks(engine, now=NOW)
    reader.window.return_value = [{"entity": "ins-one", "metric": "cpu", "unit": "percent",
                                   "timestamp": start + timedelta(minutes=31), "value": 80}]
    assert runner.work_one(engine, profile, job["id"], now=NOW, reader=reader) == "retry"
    assert f"utilization machine task {job['id']} has no eligible observations" in caplog.text
    with engine.connect() as conn:
        assert conn.execute(select(machines.c.cpu_sample_minutes, machines.c.cpu_peak_percent)).one() == (0, None)
        assert conn.execute(select(tasks.c.status)).scalar_one() == "retry"


def test_usage_day_requires_an_explicit_partition(configured):
    engine, profile, _ = configured
    source = Mock()
    with pytest.raises(ValueError, match="explicit BillDay"):
        runner.plan_machines(engine, profile, now=NOW, reader=source, usage_day=NOW.date())
    source.verify_account.assert_not_called()


def test_one_kafka_poll_settles_both_clouds_and_duplicate_reference(configured, monkeypatch):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=3)
    tc = Mock(stats={})
    tc.billing_candidates.return_value = [candidate(day)]
    runner.plan_machines(engine, profile, bill_day=day, now=NOW, reader=tc)
    tc.window.return_value = [{"entity": "ins-one", "metric": "cpu", "timestamp": policy.day_start(day),
                               "unit": "percent", "value": 25}]
    store.plan_ec2_day(engine, day, {"account_id": aws.ACCOUNT_ID, "usage_date": str(day),
                       "latest_usage_end": NOW.replace(tzinfo=UTC).isoformat(),
                       "instances": [{"region": "us-east-1", "instance_id": "i-00000001"}]}, now=NOW)
    ec2 = Mock()
    ec2.daily.return_value = {"i-00000001": {"cpu_avg_percent": 5, "cpu_peak_percent": 9}}
    monkeypatch.setattr(aws, "EC2Reader", lambda: ec2)
    producer = Mock()
    for account in (policy.ACCOUNT_ID, aws.ACCOUNT_ID):
        assert runner.dispatch(engine, profile, producer, now=NOW, account_id=account)["sent"] == 1
    messages = [call.args[0] for call in producer.publish.call_args_list]
    consumer = Mock()
    consumer.poll.side_effect = [{0: [Mock(value=msg) for msg in [*messages, messages[-1]]]}, {}]
    outcome = runner.consume(engine, profile, consumer, now=NOW, reader=tc)
    assert outcome["done"] == 2 and outcome["ignored"] == 1
    tc.window.assert_called_once()
    ec2.daily.assert_called_once_with(day, "us-east-1", ["i-00000001"])
    consumer.commit.assert_called_once()
    with engine.connect() as conn:
        assert conn.execute(select(machines.c.resource_class, machines.c.cpu_percent_sum, machines.c.cpu_sample_minutes,
                                   machines.c.cpu_peak_percent).order_by(machines.c.resource_class)).all() == [
            ("cvm", 25, 1, 25), ("ec2", 5, 0, 9)]


def test_ready_compatible_machine_tasks_share_one_monitor_read(configured):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=5)
    reader = Mock(stats={})
    first = candidate(day)
    reader.billing_candidates.return_value = [first, {**first, "machine_id": "ins-two"}]
    runner.plan_machines(engine, profile, bill_day=day, now=NOW, reader=reader)
    with engine.connect() as connection:
        ids = connection.execute(select(tasks.c.id)).scalars().all()
    start = policy.day_start(day)
    reader.window.return_value = [
        {"entity": entity, "metric": metric, "timestamp": start, "value": 25, "unit": "percent"}
        for entity in ("ins-one", "ins-two")
        for metric in ("cpu", "memory")
    ]
    assert runner.work_batch(engine, profile, ids, now=NOW, reader=reader) == ["done", "done"]
    reader.window.assert_called_once()
    assert len(reader.window.call_args.args[2]) == 2
    with engine.connect() as connection:
        assert len(connection.execute(select(machines)).all()) == 2


@pytest.mark.parametrize("last_read_minutes,expected", [(3, "done"), (5, "fenced")])
def test_machine_batch_claims_each_group_just_before_read(configured, monkeypatch, caplog, last_read_minutes, expected):
    engine, profile, _ = configured
    clock = NOW
    monkeypatch.setattr(store, "database_now", lambda _connection, now=None: now or clock)
    for days_ago in (5, 4):
        day = NOW.date() - timedelta(days=days_ago)
        start = policy.day_start(day)
        target = {**candidate(day), "kind": "machine", "resource_class": "tke_native",
                  "region": profile["cluster_region"], "cluster_id": profile["cluster_id"]}
        store.enqueue_machine_day(engine, target, [(start, start + timedelta(days=1))])
    first, second = sorted(store.due_tasks(engine), key=lambda row: row["window_start"])

    def read(start, _end, targets):
        nonlocal clock
        clock += timedelta(minutes=3 if start == first["window_start"] else last_read_minutes)
        return [{"entity": targets[0]["machine_id"], "metric": "cpu", "timestamp": start,
                 "value": 25, "unit": "percent"}]

    reader = Mock()
    reader.window.side_effect = read
    assert runner.work_batch(engine, profile, [first["id"], second["id"]], reader=reader) == ["done", expected]
    assert reader.window.call_count == 2
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.usage_date).order_by(machines.c.usage_date)).scalars().all() == [
            policy.usage_date(row["window_start"]) for row in ((first, second) if expected == "done" else (first,))
        ]
    assert (f"utilization task {second['id']} result fenced" in caplog.text) == (expected == "fenced")


def test_only_pods_with_a_selector_and_a_positive_request_enqueue(configured):
    engine, profile, _ = configured
    start, end = NOW - timedelta(minutes=30), NOW - timedelta(minutes=20)
    with engine.begin() as connection:
        for uid, node, cpu in (("uid-unresolved", None, 1),
                               ("uid-no-requests", "ins-no-requests", 0),
                               ("uid-healthy", "ins-pod", 1)):
            connection.execute(contexts.insert().values(
                context_key=uid, account_id=profile["account_id"], cluster_id=profile["cluster_id"],
                namespace=profile["namespaces"][0], pod_uid=uid, pod_name=uid, node_instance_id=node,
                cpu_request_cores=cpu, memory_request_bytes=None, labels_json={},
                observed_from=start, observed_until=end, planned_until=start, closed_at=end,
                expires_at=end + timedelta(days=1),
            ))
    assert store.plan_contexts(engine, now=NOW)["planned"] == 1
    assert store.plan_contexts(engine, now=NOW)["planned"] == 0
    with engine.connect() as connection:
        row = connection.execute(select(tasks)).mappings().one()
        assert set(row["payload_json"]) == {"contract_version"}
        assert connection.execute(select(workloads.c.expected_pod_minutes)).scalar_one() == 20
        assert set(connection.execute(select(contexts.c.planned_until)).scalars()) == {end}
        task_id = row["id"]

    def query_window(start, end, targets):
        assert [target["node_instance_id"] for target in targets] == ["ins-pod"]
        return [{"entity": "uid-healthy", "metric": "cpu", "timestamp": start,
                 "value": 0.5, "unit": "absolute"}]

    reader = Mock()
    reader.window.side_effect = query_window
    assert runner.work_one(engine, profile, task_id, now=NOW, reader=reader) == "done"
    reader.window.assert_called_once()
    with engine.connect() as connection:
        result = connection.execute(select(workloads)).mappings().one()
    assert result["expected_pod_minutes"] == 30
    assert result["cpu_matched_pod_minutes"] == 1 and result["memory_matched_pod_minutes"] == 0


@pytest.mark.parametrize("failure", [None, "truncated", "invalid", "network", "truncated_always"])
def test_pod_batch_routes_exact_selectors_and_crops_each_task(configured, failure):
    engine, profile, _ = configured
    now = datetime.now(UTC).replace(tzinfo=None, second=0, microsecond=0)
    bucket = now.replace(minute=now.minute // 10 * 10) - timedelta(minutes=40)
    store.maintain(engine, now=now)
    namespace = profile["namespaces"][0]
    with engine.begin() as connection:
        for i, (name, start, end) in enumerate((("same", 0, 3), ("same", 2, 6), ("third", 4, 8))):
            first, last = (bucket + timedelta(minutes=offset) for offset in (start, end))
            connection.execute(contexts.insert().values(
                context_key=str(i), account_id=profile["account_id"], cluster_id=profile["cluster_id"],
                namespace=namespace, pod_uid=f"uid-{i}", pod_name=name, node_instance_id=f"ins-node{i}",
                cpu_request_cores=1, labels_json={"service": str(i)}, observed_from=first,
                observed_until=last, planned_until=first, closed_at=last, expires_at=now + timedelta(days=1),
            ))
    assert store.plan_contexts(engine, now=now)["planned"] == 3
    queries = []

    def monitor(service, action, region, params):
        if action != "DescribeStatisticData":
            return api_call(service, action, region, params)
        queries.append(params)
        nodes = next(item["Value"] for item in params["Conditions"] if item["Key"] == "un_instance_id")
        is_batch = len(nodes) > 1
        if is_batch and failure == "network":
            raise TimeoutError("offline network timeout")
        if is_batch and failure == "invalid":
            return {"Period": 300, "Data": []}
        samples = []
        for name, node, offset, value in (("same", 0, 1, 0), ("same", 1, 2, .5), ("same", 0, 3, 10),
                                          ("third", 0, 1, 25), ("third", 2, 3, 50)):
            stamp = (bucket + timedelta(minutes=offset)).replace(tzinfo=UTC)
            if not is_batch and (
                f"ins-node{node}" not in nodes or name == "third"
                or not datetime.fromisoformat(params["StartTime"]) <= stamp <= datetime.fromisoformat(params["EndTime"])
            ):
                continue
            dims = {"namespace": namespace, "pod_name": name, "un_instance_id": f"ins-node{node}",
                    "tke_cluster_instance_id": profile["cluster_id"]}
            samples.append({"Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()],
                            "Values": [{"Timestamp": stamp.timestamp(), "Value": value}]})
        has_more = failure == "truncated_always" or (is_batch and failure == "truncated")
        return {"Period": 60, "HasMore": has_more, "Data": [
            {"MetricName": tencent.ALLOWED_METRICS["pod"]["cpu"], "Points": samples}]}

    reader = tencent.TencentReader(profile, call=monitor, sleep=Mock())
    with engine.connect() as connection:
        ids = connection.execute(select(tasks.c.id).order_by(tasks.c.window_start)).scalars().all()
    no_results = failure in {"network", "truncated_always"}
    expected = ["retry"] * 3 if no_results else ["done", "done", "retry"]
    assert runner.work_batch(engine, profile, ids, now=now, reader=reader) == expected
    assert len(queries) == (4 if failure in {"truncated", "invalid", "truncated_always"} else 1)
    query = queries[0]
    conditions = {item["Key"]: item["Value"] for item in query["Conditions"]}
    assert conditions == {"tke_cluster_instance_id": [profile["cluster_id"]], "namespace": [namespace],
                          "pod_name": ["same", "third"], "un_instance_id": ["ins-node0", "ins-node1", "ins-node2"]}
    with engine.connect() as connection:
        assert connection.execute(select(tasks.c.status).order_by(tasks.c.window_start)).scalars().all() == expected
        facts = {row.labels_json["service"]: (row.cpu_used, row.cpu_matched_pod_minutes, row.expected_pod_minutes)
                 for row in connection.execute(select(workloads))}
    assert facts == ({} if no_results else {"0": (0, 1, 3), "1": (30, 1, 4)})


def test_pod_batch_salvages_eligible_tail_when_oldest_start_expires(configured, monkeypatch):
    engine, old, path = configured
    read_at = datetime.now(UTC).replace(tzinfo=None, second=0, microsecond=0)
    bucket = read_at.replace(minute=read_at.minute // 10 * 10) - timedelta(minutes=30)
    claim_at = read_at - timedelta(minutes=2)
    start_date = NOW.date() - timedelta(days=10)
    raw = json.loads(path.read_text())
    margin = 60
    raw["measurement"]["pod_replay_window"] = {
        "verified_horizon_seconds": int((read_at - bucket).total_seconds()),
        "safety_margin_seconds": margin,
    }
    path.write_text(json.dumps(raw))
    profile = tencent.load_profile(str(path))
    store.configure(engine, {**old, "pod_collection_enabled": False}, start_date=start_date,
                    enabled=True, now=claim_at)
    store.configure(engine, profile, start_date=start_date, enabled=True, now=claim_at)
    store.maintain(engine, now=claim_at)
    namespace = profile["namespaces"][0]
    with engine.begin() as connection:
        for index, offset in enumerate((0, 5)):
            first = bucket + timedelta(minutes=offset)
            last = bucket + timedelta(minutes=10)
            connection.execute(contexts.insert().values(
                context_key=str(index), account_id=profile["account_id"], cluster_id=profile["cluster_id"],
                namespace=namespace, pod_uid=f"uid-{index}", pod_name=f"test-{index}",
                node_instance_id=f"ins-node{index}", cpu_request_cores=1, labels_json={"service": str(index)},
                observed_from=first, observed_until=last, planned_until=first, closed_at=last,
                expires_at=read_at + timedelta(days=1),
            ))
    assert store.plan_contexts(engine, now=claim_at)["planned"] == 2
    with engine.connect() as connection:
        pending = connection.execute(select(tasks).order_by(tasks.c.window_start)).mappings().all()
    assert pending[0]["deadline_at"] == read_at - timedelta(minutes=1)
    assert pending[1]["deadline_at"] == read_at + timedelta(minutes=4)

    clock = claim_at
    monkeypatch.setattr(store, "database_now", lambda _connection, now=None: now or clock)
    real_claim = store.claim_task

    def claim(engine, task_id, **kwargs):
        nonlocal clock
        task = real_claim(engine, task_id, **kwargs)
        assert task is not None
        if task_id == pending[1]["id"]:
            clock = read_at  # The oldest lease and replay horizon expire after the claims.
        return task

    monkeypatch.setattr(store, "claim_task", claim)
    queries = []

    def monitor(service, action, region, params):
        if action != "DescribeStatisticData":
            return api_call(service, action, region, params)
        queries.append(params)
        return {"Period": 60, "Data": [{"MetricName": tencent.ALLOWED_METRICS["pod"]["cpu"], "Points": [{
            "Dimensions": [{"Name": item["Key"], "Value": item["Value"][0]} for item in params["Conditions"]],
            "Values": [{"Timestamp": datetime.fromisoformat(params["StartTime"]).timestamp(), "Value": 0.5}],
        }]}]}

    reader = tencent.TencentReader(profile, call=monitor, sleep=Mock())
    assert runner.work_batch(engine, profile, [row["id"] for row in pending], reader=reader) == ["retry", "done"]
    query, = queries
    assert datetime.fromisoformat(query["StartTime"]).replace(tzinfo=None) == pending[1]["window_start"]
    assert {item["Key"]: item["Value"] for item in query["Conditions"]}["pod_name"] == ["test-1"]
    with engine.connect() as connection:
        fact = connection.execute(select(workloads)).mappings().one()
        assert fact["labels_json"] == {"service": "1"}
        assert (fact["expected_pod_minutes"], fact["cpu_used"]) == (5, 30)
        assert connection.execute(select(tasks.c.deadline_at).order_by(tasks.c.window_start)).scalars().all() == [
            row["deadline_at"] for row in pending
        ]


def test_context_split_or_reused_monitor_selector_uses_separate_queries(configured):
    engine, profile, _ = configured
    bucket = NOW - timedelta(minutes=30)
    with engine.begin() as connection:
        for i, (uid, node) in enumerate((("uid-a", "ins-node"), ("uid-a", "ins-other"),
                                        ("uid-b", "ins-node"))):
            start = bucket + timedelta(minutes=2 * i)
            end = start + timedelta(minutes=2)
            connection.execute(contexts.insert().values(
                context_key=f"context-{i}", account_id=profile["account_id"], cluster_id=profile["cluster_id"],
                namespace=profile["namespaces"][0], pod_uid=uid, pod_name="same-name", node_instance_id=node,
                cpu_request_cores=i + 1, memory_request_bytes=None, labels_json={},
                observed_from=start, observed_until=end, planned_until=start, closed_at=end,
                expires_at=end + timedelta(days=1),
            ))
    assert store.plan_contexts(engine, now=NOW)["planned"] == 3
    with engine.connect() as connection:
        ids = connection.execute(select(tasks.c.id).order_by(tasks.c.window_start)).scalars().all()

    def points(start, end, targets):
        observed, = targets  # No duplicate UID or selector can cross a query boundary.
        return [{"entity": observed["pod_uid"], "metric": "cpu", "timestamp": start,
                 "value": 1, "unit": "absolute"}]

    reader = Mock()
    reader.window.side_effect = points
    assert runner.work_batch(engine, profile, ids, now=NOW, reader=reader) == ["done"] * 3
    assert reader.window.call_count == 3
    with engine.connect() as connection:
        row = connection.execute(select(workloads)).mappings().one()
    assert (row["cpu_used"], row["cpu_requested"], row["expected_pod_minutes"]) == (180, 360, 6)


def test_pod_off_keeps_old_work_replayable_and_settles_only_confirmed_tail(configured):
    engine, profile, _ = configured
    start = NOW - timedelta(minutes=30)
    planned_end = start + timedelta(minutes=10)
    with engine.begin() as connection:
        connection.execute(contexts.insert().values(
            context_key="cutoff", account_id=profile["account_id"], cluster_id=profile["cluster_id"],
            namespace=profile["namespaces"][0], pod_uid="uid-test", pod_name="test",
            node_instance_id="ins-pod", cpu_request_cores=1, memory_request_bytes=1024, labels_json={},
            observed_from=start, observed_until=planned_end, planned_until=start,
            expires_at=NOW + timedelta(days=1),
        ))
    assert store.plan_contexts(engine, now=NOW)["planned"] == 1
    with engine.begin() as connection:
        connection.execute(contexts.update().values(observed_until=planned_end + timedelta(minutes=3)))
        task_id = connection.execute(select(tasks.c.id)).scalar_one()
    off = {**profile, "pod_collection_enabled": False}
    stopped = NOW + timedelta(seconds=1)
    store.configure(engine, off, start_date=NOW.date() - timedelta(days=10), enabled=True, now=stopped)
    assert store.plan_contexts(engine, now=stopped)["planned"] == 0
    reader = Mock()
    reader.window.return_value = [{"entity": "uid-test", "metric": "cpu", "timestamp": start,
                                   "value": 0.5, "unit": "absolute"}]
    assert runner.work_one(engine, off, task_id, now=stopped, reader=reader) == "done"
    store.maintain(engine, now=stopped)
    with engine.connect() as connection:
        result = connection.execute(select(workloads)).mappings().one()
        assert result["expected_pod_minutes"] == 13
        assert result["cpu_matched_pod_minutes"] == 1
        assert connection.execute(select(contexts.c.id)).first() is None
    assert runner.work_one(engine, off, task_id, now=stopped, reader=reader) == "ignored"
    reader.window.assert_called_once()


def test_live_consumer_cannot_apply_old_pod_scale_to_new_contract(configured, monkeypatch):
    engine, old, path = configured
    raw = json.loads(path.read_text())
    raw["measurement"]["source_scales"]["pod"]["memory"] = 1048576
    path.write_text(json.dumps(raw))
    new = tencent.load_profile(str(path))
    assert new["pod_contract_version"] != old["pod_contract_version"]
    # Keep the fake provider window inside the real reader's replay horizon.
    base = datetime.now(UTC).replace(tzinfo=None, second=0, microsecond=0) - timedelta(hours=1)
    cutover = base + timedelta(minutes=1)
    ready = cutover + timedelta(minutes=12)
    window_end = cutover + timedelta(minutes=1)
    start_date = NOW.date() - timedelta(days=10)
    clock = [base]
    monkeypatch.setattr(store, "database_now", lambda _connection, now=None: now or clock[0])
    store.configure(engine, {**old, "pod_collection_enabled": False},
                    start_date=start_date, enabled=True, now=base)
    store.maintain(engine, now=base)
    pod_queries = []

    def sdk(_reader, service, action, region, query):
        if action != "DescribeStatisticData":
            return api_call(service, action, region, query)
        pod_queries.append(action)
        return {"Period": 60, "Data": [{
            "MetricName": tencent.ALLOWED_METRICS["pod"]["memory"],
            "Points": [{
                "Dimensions": [{"Name": d["Key"], "Value": d["Value"][0]} for d in query["Conditions"]],
                "Values": [{"Timestamp": datetime.fromisoformat(query["StartTime"]).timestamp(), "Value": 1}],
            }],
        }]}

    monkeypatch.setattr(tencent.TencentReader, "_sdk_call", sdk)

    def reopen_after_reader_setup(**_):
        store.configure(engine, new, start_date=start_date, enabled=True, now=cutover)
        with engine.begin() as connection:
            connection.execute(contexts.insert().values(
                context_key="new-context", account_id=new["account_id"], cluster_id=new["cluster_id"],
                namespace=new["namespaces"][0], pod_uid="uid-new", pod_name="pod-new", node_instance_id="ins-pod",
                cpu_request_cores=1, memory_request_bytes=2**21, labels_json={},
                observed_from=cutover, observed_until=window_end, planned_until=cutover, closed_at=window_end,
                expires_at=cutover + timedelta(days=1),
            ))
        clock[0] = ready
        assert store.plan_contexts(engine)["planned"] == 1
        with engine.connect() as connection:
            task = connection.execute(select(tasks)).mappings().one()
        assert task["payload_json"]["contract_version"] == new["pod_contract_version"]
        return {0: [Mock(value={"task_id": task["id"]})]}

    consumer = Mock()
    consumer.poll.side_effect = reopen_after_reader_setup

    def check_retry_before_ack():
        with engine.connect() as connection:
            assert connection.execute(select(tasks.c.status)).scalar_one() == "retry"
            assert connection.execute(select(workloads)).first() is None

    consumer.commit.side_effect = check_retry_before_ack
    assert runner.consume(engine, new, consumer, max_messages=1)["retry"] == 1
    consumer.commit.assert_called_once()
    assert not pod_queries

    with engine.connect() as connection:
        task_id = connection.execute(select(tasks.c.id)).scalar_one()
    clock[0] += policy.RETRY_INTERVAL
    assert runner.work_one(engine, new, task_id) == "done"
    with engine.connect() as connection:
        row = connection.execute(select(workloads)).mappings().one()
    assert pod_queries and row["memory_used"] == 1048576 * 60
    assert row["expected_pod_minutes"] == row["memory_matched_pod_minutes"] == 1


def test_oversized_multi_partition_poll_is_chunked_before_ack(configured):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=5)
    reader = Mock(stats={})
    reader.billing_candidates.return_value = [
        {**candidate(day), "machine_id": f"ins-{index}"} for index in range(23)
    ]
    runner.plan_machines(engine, profile, bill_day=day, now=NOW, reader=reader)
    with engine.connect() as connection:
        ids = connection.execute(select(tasks.c.id)).scalars().all()
    start = policy.day_start(day)
    reader.window.return_value = [
        {"entity": f"ins-{index}", "metric": metric, "timestamp": start,
         "value": 25, "unit": "percent"}
        for index in range(23) for metric in ("cpu", "memory")
    ]
    consumer = Mock()
    consumer.poll.side_effect = [{
        partition: [Mock(value={"task_id": key}) for key in ids[partition::3]]
        for partition in range(3)
    }]

    def check_durable_before_ack():
        with engine.connect() as connection:
            assert set(connection.execute(select(tasks.c.status)).scalars()) == {"done"}
            assert len(connection.execute(select(machines)).all()) == 23

    consumer.commit.side_effect = check_durable_before_ack
    result = runner.consume(engine, profile, consumer, max_messages=10, now=NOW, reader=reader)
    assert result["processed"] == result["done"] == 23
    assert [len(call.args[2]) for call in reader.window.call_args_list] == [10, 10, 3]
    consumer.commit.assert_called_once()


@pytest.mark.parametrize("rejection", ["points", "result", "contract"])
def test_per_task_rejection_persists_retry_and_does_not_block_other_tasks(configured, monkeypatch, rejection):
    engine, profile, _ = configured
    day = NOW.date() - timedelta(days=5)
    reader = Mock(stats={})
    first = candidate(day)
    reader.billing_candidates.return_value = [first, {**first, "machine_id": "ins-two"}]
    runner.plan_machines(engine, profile, bill_day=day, now=NOW, reader=reader)
    with engine.connect() as connection:
        rows = connection.execute(select(tasks)).mappings().all()
    if rejection == "contract":
        rejected = next(row for row in rows if row["payload_json"]["machine_id"] == "ins-one")
        with engine.begin() as connection:
            connection.execute(tasks.update().where(tasks.c.id == rejected["id"]).values(
                payload_json={**rejected["payload_json"], "contract_version": "obsolete"}
            ))
    if rejection == "result":
        summarize = runner.summarize_window

        def invalid_result(points, target, start, end):
            values = summarize(points, target, start, end)
            if target["machine_id"] == "ins-one":
                values["cpu_percent_sum"] = -1
            return values

        monkeypatch.setattr(runner, "summarize_window", invalid_result)
    start = policy.day_start(day)
    reader.window.return_value = [
        {"entity": entity, "metric": "cpu", "timestamp": start,
         "value": -1 if rejection == "points" and entity == "ins-one" else 25,
         "unit": "percent"}
        for entity in ("ins-one", "ins-two")
    ]
    consumer = Mock()
    consumer.poll.side_effect = [{0: [Mock(value={"task_id": row["id"]}) for row in rows]}, {}]

    def check_durable_before_ack():
        with engine.connect() as connection:
            assert sorted(connection.execute(select(tasks.c.status)).scalars()) == ["done", "retry"]
            assert connection.execute(select(machines.c.machine_id, machines.c.cpu_sample_minutes)
                                      .order_by(machines.c.machine_id)).all() == [("ins-one", 0), ("ins-two", 1)]

    consumer.commit.side_effect = check_durable_before_ack
    result = runner.consume(engine, profile, consumer, now=NOW, reader=reader)
    assert result["done"] == result["retry"] == 1
    consumer.commit.assert_called_once()


def test_database_failure_prevents_ack(configured, monkeypatch):
    engine, profile, _ = configured
    reader = Mock(stats={})
    day = NOW.date() - timedelta(days=5)
    reader.billing_candidates.return_value = [candidate(day)]
    runner.plan_machines(engine, profile, bill_day=day, now=NOW, reader=reader)
    with engine.connect() as connection:
        task_id = connection.execute(select(tasks.c.id)).scalar_one()
    reader.window.return_value = [{"entity": "ins-one", "metric": "cpu",
                                  "timestamp": policy.day_start(day), "value": 25, "unit": "percent"}]
    monkeypatch.setattr(store, "complete_task", Mock(side_effect=RuntimeError("database down")))
    consumer = Mock()
    consumer.poll.return_value = {0: [Mock(value={"task_id": task_id})]}
    with pytest.raises(RuntimeError, match="database down"):
        runner.consume(engine, profile, consumer, now=NOW, reader=reader)
    consumer.commit.assert_not_called()


@pytest.mark.parametrize("kind,metric", [("cvm", "cpu"), ("tke_native", "memory")])
def test_planner_reports_exhausted_usage_day_after_bill_scan(configured, kind, metric):
    engine, profile, _ = configured
    state = store.load_state(engine)
    state["contracts"][kind][metric]["verified_horizon_seconds"] = 2 * 86400
    profile["contracts"] = state["contracts"]
    with engine.begin() as connection:
        store._save(connection, state)
    reader = Mock(stats={})
    partition = NOW.date() - timedelta(days=1)
    usage_day = NOW.date() - timedelta(days=3)
    reader.billing_candidates.return_value = [{**candidate(usage_day), "resource_class": kind}]
    result = runner.plan_machines(engine, profile, bill_day=partition, now=NOW, reader=reader)
    reader.billing_candidates.assert_called_once_with(partition, merge=False)
    assert result["days"] == [{"usage_date": str(usage_day), "candidates": 1,
                               "horizon_gaps": 1, "planned": 0, "errors": []}]
    with engine.connect() as connection:
        assert connection.execute(select(tasks)).first() is None


def test_configuration_immutable_disable_and_dryrun(configured):
    engine, profile, _ = configured
    result = store.configure(
        engine, profile, start_date=NOW.date() - timedelta(days=10), dry_run=True
    )
    assert result["dry_run"]
    state = store.load_state(engine)
    assert state["contract_version"] == profile["contract_version"]
    assert "expired_tasks" not in state
    assert (
        store.configure(
            engine, profile, start_date=NOW.date() - timedelta(days=10), enabled=False, now=NOW
        )["enabled"]
        is False
    )
    with pytest.raises(ValueError, match="incompatible"):
        store.configure(engine, profile, start_date=NOW.date() - timedelta(days=9), now=NOW)


def test_empty_source_retries_and_invalid_reference_is_acked(configured):
    engine, profile, _ = configured
    reader = Mock(stats={})
    reader.billing_candidates.return_value = [candidate(NOW.date() - timedelta(days=3))]
    runner.plan_machines(engine, profile, now=NOW, reader=reader)
    with engine.connect() as c:
        task = c.execute(select(tasks)).mappings().first()
    reader.window.return_value = []
    assert runner.work_one(engine, profile, task["id"], now=NOW, reader=reader) == "retry"
    consumer = Mock()
    consumer.poll.side_effect = [{0: [Mock(value=b"not-json")]}, {}]
    assert runner.consume(engine, profile, consumer, now=NOW, reader=reader)["invalid"] == 1
    consumer.commit.assert_called_once()


def test_cli_dryrun_does_not_construct_kafka(configured, monkeypatch):
    engine, profile, path = configured
    monkeypatch.setenv("COST_INSIGHT_DB_URL", "sqlite:///:memory:")
    monkeypatch.setattr(cli, "build_engine", lambda settings: engine)
    monkeypatch.setattr(tencent, "load_profile", lambda path: profile)
    monkeypatch.setattr(transport, "Producer", Mock(side_effect=AssertionError("must not connect")))
    assert cli.main(["utilization-dispatch", "--profile", str(path), "--dry-run"]) == 0
    args = cli.build_parser().parse_args(
        ["utilization-worker", "--profile", str(path), "--limit", "2"]
    )
    assert args.limit == 2


@pytest.mark.parametrize("command", ["sync-tencent-utilization", "utilization-probe"])
def test_cli_selects_billing_partition(command):
    parser = cli.build_parser()
    args = parser.parse_args([command, "--profile", "test.json", "--bill-day", "2026-11-01"])
    with pytest.raises(SystemExit) as error:
        parser.parse_args([command, "--profile", "test.json", "--date", "2026-11-01"])
    assert error.value.code == 2
    day = date(2026, 11, 1)
    if command == "utilization-probe":
        assert args.bill_day == day
    else:
        assert args.bill_days == [day]


@pytest.mark.parametrize("extra,day,parts", [
    ([], None, None),
    (["--usage-day", "2026-11-22", "--bill-day", "2026-11-25"], date(2026, 11, 22), [date(2026, 11, 25)]),
])
def test_cli_imports_daily_monitor_values_without_minute_planning(configured, monkeypatch, capsys, extra, day, parts):
    engine, profile, path = configured
    monkeypatch.setenv("COST_INSIGHT_DB_URL", "sqlite:///:memory:")
    monkeypatch.setattr(cli, "build_engine", lambda settings: engine)
    monkeypatch.setattr(tencent, "load_profile", lambda path: profile)
    result = {"observed": {"cpu": 2, "memory": 1}, "verified_rows": 2}
    sync = Mock(return_value=result)
    monkeypatch.setattr(runner, "sync_machine_daily", sync)
    assert cli.main(["sync-tencent-utilization", "--profile", str(path), *extra]) == 0
    sync.assert_called_once_with(engine, profile, dry_run=False, bill_days=parts, usage_day=day)
    assert json.loads(capsys.readouterr().out) == result


def test_machine_backfill_uses_billing_checkpoints_without_a_class_barrier(configured):
    engine, profile, _ = configured
    first, second, excluded = (NOW.date() - timedelta(days=n) for n in (5, 3, 4))
    bills = {day: [candidate(day)] for day in (first, second, excluded)}
    bills[first].extend({**candidate(first), "resource_class": "tke_native",
                         "cluster_id": profile["cluster_id"], "machine_id": node}
                        for node in ("np-one", "np-two"))
    source = Mock(stats={})
    source.billing_candidates.side_effect = lambda day, **_: bills[day]
    plan = runner.plan_machines(engine, profile, bill_days=list(bills), now=NOW, reader=source)
    assert [day["planned"] for day in plan["days"]] == [3, 1, 1]
    with engine.begin() as connection:
        pending = connection.execute(select(tasks.c.id, tasks.c.payload_json)).all()
        native, = (row.id for row in pending if row.payload_json["machine_id"] == "np-one")
        connection.execute(tasks.update().where(tasks.c.id == native).values(
            due_at=NOW - timedelta(minutes=1), dispatched_at=NOW,
        ))

    def read(start, _, targets):
        if any(machine["machine_id"] == "np-one" for machine in targets):
            raise RuntimeError("node monitoring unavailable")
        return [{"entity": machine["machine_id"], "metric": "cpu", "timestamp": start,
                 "value": 0, "unit": "percent"} for machine in targets]

    source.window.side_effect = read
    before = runner.collect_machine_backfill(engine, profile, [second, first], now=NOW,
                                             reader=source, dry_run=True)
    assert before["selected_ready_tasks"] == 4 and before["checkpoint_counts"] == {"pending": 4}
    source.window.assert_not_called()
    report = runner.collect_machine_backfill(engine, profile, [first, second], now=NOW, reader=source)
    assert (report["done"], report["retry"], report["outstanding_tasks"]) == (3, 1, 1)
    assert [tuple(target["machine_id"] for target in call.args[2])
            for call in source.window.call_args_list] == [
        ("np-one", "np-two"), ("np-one",), ("np-two",), ("ins-one",), ("ins-one",),
    ]
    early = runner.collect_machine_backfill(engine, profile, [first, second], now=NOW,
                                            reader=source)
    assert early["selected_ready_tasks"] == 0 and early["outstanding_tasks"] == 1
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.usage_date, machines.c.machine_id,
                                         machines.c.cpu_sample_minutes).order_by(
            machines.c.usage_date, machines.c.machine_id)).all() == [
            (first, "ins-one", 1), (first, "np-one", 0), (first, "np-two", 1),
            (excluded, "ins-one", 0), (second, "ins-one", 1),
        ]
        assert connection.execute(select(tasks.c.status).where(
            tasks.c.window_start == policy.day_start(excluded))).scalar_one() == "pending"

    source.window.side_effect = None
    source.window.return_value = [{"entity": "np-one", "metric": "cpu", "timestamp": policy.day_start(first),
                                   "value": 10, "unit": "percent"}]
    recovered = runner.collect_machine_backfill(engine, profile, [first, second], reader=source,
                                                 now=NOW + policy.RETRY_INTERVAL)
    assert recovered["selected_ready_tasks"] == recovered["done"] == 1
    assert recovered["outstanding_tasks"] == 0


def test_machine_backfill_cli_limits_matching_checkpoints(configured, monkeypatch, capsys):
    engine, profile, path = configured
    day = NOW.date() - timedelta(days=1)
    start = policy.day_start(day)
    end = start + policy.POD_WINDOW
    source = Mock()
    source.billing_candidates.return_value = [candidate(day), {**candidate(day), "machine_id": "ins-two"}]
    runner.plan_machines(engine, profile, bill_day=day, now=NOW, reader=source)
    with engine.begin() as connection:
        connection.execute(contexts.insert().values(
            context_key="pod", account_id=profile["account_id"], cluster_id=profile["cluster_id"],
            namespace=profile["namespaces"][0], pod_uid="uid-pod", pod_name="pod", node_instance_id="ins-pod",
            cpu_request_cores=1, labels_json={}, observed_from=start, observed_until=end,
            planned_until=start, closed_at=end, expires_at=NOW + timedelta(days=1),
        ))
        row = connection.execute(select(tasks)).mappings().first()
        connection.execute(tasks.insert().values(**{**row, "id": "0" * 64, "account_id": "other",
                                                    "due_at": NOW - timedelta(minutes=1)}))
    assert store.plan_contexts(engine, now=NOW)["planned"] == 1
    first, second = (row["id"] for row in store.due_tasks(engine, now=NOW) if row["kind"] == "machine")
    leased = store.claim_task(engine, first, now=NOW)
    point = {"entity": leased["payload_json"]["machine_id"], "metric": "cpu", "timestamp": start,
             "value": 10, "unit": "percent"}
    source.window.return_value = [point]
    monkeypatch.setenv("COST_INSIGHT_DB_URL", "sqlite:///:memory:")
    monkeypatch.setattr(cli, "build_engine", lambda settings: engine)
    monkeypatch.setattr(runner, "_worker_reader", lambda *_: source)
    monkeypatch.setattr(store, "database_now", lambda _connection, now=None: now or leased["lease_until"])
    args = ["utilization-worker", "--profile", str(path), "--machine-usage-day", str(day)]
    with pytest.raises(ValueError, match="bounded machine backfill batch"):
        cli.main([*args, "--limit", "1001"])
    assert cli.main([*args, "--limit", "1"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["selected_ready_tasks"] == 1 and result["outstanding_tasks"] == 1
    assert result["checkpoint_counts"] == {"done": 1, "pending": 1}
    source.window.assert_called_once()
    with engine.connect() as connection:
        statuses = dict(connection.execute(select(tasks.c.id, tasks.c.status)).all())
        pod = connection.execute(select(tasks.c.id).where(tasks.c.kind == "pod")).scalar_one()
    assert statuses == {first: "done", second: "pending", pod: "pending", "0" * 64: "pending"}


@pytest.mark.parametrize("days", [[], [NOW.date()], [date(2026, 11, 1)] * 6])
def test_machine_backfill_rejects_unbounded_or_incomplete_day_selection(configured, days):
    engine, profile, _ = configured
    with pytest.raises(ValueError, match="usage days"):
        runner.collect_machine_backfill(engine, profile, days, now=NOW)


@pytest.mark.parametrize(("dry_run", "pending", "exit_code"), [(True, 0, 0), (False, 2, 2)])
def test_machine_backfill_cli_does_not_open_kafka(configured, monkeypatch, dry_run, pending, exit_code):
    engine, profile, path = configured
    monkeypatch.setenv("COST_INSIGHT_DB_URL", "sqlite:///:memory:")
    monkeypatch.setattr(cli, "build_engine", lambda settings: engine)
    monkeypatch.setattr(tencent, "load_profile", lambda path: profile)
    direct = Mock(return_value={"outstanding_tasks": pending})
    kafka = Mock(side_effect=AssertionError("Kafka is not used for direct replay"))
    monkeypatch.setattr(runner, "collect_machine_backfill", direct)
    monkeypatch.setattr(transport, "consumer", kafka)
    args = ["utilization-worker", "--profile", str(path), "--machine-usage-day", "2026-11-20",
            "--machine-usage-day", "2026-11-21", "--limit", "12"]
    assert cli.main(args + (["--dry-run"] if dry_run else [])) == exit_code
    direct.assert_called_once_with(engine, profile, [date(2026, 11, 20), date(2026, 11, 21)],
                                   limit=12, dry_run=dry_run)
    kafka.assert_not_called()


def test_kafka_transport_requires_tls_and_no_auto_create(monkeypatch):
    for name in (
        "UTILIZATION_KAFKA_BOOTSTRAP_SERVERS",
        "UTILIZATION_KAFKA_USERNAME",
        "UTILIZATION_KAFKA_PASSWORD",
        "UTILIZATION_KAFKA_CA_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError):
        transport._config()
    for key, value in {
        "UTILIZATION_KAFKA_BOOTSTRAP_SERVERS": "cluster-cd-kafka-bootstrap.kafka.svc:9094",
        "UTILIZATION_KAFKA_USERNAME": "offline",
        "UTILIZATION_KAFKA_PASSWORD": "offline-not-a-secret",
        "UTILIZATION_KAFKA_CA_FILE": "/tmp/offline-ca.crt",
    }.items():
        monkeypatch.setenv(key, value)
    assert transport._config()["security_protocol"] == "SASL_SSL"
    import sys

    fake = Mock()
    monkeypatch.setitem(sys.modules, "kafka", fake)
    producer = transport.Producer()
    producer.publish({"task_id": "a" * 64})
    fake.KafkaProducer.return_value.send.return_value.get.assert_called_once_with(timeout=20)
    producer.close()
    transport.consumer()
    assert fake.KafkaConsumer.call_args.kwargs["enable_auto_commit"] is False


def test_renderer_suspended_tencent_jobs_only():
    path = Path(__file__).parents[1] / "scripts/render-utilization-cronjobs.py"
    spec = importlib.util.spec_from_file_location("renderer", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result = module.render(
        "ee-cd", "ghcr.io/example/image:offline", "db", "cloud", "profile", "kafka", "kafka-ca"
    )
    assert len(result["items"]) == 4
    for job in result["items"]:
        assert job["spec"]["suspend"] and job["metadata"]["namespace"] == "ee-cd"
        assert job["spec"]["concurrencyPolicy"] == "Forbid"
    assert "inventory" not in json.dumps(result)
