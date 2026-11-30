from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from cost_insight.utilization import aws, policy

DAY = policy.usage_date(datetime.now(UTC)) - timedelta(days=3)
START, END = aws._utc_window(DAY)
REGION = "us-east-1"
IDS = ["i-00000001", "i-00000002"]


def test_billing_bounds_identity_and_scan_cap(monkeypatch):
    rows = [{"region": REGION, "instance_id": i, "usage_end": END} for i in IDS]
    client = Mock()
    client.query.return_value.result.return_value = rows
    snapshot = aws.fetch_inventory(DAY, client=client)
    assert snapshot["instances"] == [{"region": REGION, "instance_id": i} for i in IDS]
    sql = client.query.call_args.args[0]
    config = client.query.call_args.kwargs["job_config"]
    assert aws.BILLING_TABLE in sql and config.maximum_bytes_billed == aws.MAX_BILLING_BYTES
    assert {p.name: p.value for p in config.query_parameters} == {"account": aws.ACCOUNT_ID, "start": START, "end": END}
    with pytest.raises(ValueError, match="D-2"):
        aws.fetch_inventory(DAY + timedelta(days=2), client=client)
    monkeypatch.setattr(aws, "MAX_CANDIDATES", 1)
    with pytest.raises(ValueError, match="1..1"):
        aws.fetch_inventory(DAY, client=client)
    rows[0]["instance_id"] = None
    with pytest.raises(ValueError, match="instance ID"):
        aws.fetch_inventory(DAY, client=client)


def metric(key, value=None, *, status="Complete", timestamp=START):
    return {"Id": key, "StatusCode": status, "Timestamps": [] if value is None else [timestamp],
            "Values": [] if value is None else [value]}


def test_signed_daily_cpu_pairs_across_pages_and_no_data():
    session, sts, cw = Mock(), Mock(), Mock()
    session.client.side_effect = [sts, cw]
    sts.get_caller_identity.return_value = {"Account": aws.ACCOUNT_ID}
    source = aws.EC2Reader(session)
    cw.get_metric_data.side_effect = [
        {"NextToken": "p", "MetricDataResults": [metric("m0", 0, status="PartialData"), metric("m2", 8)]},
        {"MetricDataResults": [metric("m0"), metric("m1", 0), metric("m3")]},
        {"MetricDataResults": [metric("m0", 5), metric("m1", 10)]},
    ]
    assert source.daily(DAY, REGION, IDS) == {IDS[0]: {"cpu_avg_percent": 0, "cpu_peak_percent": 0}}
    assert source.daily(DAY, REGION, IDS[1:]) == {IDS[1]: {"cpu_avg_percent": 5, "cpu_peak_percent": 10}}
    assert [call.args[0] for call in session.client.call_args_list] == ["sts", "cloudwatch"]
    params = cw.get_metric_data.call_args_list[0].kwargs
    assert params["StartTime"] == START and params["EndTime"] == END and START.hour == END.hour == 16
    stats = [q["MetricStat"] for q in params["MetricDataQueries"]]
    assert [s["Stat"] for s in stats] == ["Average", "Maximum"] * 2
    assert all(s["Period"] == 86400 and s["Metric"]["Namespace"] == "AWS/EC2" for s in stats)
    assert cw.get_metric_data.call_args_list[1].kwargs["NextToken"] == "p"
    with pytest.raises(ValueError, match="batch limits"):
        source.daily(DAY, REGION, ["unused"] * 251)


def test_wrong_sts_account_never_reads_metrics():
    session = Mock()
    session.client.return_value.get_caller_identity.return_value = {"Account": "other"}
    with pytest.raises(ValueError, match="AWS caller"):
        aws.EC2Reader(session)
    assert session.client.call_count == 1


@pytest.mark.parametrize("pages", [
    [{"MetricDataResults": [metric("m0")]}],
    [{"MetricDataResults": [metric("m0", status="PartialData"), metric("m1")]}],
    [{"MetricDataResults": [metric("m0", 5, timestamp=END), metric("m1", 5)]}],
    [{"MetricDataResults": [metric("m0", 10), metric("m1", 9)]}],
    [{"MetricDataResults": [metric("m0", float("nan")), metric("m1", 10)]}],
    [{"NextToken": "p", "MetricDataResults": [metric("m0"), metric("m1")]},
     {"NextToken": "q", "MetricDataResults": [metric("m0", status="PartialData")]}, {"MetricDataResults": []}],
])
def test_malformed_daily_response_fails_closed(pages):
    client = Mock()
    client.get_metric_data.side_effect = pages
    with pytest.raises(ValueError):
        list(aws._daily_metrics(client, IDS[:1], START, END))
