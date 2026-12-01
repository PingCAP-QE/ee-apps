"""Offline checks for shared day facts, bill-first tasks, fencing and account isolation."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, timedelta
from threading import Barrier

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError

from cost_insight.utilization import aws, policy, store
from cost_insight.utilization.schema import machines, metadata, tasks

DAY = date(2026, 11, 25)
START = policy.day_start(DAY)
END = START + timedelta(days=1)
NOW = END + timedelta(days=2)
AWS = {"account_id": aws.ACCOUNT_ID}
A, B, C = (f"i-{i:08x}" for i in range(3))


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'checkpoints.db'}")
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE cost_job_state(job_name TEXT PRIMARY KEY, watermark_json JSON, updated_at DATETIME)")
    yield engine
    engine.dispose()


def plan(db, *ids, through=END, minutes=None):
    return store.plan_ec2_day(db, DAY, {
        **AWS, "usage_date": str(DAY), "latest_usage_end": through.replace(tzinfo=UTC).isoformat(),
        "instances": [{"region": "us-east-1", "instance_id": i,
                       **({"cpu_sample_minutes": minutes[i]} if minutes is not None else {})} for i in ids],
    }, now=NOW)


def facts(db):
    with db.connect() as conn:
        return conn.execute(select(machines.c.machine_id, machines.c.cpu_percent_sum, machines.c.cpu_sample_minutes,
                                   machines.c.cpu_peak_percent).where(machines.c.account_id == aws.ACCOUNT_ID)
                            .order_by(machines.c.machine_id)).all()


def test_plan_preserves_legacy_population_and_watermark_before_each_successful_remeasurement(db):
    with db.begin() as conn:
        # Pre-rebase EC2: cpu_percent_sum is NOT yet a daily Average.
        conn.execute(machines.insert().values(**AWS, region="us-east-1", machine_id=A, usage_date=DAY,
                     resource_class="ec2", cpu_percent_sum=750, cpu_sample_minutes=20, cpu_peak_percent=80,
                     memory_percent_sum=0, memory_sample_minutes=0))
        previous = {str(DAY): (END + timedelta(hours=1)).replace(tzinfo=UTC).isoformat()}
        conn.exec_driver_sql("INSERT INTO cost_job_state(job_name,watermark_json) VALUES (?,?)",
                             (store.EC2_GUARD, json.dumps(previous)))
    with pytest.raises(ValueError, match="regress"):
        plan(db, A, B)
    with pytest.raises(ValueError, match="remove known"):
        plan(db, B, through=NOW)
    assert store.due_tasks(db, now=NOW, **AWS) == []
    assert plan(db, A, B, through=NOW) == {"usage_date": str(DAY), "candidates": 2, "planned": 2}
    assert facts(db) == [(A, 750, 20, 80), (B, 0, 0, None)]
    by_id = {t["payload_json"]["machine_id"]: t for t in store.due_tasks(db, now=NOW, **AWS)}
    a = by_id[A]["id"]
    assert (by_id[A]["window_start"], by_id[A]["window_end"]) == (START, END)
    store.mark_dispatched(db, a, now=NOW, **AWS)
    assert [t["id"] for t in store.due_tasks(db, now=NOW, **AWS)] == [by_id[B]["id"]]
    claim = store.claim_task(db, a, now=NOW, **AWS)
    value = {"cpu_avg_percent": 0.0, "cpu_peak_percent": 0.0}
    with pytest.raises(ValueError):
        store.complete_task(db, a, claim["lease_token"], {**value, "cpu_avg_percent": None}, now=NOW, **AWS)
    assert facts(db)[0] == (A, 750, 20, 80)
    assert store.fail_task(db, a, claim["lease_token"], now=NOW, **AWS)
    assert store.claim_task(db, a, now=NOW, **AWS) is None
    later = NOW + policy.RETRY_INTERVAL
    # No periodic Kafka retry for permanently absent EC2 metrics. The explicit day
    # worker still sees the failed checkpoint and can finish it once due.
    assert [t["id"] for t in store.due_tasks(db, now=later, **AWS)] == [by_id[B]["id"]]
    refs, statuses = store.machine_backfill_tasks(db, [DAY], now=later, **AWS)
    assert a in refs and statuses == {"pending": 1, "retry": 1}
    second = store.claim_task(db, a, now=later, **AWS)
    assert not store.complete_task(db, a, claim["lease_token"], value, now=later, **AWS)
    assert store.complete_task(db, a, second["lease_token"], value, now=later, **AWS)
    assert not store.complete_task(db, a, second["lease_token"], value, now=later, **AWS)
    assert plan(db, A, B, C, through=NOW)["planned"] == 1
    assert plan(db, A, C, B, through=NOW)["planned"] == 0
    assert facts(db) == [(A, 0, 0, 0), (B, 0, 0, None), (C, 0, 0, None)]
    refs, statuses = store.machine_backfill_tasks(db, [DAY], now=later, **AWS)
    assert len(refs) == 2 and statuses == {"done": 1, "pending": 2}
    for selection in ([DAY - timedelta(days=1)], [DAY, DAY - timedelta(days=1)]):
        with pytest.raises(ValueError, match="no planned EC2 tasks"):
            store.machine_backfill_tasks(db, selection, now=later, **AWS)


def test_billed_minutes_survive_measurement_and_refresh_completed_facts_without_cpu_weighting(db):
    assert plan(db, A, minutes={A: 1})["planned"] == 1
    assert facts(db) == [(A, 0, 1, None)]
    (task,) = store.due_tasks(db, now=NOW, **AWS)
    claim = store.claim_task(db, task["id"], now=NOW, **AWS)
    assert store.complete_task(db, task["id"], claim["lease_token"],
                               {"cpu_avg_percent": 12.28, "cpu_peak_percent": 31.31}, now=NOW, **AWS)
    assert facts(db) == [(A, 12.28, 1, 31.31)]
    assert plan(db, A, minutes={A: 2})["planned"] == 0
    assert facts(db) == [(A, 12.28, 2, 31.31)]
    assert store.machine_backfill_tasks(db, [DAY], now=NOW, **AWS) == ([], {"done": 1})
    # An old/incomplete inventory must not erase a known billing estimate.
    plan(db, A)
    assert facts(db) == [(A, 12.28, 2, 31.31)]


def test_billing_refresh_during_a_lease_uses_latest_minutes_at_completion(db):
    plan(db, A)
    (task,) = store.due_tasks(db, now=NOW, **AWS)
    claim = store.claim_task(db, task["id"], now=NOW, **AWS)
    assert plan(db, A, minutes={A: 3})["planned"] == 0
    assert store.complete_task(db, task["id"], claim["lease_token"],
                               {"cpu_avg_percent": 4, "cpu_peak_percent": 8}, now=NOW, **AWS)
    assert facts(db) == [(A, 4, 3, 8)]


@pytest.mark.parametrize("minutes", [-1, 1.5, 1441, float("nan"), True])
def test_invalid_billed_minutes_cannot_modify_facts_or_checkpoints(db, minutes):
    with pytest.raises(ValueError, match="billing minutes"):
        plan(db, A, minutes={A: minutes})
    assert facts(db) == []
    assert store.due_tasks(db, now=NOW, **AWS) == []


def test_first_plan_serializes_and_rolls_back_incomplete_transactions(db):
    barrier = Barrier(2)

    def run(machine):
        barrier.wait(timeout=5)
        try:
            return plan(db, machine)["planned"]
        except ValueError as exc:
            assert "remove known" in str(exc)
            return 0

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(run, [A, B])) == [0, 1]
    with db.begin() as conn:
        conn.exec_driver_sql("""CREATE TRIGGER fail_guard BEFORE UPDATE OF watermark_json ON cost_job_state
                              BEGIN SELECT RAISE(ABORT,'state unavailable'); END""")
    with pytest.raises(IntegrityError):
        plan(db, A, B, C)
    assert len(facts(db)) == len(store.due_tasks(db, now=NOW, **AWS)) == 1


def test_ec2_fact_and_done_checkpoint_cannot_commit_separately(db):
    plan(db, A)
    (task,) = store.due_tasks(db, now=NOW, **AWS)
    claim = store.claim_task(db, task["id"], now=NOW, **AWS)
    with db.begin() as conn:
        conn.exec_driver_sql("""CREATE TRIGGER fail_done BEFORE UPDATE ON utilization_task
                              WHEN NEW.status='done' BEGIN SELECT RAISE(ABORT,'checkpoint failed'); END""")
    with pytest.raises(IntegrityError, match="checkpoint failed"):
        store.complete_task(db, task["id"], claim["lease_token"],
                            {"cpu_avg_percent": 4.2, "cpu_peak_percent": 10.0}, now=NOW, **AWS)
    assert facts(db) == [(A, 0, 0, None)]
    assert store.machine_backfill_tasks(db, [DAY], now=NOW, **AWS) == ([], {"running": 1})
    assert [row["id"] for row in store.due_tasks(db, now=claim["lease_until"], **AWS)] == [task["id"]]


def test_account_hints_and_retention_are_scoped_and_bounded(db, monkeypatch):
    assert store.maintain_ec2(db, now=NOW, dry_run=True) == {"dry_run": True, "candidates": 0}
    with db.connect() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM cost_job_state").scalar_one() == 0
    plan(db, A, B)
    rows = store.due_tasks(db, now=NOW, **AWS)
    with db.begin() as conn:
        foreign = {**rows[0], "account_id": policy.ACCOUNT_ID, "id": "tencent"}
        conn.execute(tasks.insert(), foreign)
    assert {k: row["account_id"] for k, row in store.task_hints(db, ["tencent", rows[0]["id"]]).items()} == {
        "tencent": policy.ACCOUNT_ID, rows[0]["id"]: aws.ACCOUNT_ID,
    }
    assert store.claim_task(db, "tencent", now=NOW, **AWS) is None
    with pytest.raises(ValueError, match="unsupported utilization account"):
        store.due_tasks(db, account_id="other", now=NOW)
    bound = START + timedelta(days=365)
    monkeypatch.setattr(store, "MAX_BATCH", 1)
    assert store.maintain_ec2(db, now=bound - timedelta(seconds=1)) == {"deleted": 0}
    assert store.maintain_ec2(db, now=bound, dry_run=True) == {"dry_run": True, "candidates": 1}
    assert store.maintain_ec2(db, now=bound) == {"deleted": 1}
    assert store.maintain_ec2(db, now=bound) == {"deleted": 1}
    assert store.maintain_ec2(db, now=bound) == {"deleted": 0}
    with db.connect() as conn:
        assert conn.execute(select(tasks.c.id)).scalar_one() == "tencent"
    assert len(facts(db)) == 2
    with pytest.raises(ValueError, match="D-364"):
        store.machine_backfill_tasks(db, [DAY], now=bound, limit=1, **AWS)
