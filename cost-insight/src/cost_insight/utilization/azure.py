"""Bounded Azure billing candidates and native FULL daily platform metrics.

Billing date timezone is an explicit evidence gate, not inferred from FOCUS or
BigQuery dataset location. Nothing in this module enables or schedules collection.
"""
from __future__ import annotations

import copy
import json
import logging
import math
import re
from datetime import UTC, date, datetime, timedelta
from datetime import time as midnight
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from http.client import HTTPException, HTTPResponse
from pathlib import Path
from ssl import SSLCertVerificationError
from time import monotonic, sleep, time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from azure.core.exceptions import ServiceRequestError, ServiceResponseError
from google.cloud import bigquery

from cost_insight.common.bigquery import build_billing_bigquery_client
from cost_insight.utilization import policy

LOG = logging.getLogger(__name__)
ACCOUNT_ID = "aaa5414d-7537-4e24-99bd-a7a841221810"
TENANT_ID = "6c865c34-8ff8-4792-bbca-8c9d15efb29d"
CONTRACT = "azure-vm-utc-native-daily-v2"
MAX_CANDIDATES = 5_000
MAX_BATCH = 3  # Only a three-resource Batch has independent source validation.
MAX_RESPONSE_BYTES = 1024**2
_READ_BUDGET_SECONDS = 120
_MAX_READ_RETRIES = 2  # Shared across every remaining-member request in one daily read.
_NETWORK_ERRORS = (ConnectionError, TimeoutError, ServiceRequestError, ServiceResponseError)
MAX_SOURCE_ROWS = 50_000
BILLING_TABLE = "warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.azure_resource_daily_cost"
MAX_BILLING_BYTES = 1024**3
NAMESPACES = {"azure_vm": "Microsoft.Compute/virtualMachines",
              "azure_vmss": "microsoft.compute/virtualmachinescalesets/virtualmachines"}
REGIONS = {"US West 3": "westus3", "JA East": "japaneast"}
# Exact (meterName, meterSubCategory, additionalInfo.ServiceType) from the retained
# source_census_complete.catalog: 2026-10-31..2026-12-08, 57,172 rows, 24 groups.
# shortcut: only these observed non-confidential compute components are admitted;
# expand after source evidence, never infer a new component from its SKU spelling.
_BASE_COMPUTE_METERS = {
    "0784e046-0a27-557a-9765-d10781b097c9": ("D2ls v6", "Virtual Machines Dlsv6 Series", "Standard_D2ls_v6"),
    "c450d2d5-b2d7-59b9-a104-e4d6fee01715": ("D4ls v6", "Virtual Machines Dlsv6 Series", "Standard_D4ls_v6"),
    "78c3f31e-4f20-52f6-8e8e-bda27fa533ba": ("D8ls v6", "Virtual Machines Dlsv6 Series", "Standard_D8ls_v6"),
    "0df2e9a6-8ea6-500c-9ff3-f0c782226f8a": ("D16ls v6", "Virtual Machines Dlsv6 Series", "Standard_D16ls_v6"),
    "f21fca1b-1411-53b6-b7a4-160a40030265": ("D2s v6", "Virtual Machines Dsv6 Series", "Standard_D2s_v6"),
    "d562b55a-c1a4-5d7d-8c12-c8d1a9148ec7": ("D4s v6", "Virtual Machines Dsv6 Series", "Standard_D4s_v6"),
    "eecef91e-c9e7-5bac-b2ca-dd76efa01ea8": ("D8s v6", "Virtual Machines Dsv6 Series", "Standard_D8s_v6"),
    "233d3920-f2a0-5a22-9404-876db3f4c343": ("D16s v6", "Virtual Machines Dsv6 Series", "Standard_D16s_v6"),
    "9bde273f-7dec-5b39-90db-3f42df854af9": ("D32s v6", "Virtual Machines Dsv6 Series", "Standard_D32s_v6"),
    "6d897ee4-7825-5565-a255-198c0a764ab5": ("D2ls v6", "Virtual Machines Dlsv6 Series", "Standard_D2ls_v6"),
    "0a0b25a9-2393-5504-b3ec-96e6ccd3c75a": ("D4ls v6", "Virtual Machines Dlsv6 Series", "Standard_D4ls_v6"),
    "2694c1d1-367a-5d18-95ee-8a9daed9a9be": ("D8ls v6", "Virtual Machines Dlsv6 Series", "Standard_D8ls_v6"),
    "de9cad95-f647-59e4-abb3-985d075134e0": ("D16ls v6", "Virtual Machines Dlsv6 Series", "Standard_D16ls_v6"),
    "aa3dded8-b5c4-545a-b115-a47394e149c8": ("D8s v6", "Virtual Machines Dsv6 Series", "Standard_D8s_v6"),
    "93407443-98ad-5168-b32d-cf2e16173ad9": ("D16s v6", "Virtual Machines Dsv6 Series", "Standard_D16s_v6"),
    "386bbf68-7559-5e3a-a3a0-3ba55626a934": ("D32ls v6", "Virtual Machines Dlsv6 Series", "Standard_D32ls_v6"),
    "e0da49fc-4a71-5125-b6ea-46b1f84b7612": ("D32s v6", "Virtual Machines Dsv6 Series", "Standard_D32s_v6"),
    "f52a1b8e-a21b-581b-b8d4-87d04e343ca6": ("L8s v4", "Virtual Machines Lsv4 Series", "Standard_L8s_v4"),
    "4b8cc3d2-a81c-5ef2-89ef-b039dffd2909": ("B2als v2", "Virtual Machines Basv2 Series", "Standard_B2als_v2"),
    "f5f8bd5a-9700-5132-947d-c560afb19ac1": ("D192s v6", "Virtual Machines Dsv6 Series", "Standard_D192s_v6"),
    "41479ebc-f66f-5da2-96ce-7d0a8bced506": ("E192is v6", "Virtual Machines Esv6 Series", "Standard_E192is_v6"),
    "7aec3132-a70a-59a3-9732-90cc3568ef20": ("D4s v6", "Virtual Machines Dsv6 Series", "Standard_D4s_v6"),
    "9d424300-ccf8-5719-bf47-c18596da5b52": ("D2s v6", "Virtual Machines Dsv6 Series", "Standard_D2s_v6"),
    "f58ef946-550f-5494-8907-99d9aa61ef88": ("Standard_E192s_v7", "Virtual Machines Esv7-series Linux", "Standard_E192s_v7"),
}
_ID_PREFIX = rf"/subscriptions/{ACCOUNT_ID}/resourcegroups/[a-z0-9_.()-]+/providers/microsoft\.compute/"
_ID_PATTERNS = {
    "azure_vm": re.compile(_ID_PREFIX + r"virtualmachines/[a-z0-9_.()-]+"),
    "azure_vmss": re.compile(_ID_PREFIX + r"virtualmachinescalesets/[a-z0-9_.()-]+/virtualmachines/(0|[1-9][0-9]*)"),
}


def validate_identity(region, machine_id, resource_class) -> None:
    pattern = _ID_PATTERNS.get(resource_class)
    if (region not in REGIONS.values() or not isinstance(machine_id, str) or len(machine_id) > 255
            or pattern is None or not pattern.fullmatch(machine_id)):
        raise ValueError("Azure identity must be a verified regional, lowercase full machine ARM ID")


def _window(day):
    if type(day) is not date:
        raise ValueError("Azure usage day must be a date")
    start = datetime.combine(day, midnight(), UTC)
    return tuple(t.isoformat().replace("+00:00", "Z") for t in (start, start + timedelta(days=1)))


def validate_profile(profile, *, enabled=False) -> dict:
    if not isinstance(profile, dict):
        raise ValueError("Azure profile must be an object")  # noqa: TRY004 -- public schema validation
    if set(profile) - {"account_id", "tenant_id", "cloud", "credential", "billing_timezone",
                       "billing_evidence_reference", "metric_evidence_reference", "replay_days"}:
        raise ValueError("Azure profile accepts only non-secret source-contract fields")
    result = {**profile, "replay_days": profile.get("replay_days", 2)}
    if (result.get("account_id") != ACCOUNT_ID or result.get("tenant_id") != TENANT_ID
            or result.get("cloud") != "AzureCloud"
            or result.get("credential") not in ("cli", "workload_identity")):
        raise ValueError("Azure profile requires the verified subscription, tenant, cloud and explicit credential")
    if (type(result["replay_days"]) is not int or not 2 <= result["replay_days"] <= 90):
        raise ValueError("Azure replay_days must be 2..90; expanding D-2 requires source evidence")
    if result.get("billing_timezone") not in (None, "UTC"):
        raise ValueError("Azure billing timezone must be null or UTC")
    for key in ("billing_evidence_reference", "metric_evidence_reference"):
        if not isinstance(result.get(key), str) or len(result[key]) > 2048:
            raise ValueError(f"Azure {key} must be a bounded string")
    if not result["metric_evidence_reference"].strip():
        raise ValueError("Azure metric evidence reference is required")
    if enabled and (result.get("billing_timezone") is None
                    or not result["billing_evidence_reference"].strip()):
        raise ValueError("Azure billing timezone contract must be explicitly verified before reading")
    return result


def load_profile(path) -> dict:
    return validate_profile(json.loads(Path(path).read_text()))


def validate_day(day: date, *, now: datetime | None = None, replay_days=2) -> None:
    if type(day) is not date or type(replay_days) is not int or not 2 <= replay_days <= 90:
        raise ValueError("Azure usage day must be a date and replay_days must be 2..90")
    age = (policy.utc_naive(now or datetime.now(UTC)).date() - day).days
    if not 2 <= age <= replay_days:
        raise ValueError(f"Azure usage day must be D-2 through D-{replay_days} (UTC dates)")


def _billing_view(client):
    table = client.get_table(BILLING_TABLE, retry=None, timeout=20)
    if (table.location != "us-west1" or table.table_type != "VIEW"
            or not table.etag or table.modified is None):
        raise ValueError("Azure billing source must be the verified us-west1 view with metadata")
    return table.etag, table.modified.isoformat()


def _billing_read_job(job, deadline):
    if not isinstance(job, bigquery.QueryJob):
        return job
    # Isolate the SDK transport hook: never mutate a caller-owned client/job.
    # Client forbids pickle-based copy; share its resources without owning them.
    read_client = object.__new__(type(job._client))
    read_client.__dict__ = job._client.__dict__.copy()
    request = job._client._call_api

    def bounded_request(*args, **kwargs):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Azure billing result collection exceeded 120 seconds")
        # Clamp after the SDK's getQueryResults minimum, for polling AND pages.
        kwargs["timeout"] = remaining
        return request(*args, **kwargs)

    read_client._call_api = bounded_request
    read_job = bigquery.QueryJob.from_api_repr(copy.deepcopy(job._properties), read_client)
    read_job._query_results = copy.deepcopy(job._query_results)
    return read_job


def fetch_inventory(day: date, profile, *, client=None, require_source_dates=False) -> dict:
    """Discover complete machine IDs from the approved view on exactly UTC day D.

    View metadata is checked before/after the bounded read; this does not pin the
    underlying mutable billing data or prove that the day's bill is complete.
    """
    profile = validate_profile(profile, enabled=True)
    validate_day(day, replay_days=profile["replay_days"])
    sql = f"""
SELECT account_id, usage_date, region, resource_id, sku, sku_description, usage_type,
       service_code, charge_type, usage_quantity, usage_unit
FROM `{BILLING_TABLE}`
WHERE account_id = @account_id AND usage_date = @usage_date
  AND LOWER(service_code) = 'microsoft.compute' AND charge_type = 'Usage'
  AND usage_unit = '1 Hour' AND usage_quantity > 0
LIMIT {MAX_SOURCE_ROWS + 1}
"""
    owned_client = client is None
    client = client if client is not None else build_billing_bigquery_client()
    job = None
    try:
        etag, modified = _billing_view(client)
        options = {"use_query_cache": False, "maximum_bytes_billed": MAX_BILLING_BYTES,
                   "query_parameters": [
                       bigquery.ScalarQueryParameter("account_id", "STRING", ACCOUNT_ID),
                       bigquery.ScalarQueryParameter("usage_date", "DATE", day)]}
        preview = client.query(sql, job_config=bigquery.QueryJobConfig(dry_run=True, **options),
                               location="us-west1", retry=None, job_retry=None, timeout=20)
        estimate = preview.total_bytes_processed
        if type(estimate) is not int or not 0 <= estimate <= MAX_BILLING_BYTES:
            raise ValueError("Azure billing query has an unknown or over-budget estimate")
        job = client.query(sql, job_config=bigquery.QueryJobConfig(job_timeout_ms=120_000, **options),
                           location="us-west1", retry=None, job_retry=None, timeout=20)
        deadline = monotonic() + 120
        rows = []
        read_job = _billing_read_job(job, deadline)
        for row in read_job.result(timeout=120, page_size=1000, retry=None, job_retry=None):
            if monotonic() >= deadline:
                raise TimeoutError("Azure billing result collection exceeded 120 seconds")
            rows.append(dict(row))
            if len(rows) > MAX_SOURCE_ROWS:
                raise ValueError("Azure billing source row cap reached; refusing a partial plan")
        if monotonic() >= deadline:
            raise TimeoutError("Azure billing result collection exceeded 120 seconds")
        actual = read_job.total_bytes_processed
        if type(actual) is not int or not 0 <= actual <= MAX_BILLING_BYTES:
            raise ValueError("Azure billing query has unknown or over-budget actual bytes")
        if _billing_view(client) != (etag, modified):
            raise ValueError("Azure billing view metadata changed during read")
        if require_source_dates and not rows:
            raise ValueError(f"Azure billing source dates missing: {day}")
        instances, parents, parent_rows = _inventory_rows(rows, day)
        selected = [day.isoformat()]
        return {"account_id": ACCOUNT_ID, "usage_date": day.isoformat(), "instances": instances,
                "source_dates": selected, "selected_source_dates": selected,
                "observed_source_dates": selected, "provider_contract": CONTRACT,
                "skipped_parent_ids": len(parents), "skipped_parent_rows": parent_rows,
                "candidate_scope": "complete-machine-ARM-ID-only; not all-account inventory",
                "source_snapshots": {"table": BILLING_TABLE, "view_etag": etag,
                                     "view_modified": modified, "query_job_id": job.job_id,
                                     "query_bytes_billed": read_job.total_bytes_billed,
                                     "source_rows": len(rows)}}
    except BaseException:
        if job is not None:
            try:
                job.cancel(retry=None, timeout=20)
            except Exception:  # noqa: BLE001 -- cancellation must not mask the original failure
                LOG.warning("Azure billing query cancellation failed")
        raise
    finally:
        if owned_client:
            client.close()


def _inventory_rows(rows, day):
    identities, parents, parent_rows = {}, set(), 0
    for row in rows:
        if (type(row["usage_date"]) is not date or row["usage_date"] != day
                or row["account_id"] != ACCOUNT_ID or row["region"] not in REGIONS.values()
                or not isinstance(row["service_code"], str)
                or row["service_code"].lower() != "microsoft.compute"
                or row["charge_type"] != "Usage" or row["usage_unit"] != "1 Hour"):
            raise ValueError("Azure billing returned an out-of-scope compute row")
        try:
            quantity = Decimal(str(row["usage_quantity"]))
        except InvalidOperation as exc:
            raise ValueError("Azure billing has invalid compute quantity") from exc
        if not quantity.is_finite() or quantity <= 0:
            raise ValueError("Azure billing has invalid compute quantity")
        component = _BASE_COMPUTE_METERS.get(row["sku"]) if isinstance(row["sku"], str) else None
        # The approved view exposes SKU/name/subcategory, not raw ServiceType or VMName.
        if component is None or (row["sku_description"], row["usage_type"]) != component[:2]:
            raise ValueError("Azure billing contains an unknown or contradictory compute meter component")
        if not isinstance(row["resource_id"], str):
            raise ValueError("Azure billing has invalid machine identity evidence")  # noqa: TRY004
        machine_id = row["resource_id"].lower()
        if re.fullmatch(_ID_PREFIX + r"virtualmachinescalesets/[a-z0-9_.()-]+", machine_id):
            parents.add(machine_id)
            parent_rows += 1
            continue  # No member evidence in this view; never infer children or minutes.
        kind = "azure_vmss" if "/virtualmachinescalesets/" in machine_id else "azure_vm"
        validate_identity(row["region"], machine_id, kind)
        identity = {"region": row["region"], "machine_id": machine_id, "resource_class": kind,
                    "billed_minutes": None, "memory_supported": True}
        if machine_id in identities and identities[machine_id] != identity:
            raise ValueError("Azure billing contains conflicting regional or resource-class identity")
        identities[machine_id] = identity
    if not 1 <= len(identities) <= MAX_CANDIDATES:
        raise ValueError(f"Azure inventory must contain 1..{MAX_CANDIDATES} machines")
    return [identities[key] for key in sorted(identities)], parents, parent_rows


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Azure metrics redirects are not permitted")


def http_status(error):
    if isinstance(error, HTTPError) and isinstance(error.code, int):
        code = int.__int__(error.code)  # Strip subclasses before comparison or logging.
        if 100 <= code <= 599:
            return code
    return None


def transient_error(error):
    if isinstance(error, HTTPError):
        return http_status(error) in (408, 429, 500, 502, 503, 504)
    if isinstance(error, URLError):
        error = error.reason
    return not isinstance(error, SSLCertVerificationError) and isinstance(error, _NETWORK_ERRORS)


def error_class(error):
    # Only fixed labels: never format a provider object, even its dynamic class name.
    return next((cls.__name__ for cls in (HTTPError, URLError, *_NETWORK_ERRORS, ValueError)
                 if isinstance(error, cls)), 'OtherError')


def _retry_wait(error, retries):
    backoff = 2 ** retries
    hint = error.headers.get('Retry-After') if isinstance(error, HTTPError) and error.headers else None
    if type(hint) is not str:
        return backoff
    hint = hint.strip()
    if hint.isascii() and hint.isdigit():
        return max(backoff, float(hint))  # Oversize numbers become infinity and never fit.
    try:
        stamp = parsedate_to_datetime(hint)
        if stamp.tzinfo is None:  # The obsolete HTTP asctime form is also UTC.
            stamp = stamp.replace(tzinfo=UTC)
        return max(backoff, stamp.timestamp() - time())
    except (ValueError, TypeError, OverflowError):
        pass
    return backoff


def _unavailable_member(exc, machine_ids):
    try:
        body = exc.read(MAX_RESPONSE_BYTES + 1)
    except (OSError, HTTPException, ServiceRequestError, ServiceResponseError):
        return None  # An unreadable 404 is still an unknown 404, not a transient response.
    if len(body) > MAX_RESPONSE_BYTES:
        raise ValueError("Azure metrics error response exceeds byte budget") from None
    # HTTPResponse.read(limit) can return a parseable prefix on early EOF without raising.
    if isinstance(exc.fp, HTTPResponse) and exc.fp.length not in (None, 0):
        return None
    try:
        error = json.loads(body).get("error")
    except (ValueError, AttributeError):
        return None
    message = error.get("message") if isinstance(error, dict) else None
    resource = re.search(r"(?:^|\s)Resource:\s+(\S+)\.\s+TraceId:", message) if isinstance(message, str) else None
    if (not isinstance(error, dict) or error.get("code") != "NotFound" or resource is None
            or resource[1].lower() not in machine_ids or not message.startswith(
                "The request includes a resource that could not be resolved, so no metrics could be returned.")):
        return None
    return resource[1].lower()


class AzureReader:
    """Read the independently verified regional FULL daily contract, not minute data."""

    def __init__(self, profile=None, *, credential=None, opener=None):
        self.profile = validate_profile(profile) if profile is not None else None
        if credential is None:
            if self.profile is None:
                raise ValueError("Azure reader requires an explicit credential profile")
            from azure.identity import AzureCliCredential, WorkloadIdentityCredential

            if self.profile["credential"] == "cli":
                credential = AzureCliCredential(tenant_id=TENANT_ID, process_timeout=30)
            else:
                credential = WorkloadIdentityCredential(tenant_id=TENANT_ID, connection_timeout=10,
                                                        read_timeout=30, retry_total=0)
        self.credential = credential
        self.opener = opener if opener is not None else build_opener(_NoRedirect()).open

    def close(self):
        close = getattr(self.credential, "close", None)
        if close is not None:
            close()

    def _native_batch(self, request, pending, timeout):
        try:
            with self.opener(request, timeout=timeout) as response:
                if response.status != 200:
                    raise ValueError("Azure metrics HTTP request failed")
                return response.read(MAX_RESPONSE_BYTES + 1), None
        except HTTPError as exc:
            unavailable = None
            try:
                if http_status(exc) == 404:
                    unavailable = _unavailable_member(exc, pending)
            finally:
                try:
                    exc.close()
                except Exception:  # noqa: BLE001 -- preserve source errors and fail closed on disposal
                    unavailable = None
            if unavailable is not None:
                return None, unavailable
            raise

    def daily(self, day, region, resource_class, machine_ids):
        if not 1 <= len(machine_ids) <= MAX_BATCH or len(set(machine_ids)) != len(machine_ids):
            raise ValueError("Azure daily Batch requires 1..3 unique machine IDs")
        for machine_id in machine_ids:
            validate_identity(region, machine_id, resource_class)
        start, end = _window(day)
        namespace = NAMESPACES[resource_class]
        url = (f"https://{region}.metrics.monitor.azure.com/subscriptions/{ACCOUNT_ID}/metrics:getBatch?"
               + urlencode({"api-version": "2023-10-01", "metricnamespace": namespace,
                            "starttime": start, "endtime": end, "interval": "FULL",
                            "aggregation": "average,minimum,maximum",
                            "metricnames": "Percentage CPU,Available Memory Percentage"}))
        deadline = monotonic() + _READ_BUDGET_SECONDS
        token = self.credential.get_token("https://metrics.monitor.azure.com/.default").token
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        pending = list(machine_ids)
        result = {}
        retries = attempts = 0
        while pending:
            request = Request(url, data=json.dumps({"resourceids": pending}).encode(), headers=headers, method="POST")
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("Azure daily read budget exhausted")
            attempts += 1
            try:
                payload, unavailable = self._native_batch(request, pending, min(30, remaining))
            except (URLError, *_NETWORK_ERRORS) as exc:
                wait = _retry_wait(exc, retries) if retries < _MAX_READ_RETRIES and transient_error(exc) else None
                if wait is not None and wait >= deadline - monotonic():
                    wait = None  # Do not retry earlier than a server hint, or reset the logical budget.
                LOG.warning("Azure daily transport error=%s status=%s attempt=%d retry_wait_s=%s",
                            error_class(exc), http_status(exc), attempts, wait)
                if wait is None:
                    raise
                sleep(wait)
                if monotonic() >= deadline:
                    raise  # Preserve this transport failure and its durable retry classification.
                retries += 1
                continue
            if unavailable is not None:
                LOG.info("Azure daily resource unavailable region=%s; keeping metrics unknown", region)
                result[unavailable] = {"cpu_avg_percent": None, "cpu_peak_percent": None,
                                       "memory_avg_percent": None, "memory_peak_percent": None}
                pending.remove(unavailable)
                continue
            LOG.info("Azure daily Batch region=%s machines=%d response_bytes=%d", region, len(pending), len(payload))
            if len(payload) > MAX_RESPONSE_BYTES:
                raise ValueError("Azure metrics response exceeds byte budget")
            try:
                result.update(_daily(json.loads(payload), set(pending), region, namespace, start, end))
            except (KeyError, TypeError, AttributeError, IndexError) as exc:
                raise ValueError("Azure metrics returned a malformed or error response") from exc
            break
        if monotonic() >= deadline:
            raise TimeoutError("Azure daily read budget exhausted")
        return result


def _daily(payload, expected, region, namespace, start, end):
    if payload.get("error") or not isinstance(payload["values"], list):
        raise ValueError("Azure metrics returned an error or invalid resource collection")
    result = {}
    for resource in payload["values"]:
        machine_id = resource["resourceid"]
        if (machine_id not in expected or machine_id in result
                or resource["namespace"].lower() != namespace.lower()
                or resource["resourceregion"] != region
                or resource["starttime"] != start or resource["endtime"] != end
                or resource["interval"] not in ("P1D", "FULL")
                or resource.get("error") or resource.get("errorMessage")
                or resource.get("errorCode", "Success") != "Success"):
            raise ValueError("Azure metrics returned an invalid resource, status or daily window")
        values = {}
        for metric in resource["value"]:
            name = metric["name"]["value"]
            if (name not in ("Percentage CPU", "Available Memory Percentage") or name in values
                    or metric["id"].lower() != f"{machine_id}/providers/microsoft.insights/metrics/{name}".lower()
                    or metric.get("type", "").lower() != "microsoft.insights/metrics"):
                raise ValueError("Azure metrics returned invalid metric identity, unit or status")
            if (metric.get("errorCode") == "NotFound" and metric.get("error") is None
                    and (metric.get("errorMessage") is None or isinstance(metric["errorMessage"], str))
                    and metric.get("timeseries") == [] and metric.get("unit") in (None, "Unspecified", "Percent")):
                values[name] = (None, None)
                continue
            if (metric["unit"] != "Percent" or metric.get("error") or metric.get("errorMessage")
                    or metric.get("errorCode", "Success") != "Success"):
                raise ValueError("Azure metrics returned invalid metric identity, unit or status")
            values[name] = _pair(metric["timeseries"], name, start)
        if values.keys() != {"Percentage CPU", "Available Memory Percentage"}:
            raise ValueError("Azure metrics omitted a requested metric")
        cpu, memory = values["Percentage CPU"], values["Available Memory Percentage"]
        result[machine_id] = {"cpu_avg_percent": cpu[0], "cpu_peak_percent": cpu[1],
                              "memory_avg_percent": None if memory[0] is None else 100 - memory[0],
                              "memory_peak_percent": None if memory[1] is None else 100 - memory[1]}
    if result.keys() != expected:
        raise ValueError("Azure metrics omitted requested resource IDs")
    return result


def _pair(series, name, start):
    if not isinstance(series, list):
        raise ValueError("Azure metrics timeseries must be an array")  # noqa: TRY004
    if not series:
        return None, None
    if len(series) != 1 or series[0].get("metadatavalues", []) != []:
        raise ValueError("Azure metrics must return one unfiltered daily series")
    data = series[0]["data"]
    if not isinstance(data, list):
        raise ValueError("Azure metrics data must be an array")  # noqa: TRY004
    if not data:
        return None, None
    if len(data) != 1 or data[0].get("timeStamp") != start:
        raise ValueError("Azure metrics returned misaligned daily points")
    point = data[0]
    stats = [point.get(key) for key in ("minimum", "average", "maximum")]
    if all(v is None for v in stats):
        return None, None
    for value in stats:
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value)
                                  or not 0 <= value <= 100):
            raise ValueError("Azure metrics returned invalid percent")
    minimum, average, maximum = stats
    peak = maximum if name == "Percentage CPU" else minimum
    if average is None or peak is None:
        raise ValueError("Azure metrics returned an incomplete daily pair")
    if ((minimum is not None and minimum > average)
            or (maximum is not None and maximum < average)):
        raise ValueError("Azure metrics returned inconsistent daily statistics")
    return average, peak
