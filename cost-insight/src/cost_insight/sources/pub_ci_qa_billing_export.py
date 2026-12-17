"""The four approved public billing views; amounts are USD list price, never net.

A frozen SELECT is not proof of a complete billing day. Deletion authority is
supplied separately by the day replacement coordinator, not inferred here.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any

PROFILE = "pub_ci_qa_usd_v1"
LOCATION = "us-west1"
CUTOVER = date(2026, 12, 1)
DATASET = "warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost"
ACCOUNTS = {
    "gcp": frozenset(("pingcap-testing-account", "qa-infra-dev", "gcp-qa-system-testing-dev",
                      "qa-kernel-test", "gcp-qa-dbaas-dev")),
    "aws": frozenset(("131464424160", "296171618728", "380838443567", "676546228356",
                      "986330900858")),
    "azure": frozenset(("aaa5414d-7537-4e24-99bd-a7a841221810",
                        "abd27163-b965-4217-8cba-2a4c799579fe")),
    "alibaba": frozenset(("5028760335873601",)),
}
F04 = "380838443567"
F04_TAG = "prod-us-west-2-f04"
USEDBY_KEYS = ("usedby", "user_usedby", "used_by", "user:usedby", "user_used_by")
FIELDS = (
    "resource_daily_cost_key", "provider", "source_ledger", "billing_period", "invoice_month",
    "usage_date", "billing_account_id", "account_id", "service_code", "service", "sku",
    "sku_description", "usage_type", "charge_type", "region", "resource_id", "resource_name",
    "k8s_cluster_name", "k8s_namespace", "k8s_workload_name", "k8s_workload_type", "tag_owner",
    "tag_team", "tag_repo", "tag_branch", "tag_project", "tag_env", "tag_component",
    "tag_service_type", "tag_tenant", "tag_used_by", "tag_shared_pool", "labels_fingerprint",
    "labels_json", "usage_quantity", "usage_unit", "currency", "list_price", "list_price_usd",
    "source_line_count", "billing_data_as_of",
)
LOG = logging.getLogger(__name__)
Q9 = Decimal("0.000000001")
MAX_AMOUNT = Decimal("9999999.999999999")


def validate_billing_account(vendor: str, account_id: str) -> None:
    if (vendor, account_id) == ('aws', '946646677266'):
        raise ValueError('AWS 946646677266 retains its legacy split source; public billing is not allowed')
    if account_id not in ACCOUNTS.get(vendor, ()):
        raise ValueError('Unapproved public billing account')


@dataclass(frozen=True)
class BillingScope:
    vendor: str
    account_id: str
    usage_date: date
    billing_periods: tuple[date, ...]

    def __post_init__(self):
        validate_billing_account(self.vendor, self.account_id)
        if type(self.usage_date) is not date:
            raise ValueError("usage_date must be a DATE")
        if (not self.billing_periods or len(set(self.billing_periods)) != len(self.billing_periods)
                or any(type(p) is not date or p.day != 1 for p in self.billing_periods)):
            raise ValueError("Explicit unique billing month set is required")

    @property
    def table(self) -> str:
        return f"{DATASET}.{self.vendor}_resource_daily_cost"


@dataclass(frozen=True)
class FrozenBillingDay:
    scope: BillingScope
    summaries: tuple[dict[str, Any], ...]
    details: tuple[dict[str, Any], ...]
    input_digest: str
    complete_result: bool
    revision: str | None
    # Rebuild projections before DML; original input never belongs in facts or repr.
    _source_rows_json: tuple[str, ...] = dataclass_field(repr=False)


def _json_default(value):
    if isinstance(value, (Decimal, date, datetime)):
        return str(value) if isinstance(value, Decimal) else value.isoformat()
    raise TypeError("Billing audit payload has an unsupported value")


def canonical_json(value) -> str:
    return json.dumps(value, default=_json_default, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def _day(value) -> date:
    if isinstance(value, datetime):
        raise TypeError("Expected source DATE, not timestamp")
    return value if type(value) is date else date.fromisoformat(value)


def _required(value, name):
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"Missing or invalid {name}")
    return value


def _text(value):
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise TypeError("Billing dimensions must be strings")
    return value


def _decimal(value, name):
    if value is None or isinstance(value, (float, bool)):
        raise ValueError(f"Missing or inexact {name}")
    try:
        result = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name}") from exc
    if not result.is_finite():
        raise ValueError(f"Nonfinite {name}")
    return result


def usd_amount(value) -> Decimal:
    value = _decimal(value, "list_price_usd")
    with localcontext() as ctx:
        ctx.prec = 128
        try:
            result = value.quantize(Q9, rounding=ROUND_HALF_UP)
        except InvalidOperation as exc:
            raise ValueError("Public list price exceeds existing precision") from exc
    if abs(result) > MAX_AMOUNT:
        raise ValueError("Public list price exceeds existing DECIMAL(16,9)")
    return result


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result and result[key] != value:
            raise ValueError("Conflicting duplicate label")
        result[key] = value
    return result


def parse_labels(value) -> dict[str, str | None]:
    if value in (None, ""):
        return {}
    if isinstance(value, str):
        value = json.loads(value, object_pairs_hook=_unique_object)
    if value is None:
        return {}
    if isinstance(value, list):
        pairs = []
        for item in value:
            if not isinstance(item, Mapping) or set(item) != {"key", "value"}:
                raise ValueError("Invalid label array entry")
            pairs.append((item["key"], item["value"]))
        value = _unique_object(pairs)
    if not isinstance(value, Mapping) or any(
        not isinstance(k, str) or not k or (v is not None and not isinstance(v, str))
        for k, v in value.items()
    ):
        raise ValueError("Labels must be an object or key/value array of strings")
    return dict(value)


def _first(tags, *keys):
    return next((tags[k] for k in keys if tags.get(k) not in (None, "")), None)


def _gcp_consumption_dimensions(tags, service, sku):
    # Same classification/precedence as gcp_billing_export.build_gcp_billing_summary_query.
    def label(*keys):
        return next((tags[key] for key in keys if key in tags), None)
    cluster = label('goog-k8s-cluster-name')
    namespace = label('k8s-namespace', 'namespace')
    workload = label('k8s-workload-name')
    reserved = namespace is not None and namespace.startswith(('kube:', 'goog-k8s-'))
    direct = namespace is not None and workload is not None and not reserved
    gke = service == 'Kubernetes Engine' or cluster is not None or direct or reserved
    residual = {'kube:system-overhead': 'system_overhead', 'kube:unallocated': 'idle',
                'goog-k8s-unknown': 'unknown', 'goog-k8s-unsupported-sku': 'unsupported'}.get(namespace)
    if residual is None and service == 'Kubernetes Engine' and workload is None:
        residual = 'control_plane'
    if residual is None and gke:
        residual = 'unclassified'
    component = 'control_plane' if service == 'Kubernetes Engine' else next((kind for kind, pattern in (
        ('cpu', r'\b(core|cpu|vcpu)\b'), ('memory', r'\b(ram|memory)\b'),
        ('gpu', r'\b(gpu|nvidia)\b'), ('storage', r'\b(disk|storage|hyperdisk|pd capacity)\b'),
        ('network', r'\b(network|egress|data transfer)\b'),
    ) if re.search(pattern, (sku or '').lower())), 'other')
    return {
        'source_allocation_scope': 'gke_direct' if direct else 'gke_residual' if gke else 'direct',
        'cluster_name': cluster, 'cluster_location': label('goog-k8s-cluster-location'),
        'namespace': namespace, 'workload_name': workload, 'workload_type': label('k8s-workload-type'),
        'kubernetes_cost_class': 'direct' if direct else 'residual' if gke else None,
        'kubernetes_residual_type': residual, 'kubernetes_cost_component': component if gke else None,
    }


def adapt_billing_row(scope: BillingScope, raw: Mapping[str, Any]):
    # Reuse the established shape/driver classifiers, not their legacy identity.
    from cost_insight.jobs.sync_gcp_billing_summary import _normalize_summary_row
    from cost_insight.jobs.sync_gcp_unmatched_resources import _normalize_resource_row

    if {'effective_cost', 'credit_amount', 'net_cost'} & raw.keys():
        raise ValueError('Unavailable effective/credit/net fields are not public source input')
    if raw.get("provider") != scope.vendor or raw.get("account_id") != scope.account_id:
        raise ValueError("Public billing row is outside account scope")
    if (_day(raw.get("usage_date")) != scope.usage_date
            or _day(raw.get("billing_period")) not in scope.billing_periods):
        raise ValueError("Public billing row is outside day/billing-period scope")
    ledger = _required(raw.get("source_ledger"), "source_ledger")
    key = _required(raw.get("resource_daily_cost_key"), "resource_daily_cost_key")
    _text(raw.get("billing_account_id"))
    _required(raw.get("currency"), "original currency")
    _decimal(raw.get("list_price"), "original list_price")
    if raw.get("usage_quantity") is not None:
        _decimal(raw["usage_quantity"], "usage_quantity")
    tags = parse_labels(raw.get("labels_json"))
    aws = scope.vendor == 'aws'
    def resource_tag(name, *fallbacks):
        keys = tuple(key for label in (name, *fallbacks)
                     for key in ((label, 'user_' + label) if aws else (label,)))
        return _first(tags, *keys)
    if scope.account_id == F04 and (raw.get("tag_used_by") != F04_TAG or any(
        tags.get(k) not in (None, "", F04_TAG) for k in USEDBY_KEYS
    )):
        raise ValueError("F04 account/tag boundary conflict")
    # Preserve the original labels; add canonical routing aliases only when absent.
    routing_aliases = [
        ('usedby', USEDBY_KEYS, 'tag_used_by'),
        ('tenant', ('tenant', 'user_tenant') if aws else ('tenant',), 'tag_tenant'),
        ('shared_pool', ('shared_pool', 'shared-pool', 'user_shared_pool') if aws else
         ('shared_pool', 'shared-pool'), 'tag_shared_pool'),
    ]
    if aws:
        routing_aliases.append(('cluster', ('cluster', 'user_cluster'), 'k8s_cluster_name'))
    for canonical, aliases, standard in routing_aliases:
        val = _first(tags, *aliases) or _text(raw.get(standard))
        if tags.get(canonical) in (None, '') and val is not None:
            tags[canonical] = val
    gcp = scope.vendor == "gcp"
    author = (_first(tags, "k8s-label/author", "author", "k8s-label/prow.k8s.io/refs.author",
                     "prow.k8s.io/refs.author") if gcp else _first(tags, *USEDBY_KEYS))
    repo = (_first(tags, "k8s-label/repo", "repo", "k8s-label/prow.k8s.io/refs.repo",
                   "prow.k8s.io/refs.repo") if gcp else _first(tags, "repo"))
    branch = (_first(tags, 'k8s-label/prow.k8s.io/refs.base_ref', 'prow.k8s.io/refs.base_ref',
                     'k8s-label/branch', 'branch') if gcp else
              _first(tags, 'k8s-label/branch', 'branch', 'k8s-label/prow.k8s.io/refs.base_ref',
                     'prow.k8s.io/refs.base_ref'))
    identity = [PROFILE, scope.vendor, scope.account_id, ledger,
                _day(raw["billing_period"]).isoformat(), scope.usage_date.isoformat(), key]
    row_hash = hashlib.sha256(canonical_json(identity).encode()).hexdigest()
    resource_name = (_text(raw.get("resource_name")) or '').strip() or None
    resource_id = (_text(raw.get("resource_id")) or '').strip() or None
    if not resource_name and resource_id and len(resource_id) > 512:
        raise ValueError('ID-only detail display exceeds the existing resource_name column')
    projected = {
        "vendor": scope.vendor, "account_id": scope.account_id,
        "billing_account_id": _text(raw.get("billing_account_id")),
        "export_partition_date": _day(raw["billing_period"]), "usage_date": scope.usage_date,
        "source_schema_version": PROFILE, "source_allocation_scope": "direct",
        "source_row_hash": row_hash, "service_name": _text(raw.get("service")) or raw.get("service_code"),
        "sku_name": _text(raw.get("sku_description")) or raw.get("sku"),
        "usage_type": _text(raw.get("usage_type")) or raw.get("charge_type"),
        "region": raw.get("region"), "author": author,
        "org": (_first(tags, 'k8s-label/org', 'org', 'k8s-label/prow.k8s.io/refs.org',
                       'prow.k8s.io/refs.org') if gcp else resource_tag('tenant', 'org') if aws
                else _first(tags, 'org', 'tenant')) or raw.get("tag_tenant"),
        "repo": repo or raw.get("tag_repo"), "target_branch": branch or raw.get("tag_branch"),
        "resource_name": resource_name, "vendor_tags_json": canonical_json(tags),
        "namespace": raw.get("k8s_namespace"), "workload_name": raw.get("k8s_workload_name"),
        "workload_type": raw.get("k8s_workload_type"), "cluster_name": raw.get("k8s_cluster_name"),
        "owner": resource_tag('icost_owner_email', 'owner_email', 'owner') or raw.get('tag_owner'),
        "project": resource_tag('icost_project', 'project') or raw.get('tag_project'),
        "service": resource_tag('icost_service', 'service'),
        "service_exec_id": resource_tag('icost_service_exec_id', 'service_exec_id'),
        "list_cost": usd_amount(raw.get("list_price_usd")), "currency": "USD",
        "effective_cost": None, "credit_amount": None, "net_cost": None,
        "source_export_time": raw.get("billing_data_as_of"),
    }
    if gcp:
        projected.update(_gcp_consumption_dimensions(tags, projected['service_name'], projected['sku_name']))
    for field, maximum in (
        ("billing_account_id", 128), ("service_name", 255), ("sku_name", 255),
        ("usage_type", 255), ("region", 128), ("resource_name", 512), ("namespace", 255),
        ("workload_name", 512), ("workload_type", 128), ("cluster_name", 255),
        ("owner", 255), ("author", 255), ("org", 255), ("repo", 255),
        ("target_branch", 255), ("project", 255), ("service", 255), ("service_exec_id", 255),
    ):
        if projected.get(field) is not None and len(projected[field]) > maximum:
            raise ValueError(f"Public billing {field} exceeds existing column length")
    if resource_id and len(resource_id) > 1024:
        raise ValueError("Public resource_id exceeds existing column length")
    summary = _normalize_summary_row(projected, preserve_source_row_hash=True)
    detail = None
    if resource_name or resource_id:
        detail = _normalize_resource_row({
            **projected, "resource_name": resource_name or resource_id, "resource_id": resource_id,
            "summary_resource_name": resource_name, "summary_vendor_tags_json": canonical_json(tags),
        })
        detail["source_summary_row_hash"] = row_hash
        detail["source_row_hash"] = row_hash
        detail["currency"] = "USD"
    return summary, detail


def build_billing_query(scope: BillingScope) -> str:
    validate_billing_account(scope.vendor, scope.account_id)
    columns = ', '.join(f'`{field}`' for field in FIELDS)
    f04 = ' AND tag_used_by = @used_by' if scope.account_id == F04 else ''
    return (f'SELECT {columns} FROM `{scope.table}` '
            'WHERE account_id = @account_id AND usage_date = @usage_date '
            'AND billing_period IN UNNEST(@billing_periods)' + f04)


def canonical_utf8_size(value) -> int:
    """Count before encoding: rejected rows cannot consume the encoding budget."""
    if value is None:
        return 4
    if type(value) is bool:
        return 4 if value else 5
    if isinstance(value, (Decimal, date, datetime)):
        return canonical_utf8_size(_json_default(value))
    if isinstance(value, str):
        size = 2
        for char in value:
            code = ord(char)
            if 0xD800 <= code <= 0xDFFF:
                raise ValueError('Invalid Unicode in billing input')
            size += (2 if code in {34, 92, 8, 12, 10, 13, 9} else 6 if code < 32 else
                     1 if code < 128 else 2 if code < 2048 else 3 if code < 65536 else 4)
        return size
    if type(value) is int:
        return len(str(value))
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ValueError('Non-string billing payload key')
        return 2 + max(0, len(value)-1) + sum(
            canonical_utf8_size(key) + 1 + canonical_utf8_size(item)
            for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return 2 + max(0, len(value)-1) + sum(canonical_utf8_size(item) for item in value)
    raise ValueError('Unsupported or inexact billing payload value')


@dataclass
class QueryBudget:
    total_scan_bytes: int = 2 * 1024**3
    per_query_scan_bytes: int = 512 * 1024**2
    canonical_bytes: int = 256 * 1024**2
    max_rows: int = 150_000
    timeout_seconds: int = 120
    scanned_bytes: int = 0
    reserved_canonical_bytes: int = 0
    collected_rows: int = 0
    failed: bool = False

    def __post_init__(self):
        if any(type(v) is not int or v <= 0 for v in (
            self.total_scan_bytes, self.per_query_scan_bytes, self.canonical_bytes,
            self.max_rows, self.timeout_seconds,
        )):
            raise ValueError('Explicit positive billing query bounds are required')


def fetch_billing_day(client, scope: BillingScope, *, budget: QueryBudget) -> FrozenBillingDay:
    """One bounded SELECT of a view, never a physical-table snapshot or raw fallback."""
    from google.cloud import bigquery

    sql = build_billing_query(scope)
    parameters = [
        bigquery.ScalarQueryParameter('account_id', 'STRING', scope.account_id),
        bigquery.ScalarQueryParameter('usage_date', 'DATE', scope.usage_date),
        bigquery.ArrayQueryParameter('billing_periods', 'DATE', sorted(scope.billing_periods)),
    ]
    if scope.account_id == F04:
        parameters.append(bigquery.ScalarQueryParameter('used_by', 'STRING', F04_TAG))
    try:
        return freeze_billing_day(scope, _fetch_bounded_rows(client, sql, parameters, budget))
    except BaseException:
        budget.failed = True
        raise


def fetch_alibaba_billing_day(client, usage_date: date, *, budget: QueryBudget) -> FrozenBillingDay:
    """Compatibility reader; share the bounded public-view period discovery."""
    return fetch_daily_billing_day(client, 'alibaba', '5028760335873601', usage_date, budget=budget)


def fetch_daily_billing_day(client, vendor: str, account_id: str, usage_date: date, *,
                            budget: QueryBudget) -> FrozenBillingDay:
    """Discover all visible billing months, then verify each month's full row count."""
    try:
        return _collect_daily_billing_day(client, vendor, account_id, usage_date, budget)
    except BaseException:
        budget.failed = True
        raise


def _collect_daily_billing_day(client, vendor, account, usage_date, budget):
    from google.cloud import bigquery

    validate_billing_account(vendor, account)
    table = f'{DATASET}.{vendor}_resource_daily_cost'
    f04 = ' AND tag_used_by = @used_by' if account == F04 else ''
    parameters = [bigquery.ScalarQueryParameter('account_id', 'STRING', account),
                  bigquery.ScalarQueryParameter('usage_date', 'DATE', usage_date)]
    if account == F04:
        parameters.append(bigquery.ScalarQueryParameter('used_by', 'STRING', F04_TAG))
    rows = _fetch_bounded_rows(client,
        f'SELECT billing_period, COUNT(*) AS source_rows FROM `{table}` '
        'WHERE account_id = @account_id AND usage_date = @usage_date' + f04
        + ' GROUP BY billing_period', parameters, budget)
    if not rows:
        raise ValueError('Public billing source day is empty')
    scope = BillingScope(vendor, account, usage_date,
                         tuple(sorted(_day(row['billing_period']) for row in rows)))
    expected = {_day(row['billing_period']): row['source_rows'] for row in rows}
    if (len(expected) != len(rows)
            or any(type(count) is not int or count <= 0 for count in expected.values())):
        raise ValueError('Public billing period row count is invalid')
    if sum(expected.values()) > min(100_000, budget.max_rows - budget.collected_rows):
        raise ValueError('Public billing day exceeds the row budget')
    frozen = fetch_billing_day(client, scope, budget=budget)
    actual = dict.fromkeys(scope.billing_periods, 0)
    for row in frozen.summaries:
        actual[row['export_partition_date']] += 1
    if actual != expected:
        raise ValueError('Public billing period row coverage changed')
    return frozen


def _fetch_bounded_rows(client, sql, parameters, budget):
    from google.cloud import bigquery

    if budget.failed:
        raise ValueError('Public billing query budget is stopped')
    job = None
    started = time.monotonic()
    try:
        cap = min(budget.per_query_scan_bytes, budget.total_scan_bytes - budget.scanned_bytes)
        if cap <= 0:
            raise ValueError('Public billing scan budget exhausted')
        options = {'query_parameters': parameters, 'maximum_bytes_billed': cap, 'use_query_cache': False}
        preview = client.query(sql, job_config=bigquery.QueryJobConfig(dry_run=True, **options),
                               location=LOCATION, timeout=30, retry=None, job_retry=None)
        if type(preview.total_bytes_processed) is not int or not 0 <= preview.total_bytes_processed <= cap:
            raise ValueError('Unknown or over-budget public billing scan estimate')
        if time.monotonic() - started >= budget.timeout_seconds:
            raise TimeoutError('Public billing query deadline exceeded')
        job = client.query(sql, job_config=bigquery.QueryJobConfig(**options), location=LOCATION,
                           timeout=30, retry=None, job_retry=None)
        result = job.result(timeout=max(1, budget.timeout_seconds-(time.monotonic()-started)),
                            page_size=1000, retry=None, job_retry=None)
        expected = result.total_rows
        if type(expected) is not int or expected < 0 or expected > min(100_000, budget.max_rows-budget.collected_rows):
            raise ValueError('Unknown or over-budget public billing row count')
        rows = []
        for item in result:
            if time.monotonic() - started >= budget.timeout_seconds:
                raise TimeoutError('Public billing result deadline exceeded')
            row = dict(item)
            size = canonical_utf8_size(row) + 1
            if (budget.reserved_canonical_bytes + size > budget.canonical_bytes
                    or budget.collected_rows >= budget.max_rows or len(rows) >= 100_000):
                raise ValueError('Public billing input encoding budget exceeded')
            budget.reserved_canonical_bytes += size
            budget.collected_rows += 1
            rows.append(row)
        if len(rows) != expected:
            raise ValueError('Truncated public billing result')
        actual = job.total_bytes_processed
        if type(actual) is not int or not 0 <= actual <= cap:
            raise ValueError('Unknown or over-budget public billing actual scan')
        budget.scanned_bytes += actual
        return rows
    except BaseException:
        budget.failed = True
        if job is not None:
            try:
                job.cancel(timeout=30, retry=None)
            except Exception:  # noqa: BLE001 - cancellation must never hide the original failure
                LOG.warning('Public query cancellation failed; query budget remains stopped')
        raise


def freeze_billing_day(scope: BillingScope, rows: Iterable[Mapping[str, Any]], *,
                       complete_result: bool = True, revision: str | None = None,
                       max_rows: int = 100_000) -> FrozenBillingDay:
    validate_billing_account(scope.vendor, scope.account_id)
    summaries, details, source_rows = [], [], {}
    with localcontext() as ctx:
        ctx.prec = 128
        total = positive = negative = Decimal()
        for raw in rows:
            if len(summaries) >= max_rows:
                raise ValueError("Public billing row limit exceeded")
            summary, detail = adapt_billing_row(scope, raw)
            identity = summary["source_row_hash"]
            if identity in source_rows:
                raise ValueError("Duplicate public billing source key")
            source_rows[identity] = canonical_json({"profile": PROFILE, "source": dict(raw)})
            summaries.append(summary)
            if detail:
                details.append(detail)
            total += summary["list_cost"]
            positive += max(summary['list_cost'], Decimal())
            negative += min(summary['list_cost'], Decimal())
        if max(abs(total), positive, abs(negative)) > MAX_AMOUNT:
            raise ValueError("Public billing gross aggregate requires existing control-column capacity review")
    # Stable under source result order changes, sensitive to every original field.
    digest = hashlib.sha256()
    digest.update(canonical_json([PROFILE, scope.vendor, scope.account_id,
                                 scope.usage_date, sorted(scope.billing_periods)]).encode())
    for identity in sorted(source_rows):
        digest.update(source_rows[identity].encode())
        digest.update(b"\n")
    return FrozenBillingDay(scope, tuple(summaries), tuple(details), digest.hexdigest(),
                            complete_result, revision, tuple(source_rows.values()))
