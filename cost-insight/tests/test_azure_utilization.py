"""Public Azure billing/reader seams; all external access is injected and offline.

Metric values are synthetic offline fixtures, not measured UTC-day observations.
"""
import copy
import io
import json
import socket
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest
from google.auth.credentials import AnonymousCredentials
from google.cloud import bigquery
from google.cloud.bigquery.query import _QueryResults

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


@pytest.fixture(autouse=True)
def controlled_utc_clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = datetime(2026, 12, 10, 1, tzinfo=UTC)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    # Preserve datetime.combine used by the real reader's UTC window calculation.
    monkeypatch.setattr(azure, "datetime", Clock)


def test_utc_replay_day_defaults_to_only_d2():
    now = datetime(2026, 12, 8, 16, tzinfo=UTC)  # Still UTC Dec 8, despite Beijing Dec 9.
    azure.validate_day(date(2026, 12, 6), now=now)
    for day in (date(2026, 12, 7), date(2026, 12, 5)):
        with pytest.raises(ValueError):
            azure.validate_day(day, now=now)
    azure.validate_day(date(2026, 9, 9), now=now, replay_days=90)
    with pytest.raises(ValueError):
        azure.validate_day(date(2026, 9, 8), now=now, replay_days=90)


VMSS = ("/subscriptions/aaa5414d-7537-4e24-99bd-a7a841221810/resourcegroups/"
        "test-infra-westus3-node-rg/providers/microsoft.compute/virtualmachinescalesets/"
        "aks-w3syspool-36264746-vmss/virtualmachines/0")
VM = ("/subscriptions/aaa5414d-7537-4e24-99bd-a7a841221810/resourcegroups/"
      "test-infra-westus3-r2-node-rg/providers/microsoft.compute/virtualmachines/aks-d2ls-zone3-7l2jc")
NAMESPACE = "microsoft.compute/virtualmachinescalesets/virtualmachines"
START, END = "2026-12-07T00:00:00Z", "2026-12-08T00:00:00Z"


def native_response():
    # Retained numbers are now synthetic UTC transport fixtures, not real UTC measurements.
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


def test_native_vmss_full_day_matches_synthetic_offline_values():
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
    elif damage in ("starttime", "endtime"): resource[damage] = "2026-12-07T16:00:00Z"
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


BILLING_VIEW = "warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.azure_resource_daily_cost"
SOURCE_BYTES = 6654502


class Billing:
    """Offline public-view IO; records query contracts without interpreting SQL."""
    def __init__(self, rows):
        self.rows = rows
        self.queries = []
        self.query_options = []
        self.tables = []
        self.result_options = []
        self.jobs = []
        self.closed = False
        self.cancelled = False
        self.metadata = SimpleNamespace(location="us-west1", table_type="VIEW",
                                        modified=datetime(2026, 12, 9, tzinfo=UTC), etag="stable")

    def get_table(self, table, **kwargs):
        self.tables.append(table)
        return copy.copy(self.metadata)

    def query(self, sql, *, job_config, **kwargs):
        self.queries.append((sql, copy.deepcopy(job_config)))
        self.query_options.append(kwargs)

        def result(**options):
            self.result_options.append(options)
            return iter(self.rows)

        def cancel(**options):
            self.cancelled = True
            return True

        job = SimpleNamespace(total_bytes_processed=SOURCE_BYTES, total_bytes_billed=SOURCE_BYTES,
                              job_id="offline-billing-job", result=result, cancel=cancel)
        self.jobs.append(job)
        return job

    def close(self):
        self.closed = True


def billing_day():
    return date(2026, 12, 8)  # D-2 of this file's controlled UTC clock.


def billing_row(**changes):
    # Literal public-view projection: no ServiceType/additionalInfo is available.
    return {"account_id": "aaa5414d-7537-4e24-99bd-a7a841221810",
            "usage_date": billing_day(), "resource_id": VM,
            "usage_quantity": "0.250004", "usage_unit": "1 Hour",
            "sku": "9d424300-ccf8-5719-bf47-c18596da5b52", "sku_description": "D2s v6",
            "usage_type": "Virtual Machines Dsv6 Series", "region": "westus3",
            "charge_type": "Usage", "service_code": "Microsoft.Compute", **changes}


def source_profile(**changes):
    return profile(billing_timezone="UTC", billing_evidence_reference="approved UTC source contract", **changes)


def test_verified_utc_discovers_only_same_day_candidates_without_assigning_minutes():
    day = billing_day()
    client = Billing([billing_row()])
    result = azure.fetch_inventory(day, source_profile(), client=client)
    assert result["account_id"] == "aaa5414d-7537-4e24-99bd-a7a841221810"
    assert result["usage_date"] == day.isoformat()
    assert result["instances"] == [{"region": "westus3", "machine_id": VM, "resource_class": "azure_vm",
                                    "billed_minutes": None, "memory_supported": True}]
    assert result["source_dates"] == result["selected_source_dates"] == result["observed_source_dates"] == [
        day.isoformat(),
    ]
    snapshot = result["source_snapshots"]
    assert snapshot["table"] == BILLING_VIEW
    assert snapshot["view_etag"] == "stable"
    assert snapshot["view_modified"] == client.metadata.modified.isoformat()
    assert snapshot["query_job_id"] == "offline-billing-job"
    assert snapshot["query_bytes_billed"] == SOURCE_BYTES
    assert snapshot["source_rows"] == 1
    assert client.tables == [BILLING_VIEW, BILLING_VIEW]
    assert len(client.queries) == 2
    assert client.queries[0][0] == client.queries[1][0]
    sql = client.queries[0][0]
    assert f"`{BILLING_VIEW}`" in sql and "usage_date = @usage_date" in sql
    assert "raw_azure_billing" not in sql and "UNION" not in sql
    assert "additionalInfo" not in sql and "ServiceType" not in sql
    assert "costInBillingCurrency" not in sql and "LIMIT 50001" in sql
    for _, config in client.queries:
        assert {p.name: p.value for p in config.query_parameters} == {
            "account_id": azure.ACCOUNT_ID, "usage_date": day,
        }
        assert config.maximum_bytes_billed == 1024**3 and config.use_query_cache is False
    assert client.queries[0][1].dry_run is True and not client.queries[1][1].dry_run
    assert client.queries[1][1].to_api_repr()["jobTimeoutMs"] == "120000"
    assert client.query_options == [{"location": "us-west1", "retry": None, "job_retry": None, "timeout": 20}] * 2
    assert client.result_options == [{"timeout": 120, "page_size": 1000, "retry": None, "job_retry": None}]
    assert client.closed is False  # The injected client remains owned by its caller.


@pytest.mark.parametrize("require_source_dates", [False, True])
@pytest.mark.parametrize("offset", [-1, 1])
@pytest.mark.parametrize("mixed", [False, True])
def test_returned_other_utc_day_aborts_instead_of_leaking_candidates(require_source_dates, offset, mixed):
    wrong_day = billing_row(usage_date=billing_day() + timedelta(days=offset), resource_id=VM + "-other")
    with pytest.raises(ValueError, match="out-of-scope"):
        azure.fetch_inventory(billing_day(), source_profile(),
                              client=Billing([billing_row(), wrong_day] if mixed else [wrong_day]),
                              require_source_dates=require_source_dates)


@pytest.mark.parametrize("require_source_dates", [False, True])
def test_empty_selected_source_day_is_never_a_publishable_inventory(require_source_dates):
    client = Billing([])
    message = f"^Azure billing source dates missing: {billing_day()}$" if require_source_dates else "1..5000"
    with pytest.raises(ValueError, match=message):
        azure.fetch_inventory(billing_day(), source_profile(), client=client,
                              require_source_dates=require_source_dates)
    assert len(client.queries) == 2


@pytest.mark.parametrize("explicit_false", [False, True])
def test_ordinary_source_selection_is_exactly_the_observed_utc_day(explicit_false):
    result = azure.fetch_inventory(
        billing_day(), source_profile(), client=Billing([billing_row()]),
        **({"require_source_dates": False} if explicit_false else {}),
    )
    assert result["source_dates"] == result["selected_source_dates"] == result["observed_source_dates"] == [
        billing_day().isoformat(),
    ]


def test_required_historical_source_presence_accepts_same_day_disjoint_machines():
    day = billing_day() - timedelta(days=35)  # Controlled UTC D-37, inside the explicit 45-day horizon.
    other_vm = VM.replace("westus3", "japaneast")
    result = azure.fetch_inventory(
        day, source_profile(replay_days=45), client=Billing([
            billing_row(usage_date=day),
            billing_row(usage_date=day, resource_id=other_vm, region="japaneast",
                        sku="f21fca1b-1411-53b6-b7a4-160a40030265"),
        ]), require_source_dates=True,
    )
    assert {item["machine_id"]: item["region"] for item in result["instances"]} == {
        VM: "westus3", other_vm: "japaneast",
    }
    assert all(item["billed_minutes"] is None for item in result["instances"])
    assert result["source_dates"] == result["selected_source_dates"] == result["observed_source_dates"] == [
        day.isoformat(),
    ]


@pytest.mark.parametrize("mixed", [False, True])
def test_required_date_presence_does_not_admit_unknown_compute_components(mixed):
    bad = billing_row(sku="unknown")
    with pytest.raises(ValueError, match="compute.*component"):
        azure.fetch_inventory(billing_day(), source_profile(),
                              client=Billing([billing_row(), bad] if mixed else [bad]), require_source_dates=True)


@pytest.mark.parametrize("bad_date", [True, None, "2026-12-08", "20261208", datetime(2026, 12, 8, tzinfo=UTC)])
def test_required_source_presence_does_not_bypass_public_view_date_type(bad_date):
    with pytest.raises(ValueError, match="out-of-scope"):
        azure.fetch_inventory(billing_day(), source_profile(),
                              client=Billing([billing_row(usage_date=bad_date)]), require_source_dates=True)


@pytest.mark.parametrize("quantity", ["0.0083334", "0.0083335", "0.250004", "24", "24.000001", "24.1"])
@pytest.mark.parametrize("duplicate", [False, True])
def test_positive_fractional_or_duplicate_usage_never_guesses_billed_minutes(quantity, duplicate):
    row = billing_row(usage_quantity=quantity)
    result = azure.fetch_inventory(billing_day(), source_profile(),
                                   client=Billing([row, row] if duplicate else [row]))
    assert len(result["instances"]) == 1
    assert result["instances"][0]["billed_minutes"] is None


def test_unobserved_confidential_component_is_not_admitted_from_its_family_name():
    # Worker unsupported-memory handling does not invent unobserved billing coverage.
    row = billing_row(sku="unobserved", sku_description="DC2as v5",
                      usage_type="Virtual Machines DCasv5 Series")
    with pytest.raises(ValueError, match="compute.*component"):
        azure.fetch_inventory(billing_day(), source_profile(), client=Billing([row]))


@pytest.mark.parametrize("changes", [
    {"account_id": "other"}, {"service_code": "Microsoft.Storage"}, {"service_code": None},
    {"charge_type": "Purchase"}, {"usage_unit": "100 Hours"}, {"usage_unit": None},
    {"region": "eastus"}, {"region": "US West 3"}, {"region": ""}, {"region": None},
    {"resource_id": VM.replace("aaa5414d", "aaa5414e")}, {"resource_id": VM + "x" * 200},
    {"resource_id": None}, {"resource_id": 42}, {"resource_id": VM + "/extensions/agent"},
    {"resource_id": VMSS + "/"}, {"resource_id": VMSS[:-1] + "01"},
    {"resource_id": VMSS[:-1] + "abc"}, {"resource_id": VMSS[:-1] + "-1"},
    {"resource_id": VMSS.rsplit("/", 1)[0]},
    {"sku_description": "Windows License"}, {"usage_type": "Unknown Compute"},
    {"usage_quantity": "NaN"}, {"usage_quantity": "Infinity"}, {"usage_quantity": "-1"},
    {"usage_quantity": "0"}, {"usage_quantity": "bad"}, {"usage_quantity": None},
])
def test_bad_public_billing_identity_or_component_aborts_the_complete_plan(changes):
    with pytest.raises(ValueError):
        azure.fetch_inventory(billing_day(), source_profile(),
                              client=Billing([billing_row(), billing_row(**changes)]))


@pytest.mark.parametrize("reverse", [False, True])
def test_vmss_parents_are_counted_separately_without_inventing_children(reverse):
    parent = VMSS.rsplit("/virtualmachines/", 1)[0]
    other_parent = parent + "-other"
    rows = [billing_row(), billing_row(resource_id=parent.upper()), billing_row(resource_id=parent),
            billing_row(resource_id=other_parent, usage_quantity="2400")]
    result = azure.fetch_inventory(billing_day(), source_profile(),
                                   client=Billing(rows[::-1] if reverse else rows), require_source_dates=True)
    assert [item["machine_id"] for item in result["instances"]] == [VM]
    assert result["skipped_parent_ids"] == 2 and result["skipped_parent_rows"] == 3
    assert result["source_snapshots"]["source_rows"] == 4
    assert result["observed_source_dates"] == [billing_day().isoformat()]


@pytest.mark.parametrize("require_source_dates", [False, True])
def test_parent_only_source_is_not_a_complete_machine_inventory(require_source_dates):
    parent = VMSS.rsplit("/virtualmachines/", 1)[0]
    with pytest.raises(ValueError, match="1..5000"):
        azure.fetch_inventory(billing_day(), source_profile(), client=Billing([billing_row(resource_id=parent)]),
                              require_source_dates=require_source_dates)


@pytest.mark.parametrize("changes", [
    {"sku": "unknown"}, {"usage_quantity": "NaN"}, {"region": "eastus"},
    {"usage_date": date(2026, 12, 7)},
])
def test_parent_exclusion_cannot_hide_invalid_source_evidence(changes):
    parent = VMSS.rsplit("/virtualmachines/", 1)[0]
    with pytest.raises(ValueError):
        azure.fetch_inventory(billing_day(), source_profile(), client=Billing([
            billing_row(), billing_row(resource_id=parent, **changes),
        ]))


def test_complete_child_arm_id_is_preserved_and_parent_cannot_reclassify_it():
    parent = VMSS.rsplit("/virtualmachines/", 1)[0]
    result = azure.fetch_inventory(billing_day(), source_profile(), client=Billing([
        billing_row(resource_id=parent), billing_row(resource_id=VMSS.upper()),
    ]))
    assert result["instances"] == [{"region": "westus3", "machine_id": VMSS,
                                    "resource_class": "azure_vmss", "billed_minutes": None,
                                    "memory_supported": True}]
    assert result["skipped_parent_ids"] == result["skipped_parent_rows"] == 1


@pytest.mark.parametrize("field,value", [
    ("location", "US"), ("location", None), ("table_type", "TABLE"),
    ("modified", None), ("etag", None), ("etag", ""),
])
def test_public_view_metadata_must_be_verified_before_query(field, value):
    client = Billing([billing_row()])
    setattr(client.metadata, field, value)
    with pytest.raises(ValueError):
        azure.fetch_inventory(billing_day(), source_profile(), client=client)
    assert client.queries == []


@pytest.mark.parametrize("field,value", [
    ("etag", "changed during read"), ("modified", datetime(2026, 12, 10, tzinfo=UTC)),
    ("location", "US"), ("table_type", "TABLE"),
])
def test_changed_view_metadata_does_not_publish_inventory(field, value):
    class Changed(Billing):
        def get_table(self, table, **kwargs):
            metadata = super().get_table(table, **kwargs)
            if len(self.tables) > 1:
                setattr(metadata, field, value)
            return metadata

    with pytest.raises(ValueError):
        azure.fetch_inventory(billing_day(), source_profile(), client=Changed([billing_row()]))


@pytest.mark.parametrize("value", [None, True, -1, "100", 100.0, 1024**3 + 1])
def test_missing_or_invalid_or_overbudget_dry_run_never_starts_billable_query(value):
    class OverBudget(Billing):
        def query(self, *args, **kwargs):
            job = super().query(*args, **kwargs)
            job.total_bytes_processed = value
            return job

    client = OverBudget([billing_row()])
    with pytest.raises(ValueError):
        azure.fetch_inventory(billing_day(), source_profile(), client=client)
    assert len(client.queries) == 1
    assert client.result_options == []


@pytest.mark.parametrize("value", [None, True, -1, "100", 100.0, 1024**3 + 1])
def test_missing_or_invalid_or_overbudget_real_query_processed_bytes_does_not_publish(value):
    class OverBudget(Billing):
        def query(self, *args, **kwargs):
            job = super().query(*args, **kwargs)
            if len(self.queries) == 2:
                job.total_bytes_processed = value
            return job

    with pytest.raises(ValueError):
        azure.fetch_inventory(billing_day(), source_profile(), client=OverBudget([billing_row()]))


def test_exact_query_byte_budget_is_allowed():
    class AtBudget(Billing):
        def query(self, *args, **kwargs):
            job = super().query(*args, **kwargs)
            job.total_bytes_processed = job.total_bytes_billed = 1024**3
            return job

    result = azure.fetch_inventory(billing_day(), source_profile(), client=AtBudget([billing_row()]))
    assert result["source_snapshots"]["query_bytes_billed"] == 1024**3


@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.parametrize("failure", [None, "dry_query", "real_query", "result", "metadata", "rows"])
def test_client_ownership_and_disposal_on_success_or_failure(monkeypatch, owned, failure):
    class Failed(Billing):
        def get_table(self, *args, **kwargs):
            if failure == "metadata":
                raise RuntimeError("offline metadata failure")
            return super().get_table(*args, **kwargs)

        def query(self, *args, **kwargs):
            if failure == "dry_query" or (failure == "real_query" and len(self.queries) == 1):
                raise RuntimeError("offline query failure")
            job = super().query(*args, **kwargs)
            if failure == "result":
                def timeout(**options):
                    self.result_options.append(options)
                    raise TimeoutError("offline query result deadline")
                job.result = timeout
            return job

    client = Failed([billing_row(sku="unknown")] if failure == "rows" else [billing_row()])
    monkeypatch.setattr(azure, "build_billing_bigquery_client", lambda: client)
    kwargs = {} if owned else {"client": client}
    if failure is None:
        assert azure.fetch_inventory(billing_day(), source_profile(), **kwargs)["instances"]
    else:
        expected = TimeoutError if failure == "result" else ValueError if failure == "rows" else RuntimeError
        with pytest.raises(expected):
            azure.fetch_inventory(billing_day(), source_profile(), **kwargs)
    assert client.closed is owned
    assert client.cancelled is (failure in ("result", "rows"))
    if failure == "result":
        assert client.result_options == [{"timeout": 120, "page_size": 1000, "retry": None, "job_retry": None}]
        assert client.cancelled is True


@pytest.mark.parametrize("elapsed", [119, 120])
def test_result_iterator_collection_obeys_total_120_second_budget(monkeypatch, elapsed):
    ticks = iter([0])
    monkeypatch.setattr(azure, "monotonic", lambda: next(ticks, elapsed))
    client = Billing([billing_row()])
    if elapsed == 119:
        assert azure.fetch_inventory(billing_day(), source_profile(), client=client)["instances"]
    else:
        with pytest.raises(TimeoutError, match="120 seconds"):
            azure.fetch_inventory(billing_day(), source_profile(), client=client)
        assert client.cancelled is True
    assert client.closed is False


@pytest.mark.parametrize("wait,durations,succeeds", [
    (0, [119, 119], False), (0, [119.75, 1], False),
    (119, [0.25, 2], False), (120, [1, 1], False),
    (0, [120, 1], False), (0, [1, 2, 3], True), (10, [1, 2], True),
])
def test_sdk_query_wait_and_pages_share_one_deadline(monkeypatch, wait, durations, succeeds):
    """Real QueryJob/RowIterator; only transport and monotonic time are simulated."""
    clock, calls, cancellations = [0.0], [], []
    monkeypatch.setattr(azure, "monotonic", lambda: clock[0])
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **kw: pytest.fail("network forbidden"))
    sdk = bigquery.Client(project="offline-deadline", credentials=AnonymousCredentials())
    row = billing_row()
    schema = {"fields": [bigquery.SchemaField(key, "DATE" if key == "usage_date" else "STRING").to_api_repr()
                         for key in row]}
    wire = {"f": [{"v": str(value)} for value in row.values()]}
    properties = {"jobReference": {"projectId": sdk.project, "jobId": "offline", "location": "us-west1"},
                  "status": {"state": "DONE"}, "configuration": {"query": {"query": "SELECT offline"}},
                  "statistics": {"query": {"totalBytesProcessed": "100", "totalBytesBilled": "100"}}}
    pages = iter(enumerate(durations))

    def rpc(retry, **kwargs):
        assert retry is None
        timeout = kwargs["timeout"]
        assert 0 < timeout <= 120 - clock[0]
        calls.append((clock[0], timeout, kwargs["path"]))
        if "/jobs/" in kwargs["path"]:
            delay, payload = wait, properties
        else:
            index, delay = next(pages)
            payload = {"schema": schema, "totalRows": str(len(durations)), "jobComplete": True, "rows": [wire]}
            if index < len(durations) - 1:
                payload["pageToken"] = str(index + 1)
        clock[0] += min(delay, timeout)
        if delay >= timeout and "/jobs/" not in kwargs["path"]:
            raise TimeoutError("offline transport exhausted remaining deadline")
        return payload

    sdk._call_api = rpc
    job = bigquery.QueryJob("offline", "SELECT offline", sdk)
    job._set_properties(copy.deepcopy(properties))
    if wait:
        job._properties["status"]["state"] = "RUNNING"
        job._properties.pop("statistics")
    else:
        job._query_results = _QueryResults({"schema": schema, "totalRows": str(len(durations)), "jobComplete": True})
    monkeypatch.setattr(job, "cancel", lambda **kw: cancellations.append(kw))

    class SDKBilling(Billing):
        def query(self, *args, **kwargs):
            preview = super().query(*args, **kwargs)
            return preview if kwargs["job_config"].dry_run else job

    client = SDKBilling([])
    try:
        if succeeds:
            result = azure.fetch_inventory(billing_day(), source_profile(), client=client)
            assert result["source_snapshots"]["source_rows"] == len(durations)
            assert result["source_snapshots"]["query_bytes_billed"] == 100
            assert len(result["instances"]) == 1
            assert cancellations == []
        else:
            with pytest.raises(TimeoutError):
                azure.fetch_inventory(billing_day(), source_profile(), client=client)
            assert cancellations == [{"retry": None, "timeout": 20}]
            assert client.tables == [BILLING_VIEW]  # No validated or partial plan returned.
        assert clock[0] <= 120
        assert len(calls) == (len(durations) + bool(wait) if succeeds else 1 if wait == 120 or durations[0] == 120 else 2 + bool(wait))
        assert sdk._call_api is rpc and job._client is sdk
        assert job.state == ("RUNNING" if wait else "DONE")
        if wait:
            assert job._query_results is None and job.total_bytes_processed is None
        assert client.closed is False
    finally:
        sdk.close()


def test_query_cancel_failure_cannot_mask_original_validation_failure(caplog):
    class CancelFails(Billing):
        def query(self, *args, **kwargs):
            job = super().query(*args, **kwargs)
            def failed_cancel(**options):
                raise RuntimeError("offline cancellation failure")
            job.cancel = failed_cancel
            return job

    with pytest.raises(ValueError, match="compute meter component"):
        azure.fetch_inventory(billing_day(), source_profile(), client=CancelFails([billing_row(sku="unknown")]))
    assert "cancellation failed" in caplog.text


@pytest.mark.parametrize("count", [5000, 5001])
def test_candidate_cap_accepts_boundary_and_refuses_excess(count):
    client = Billing([billing_row(resource_id=VM + str(i)) for i in range(count)])
    if count == 5000:
        assert len(azure.fetch_inventory(billing_day(), source_profile(), client=client)["instances"]) == count
    else:
        with pytest.raises(ValueError, match="1..5000"):
            azure.fetch_inventory(billing_day(), source_profile(), client=client)


@pytest.mark.parametrize("count", [50000, 50001])
def test_source_cap_accepts_boundary_and_refuses_truncated_plan(count):
    client = Billing([billing_row()] * count)
    if count == 50000:
        result = azure.fetch_inventory(billing_day(), source_profile(), client=client)
        assert len(result["instances"]) == 1 and result["source_snapshots"]["source_rows"] == count
    else:
        with pytest.raises(ValueError, match="row cap"):
            azure.fetch_inventory(billing_day(), source_profile(), client=client)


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
    {"credential": "default"}, {"billing_timezone": "US/Pacific"}, {"billing_timezone": "Asia/Shanghai"},
    {"replay_days": True},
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


@pytest.mark.parametrize("day", [date(2026, 12, 1), date(2026, 11, 1), date(2026, 9, 30)])
def test_utc_month_boundary_reads_only_same_day_from_public_view(day):
    client = Billing([billing_row(usage_date=day)])
    result = azure.fetch_inventory(day, source_profile(replay_days=90), client=client)
    assert client.tables == [BILLING_VIEW, BILLING_VIEW]
    assert result["source_dates"] == result["observed_source_dates"] == [day.isoformat()]
    assert "UNION" not in client.queries[0][0]
    assert {p.name: p.value for p in client.queries[1][1].query_parameters}["usage_date"] == day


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


@pytest.mark.parametrize("changes", [
    {"billing_timezone": None}, {"billing_evidence_reference": ""}, {"billing_evidence_reference": "  "},
])
def test_enabled_profile_needs_explicit_utc_and_nonempty_billing_evidence(changes):
    cfg = {**source_profile(), **changes}
    with pytest.raises(ValueError, match="billing.*contract"):
        azure.validate_profile(cfg, enabled=True)


def test_disabled_profile_can_be_unverified_but_enabled_utc_profile_is_accepted():
    assert azure.validate_profile(profile())["billing_timezone"] is None
    assert azure.validate_profile(source_profile(), enabled=True)["billing_timezone"] == "UTC"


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


@pytest.mark.parametrize("changes", [
    {"sku": "11111111-2222-4333-8444-555555555555"}, {"sku": None}, {"sku": []},
    {"sku": "7aec3132-a70a-59a3-9732-90cc3568ef20"}, {"sku_description": "D4s v6"},
    {"sku_description": "ZZ99_License"}, {"usage_type": "Virtual Machines Unverified Series"},
    {"sku": "11111111-2222-4333-8444-555555555555", "sku_description": "ZZ99_License",
     "usage_type": "Virtual Machines Unverified Series"},
])
@pytest.mark.parametrize("mixed", [False, True])
def test_unknown_or_contradictory_component_refuses_the_complete_day(changes, mixed):
    good = billing_row()
    bad = {**good, **changes}
    with pytest.raises(ValueError, match="compute.*component"):
        azure.fetch_inventory(billing_day(), source_profile(), client=Billing([good, bad] if mixed else [bad]))


@pytest.mark.parametrize("region", ["westus3", "japaneast"])
def test_public_region_is_used_directly_without_raw_region_projection(region):
    client = Billing([billing_row(region=region)])
    assert azure.fetch_inventory(billing_day(), source_profile(), client=client)["instances"][0]["region"] == region
    assert "COALESCE" not in client.queries[0][0] and "meterRegion" not in client.queries[0][0]


# Complete literal tuples transcribed from source_census_complete.catalog in the
# retained 2026-10-31..2026-12-08 source census (57,172 rows, 24 groups).
# Preserve all original evidence fields, but public rows expose only SKU/name/subcategory.
# ServiceType is evidence history, not fabricated public-view data or metric coverage.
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
    row = billing_row(resource_id=machine_id.upper(),
                      region="japaneast" if raw_region == "JA East" else "westus3",
                      sku=meter_id, sku_description=meter, usage_type=subcategory)
    assert "additionalInfo" not in row and "ServiceType" not in row
    result = azure.fetch_inventory(billing_day(), source_profile(), client=Billing([row]))
    assert result["instances"] == [{
        "region": "japaneast" if raw_region == "JA East" else "westus3", "machine_id": machine_id,
        "resource_class": kind, "billed_minutes": None, "memory_supported": True,
    }]


@pytest.mark.parametrize("raw_region,meter_id,meter,subcategory,service", CENSUS_METERS)
@pytest.mark.parametrize("field", ["sku", "sku_description", "usage_type"])
def test_census_components_remain_exact_and_unknown_rows_abort_the_day(
    raw_region, meter_id, meter, subcategory, service, field,
):
    row = billing_row(region="japaneast" if raw_region == "JA East" else "westus3",
                      sku=meter_id, sku_description=meter, usage_type=subcategory)
    row[field] += "_unknown"
    with pytest.raises(ValueError, match="compute meter component"):
        azure.fetch_inventory(billing_day(), source_profile(), client=Billing([billing_row(), row]))


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("machine_id", [VM, VMSS])
def test_same_normalized_machine_id_with_conflicting_region_aborts_the_day(reverse, machine_id):
    rows = [billing_row(resource_id=machine_id), billing_row(
        resource_id=machine_id.upper(), region="japaneast", sku="f21fca1b-1411-53b6-b7a4-160a40030265",
    )]
    with pytest.raises(ValueError, match="conflicting.*identity"):
        azure.fetch_inventory(billing_day(), source_profile(), client=Billing(rows[::-1] if reverse else rows))


def test_disjoint_regions_remain_separate_candidates_in_one_plan():
    other_vm = VM.replace("westus3", "japaneast")
    result = azure.fetch_inventory(
        billing_day(), profile(billing_timezone="UTC", billing_evidence_reference="operator UTC convention"),
        client=Billing([billing_row(), billing_row(resource_id=other_vm, region="japaneast",
                                                  sku="f21fca1b-1411-53b6-b7a4-160a40030265")]),
    )
    assert {i["machine_id"]: i["region"] for i in result["instances"]} == {VM: "westus3", other_vm: "japaneast"}
    assert all(i["billed_minutes"] is None and i["memory_supported"] is True for i in result["instances"])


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
