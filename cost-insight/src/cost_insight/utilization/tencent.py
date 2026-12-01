"""Bounded, read-only Tencent history and independent machine/Pod monitor reads."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from cost_insight.utilization.contracts import contract_semantics
from cost_insight.utilization.policy import (
    ACCOUNT_ID,
    POD_REPORTING_LAG,
    POD_WINDOW,
    POD_WINDOW_MINUTES,
    MachineDayError,
    label_keys,
)

VERSIONS = {
    "billing": "2018-07-09",
    "monitor": "2018-07-24",
    "sts": "2018-08-13",
}
ACTIONS = {
    "billing": {"DescribeBillDetailForOrganization"},
    "monitor": {"GetMonitorData", "DescribeStatisticData", "DescribeBaseMetrics"},
    "sts": {"GetCallerIdentity"},
}
ALLOWED_METRICS = {
    "cvm": {"cpu": "CpuUsage", "memory": "MemUsage"},
    "tke_native": {"cpu": "K8sNodeCpuUsage", "memory": "K8sNodeMemUsage"},
    "pod": {"cpu": "K8sPodCpuCoreUsed", "memory": "K8sPodMemWorkingSetBytes"},
}
# Native-node metrics expose no max statistic on the average metric; the provider
# publishes a parallel *Max metric whose daily value is the day's largest minute sample.
NATIVE_MAX_METRICS = {"cpu": "K8sNodeCpuUsageMax", "memory": "K8sNodeMemUsageMax"}
REGION_IDS = {"5": "ap-hongkong", "8": "ap-beijing"}
MACHINE_BILLING_PRODUCTS = {"cvm": "p_cvm", "tke_native": "p_011691"}
BILLING_ROW_LIMIT = 30_000  # Per product scan, including non-target rows in a month-wide reply.
CVM_BATCH_SIZE = 50
TKE_BATCH_SIZE = 10
CVM_POINT_LIMIT = 7200  # GetMonitorData response budget, including the right endpoint.
SHORT_WINDOW = timedelta(minutes=30)
BEIJING = ZoneInfo("Asia/Shanghai")
# Exact observed resource/service components, not a speculative family-name matcher.
NATIVE_COMPONENTS = {
    f"sv_011691_{family}_{metric}{suffix}"
    for family, fee in (
        ("hn_sa2", "_fee"), ("hn_s5", "_fee"), ("nn_bf1", ""), ("nn_sa9", ""), ("nn_s9e", ""),
        ("nn_s6", "_fee"), ("nn_sa9e", ""),
    )
    for metric in ("cpu", "mem")
    for suffix in (fee, "_servicefee")
}


def _hash(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _utc(value):
    if not isinstance(value, datetime):
        raise TypeError("Expected a UTC datetime")
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _number(value, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("Expected a finite numeric quantity")
    if value < 0 or (positive and value == 0):
        raise ValueError("Expected a nonnegative/positive quantity")
    return float(value)


def collection_scope(profile, *, kind="machine"):
    scope = {
        **{k: profile.get(k) for k in ("account_id", "cluster_id", "cluster_region")},
        "regions": sorted(profile.get("regions", [])),
    }
    if kind == "pod":
        scope.update({k: sorted(profile.get(k, [])) for k in ("namespaces", "labels")})
    return scope


def contract_version(profile, *, kind="machine"):
    """Pin each reader contract independently of Pod admission and draining."""
    contracts = profile["contracts"]
    if kind == "machine":
        contracts = {name: contracts[name] for name in ("cvm", "tke_native")}
    elif kind == "pod":
        if "pod" not in contracts:
            return None
        contracts = {"pod": contracts["pod"]}
    else:
        raise ValueError("Unsupported collection contract kind")
    return _hash({"contracts": contract_semantics(contracts), "scope": collection_scope(profile, kind=kind)})


def _metric_contract(kind, metric):
    return {
        "namespace": "QCE/CVM" if kind == "cvm" else "QCE/TKE2",
        "metric": ALLOWED_METRICS[kind][metric],
        "period": 60,
        "source_stat": "avg",
        "unit": "%" if kind != "pod" else "None" if metric == "cpu" else "MBytes",
        "normalized_unit": "%" if kind != "pod" else "cores" if metric == "cpu" else "bytes",
        "denominator": "requests" if kind == "pod" else "physical",
        "semantic_version": "v3",
        "timestamp_alignment": "bucket_start",
    }


def build_contracts(measurement: dict) -> dict:
    """No verified scale, alignment or horizon is inferred from a successful sample."""
    scales = measurement.get("source_scales", {})
    machine_windows = measurement.get("machine_replay_windows", {})
    fields = {"verified_horizon_seconds", "safety_margin_seconds", "horizon_verified_at",
              "evidence_reference", "timestamp_alignment_verified"}
    if (
        not isinstance(machine_windows, dict)
        or set(machine_windows) - {"cvm", "tke_native"}
        or any(not isinstance(window, dict) or set(window) != fields for window in machine_windows.values())
    ):
        raise ValueError("machine_replay_windows must map cvm or tke_native to complete replay measurements")
    result = {}
    for kind, metrics in ALLOWED_METRICS.items():
        if kind == "pod":
            if kind not in scales:
                continue
            evidence = {**measurement, **measurement.get("pod_replay_window", {})}
        else:
            evidence = machine_windows.get(kind, measurement)
        result[kind] = {}
        for metric in metrics:
            result[kind][metric] = {
                "contract": {
                    **_metric_contract(kind, metric),
                    "source_scale": scales.get(kind, {}).get(metric, 0),
                    "values_avg_verified": False,
                },
                "verified_horizon_seconds": evidence.get("verified_horizon_seconds", 0),
                "safety_margin_seconds": evidence.get("safety_margin_seconds", 3600),
                "horizon_verified_at": evidence.get("horizon_verified_at"),
                "evidence_reference": evidence.get("evidence_reference"),
                "timestamp_alignment_verified": evidence.get("timestamp_alignment_verified", False),
            }
    return result


def load_profile(path: str, *, probe=False) -> dict:
    with open(path, encoding="utf-8") as handle:
        profile = json.load(handle)
    profile.setdefault("pod_collection_enabled", False)
    profile["contracts"] = build_contracts(profile.pop("measurement"))
    for kind, metrics in profile["contracts"].items():
        scope_hash = _hash(collection_scope(profile, kind=kind))
        for entry in metrics.values():
            entry["contract"]["source_scope_hash"] = scope_hash
    profile["contract_version"] = contract_version(profile)
    profile.pop("pod_contract_version", None)
    if "pod" in profile["contracts"]:
        profile["pod_contract_version"] = contract_version(profile, kind="pod")
    validate_profile(profile, require_conversion=not probe)
    return profile


def validate_profile(profile: dict, *, require_conversion=True) -> None:
    if profile.get("account_id") != ACCOUNT_ID:
        raise ValueError("Only the explicit Tencent CICD account is supported")
    contracts = profile.get("contracts", {})
    if not {"cvm", "tke_native"} <= set(contracts) <= set(ALLOWED_METRICS):
        raise ValueError("Both machine contracts are required; only Pod is optional")
    pod_enabled = profile.get("pod_collection_enabled", False)
    if not isinstance(pod_enabled, bool):
        raise TypeError("pod_collection_enabled must be a boolean")
    has_pod_contract = "pod" in contracts
    if pod_enabled and not has_pod_contract:
        raise ValueError("Pod collection requires an explicit Pod contract")
    for field, limit in (("regions", 4), ("namespaces", 32), ("labels", 32)):
        if field != "regions" and field not in profile and not has_pod_contract:
            continue
        values = profile.get(field)
        if (
            not isinstance(values, list)
            or not 1 <= len(values) <= limit
            or any(not isinstance(v, str) for v in values)
            or len(set(values)) != len(values)
        ):
            raise ValueError(f"Supply bounded explicit {field}")
    if any(not re.fullmatch(r"(?:ap|na|eu)-[a-z]+(?:-[0-9]+)?", r) for r in profile["regions"]):
        raise ValueError("Invalid explicit region")
    if (
        not re.fullmatch(r"cls-[a-z0-9]+", profile.get("cluster_id", ""))
        or profile.get("cluster_region") not in profile["regions"]
    ):
        raise ValueError("One explicit cluster and its region are required")
    if any(
        not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", n)
        for n in profile.get("namespaces", ())
    ):
        raise ValueError("Invalid namespace")
    if "labels" in profile:
        label_keys(profile["labels"])
    for kind, metrics in contracts.items():
        scope_hash = _hash(collection_scope(profile, kind=kind))
        if set(metrics) != {"cpu", "memory"}:
            raise ValueError("Only CPU and memory contracts are supported")
        for metric, entry in metrics.items():
            contract = entry["contract"]
            if any(contract.get(k) != v for k, v in _metric_contract(kind, metric).items()):
                raise ValueError("Metric contract differs from pinned V3 semantics")
            if contract.get("source_scope_hash") != scope_hash:
                raise ValueError("Contract collection scope hash mismatch")
            if not isinstance(contract.get("values_avg_verified"), bool):
                raise TypeError("Values average semantics must be explicitly verified")
            if "scope_contracts" in entry or "consumer_only" in entry:
                raise ValueError("V1 group/consumer contracts are unsupported")
            if require_conversion or (kind == "pod" and pod_enabled):
                scale = _number(contract.get("source_scale"), positive=True)
                if (kind != "pod" or metric == "cpu") and scale != 1:
                    raise ValueError("Percent and CPU core source_scale must equal 1")
                horizon = _number(entry.get("verified_horizon_seconds"), positive=True)
                margin = _number(entry.get("safety_margin_seconds"))
                if margin >= horizon or entry.get("timestamp_alignment_verified") is not True:
                    raise ValueError("Unverified source horizon/alignment")
                if (
                    kind == "pod" and pod_enabled
                    and horizon - margin <= (POD_WINDOW + POD_REPORTING_LAG).total_seconds()
                ):
                    raise ValueError("Pod replay horizon must exceed the maximum window plus reporting lag")
                evidence = entry.get("evidence_reference")
                if (
                    not isinstance(evidence, str)
                    or not evidence.strip()
                    or not entry.get("horizon_verified_at")
                ):
                    raise ValueError("Source horizon canary evidence is required")
                verified = datetime.fromisoformat(entry["horizon_verified_at"])
                if verified.tzinfo is None or _utc(verified) > datetime.now(UTC) + timedelta(
                    seconds=60
                ):
                    raise ValueError("Invalid source horizon verification time")
    if profile.get("contract_version") != contract_version(profile):
        raise ValueError("Machine contract version does not match contracts and collection scope")
    if profile.get("pod_contract_version") != contract_version(profile, kind="pod"):
        raise ValueError("Pod contract version does not match contract and collection scope")


class SourceReplayExpired(ValueError):
    """The requested start is older than the verified source replay window."""


class PodBatchResponseError(ValueError):
    """A combined Pod response failed validation; exact singleton reads may work."""


class TencentReader:
    """SDK reads with attempt/QPS/response limits; no live inventory or Node-first discovery."""

    def __init__(self, profile: dict, *, call=None, sleep=time.sleep, probe=False):
        validate_profile(profile, require_conversion=not probe)
        self.profile = profile
        self._call_override = call
        self._sleep = sleep
        self._clients = {}
        self._verified_contract_kinds = set()
        self._account_verified = False
        self._lock = threading.Lock()
        self._last_attempt = None
        self.stats = {"calls": 0, "response_bytes": 0, "points": 0}

    def _sdk_call(self, service, action, region, params):
        from tencentcloud.common.abstract_client import AbstractClient
        from tencentcloud.common.credential import Credential
        from tencentcloud.common.profile.client_profile import ClientProfile
        from tencentcloud.common.profile.http_profile import HttpProfile

        key = (service, region)
        if key not in self._clients:
            secret_id = os.environ.get("TENCENTCLOUD_SECRET_ID")
            secret_key = os.environ.get("TENCENTCLOUD_SECRET_KEY")
            if not secret_id or not secret_key:
                raise ValueError("Read-only Tencent environment credentials are required")
            credential = Credential(secret_id, secret_key, os.environ.get("TENCENTCLOUD_TOKEN"))
            profile = ClientProfile(httpProfile=HttpProfile(reqTimeout=20))
            profile.disable_region_breaker = True
            # SDK DEBUG logs can include complete source responses.
            logging.getLogger("tencentcloud_sdk_common").setLevel(logging.WARNING)

            class ServiceClient(AbstractClient):
                _endpoint = service + ".tencentcloudapi.com"
                _apiVersion = VERSIONS[service]
                _service = service

            self._clients[key] = ServiceClient(credential, region, profile)
        return self._clients[key].call_json(action, params)

    def call(self, service, action, region, **params):
        if action not in ACTIONS.get(service, set()):
            raise ValueError("Non-read-only API action rejected")
        if region not in self.profile["regions"]:
            raise ValueError("API region is outside configured scope")
        for attempt in range(3):
            with self._lock:
                if self.stats["calls"] >= 2000:
                    raise MachineDayError("Collection request budget exhausted")
                if self._last_attempt is not None:
                    delay = 0.2 - (time.monotonic() - self._last_attempt)
                    if delay > 0:
                        self._sleep(delay)
                self._last_attempt = time.monotonic()
                self.stats["calls"] += 1
            try:
                response = (self._call_override or self._sdk_call)(service, action, region, params)
            except Exception as exc:
                code = getattr(exc, "code", "")
                if not self._transient(code) or attempt == 2:
                    raise
                self._sleep(2**attempt)
                continue
            if not isinstance(response, dict):
                raise TypeError("Malformed cloud response")
            # Count envelopes and failed responses too; never log their contents.
            size = len(json.dumps(response, separators=(",", ":")).encode())
            with self._lock:
                self.stats["response_bytes"] += size
                if size > 16 * 1024**2 or self.stats["response_bytes"] > 1024**3:
                    raise MachineDayError("Collection response budget exceeded")
            response = response.get("Response", response)
            if not isinstance(response, dict):
                raise TypeError("Malformed cloud response")
            if response.get("Error"):
                code = response["Error"].get("Code", "")
                if self._transient(code) and attempt < 2:
                    self._sleep(2**attempt)
                    continue
                raise MachineDayError("Cloud returned an error; no source result may be applied")
            return response
        raise AssertionError("unreachable")

    @staticmethod
    def _transient(code):
        return isinstance(code, str) and code.split(".")[0] in {
            "RequestLimitExceeded",
            "InternalError",
            "ClientNetworkError",
        }

    def verify_account(self):
        if not self._account_verified:
            result = self.call("sts", "GetCallerIdentity", self.profile["cluster_region"])
            if str(result.get("AccountId")) != ACCOUNT_ID:
                raise MachineDayError("Credential account does not match configured CICD account")
            self._account_verified = True

    def _verify_contracts(self, kinds):
        by_namespace = {}
        for kind in sorted(kinds - self._verified_contract_kinds):
            for entry in self.profile["contracts"][kind].values():
                contract = entry["contract"]
                by_namespace.setdefault(contract["namespace"], {})[contract["metric"]] = contract
        for namespace, contracts in by_namespace.items():
            response = self.call(
                "monitor",
                "DescribeBaseMetrics",
                self.profile["cluster_region"],
                Namespace=namespace,
            )
            metadata = {}
            for item in response.get("MetricSet", []):
                name = item.get("MetricName")
                if name not in contracts:
                    continue
                if name in metadata:
                    raise ValueError("Duplicate metric metadata")
                metadata[name] = item
            for name, contract in contracts.items():
                metric = metadata.get(name, {})
                if str(metric.get("Unit")) != contract["unit"] or not any(
                    str(p.get("Period")) == str(contract["period"])
                    and contract["source_stat"] in p.get("StatType", [])
                    for p in metric.get("Periods", [])
                ):
                    raise ValueError(
                        "Live metric unit/statistic contract differs from pinned semantics"
                    )
        # QCE/TKE2 includes both native-machine and Pod metrics; verifying one
        # kind does not verify another, even if they used the same namespace.
        self._verified_contract_kinds.update(kinds)

    def billing_candidates(self, bill_day: date, *, merge=True) -> list[dict]:
        """Read a full BillDay partition; callers may request the unmerged fee intervals."""
        if not isinstance(bill_day, date) or isinstance(bill_day, datetime):
            raise TypeError("Expected a Beijing BillDay")
        self.verify_account()
        snapshots = []
        page_size = 100
        for product in MACHINE_BILLING_PRODUCTS.values():
            offset, expected_total, context = 0, 0, None
            pages_seen = set()
            while True:
                params = {
                    "BeginTime": f"{bill_day.isoformat()} 00:00:00",
                    "EndTime": f"{bill_day.isoformat()} 23:59:59",
                    "BusinessCode": product,
                    "Offset": offset,
                    "Limit": page_size,
                    "NeedRecordNum": int(offset == 0),
                }
                if context:
                    params["Context"] = context
                page = self.call(
                    "billing",
                    "DescribeBillDetailForOrganization",
                    self.profile["cluster_region"],
                    **params,
                )
                rows = page.get("DetailSet")
                if (
                    not isinstance(rows, list)
                    or len(rows) > page_size
                    or offset + len(rows) > BILLING_ROW_LIMIT
                ):
                    raise MachineDayError("Incomplete or over-budget billing pagination")
                if offset == 0:
                    count = page.get("Total")
                    if type(count) is not int or not 0 <= count <= BILLING_ROW_LIMIT:
                        raise MachineDayError("Invalid or over-budget billing total")
                    expected_total = count
                page_hash = _hash(rows)
                if rows and page_hash in pages_seen:
                    raise MachineDayError("Repeated billing page; complete scan cannot be established")
                pages_seen.add(page_hash)
                for row in rows:
                    if str(row.get("OwnerUin")) != ACCOUNT_ID:
                        raise ValueError("Billing OwnerUin does not match configured account")
                    if row.get("BusinessCode") != product:
                        raise ValueError("Unexpected billing product")
                    value = row.get("BillDay")
                    # The organization API also serializes the Beijing date as midnight.
                    if not isinstance(value, str) or not (
                        match := re.fullmatch(r"([0-9]{4}-[0-9]{2}-[0-9]{2})(?: 00:00:00)?", value)
                    ):
                        raise ValueError("Missing or invalid billing BillDay")
                    try:
                        partition = date.fromisoformat(match[1])
                    except ValueError as exc:
                        raise ValueError("Invalid billing BillDay") from exc
                    # Some product-filtered requests return the bill month. All
                    # rows still count toward pagination, but not toward usage.
                    if partition.replace(day=1) != bill_day.replace(day=1):
                        raise ValueError("Billing BillDay is outside the requested month")
                    if partition != bill_day:
                        continue
                    left, right = (
                        self._fee_time(row.get("FeeBeginTime")),
                        self._fee_time(row.get("FeeEndTime")),
                    )
                    if right <= left:
                        raise ValueError("Invalid charge interval")
                    # Observed CVM hourly bills end at hh:59:59, one second
                    # before the next charge. Do not extend partial or TKE bills.
                    if (
                        product == "p_cvm"
                        and left == left.replace(minute=0, second=0, microsecond=0)
                        and right - left == timedelta(hours=1, seconds=-1)
                    ):
                        right += timedelta(seconds=1)
                    snapshot = self._bill_snapshot(row, product)
                    if snapshot is not None:
                        snapshots.append(
                            {
                                **snapshot,
                                "observed_from": left.replace(tzinfo=None),
                                "observed_until": right.replace(tzinfo=None),
                            }
                        )
                offset += len(rows)
                # Like the billing importer, only a short page proves EOF: Total
                # may be cached below the actual row count. A shortfall relative
                # to the first count is still evidence of possible truncation.
                if len(rows) < page_size:
                    if offset < expected_total:
                        raise MachineDayError(
                            "Billing pagination incomplete: shortfall against reported total"
                        )
                    break
                if offset >= BILLING_ROW_LIMIT:
                    raise MachineDayError("Billing pagination incomplete or over budget")
                context = page.get("Context")
                if context is not None and (not isinstance(context, str) or len(context) > 65536):
                    raise ValueError("Invalid billing pagination context")
        return self._merge_snapshots(snapshots) if merge else snapshots

    @staticmethod
    def _fee_time(value):
        if not isinstance(value, str):
            raise TypeError("Missing billing charge time")
        stamp = datetime.fromisoformat(value)
        # Tencent's zone-less bill times are Beijing local, unlike our DB UTC-naive times.
        return (
            stamp.replace(tzinfo=BEIJING).astimezone(UTC) if stamp.tzinfo is None else _utc(stamp)
        )

    def _bill_snapshot(self, row, product):
        components = row.get("ComponentSet", [])
        if not isinstance(components, list) or (product == "p_011691" and not components):
            raise ValueError("Missing or invalid billing components")
        if product == "p_011691":
            native_compute = False
            for component in components:
                code = component.get("ItemCode")
                if isinstance(code, str):
                    if code in NATIVE_COMPONENTS:
                        native_compute = True
                    elif re.search(r"_(cpu|mem)(?:_|$)", code):
                        raise ValueError("Unreviewed native compute component")
            if not native_compute:
                return None  # Disk/network-only rows do not identify billable machines.

        regions = set()
        for component in components:
            values = component.get("ComponentConfig") or []
            if not isinstance(values, list):
                raise TypeError("Invalid billing component config")
            for item in values:
                if item.get("Name") == "地域":
                    value = item.get("Value")
                    if not isinstance(value, str):
                        raise ValueError("Invalid billing region evidence")
                    regions.add(value)
        if len(regions) > 1:
            raise ValueError("Conflicting billing region evidence")
        mapped = REGION_IDS.get(str(row.get("RegionId")))
        region = next(iter(regions), None) or mapped
        if not region:
            raise ValueError("Unsupported billing region mapping")
        if region not in self.profile["regions"]:
            raise ValueError("Billing region is outside configured scope")
        if mapped and mapped != region:
            raise ValueError("Conflicting billing region evidence")
        resource = row.get("ResourceId", "")
        if product == "p_cvm":
            if not isinstance(resource, str) or not re.fullmatch(r"ins-[a-z0-9]+", resource):
                raise ValueError("Invalid CVM billing identity")
            cluster, kind, machine = "", "cvm", resource
        else:
            if not isinstance(resource, str) or not re.fullmatch(
                r"cls-[a-z0-9]+_np-[a-z0-9-]+", resource
            ):
                raise ValueError("Invalid native billing machine identity")
            cluster, machine = resource.split("_", 1)
            if cluster != self.profile["cluster_id"] or region != self.profile["cluster_region"]:
                raise ValueError("Native billing machine is outside configured cluster")
            kind = "tke_native"
        return {
            "machine_id": machine,
            "region": region,
            "cluster_id": cluster,
            "resource_class": kind,
        }

    @staticmethod
    def _merge_snapshots(snapshots):
        # Canonical billing identities already fix the class: CVM has an empty
        # cluster and ins-* ID; native has a cluster and np-* ID.
        # Union overlapping or adjacent charge intervals, never bridge gaps.
        identity_fields = ("region", "cluster_id", "machine_id", "resource_class")
        groups = {}
        for row in snapshots:
            key = tuple(row[k] for k in identity_fields)
            groups.setdefault(key, []).append(row)
        result = []
        for rows in groups.values():
            previous = None
            for row in sorted(rows, key=lambda r: r["observed_from"]):
                left, right = row["observed_from"], row["observed_until"]
                if previous is not None and left <= previous["observed_until"]:
                    previous["observed_until"] = max(right, previous["observed_until"])
                    continue
                previous = {
                    **{k: row[k] for k in identity_fields},
                    "observed_from": left,
                    "observed_until": right,
                }
                result.append(previous)
        return result

    def _target(self, target):
        # A consumer can outlive a Pod contract cutover. Check the version of
        # the reader doing the conversion, not just the task against the DB.
        version_key = "pod_contract_version" if target.get("kind") == "pod" else "contract_version"
        if "contract_version" in target and target["contract_version"] != self.profile.get(version_key):
            raise ValueError("Task contract version differs from the reader contract")
        region = target.get("region")
        if region not in self.profile["regions"]:
            raise ValueError("Target region outside collection scope")
        if target.get("kind") == "machine":
            kind, entity = target.get("resource_class"), target.get("machine_id")
            if kind not in {"cvm", "tke_native"}:
                raise ValueError("Unsupported machine class")
            prefix = "ins" if kind == "cvm" else "np"
            if not isinstance(entity, str) or not re.fullmatch(prefix + r"-[a-z0-9-]+", entity):
                raise ValueError("Invalid machine target identity")
            if kind == "cvm":
                if target.get("cluster_id", "") != "":
                    raise ValueError("CVM must not inherit cluster identity")
                return kind, entity
        elif target.get("kind") == "pod":
            kind, entity = "pod", target.get("pod_uid")
            # The off switch stops new work; a retained contract can drain old tasks.
            if kind not in self.profile["contracts"]:
                raise ValueError("Pod monitoring requires a configured Pod contract")
            if (
                not isinstance(entity, str)
                or not entity
                or len(entity) > 255
                or target.get("namespace") not in self.profile["namespaces"]
                or not isinstance(target.get("pod_name"), str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", target["pod_name"])
            ):
                raise ValueError("Invalid Pod target identity")
            selector = target.get("node_instance_id")
            if (
                not isinstance(selector, str)
                or len(selector) > 255
                or not re.fullmatch(r"ins-[a-z0-9]+|np-[a-z0-9]+(?:-[a-z0-9]+)*", selector)
            ):
                raise ValueError("Pod requires a validated historical node instance ID")
        else:
            raise ValueError("Unsupported collection target kind")
        if (
            target.get("cluster_id") != self.profile["cluster_id"]
            or region != self.profile["cluster_region"]
        ):
            raise ValueError("Target outside configured cluster scope")
        return kind, entity

    def machine_daily(self, day: date, targets: list[dict]) -> dict:
        """One provider daily mean and daily peak per billed identity/metric."""
        start = datetime.combine(day, datetime.min.time(), BEIJING)
        end = start + timedelta(days=1)
        scope = {"Period": 86400, "StartTime": start.isoformat(), "EndTime": end.isoformat()}
        groups, result = {}, {}
        self.verify_account()
        for target in targets:
            if target.get("kind") != "machine" or target.get("account_id") != ACCOUNT_ID:
                raise MachineDayError("expected billed machines for the configured Tencent account")
            try:
                kind, entity = self._target(target)
                region, cluster = target["region"], target["cluster_id"]
            except (KeyError, TypeError, ValueError) as exc:
                raise MachineDayError("invalid billed machine target for daily monitor") from exc
            key = (region, cluster, entity)
            if key in result:
                raise MachineDayError("duplicate billed machine")
            result[key] = {"cpu": None, "cpu_peak": None, "memory": None, "memory_peak": None}
            groups.setdefault((kind, region, cluster), []).append(entity)

        def daily_sample(timestamps, arrays):
            """Read one value per named statistic at Beijing midnight; skip the next bucket."""
            if not isinstance(timestamps, list):
                raise MachineDayError("invalid daily timestamps")
            for name, values in arrays.items():
                if not isinstance(values, list) or len(values) != len(timestamps):
                    raise MachineDayError(f"invalid daily {name} values")
            found, seen = {name: None for name in arrays}, set()
            for index, stamp in enumerate(timestamps):
                try:
                    stamp = _number(stamp)
                except (ValueError, OverflowError) as exc:
                    raise MachineDayError("invalid daily timestamp") from exc
                if stamp not in (start.timestamp(), end.timestamp()) or stamp in seen:
                    raise MachineDayError("duplicate or misaligned Beijing daily timestamp")
                seen.add(stamp)
                if stamp != start.timestamp():
                    continue  # The provider also returns the next midnight bucket; it is not this day.
                for name, values in arrays.items():
                    value = values[index]
                    if value is None:
                        continue
                    try:
                        value = _number(value)
                    except (ValueError, OverflowError) as exc:
                        raise MachineDayError(f"invalid daily {name} percentage") from exc
                    if value > 100:
                        raise MachineDayError(f"daily {name} percentage outside 0..100")
                    found[name] = value
            return found

        def daily_dimensions(series):
            try:
                return self._dimensions(series)
            except (KeyError, TypeError, ValueError) as exc:
                raise MachineDayError("invalid daily monitor dimensions") from exc

        for (kind, region, cluster), members in groups.items():
            cvm = kind == "cvm"
            namespace = "QCE/CVM" if cvm else "QCE/TKE2"
            names = ALLOWED_METRICS[kind]
            # CVM advertises only MAX at 86400; AvgValues is consumed as separately verified evidence.
            wanted = [(name, "max" if cvm else "avg") for name in names.values()]
            if not cvm:
                wanted += [(NATIVE_MAX_METRICS[field], "max") for field in names]
            for name, statistic in wanted:
                response = self.call("monitor", "DescribeBaseMetrics", region, Namespace=namespace, MetricName=name)
                try:
                    metric, = (m for m in response["MetricSet"] if m["MetricName"] == name)
                    valid = metric["Unit"] == "%" and any(str(p["Period"]) == "86400" and
                        statistic in p["StatType"] for p in metric["Periods"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise MachineDayError("invalid daily source metadata") from exc
                if not valid:
                    raise MachineDayError("unexpected daily source metadata")
            size = CVM_BATCH_SIZE if cvm else TKE_BATCH_SIZE
            for offset in range(0, len(members), size):
                ids = members[offset:offset + size]
                if cvm:
                    for field, name in names.items():
                        data = self.call("monitor", "GetMonitorData", region, **scope, Namespace=namespace,
                                         MetricName=name, SpecifyStatistics=3, Instances=[{"Dimensions": [
                                             {"Name": "InstanceId", "Value": i}]} for i in ids])
                        self._check_daily_response(data)
                        if data.get("MetricName", name) != name or not isinstance(data.get("DataPoints"), list):
                            raise MachineDayError("unexpected CVM daily metric or series")
                        seen = set()
                        for series in data["DataPoints"]:
                            dims = daily_dimensions(series)
                            entity = dims.get("InstanceId")
                            if set(dims) != {"InstanceId"} or entity not in ids or entity in seen:
                                raise MachineDayError("unexpected or duplicate CVM daily identity")
                            seen.add(entity)
                            values, peaks = series.get("AvgValues"), series.get("MaxValues")
                            if not isinstance(values, list):
                                raise MachineDayError("missing or invalid CVM daily AvgValues")
                            if not isinstance(peaks, list):
                                raise MachineDayError("missing or invalid CVM daily MaxValues")
                            stats = daily_sample(series.get("Timestamps"), {"avg": values, "max": peaks})
                            row = result[(region, cluster, entity)]
                            row[field], row[f"{field}_peak"] = stats["avg"], stats["max"]
                    continue
                pairs = [(field, name, "avg") for field, name in names.items()]
                pairs += [(field, NATIVE_MAX_METRICS[field], "max") for field in names]
                data = self.call("monitor", "DescribeStatisticData", region, **scope, Module="monitor",
                                 Namespace=namespace, MetricNames=[name for _, name, _ in pairs], Conditions=[
                                     {"Key": "tke_cluster_instance_id", "Operator": "=", "Value": [cluster]},
                                     {"Key": "un_instance_id", "Operator": "in" if len(ids) > 1 else "=", "Value": ids},
                                 ])
                self._check_daily_response(data)
                if not isinstance(data.get("Data"), list):
                    raise MachineDayError("invalid TKE daily series")
                try:
                    by_name = {entry["MetricName"]: entry["Points"] for entry in data["Data"]}
                except (KeyError, TypeError) as exc:
                    raise MachineDayError("invalid TKE daily metric group") from exc
                if len(by_name) != len(data["Data"]) or by_name.keys() - {name for _, name, _ in pairs}:
                    raise MachineDayError("unexpected or duplicate TKE daily metric group")
                for field, name, statistic in pairs:
                    points = by_name.get(name, [])
                    if not isinstance(points, list) or len(points) > len(ids):
                        raise MachineDayError("invalid TKE node series")
                    seen = set()
                    for series in points:
                        dims = daily_dimensions(series)
                        entity = dims.get("un_instance_id")
                        if (dims.get("tke_cluster_instance_id", cluster) != cluster or entity not in ids
                                or {"pod_name", "namespace"} & dims.keys() or entity in seen):
                            raise MachineDayError("unexpected or duplicate TKE daily identity")
                        seen.add(entity)
                        values = series.get("Values")
                        if not isinstance(values, list):
                            raise MachineDayError("invalid TKE daily values")
                        try:
                            timestamps = [v["Timestamp"] for v in values]
                            percentages = [v["Value"] for v in values]
                        except (KeyError, TypeError) as exc:
                            raise MachineDayError("invalid TKE daily values") from exc
                        value = daily_sample(timestamps, {"value": percentages})["value"]
                        row = result[(region, cluster, entity)]
                        row[field if statistic == "avg" else f"{field}_peak"] = value
        for row in result.values():
            for metric in ("cpu", "memory"):
                mean, peak = row[metric], row[f"{metric}_peak"]
                if mean is None:
                    if peak is not None:
                        raise MachineDayError("daily peak without a daily mean")
                    continue
                if peak is not None and not mean - 1e-9 <= peak <= 100:
                    raise MachineDayError("daily peak below the daily mean or outside 0..100")
        return result

    @staticmethod
    def _check_daily_response(data):
        if data.get("Period") != 86400 or any(data.get(k) for k in ("Truncated", "HasMore", "NextToken")):
            raise MachineDayError("incorrect period or truncated daily monitor response")

    def window(self, start: datetime, end: datetime, targets: list[dict]) -> list[dict]:
        start, end = _utc(start), _utc(end)
        if not timedelta(0) < end - start <= timedelta(days=1) or any(
            t.second or t.microsecond for t in (start, end)
        ):
            raise ValueError("Read windows must be minute-aligned and <=24 hours")
        if not isinstance(targets, list) or len(targets) > 10_000:
            raise ValueError("Collection target budget exceeded")
        # Validate all targets and all horizons before any monitor request.
        checked, identities = [], {}
        now = datetime.now(UTC)
        for target in targets:
            kind, entity = self._target(target)
            if kind == "pod":
                if end - start > SHORT_WINDOW:
                    raise ValueError("Pod read windows must be <=30 minutes")
            elif start.astimezone(BEIJING).date() != (end - timedelta(minutes=1)).astimezone(BEIJING).date():
                raise ValueError("Machine read windows cannot cross Beijing midnight")
            key = (kind, entity)
            if key in identities:
                if target != identities[key]:
                    raise ValueError("Ambiguous duplicate target identity")
                continue
            identities[key] = target
            for entry in self.profile["contracts"][kind].values():
                if entry.get("timestamp_alignment_verified") is not True or end > now:
                    raise ValueError("Unverified timestamp alignment or future source window")
                if (now - start).total_seconds() > entry["verified_horizon_seconds"] - entry["safety_margin_seconds"]:
                    raise SourceReplayExpired("Requested start is outside the verified source replay horizon")
            checked.append((target, kind, entity))
        if not checked:
            return []
        self.verify_account()
        self._verify_contracts({kind for _, kind, _ in checked})
        points = {}
        groups = {}
        bucket_end = start.replace(minute=start.minute // POD_WINDOW_MINUTES * POD_WINDOW_MINUTES) + POD_WINDOW
        for target, kind, entity in checked:
            # Only versioned task targets sharing one UTC bucket coalesce.
            # Versionless probes keep their independently verified exact queries.
            group_key = ""
            if kind == "pod":
                group_key = target.get("contract_version") if end <= bucket_end else None
                group_key = (group_key, "" if group_key else entity)
            key = (kind, target["region"], target.get("cluster_id", ""), group_key)
            groups.setdefault(key, []).append((target, entity))
        for (kind, region, cluster, _), group in groups.items():
            points_per_series = (end - start) // timedelta(minutes=1) + 1
            size = min(CVM_BATCH_SIZE, CVM_POINT_LIMIT // points_per_series) if kind == "cvm" else TKE_BATCH_SIZE
            for offset in range(0, len(group), size):
                batch = {entity: target for target, entity in group[offset:offset+size]}
                if kind == "cvm":
                    for metric, name in ALLOWED_METRICS[kind].items():
                        response = self.call("monitor", "GetMonitorData", region,
                            Namespace="QCE/CVM", MetricName=name, Period=60, SpecifyStatistics=1,
                            StartTime=start.isoformat(), EndTime=end.isoformat(),
                            Instances=[{"Dimensions": [{"Name": "InstanceId", "Value": entity}]} for entity in batch])
                        if response.get("Period") != 60 or not isinstance(response.get("DataPoints"), list):
                            raise ValueError("CVM source period/response mismatch")
                        if response.get("Truncated") or response.get("HasMore") or response.get("NextToken"):
                            raise ValueError("CVM provider response is truncated")
                        for series in response["DataPoints"]:
                            entity = self._dimensions(series).get("InstanceId")
                            if entity not in batch:
                                raise ValueError("Unexpected CVM metric identity")
                            self._parse_cvm({**response, "DataPoints": [series]}, batch[entity], metric, start, end, points)
                    continue
                keys = ("tke_cluster_instance_id", "un_instance_id")
                if kind == "pod":
                    keys += ("namespace", "pod_name")
                    selectors = {
                        (cluster, target["node_instance_id"], target["namespace"], target["pod_name"]): entity
                        for entity, target in batch.items()
                    }
                    if len(selectors) != len(batch):
                        raise ValueError("Ambiguous duplicate Pod selectors")
                else:
                    selectors = {(cluster, entity): entity for entity in batch}
                dimensions = {
                    key: list(dict.fromkeys(values))
                    for key, values in zip(keys, zip(*selectors), strict=True)
                }
                conditions = [
                    {"Key": key, "Operator": "=" if len(values) == 1 else "in", "Value": values}
                    for key, values in dimensions.items()
                ]
                left = start
                while left < end:
                    right = min(end, left + SHORT_WINDOW)
                    response = self.call("monitor", "DescribeStatisticData", region, Module="monitor", Namespace="QCE/TKE2",
                        MetricNames=list(ALLOWED_METRICS[kind].values()), Period=60,
                        StartTime=left.isoformat(), EndTime=right.isoformat(), Conditions=conditions)
                    try:
                        self._parse_tke(response, kind, dimensions, selectors, left, right, points)
                    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
                        if kind == "pod" and len(batch) > 1:
                            raise PodBatchResponseError("Pod batch response rejected") from exc
                        raise
                    left = right
        self.stats["points"] += len(points)
        return list(points.values())

    @staticmethod
    def _dimensions(series):
        result = {}
        for item in series["Dimensions"]:
            name, value = item["Name"], item["Value"]
            if name in result or not isinstance(value, str):
                raise ValueError("Invalid duplicate source dimensions")
            result[name] = value
        return result

    def _point(self, points, kind, entity, metric, stamp, value, start, end):
        stamp = _number(stamp)
        timestamp = datetime.fromtimestamp(stamp, UTC)
        if timestamp.second or timestamp.microsecond or not start <= timestamp <= end:
            raise ValueError("Source timestamp outside requested minute window")
        if timestamp == end or value is None:
            return  # Provider includes next endpoint and null padding; neither is an observation.
        value = _number(value)
        contract = self.profile["contracts"][kind][metric]["contract"]
        value = _number(value * contract["source_scale"])
        unit = "absolute" if kind == "pod" else "percent"
        if unit == "percent" and value > 100:
            raise ValueError("Machine utilization percent outside 0..100")
        key = (entity, metric, timestamp)
        point = {
            "entity": entity,
            "metric": metric,
            "timestamp": timestamp,
            "value": value,
            "unit": unit,
        }
        if key in points and points[key] != point:
            raise ValueError("Conflicting duplicate source points")
        points[key] = point
        if len(points) > 250_000:
            raise ValueError("Window point budget exceeded")

    def _parse_cvm(self, response, target, metric, start, end, points):
        if response.get("Period") != 60 or not isinstance(response.get("DataPoints"), list):
            raise ValueError("CVM source period/response mismatch")
        if (
            response.get("MetricName", ALLOWED_METRICS["cvm"][metric])
            != ALLOWED_METRICS["cvm"][metric]
        ):
            raise ValueError("Unexpected CVM metric")
        for series in response["DataPoints"]:
            if self._dimensions(series) != {"InstanceId": target["machine_id"]}:
                raise ValueError("Unexpected CVM metric identity")
            values = series.get("AvgValues")
            if not isinstance(values, list) or (not values and series.get("Values")):
                if not self.profile["contracts"]["cvm"][metric]["contract"]["values_avg_verified"]:
                    raise ValueError("CVM AvgValues required; Values avg semantics unverified")
                values = series.get("Values")
            timestamps = series.get("Timestamps")
            if (
                not isinstance(values, list)
                or not isinstance(timestamps, list)
                or len(timestamps) != len(values)
            ):
                raise ValueError("Unexpected CVM source arrays")
            for stamp, value in zip(timestamps, values, strict=True):
                self._point(points, "cvm", target["machine_id"], metric, stamp, value, start, end)

    def _parse_tke(self, response, kind, dimensions, selectors, start, end, points):
        if response.get("Period") != 60 or not isinstance(response.get("Data"), list):
            raise ValueError("TKE source period/response mismatch")
        if (
            response.get("Truncated")
            or response.get("HasMore")
            or response.get("TotalCount", 0) >= 2000
        ):
            raise ValueError("TKE provider series truncation boundary")
        reverse = {v: k for k, v in ALLOWED_METRICS[kind].items()}
        for metric in response["Data"]:
            name, series_set = metric.get("MetricName"), metric.get("Points")
            if name not in reverse or not isinstance(series_set, list):
                raise ValueError("Unexpected TKE metric response")
            if len(series_set) >= 2000:
                raise ValueError("TKE provider series truncation boundary")
            for series in series_set:
                dims = self._dimensions(series)
                selector = tuple(dims.get(key) for key in dimensions)
                entity = selectors.get(selector)
                if entity is None:
                    # Independent IN filters can return unrequested combinations.
                    if kind == "pod" and len(selectors) > 1 and all(
                        value in allowed
                        for value, allowed in zip(selector, dimensions.values(), strict=True)
                    ):
                        continue
                    raise ValueError("Unexpected TKE metric identity")
                if kind == "tke_native" and any(k in dims for k in ("pod_name", "namespace")):
                    raise ValueError("Pod series cannot be machine telemetry")
                for value in series["Values"]:
                    self._point(
                        points,
                        kind,
                        entity,
                        reverse[name],
                        value["Timestamp"],
                        value["Value"],
                        start,
                        end,
                    )


def probe(profile, *, reader=None, now=None, bill_day=None):
    """Read-only capability metadata and complete bounded billing sample; no monitor ingestion."""
    reader = reader or TencentReader(profile, probe=True)
    reader.verify_account()
    now = _utc(now or datetime.now(UTC))
    day = bill_day or (now.astimezone(BEIJING).date() - timedelta(days=1))
    candidates = reader.billing_candidates(day)
    metadata = []
    for namespace in ("QCE/CVM", "QCE/TKE2"):
        response = reader.call(
            "monitor", "DescribeBaseMetrics", profile["cluster_region"], Namespace=namespace
        )
        names = {
            entry["contract"]["metric"]
            for metrics in profile["contracts"].values()
            for entry in metrics.values()
            if entry["contract"]["namespace"] == namespace
        }
        metadata.extend(
            {
                "namespace": namespace,
                "metric": m["MetricName"],
                "unit": m.get("Unit"),
                "periods": m.get("Periods"),
            }
            for m in response.get("MetricSet", [])
            if m["MetricName"] in names
        )
    return {
        "dry_run": True,
        "bill_day": day.isoformat(),
        "billing_candidates": len(candidates),
        "source": reader.stats,
        "metric_metadata": metadata,
        "full_replay_horizon_verified": False,
        "unit_conversion_verified": False,
        "notice": "Billing/capabilities sample is not a horizon or unit canary; no database was opened",
    }
