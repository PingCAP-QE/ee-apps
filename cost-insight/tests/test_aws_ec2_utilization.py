import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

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
        assert "line_item_usage_start_date < @end AND line_item_product_code = 'AmazonEC2'" in sql
        assert "line_item_usage_end_date > @start" in sql
        assert "MAX(latest) OVER () AS usage_end FROM grouped)\n        WHERE candidate" in sql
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


def test_read_only_cli_wires_inventory_to_collector_without_database(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(aws, "fetch_inventory", lambda day: snapshot())
    monkeypatch.setattr(aws, "collect", lambda day, s: {"missing_count": int(s != snapshot())})
    monkeypatch.setattr(cli, "build_engine", lambda *_: pytest.fail("read-only canary must not open TiDB"))
    assert cli.main(["aws-ec2-utilization-inventory", "--usage-day", DAY.isoformat()]) == 0
    inventory_file = tmp_path / "inventory.json"
    inventory_file.write_text(capsys.readouterr().out)
    args = ["sync-aws-ec2-utilization", "--usage-day", DAY.isoformat(), "--inventory-file", str(inventory_file)]
    assert cli.main(args) == 0
    with pytest.raises(SystemExit) as inventory_publish:
        cli.main(["aws-ec2-utilization-inventory", "--usage-day", DAY.isoformat(), "--publish"])
    assert inventory_publish.value.code == 2
    with pytest.raises(ValueError, match="read-only"):
        cli.main([*args, "--publish"])
    with pytest.raises(SystemExit) as usage_error:
        cli.main([*args, "--discover-inventory"])
    assert usage_error.value.code == 2


@pytest.mark.parametrize("mode", ["complete", "compat-flag", "read-only", "missing", "aws-error", "db-error"])
def test_sync_always_discovers_and_only_publishes_a_complete_day(monkeypatch, capsys, caplog, mode):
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
                raise RuntimeError(f"CloudWatch unavailable for {INSTANCE}")
            values = (0, 0, 4) if not (mode == "missing" and region_name == WEST) else (None,) * 3
            return {"MetricDataResults": [metric_result(q["Id"], value)
                                          for q, value in zip(queries, values, strict=True)]}

        return SimpleNamespace(get_metric_data=get_metric_data)

    def build_engine(_):
        assert mode in {"complete", "compat-flag", "db-error"}
        return SimpleNamespace(dispose=lambda: calls.append("dispose"))

    def publish(engine, day, inventory, result):
        assert day == DAY and inventory == source and result["measured_count"] == 2
        calls.append("publish")
        if mode == "db-error":
            raise RuntimeError(f"CPU report insert failed for {INSTANCE}")

    monkeypatch.setattr(aws, "publish_report", publish)

    monkeypatch.setattr(aws, "fetch_inventory", discover)
    monkeypatch.setattr(aws.boto3, "Session", lambda: SimpleNamespace(client=client))
    monkeypatch.setattr(cli, "get_settings", lambda **kwargs: SimpleNamespace(log_level="INFO"))
    monkeypatch.setattr(cli, "build_engine", build_engine)
    argv = ["sync-aws-ec2-utilization", "--usage-day", DAY.isoformat()]
    if mode != "read-only":
        argv.append("--publish")
    if mode == "compat-flag":
        argv.append("--discover-inventory")
    if mode in {"db-error", "aws-error"}:
        assert cli.main(argv) == 1
        assert ("publication" if mode == "db-error" else "collection") in caplog.text
        assert INSTANCE not in caplog.text and not capsys.readouterr().out
    else:
        assert cli.main(argv) == (2 if mode == "missing" else 0)
        stdout = capsys.readouterr().out
        report = json.loads(stdout)
        assert report["candidate_count"] == 2
        assert report["measured_count"] == (1 if mode == "missing" else 2)
        assert report["missing_count"] == (1 if mode == "missing" else 0)
        if mode == "read-only":
            assert len(report["rows"]) == 2 and INSTANCE in stdout
        else:
            assert set(report) == {"account_id", "usage_date", "candidate_count", "measured_count",
                                   "missing_count", "published"}
            assert report["published"] == (mode != "missing")
            assert INSTANCE not in stdout and OTHER not in stdout
    db_calls = ["publish", "dispose"] if mode in {"complete", "compat-flag", "db-error"} else []
    assert calls == ["billing", "sts", (EAST, {OTHER}), (WEST, {INSTANCE}), *db_calls]
