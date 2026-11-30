import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from cost_insight.jobs import cli
from cost_insight.utilization import aws, policy

WEST = "us-west-2"
EAST = "us-east-1"
INSTANCE = "i-00000000"
OTHER = "i-00000001"
DAY = policy.usage_date(datetime.now(UTC)) - timedelta(days=3)
START, END = aws._utc_window(DAY)


def snapshot(*instances, cutoff=END):
    return aws._inventory(DAY, cutoff, instances or [(WEST, INSTANCE)])


def metric_result(key, value=None, *, status="Complete", timestamp=START):
    return {"Id": key, "StatusCode": status, "Timestamps": [timestamp] if value is not None else [],
            "Values": [value] if value is not None else []}


class CloudWatch:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.params = []

    def get_metric_data(self, **kwargs):
        self.params.append(kwargs)
        return next(self.responses)


def test_cur_scope_interval_freshness_and_cap(monkeypatch):
    # The max source usage end is shared even when both candidates finished earlier.
    through = END + timedelta(hours=8)
    rows = [{"region": WEST, "instance_id": INSTANCE, "usage_end": through},
            {"region": EAST, "instance_id": OTHER, "usage_end": through}]

    def query(sql, *, job_config):
        assert aws.BILLING_TABLE in sql and "line_item_usage_amount > 0" in sql
        assert "line_item_usage_start_date < @end AS overlaps_day" in sql
        assert "line_item_usage_end_date > @start" in sql
        assert "MAX(usage_end) OVER () AS usage_end FROM runtime)\n        WHERE overlaps_day" in sql
        assert "SavingsPlanCoveredUsage" in sql and "SpotUsage" in sql
        assert job_config.maximum_bytes_billed == aws.MAX_BILLING_BYTES
        assert {p.name: p.value for p in job_config.query_parameters} == {
            "account": aws.ACCOUNT_ID, "start": START, "end": END,
        }
        return SimpleNamespace(result=lambda **_: iter(rows))

    client = SimpleNamespace(query=query)
    assert aws.fetch_inventory(DAY, client=client) == snapshot(
        (EAST, OTHER), (WEST, INSTANCE), cutoff=through,
    )
    with pytest.raises(ValueError, match="D-2"):
        aws.fetch_inventory(DAY + timedelta(days=2), client=client)
    monkeypatch.setattr(aws, "MAX_CANDIDATES", 1)
    with pytest.raises(ValueError, match="1..1"):
        aws.fetch_inventory(DAY, client=client)
    rows[0]["usage_end"] = rows[1]["usage_end"] = END - timedelta(seconds=1)
    with pytest.raises(ValueError, match="end of this Beijing usage day"):
        aws.fetch_inventory(DAY, client=client)
    rows[0]["usage_end"] = rows[1]["usage_end"] = END
    rows[0]["instance_id"] = None
    with pytest.raises(ValueError, match="instance ID"):
        aws.fetch_inventory(DAY, client=client)


def test_daily_bucket_pagination_preserves_measured_zero_and_missing():
    api = CloudWatch(
        {"NextToken": "page-2", "MetricDataResults": [
            metric_result("m0", 0, status="PartialData"), metric_result("m3"),
        ]},
        {"MetricDataResults": [metric_result("m0"), metric_result("m1", 0),
                               metric_result("m2", 74), metric_result("m4"), metric_result("m5")]},
    )
    assert list(aws._daily_metrics(api, [INSTANCE, OTHER], START, END)) == [
        (INSTANCE, 0.0, 74, 0), (OTHER, 0.0, 0, None),
    ]
    first, second = api.params
    assert first["StartTime"].hour == first["EndTime"].hour == 16
    assert first["EndTime"] - first["StartTime"] == timedelta(days=1)
    assert second["NextToken"] == "page-2"
    stats = [q["MetricStat"] for q in first["MetricDataQueries"]]
    assert all(s["Period"] == 86400 and s["Unit"] == "Percent" for s in stats)
    assert [s["Stat"] for s in stats] == list(aws.STATS) * 2


def test_pagination_does_not_silently_accept_a_later_partial_result():
    api = CloudWatch(
        {"NextToken": "page-2", "MetricDataResults": [metric_result(f"m{i}") for i in range(3)]},
        {"NextToken": "page-3", "MetricDataResults": [metric_result("m0", status="PartialData")]},
        {"MetricDataResults": []},
    )
    with pytest.raises(ValueError, match="did not complete"):
        list(aws._daily_metrics(api, [INSTANCE], START, END))


@pytest.mark.parametrize(("rows", "reason"), [
    ([metric_result("m0"), metric_result("m1")], "omitted"),
    ([metric_result("m0", status="PartialData"), metric_result("m1"), metric_result("m2")], "usable"),
    ([metric_result("m0", timestamp=END, value=5), metric_result("m1", 5), metric_result("m2", 1)],
     "misaligned"),
    ([metric_result("m0", 10), metric_result("m1"), metric_result("m2", 1)], "incomplete"),
    ([metric_result("m0", 10), metric_result("m1", 9), metric_result("m2", 1)], "inconsistent"),
    ([metric_result("m0", 10), metric_result("m1", 15), metric_result("m2", 1.5)], "inconsistent"),
])
def test_malformed_or_partial_metrics_fail_closed(rows, reason):
    api = CloudWatch({"MetricDataResults": rows})
    with pytest.raises(ValueError, match=reason):
        list(aws._daily_metrics(api, [INSTANCE], START, END))


def test_collect_checks_account_and_batches_by_region():
    limits = []
    sites = []

    def get_metric_data(**params):
        q = params["MetricDataQueries"]
        limits.append(len(q))
        return {"MetricDataResults": [metric_result(qi["Id"], (10, 23, 4)[i % 3])
                                      for i, qi in enumerate(q)]}

    account = aws.ACCOUNT_ID

    def client(service, *, region_name, config):
        if service == "sts":
            return SimpleNamespace(get_caller_identity=lambda: {"Account": account})
        sites.append(region_name)
        return SimpleNamespace(get_metric_data=get_metric_data)

    session = SimpleNamespace(client=client)
    instances = [(WEST, f"i-{n:08x}") for n in range(167)] + [(EAST, INSTANCE)]
    report = aws.collect(DAY, snapshot(*instances), session=session)
    assert report["measured_count"] == report["candidate_count"] == 168
    assert report["missing_count"] == 0
    assert sites == [EAST, WEST]
    assert limits == [3, 498, 3]
    assert report["rows"][0] == {"region": EAST, "instance_id": INSTANCE, "cpu_percent_sum": 40,
                                 "cpu_sample_count": 4, "cpu_peak_percent": 23}
    account = "123456789000"
    with pytest.raises(ValueError, match="AWS caller"):
        aws.collect(DAY, snapshot(), session=session)
    with pytest.raises(ValueError, match="another account or usage day"):
        aws.collect(DAY, {**snapshot(), "account_id": account}, session=session)


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'aws.sqlite'}")
    sql = Path(__file__).parents[1] / "sql/032_create_aws_ec2_utilization.sql"
    ddl = "\n".join(line for line in sql.read_text().splitlines() if not line.startswith("--"))
    with engine.begin() as conn:
        for statement in ddl.replace(" CHARACTER SET utf8mb4 COLLATE utf8mb4_bin", "").split(";"):
            if statement.strip():
                conn.execute(text(statement))
    yield engine
    engine.dispose()


def test_publish_uses_same_inventory_and_replaces_one_day_atomically(engine):
    source = snapshot((WEST, INSTANCE), (WEST, OTHER))
    with pytest.raises(ValueError, match="No published"):
        aws.load_inventory(engine, DAY)
    aws.publish_inventory(engine, DAY, source)
    assert aws.load_inventory(engine, DAY) == source
    observed = {"region": WEST, "instance_id": INSTANCE, "cpu_percent_sum": 18.5,
                "cpu_sample_count": 2, "cpu_peak_percent": 10}
    missing = {"region": WEST, "instance_id": OTHER, "cpu_percent_sum": 0,
               "cpu_sample_count": 0, "cpu_peak_percent": None}
    report = {"rows": [observed, missing], "measured_count": 1}
    aws.publish_report(engine, DAY, source, report)
    aws.publish_report(engine, DAY, source, report)  # repeated run doesn't add samples
    with pytest.raises(ValueError, match="does not match the inventory"):
        aws.publish_report(engine, DAY, source, {"measured_count": 1, "rows": [observed]})
    with pytest.raises(ValueError, match="previously observed"):
        aws.publish_report(engine, DAY, source, {"measured_count": 1, "rows": [
            {**observed, "instance_id": OTHER}, {**missing, "instance_id": INSTANCE},
        ]})
    with pytest.raises(ValueError, match="empty replacement"):
        aws.publish_report(engine, DAY, source, {"measured_count": 0, "rows": []})
    extra = "i-00000002"
    later = END + timedelta(minutes=5)
    for candidates in ([(WEST, OTHER)], [(WEST, OTHER), (WEST, extra)]):
        # Neither shrinking nor replacing an old candidate with a different ID is safe.
        with pytest.raises(ValueError, match="would remove known instances"):
            aws.publish_inventory(engine, DAY, snapshot(*candidates, cutoff=later))
        assert aws.load_inventory(engine, DAY) == source
    newer = snapshot((WEST, INSTANCE), (WEST, OTHER), (WEST, extra), cutoff=later)
    aws.publish_inventory(engine, DAY, newer)
    with pytest.raises(ValueError, match="inventory changed"):
        aws.publish_report(engine, DAY, source, report)
    with pytest.raises(ValueError, match="regress"):
        aws.publish_inventory(engine, DAY, source)
    with engine.connect() as conn:
        assert [tuple(r) for r in conn.execute(text("""
            SELECT instance_id, cpu_sample_count, cpu_peak_percent
            FROM aws_ec2_utilization_daily ORDER BY instance_id
        """))] == [(INSTANCE, 2, 10), (OTHER, 0, None)]
    aws.publish_report(engine, DAY, newer, {"measured_count": 2, "rows": [
        observed, missing, {**observed, "instance_id": extra},
    ]})
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM aws_ec2_utilization_daily")).scalar_one() == 3


def test_read_only_cli_wires_inventory_to_collector_without_database(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(aws, "fetch_inventory", lambda day: snapshot())
    monkeypatch.setattr(aws, "collect", lambda day, s: {"missing_count": int(s != snapshot())})
    monkeypatch.setattr(cli, "build_engine", lambda *_: pytest.fail("read-only canary must not open TiDB"))
    assert cli.main(["aws-ec2-utilization-inventory", "--usage-day", DAY.isoformat()]) == 0
    inventory_file = tmp_path / "inventory.json"
    inventory_file.write_text(capsys.readouterr().out)
    args = ["sync-aws-ec2-utilization", "--usage-day", DAY.isoformat(), "--inventory-file", str(inventory_file)]
    assert cli.main(args) == 0
    with pytest.raises(ValueError, match="read-only"):
        cli.main([*args, "--publish"])
    with pytest.raises(SystemExit) as usage_error:
        cli.main([*args, "--discover-inventory"])
    assert usage_error.value.code == 2


@pytest.mark.parametrize("mode", ["complete", "read-only", "missing", "aws-error", "db-error"])
def test_discover_inventory_always_attempts_cpu_and_only_publishes_a_complete_day(
    monkeypatch, capsys, engine, mode,
):
    source = snapshot((WEST, INSTANCE), (EAST, OTHER))
    calls = []

    def discover(day):
        assert day == DAY
        calls.append("billing")
        return source

    def client(service, *, region_name, config):
        if service == "sts":
            calls.append("sts")
            return SimpleNamespace(get_caller_identity=lambda: {"Account": aws.ACCOUNT_ID})

        def get_metric_data(**kwargs):
            queries = kwargs["MetricDataQueries"]
            identifiers = {q["MetricStat"]["Metric"]["Dimensions"][0]["Value"] for q in queries}
            calls.append((region_name, identifiers))
            if mode == "aws-error" and region_name == WEST:
                raise RuntimeError("CloudWatch unavailable")
            values = (0, 0, 4) if not (mode == "missing" and region_name == WEST) else (None,) * 3
            return {"MetricDataResults": [metric_result(q["Id"], value)
                                          for q, value in zip(queries, values, strict=True)]}

        return SimpleNamespace(get_metric_data=get_metric_data)

    def build_engine(_):
        assert mode != "read-only", "read-only combined canary must not connect to TiDB"
        return engine

    monkeypatch.setattr(aws, "fetch_inventory", discover)
    monkeypatch.setattr(aws.boto3, "Session", lambda: SimpleNamespace(client=client))
    monkeypatch.setattr(cli, "get_settings", lambda **kwargs: SimpleNamespace(log_level="INFO"))
    monkeypatch.setattr(cli, "build_engine", build_engine)
    argv = ["sync-aws-ec2-utilization", "--usage-day", DAY.isoformat(), "--discover-inventory"]
    if mode != "read-only":
        argv.append("--publish")
    if mode == "db-error":
        with engine.begin() as conn:
            conn.exec_driver_sql("""
                CREATE TRIGGER fail_cpu_insert BEFORE INSERT ON aws_ec2_utilization_daily
                BEGIN SELECT RAISE(ABORT, 'CPU report insert failed'); END
            """)
        with pytest.raises(IntegrityError, match="CPU report insert failed"):
            cli.main(argv)
    elif mode == "aws-error":
        with pytest.raises(RuntimeError, match="CloudWatch unavailable"):
            cli.main(argv)
    else:
        assert cli.main(argv) == (2 if mode == "missing" else 0)
        report = json.loads(capsys.readouterr().out)
        assert report["candidate_count"] == 2
        assert report["measured_count"] == (1 if mode == "missing" else 2)
        assert report["missing_count"] == (1 if mode == "missing" else 0)
    assert calls == ["billing", "sts", (EAST, {OTHER}), (WEST, {INSTANCE})]
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM aws_ec2_utilization_daily")).scalar_one() == (
            2 if mode == "complete" else 0
        )
        assert conn.execute(text("SELECT count(*) FROM aws_ec2_utilization_inventory_day")).scalar_one() == (
            1 if mode == "complete" else 0
        )
    if mode == "complete":
        assert aws.load_inventory(engine, DAY) == source
