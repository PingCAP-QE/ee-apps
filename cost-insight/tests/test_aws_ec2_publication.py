import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from cost_insight.utilization import aws, policy
from cost_insight.utilization.schema import machines

DAY = policy.usage_date(datetime.now(UTC)) - timedelta(days=3)
END = aws._utc_window(DAY)[1]
A, B, C = (f"i-{i:08x}" for i in range(3))


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'facts.db'}")
    machines.create(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("""CREATE TABLE cost_job_state(job_name TEXT PRIMARY KEY, watermark_json JSON,
            last_started_at DATETIME, last_succeeded_at DATETIME, last_status TEXT, last_error TEXT, updated_at DATETIME)""")
        conn.execute(
            text("INSERT INTO cost_job_state(job_name,watermark_json) VALUES (:key,'{}')"),
            {"key": aws._GUARD},
        )
    yield engine
    engine.dispose()


def capture(*ids, through=END):
    snapshot = aws._inventory(DAY, through, (("us-east-1", i) for i in ids))
    rows = [{**i, "cpu_avg_percent": 0.0, "cpu_peak_percent": 0.0} for i in snapshot["instances"]]
    return snapshot, {
        **{k: snapshot[k] for k in ("account_id", "usage_date", "latest_usage_end")},
        "rows": rows,
        "missing_count": 0,
        "measured_count": len(ids),
        "candidate_count": len(ids),
    }


def test_publish_and_replay_respect_identity_progress_and_source(db):
    with db.begin() as conn:
        for account, cluster, machine, resource in [
            ("another", "", A, "ec2"),
            (aws.ACCOUNT_ID, "cluster", A, "ec2"),
            (aws.ACCOUNT_ID, "", "ins-1", "cvm"),
        ]:
            conn.execute(
                machines.insert().values(
                    account_id=account,
                    cluster_id=cluster,
                    machine_id=machine,
                    resource_class=resource,
                    region="us-east-1",
                    usage_date=DAY,
                    cpu_percent_sum=80,
                    cpu_sample_minutes=1,
                    cpu_peak_percent=80,
                    memory_percent_sum=0,
                    memory_sample_minutes=0,
                )
            )
    s, r = capture(A, through=END + timedelta(hours=2))
    aws.publish_report(db, DAY, s, r)
    aws.publish_report(db, DAY, s, r)
    with pytest.raises(ValueError, match="regress"):
        aws.publish_report(db, DAY, *capture(A, B))
    with pytest.raises(ValueError, match="remove known"):
        aws.publish_report(db, DAY, *capture(B, through=END + timedelta(hours=3)))
    expanded, report = capture(A, B, through=END + timedelta(hours=4))
    report["rows"][1].update(cpu_avg_percent=12.5, cpu_peak_percent=31.0)
    aws.publish_report(db, DAY, expanded, report)
    with pytest.raises(ValueError, match="incomplete"):
        aws.publish_report(
            db,
            DAY,
            expanded,
            {**report, "rows": [report["rows"][0], {**report["rows"][1], "cpu_avg_percent": None}]},
        )
    with pytest.raises(ValueError, match="match"):
        aws.publish_report(db, DAY, expanded, {**report, "account_id": "another"})
    with db.begin() as conn:
        conn.exec_driver_sql("""CREATE TRIGGER fail_guard BEFORE INSERT ON cost_job_state
            BEGIN SELECT RAISE(ABORT,'state unavailable'); END""")
    with pytest.raises(IntegrityError, match="state unavailable"):
        aws.publish_report(db, DAY, *capture(A, B, C, through=END + timedelta(hours=5)))
    with db.connect() as conn:
        assert (
            conn.exec_driver_sql(
                "SELECT COUNT(*) FROM machine_utilization_daily WHERE cpu_percent_sum=80"
            ).scalar_one()
            == 3
        )
        assert conn.execute(
            text("""SELECT machine_id,cpu_percent_sum,cpu_sample_minutes,cpu_peak_percent,
            memory_sample_minutes,memory_peak_percent FROM machine_utilization_daily
            WHERE account_id=:account AND resource_class='ec2' AND cluster_id='' ORDER BY machine_id"""),
            {"account": aws.ACCOUNT_ID},
        ).all() == [
            (A, 0, 0, 0, 0, None),
            (B, 12.5, 0, 31, 0, None),
        ]
        assert json.loads(
            conn.exec_driver_sql("SELECT watermark_json FROM cost_job_state").scalar_one()
        ) == {DAY.isoformat(): expanded["latest_usage_end"]}


def test_concurrent_first_publish_cannot_replace_another_population(db):
    barrier = Barrier(2)

    def run(machine):
        args = capture(machine)
        barrier.wait(timeout=5)
        try:
            aws.publish_report(db, DAY, *args)
            return "published"
        except ValueError as exc:
            assert "remove known" in str(exc)
            return "rejected"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(run, [A, B])) == ["published", "rejected"]
    with db.connect() as conn:
        assert (
            conn.exec_driver_sql("SELECT COUNT(*) FROM machine_utilization_daily").scalar_one() == 1
        )
