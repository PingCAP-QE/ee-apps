"""Offline V3 source and machine planning tests: SDK calls and task admission mocked."""

import json
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from unittest.mock import Mock

import pytest
from tencentcloud.common.exception.tencent_cloud_sdk_exception import TencentCloudSDKException

from cost_insight.utilization import policy, runner, store, tencent

EXAMPLE = Path(__file__).parents[1] / "config/tencent-utilization.example.json"
DAY = date(2026, 11, 20)
START = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
END = START + timedelta(minutes=10)


@pytest.fixture
def raw_profile():
    raw = json.loads(EXAMPLE.read_text())
    raw["pod_collection_enabled"] = True
    raw["measurement"].update(
        verified_horizon_seconds=7 * 86400,
        horizon_verified_at=START.isoformat(),
        evidence_reference="offline fixture only, NOT production verification",
        timestamp_alignment_verified=True,
        source_scales={
            "cvm": {"cpu": 1, "memory": 1},
            "tke_native": {"cpu": 1, "memory": 1},
            "pod": {"cpu": 1, "memory": 1_000_000},
        },
    )
    return raw


@pytest.fixture
def profile(tmp_path, raw_profile):
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(raw_profile))
    return tencent.load_profile(str(path))


def repin(profile):
    profile["contract_version"] = tencent.contract_version(profile)
    profile["pod_contract_version"] = tencent.contract_version(profile, kind="pod")


def target(kind="cvm", **overrides):
    result = {
        "kind": "machine",
        "machine_id": "ins-one" if kind == "cvm" else "np-one",
        "resource_class": kind,
        "region": "ap-beijing",
        "cluster_id": "" if kind == "cvm" else "cls-9zpon9y1",
    }
    if kind == "pod":
        result = {
            "kind": "pod",
            "pod_uid": "uid-one",
            "pod_name": "build-abc",
            "namespace": "jenkins-tidb",
            "region": "ap-beijing",
            "cluster_id": "cls-9zpon9y1",
            "node_instance_id": "ins-historical",
        }
    return {**result, **overrides}


def metric_metadata(namespace):
    return {
        "MetricSet": [
            {
                "MetricName": name,
                "Unit": "%" if kind != "pod" else "None" if metric == "cpu" else "MBytes",
                "Periods": [{"Period": "60", "StatType": ["avg"]}],
            }
            for kind, metrics in tencent.ALLOWED_METRICS.items()
            if (kind == "cvm") == (namespace == "QCE/CVM")
            for metric, name in metrics.items()
        ]
    }


def cvm_response(entity="ins-one", value=50):
    return {
        "Period": 60,
        "DataPoints": [
            {
                "Dimensions": [{"Name": "InstanceId", "Value": entity}],
                "Timestamps": [START.timestamp(), END.timestamp()],
                "Values": [],
                "AvgValues": [value, 99],
            }
        ],
    }


def tke_response(kind="pod", value=2, **overrides):
    snap = target(kind)
    dims = {"tke_cluster_instance_id": snap["cluster_id"]}
    if kind == "pod":
        dims.update(namespace=snap["namespace"], pod_name=snap["pod_name"])
        dims["un_instance_id"] = snap["node_instance_id"]
    else:
        dims["un_instance_id"] = snap["machine_id"]
    dims.update(overrides)
    return {
        "Period": 60,
        "Data": [
            {
                "MetricName": name,
                "Points": [
                    {
                        "Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()],
                        "Values": [
                            {"Timestamp": START.timestamp(), "Value": value},
                            {
                                "Timestamp": (START + timedelta(minutes=1)).timestamp(),
                                "Value": None,
                            },
                            {"Timestamp": END.timestamp(), "Value": 999},
                        ],
                    }
                ],
            }
            for name in tencent.ALLOWED_METRICS[kind].values()
        ],
    }


def component(code="sv_011691_nn_sa9_cpu", amount="8", unit="核", config=None):
    return {
        "ItemCode": code,
        "UsedAmount": amount,
        "UsedAmountUnit": unit,
        "ComponentConfig": config or [],
    }


def bill(product="p_cvm", **overrides):
    configs = [{"Name": "地域", "Value": "ap-beijing"}, {"Name": "机型", "Value": "SA9.MEDIUM4"}]
    components = (
        [component("cvm-instance", "1", "个", configs)]
        if product == "p_cvm"
        else [
            component(),
            component("sv_011691_nn_sa9_cpu_servicefee"),
            component("sv_011691_nn_sa9_mem", "32", "GiB"),
            component("sv_011691_nn_sa9_mem_servicefee", "32", "GiB"),
        ]
    )
    return {
        "OwnerUin": tencent.ACCOUNT_ID,
        "BusinessCode": product,
        "ResourceId": "ins-one" if product == "p_cvm" else "cls-9zpon9y1_np-one",
        "RegionId": "8",
        "BillDay": DAY.isoformat(),
        "FeeBeginTime": "2026-11-20 11:36:36",
        "FeeEndTime": "2026-11-20 12:26:24",
        "ComponentSet": components,
        **overrides,
    }


def api_call(service, action, region, params):
    if action == "GetCallerIdentity":
        return {"Response": {"AccountId": tencent.ACCOUNT_ID}}
    if action == "DescribeBaseMetrics":
        return metric_metadata(params["Namespace"])
    if action == "DescribeBillDetailForOrganization":
        return {"DetailSet": [bill(params["BusinessCode"])], "Total": 1}
    if action == "GetMonitorData":
        return cvm_response()
    if action == "DescribeStatisticData":
        kind = "pod" if params["MetricNames"][0].startswith("K8sPod") else "tke_native"
        return tke_response(kind)
    raise AssertionError(f"Unexpected offline action: {action}")


def reader(profile, call=api_call, sleep=None):
    return tencent.TencentReader(profile, call=call, sleep=sleep or Mock())


def test_profile_is_v3_scoped_stable_and_example_is_unverified(tmp_path, profile):
    assert set(profile["contracts"]) == {"cvm", "tke_native", "pod"}
    assert all(set(metrics) == {"cpu", "memory"} for metrics in profile["contracts"].values())
    assert "scope_contracts" not in str(profile) and "allocatable" not in str(profile)
    assert tencent.contract_version(profile) == profile["contract_version"]
    assert tencent.contract_version(profile, kind="pod") == profile["pod_contract_version"]
    assert profile["pod_contract_version"] != profile["contract_version"]
    with pytest.raises(ValueError):
        tencent.load_profile(str(EXAMPLE))
    unverified = tencent.load_profile(str(EXAMPLE), probe=True)
    assert unverified["pod_collection_enabled"] is False
    assert "pod" not in unverified["contracts"]
    assert unverified["contracts"]["cvm"]["memory"]["contract"]["source_scale"] == 0
    changed = json.loads(EXAMPLE.read_text())
    changed["regions"].remove("ap-hongkong")
    path = tmp_path / "changed.json"
    path.write_text(json.dumps(changed))
    assert (
        tencent.load_profile(str(path), probe=True)["contract_version"]
        != unverified["contract_version"]
    )


@pytest.mark.parametrize("key", [
    "Author", "pod_uid", "test_execution_id", "Run-ID", "job.run.id", "podUID", "testExecutionId",
])
def test_profile_rejects_personal_or_per_execution_labels(tmp_path, raw_profile, key):
    path = tmp_path / "identity-labels.json"
    raw_profile["labels"] = ["test_project", key]
    path.write_text(json.dumps(raw_profile))
    with pytest.raises(ValueError, match="without instance or execution identifiers"):
        tencent.load_profile(str(path))
    raw_profile["labels"] = ["test_project", "test_plan"]
    path.write_text(json.dumps(raw_profile))
    assert tencent.load_profile(str(path))["labels"] == ["test_project", "test_plan"]


@pytest.mark.parametrize("seconds", [15 * 60, 20 * 60, 20 * 60 + 1])
@pytest.mark.parametrize("metric", ["cpu", "memory"])
def test_pod_horizon_leaves_time_after_maximum_window_and_reporting_lag(profile, metric, seconds):
    entry = profile["contracts"]["pod"][metric]
    entry["verified_horizon_seconds"] = entry["safety_margin_seconds"] + seconds
    repin(profile)
    if seconds <= 20 * 60:
        with pytest.raises(ValueError, match="reporting lag"):
            tencent.validate_profile(profile)
    else:
        tencent.validate_profile(profile)


@pytest.mark.parametrize("invalid", [None, [], {"pod": {}}, {"tke_native": {"verified_horizon_seconds": 1}}])
def test_invalid_machine_replay_override_is_rejected(tmp_path, raw_profile, invalid):
    path = tmp_path / "invalid.json"
    raw_profile["measurement"]["machine_replay_windows"] = invalid
    path.write_text(json.dumps(raw_profile))
    with pytest.raises(ValueError, match="machine_replay_windows"):
        tencent.load_profile(str(path), probe=True)


def test_single_machine_replay_override_preserves_other_contracts(tmp_path, raw_profile, profile):
    measurement = raw_profile["measurement"]
    replay = {key: value for key, value in measurement.items() if key != "source_scales"}
    replay["verified_horizon_seconds"] = 30 * 86400
    measurement["machine_replay_windows"] = {"cvm": replay}
    path = tmp_path / "cvm-window.json"
    path.write_text(json.dumps(raw_profile))
    overridden = tencent.load_profile(str(path))
    for kind in ("tke_native", "pod"):
        assert overridden["contracts"][kind] == profile["contracts"][kind]
    assert overridden["contract_version"] != profile["contract_version"]
    assert overridden["pod_contract_version"] == profile["pod_contract_version"]


def test_pod_replay_window_uses_its_own_measurement(tmp_path, raw_profile, profile):
    path = tmp_path / "pod-replay.json"
    raw_profile["measurement"]["pod_replay_window"] = {
        "verified_horizon_seconds": 2 * 86400,
        "safety_margin_seconds": 1800,
        "evidence_reference": "pod-only offline measurement",
    }
    path.write_text(json.dumps(raw_profile))
    separate = tencent.load_profile(str(path))
    assert separate["contract_version"] == profile["contract_version"]
    assert separate["pod_contract_version"] != profile["pod_contract_version"]
    for entry in separate["contracts"]["pod"].values():
        assert entry["verified_horizon_seconds"] == 2 * 86400
        assert entry["safety_margin_seconds"] == 1800
        assert entry["evidence_reference"] == "pod-only offline measurement"


def test_pod_opt_in_versions_and_default_off_drain(tmp_path, raw_profile, profile):
    path = tmp_path / "variants.json"

    def load(**kwargs):
        path.write_text(json.dumps(raw_profile))
        return tencent.load_profile(str(path), **kwargs)

    raw_profile["pod_collection_enabled"] = False
    draining = load()
    assert draining["pod_contract_version"] == profile["pod_contract_version"]
    assert draining["contract_version"] == profile["contract_version"]
    assert tencent.collection_scope(draining, kind="pod") == tencent.collection_scope(
        profile, kind="pod"
    )
    assert reader(draining).window(START, END, [target("pod")])

    scales = raw_profile["measurement"]["source_scales"]
    scales["pod"]["memory"] *= 2
    changed = load()
    assert changed["pod_contract_version"] != profile["pod_contract_version"]
    assert changed["contract_version"] == profile["contract_version"]

    raw_profile["labels"].remove("repo")
    changed_scope = load()
    assert changed_scope["pod_contract_version"] != changed["pod_contract_version"]
    assert changed_scope["contract_version"] == profile["contract_version"]

    raw_profile.pop("pod_collection_enabled")
    scales.pop("pod")
    pod_scope = {key: raw_profile.pop(key) for key in ("namespaces", "labels")}
    machine_only = load()
    assert machine_only["pod_collection_enabled"] is False
    assert machine_only["contract_version"] == profile["contract_version"]
    assert "pod_contract_version" not in machine_only and "pod" not in machine_only["contracts"]
    call = Mock(side_effect=api_call)
    source = reader(machine_only, call)
    with pytest.raises(ValueError, match="configured Pod contract"):
        source.window(START, END, [target("pod")])
    call.assert_not_called()
    assert len(source.window(START, END, [target(), target("tke_native")])) == 4

    raw_profile["pod_collection_enabled"] = True
    with pytest.raises(ValueError, match="explicit Pod contract"):
        load()
    scales["pod"] = {"cpu": 1, "memory": 1_000_000}
    with pytest.raises(ValueError, match="explicit namespaces"):
        load()
    raw_profile.update(pod_scope)
    raw_profile["measurement"]["evidence_reference"] = " "
    with pytest.raises(ValueError, match="canary evidence"):
        load(probe=True)
    raw_profile["pod_collection_enabled"] = "false"
    with pytest.raises(TypeError, match="must be a boolean"):
        load()


@pytest.mark.parametrize(
    "field,value",
    [
        ("account_id", "other"),
        ("regions", []),
        ("regions", ["bad"]),
        ("regions", [True]),
        ("cluster_id", "bad"),
        ("cluster_region", "ap-other"),
        ("namespaces", []),
        ("namespaces", [""]),
        ("namespaces", ["x", "x"]),
        ("labels", ["author"]),
        ("labels", ["owner"]),
    ],
)
def test_invalid_profile_scope(profile, field, value):
    profile[field] = value
    with pytest.raises(ValueError):
        tencent.validate_profile(profile)


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_scale", 0),
        ("source_scale", float("nan")),
        ("source_scale", True),
        ("source_scale", 100),
        ("metric", "DiskUsage"),
        ("source_stat", "max"),
        ("period", 300),
        ("denominator", "allocatable"),
        ("normalized_unit", "cores"),
        ("semantic_version", "v2"),
        ("source_scope_hash", "wrong"),
    ],
)
def test_invalid_pinned_contract(profile, field, value):
    profile["contracts"]["cvm"]["cpu"]["contract"][field] = value
    repin(profile)
    with pytest.raises(ValueError):
        tencent.validate_profile(profile)


@pytest.mark.parametrize(
    "field,value",
    [
        ("verified_horizon_seconds", 0),
        ("verified_horizon_seconds", True),
        ("safety_margin_seconds", 7 * 86400),
        ("timestamp_alignment_verified", False),
        ("horizon_verified_at", None),
        ("evidence_reference", None),
        ("horizon_verified_at", "2026-01-01T00:00:00"),
    ],
)
def test_unverified_evidence_rejected(profile, field, value):
    profile["contracts"]["pod"]["cpu"][field] = value
    repin(profile)
    with pytest.raises(ValueError):
        tencent.validate_profile(profile)


def test_contract_version_tampering_and_v1_rejected(profile):
    profile["contracts"]["cvm"]["cpu"]["safety_margin_seconds"] += 1
    with pytest.raises(ValueError, match="version"):
        tencent.validate_profile(profile)
    repin(profile)
    profile["contracts"]["pod"]["memory"]["contract"]["source_scale"] *= 2
    with pytest.raises(ValueError, match="Pod contract version"):
        tencent.validate_profile(profile)
    repin(profile)
    profile["contracts"]["pod"]["cpu"]["scope_contracts"] = {}
    repin(profile)
    with pytest.raises(ValueError, match="V1"):
        tencent.validate_profile(profile)


@pytest.mark.parametrize("code", [
    "sv_011691_nn_sa9_cpu_servicefee", "sv_011691_hn_s5_cpu_fee", "sv_011691_hn_s5_cpu_servicefee",
    "sv_011691_hn_s5_mem_fee", "sv_011691_hn_s5_mem_servicefee",
    "sv_011691_nn_s9e_cpu", "sv_011691_nn_s9e_cpu_servicefee",
    "sv_011691_nn_s9e_mem", "sv_011691_nn_s9e_mem_servicefee",
    "sv_011691_nn_s6_cpu_fee", "sv_011691_nn_s6_cpu_servicefee",
    "sv_011691_nn_s6_mem_fee", "sv_011691_nn_s6_mem_servicefee",
    "sv_011691_nn_sa9e_cpu", "sv_011691_nn_sa9e_cpu_servicefee",
    "sv_011691_nn_sa9e_mem", "sv_011691_nn_sa9e_mem_servicefee",
])
def test_billing_discovery_needs_only_identity_and_fee_interval(profile, code):
    cvm = bill()
    del cvm["ComponentSet"]
    native = bill("p_011691", ComponentSet=[{"ItemCode": code}])
    storage = bill(
        "p_011691",
        ResourceId="cls-9zpon9y1_np-storage",
        ComponentSet=[component("sv_011691_hn_s5_disk")],
    )

    def reply(service, action, region, params):
        if service == "billing":
            rows = [cvm] if params["BusinessCode"] == "p_cvm" else [native, storage]
            return {"DetailSet": rows, "Total": len(rows)}
        return api_call(service, action, region, params)

    call = Mock(side_effect=reply)
    rows = reader(profile, call).billing_candidates(DAY, merge=False)
    interval = {
        "observed_from": datetime(2026, 11, 20, 3, 36, 36, tzinfo=UTC).replace(tzinfo=None),
        "observed_until": datetime(2026, 11, 20, 4, 26, 24, tzinfo=UTC).replace(tzinfo=None),
    }
    assert rows == [
        {
            "machine_id": "ins-one",
            "resource_class": "cvm",
            "cluster_id": "",
            "region": "ap-beijing",
            **interval,
        },
        {
            "machine_id": "np-one",
            "resource_class": "tke_native",
            "cluster_id": "cls-9zpon9y1",
            "region": "ap-beijing",
            **interval,
        },
    ]
    assert {c.args[1] for c in call.call_args_list} == {
        "GetCallerIdentity",
        "DescribeBillDetailForOrganization",
    }
    requests = [c.args[3] for c in call.call_args_list if c.args[0] == "billing"]
    assert {r["BusinessCode"] for r in requests} == {"p_cvm", "p_011691"}
    assert all(r["Limit"] == 100 and r["NeedRecordNum"] == 1 for r in requests)


@pytest.mark.parametrize("product,prefix", [("p_cvm", "ins"), ("p_011691", "np")])
@pytest.mark.parametrize("actual,cached_total", [(1, 0), (100, 100), (101, 100)])
def test_billing_requires_short_page_even_after_cached_total(
    profile, product, prefix, actual, cached_total
):
    machine_ids = [f"{prefix}-{i}" for i in range(actual)]
    resource_prefix = "" if product == "p_cvm" else "cls-9zpon9y1_"
    rows = [{**bill(product), "ResourceId": resource_prefix + name} for name in machine_ids]
    offsets = []

    def call(service, action, region, params):
        if service != "billing":
            return api_call(service, action, region, params)
        if params["BusinessCode"] != product:
            return {"DetailSet": [], "Total": 0}
        offset = params["Offset"]
        offsets.append(offset)
        assert params["NeedRecordNum"] == int(offset == 0)
        page = {"DetailSet": rows[offset : offset + params["Limit"]]}
        if offset == 0:
            page["Total"] = cached_total
        return page

    snapshots = reader(profile, call).billing_candidates(DAY)
    assert {s["machine_id"] for s in snapshots} == set(machine_ids)
    assert offsets == list(range(0, actual + 1, 100))


def test_billing_complete_context_pagination_and_partition_filter(profile):
    calls = []

    def call(service, action, region, params):
        if action != "DescribeBillDetailForOrganization":
            return api_call(service, action, region, params)
        calls.append(params)
        if params["BusinessCode"] == "p_011691":
            return {"DetailSet": [], "Total": 0}
        if params["Offset"] == 0:
            outside = bill(BillDay="2026-11-19 00:00:00", ResourceId="ins-outside-partition")
            return {"DetailSet": [outside] * 99 + [bill()], "Total": 101, "Context": "opaque-context"}
        assert params["Offset"] == 100 and params["Context"] == "opaque-context"
        return {"DetailSet": [bill(BillDay=f"{DAY} 00:00:00", ResourceId="ins-two")]}

    mock = Mock(side_effect=call)
    snapshots = reader(profile, mock).billing_candidates(DAY)
    assert {s["machine_id"] for s in snapshots} == {"ins-one", "ins-two"}
    assert len(calls) == 3
    assert [c.args[0] for c in mock.call_args_list] == ["sts", "billing", "billing", "billing"]


@pytest.mark.parametrize(
    "mutate,match",
    [
        (lambda r: r.update(OwnerUin="other"), "OwnerUin"),
        (lambda r: r.update(BusinessCode="p_tke"), "product"),
        (lambda r: r.update(RegionId="999", ComponentSet=[component()]), "region"),
        (lambda r: r.update(BillDay=None), "BillDay"),
        (lambda r: r.update(BillDay="2026-11-20 00:00:01"), "BillDay"),
        (lambda r: r.update(BillDay="2026-11-31 00:00:00"), "BillDay"),
        (lambda r: r.update(BillDay="2026-12-01 00:00:00"), "BillDay"),
        (lambda r: r.update(FeeEndTime=r["FeeBeginTime"]), "interval"),
        (lambda r: r.update(ResourceId="bad"), "identity"),
        (lambda r: r.update(ResourceId="cls-other_np-one"), "cluster"),
        (lambda r: r.update(RegionId="5"), "cluster"),
        (
            lambda r: r["ComponentSet"][0].update(
                ComponentConfig=[{"Name": "地域", "Value": "ap-hongkong"}]
            ),
            "Conflicting billing region",
        ),
        (lambda r: r["ComponentSet"][0].update(ItemCode="sv_011691_unknown_cpu"), "Unreviewed"),
        (lambda r: r["ComponentSet"][0].update(ItemCode="sv_011691_nn_s9e_cpu_new"), "Unreviewed"),
    ],
)
def test_bad_native_billing_fails_closed(profile, mutate, match):
    row = bill("p_011691")
    mutate(row)

    def call(service, action, region, params):
        if action == "DescribeBillDetailForOrganization" and params["BusinessCode"] == "p_011691":
            return {"DetailSet": [row], "Total": 1}
        return api_call(service, action, region, params)

    with pytest.raises((TypeError, ValueError), match=match):
        reader(profile, call).billing_candidates(DAY)


@pytest.mark.parametrize(
    "page",
    [
        {"DetailSet": [], "Total": 1},
        {"DetailSet": [bill()], "Total": 2},
        {"DetailSet": [], "Total": tencent.BILLING_ROW_LIMIT + 1},
        {"DetailSet": [], "Total": True},
        {"DetailSet": []},
        {"DetailSet": None, "Total": 0},
    ],
)
def test_incomplete_over_budget_billing_never_returns_partial(profile, page):
    def call(service, action, region, params):
        if action == "DescribeBillDetailForOrganization":
            return page
        return api_call(service, action, region, params)

    with pytest.raises(ValueError):
        reader(profile, call).billing_candidates(DAY)


@pytest.mark.parametrize("scenario", ["repeated", "budget", "premature_eof"])
def test_billing_full_page_does_not_prove_completion(profile, monkeypatch, scenario):
    # CVM succeeds first, but the TKE-native scan must not yield partial results.
    rows = [{**bill("p_011691"), "ResourceId": f"cls-9zpon9y1_np-{i}"} for i in range(100)]
    offsets = []
    if scenario == "budget":
        monkeypatch.setattr(tencent, "BILLING_ROW_LIMIT", 100)

    def call(service, action, region, params):
        if service != "billing" or params["BusinessCode"] != "p_011691":
            return api_call(service, action, region, params)
        offset = params["Offset"]
        offsets.append(offset)
        if offset == 0:
            return {"DetailSet": rows, "Total": 101 if scenario == "premature_eof" else 100}
        assert offset == 100
        return {"DetailSet": rows if scenario == "repeated" else []}

    match = {"repeated": "Repeated", "budget": "over budget", "premature_eof": "incomplete"}
    with pytest.raises(ValueError, match=match[scenario]):
        reader(profile, call).billing_candidates(DAY)
    assert offsets == ([0] if scenario == "budget" else [0, 100])


def test_billing_scan_has_headroom_above_ten_thousand_and_reads_the_tail(profile):
    total = 10_001
    offsets = []

    def call(service, action, region, params):
        if action != "DescribeBillDetailForOrganization":
            return api_call(service, action, region, params)
        if params["BusinessCode"] != "p_cvm":
            return {"DetailSet": [], "Total": 0}
        offset = params["Offset"]
        offsets.append(offset)
        rows = []
        for index in range(offset, min(offset + params["Limit"], total)):
            row = bill()
            if index < total - 1:
                row.update(
                    ResourceId=f"ins-outside-{index}",
                    BillDay="2026-11-19",
                )
            rows.append(row)
        return {"DetailSet": rows, "Total": total}

    snapshots = reader(profile, call).billing_candidates(DAY)
    assert offsets == list(range(0, total, 100))
    assert len(snapshots) == 1 and snapshots[0]["machine_id"] == "ins-one"


@pytest.fixture
def planning(monkeypatch, profile):
    state = {"contracts": profile["contracts"]}
    enqueue = Mock(return_value={"planned": 1})
    monkeypatch.setattr(runner, "_ready", lambda engine, profile, now: (state, now))
    monkeypatch.setattr(store, "_admit", Mock())
    monkeypatch.setattr(store, "enqueue_machine_day", enqueue)
    monkeypatch.setattr(store, "seed_billed_machines", Mock())
    return enqueue


@pytest.mark.parametrize("partition_prefix", [10, 7], ids=["exact-bill-day", "bill-month"])
@pytest.mark.parametrize("bill_day", [date(2026, 11, 1), date(2027, 1, 1)])
def test_machine_planner_uses_fee_dates_for_late_cross_month_or_year_charges(
    profile, planning, partition_prefix, bill_day
):
    previous = bill_day - timedelta(days=1)
    clock = policy.day_start(bill_day + timedelta(days=3)) + timedelta(hours=6, minutes=30)
    rows = [
        bill(BillDay=str(bill_day), FeeBeginTime=f"{previous} 22:00:00", FeeEndTime=f"{previous} 23:00:00"),
        bill(BillDay=str(bill_day), ResourceId="ins-midnight",
             FeeBeginTime=f"{previous} 23:45:00", FeeEndTime=f"{bill_day} 00:15:00"),
        # A month-wide endpoint can include another partition with overlapping fees.
        bill(BillDay=str(bill_day + timedelta(days=1)), ResourceId="ins-unrequested",
             FeeBeginTime=f"{previous} 22:00:00", FeeEndTime=f"{previous} 23:00:00"),
    ]
    requested = []

    def call(service, action, region, params):
        if service != "billing":
            return api_call(service, action, region, params)
        requested.append((params["BeginTime"][:10], params["BusinessCode"]))
        response_rows = [
            row for row in rows
            if params["BusinessCode"] == row["BusinessCode"]
            and params["BeginTime"][:partition_prefix] == row["BillDay"][:partition_prefix]
        ]
        return {"DetailSet": response_rows, "Total": len(response_rows)}

    result = runner.plan_machines(None, profile, now=clock, reader=reader(profile, call))
    assert requested == [(str(d), p) for d in (previous, bill_day) for p in ("p_cvm", "p_011691")]
    midnight = policy.day_start(bill_day)
    assert [
        (entry.args[1]["machine_id"], start, end)
        for entry in planning.call_args_list for start, end in entry.args[2]
    ] == [
        ("ins-one", midnight - timedelta(hours=2), midnight - timedelta(hours=1)),
        ("ins-midnight", midnight - timedelta(minutes=15), midnight),
        ("ins-midnight", midnight, midnight + timedelta(minutes=15)),
    ]
    assert result["bill_days"] == [str(previous), str(bill_day)]
    assert [(d["usage_date"], d["planned"]) for d in result["days"]] == [
        (str(previous), 2), (str(bill_day), 1)
    ]


def test_machine_planner_scans_default_partitions_and_skips_closed_usage_day_by_kind(profile, planning):
    bill_day = date(2026, 11, 1)
    previous = bill_day - timedelta(days=1)
    clock = policy.day_start(bill_day + timedelta(days=3)) + timedelta(hours=6, minutes=30)
    previous_start = policy.day_start(previous)
    cutoff = previous_start + timedelta(hours=22, minutes=30)
    metric = profile["contracts"]["cvm"]["cpu"]
    metric["verified_horizon_seconds"] = (clock - cutoff).total_seconds() + metric["safety_margin_seconds"]
    repin(profile)
    requests = []

    def call(service, action, region, params):
        if service != "billing":
            return api_call(service, action, region, params)
        partition = params["BeginTime"][:10]
        requests.append(partition)
        rows = [bill(params["BusinessCode"], BillDay=partition,
                     FeeBeginTime=f"{previous} 22:00:00", FeeEndTime=f"{previous} 23:30:00")
                ] if partition == str(bill_day) else []
        return {"DetailSet": rows, "Total": len(rows)}

    result = runner.plan_machines(None, profile, now=clock, reader=reader(profile, call))
    assert requests == [str(previous), str(previous), str(bill_day), str(bill_day)]
    assert result["days"] == [
        {"usage_date": str(previous), "candidates": 2, "planned": 1, "errors": [], "horizon_gaps": 1}
    ]
    planned, = planning.call_args_list
    assert planned.args[1]["resource_class"] == "tke_native"
    assert planned.args[2] == [(previous_start + timedelta(hours=22), previous_start + timedelta(hours=23, minutes=30))]


@pytest.mark.parametrize("product", ["p_cvm", "p_011691"])
def test_planner_keeps_last_minute_of_inclusive_cvm_hourly_bills_only(profile, planning, product):
    fees = [
        (f"{DAY} 00:00:00", f"{DAY} 00:59:59"),
        (f"{DAY} 01:00:00", f"{DAY} 02:00:00"),  # Already half-open.
        (f"{DAY} 02:15:00", f"{DAY} 02:29:59"),  # Not the observed full-hour convention.
        (f"{DAY} 23:00:00", f"{DAY} 23:59:59"),
    ]

    def call(service, action, region, params):
        if service != "billing":
            return api_call(service, action, region, params)
        rows = [bill(product, BillDay=f"{DAY} 00:00:00", FeeBeginTime=start, FeeEndTime=end)
                for start, end in fees] if params["BusinessCode"] == product else []
        return {"DetailSet": rows, "Total": len(rows)}

    clock = policy.day_start(DAY + timedelta(days=4))
    result = runner.plan_machines(None, profile, bill_day=DAY, now=clock, reader=reader(profile, call))
    start = policy.day_start(DAY)
    cvm = product == "p_cvm"
    assert result["days"] == [
        {"usage_date": str(DAY), "candidates": 1, "planned": 1, "errors": [], "horizon_gaps": 0},
    ]
    planned, = planning.call_args_list
    morning = [(0, 120)] if cvm else [(0, 59), (60, 120)]
    assert planned.args[2] == [
        (start + timedelta(minutes=left), start + timedelta(minutes=right))
        for left, right in [*morning, (135, 149), (1380, 1440 if cvm else 1439)]
    ]


def test_long_charge_reports_deferred_tail_and_exact_partition_for_replay(profile, planning):
    clock = policy.day_start(DAY + timedelta(days=4)) + timedelta(hours=6, minutes=30)
    end = policy.day_start(DAY + timedelta(days=6)) + timedelta(hours=10)
    machine = {
        **target("cvm"),
        "observed_from": policy.day_start(DAY),
        "observed_until": end,
    }
    source = Mock(stats={})
    source.billing_candidates.side_effect = lambda day, **_: [machine] if day == DAY else []
    result = runner.plan_machines(None, profile, now=clock, reader=source)
    cutoff = clock - timedelta(minutes=10)
    assert result["deferred"] == [{
        "machine_id": machine["machine_id"], "region": machine["region"], "cluster_id": "",
        "start": cutoff.isoformat(), "end": end.isoformat(), "bill_days": [str(DAY)],
    }]
    assert max(right for call in planning.call_args_list for _, right in call.args[2]) == cutoff
    later = end + timedelta(minutes=10)
    assert not runner.plan_machines(None, profile, bill_day=DAY, now=later, reader=source)["deferred"]


def test_bill_partition_age_is_not_usage_date_retention(profile, planning):
    clock = policy.day_start(DAY + timedelta(days=365)) + timedelta(hours=6, minutes=30)
    start = clock - timedelta(hours=1)
    source = Mock(stats={})
    source.billing_candidates.return_value = [{
        **target("cvm"),
        "observed_from": start, "observed_until": start + timedelta(minutes=5),
    }]
    result = runner.plan_machines(None, profile, bill_days=[DAY], now=clock, reader=source)
    source.billing_candidates.assert_called_once_with(DAY, merge=False)
    assert result["days"][0]["planned"] == 1


def test_billing_spec_disagreements_do_not_conflict_or_reach_machine_planning(profile, planning):
    clock = policy.day_start(DAY + timedelta(days=4))
    cvm, native = bill(), bill("p_011691")
    cvm["ComponentSet"][0]["ComponentConfig"].append({"Name": "机型", "Value": "other"})
    corrected = json.loads(json.dumps(native))
    corrected["ComponentSet"][0].update(UsedAmount="16", UsedAmountUnit="not-a-unit")
    corrected["ComponentSet"][1]["UsedAmount"] = None

    def call(service, action, region, params):
        if service == "billing":
            rows = [native, corrected] if params["BusinessCode"] == "p_011691" else [cvm]
            return {"DetailSet": rows, "Total": len(rows)}
        return api_call(service, action, region, params)

    result = runner.plan_machines(None, profile, bill_day=DAY, now=clock, reader=reader(profile, call))
    assert result["days"][0]["planned"] == 2 and not result["days"][0]["errors"]
    for entry in planning.call_args_list:
        assert not {"instance_type", "cpu_cores", "memory_bytes"} & entry.args[1].keys()


def test_machine_planner_requires_all_partitions_and_products_before_enqueue(profile, planning):
    clock = policy.day_start(DAY + timedelta(days=4))
    call = Mock(side_effect=lambda service, action, region, params: (
        {"DetailSet": [], "Total": 1}
        if service == "billing" and params["BeginTime"].startswith(str(DAY + timedelta(days=1)))
        and params["BusinessCode"] == "p_011691"
        else api_call(service, action, region, params)
    ))
    with pytest.raises(ValueError, match="pagination incomplete"):
        runner.plan_machines(None, profile, now=clock, reader=reader(profile, call))
    planning.assert_not_called()


def test_bill_overlap_and_adjacent_merge_do_not_bridge_gaps():
    row = {
        "machine_id": "np-one",
        "region": "ap-beijing",
        "cluster_id": "cls-9zpon9y1",
        "resource_class": "tke_native",
        "observed_from": START,
        "observed_until": END,
    }
    extend = END + timedelta(minutes=2)
    adjacent = {**row, "observed_from": END, "observed_until": extend}
    later = {
        **row,
        "observed_from": extend + timedelta(minutes=1),
        "observed_until": extend + timedelta(minutes=5),
    }
    merged = tencent.TencentReader._merge_snapshots([later, adjacent, row, {**row, "cpu_cores": 8}])
    assert merged == [{**row, "observed_until": extend}, later]


def test_machine_and_pod_queries_are_independent_exact_and_normalized(profile):
    for kind in ("cvm", "tke_native", "pod"):
        call = Mock(side_effect=api_call)
        source = reader(profile, call)
        points = source.window(START, END, [target(kind)])
        assert len(points) == 2 and {p["metric"] for p in points} == {"cpu", "memory"}
        assert {p["entity"] for p in points} == {
            "uid-one" if kind == "pod" else target(kind)["machine_id"]
        }
        assert all(p["timestamp"].tzinfo == UTC and p["timestamp"] == START for p in points)
        assert {p["unit"] for p in points} == {"absolute" if kind == "pod" else "percent"}
        requests = [
            c.args[3]
            for c in call.call_args_list
            if c.args[1] in {"DescribeStatisticData", "GetMonitorData"}
        ]
        if kind == "pod":
            assert len(requests) == 1 and all(
                n.startswith("K8sPod") for n in requests[0]["MetricNames"]
            )
            dims = {d["Key"]: d["Value"] for d in requests[0]["Conditions"]}
            assert dims == {
                "tke_cluster_instance_id": ["cls-9zpon9y1"],
                "namespace": ["jenkins-tidb"],
                "pod_name": ["build-abc"],
                "un_instance_id": ["ins-historical"],
            }
            assert next(p for p in points if p["metric"] == "memory")["value"] == 2_000_000
        elif kind == "cvm":
            assert len(requests) == 2 and all(r["SpecifyStatistics"] == 1 for r in requests)
        else:
            assert len(requests) == 1 and all(
                n.startswith("K8sNode") for n in requests[0]["MetricNames"]
            )
        assert source.stats["points"] == 2 and source.stats["response_bytes"] > 0


@pytest.mark.parametrize("machines,batch_sizes", [(1, [1, 1]), (5, [4, 4, 1, 1])])
def test_cvm_usage_day_reads_once_per_metric_within_response_budget(profile, machines, batch_sizes):
    end = policy.day_start(policy.usage_date(START)).replace(tzinfo=UTC)
    start = end - timedelta(days=1)
    requests = []

    def call(service, action, region, params):
        if action != "GetMonitorData":
            return api_call(service, action, region, params)
        requests.append(params)
        assert (params["StartTime"], params["EndTime"]) == (start.isoformat(), end.isoformat())
        assert params["Period"] == 60 and params["SpecifyStatistics"] == 1
        stamps = [start.timestamp() + 60 * i for i in range(1441)]
        return {"Period": 60, "DataPoints": [
            {"Dimensions": inst["Dimensions"], "AvgValues": [0] * 1440 + [100], "Timestamps": stamps}
            for inst in params["Instances"]
        ]}

    targets = [target(machine_id=f"ins-{i}") for i in range(machines)]
    points = reader(profile, call).window(start, end, targets)
    assert [len(p["Instances"]) for p in requests] == batch_sizes
    assert [p["MetricName"] for p in requests] == ["CpuUsage", "MemUsage"] * (len(requests) // 2)
    assert len(points) == machines * 1440 * 2
    assert all(p["value"] == 0 and p["timestamp"] < end for p in points)


@pytest.mark.parametrize("minutes", [70, 1440])
@pytest.mark.parametrize("failed", [False, True])
def test_tke_machine_window_collects_bounded_chunks_and_rejects_failing_tail(profile, minutes, failed):
    start = policy.day_start(policy.usage_date(START) - timedelta(days=1)).replace(tzinfo=UTC)
    end = start + timedelta(minutes=minutes)
    chunk_starts = [start + timedelta(minutes=i) for i in range(0, minutes, 30)]
    requests = []

    def call(service, action, region, params):
        if action != "DescribeStatisticData":
            return api_call(service, action, region, params)
        left, right = (datetime.fromisoformat(params[k]) for k in ("StartTime", "EndTime"))
        requests.append((left, right))
        assert params["Period"] == 60
        result = tke_response("tke_native")
        if failed and right == end:
            result["Truncated"] = True
        for series in result["Data"]:
            series["Points"][0]["Values"] = [{"Timestamp": t.timestamp(), "Value": value}
                                             for t, value in ((left, 20), (right, 99))]
        return result

    source = reader(profile, call)
    if failed:
        with pytest.raises(ValueError, match="truncation"):
            source.window(start, end, [target("tke_native")])
        assert source.stats["points"] == 0
    else:
        points = source.window(start, end, [target("tke_native")])
        assert len(points) == 2 * len(chunk_starts) and all(p["value"] == 20 for p in points)
        assert {p["timestamp"] for p in points} == set(chunk_starts)
    assert requests == list(pairwise([*chunk_starts, end]))


def test_long_pod_or_cross_midnight_machine_window_fails_before_source_calls(profile):
    midnight = policy.day_start(policy.usage_date(START)).replace(tzinfo=UTC)
    source = reader(profile)
    with pytest.raises(ValueError, match="Pod read windows"):
        source.window(midnight - timedelta(minutes=31), midnight, [target("pod")])
    with pytest.raises(ValueError, match="Beijing midnight"):
        source.window(midnight - timedelta(minutes=1), midnight + timedelta(minutes=1), [target()])
    assert source.stats["calls"] == 0


def test_historical_node_uses_short_billed_window_and_metric_specific_bucket_fallback(profile):
    day = policy.usage_date(START) - timedelta(days=14)
    start = policy.day_start(day).replace(tzinfo=UTC)
    queried_periods = []

    def call(service, action, region, params):
        if action != "DescribeStatisticData":
            return api_call(service, action, region, params)
        period = params["Period"]
        queried_periods.append(period)
        result = tke_response("tke_native")
        result["Period"] = period
        for i, entry in enumerate(result["Data"]):
            values = [0, 20] if i == 0 and period == 300 else [40] if period == 3600 else [None]
            entry["Points"][0]["Values"] = [
                {"Timestamp": start.timestamp() + period * j, "Value": value}
                for j, value in enumerate(values)
            ]
        return result

    result = reader(profile, call).historical_node_averages(day, {
        "np-one": [(start + timedelta(minutes=4), start + timedelta(minutes=14))],
    })
    assert queried_periods == [300, 3600]
    assert result == {"np-one": {
        "cpu": {"avg": pytest.approx(100 / 6), "period_seconds": 300, "bucket_overlap_seconds": 360},
        "memory": {"avg": 40, "period_seconds": 3600, "bucket_overlap_seconds": 600},
    }}


@pytest.mark.parametrize("mode", ["normal", "storage_limit", "wrong_period"])
def test_historical_node_batches_selectors_and_preserves_finer_metrics(profile, mode):
    day = policy.usage_date(START) - timedelta(days=14)
    start = policy.day_start(day).replace(tzinfo=UTC)
    nodes = [f"np-{i:02d}" for i in range(26)]
    intervals = {node: [(start, start + timedelta(minutes=5))] for node in nodes}
    requests = []
    names = tencent.ALLOWED_METRICS["tke_native"]

    def call(service, action, region, params):
        if action != "DescribeStatisticData":
            return api_call(service, action, region, params)
        cluster, selector = params["Conditions"]
        assert cluster == {"Key": "tke_cluster_instance_id", "Operator": "=",
                           "Value": [profile["cluster_id"]]}
        batch = selector["Value"]
        assert selector["Key"] == "un_instance_id"
        assert selector["Operator"] == ("=" if len(batch) == 1 else "in")
        period = params["Period"]
        requests.append((period, batch))
        if period == 300 and mode == "storage_limit":
            raise TencentCloudSDKException("InvalidParameter", "StartTime exceeds storage time")
        return {"Period": 60 if mode == "wrong_period" else period, "Data": [
            {"MetricName": name, "Points": [
                {"Dimensions": [{"Name": "tke_cluster_instance_id", "Value": profile["cluster_id"]},
                                {"Name": "un_instance_id", "Value": node}],
                 "Values": [{"Timestamp": start.timestamp(), "Value": 20 if period == 300 else 40}]}
                for node in batch if period == 3600 or metric == "cpu" or node == nodes[-1]
            ]} for metric, name in names.items()
        ]}

    source = reader(profile, call)
    if mode == "wrong_period":
        with pytest.raises(ValueError, match="TKE source period/response mismatch"):
            source.historical_node_averages(day, intervals)
        assert requests == [(300, nodes[:25])]
        return

    result = source.historical_node_averages(day, intervals)
    if mode == "storage_limit":
        assert requests == [(300, nodes[:25]), (3600, nodes[:25]), (3600, nodes[25:])]
    else:
        assert requests == [(300, nodes[:25]), (300, nodes[25:]), (3600, nodes[:25])]
    assert set(result) == set(nodes)
    for node in nodes:
        assert set(result[node]) == set(names)
        for metric, estimate in result[node].items():
            fine = mode == "normal" and (metric == "cpu" or node == nodes[-1])
            assert estimate == {"avg": 20 if fine else 40, "period_seconds": 300 if fine else 3600,
                                "bucket_overlap_seconds": 300}


@pytest.mark.parametrize("kind", ["cvm", "tke_native"])
def test_machine_zero_is_observed_and_null_memory_is_not(profile, kind):
    def call(service, action, region, params):
        if action == "GetMonitorData":
            return cvm_response(value=0 if params["MetricName"] == "CpuUsage" else None)
        if action == "DescribeStatisticData":
            reply = tke_response(kind, value=0)
            reply["Data"][1]["Points"][0]["Values"][0]["Value"] = None
            return reply
        return api_call(service, action, region, params)

    assert reader(profile, call).window(START, END, [target(kind)]) == [
        {
            "entity": target(kind)["machine_id"],
            "metric": "cpu",
            "timestamp": START,
            "value": 0,
            "unit": "percent",
        }
    ]


def test_ten_pods_each_get_an_exact_selector_request_and_both_metrics(profile):
    requests = []

    def call(service, action, region, params):
        if action == "DescribeStatisticData":
            conditions = params["Conditions"]
            assert all(c["Operator"] == "=" and len(c["Value"]) == 1 for c in conditions)
            dims = {c["Key"]: c["Value"][0] for c in conditions}
            requests.append(dims)
            return tke_response("pod", **dims)
        return api_call(service, action, region, params)

    targets = [target("pod", pod_uid=f"uid-{i}", pod_name=f"build-{i}") for i in range(10)]
    points = reader(profile, call).window(START, END, targets)
    assert len(requests) == 10
    assert {d["pod_name"] for d in requests} == {t["pod_name"] for t in targets}
    assert all(
        dims == {
            "tke_cluster_instance_id": "cls-9zpon9y1",
            "namespace": "jenkins-tidb",
            "pod_name": f"build-{i}",
            "un_instance_id": "ins-historical",
        }
        for i, dims in enumerate(requests)
    )
    assert len(points) == 20
    assert {(p["entity"], p["metric"]) for p in points} == {
        (t["pod_uid"], metric) for t in targets for metric in ("cpu", "memory")
    }


def test_pod_instance_selector_and_uid_name_reuse_mapping(profile):
    snap = target("pod", node_instance_id="np-historical", pod_uid="uid-new")

    def call(service, action, region, params):
        if action == "DescribeStatisticData":
            assert {d["Key"]: d["Value"] for d in params["Conditions"]}["un_instance_id"] == [
                "np-historical"
            ]
            return tke_response("pod", un_instance_id="np-historical")
        assert service != "billing"
        return api_call(service, action, region, params)

    with pytest.raises(ValueError, match="Unexpected TKE metric identity"):
        reader(profile).window(START, END, [snap])  # Same name, different node instance ID.
    points = reader(profile, call).window(START, END, [snap])
    assert {p["entity"] for p in points} == {"uid-new"}


@pytest.mark.parametrize(
    "snap",
    [
        target("pod", node_instance_id=None, node_query_kind="node", node_query_value="10.0.6.207"),
        target("pod", node_instance_id=None, node_query_kind="un_instance_id", node_query_value="ins-one"),
        target("pod", node_instance_id=""),
        target("pod", node_instance_id="10.0.6.207"),
        target("pod", namespace="unapproved"),
        target("pod", cluster_id="cls-other"),
        target("pod", region="ap-hongkong"),
        target("pod", pod_uid=""),
        target("cvm", machine_id="np-other"),
        target("cvm", cluster_id="cls-other"),
        target("tke_native", resource_class="tke_cvm"),
        target("tke_native", region="ap-unknown"),
    ],
)
def test_invalid_target_fails_before_any_cloud_call(profile, snap):
    call = Mock()
    with pytest.raises(ValueError):
        reader(profile, call).window(START, END, [snap])
    call.assert_not_called()


@pytest.mark.parametrize(
    "begin,end",
    [
        (START, START),
        (START, START + timedelta(minutes=31)),
        (START + timedelta(seconds=1), END),
        (START - timedelta(days=8), END - timedelta(days=8)),
        (START + timedelta(days=1), END + timedelta(days=1)),
    ],
)
def test_time_limits_and_horizon_fail_before_io(profile, begin, end):
    call = Mock()
    with pytest.raises(ValueError):
        reader(profile, call).window(begin, end, [target("pod")])
    call.assert_not_called()


def test_empty_duplicate_targets_and_unknown_targets(profile):
    source = reader(profile)
    assert source.window(START, END, []) == [] and source.stats["calls"] == 0
    assert len(source.window(START, END, [target(), target()])) == 2
    with pytest.raises(ValueError, match="Ambiguous"):
        source.window(START, END, [target("pod"), target("pod", pod_name="another-name")])
    with pytest.raises(ValueError, match="budget"):
        source.window(START, END, [target()] * 10001)
    with pytest.raises(ValueError):
        source.window(START, END, [{"kind": "disk", "region": "ap-beijing"}])


@pytest.mark.parametrize("value", [True, -1, float("nan"), float("inf"), "2"])
def test_invalid_usage_values_fail_not_zero(profile, value):
    def call(service, action, region, params):
        if action == "DescribeStatisticData":
            return tke_response("pod", value)
        return api_call(service, action, region, params)

    with pytest.raises(ValueError):
        reader(profile, call).window(START, END, [target("pod")])


@pytest.mark.parametrize(
    "change", ["identity", "time", "alignment", "metric", "period", "cap", "truncated", "conflict"]
)
def test_tke_strict_identity_time_duplicate_and_truncation_checks(profile, change):
    response = tke_response("pod")
    series = response["Data"][0]["Points"][0]
    if change == "identity":
        series["Dimensions"][0]["Value"] = "cls-other"
    elif change == "time":
        series["Values"][0]["Timestamp"] = (START - timedelta(minutes=1)).timestamp()
    elif change == "alignment":
        series["Values"][0]["Timestamp"] += 1
    elif change == "metric":
        response["Data"][0]["MetricName"] = "DiskUsage"
    elif change == "period":
        response["Period"] = 300
    elif change == "cap":
        response["Data"][0]["Points"] *= 2000
    elif change == "truncated":
        response["Truncated"] = True
    else:
        series["Values"].append({"Timestamp": START.timestamp(), "Value": 9})

    def call(service, action, region, params):
        return (
            response
            if action == "DescribeStatisticData"
            else api_call(service, action, region, params)
        )

    with pytest.raises(ValueError):
        reader(profile, call).window(START, END, [target("pod")])


def test_exact_duplicates_deduplicate_and_nulls_remain_missing(profile):
    response = tke_response("pod")
    response["Data"][0]["Points"] *= 2
    for metric in response["Data"]:
        metric["Points"][0]["Values"][0]["Value"] = None

    def call(service, action, region, params):
        return (
            response
            if action == "DescribeStatisticData"
            else api_call(service, action, region, params)
        )

    assert reader(profile, call).window(START, END, [target("pod")]) == []


@pytest.mark.parametrize("change", ["values", "identity", "arrays", "period", "percent"])
def test_cvm_explicit_average_and_source_checks(profile, change):
    response = cvm_response()
    series = response["DataPoints"][0]
    if change == "values":
        series["Values"] = series.pop("AvgValues")
    elif change == "identity":
        series["Dimensions"][0]["Value"] = "ins-other"
    elif change == "arrays":
        series["AvgValues"].pop()
    elif change == "period":
        response["Period"] = 300
    else:
        series["AvgValues"][0] = 101

    def call(service, action, region, params):
        return response if action == "GetMonitorData" else api_call(service, action, region, params)

    with pytest.raises(ValueError):
        reader(profile, call).window(START, END, [target()])


@pytest.mark.parametrize("flag,value", [("Truncated", True), ("HasMore", True), ("NextToken", "next")])
@pytest.mark.parametrize("empty", [False, True])
def test_cvm_truncated_response_rejects_entire_window(profile, flag, value, empty):
    def call(service, action, region, params):
        response = api_call(service, action, region, params)
        if action == "GetMonitorData" and params["MetricName"] == "MemUsage":
            response[flag] = value
            if empty:
                response["DataPoints"] = []
        return response

    source = reader(profile, call)
    with pytest.raises(ValueError, match="CVM provider response is truncated"):
        source.window(START, END, [target()])
    assert source.stats["points"] == 0


def test_cvm_values_only_allowed_after_explicit_semantics_verification(profile):
    for entry in profile["contracts"]["cvm"].values():
        entry["contract"]["values_avg_verified"] = True
    repin(profile)

    def call(service, action, region, params):
        if action == "GetMonitorData":
            response = cvm_response()
            response["DataPoints"][0]["Values"] = response["DataPoints"][0].pop("AvgValues")
            return response
        return api_call(service, action, region, params)

    assert len(reader(profile, call).window(START, END, [target()])) == 2


@pytest.mark.parametrize("kind,namespace", [("cvm", "QCE/CVM"), ("tke_native", "QCE/TKE2")])
def test_machine_contract_cache_does_not_require_or_validate_pod_metadata(profile, kind, namespace):
    metadata_calls = []
    pod_available = False
    pod_point_calls = []

    def call(service, action, region, params):
        response = api_call(service, action, region, params)
        if action == "DescribeBaseMetrics":
            metadata_calls.append(params["Namespace"])
            if not pod_available:
                response["MetricSet"] = [
                    m for m in response["MetricSet"] if m["MetricName"] != "K8sPodMemWorkingSetBytes"
                ]
        if action == "DescribeStatisticData" and params["MetricNames"][0].startswith("K8sPod"):
            pod_point_calls.append(action)
        return response

    source = reader(profile, call)
    assert len(source.window(START, END, [target(kind)])) == 2
    assert len(source.window(START, END, [target(kind)])) == 2
    assert metadata_calls == [namespace]
    with pytest.raises(ValueError, match="contract differs"):
        source.window(START, END, [target("pod")])
    assert not pod_point_calls

    pod_available = True
    assert len(source.window(START, END, [target("pod")])) == 2
    assert len(source.window(START, END, [target("pod")])) == 2
    assert metadata_calls == [namespace, "QCE/TKE2", "QCE/TKE2"]


def test_account_and_readonly_actions(profile):
    source = reader(profile, lambda *args: {"AccountId": "other"})
    with pytest.raises(ValueError, match="Credential account"):
        source.verify_account()
    for service, action in (
        ("cvm", "DescribeInstances"),
        ("cvm", "DescribeInstanceTypeConfigs"),
        ("cvm", "TerminateInstances"),
        ("sts", "GetMonitorData"),
        ("billing", "DescribeBillDetail"),
    ):
        with pytest.raises(ValueError, match="Non-read-only"):
            source.call(service, action, "ap-beijing")
    with pytest.raises(ValueError, match="region"):
        source.call("sts", "GetCallerIdentity", "ap-unknown")


@pytest.mark.parametrize(
    "overrides",
    [
        {"Unit": "Bytes"},
        {"Periods": [{"Period": "300", "StatType": ["avg"]}]},
        {"Periods": [{"Period": "60", "StatType": ["max"]}]},
    ],
)
def test_target_metric_contract_mismatch_rejected_before_point_reads(profile, overrides):
    def call(service, action, region, params):
        assert action not in {"GetMonitorData", "DescribeStatisticData"}
        response = api_call(service, action, region, params)
        if action == "DescribeBaseMetrics":
            response["MetricSet"][0].update(overrides)
        return response

    with pytest.raises(ValueError, match="contract differs"):
        reader(profile, call).window(START, END, [target()])


def test_retry_attempt_qps_and_response_budgets(profile, monkeypatch):
    clock = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(tencent.time, "monotonic", lambda: clock[0])
    attempts = []

    def call(*args):
        attempts.append(clock[0])
        if len(attempts) == 1:
            return {"Error": {"Code": "RequestLimitExceeded", "Message": "not logged"}}
        if len(attempts) == 2:
            error = RuntimeError("offline transient")
            error.code = "ClientNetworkError"
            raise error
        return {"AccountId": tencent.ACCOUNT_ID}

    source = reader(profile, call, sleep)
    source.verify_account()
    source.call("sts", "GetCallerIdentity", "ap-beijing")
    assert attempts == pytest.approx([0, 1, 3, 3.2])
    assert sleeps == pytest.approx([1, 2, 0.2])
    assert source.stats["calls"] == 4
    source.stats["calls"] = 2000
    with pytest.raises(ValueError, match="request budget"):
        source.call("sts", "GetCallerIdentity", "ap-beijing")
    source = reader(profile, lambda *args: {"Error": {"Code": "InternalError"}})
    with pytest.raises(ValueError, match="Cloud returned"):
        source.call("sts", "GetCallerIdentity", "ap-beijing")
    assert source.stats["calls"] == 3
    source = reader(profile, lambda *args: {"Error": {"Code": "InvalidParameter"}})
    with pytest.raises(ValueError):
        source.call("sts", "GetCallerIdentity", "ap-beijing")
    assert source.stats["calls"] == 1
    source = reader(profile, lambda *args: {"blob": "x" * (16 * 1024**2)})
    with pytest.raises(ValueError, match="response budget"):
        source.call("sts", "GetCallerIdentity", "ap-beijing")
    source = reader(profile)
    source.stats["response_bytes"] = 1024**3
    with pytest.raises(ValueError, match="response budget"):
        source.call("sts", "GetCallerIdentity", "ap-beijing")


def test_sdk_uses_installed_common_client_without_network(profile, monkeypatch):
    from tencentcloud.common.abstract_client import AbstractClient

    source = tencent.TencentReader(profile, sleep=Mock())
    monkeypatch.delenv("TENCENTCLOUD_SECRET_ID", raising=False)
    monkeypatch.delenv("TENCENTCLOUD_SECRET_KEY", raising=False)
    with pytest.raises(ValueError, match="credentials"):
        source.verify_account()
    monkeypatch.setenv("TENCENTCLOUD_SECRET_ID", "offline-test")
    monkeypatch.setenv("TENCENTCLOUD_SECRET_KEY", "offline-test-not-a-secret")
    monkeypatch.setattr(
        AbstractClient,
        "call_json",
        lambda *a, **kw: {"Response": {"AccountId": tencent.ACCOUNT_ID}},
    )
    source.verify_account()
    source.call("sts", "GetCallerIdentity", "ap-beijing")
    assert len(source._clients) == 1


def test_probe_unverified_profile_is_readonly_billing_and_capabilities_only():
    profile = tencent.load_profile(str(EXAMPLE), probe=True)
    call = Mock(side_effect=api_call)
    source = tencent.TencentReader(profile, call=call, sleep=Mock(), probe=True)
    result = tencent.probe(profile, reader=source, bill_day=DAY)
    assert result["bill_day"] == str(DAY)
    assert result["dry_run"] and result["billing_candidates"] == 2 and result["metric_metadata"]
    assert not result["full_replay_horizon_verified"] and not result["unit_conversion_verified"]
    assert not any(m["metric"].startswith("K8sPod") for m in result["metric_metadata"])
    assert {c.args[1] for c in call.call_args_list} == {
        "DescribeBaseMetrics", "DescribeBillDetailForOrganization", "GetCallerIdentity"
    }


@pytest.mark.parametrize("kind", ["cvm", "tke_native"])
def test_machine_queries_actually_batch_provider_requests(profile, kind):
    def call(service, action, region, params):
        if action == "GetMonitorData":
            ids = [item["Dimensions"][0]["Value"] for item in params["Instances"]]
            return {"Period": 60, "DataPoints": [cvm_response(entity)["DataPoints"][0] for entity in ids]}
        if action == "DescribeStatisticData":
            ids = next(c["Value"] for c in params["Conditions"] if c["Key"] == "un_instance_id")
            result = tke_response("tke_native")
            for metric in result["Data"]:
                series = metric["Points"][0]
                metric["Points"] = [{**series, "Dimensions": [
                    {**d, "Value": entity} if d["Name"] == "un_instance_id" else d
                    for d in series["Dimensions"]]} for entity in ids]
            return result
        return api_call(service, action, region, params)
    mock = Mock(side_effect=call)
    prefix = "ins" if kind == "cvm" else "np"
    targets = [target(kind, machine_id=f"{prefix}-{name}") for name in ("one", "two")]
    result = reader(profile, mock).window(START, END, targets)
    assert {p["entity"] for p in result} == {t["machine_id"] for t in targets}
    monitor_calls = [c for c in mock.call_args_list if c.args[1] in {"GetMonitorData", "DescribeStatisticData"}]
    assert len(monitor_calls) == (2 if kind == "cvm" else 1)


def test_configured_business_labels_are_not_a_fixed_schema(tmp_path):
    raw = json.loads(EXAMPLE.read_text())
    raw["labels"] = ["test_campaign"]
    path = tmp_path/"custom-labels.json"
    path.write_text(json.dumps(raw))
    assert tencent.load_profile(str(path), probe=True)["labels"] == ["test_campaign"]
