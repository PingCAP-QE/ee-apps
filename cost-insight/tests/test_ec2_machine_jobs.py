"""The planner's success is not the worker's success. Exercise both CLI boundaries."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, select

from cost_insight.jobs import cli
from cost_insight.utilization import aws, policy, store, transport
from cost_insight.utilization.schema import machines, tasks

DAY = policy.usage_date(datetime.now(UTC)) - timedelta(days=3)
PLAN = ["plan-aws-ec2-utilization", "--usage-day", str(DAY)]
WORK = ["utilization-worker", "--account-id", aws.ACCOUNT_ID, "--machine-usage-day", str(DAY)]
IDS = ["i-00000001", "i-00000002"]


def inventory(day):
    assert day == DAY
    return {"account_id": aws.ACCOUNT_ID, "usage_date": str(day),
            "latest_usage_end": policy.day_start(day + timedelta(days=1)).replace(tzinfo=UTC).isoformat(),
            "instances": [{"region": "us-east-1", "instance_id": item} for item in IDS]}


def test_billing_preflight_is_not_collection(monkeypatch, capsys):
    monkeypatch.delenv("COST_INSIGHT_DB_URL", raising=False)
    monkeypatch.setattr(aws, "fetch_inventory", inventory)
    monkeypatch.setattr(cli, "build_engine", Mock(side_effect=AssertionError("must not connect")))
    assert cli.main(PLAN + ["--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "account_id": aws.ACCOUNT_ID, "usage_date": str(DAY), "candidates": 2, "dry_run": True,
    }
    # Don't silently reinterpret last release's publish job as a successful plan.
    for args in (["sync-aws-ec2-utilization", "--usage-day", str(DAY), "--publish"],
                 ["aws-ec2-utilization-inventory", "--usage-day", str(DAY)], PLAN + ["--discover-inventory"]):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(args)
    with pytest.raises(ValueError, match="shared Kafka workers"):
        cli.main(WORK[:3])


def test_cli_retries_only_the_missing_machine(tmp_path, monkeypatch, capsys):
    url = f"sqlite:///{tmp_path / 'test.db'}"
    engine = create_engine(url)
    for table in (machines, tasks):
        table.create(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("""CREATE TABLE cost_job_state(job_name TEXT PRIMARY KEY, watermark_json JSON,
            last_started_at DATETIME, last_succeeded_at DATETIME, last_status TEXT, last_error TEXT, updated_at DATETIME)""")
    monkeypatch.setenv("COST_INSIGHT_DB_URL", url)
    monkeypatch.setattr(cli, "build_engine", lambda settings: engine)
    monkeypatch.setattr(aws, "fetch_inventory", inventory)
    clock = datetime.now(UTC).replace(tzinfo=None)
    monkeypatch.setattr(store, "database_now", lambda connection, now=None: clock)
    source = Mock()
    measured = {IDS[0]: {"cpu_avg_percent": 0.0, "cpu_peak_percent": 0.0}}
    source.daily.side_effect = lambda day, region, ids: {i: measured[i] for i in ids if i in measured}
    monkeypatch.setattr(aws, "EC2Reader", lambda: source)
    producer = Mock()
    monkeypatch.setattr(transport, "Producer", lambda: producer)

    assert cli.main(PLAN) == 0
    summary = capsys.readouterr().out
    assert json.loads(summary)["candidates"] == 2 and all(i not in summary for i in IDS)
    source.daily.assert_not_called()
    assert cli.main(["utilization-dispatch", "--account-id", aws.ACCOUNT_ID]) == 0
    assert json.loads(capsys.readouterr().out)["sent"] == 2
    assert all(set(call.args[0]) == {"task_id"} for call in producer.publish.call_args_list)
    assert cli.main(WORK) == 2
    assert json.loads(capsys.readouterr().out)["checkpoint_counts"] == {"done": 1, "retry": 1}
    with engine.connect() as conn:
        assert conn.execute(select(machines.c.cpu_peak_percent).order_by(machines.c.machine_id)).scalars().all() == [0, None]

    clock += timedelta(minutes=6)
    measured[IDS[1]] = {"cpu_avg_percent": 1.5, "cpu_peak_percent": 7.0}
    assert cli.main(PLAN) == 0  # Re-discovery is safe; don't reset the successful checkpoint.
    capsys.readouterr()
    assert cli.main(WORK) == 0
    assert json.loads(capsys.readouterr().out)["checkpoint_counts"] == {"done": 2}
    assert list(source.daily.call_args.args[2]) == [IDS[1]]
    with engine.connect() as conn:
        assert conn.execute(select(machines.c.cpu_percent_sum, machines.c.cpu_sample_minutes, machines.c.cpu_peak_percent)
                            .order_by(machines.c.machine_id)).all() == [(0, 0, 0), (1.5, 0, 7)]
    engine.dispose()
