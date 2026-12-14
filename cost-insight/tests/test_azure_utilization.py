"""Public Azure billing/reader seams; all external access is injected and offline."""
import copy
import io
import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from cost_insight.utilization import azure


def profile(**changes):
    return {
        "account_id": "aaa5414d-7537-4e24-99bd-a7a841221810",
        "tenant_id": "6c865c34-8ff8-4792-bbca-8c9d15efb29d",
        "cloud": "AzureCloud", "credential": "cli",
        "billing_timezone": None, "billing_evidence_reference": "",
        "metric_evidence_reference": "docs/azure-resource-utilization-design.md#10",
        **changes,
    }


@pytest.mark.parametrize("require_source_dates", [False, True])
def test_unverified_billing_contract_refuses_before_external_access(require_source_dates):
    class NoAccess:
        def __getattr__(self, name):
            pytest.fail(f"unverified profile attempted external access: {name}")

    with pytest.raises(ValueError, match="billing.*contract"):
        azure.fetch_inventory(date(2026, 12, 7), profile(), client=NoAccess(),
                              require_source_dates=require_source_dates)


def test_beijing_replay_day_defaults_to_only_d2():
    now = datetime(2026, 12, 8, 16, tzinfo=UTC)  # Beijing Dec 9
    azure.validate_day(date(2026, 12, 7), now=now)
    for day in (date(2026, 12, 8), date(2026, 12, 6)):
        with pytest.raises(ValueError):
            azure.validate_day(day, now=now)
    azure.validate_day(date(2026, 9, 10), now=now, replay_days=90)
    with pytest.raises(ValueError):
        azure.validate_day(date(2026, 9, 9), now=now, replay_days=90)


VMSS = ("/subscriptions/aaa5414d-7537-4e24-99bd-a7a841221810/resourcegroups/"
        "test-infra-westus3-node-rg/providers/microsoft.compute/virtualmachinescalesets/"
        "aks-w3syspool-36264746-vmss/virtualmachines/0")
VM = ("/subscriptions/aaa5414d-7537-4e24-99bd-a7a841221810/resourcegroups/"
      "test-infra-westus3-r2-node-rg/providers/microsoft.compute/virtualmachines/aks-d2ls-zone3-7l2jc")
NAMESPACE = "microsoft.compute/virtualmachinescalesets/virtualmachines"
START, END = "2026-12-06T16:00:00Z", "2026-12-07T16:00:00Z"


def native_response():
    # Independent Batch + ARM FULL values from design §10, not produced by our reader.
    def metric(name, point):
        return {"id": f"{VMSS}/providers/Microsoft.Insights/metrics/{name}",
                "name": {"value": name}, "type": "Microsoft.Insights/metrics", "unit": "Percent",
                "timeseries": [{"metadatavalues": [], "data": [{"timeStamp": START, **point}]}]}
    return {"values": [{"resourceid": VMSS, "namespace": NAMESPACE, "resourceregion": "westus3",
                        "starttime": START, "endtime": END, "interval": "P1D", "value": [
        metric("Percentage CPU", {"average": 2.2132847222222223, "maximum": 3.5, "minimum": 1.92}),
        metric("Available Memory Percentage", {"average": 86, "minimum": 86, "maximum": 86}),
    ]}]}


class Credential:
    def get_token(self, scope):
        assert scope == "https://metrics.monitor.azure.com/.default"
        return SimpleNamespace(token="offline-token")


class Response(io.BytesIO):
    status = 200


class HTTP:
    def __init__(self, payload):
        self.payload = payload
        self.requests = []

    def __call__(self, request, *, timeout):
        self.requests.append(request)
        assert timeout == 30
        return Response(json.dumps(self.payload).encode())


@pytest.mark.parametrize("suffix", ["", " The request also contains another diagnostic."])
def test_resource_unresolvable_not_found_keeps_machine_metrics_unknown(suffix):
    # Sanitized native404 shape captured by the production read-only diagnostic.
    payload = {"error": {"code": "NotFound", "message": (
        "The request includes a resource that could not be resolved, so no metrics could be returned. "
        "The resource metadata may be unavailable. "
        f"Resource: {VMSS}. TraceId: {{offline-trace}}." + suffix)}}

    def unavailable(request, *, timeout):
        raise HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(json.dumps(payload).encode()))

    result = azure.AzureReader(profile(), credential=Credential(), opener=unavailable).daily(
        date(2026, 12, 7), "westus3", "azure_vmss", [VMSS])
    assert result == {VMSS: {"cpu_avg_percent": None, "cpu_peak_percent": None,
                            "memory_avg_percent": None, "memory_peak_percent": None}}


@pytest.mark.parametrize("size", [2, 3])
def test_unavailable_resource_in_batch_does_not_hide_other_machine_metrics(size):
    ids = [VMSS, VMSS[:-1] + "1", VMSS[:-1] + "2"][:size]
    unavailable_id, requests = ids[1], []

    def mixed(request, *, timeout):
        members = json.loads(request.data)["resourceids"]
        requests.append(members)
        if unavailable_id in members:
            error = {"error": {"code": "NotFound", "message": (
                "The request includes a resource that could not be resolved, so no metrics could be returned. "
                f"Resource: {unavailable_id}. TraceId: {{offline-trace}}.")}}
            raise HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(json.dumps(error).encode()))
        values = [json.loads(json.dumps(native_response()).replace(VMSS, member))["values"][0]
                  for member in members]
        return Response(json.dumps({"values": values}).encode())

    result = azure.AzureReader(profile(), credential=Credential(), opener=mixed).daily(
        date(2026, 12, 7), "westus3", "azure_vmss", ids)
    assert result == {member: {
        "cpu_avg_percent": None if member == unavailable_id else 2.2132847222222223,
        "cpu_peak_percent": None if member == unavailable_id else 3.5,
        "memory_avg_percent": None if member == unavailable_id else 14,
        "memory_peak_percent": None if member == unavailable_id else 14,
    } for member in ids}
    assert len(requests) <= size  # Each unavailable response removes exactly one identified member.


def test_all_unavailable_members_remain_unknown_with_bounded_requests():
    ids = [VMSS, VMSS[:-1] + "1", VMSS[:-1] + "2"]
    requests = []

    def unavailable(request, *, timeout):
        members = json.loads(request.data)["resourceids"]
        requests.append(members)
        payload = {"error": {"code": "NotFound", "message": (
            "The request includes a resource that could not be resolved, so no metrics could be returned. "
            f"Resource: {members[0]}. TraceId: {{offline-trace}}.")}}
        raise HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(json.dumps(payload).encode()))

    result = azure.AzureReader(profile(), credential=Credential(), opener=unavailable).daily(
        date(2026, 12, 7), "westus3", "azure_vmss", ids)
    assert set(result) == set(ids) and all(value is None for row in result.values() for value in row.values())
    assert len(requests) == 3  # No re-request of a member already identified as unavailable.


@pytest.mark.parametrize("size", [1, 2])
@pytest.mark.parametrize("status,damage", [
    (400, None), (401, None), (403, None), (409, None),
    (404, "wrong_code"), (404, "wrong_resource"), (404, "wrong_message"),
    (404, "missing_resource"), (404, "prefixed_resource"), (404, "invalid_json"),
    (404, "array"), (404, "nonobject_error"),
])
def test_only_confirmed_requested_resource_unavailability_is_skipped(status, damage, size):
    error = {"code": "NotFound", "message": (
        "The request includes a resource that could not be resolved, so no metrics could be returned. "
        f"Resource: {VMSS}. TraceId: {{offline-trace}}.")}
    if damage == "wrong_code": error["code"] = "AuthorizationFailed"
    elif damage == "wrong_resource": error["message"] = error["message"].replace(VMSS, VMSS + "1")
    elif damage == "wrong_message": error["message"] = f"No route. Resource: {VMSS}. TraceId: {{offline-trace}}."
    elif damage == "missing_resource": error["message"] = error["message"].split("Resource:")[0]
    elif damage == "prefixed_resource": error["message"] = error["message"].replace("Resource:", "LastSuccessfulResource:")
    elif damage == "nonobject_error": error = "NotFound"
    body = b"{" if damage == "invalid_json" else json.dumps([] if damage == "array" else {"error": error}).encode()
    requests = []

    def rejected(request, *, timeout):
        requests.append(request)
        raise HTTPError(request.full_url, status, "HTTP rejected", {}, io.BytesIO(body))

    with pytest.raises(HTTPError) as rejected_error:
        azure.AzureReader(profile(), credential=Credential(), opener=rejected).daily(
            date(2026, 12, 7), "westus3", "azure_vmss", [VMSS, VMSS[:-1] + "1"][:size])
    assert rejected_error.value.code == status
    assert len(requests) == 1  # Auth/unknown failures must not fan out into per-machine requests.


@pytest.mark.parametrize("unit", [None, 'Unspecified', 'Percent'])
@pytest.mark.parametrize("unavailable_metrics", [[0], [1], [0, 1]])
def test_native_http200_metric_not_found_preserves_other_metric_pairs(unavailable_metrics, unit):
    # Actual mixed-availability Batch returned HTTP200 and metric-level NotFound/empty series.
    payload = native_response()
    for index in unavailable_metrics:
        payload['values'][0]['value'][index].update(
            errorCode='NotFound', errorMessage='resource metric currently unavailable',
            unit=unit, timeseries=[])
    result = read_response(payload)
    assert result == {
        'cpu_avg_percent': None if 0 in unavailable_metrics else 2.2132847222222223,
        'cpu_peak_percent': None if 0 in unavailable_metrics else 3.5,
        'memory_avg_percent': None if 1 in unavailable_metrics else 14,
        'memory_peak_percent': None if 1 in unavailable_metrics else 14,
    }


@pytest.mark.parametrize('damage', [
    'data', 'unit', 'id', 'type', 'name', 'status', 'error', 'empty_error', 'message_object', 'series',
])
def test_metric_not_found_does_not_hide_data_or_invalid_contracts(damage):
    payload = native_response()
    metric = payload['values'][0]['value'][0]
    data = metric['timeseries']
    metric.update(errorCode='NotFound', errorMessage='resource metric currently unavailable',
                  unit='Unspecified', timeseries=[])
    if damage == 'data': metric.update(unit='Percent', timeseries=data)
    elif damage == 'unit': metric['unit'] = 'Count'
    elif damage == 'id': metric['id'] = f'{VM}/providers/Microsoft.Insights/metrics/Percentage CPU'
    elif damage == 'type': metric['type'] = 'wrong'
    elif damage == 'name': metric['name']['value'] = 'wrong'
    elif damage == 'status': metric['errorCode'] = 'Forbidden'
    elif damage == 'error': metric['error'] = {'code': 'Forbidden'}
    elif damage == 'empty_error': metric['error'] = {}
    elif damage == 'message_object': metric['errorMessage'] = {'code': 'Forbidden'}
    elif damage == 'series': metric['timeseries'] = {}
    with pytest.raises(ValueError):
        read_response(payload)


def test_http_error_body_also_obeys_the_response_byte_budget():
    def oversized(request, *, timeout):
        raise HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(b" " * (1024**2 + 1)))

    with pytest.raises(ValueError, match="byte budget"):
        azure.AzureReader(profile(), credential=Credential(), opener=oversized).daily(
            date(2026, 12, 7), "westus3", "azure_vmss", [VMSS])


def test_native_vmss_full_day_matches_independent_arm_values():
    http = HTTP(native_response())
    result = azure.AzureReader(profile(), credential=Credential(), opener=http).daily(
        date(2026, 12, 7), "westus3", "azure_vmss", [VMSS])
    assert result == {VMSS: {"cpu_avg_percent": 2.2132847222222223, "cpu_peak_percent": 3.5,
                            "memory_avg_percent": 14, "memory_peak_percent": 14}}
    request = http.requests[0]
    url = urlsplit(request.full_url)
    assert url.scheme == "https" and url.netloc == "westus3.metrics.monitor.azure.com"
    assert parse_qs(url.query) == {
        "api-version": ["2023-10-01"], "metricnamespace": [NAMESPACE],
        "starttime": [START], "endtime": [END], "interval": ["FULL"],
        "aggregation": ["average,minimum,maximum"],
        "metricnames": ["Percentage CPU,Available Memory Percentage"],
    }
    assert request.method == "POST" and json.loads(request.data) == {"resourceids": [VMSS]}


@pytest.mark.parametrize("region", ["westus3", "japaneast"])
@pytest.mark.parametrize("kind,machine_id,namespace", [
    ("azure_vm", VM, "Microsoft.Compute/virtualMachines"),
    ("azure_vmss", VMSS, NAMESPACE),
])
@pytest.mark.parametrize("empty_memory", [False, True])
def test_regional_daily_reader_routes_both_classes_and_preserves_zero_or_missing_memory(
    region, kind, machine_id, namespace, empty_memory,
):
    # Transport/parser fixtures, not additional real-source SKU coverage evidence.
    payload = native_response()
    resource = payload["values"][0]
    resource.update(resourceid=machine_id, namespace=namespace, resourceregion=region)
    for metric in resource["value"]:
        metric["id"] = metric["id"].replace(VMSS, machine_id)
        metric["timeseries"][0]["data"] = [{"timeStamp": START, "minimum": 0, "average": 0, "maximum": 0}]
    if empty_memory:
        resource["value"][1]["timeseries"][0]["data"] = [{"timeStamp": START}]
    http = HTTP(payload)
    result = azure.AzureReader(profile(), credential=Credential(), opener=http).daily(
        date(2026, 12, 7), region, kind, [machine_id],
    )
    assert result == {machine_id: {
        "cpu_avg_percent": 0, "cpu_peak_percent": 0,
        "memory_avg_percent": None if empty_memory else 100,
        "memory_peak_percent": None if empty_memory else 100,
    }}
    url = urlsplit(http.requests[0].full_url)
    assert url.netloc == f"{region}.metrics.monitor.azure.com"
    assert parse_qs(url.query)["metricnamespace"] == [namespace]
    assert parse_qs(url.query)["interval"] == ["FULL"]
    assert json.loads(http.requests[0].data) == {"resourceids": [machine_id]}


def read_response(payload):
    return azure.AzureReader(profile(), credential=Credential(), opener=HTTP(payload)).daily(
        date(2026, 12, 7), "westus3", "azure_vmss", [VMSS])[VMSS]


def test_empty_daily_data_is_unknown_but_valid_extremes_survive():
    payload = native_response()
    metrics = payload["values"][0]["value"]
    metrics[0]["timeseries"][0]["data"] = [{"timeStamp": START}]
    metrics[1]["timeseries"] = []
    assert read_response(payload) == {"cpu_avg_percent": None, "cpu_peak_percent": None,
                                      "memory_avg_percent": None, "memory_peak_percent": None}
    for metric in metrics:
        metric["timeseries"] = [{"data": [{"timeStamp": START, "average": 0,
                                             "minimum": 0, "maximum": 0}]}]
    assert read_response(payload) == {"cpu_avg_percent": 0, "cpu_peak_percent": 0,
                                      "memory_avg_percent": 100, "memory_peak_percent": 100}


@pytest.mark.parametrize("damage", [
    "resource_missing", "resource_duplicate", "resource_wrong", "resource_status", "namespace",
    "region", "starttime", "endtime", "interval", "metric_missing", "metric_duplicate",
    "metric_status", "unit", "series_duplicate", "point_duplicate", "timestamp", "dimensions",
    "incomplete_cpu", "incomplete_memory", "negative", "above100", "nan", "bool", "inverted",
    "error_payload", "wrong_metric_id",
])
def test_http200_does_not_accept_incomplete_or_invalid_daily_evidence(damage):
    payload = native_response()
    resource = payload["values"][0]
    metric = resource["value"][0]
    series = metric["timeseries"][0]
    point = series["data"][0]
    if damage == "resource_missing": payload["values"] = []
    elif damage == "resource_duplicate": payload["values"].append(copy.deepcopy(resource))
    elif damage == "resource_wrong": resource["resourceid"] = VM
    elif damage == "resource_status": resource["errorCode"] = "Forbidden"
    elif damage == "namespace": resource["namespace"] = "wrong"
    elif damage == "region": resource["resourceregion"] = "eastus"
    elif damage in ("starttime", "endtime"): resource[damage] = "2026-12-07T00:00:00Z"
    elif damage == "interval": resource["interval"] = "PT1M"
    elif damage == "metric_missing": resource["value"].pop()
    elif damage == "metric_duplicate": resource["value"].append(copy.deepcopy(metric))
    elif damage == "metric_status": metric["errorCode"] = "Throttled"
    elif damage == "unit": metric["unit"] = "Count"
    elif damage == "series_duplicate": metric["timeseries"].append(copy.deepcopy(series))
    elif damage == "point_duplicate": series["data"].append(copy.deepcopy(point))
    elif damage == "timestamp": point["timeStamp"] = END
    elif damage == "dimensions": series["metadatavalues"] = [{"name": "core", "value": "0"}]
    elif damage == "incomplete_cpu": del point["maximum"]
    elif damage == "incomplete_memory": del resource["value"][1]["timeseries"][0]["data"][0]["minimum"]
    elif damage == "negative": point["average"] = -1
    elif damage == "above100": point["maximum"] = 101
    elif damage == "nan": point["average"] = float("nan")
    elif damage == "bool": point["average"] = True
    elif damage == "inverted": point["average"] = 4
    elif damage == "error_payload": payload = {"error": {"code": "TooManyRequests"}}
    elif damage == "wrong_metric_id": metric["id"] = f"{VM}/providers/Microsoft.Insights/metrics/Percentage CPU"
    with pytest.raises(ValueError):
        read_response(payload)


@pytest.mark.parametrize("metadata", [{}, None, False, 0, ""])
@pytest.mark.parametrize("metric_index", [0, 1])
@pytest.mark.parametrize("empty_data", [False, True])
def test_present_dimension_metadata_must_be_an_empty_list(metadata, metric_index, empty_data):
    payload = native_response()
    series = payload["values"][0]["value"][metric_index]["timeseries"][0]
    series["metadatavalues"] = metadata
    if empty_data:
        series["data"] = []
    with pytest.raises(ValueError, match="unfiltered daily series"):
        read_response(payload)


@pytest.mark.parametrize("metadata_present", [False, True])
@pytest.mark.parametrize("data,cpu,memory", [
    ([], (None, None), (None, None)),
    ([{"timeStamp": START}], (None, None), (None, None)),
    ([{"timeStamp": START, "minimum": None, "average": None, "maximum": None}],
     (None, None), (None, None)),
    ([{"timeStamp": START, "minimum": 0, "average": 0, "maximum": 0}], (0, 0), (100, 100)),
    ([{"timeStamp": START, "minimum": 100, "average": 100, "maximum": 100}], (100, 100), (0, 0)),
])
def test_unfiltered_empty_or_all_null_is_missing_and_real_extremes_survive(metadata_present, data, cpu, memory):
    payload = native_response()
    for metric in payload["values"][0]["value"]:
        series = {"data": data}
        if metadata_present:
            series["metadatavalues"] = []
        metric["timeseries"] = [series]
    assert read_response(payload) == {
        "cpu_avg_percent": cpu[0], "cpu_peak_percent": cpu[1],
        "memory_avg_percent": memory[0], "memory_peak_percent": memory[1],
    }


def test_transport_byte_budget_and_non200_fail_instead_of_empty():
    def too_large(request, *, timeout):
        return Response(b" " * (1024**2 + 1))
    reader = azure.AzureReader(profile(), credential=Credential(), opener=too_large)
    with pytest.raises(ValueError, match="byte budget"):
        reader.daily(date(2026, 12, 7), "westus3", "azure_vmss", [VMSS])
    def forbidden(request, *, timeout):
        response = Response(b"{}")
        response.status = 403
        return response
    reader = azure.AzureReader(profile(), credential=Credential(), opener=forbidden)
    with pytest.raises(ValueError, match="HTTP"):
        reader.daily(date(2026, 12, 7), "westus3", "azure_vmss", [VMSS])


@pytest.mark.parametrize("region,kind,ids", [
    ("westus3", "azure_vmss", []), ("westus3", "azure_vmss", [VMSS] * 4),
    ("westus3", "azure_vmss", [VMSS, VMSS]), ("eastus", "azure_vmss", [VMSS]),
    ("westus3", "azure_vm", [VMSS]), ("westus3", "azure_vmss", [VMSS.upper()]),
    ("westus3", "azure_vm", [VM + "x" * 200]),
])
def test_invalid_batch_identity_is_rejected_without_http(region, kind, ids):
    http = HTTP(native_response())
    reader = azure.AzureReader(profile(), credential=Credential(), opener=http)
    with pytest.raises(ValueError):
        reader.daily(date(2026, 12, 7), region, kind, ids)
    assert http.requests == []


class Billing:
    """BigQuery boundary returning already projected rows, never executing fake SQL."""
    def __init__(self, rows):
        self.rows = rows
        self.queries = []
        self.tables = []
        self.metadata = SimpleNamespace(table_type="TABLE", expires=None, time_partitioning=None,
                                        modified=datetime(2026, 12, 9, tzinfo=UTC), num_rows=105915,
                                        etag="stable")

    def get_table(self, table, **kwargs):
        self.tables.append(table)
        return self.metadata

    def query(self, sql, *, job_config, **kwargs):
        self.queries.append((sql, job_config))
        return SimpleNamespace(total_bytes_processed=6654502, job_id="offline-billing-job",
                               result=lambda **kwargs: iter(self.rows))


def billing_day():
    # Clock is only used to select an allowed date; expected source-day policy is separately checked.
    return (datetime.now(UTC) + timedelta(hours=8)).date() - timedelta(days=2)


def billing_row(**changes):
    # Return BQ's projected shape. Pick a retained component by requested meterName;
    # explicit changes still override any tuple member, enabling contradiction tests.
    meter_name = changes.get("meterName", "D2s v6")
    meter_id, (_, subcategory, service_type) = next(
        ((key, value) for key, value in RETAINED_METERS.items() if value[0] == meter_name),
        ("9d424300-ccf8-5719-bf47-c18596da5b52", RETAINED_METERS["9d424300-ccf8-5719-bf47-c18596da5b52"]),
    )
    return {"account_id": "aaa5414d-7537-4e24-99bd-a7a841221810", "date": billing_day(), "resource_id": VM,
            "quantity": "0.250004", "unitOfMeasure": "1 Hour", "meterId": meter_id,
            "meterName": meter_name, "meterSubCategory": subcategory,
            "region": "US West 3", "chargeType": "Usage",
            "consumedService": "Microsoft.Compute", "meterCategory": "Virtual Machines",
            "additionalInfo": json.dumps({"ServiceType": service_type, "VMName": None}),
            **changes}


def test_verified_utc_discovers_candidates_but_never_assigns_daily_quantity():
    day = billing_day()
    client = Billing([billing_row(date=day - timedelta(days=1)), billing_row(date=day)])
    result = azure.fetch_inventory(day, profile(billing_timezone="UTC", billing_evidence_reference="verified contract"),
                                   client=client)
    assert result["account_id"] == "aaa5414d-7537-4e24-99bd-a7a841221810"
    assert result["usage_date"] == day.isoformat()
    assert result["instances"] == [{"region": "westus3", "machine_id": VM, "resource_class": "azure_vm",
                                    "billed_minutes": None, "memory_supported": True}]
    assert result["source_dates"] == [(day - timedelta(days=1)).isoformat(), day.isoformat()]
    assert result["source_snapshots"]
    assert len(client.queries) == 2
    sql = client.queries[0][0]
    assert "SubscriptionId" in sql and "costInBillingCurrency >" not in sql
    assert "raw_azure_billing.azure_billing_cost_*" not in sql
    assert "LIMIT 50001" in sql
    parameters = {p.name: p.value for p in client.queries[1][1].query_parameters}
    assert parameters["earliest_usage_date"] == day - timedelta(days=1)
    assert parameters["usage_end_date"] == day
    for _, config in client.queries:
        assert config.maximum_bytes_billed == 2 * 1024**3 and config.use_query_cache is False
    assert client.queries[0][1].dry_run is True and not client.queries[1][1].dry_run


@pytest.mark.parametrize("observed_offset", [0, 1])
def test_required_utc_source_dates_reject_either_missing_date(observed_offset):
    day = billing_day() - timedelta(days=35)  # Real-clock D-37, within the historical 45-day opt-in.
    observed = day - timedelta(days=observed_offset)
    missing = day - timedelta(days=1 - observed_offset)
    client = Billing([billing_row(date=observed)])
    with pytest.raises(ValueError, match=f"^Azure billing source dates missing: {missing.isoformat()}$"):
        azure.fetch_inventory(
            day, profile(billing_timezone="UTC", replay_days=45,
                         billing_evidence_reference="operator UTC convention"),
            client=client, require_source_dates=True,
        )
    assert len(client.queries) == 2  # The existing dry-run and one source SELECT only.


@pytest.mark.parametrize("observed_offset", [0, 1])
@pytest.mark.parametrize("explicit_false", [False, True])
def test_ordinary_utc_single_source_date_keeps_candidates_and_honest_metadata(observed_offset, explicit_false):
    day = billing_day()
    observed = day - timedelta(days=observed_offset)
    client = Billing([billing_row(date=observed)])
    result = azure.fetch_inventory(
        day, profile(billing_timezone="UTC", billing_evidence_reference="operator UTC convention"),
        client=client, **({"require_source_dates": False} if explicit_false else {}),
    )
    selected = [(day - timedelta(days=1)).isoformat(), day.isoformat()]
    assert result["source_dates"] == result["selected_source_dates"] == selected
    assert result["observed_source_dates"] == [observed.isoformat()]
    assert result["instances"] == [{"region": "westus3", "machine_id": VM, "resource_class": "azure_vm",
                                    "billed_minutes": None, "memory_supported": True}]
    assert len(client.queries) == 2


@pytest.mark.parametrize("string_dates", [False, True])
def test_required_source_dates_allow_disjoint_machines_and_canonical_observed_metadata(string_dates):
    day = billing_day() - timedelta(days=35)
    previous = day - timedelta(days=1)
    other_vm = VM.replace("westus3", "japaneast")
    dates = [previous, day]
    if string_dates:
        dates = [value.strftime("%Y%m%d") for value in dates]  # Existing ISO parsing, canonical output.
    client = Billing([
        billing_row(date=dates[0]),
        billing_row(date=dates[1], resource_id=other_vm, region="JA East",
                    meterId="f21fca1b-1411-53b6-b7a4-160a40030265"),
    ])
    result = azure.fetch_inventory(
        day, profile(billing_timezone="UTC", replay_days=45,
                     billing_evidence_reference="operator UTC convention"),
        client=client, require_source_dates=True,
    )
    assert {item["machine_id"]: item["region"] for item in result["instances"]} == {
        VM: "westus3", other_vm: "japaneast",
    }
    assert all(item["billed_minutes"] is None for item in result["instances"])
    assert result["source_dates"] == result["selected_source_dates"] == result["observed_source_dates"] == [
        previous.isoformat(), day.isoformat(),
    ]
    assert len(client.queries) == 2


def test_required_beijing_source_date_is_only_the_selected_day_and_preserves_minutes():
    day = billing_day()
    client = Billing([billing_row(date=day, quantity="1")])
    result = azure.fetch_inventory(
        day, profile(billing_timezone="Asia/Shanghai", billing_evidence_reference="verified Beijing source contract"),
        client=client, require_source_dates=True,
    )
    assert result["source_dates"] == result["selected_source_dates"] == result["observed_source_dates"] == [day.isoformat()]
    assert result["instances"][0]["billed_minutes"] == 60
    assert len(client.queries) == 2


@pytest.mark.parametrize("all_unknown", [False, True])
def test_required_date_presence_cannot_admit_unknown_compute_rows(all_unknown):
    day = billing_day()
    previous = billing_row(date=day - timedelta(days=1))
    current = billing_row(date=day, meterId="unknown")
    if all_unknown:
        previous["meterId"] = "unknown"
    with pytest.raises(ValueError, match="compute meter component"):
        azure.fetch_inventory(
            day, profile(billing_timezone="UTC", billing_evidence_reference="operator UTC convention"),
            client=Billing([previous, current]), require_source_dates=True,
        )


@pytest.mark.parametrize("bad_date", [True, datetime(2026, 12, 7, tzinfo=UTC)])
def test_required_source_dates_do_not_bypass_existing_date_type_validation(bad_date):
    with pytest.raises(ValueError, match="out-of-scope compute row"):
        azure.fetch_inventory(
            billing_day(), profile(billing_timezone="UTC", billing_evidence_reference="operator UTC convention"),
            client=Billing([billing_row(date=bad_date)]), require_source_dates=True,
        )


def test_beijing_source_sums_decimal_before_flooring_and_splits_uniform_children():
    parent = VMSS.rsplit("/virtualmachines/", 1)[0]
    client = Billing([
        billing_row(quantity="0.0083334"), billing_row(quantity="0.0083335"),
        billing_row(resource_id=parent, quantity="24", meterName="D4s v6",
                    additionalInfo=json.dumps({"ServiceType": "Standard_D4s_v6", "VMName": "aks-w3syspool-36264746-vmss_0"})),
        billing_row(resource_id=parent, quantity="12", meterName="D4s v6",
                    additionalInfo=json.dumps({"ServiceType": "Standard_D4s_v6", "VMName": "aks-w3syspool-36264746-vmss_1"})),
    ])
    result = azure.fetch_inventory(billing_day(), profile(billing_timezone="Asia/Shanghai",
                                   billing_evidence_reference="verified Beijing source-day contract"), client=client)
    by_id = {i["machine_id"]: i for i in result["instances"]}
    assert by_id[VM]["billed_minutes"] == 1
    assert by_id[VMSS]["billed_minutes"] == 1440
    assert by_id[VMSS[:-1] + "1"]["billed_minutes"] == 720
    assert by_id[VMSS]["resource_class"] == "azure_vmss"


@pytest.mark.parametrize("changes", [
    {"unitOfMeasure": "100 Hours"}, {"quantity": "24.1"},
    {"quantity": "0.250004"}, {"meterName": "D4s v6"},
])
def test_unknown_or_duplicate_duration_is_not_clipped_or_guessed(changes):
    client = Billing([billing_row(), billing_row(**changes)])
    result = azure.fetch_inventory(billing_day(), profile(billing_timezone="Asia/Shanghai",
                                   billing_evidence_reference="verified Beijing contract"), client=client)
    assert result["instances"][0]["billed_minutes"] is None


def test_unobserved_confidential_component_is_not_admitted_from_its_family_name():
    # No confidential billing meter tuple was retained; worker unsupported-memory
    # handling is tested independently, not by pretending this SKU was observed.
    client = Billing([billing_row(meterName="DC2as v5", meterSubCategory="Virtual Machines DCasv5 Series",
                                 additionalInfo='{"ServiceType":"Standard_DC2as_v5"}')])
    with pytest.raises(ValueError, match="compute meter component"):
        azure.fetch_inventory(billing_day(), profile(billing_timezone="UTC",
                              billing_evidence_reference="offline scenario only"), client=client)


@pytest.mark.parametrize("changes", [
    {"region": "East US"}, {"region": ""},
    {"resource_id": VM.replace("aaa5414d", "aaa5414e")}, {"resource_id": VM + "x" * 200},
    {"additionalInfo": "not-json"}, {"additionalInfo": "[]"},
    {"additionalInfo": '{"ServiceType":"Standard_D2s_v6","VMName":"different-vm"}'},
    {"resource_id": VMSS.rsplit("/virtualmachines/", 1)[0],
     "additionalInfo": '{"ServiceType":"Standard_D2s_v6","VMName":"aks-w3syspool-36264746-vmss_abc"}'},
    {"resource_id": VMSS.rsplit("/virtualmachines/", 1)[0],
     "additionalInfo": '{"ServiceType":"Standard_D2s_v6","VMName":"aks-w3syspool-36264746-vmss_0","VMSSName":"other-set"}'},
    {"meterName": "Windows License"}, {"meterSubCategory": "Unknown Compute"},
    {"quantity": "NaN"}, {"quantity": "-1"}, {"quantity": "bad"},
])
def test_bad_billing_identity_or_meter_aborts_the_complete_plan(changes):
    with pytest.raises(ValueError):
        azure.fetch_inventory(billing_day(), profile(billing_timezone="UTC",
                              billing_evidence_reference="verified UTC contract"),
                              client=Billing([billing_row(), billing_row(**changes)]))


@pytest.mark.parametrize("vmssname", [{}, [], False, 0, 42, {"name": "other"}])
def test_non_string_vmss_evidence_cannot_masquerade_as_absent(vmssname):
    parent = VMSS.rsplit("/virtualmachines/", 1)[0]
    row = billing_row(resource_id=parent, additionalInfo=json.dumps({
        "ServiceType": "Standard_D2s_v6", "VMName": parent.rsplit("/", 1)[1] + "_0", "VMSSName": vmssname,
    }))
    with pytest.raises(ValueError, match="VMSS identity"):
        azure.fetch_inventory(
            billing_day(), profile(billing_timezone="UTC", billing_evidence_reference="operator UTC convention"),
            client=Billing([billing_row(), row]),
        )


@pytest.mark.parametrize("vmssname", [None, "", "aks-w3syspool-36264746-vmss"])
def test_optional_or_matching_vmss_name_preserves_uniform_child(vmssname):
    parent = VMSS.rsplit("/virtualmachines/", 1)[0]
    row = billing_row(resource_id=parent, additionalInfo=json.dumps({
        "ServiceType": "Standard_D2s_v6", "VMName": "aks-w3syspool-36264746-vmss_0", "VMSSName": vmssname,
    }))
    result = azure.fetch_inventory(
        billing_day(), profile(billing_timezone="UTC", billing_evidence_reference="operator UTC convention"),
        client=Billing([row]),
    )
    assert result["instances"][0]["machine_id"] == VMSS


@pytest.mark.parametrize("duplicate,valid", [
    ('"ServiceType":42,"ServiceType":"Standard_D2s_v6"', True),
    ('"ServiceType":"Standard_D2s_v6","ServiceType":42', False),
    ('"ServiceType":"Standard_D2s_v6","VMSSName":{},"VMSSName":"aks-w3syspool-36264746-vmss"', True),
    ('"ServiceType":"Standard_D2s_v6","VMSSName":"aks-w3syspool-36264746-vmss","VMSSName":{}', False),
])
def test_original_additional_info_keeps_python_last_key_wins(duplicate, valid):
    parent = VMSS.rsplit("/virtualmachines/", 1)[0]
    row = billing_row(resource_id=parent, additionalInfo=(
        '{"VMName":"aks-w3syspool-36264746-vmss_0",' + duplicate + "}"
    ))
    client = Billing([row])
    cfg = profile(billing_timezone="UTC", billing_evidence_reference="operator UTC convention")
    if valid:
        assert azure.fetch_inventory(billing_day(), cfg, client=client)["instances"][0]["machine_id"] == VMSS
    else:
        with pytest.raises(ValueError):
            azure.fetch_inventory(billing_day(), cfg, client=client)
    assert "JSON_VALUE" not in client.queries[0][0] and "PARSE_JSON" not in client.queries[0][0]


def test_changed_source_and_overbudget_query_do_not_publish_inventory():
    class Changed(Billing):
        def get_table(self, table, **kwargs):
            result = copy.copy(super().get_table(table, **kwargs))
            if len(self.tables) > 2:
                result.etag = "modified during read"
            return result
    with pytest.raises(ValueError, match="snapshot changed"):
        azure.fetch_inventory(billing_day(), profile(billing_timezone="UTC",
                              billing_evidence_reference="verified UTC contract"),
                              client=Changed([billing_row()]))
    class OverBudget(Billing):
        def query(self, *args, **kwargs):
            job = super().query(*args, **kwargs)
            job.total_bytes_processed = 2 * 1024**3 + 1
            return job
    client = OverBudget([billing_row()])
    with pytest.raises(ValueError, match="over-budget"):
        azure.fetch_inventory(billing_day(), profile(billing_timezone="UTC",
                              billing_evidence_reference="verified UTC contract"), client=client)
    assert len(client.queries) == 1  # Only the rejected dry-run, no billable query.


def test_candidate_and_source_caps_fail_instead_of_truncating():
    client = Billing([billing_row(resource_id=VM + str(i)) for i in range(5001)])
    with pytest.raises(ValueError, match="1..5000"):
        azure.fetch_inventory(billing_day(), profile(billing_timezone="UTC",
                              billing_evidence_reference="verified UTC contract"), client=client)
    client = Billing([billing_row()] * 50001)
    with pytest.raises(ValueError, match="row cap"):
        azure.fetch_inventory(billing_day(), profile(billing_timezone="UTC",
                              billing_evidence_reference="verified UTC contract"), client=client)


@pytest.mark.parametrize("location", [("timeseries", {}), ("timeseries", None), ("data", {}), ("data", None)])
def test_only_well_formed_empty_series_are_unknown(location):
    payload = native_response()
    field, value = location
    target = payload["values"][0]["value"][0]
    if field == "data":
        target = target["timeseries"][0]
    target[field] = value
    with pytest.raises(ValueError):
        read_response(payload)


def test_top_level_error_is_not_masked_by_successful_resource():
    payload = native_response()
    payload["error"] = {"code": "PartialFailure"}
    with pytest.raises(ValueError):
        read_response(payload)


def test_disabled_example_loads_but_cannot_authorize_billing_reads():
    loaded = azure.load_profile("config/azure-utilization.example.json")
    assert loaded["billing_timezone"] is None
    assert loaded["billing_evidence_reference"] == ""
    assert loaded["credential"] == "workload_identity"
    assert loaded["replay_days"] == 2
    with pytest.raises(ValueError, match="billing.*contract"):
        azure.validate_profile(loaded, enabled=True)


@pytest.mark.parametrize("changes", [
    {"account_id": "other"}, {"tenant_id": "other"}, {"cloud": "AzureUSGovernment"},
    {"credential": "default"}, {"billing_timezone": "US/Pacific"}, {"replay_days": True},
    {"replay_days": 1}, {"replay_days": 91}, {"metric_evidence_reference": ""},
    {"metric_evidence_reference": None}, {"billing_evidence_reference": None},
    {"client_secret": "must-not-be-persisted"}, {"enabled": True},
    {"metric_evidence_reference": "x" * 2049}, {"billing_evidence_reference": "x" * 2049},
])
def test_profile_rejects_unverified_identity_cloud_and_implicit_credentials(changes):
    with pytest.raises(ValueError):
        azure.validate_profile(profile(**changes))


def test_credential_selection_is_explicit_and_tenant_bound(monkeypatch):
    from azure import identity as azure_identity
    calls = []
    def credential(**kwargs):
        calls.append(kwargs)
        return Credential()
    monkeypatch.setattr(azure_identity, "AzureCliCredential", credential)
    monkeypatch.setattr(azure_identity, "WorkloadIdentityCredential", credential)
    for kind in ("cli", "workload_identity"):
        azure.AzureReader(profile(credential=kind), opener=HTTP(native_response())).daily(
            date(2026, 12, 7), "westus3", "azure_vmss", [VMSS])
    assert calls == [
        {"tenant_id": "6c865c34-8ff8-4792-bbca-8c9d15efb29d", "process_timeout": 30},
        {"tenant_id": "6c865c34-8ff8-4792-bbca-8c9d15efb29d", "connection_timeout": 10,
         "read_timeout": 30, "retry_total": 0},
    ]
    with pytest.raises(ValueError, match="explicit credential"):
        azure.AzureReader()


def test_verified_utc_month_boundary_snapshots_both_physical_months():
    day = billing_day().replace(day=1)
    client = Billing([billing_row(date=day)])
    azure.fetch_inventory(day, profile(billing_timezone="UTC", billing_evidence_reference="verified UTC contract",
                                      replay_days=90), client=client)
    suffixes = {table.rsplit("_", 1)[1] for table in client.tables}
    assert suffixes == {day.strftime("%Y%m%d"), (day - timedelta(days=1)).replace(day=1).strftime("%Y%m%d")}
    sql = client.queries[0][0]
    assert "\nUNION ALL BY NAME\n" in sql
    assert "\nUNION ALL\n" not in sql
    assert "OUTER" not in sql and "CORRESPONDING" not in sql


def test_decimal_rounding_at_full_day_retains_1440_but_not_1441():
    result = azure.fetch_inventory(billing_day(), profile(billing_timezone="Asia/Shanghai",
                                   billing_evidence_reference="verified Beijing contract"),
                                   client=Billing([billing_row(quantity="24.000001")]))
    assert result["instances"][0]["billed_minutes"] == 1440


@pytest.mark.parametrize("level", ["resource", "metric"])
def test_error_message_alone_cannot_be_treated_as_missing_telemetry(level):
    payload = native_response()
    target = payload["values"][0]
    if level == "metric":
        target = target["value"][0]
    target["errorMessage"] = "permission denied"
    with pytest.raises(ValueError):
        read_response(payload)


def test_default_http_transport_rejects_redirect_before_following(monkeypatch):
    from email.message import Message
    from urllib.request import HTTPSHandler
    from urllib.response import addinfourl

    requests = []
    def redirect(handler, request):
        requests.append(request.full_url)
        headers = Message()
        headers["Location"] = "https://unexpected.example/"
        response = addinfourl(io.BytesIO(b""), headers, request.full_url, 302)
        response.msg = "Found"
        return response
    monkeypatch.setattr(HTTPSHandler, "https_open", redirect)
    reader = azure.AzureReader(profile(), credential=Credential())
    with pytest.raises(ValueError, match="redirects"):
        reader.daily(date(2026, 12, 7), "westus3", "azure_vmss", [VMSS])
    assert len(requests) == 1


def test_source_scope_and_contradictory_sku_fail_before_any_inventory_is_returned():
    source_profile = profile(billing_timezone="UTC", billing_evidence_reference="verified UTC contract")
    with pytest.raises(ValueError, match="out-of-scope"):
        azure.fetch_inventory(billing_day(), source_profile,
                              client=Billing([billing_row(account_id="other")]))
    with pytest.raises(ValueError, match="compute meter component"):
        azure.fetch_inventory(billing_day(), source_profile, client=Billing([
            billing_row(), billing_row(meterName="DC2as v5", meterSubCategory="Virtual Machines DCasv5 Series",
                                       additionalInfo='{"ServiceType":"Standard_DC2as_v5"}')]))
    with pytest.raises(ValueError, match="ServiceType"):
        azure.fetch_inventory(billing_day(), source_profile,
                              client=Billing([billing_row(additionalInfo='{"ServiceType":42}')]))


@pytest.mark.parametrize("payload", [None, [], {"values": [None]}])
def test_malformed_json_response_shapes_fail_closed(payload):
    with pytest.raises(ValueError):
        read_response(payload)


def test_public_validators_reject_non_date_and_non_object_inputs():
    with pytest.raises(ValueError):
        azure.validate_profile([])
    with pytest.raises(ValueError):
        azure.validate_day(datetime(2026, 12, 7, tzinfo=UTC))
    reader = azure.AzureReader(profile(), credential=Credential(), opener=HTTP(native_response()))
    with pytest.raises(ValueError):
        reader.daily("2026-12-07", "westus3", "azure_vmss", [VMSS])


# Minimal consumed-field transcription of the retained probe's 20 selected_billing_details.
# The four tuples and all quantity fragments below are independent real-source fixtures;
# no product catalog or collector output is used to generate their expected values.
RETAINED_METERS = {
    "41479ebc-f66f-5da2-96ce-7d0a8bced506": ("E192is v6", "Virtual Machines Esv6 Series", "Standard_E192is_v6"),
    "7aec3132-a70a-59a3-9732-90cc3568ef20": ("D4s v6", "Virtual Machines Dsv6 Series", "Standard_D4s_v6"),
    "9d424300-ccf8-5719-bf47-c18596da5b52": ("D2s v6", "Virtual Machines Dsv6 Series", "Standard_D2s_v6"),
    "f58ef946-550f-5494-8907-99d9aa61ef88": ("Standard_E192s_v7", "Virtual Machines Esv7-series Linux", "Standard_E192s_v7"),
}


def retained_billing_rows():
    node = (f"/subscriptions/{azure.ACCOUNT_ID}/resourceGroups/TEST-INFRA-WESTUS3-NODE-RG/"
            "providers/Microsoft.Compute/")
    r2 = (f"/subscriptions/{azure.ACCOUNT_ID}/resourceGroups/TEST-INFRA-WESTUS3-R2-NODE-RG/"
          "providers/Microsoft.Compute/")
    # date, original ResourceId, meterId, exact quantity, original additionalInfo.VMName
    records = [
        ("2026-12-07", node + "virtualMachineScaleSets/aks-w3pr74296e1-36777150-vmss", "41479ebc-f66f-5da2-96ce-7d0a8bced506", "6.150003", "aks-w3pr74296e1-36777150-vmss_0"),
        ("2026-12-07", node + "virtualMachineScaleSets/aks-w3syspool-36264746-vmss", "7aec3132-a70a-59a3-9732-90cc3568ef20", "24.0", "aks-w3syspool-36264746-vmss_1"),
        ("2026-12-07", node + "virtualMachineScaleSets/aks-w3syspool-36264746-vmss", "7aec3132-a70a-59a3-9732-90cc3568ef20", "24.0", "aks-w3syspool-36264746-vmss_0"),
        ("2026-12-07", node + "virtualMachineScaleSets/aks-w3syspool-36264746-vmss", "7aec3132-a70a-59a3-9732-90cc3568ef20", "24.0", "aks-w3syspool-36264746-vmss_2"),
        ("2026-12-07", node + "virtualMachines/aks-w3vms1-42208203-vms1", "9d424300-ccf8-5719-bf47-c18596da5b52", "24.0", None),
        ("2026-12-07", node + "virtualMachines/aks-w3vms1-42208203-vms307", "9d424300-ccf8-5719-bf47-c18596da5b52", "24.0", None),
        ("2026-12-07", r2 + "virtualMachineScaleSets/aks-syspool-10305777-vmss", "7aec3132-a70a-59a3-9732-90cc3568ef20", "24.0", "aks-syspool-10305777-vmss_2"),
        ("2026-12-07", r2 + "virtualMachineScaleSets/aks-syspool-10305777-vmss", "7aec3132-a70a-59a3-9732-90cc3568ef20", "24.0", "aks-syspool-10305777-vmss_1"),
        ("2026-12-07", r2 + "virtualMachineScaleSets/aks-syspool-10305777-vmss", "7aec3132-a70a-59a3-9732-90cc3568ef20", "24.0", "aks-syspool-10305777-vmss_0"),
        ("2026-12-08", node + "virtualMachineScaleSets/aks-w3syspool-36264746-vmss", "7aec3132-a70a-59a3-9732-90cc3568ef20", "11.0", "aks-w3syspool-36264746-vmss_2"),
        ("2026-12-08", node + "virtualMachineScaleSets/aks-w3syspool-36264746-vmss", "7aec3132-a70a-59a3-9732-90cc3568ef20", "11.0", "aks-w3syspool-36264746-vmss_1"),
        ("2026-12-08", node + "virtualMachineScaleSets/aks-w3syspool-36264746-vmss", "7aec3132-a70a-59a3-9732-90cc3568ef20", "11.0", "aks-w3syspool-36264746-vmss_0"),
        ("2026-12-08", node + "virtualMachines/aks-w3vms1-42208203-vms1", "9d424300-ccf8-5719-bf47-c18596da5b52", "11.0", None),
        ("2026-12-08", node + "virtualMachines/aks-w3vms1-42208203-vms307", "9d424300-ccf8-5719-bf47-c18596da5b52", "11.0", None),
        ("2026-12-08", r2 + "virtualMachineScaleSets/aks-syspool-10305777-vmss", "7aec3132-a70a-59a3-9732-90cc3568ef20", "11.0", "aks-syspool-10305777-vmss_0"),
        ("2026-12-08", r2 + "virtualMachineScaleSets/aks-syspool-10305777-vmss", "7aec3132-a70a-59a3-9732-90cc3568ef20", "11.0", "aks-syspool-10305777-vmss_1"),
        ("2026-12-08", r2 + "virtualMachineScaleSets/aks-syspool-10305777-vmss", "7aec3132-a70a-59a3-9732-90cc3568ef20", "11.0", "aks-syspool-10305777-vmss_2"),
        ("2026-12-08", r2 + "virtualMachines/aks-e192s-v7-perf-6ch9q", "f58ef946-550f-5494-8907-99d9aa61ef88", "0.133336", None),
        ("2026-12-08", r2 + "virtualMachines/aks-e192s-v7-perf-6ch9q", "f58ef946-550f-5494-8907-99d9aa61ef88", "0.300005", None),
        ("2026-12-08", r2 + "virtualMachines/aks-e192s-v7-perf-6ch9q", "f58ef946-550f-5494-8907-99d9aa61ef88", "2.983352", None),
    ]
    rows = []
    for day, resource_id, meter_id, quantity, vmname in records:
        meter, subcategory, service = RETAINED_METERS[meter_id]
        rows.append({"date": date.fromisoformat(day), "resource_id": resource_id, "region": "US West 3",
                     "account_id": azure.ACCOUNT_ID, "consumedService": "Microsoft.Compute",
                     "meterCategory": "Virtual Machines", "chargeType": "Usage", "quantity": quantity,
                     "unitOfMeasure": "1 Hour", "meterId": meter_id, "meterName": meter,
                     "meterSubCategory": subcategory,
                     "additionalInfo": json.dumps({"ServiceType": service, "VMName": vmname})})
    return rows


def retained_clock(monkeypatch):
    monkeypatch.setattr(azure, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 12, 10, 1, tzinfo=UTC)))


@pytest.mark.parametrize("timezone", ["UTC", "Asia/Shanghai"])
@pytest.mark.parametrize("day", [date(2026, 12, 7), date(2026, 12, 8)])
def test_retained_selected_billing_details_accept_exact_compute_components(monkeypatch, timezone, day):
    retained_clock(monkeypatch)
    # These are hypothetical source-TZ fixtures, not a claim about the real raw date timezone.
    rows = [r for r in retained_billing_rows() if r["date"] == day
            or (timezone == "UTC" and r["date"] == day - timedelta(days=1))]
    assert len(rows) == (20 if day.day == 8 and timezone == "UTC" else 11 if day.day == 8 else 9)
    result = azure.fetch_inventory(day, profile(billing_timezone=timezone, replay_days=3,
                                   billing_evidence_reference="offline scenario only"), client=Billing(rows))
    candidates = result["instances"]
    assert len(candidates) == (10 if day.day == 8 and timezone == "UTC" else 9)
    if timezone == "UTC":
        assert all(i["billed_minutes"] is None for i in candidates)
    if day.day == 8:
        perf = next(i for i in candidates if i["machine_id"].endswith("aks-e192s-v7-perf-6ch9q"))
        assert perf["billed_minutes"] == (205 if timezone == "Asia/Shanghai" else None)
    else:
        large = next(i for i in candidates if "aks-w3pr74296e1-36777150-vmss" in i["machine_id"])
        assert large["billed_minutes"] == (369 if timezone == "Asia/Shanghai" else None)


@pytest.mark.parametrize("changes", [
    {"meterId": "11111111-2222-4333-8444-555555555555"},
    {"meterId": None},
    {"meterId": "7aec3132-a70a-59a3-9732-90cc3568ef20"},
    {"meterName": "D4s v6"},
    {"meterName": "ZZ99_License"}, {"meterSubCategory": "Virtual Machines Unverified Series"},
    {"additionalInfo": '{"ServiceType":"Standard_D2ls_v6"}'},
    {"meterId": "11111111-2222-4333-8444-555555555555", "meterName": "ZZ99_License",
     "meterSubCategory": "Virtual Machines Unverified Series",
     "additionalInfo": '{"ServiceType":"Standard_D2ls_v6"}'},
])
@pytest.mark.parametrize("mixed", [False, True])
def test_unknown_or_contradictory_component_refuses_the_complete_day(monkeypatch, changes, mixed):
    retained_clock(monkeypatch)
    good = next(r for r in retained_billing_rows()
                if r["date"] == date(2026, 12, 8) and r["meterName"] == "D2s v6")
    bad = {**good, **changes}
    with pytest.raises(ValueError, match="compute.*meter|compute.*component"):
        azure.fetch_inventory(date(2026, 12, 8), profile(billing_timezone="Asia/Shanghai",
                              billing_evidence_reference="offline scenario only"),
                              client=Billing([good, bad] if mixed else [bad]))


@pytest.mark.parametrize("raw, projected", [
    ({"location": "US West 3", "resourceLocation": "", "meterRegion": "East US"}, "US West 3"),
    ({"location": "US West 3", "resourceLocation": "East US", "meterRegion": None}, "US West 3"),
    ({"location": "", "resourceLocation": "US West 3", "meterRegion": "East US"}, "US West 3"),
    ({"location": None, "resourceLocation": "", "meterRegion": "US West 3"}, "US West 3"),
    ({"location": "", "resourceLocation": None, "meterRegion": "US West 3"}, "US West 3"),
    ({"location": None, "resourceLocation": None, "meterRegion": None}, None),
    ({"location": "East US", "resourceLocation": "US West 3", "meterRegion": "US West 3"}, "East US"),
])
def test_region_projection_uses_probe_precedence_and_nulls(monkeypatch, raw, projected):
    retained_clock(monkeypatch)
    # BQ returns projected rows; this fake does not pretend to execute BigQuery SQL.
    # Each literal projected value is the expected COALESCE/NULLIF result for raw inputs.
    row = next(r for r in retained_billing_rows() if r["date"] == date(2026, 12, 8) and r["meterName"] == "D2s v6")
    client = Billing([{**row, **raw, "region": projected}])
    cfg = profile(billing_timezone="Asia/Shanghai", billing_evidence_reference="offline scenario only")
    if projected == "US West 3":
        assert azure.fetch_inventory(date(2026, 12, 8), cfg, client=client)["instances"][0]["region"] == "westus3"
    else:
        with pytest.raises(ValueError, match="region"):
            azure.fetch_inventory(date(2026, 12, 8), cfg, client=client)
    assert "COALESCE(NULLIF(location,''),NULLIF(resourceLocation,''),meterRegion) AS region" in client.queries[0][0]


# Complete literal tuples transcribed from source_census_complete.catalog in the
# retained 2026-10-31..2026-12-08 source census (57,172 rows, 24 groups).
# These are billing evidence, not a claim that metrics were sampled on every SKU.
CENSUS_METERS = [
    ("JA East", "0784e046-0a27-557a-9765-d10781b097c9", "D2ls v6", "Virtual Machines Dlsv6 Series", "Standard_D2ls_v6"),
    ("JA East", "c450d2d5-b2d7-59b9-a104-e4d6fee01715", "D4ls v6", "Virtual Machines Dlsv6 Series", "Standard_D4ls_v6"),
    ("JA East", "78c3f31e-4f20-52f6-8e8e-bda27fa533ba", "D8ls v6", "Virtual Machines Dlsv6 Series", "Standard_D8ls_v6"),
    ("JA East", "0df2e9a6-8ea6-500c-9ff3-f0c782226f8a", "D16ls v6", "Virtual Machines Dlsv6 Series", "Standard_D16ls_v6"),
    ("JA East", "f21fca1b-1411-53b6-b7a4-160a40030265", "D2s v6", "Virtual Machines Dsv6 Series", "Standard_D2s_v6"),
    ("JA East", "d562b55a-c1a4-5d7d-8c12-c8d1a9148ec7", "D4s v6", "Virtual Machines Dsv6 Series", "Standard_D4s_v6"),
    ("JA East", "eecef91e-c9e7-5bac-b2ca-dd76efa01ea8", "D8s v6", "Virtual Machines Dsv6 Series", "Standard_D8s_v6"),
    ("JA East", "233d3920-f2a0-5a22-9404-876db3f4c343", "D16s v6", "Virtual Machines Dsv6 Series", "Standard_D16s_v6"),
    ("US West 3", "6d897ee4-7825-5565-a255-198c0a764ab5", "D2ls v6", "Virtual Machines Dlsv6 Series", "Standard_D2ls_v6"),
    ("US West 3", "0a0b25a9-2393-5504-b3ec-96e6ccd3c75a", "D4ls v6", "Virtual Machines Dlsv6 Series", "Standard_D4ls_v6"),
    ("US West 3", "2694c1d1-367a-5d18-95ee-8a9daed9a9be", "D8ls v6", "Virtual Machines Dlsv6 Series", "Standard_D8ls_v6"),
    ("US West 3", "de9cad95-f647-59e4-abb3-985d075134e0", "D16ls v6", "Virtual Machines Dlsv6 Series", "Standard_D16ls_v6"),
    ("US West 3", "9d424300-ccf8-5719-bf47-c18596da5b52", "D2s v6", "Virtual Machines Dsv6 Series", "Standard_D2s_v6"),
    ("US West 3", "7aec3132-a70a-59a3-9732-90cc3568ef20", "D4s v6", "Virtual Machines Dsv6 Series", "Standard_D4s_v6"),
    ("US West 3", "aa3dded8-b5c4-545a-b115-a47394e149c8", "D8s v6", "Virtual Machines Dsv6 Series", "Standard_D8s_v6"),
    ("US West 3", "93407443-98ad-5168-b32d-cf2e16173ad9", "D16s v6", "Virtual Machines Dsv6 Series", "Standard_D16s_v6"),
    ("JA East", "9bde273f-7dec-5b39-90db-3f42df854af9", "D32s v6", "Virtual Machines Dsv6 Series", "Standard_D32s_v6"),
    ("US West 3", "386bbf68-7559-5e3a-a3a0-3ba55626a934", "D32ls v6", "Virtual Machines Dlsv6 Series", "Standard_D32ls_v6"),
    ("US West 3", "e0da49fc-4a71-5125-b6ea-46b1f84b7612", "D32s v6", "Virtual Machines Dsv6 Series", "Standard_D32s_v6"),
    ("US West 3", "41479ebc-f66f-5da2-96ce-7d0a8bced506", "E192is v6", "Virtual Machines Esv6 Series", "Standard_E192is_v6"),
    ("US West 3", "f52a1b8e-a21b-581b-b8d4-87d04e343ca6", "L8s v4", "Virtual Machines Lsv4 Series", "Standard_L8s_v4"),
    ("US West 3", "4b8cc3d2-a81c-5ef2-89ef-b039dffd2909", "B2als v2", "Virtual Machines Basv2 Series", "Standard_B2als_v2"),
    ("US West 3", "f5f8bd5a-9700-5132-947d-c560afb19ac1", "D192s v6", "Virtual Machines Dsv6 Series", "Standard_D192s_v6"),
    ("US West 3", "f58ef946-550f-5494-8907-99d9aa61ef88", "Standard_E192s_v7", "Virtual Machines Esv7-series Linux", "Standard_E192s_v7"),
]


@pytest.mark.parametrize("raw_region,meter_id,meter,subcategory,service", CENSUS_METERS)
@pytest.mark.parametrize("kind,machine_id", [("azure_vm", VM), ("azure_vmss", VMSS)])
def test_source_census_exact_components_discover_both_machine_classes(
    raw_region, meter_id, meter, subcategory, service, kind, machine_id,
):
    source_id = machine_id if kind == "azure_vm" else machine_id.rsplit("/virtualmachines/", 1)[0]
    vmname = None if kind == "azure_vm" else source_id.rsplit("/", 1)[1] + "_0"
    row = billing_row(resource_id=source_id, region=raw_region, meterId=meter_id,
                      meterName=meter, meterSubCategory=subcategory,
                      additionalInfo=json.dumps({"ServiceType": service, "VMName": vmname}))
    result = azure.fetch_inventory(
        billing_day(), profile(billing_timezone="UTC", billing_evidence_reference="operator UTC convention"),
        client=Billing([row]),
    )
    assert result["instances"] == [{
        "region": "japaneast" if raw_region == "JA East" else "westus3", "machine_id": machine_id,
        "resource_class": kind, "billed_minutes": None, "memory_supported": True,
    }]


@pytest.mark.parametrize("raw_region,meter_id,meter,subcategory,service", CENSUS_METERS)
@pytest.mark.parametrize("field", ["meterId", "meterName", "meterSubCategory", "ServiceType"])
def test_census_components_remain_exact_and_unknown_rows_abort_the_day(
    raw_region, meter_id, meter, subcategory, service, field,
):
    row = billing_row(region=raw_region, meterId=meter_id, meterName=meter,
                      meterSubCategory=subcategory, additionalInfo=json.dumps({"ServiceType": service}))
    if field == "ServiceType":
        row["additionalInfo"] = json.dumps({"ServiceType": service + "_unknown"})
    else:
        row[field] += "_unknown"
    with pytest.raises(ValueError, match="compute meter component"):
        azure.fetch_inventory(
            billing_day(), profile(billing_timezone="UTC", billing_evidence_reference="operator UTC convention"),
            client=Billing([billing_row(), row]),
        )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("previous_source_date", [False, True])
def test_same_normalized_machine_id_with_conflicting_region_aborts_the_day(reverse, previous_source_date):
    day = billing_day()
    rows = [billing_row(), billing_row(
        resource_id=VM.upper(), region="JA East", meterId="f21fca1b-1411-53b6-b7a4-160a40030265",
        date=day - timedelta(days=int(previous_source_date)),
    )]
    with pytest.raises(ValueError, match="conflicting.*identity"):
        azure.fetch_inventory(
            day, profile(billing_timezone="UTC", billing_evidence_reference="operator UTC convention"),
            client=Billing(rows[::-1] if reverse else rows),
        )


def test_disjoint_regions_remain_separate_candidates_in_one_plan():
    other_vm = VM.replace("westus3", "japaneast")
    result = azure.fetch_inventory(
        billing_day(), profile(billing_timezone="UTC", billing_evidence_reference="operator UTC convention"),
        client=Billing([billing_row(), billing_row(resource_id=other_vm, region="JA East",
                                                  meterId="f21fca1b-1411-53b6-b7a4-160a40030265")]),
    )
    assert {i["machine_id"]: i["region"] for i in result["instances"]} == {VM: "westus3", other_vm: "japaneast"}
    assert all(i["billed_minutes"] is None and i["memory_supported"] is True for i in result["instances"])


def test_parent_derived_vmss_child_cannot_be_reclassified_as_standalone():
    parent = VMSS.rsplit("/virtualmachines/", 1)[0]
    with pytest.raises(ValueError):
        azure.fetch_inventory(
            billing_day(), profile(billing_timezone="UTC", billing_evidence_reference="operator UTC convention"),
            client=Billing([
                billing_row(resource_id=parent, additionalInfo=json.dumps({
                    "ServiceType": "Standard_D2s_v6", "VMName": parent.rsplit("/", 1)[1] + "_0",
                })),
                billing_row(resource_id=VMSS),
            ]),
        )


def test_standalone_missing_memory_preserves_valid_cpu():
    payload = native_response()
    resource = payload["values"][0]
    resource["resourceid"] = VM
    resource["namespace"] = "Microsoft.Compute/virtualMachines"
    for metric in resource["value"]:
        metric["id"] = metric["id"].replace(VMSS, VM)
    resource["value"][1]["timeseries"][0]["data"] = []
    reader = azure.AzureReader(profile(), credential=Credential(), opener=HTTP(payload))
    assert reader.daily(date(2026, 12, 7), "westus3", "azure_vm", [VM]) == {
        VM: {"cpu_avg_percent": 2.2132847222222223, "cpu_peak_percent": 3.5,
             "memory_avg_percent": None, "memory_peak_percent": None}}
