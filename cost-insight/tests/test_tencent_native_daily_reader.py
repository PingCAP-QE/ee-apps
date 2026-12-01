"""Tencent daily Monitor means and peaks, without a real SDK or cloud account."""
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
MAX_NAMES = {"K8sNodeCpuUsage": "K8sNodeCpuUsageMax", "K8sNodeMemUsage": "K8sNodeMemUsageMax"}


def replay(configuration, mutate=lambda action, params, data: None):
    def call(service, action, region, p):
        if action == "GetCallerIdentity":
            data = {"AccountId": policy.ACCOUNT_ID}
        elif action == "DescribeBaseMetrics":
            is_max = p["MetricName"].endswith("Max")
            data = {"MetricSet": [{"MetricName": p["MetricName"], "Unit": "%", "Periods": [
                {"Period": "86400", "StatType": ["max" if p["Namespace"] == "QCE/CVM" or is_max else "avg"]}]}]}
        else:
            assert p["Period"] == 86400
            assert [datetime.fromisoformat(p[k]).timestamp() for k in ("StartTime", "EndTime")] == [START, END]
            if action == "GetMonitorData":
                assert p["SpecifyStatistics"] == 3 and p["Namespace"] == "QCE/CVM"
                assert p["Instances"] == [{"Dimensions": [{"Name": "InstanceId", "Value": "ins-one"}]}]
                data = {"Period": 86400, "MetricName": p["MetricName"], "DataPoints": [{
                    **p["Instances"][0], "Timestamps": [START, END], "Values": [99, 99],
                    "AvgValues": [0 if p["MetricName"] == "CpuUsage" else None, 99],
                    "MaxValues": [4.5 if p["MetricName"] == "CpuUsage" else None, 99]}]}
            else:
                assert action == "DescribeStatisticData" and p["Namespace"] == "QCE/TKE2"
                assert p["Conditions"] == [
                    {"Key": "tke_cluster_instance_id", "Operator": "=", "Value": [configuration["cluster_id"]]},
                    {"Key": "un_instance_id", "Operator": "in", "Value": ["np-one", "np-two"]},
                ]
                # An absent node has no series; a present node can lack just one metric.
                # CPU: usage only for np-one, max only for np-one; memory: neither for np-two.
                def points(value):
                    return [{"Dimensions": [{"Name": "un_instance_id", "Value": "np-one"}],
                             "Values": [{"Timestamp": START, "Value": value},
                                        {"Timestamp": END, "Value": 85}]}]

                series = {name: [] for name in (
                    "K8sNodeCpuUsage", "K8sNodeCpuUsageMax", "K8sNodeMemUsage", "K8sNodeMemUsageMax")}
                series["K8sNodeCpuUsage"] = points(3.5)
                series["K8sNodeCpuUsageMax"] = points(12.5)
                series["K8sNodeMemUsage"] = points(15.5)
                data = {"Period": 86400, "Data": [
                    {"MetricName": name, "Points": points} for name, points in series.items()
                    if name in p["MetricNames"]]}
        mutate(action, p, data)
        return data

    targets = [{**t, "account_id": policy.ACCOUNT_ID} for t in (
        target("cvm"), target("tke_native"), target("tke_native", machine_id="np-two"))]
    return tencent.TencentReader(configuration, call=call, sleep=lambda _: None).machine_daily(DAY, targets)


def test_daily_values_preserve_identity_calendar_missing_zero_and_peak(profile):  # noqa: F811
    assert replay(profile) == {
        ("ap-beijing", "", "ins-one"): {"cpu": 0, "cpu_peak": 4.5, "memory": None, "memory_peak": None},
        ("ap-beijing", profile["cluster_id"], "np-one"): {
            "cpu": 3.5, "cpu_peak": 12.5, "memory": 15.5, "memory_peak": None},
        ("ap-beijing", profile["cluster_id"], "np-two"): {
            "cpu": None, "cpu_peak": None, "memory": None, "memory_peak": None},
    }


def test_next_midnight_is_optional_for_both_sources(profile):  # noqa: F811
    def only_start(action, _, data):
        if action == "GetMonitorData":
            for points in data["DataPoints"]:
                for field in ("Timestamps", "AvgValues", "MaxValues", "Values"):
                    points[field].pop()
        elif action == "DescribeStatisticData":
            for group in data["Data"]:
                for series in group["Points"]:
                    series["Values"].pop()

    assert replay(profile, only_start) == replay(profile)


def test_tke_can_omit_metrics_without_observations(profile):  # noqa: F811
    rows = replay(profile, lambda a, _, d: d.update(Data=[]) if a == "DescribeStatisticData" else None)
    assert rows[("ap-beijing", profile["cluster_id"], "np-one")] == {
        "cpu": None, "cpu_peak": None, "memory": None, "memory_peak": None}


def test_missing_daily_max_keeps_the_mean_and_nulls_the_peak(profile):  # noqa: F811
    def drop_max(action, params, data):
        if action == "GetMonitorData":
            for points in data["DataPoints"]:
                points["MaxValues"] = [None, None]
        elif action == "DescribeStatisticData" and params["MetricNames"]:
            data["Data"] = [group for group in data["Data"]
                            if not group["MetricName"].endswith("Max")]

    rows = replay(profile, drop_max)
    assert rows[("ap-beijing", "", "ins-one")] == {"cpu": 0, "cpu_peak": None, "memory": None, "memory_peak": None}
    assert rows[("ap-beijing", profile["cluster_id"], "np-one")] == {
        "cpu": 3.5, "cpu_peak": None, "memory": 15.5, "memory_peak": None}


@pytest.mark.parametrize("action,change", [
    ("GetCallerIdentity", lambda d: d.update(AccountId="other")),
    ("DescribeBaseMetrics", lambda d: d["MetricSet"][0].update(Unit="cores")),
    ("DescribeBaseMetrics", lambda d: d.pop("MetricSet")),
    ("DescribeBaseMetrics", lambda d: d["MetricSet"][0].update(Periods=[{"Period": 60, "StatType": ["avg"]}])),
    ("GetMonitorData", lambda d: d.update(Period=60)),
    ("GetMonitorData", lambda d: d.update(HasMore=True)),
    ("GetMonitorData", lambda d: d["DataPoints"][0].update(AvgValues=[])),
    ("GetMonitorData", lambda d: d["DataPoints"][0].pop("AvgValues")),
    ("GetMonitorData", lambda d: d["DataPoints"][0].pop("MaxValues")),
    ("GetMonitorData", lambda d: d["DataPoints"][0].update(Timestamps=[START + 28800, END])),
    ("GetMonitorData", lambda d: d["DataPoints"][0].update(Timestamps=[START, START])),
    ("GetMonitorData", lambda d: d["DataPoints"][0].update(AvgValues=[100.01, 0])),
    ("GetMonitorData", lambda d: d["DataPoints"][0].update(MaxValues=[-1, 0])),
    ("GetMonitorData", lambda d: d["DataPoints"][0].update(AvgValues=["invalid", 0])),
    ("GetMonitorData", lambda d: d["DataPoints"][0].update(AvgValues=[50, 0], MaxValues=[40, 0])),
    ("GetMonitorData", lambda d: d["DataPoints"][0].pop("Dimensions")),
    ("DescribeStatisticData", lambda d: d["Data"].append({**d["Data"][0], "MetricName": "K8sNodeCpuUsage"})),
    ("DescribeStatisticData", lambda d: d["Data"][0]["Points"][0]["Values"][0].pop("Timestamp")),
    ("DescribeStatisticData", lambda d: d.update(Truncated=True)),
    ("DescribeStatisticData", lambda d: d["Data"][0]["Points"].extend(d["Data"][0]["Points"])),
    ("DescribeStatisticData", lambda d: d["Data"][0]["Points"][0]["Dimensions"][0].update(Value="np-other")),
    ("DescribeStatisticData", lambda d: d["Data"][0]["Points"][0]["Dimensions"].append({"Name": "pod_name", "Value": "p"})),
    # A peak without its mean is a partial response, not two independent observations.
    ("DescribeStatisticData", lambda d: [group.pop("Points") for group in d["Data"]
                                         if group["MetricName"] == "K8sNodeCpuUsage"]),
])
def test_daily_fails_closed_on_partial_wrong_or_ambiguous_responses(profile, action, change):  # noqa: F811
    with pytest.raises(policy.MachineDayError):
        replay(profile, lambda a, p, d: change(d) if a == action else None)
