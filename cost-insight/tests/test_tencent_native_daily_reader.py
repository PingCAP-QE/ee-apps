"""Tencent daily Monitor contracts, without a real SDK or cloud account."""
from datetime import UTC, date, datetime

import pytest

from cost_insight.utilization import policy, tencent
from test_utilization_collection import (  # noqa: F401 -- shared pytest fixtures
    profile,
    raw_profile,
    target,
)

DAY = date(2026, 10, 31)
START = int(policy.day_start(DAY).replace(tzinfo=UTC).timestamp())
END = START + 86400


def replay(configuration, mutate=lambda action, params, data: None):
    def call(service, action, region, p):
        if action == "GetCallerIdentity":
            data = {"AccountId": policy.ACCOUNT_ID}
        elif action == "DescribeBaseMetrics":
            data = {"MetricSet": [{"MetricName": p["MetricName"], "Unit": "%", "Periods": [
                {"Period": "86400", "StatType": ["avg" if p["Namespace"] == "QCE/TKE2" else "max"]}]}]}
        else:
            assert p["Period"] == 86400
            assert [datetime.fromisoformat(p[k]).timestamp() for k in ("StartTime", "EndTime")] == [START, END]
            if action == "GetMonitorData":
                assert p["SpecifyStatistics"] == 1 and p["Namespace"] == "QCE/CVM"
                assert p["Instances"] == [{"Dimensions": [{"Name": "InstanceId", "Value": "ins-one"}]}]
                data = {"Period": 86400, "MetricName": p["MetricName"], "DataPoints": [{
                    **p["Instances"][0], "Timestamps": [START, END], "Values": [99, 99],
                    "AvgValues": [0 if p["MetricName"] == "CpuUsage" else None, 99]}]}
            else:
                assert action == "DescribeStatisticData" and p["Namespace"] == "QCE/TKE2"
                assert p["Conditions"] == [
                    {"Key": "tke_cluster_instance_id", "Operator": "=", "Value": [configuration["cluster_id"]]},
                    {"Key": "un_instance_id", "Operator": "in", "Value": ["np-one", "np-two"]},
                ]
                # An absent node has no series; a present node can lack just one metric.
                data = {"Period": 86400, "Data": [{"MetricName": n, "Points": [] if n.endswith("CpuUsage") else [{
                    "Dimensions": [{"Name": "un_instance_id", "Value": "np-one"}],
                    "Values": [{"Timestamp": START, "Value": 15.5}, {"Timestamp": END, "Value": 85}],
                }]} for n in p["MetricNames"]]}
        mutate(action, p, data)
        return data

    targets = [{**t, "account_id": policy.ACCOUNT_ID} for t in (
        target("cvm"), target("tke_native"), target("tke_native", machine_id="np-two"))]
    return tencent.TencentReader(configuration, call=call, sleep=lambda _: None).machine_daily(DAY, targets)


def test_daily_values_preserve_identity_calendar_missing_and_zero(profile):  # noqa: F811
    assert replay(profile) == {
        ("ap-beijing", "", "ins-one"): {"cpu": 0, "memory": None},
        ("ap-beijing", profile["cluster_id"], "np-one"): {"cpu": None, "memory": 15.5},
        ("ap-beijing", profile["cluster_id"], "np-two"): {"cpu": None, "memory": None},
    }


def test_next_midnight_is_optional_for_both_sources(profile):  # noqa: F811
    def only_start(action, _, data):
        if action == "GetMonitorData":
            for points in data["DataPoints"]:
                for field in ("Timestamps", "AvgValues", "Values"):
                    points[field].pop()
        elif action == "DescribeStatisticData":
            for group in data["Data"]:
                for series in group["Points"]:
                    series["Values"].pop()

    assert replay(profile, only_start) == replay(profile)


def test_tke_can_omit_a_metric_without_observations(profile):  # noqa: F811
    rows = replay(profile, lambda a, _, d: d["Data"].pop() if a == "DescribeStatisticData" else None)
    assert rows[("ap-beijing", profile["cluster_id"], "np-one")] == {"cpu": None, "memory": None}


@pytest.mark.parametrize("action,change", [
    ("GetCallerIdentity", lambda d: d.update(AccountId="other")),
    ("DescribeBaseMetrics", lambda d: d["MetricSet"][0].update(Unit="cores")),
    ("DescribeBaseMetrics", lambda d: d.pop("MetricSet")),
    ("GetMonitorData", lambda d: d.update(Period=60)),
    ("GetMonitorData", lambda d: d.update(HasMore=True)),
    ("GetMonitorData", lambda d: d["DataPoints"][0].update(AvgValues=[])),
    ("GetMonitorData", lambda d: d["DataPoints"][0].pop("AvgValues")),
    ("GetMonitorData", lambda d: d["DataPoints"][0].update(Timestamps=[START + 28800, END])),
    ("GetMonitorData", lambda d: d["DataPoints"][0].update(Timestamps=[START, START])),
    ("GetMonitorData", lambda d: d["DataPoints"][0].update(AvgValues=[100.01, 0])),
    ("GetMonitorData", lambda d: d["DataPoints"][0].update(AvgValues=["invalid", 0])),
    ("GetMonitorData", lambda d: d["DataPoints"][0].pop("Dimensions")),
    ("DescribeStatisticData", lambda d: d["Data"].append(d["Data"][0])),
    ("DescribeStatisticData", lambda d: d["Data"][1]["Points"][0]["Values"][0].pop("Timestamp")),
    ("DescribeStatisticData", lambda d: d.update(Truncated=True)),
    ("DescribeStatisticData", lambda d: d["Data"][1]["Points"].extend(d["Data"][1]["Points"])),
    ("DescribeStatisticData", lambda d: d["Data"][1]["Points"][0]["Dimensions"][0].update(Value="np-other")),
    ("DescribeStatisticData", lambda d: d["Data"][1]["Points"][0]["Dimensions"].append({"Name":"pod_name", "Value":"p"})),
])
def test_daily_fails_closed_on_partial_wrong_or_ambiguous_responses(profile, action, change):  # noqa: F811
    with pytest.raises(policy.MachineDayError):
        replay(profile, lambda a, p, d: change(d) if a == action else None)
