from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

from cost_insight.common.bigquery import build_billing_bigquery_client
from cost_insight.common.config import (
    DEFAULT_GCP_ACCOUNT_ID,
    AwsBillingSettings,
    GcpBillingSettings,
    get_settings,
)
from cost_insight.common.db import build_engine
from cost_insight.common.logging import configure_logging
from cost_insight.jobs.allocate_tencent_ci_cost import run_allocate_tencent_ci_cost
from cost_insight.jobs.aws_split_cost_shadow import (
    AWS_7266_ACCOUNT_ID,
    SHADOW_WINDOW_ID,
    run_aws_split_cost_shadow,
    snapshot_aws_split_cost_shadow_legacy,
)
from cost_insight.jobs.bootstrap_gcs_cache_last_seen import run_bootstrap_gcs_cache_last_seen
from cost_insight.jobs.cleanup_gcs_cache import run_cleanup_gcs_cache
from cost_insight.jobs.cost_sources import get_cost_source, list_active_cost_sources
from cost_insight.jobs.daily_attribution import drain_days
from cost_insight.jobs.materialize_resource_serving import run_materialize_resource_serving
from cost_insight.jobs.refresh_attribution_daily import (
    _TENCENT_CI_SOURCE,
    CostAttributionSource,
    run_refresh_cost_attribution_from_summary,
)
from cost_insight.jobs.sync_alibaba_billing_summary import (
    ALIBABA_ACCOUNT_DISPLAY_NAMES,
    run_sync_alibaba_billing_summary,
)
from cost_insight.jobs.sync_aws_billing_summary import (
    AWS_CUR_LEGACY_SCHEMA_VERSION,
    AWS_SPLIT_COST_SCHEMA_VERSION,
    AWS_TIDB_CLOUD_F04_SCHEMA_VERSION,
    AwsBillingSource,
    run_sync_aws_billing_summary,
)
from cost_insight.jobs.sync_aws_kubernetes_workload_allocations import (
    run_sync_aws_kubernetes_workload_allocations,
)
from cost_insight.jobs.sync_aws_parent_residual_allocations import (
    run_sync_aws_parent_residual_allocations,
)
from cost_insight.jobs.sync_aws_unmatched_resources import run_sync_aws_unmatched_resources
from cost_insight.jobs.sync_azure_billing_summary import (
    AZURE_SUBSCRIPTIONS,
    run_sync_azure_billing_summary,
)
from cost_insight.jobs.sync_gcp_billing_summary import run_sync_gcp_billing_summary
from cost_insight.jobs.sync_gcp_kubernetes_workload_allocations import (
    run_sync_gcp_kubernetes_workload_allocations,
)
from cost_insight.jobs.sync_gcp_unmatched_resources import run_sync_gcp_unmatched_resources
from cost_insight.jobs.sync_gcs_cache_ac_references import run_sync_gcs_cache_ac_references
from cost_insight.jobs.sync_gcs_cache_last_seen import (
    run_sync_gcs_cache_last_seen,
    run_tracked_sync_gcs_cache_last_seen,
)
from cost_insight.jobs.sync_tencent_billing_summary import (
    require_complete_tencent_raw_input,
    run_sync_tencent_billing_summary,
)
from cost_insight.jobs.sync_warehouse_billing_summary import (
    WarehouseAccountFailures,
    run_scheduled_azure,
    run_sync_warehouse_billing_summary,
)
from cost_insight.jobs.validate_aws_reconciliation import (
    resolve_reconciliation_source,
    run_aws_reconciliation,
)
from cost_insight.sources.pub_ci_qa_billing_export import PROFILE


class _ConnectionBoundEngine:
    """Expose one transaction through the Engine interface used by cutover jobs."""

    def __init__(self, connection) -> None:
        self._connection = connection

    @contextmanager
    def begin(self):
        yield self._connection

    @contextmanager
    def connect(self):
        yield self._connection


@contextmanager
def _atomic_cutover_engine(engine, *, dry_run: bool):
    if dry_run:
        yield engine
        return
    with engine.begin() as connection:
        yield _ConnectionBoundEngine(connection)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cost job runner")
    subparsers = parser.add_subparsers(dest="command", required=True)

    public = subparsers.add_parser(
        'sync-pub-ci-qa-billing', help='Explicit frozen account-day replacement and native publication',
    )
    public.add_argument('--manifest', required=True)
    public.add_argument('--vendor', choices=('gcp', 'aws', 'azure', 'alibaba'), required=True)
    public.add_argument('--account-id', required=True)
    public.add_argument('--usage-date', type=_parse_date, required=True)
    public.add_argument('--enable-pub-billing', action='store_true', default=False)

    public_daily = subparsers.add_parser(
        'sync-public-billing-daily', help='Publish missing approved account days through Shanghai T-3',
    )
    public_daily.add_argument('--vendor', choices=('gcp', 'aws', 'azure', 'alibaba'), required=True)
    public_daily.add_argument('--account-id', required=True)
    public_daily.add_argument('--enable-pub-billing', action='store_true', default=False)

    alibaba_daily = subparsers.add_parser(
        'sync-alibaba-public-daily', help='Compatibility alias for Alibaba Shanghai T-3 daily billing',
    )
    alibaba_daily.add_argument('--account-id', required=True)
    alibaba_daily.add_argument('--enable-pub-billing', action='store_true', default=False)

    recovery = subparsers.add_parser('recover-current-costs', help='Resume durable ordinary cost obligations, not a rolling date rebuild')
    recovery.add_argument('--vendor', choices=('aws', 'tencent'))
    recovery.add_argument('--account-id')
    recovery.add_argument('--limit', type=_parse_positive_int, default=100)

    current = subparsers.add_parser('resource-current',help='Explicit-scope fenced recovery of current refresh jobs')
    current.add_argument('--action',required=True,choices=('recover-writer','recover-input'))
    current.add_argument('--windows',type=Path,required=True,help='Fixed JSON list of canonical W; no implicit all-history scope')
    current.add_argument('--expected-run')
    current.add_argument('--expected-epoch', type=_parse_positive_int,
                         help='Exact writer epoch required to revoke an unresolved attempt')
    current.add_argument('--input-kind',choices=('S','A','D'))
    current.add_argument('--expected-token')

    warehouse = subparsers.add_parser(
        "sync-warehouse-billing-summary",
        help="Refresh the latest five warehouse usage days, attribution and native publication",
    )
    warehouse.add_argument("--vendor", choices=("aws", "azure"), required=True)
    warehouse.add_argument("--account-id", action="append", required=True,
                           help="Explicit active source; F04 must run separately from ordinary accounts")
    warehouse.add_argument("--start-date", type=_parse_date, default=None,
                           help="F04 repair only: inclusive start of a 1..5-day historical window")
    warehouse.add_argument("--end-date", type=_parse_date, default=None,
                           help="F04 repair only: inclusive end; requires --start-date")
    warehouse.add_argument("--dry-run", action="store_true")
    warehouse.add_argument("--recover-run-id", action="append", default=None, metavar="ACCOUNT=RUN_ID",
                           help="Ordinary AWS recovery only: require this exact failed checkpoint")
    retry = subparsers.add_parser(
        "retry-failed-warehouse-jobs", help="Create one delayed recovery for the latest ordinary AWS failure",
    )
    retry.add_argument("--image", required=True, help="Released image digest containing recovery-only support")

    subparsers.add_parser(
        "sync-gcp-daily", help="Import and publish each active GCP account independently",
    )

    sync_summary = subparsers.add_parser(
        "sync-gcp-billing-summary",
        help="Sync GCP billing export partitions into cost_bq_export_summary_daily",
    )
    sync_summary.add_argument("--export-partition-start", type=_parse_date, default=None)
    sync_summary.add_argument("--export-partition-end", type=_parse_date, default=None)
    sync_summary.add_argument("--earliest-usage-date", type=_parse_date, default=None)
    sync_summary.add_argument("--account-id", default=None)
    sync_summary.add_argument("--dry-run", action="store_true")
    sync_summary.add_argument("--limit", type=int, default=None)
    sync_summary.add_argument(
        "--replace-existing-partitions",
        action="store_true",
        help="Delete existing GCP summary rows for the requested export partition range before importing.",
    )
    sync_summary.add_argument("--replace-usage-start-date", type=_parse_date, default=None)
    sync_summary.add_argument("--replace-usage-end-date", type=_parse_date, default=None)

    sync_azure_summary = subparsers.add_parser(
        "sync-azure-billing-summary",
        help="Sync Azure billing export into cost_bq_export_summary_daily",
    )
    sync_azure_summary.add_argument("--export-partition-start", type=_parse_date, default=None)
    sync_azure_summary.add_argument("--export-partition-end", type=_parse_date, default=None)
    sync_azure_summary.add_argument("--earliest-usage-date", type=_parse_date, default=None)
    sync_azure_summary.add_argument(
        "--account-id",
        choices=tuple(account_id for account_id, _ in AZURE_SUBSCRIPTIONS),
        default=None,
    )
    sync_azure_summary.add_argument("--dry-run", action="store_true")
    sync_azure_summary.add_argument("--limit", type=int, default=None)
    sync_azure_summary.add_argument("--replace-existing-partitions", action="store_true")
    sync_azure_summary.add_argument("--replace-usage-start-date", type=_parse_date, default=None)
    sync_azure_summary.add_argument("--replace-usage-end-date", type=_parse_date, default=None)

    sync_alibaba_summary = subparsers.add_parser(
        "sync-alibaba-billing-summary",
        help="Sync Alibaba Cloud billing export into cost_bq_export_summary_daily",
    )
    sync_alibaba_summary.add_argument("--export-partition-start", type=_parse_date, default=None)
    sync_alibaba_summary.add_argument("--export-partition-end", type=_parse_date, default=None)
    sync_alibaba_summary.add_argument("--earliest-usage-date", type=_parse_date, default=None)
    sync_alibaba_summary.add_argument("--account-id", default=None)
    sync_alibaba_summary.add_argument("--dry-run", action="store_true")
    sync_alibaba_summary.add_argument("--limit", type=int, default=None)
    sync_alibaba_summary.add_argument("--replace-existing-partitions", action="store_true")
    sync_alibaba_summary.add_argument("--replace-usage-start-date", type=_parse_date, default=None)
    sync_alibaba_summary.add_argument("--replace-usage-end-date", type=_parse_date, default=None)

    sync_tencent_summary = subparsers.add_parser(
        "sync-tencent-billing-summary",
        help="Sync Tencent organization billing details into cost_bq_export_summary_daily",
    )
    sync_tencent_summary.add_argument("--bill-day-start", type=_parse_date, default=None)
    sync_tencent_summary.add_argument("--bill-day-end", type=_parse_date, default=None)
    sync_tencent_summary.add_argument("--dry-run", action="store_true")
    sync_tencent_summary.add_argument(
        "--daily-attribution", action="store_true",
        help="Publish pending Tencent CI usage days after the complete scheduled import",
    )

    allocate_tencent_ci = subparsers.add_parser(
        "allocate-tencent-ci-cost",
        help="Replace Tencent CI daily attribution with coarse build-weighted cost.",
    )
    allocate_tencent_ci.add_argument("--start-date", type=_parse_date, required=True)
    allocate_tencent_ci.add_argument("--end-date", type=_parse_date, required=True)
    allocate_tencent_ci.add_argument("--dry-run", action="store_true")

    sync_aws_summary = subparsers.add_parser(
        "sync-aws-billing-summary",
        help="Sync AWS billing export partitions into cost_bq_export_summary_daily",
    )
    sync_aws_summary.add_argument("--export-partition-start", type=_parse_date, default=None)
    sync_aws_summary.add_argument("--export-partition-end", type=_parse_date, default=None)
    sync_aws_summary.add_argument("--earliest-usage-date", type=_parse_date, default=None)
    sync_aws_summary.add_argument("--account-id", default=None)
    sync_aws_summary.add_argument(
        "--daily-attribution", action="store_true",
        help="Publish pending split-cost attribution after the full scheduled import",
    )
    sync_aws_summary.add_argument("--dry-run", action="store_true")
    sync_aws_summary.add_argument("--limit", type=int, default=None)
    sync_aws_summary.add_argument(
        "--replace-existing-partitions",
        action="store_true",
        help="Delete existing AWS summary rows for the requested export partition range before importing.",
    )
    sync_aws_summary.add_argument(
        "--replace-existing-dates",
        action="store_true",
        help="Replace only the requested AWS split-cost usage dates.",
    )
    sync_aws_summary.add_argument("--usage-start-date", type=_parse_date, default=None)
    sync_aws_summary.add_argument("--usage-end-date", type=_parse_date, default=None)

    sync_unmatched = subparsers.add_parser(
        "sync-gcp-unmatched-resources",
        help="Sync weekly GCP resource-level rows for unmatched resource investigation",
    )
    sync_unmatched.add_argument("--usage-start-date", type=_parse_date, required=True)
    sync_unmatched.add_argument("--usage-end-date", type=_parse_date, required=True)
    sync_unmatched.add_argument("--export-partition-start", type=_parse_date, default=None)
    sync_unmatched.add_argument("--export-partition-end", type=_parse_date, default=None)
    sync_unmatched.add_argument("--dry-run", action="store_true")
    sync_unmatched.add_argument("--limit", type=int, default=None)

    sync_gke_allocations = subparsers.add_parser(
        "sync-gcp-kubernetes-workload-allocations",
        help="Allocate native GKE residual cost using provider direct list-cost shares",
    )
    sync_gke_allocations.add_argument("--usage-start-date", type=_parse_date, required=True)
    sync_gke_allocations.add_argument("--usage-end-date", type=_parse_date, required=True)
    sync_gke_allocations.add_argument("--export-partition-start", type=_parse_date, default=None)
    sync_gke_allocations.add_argument("--export-partition-end", type=_parse_date, default=None)
    sync_gke_allocations.add_argument("--dry-run", action="store_true")

    sync_eks_allocations = subparsers.add_parser(
        "sync-aws-kubernetes-workload-allocations",
        help="Publish conservative EKS workload and unallocated cost facts from split-cost data",
    )
    sync_eks_allocations.add_argument("--usage-start-date", type=_parse_date, required=True)
    sync_eks_allocations.add_argument("--usage-end-date", type=_parse_date, required=True)
    sync_eks_allocations.add_argument("--dry-run", action="store_true")

    sync_aws_unmatched = subparsers.add_parser(
        "sync-aws-unmatched-resources",
        help="Sync weekly AWS resource-level rows for unmatched resource investigation",
    )
    sync_aws_unmatched.add_argument("--usage-start-date", type=_parse_date, required=True)
    sync_aws_unmatched.add_argument("--usage-end-date", type=_parse_date, required=True)
    sync_aws_unmatched.add_argument("--export-partition-start", type=_parse_date, default=None)
    sync_aws_unmatched.add_argument("--export-partition-end", type=_parse_date, default=None)
    sync_aws_unmatched.add_argument("--dry-run", action="store_true")
    sync_aws_unmatched.add_argument("--limit", type=int, default=None)
    sync_aws_unmatched.add_argument(
        "--replace-existing-dates",
        action="store_true",
        help="Replace only the requested AWS split-cost usage dates.",
    )

    snapshot_aws_shadow = subparsers.add_parser(
        "snapshot-aws-split-cost-shadow-legacy",
        help="Create the fixed legacy snapshot for the AWS 7266 split-cost shadow window.",
    )
    snapshot_aws_shadow.add_argument(
        "--window-id", choices=(SHADOW_WINDOW_ID,), default=SHADOW_WINDOW_ID
    )
    snapshot_aws_shadow.add_argument("--skip-unmatched-resources", action="store_true")
    snapshot_aws_shadow.add_argument("--dry-run", action="store_true")

    sync_aws_shadow = subparsers.add_parser(
        "sync-aws-split-cost-shadow",
        help="Write the fixed AWS 7266 split-cost validation window to allowlisted shadow tables.",
    )
    sync_aws_shadow.add_argument(
        "--window-id", choices=(SHADOW_WINDOW_ID,), default=SHADOW_WINDOW_ID
    )
    sync_aws_shadow.add_argument("--skip-unmatched-resources", action="store_true")
    sync_aws_shadow.add_argument("--dry-run", action="store_true")
    sync_aws_shadow.add_argument("--limit", type=int, default=None)

    cutover_aws_split = subparsers.add_parser(
        "cutover-aws-split-cost",
        help="Replace an approved AWS 7266 split-cost usage-date window and refresh attribution.",
    )
    cutover_aws_split.add_argument("--usage-start-date", type=_parse_date, required=True)
    cutover_aws_split.add_argument("--usage-end-date", type=_parse_date, required=True)
    cutover_aws_split.add_argument(
        "--skip-unmatched-resources",
        action="store_true",
        help="Do not sync resource-level unmatched rows for this cutover.",
    )
    cutover_aws_split.add_argument("--dry-run", action="store_true")

    refresh_summary_attr = subparsers.add_parser(
        "refresh-cost-attribution-from-summary",
        help="Rebuild cost_attribution_daily from cost_bq_export_summary_daily and roster tables",
    )
    refresh_summary_attr.add_argument("--start-date", type=_parse_date, required=True)
    refresh_summary_attr.add_argument("--end-date", type=_parse_date, required=True)
    refresh_summary_attr.add_argument("--vendor", default=None)
    refresh_summary_attr.add_argument("--account-id", default=None)
    refresh_summary_attr.add_argument("--dry-run", action="store_true")
    refresh_summary_attr.add_argument(
        "--split-by-day",
        action="store_true",
        help="Refresh one usage date at a time; recommended for larger ranges.",
    )

    validate_aws = subparsers.add_parser(
        "validate-aws-reconciliation",
        help="Read-only AWS CE, BigQuery, summary, and attribution reconciliation",
    )
    validate_aws.add_argument("--start-date", type=_parse_date, required=True)
    validate_aws.add_argument("--end-date", type=_parse_date, required=True)
    validate_aws.add_argument("--account-id", required=True)
    validate_aws.add_argument("--tenant", required=True)
    validate_aws.add_argument(
        "--aws-region",
        default="us-east-1",
        help="AWS region for Cost Explorer (default: us-east-1)",
    )
    validate_aws.add_argument(
        "--tenant-tag-key",
        default="tenant",
        help="AWS cost allocation tag key used by Cost Explorer (default: tenant)",
    )

    materialize_resources = subparsers.add_parser(
        "materialize-resource-serving",
        help="Build and publish the bounded daily resource drilldown projection",
    )
    materialize_resources.add_argument("--start-date", type=_parse_date, required=True)
    materialize_resources.add_argument("--end-date", type=_parse_date, required=True)
    materialize_resources.add_argument(
        "--basis",
        choices=("native",),
    )
    materialize_resources.add_argument("--processing-start-date", type=_parse_date)
    materialize_resources.add_argument("--processing-end-date", type=_parse_date)
    materialize_resources.add_argument("--materialization-version")
    materialize_resources.add_argument("--vendor")
    materialize_resources.add_argument("--account-id")
    materialize_resources.add_argument("--dry-run", action="store_true")
    materialize_resources.add_argument('--force', action='store_true', help='Explicit serving-only repair even when metadata certificate matches; requires exact vendor/account')

    sync_gcs_cache = subparsers.add_parser(
        "sync-gcs-cache-last-seen",
        help="Summarize one day of GCS Bazel cache access logs into BigQuery last-seen tables",
    )
    sync_gcs_cache.set_defaults(require_database=False)
    sync_gcs_cache.add_argument("--run-date", type=_parse_date, default=None)
    sync_gcs_cache.add_argument("--dry-run", action="store_true")

    bootstrap_gcs_cache = subparsers.add_parser(
        "bootstrap-gcs-cache-last-seen",
        help="Bootstrap GCS Bazel cache last-seen state from a historical BigQuery log window",
    )
    bootstrap_gcs_cache.set_defaults(require_database=False)
    bootstrap_gcs_cache.add_argument("--start-date", type=_parse_date, required=True)
    bootstrap_gcs_cache.add_argument("--end-date", type=_parse_date, default=None)
    bootstrap_gcs_cache.add_argument("--dry-run", action="store_true")

    sync_gcs_cache_ac_refs = subparsers.add_parser(
        "sync-gcs-cache-ac-references",
        help="Build and refresh the AC to CAS reference index for GCS Bazel cache cleanup",
    )
    sync_gcs_cache_ac_refs.set_defaults(require_database=False)
    sync_gcs_cache_ac_refs.add_argument(
        "--mode",
        choices=("bootstrap", "incremental"),
        required=True,
    )
    sync_gcs_cache_ac_refs.add_argument("--shard-start", type=_parse_non_negative_int, default=0)
    sync_gcs_cache_ac_refs.add_argument("--shard-end", type=_parse_non_negative_int, default=None)
    sync_gcs_cache_ac_refs.add_argument("--dry-run", action="store_true")
    sync_gcs_cache_ac_refs.add_argument(
        "--skip-ensure-tables",
        action="store_true",
        help="Skip AC reference table creation/state initialization for parallel shard workers",
    )

    cleanup_gcs_cache = subparsers.add_parser(
        "cleanup-gcs-cache",
        help="Run CAS-driven cascading cleanup from GCS cache last-seen summaries",
    )
    cleanup_gcs_cache.set_defaults(require_database=False)
    cleanup_gcs_cache.add_argument(
        "--mode",
        choices=("dry-run", "delete"),
        default="dry-run",
    )
    cleanup_gcs_cache.add_argument(
        "--execute-kind",
        choices=("all", "cas", "cas-from-index"),
        default="all",
    )
    cleanup_gcs_cache.add_argument("--ac-retention-days", type=_parse_positive_int, default=None)
    cleanup_gcs_cache.add_argument("--cas-retention-days", type=_parse_positive_int, default=None)
    cleanup_gcs_cache.add_argument("--safety-buffer-days", type=_parse_positive_int, default=None)
    cleanup_gcs_cache.add_argument(
        "--max-delete-objects",
        type=_parse_positive_int,
        default=None,
        help=(
            "Maximum delete target count. For --execute-kind cas-from-index, "
            "this caps CAS candidates; referenced cold ACs are expanded and "
            "deleted first."
        ),
    )
    cleanup_gcs_cache.add_argument(
        "--max-delete-cas-objects",
        type=_parse_positive_int,
        default=None,
        help=(
            "CAS candidate cap used by --execute-kind cas-from-index when "
            "--max-delete-objects is not set."
        ),
    )
    cleanup_gcs_cache.add_argument(
        "--max-delete-ac-objects",
        type=_parse_positive_int,
        default=None,
        help="AC candidate cap for CAS reverse-lookup cleanup.",
    )
    cleanup_gcs_cache.add_argument("--sample-limit", type=_parse_positive_int, default=None)

    utilization_probe = subparsers.add_parser("utilization-probe", help="Read-only Tencent capability sample; no database")
    utilization_probe.add_argument("--profile", required=True)
    utilization_probe.add_argument("--bill-day", type=_parse_date, default=None,
                                   help="Beijing BillDay to scan, not the usage date")
    utilization_probe.set_defaults(require_database=False)

    ec2_plan = subparsers.add_parser("plan-aws-ec2-utilization", help="Plan one billed EC2 machine task per instance")
    ec2_plan.add_argument("--usage-day", required=True, type=_parse_date)
    ec2_plan.add_argument("--dry-run", action="store_true", help="Count CUR candidates without connecting to TiDB")

    azure_daily = subparsers.add_parser("azure-utilization-daily", help="Azure Dev UTC T-3 whole-day publication or drain")
    azure_daily.add_argument("--phase", choices=("publish", "drain"), required=True)
    azure_daily.add_argument("--profile", required=True)

    azure_plan = subparsers.add_parser("plan-azure-utilization", help="Publish one Azure machine-day message per billed candidate")
    azure_plan.add_argument("--usage-day", required=True, type=_parse_date, help="Explicit UTC billing and metric day")
    azure_plan.add_argument("--profile", required=True)
    azure_plan.add_argument("--dry-run", action="store_true")
    azure_plan.add_argument("--recompute", action="store_true", help="Explicitly replace existing measured daily values")
    azure_plan.add_argument("--require-source-dates", action="store_true", help="Require observed billing rows on every selected source date")
    azure_plan.set_defaults(require_database=False)

    azure_worker = subparsers.add_parser("azure-utilization-worker", help="Consume complete Azure machine-day messages; no task table")
    azure_worker.add_argument("--profile", required=True)
    azure_worker.add_argument("--limit", type=_parse_positive_int, default=100)

    utilization_configure = subparsers.add_parser("utilization-configure", help="Explicit opt-in V3 source registry")
    utilization_configure.add_argument("--profile", required=True)
    utilization_configure.add_argument("--start-date", type=_parse_date, required=True)
    utilization_configure.add_argument("--enable", action="store_true")
    utilization_configure.add_argument("--confirm-source-horizons", action="store_true")
    utilization_configure.add_argument("--dry-run", action="store_true")
    utilization_maintain = subparsers.add_parser("utilization-maintain", help="Bounded active-work cleanup and admission checks")
    utilization_maintain.add_argument("--dry-run", action="store_true")
    utilization_maintain.add_argument("--account-id", choices=[AWS_7266_ACCOUNT_ID],
                                     help="Maintain EC2 machine-day checkpoints instead of Tencent")
    for command in ("sync-tencent-utilization", "utilization-dispatch", "utilization-worker"):
        utilization = subparsers.add_parser(command)
        utilization.add_argument("--dry-run", action="store_true")
        if command == "sync-tencent-utilization":
            utilization.add_argument("--profile", required=True)
            utilization.add_argument("--bill-day", dest="bill_days", type=_parse_date, action="append",
                                     help="Additional BillDay for late fees; requires --usage-day. The usage day and "
                                          "its adjacent BillDays are always scanned (eight partitions total max).")
            utilization.add_argument("--usage-day", type=_parse_date,
                                     help="Import one completed Beijing usage day (default: D-3 and D-4)")
        else:
            scope = utilization.add_mutually_exclusive_group(required=True)
            scope.add_argument("--profile", help="Tencent profile (also required for the shared Kafka consumer)")
            scope.add_argument("--account-id", choices=[AWS_7266_ACCOUNT_ID],
                               help="AWS dispatch or date-scoped backfill")
            utilization.add_argument("--limit", type=_parse_positive_int, default=100)
            if command == "utilization-worker":
                utilization.add_argument("--machine-usage-day", type=_parse_date, action="append",
                                         help="Drain previously planned machine tasks directly, without Kafka "
                                              "(repeatable; 1..5 completed Beijing usage days)")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "limit", None) is not None and (
        getattr(args, "replace_existing_dates", False)
        or getattr(args, "replace_existing_partitions", False)
    ):
        raise ValueError("--limit cannot be used with destructive replacement")
    if args.command == "azure-utilization-daily":
        from cost_insight.jobs.azure_daily import require_runtime, run_daily
        from cost_insight.jobs.retry_failed_warehouse_jobs import KubernetesAPI
        from cost_insight.utilization.azure import load_profile

        try:
            require_runtime()
            settings = get_settings(require_database=True)
            # Kafka/SQL DEBUG logs can include credentials or raw ARM identities.
            configure_logging("WARNING")
            logging.getLogger().setLevel(logging.WARNING)
            profile = load_profile(args.profile)
            client = KubernetesAPI()
            with ExitStack() as resources:
                engine = build_engine(settings)
                resources.callback(engine.dispose)
                result = run_daily(engine, phase=args.phase, profile=profile, client=client)
            print(json.dumps({"event": "azure_daily_complete", **result}, sort_keys=True))
            return 0
        except Exception as exc:  # noqa: BLE001 -- no credentials, ARM IDs or SDK/SQL payloads.
            print(json.dumps({"event": "azure_daily_stopped", "phase": args.phase,
                              "error_type": type(exc).__name__}, sort_keys=True))
            return 1
    if args.command == 'sync-pub-ci-qa-billing':
        from cost_insight.sources.pub_ci_qa_billing_export import validate_billing_account

        if not args.enable_pub_billing:
            raise ValueError('Public billing requires explicit opt-in --enable-pub-billing')
        validate_billing_account(args.vendor, args.account_id)
    if args.command in ('sync-alibaba-public-daily', 'sync-public-billing-daily'):
        from functools import partial

        from cost_insight.jobs.sync_alibaba_public_daily import run_sync_alibaba_public_daily
        from cost_insight.jobs.sync_public_billing_daily import (
            run_sync_public_billing_daily,
            validate_daily_account,
        )
        from cost_insight.sources.pub_ci_qa_billing_export import LOCATION

        legacy_alias = args.command == 'sync-alibaba-public-daily'
        vendor = 'alibaba' if legacy_alias else args.vendor
        if not args.enable_pub_billing:
            raise ValueError('Public billing requires explicit opt-in --enable-pub-billing')
        validate_daily_account(vendor, args.account_id)
        try:
            settings = get_settings(require_database=True)
            configure_logging(settings.log_level)
            if (settings.billing_bigquery.project != 'warehouse-f80fbbe8e8'
                    or settings.billing_bigquery.location != LOCATION):
                raise ValueError('Public daily requires warehouse-f80fbbe8e8 and us-west1')
            with ExitStack() as resources:
                engine = build_engine(settings)
                resources.callback(engine.dispose)
                kwargs = {'account_id': args.account_id, 'enabled': True,
                          'client_factory': partial(build_billing_bigquery_client, settings.billing_bigquery)}
                if legacy_alias:
                    result = run_sync_alibaba_public_daily(engine, **kwargs)
                else:
                    result = run_sync_public_billing_daily(engine, vendor=vendor,
                        tcms_allocation_table=(settings.tcms_allocation.allocation_table
                                               if vendor in ('aws', 'azure') else None), **kwargs)
            print(json.dumps(result, sort_keys=True))
            return 0
        except Exception as exc:  # noqa: BLE001 -- SDK/SQL details can contain billing or credentials.
            print(json.dumps({'error': 'Public billing daily failed', 'error_type': type(exc).__name__},
                             sort_keys=True))
            return 1
    require_database = getattr(args, "require_database", True)
    if args.command == "sync-gcs-cache-last-seen" and not args.dry_run:
        require_database = True
    if args.command == "plan-aws-ec2-utilization":
        require_database = not args.dry_run
    if args.command == "utilization-worker" and args.account_id and not args.machine_usage_day:
        raise ValueError("--account-id requires --machine-usage-day; shared Kafka workers need --profile")
    if args.command == "sync-tencent-utilization":
        from cost_insight.utilization import policy, runner
        from cost_insight.utilization.tencent import load_profile

        stage = "settings"
        try:
            settings = get_settings(require_database=require_database)
            configure_logging(settings.log_level)
            stage = "engine"
            engine = build_engine(settings)
            try:
                stage = "profile"
                profile = load_profile(args.profile)
                stage = "day"
                result = runner.sync_machine_daily(
                    engine, profile, dry_run=args.dry_run, bill_days=args.bill_days,
                    usage_day=args.usage_day,
                )
            finally:
                engine.dispose()
            if args.usage_day is not None:
                result = {"days": [result], "dry_run": args.dry_run}
        except Exception as exc:  # noqa: BLE001 -- do not leak SDK/DB details to job output.
            error = {"error": policy.machine_day_error_message(exc)}
            if stage != "day":
                error["stage"] = stage
            result = {"days": [], "dry_run": args.dry_run}
            if args.usage_day is None:
                result.update(error)
            else:
                result["days"].append({"usage_date": str(args.usage_day), **error})
        print(json.dumps(result, indent=2, sort_keys=True))
        return 2 if "error" in result or any("error" in day for day in result["days"]) else 0

    settings = get_settings(require_database=require_database)
    configure_logging(settings.log_level)

    if args.command == 'sync-pub-ci-qa-billing':
        from cost_insight.jobs.sync_pub_ci_qa_billing import sync_frozen_manifest
        engine = build_engine(settings)
        try:
            result = sync_frozen_manifest(engine, args.manifest, enabled=args.enable_pub_billing,
                expected_identity=(args.vendor, args.account_id, args.usage_date.isoformat()))
        finally:
            engine.dispose()
        print(json.dumps({k: result[k] for k in ('profile', 'binding_digest', 'stage')}, sort_keys=True))
        return 0 if result['stage'] == 'complete' else 2

    if args.command == "plan-aws-ec2-utilization":
        from cost_insight.utilization import aws, store

        stage = "billing discovery"
        try:
            snapshot = aws.fetch_inventory(args.usage_day)
            summary = {"usage_date": str(args.usage_day), "account_id": aws.ACCOUNT_ID,
                       "candidates": len(snapshot["instances"]), "dry_run": args.dry_run}
            if not args.dry_run:
                stage = "task planning"
                engine = build_engine(settings)
                try:
                    summary.update(store.plan_ec2_day(engine, args.usage_day, snapshot))
                finally:
                    engine.dispose()
        except Exception as exc:  # SDK and DB exceptions may include private instance IDs.
            logging.error("EC2 %s failed for %s (%s)", stage, args.usage_day, type(exc).__name__)
            return 1
        print(json.dumps(summary, default=str))
        return 0

    if args.command in {"plan-azure-utilization", "azure-utilization-worker"}:
        from cost_insight.utilization import azure, azure_queue, transport

        try:
            profile = azure.validate_profile(azure.load_profile(args.profile), enabled=True)
            with ExitStack() as resources:
                if args.command == "plan-azure-utilization":
                    snapshot = azure.fetch_inventory(args.usage_day, profile,
                                                     require_source_dates=args.require_source_dates)
                    result = {"account_id": azure.ACCOUNT_ID, "usage_date": str(args.usage_day),
                              "candidates": len(snapshot["instances"]), "dry_run": args.dry_run, "sent": 0,
                              "skipped_parent_ids": snapshot.get("skipped_parent_ids", 0),
                              "skipped_parent_rows": snapshot.get("skipped_parent_rows", 0)}
                    if not args.dry_run:
                        azure_queue.require_kafka_scope()
                        producer = transport.Producer()
                        resources.callback(producer.close)
                        result["sent"] = azure_queue.publish_day(snapshot, producer, recompute=args.recompute)
                else:
                    azure_queue.require_kafka_scope()
                    engine = build_engine(settings)
                    resources.callback(engine.dispose)
                    producer = transport.Producer()
                    resources.callback(producer.close)
                    consumer = transport.consumer()
                    resources.callback(consumer.close)
                    reader = azure.AzureReader(profile)
                    resources.callback(reader.close)
                    result = azure_queue.consume(engine, reader, consumer, producer, limit=args.limit,
                                                 replay_days=profile["replay_days"])
            print(json.dumps(result, sort_keys=True))
            return 2 if result.get("failed") or result.get("invalid") else 0
        except Exception as exc:  # noqa: BLE001 -- SDK/SQL exceptions may contain credentials or payloads.
            logging.getLogger(__name__).error("Azure utilization failed (%s)", type(exc).__name__)
            return 1

    if args.command == "utilization-probe":
        from cost_insight.utilization.tencent import load_profile, probe

        print(json.dumps(probe(load_profile(args.profile, probe=True), bill_day=args.bill_day), indent=2, sort_keys=True))
        return 0

    if args.command in {"utilization-configure", "utilization-maintain", "utilization-dispatch", "utilization-worker"}:
        from cost_insight.utilization import runner, store
        from cost_insight.utilization.tencent import load_profile

        engine = build_engine(settings)
        try:
            if args.command == "utilization-maintain":
                maintain = store.maintain_ec2 if args.account_id else store.maintain
                result = maintain(engine, dry_run=args.dry_run)
            else:
                profile = load_profile(args.profile) if args.profile else None
                scope = {"account_id": args.account_id} if getattr(args, "account_id", None) else {}
                if args.command == "utilization-configure":
                    if args.enable and not args.confirm_source_horizons:
                        raise ValueError("--enable requires --confirm-source-horizons and recorded canary evidence")
                    result = store.configure(engine, profile, start_date=args.start_date,
                                             enabled=args.enable, dry_run=args.dry_run)
                elif args.command == "utilization-worker" and args.machine_usage_day:
                    result = runner.collect_machine_backfill(engine, profile, args.machine_usage_day,
                                                             limit=args.limit, dry_run=args.dry_run, **scope)
                elif args.dry_run:
                    result = {"dry_run": True, **(scope or {"state": store.load_state(engine)})}
                else:
                    from cost_insight.utilization import transport
                    if args.command == "utilization-dispatch":
                        client = transport.Producer()
                        try:
                            result = runner.dispatch(engine, profile, client, limit=args.limit, **scope)
                        finally:
                            client.close()
                    else:
                        client = transport.consumer()
                        try:
                            result = runner.consume(engine, profile, client, max_messages=args.limit)
                        finally:
                            client.close()
            print(json.dumps(result, indent=2, sort_keys=True, default=str))
            return 2 if (result.get("retry") or result.get("fenced") or result.get("outstanding_tasks")) else 0
        finally:
            engine.dispose()

    if args.command == "retry-failed-warehouse-jobs":
        from cost_insight.jobs.retry_failed_warehouse_jobs import (
            KubernetesAPI,
            run_retry_failed_warehouse_jobs,
        )

        engine = build_engine(settings)
        try:
            result = run_retry_failed_warehouse_jobs(engine, api=KubernetesAPI(), image=args.image)
            print(json.dumps(result, default=str, sort_keys=True))
            return 0
        finally:
            engine.dispose()

    if args.command == "sync-warehouse-billing-summary":
        recover_runs = None
        if args.recover_run_id is not None:
            pairs = [value.partition("=") for value in args.recover_run_id]
            if (any(not account or not separator or not run_id.strip() or run_id != run_id.strip()
                    for account, separator, run_id in pairs)
                    or len({account for account, _, _ in pairs}) != len(pairs)
                    or {account for account, _, _ in pairs} != set(args.account_id)
                    or args.vendor != "aws" or args.dry_run or args.start_date is not None
                    or args.end_date is not None):
                raise ValueError("--recover-run-id requires one ACCOUNT=RUN_ID for each ordinary AWS account")
            recover_runs = {account: run_id for account, _, run_id in pairs}
        if (args.start_date is None) != (args.end_date is None):
            raise ValueError("--start-date and --end-date must be set together")
        if args.start_date is not None and not 0 <= (args.end_date - args.start_date).days <= 4:
            raise ValueError("Warehouse repair requires 1..5 inclusive days")
        if not settings.billing_bigquery.project or not settings.billing_bigquery.location:
            raise ValueError("Warehouse sync requires explicit billing BigQuery project and location")
        engine = build_engine(settings)
        try:
            kwargs = {"client": build_billing_bigquery_client(settings.billing_bigquery),
                          "account_ids": args.account_id, "project": settings.billing_bigquery.project,
                          "tcms_allocation_table": settings.tcms_allocation.allocation_table}
            if args.vendor == "azure" and not args.dry_run and args.start_date is None:
                summary = run_scheduled_azure(engine, **kwargs)
            else:
                summary = run_sync_warehouse_billing_summary(
                    engine, **kwargs, vendor=args.vendor, dry_run=args.dry_run,
                    start_date=args.start_date, end_date=args.end_date,
                    **({"recover_run_ids": recover_runs} if recover_runs is not None else {}),
                )
            print(json.dumps(summary, default=str, indent=2, sort_keys=True))
            return int(summary.get("freshness", "").startswith("pending_"))
        except WarehouseAccountFailures as exc:
            print(json.dumps(exc.summary, default=str, indent=2, sort_keys=True))
            return 1
        finally:
            engine.dispose()

    if args.command == "sync-gcp-daily":
        engine = build_engine(settings)
        try:
            failed = []
            projects = _resolve_gcp_sources(engine, settings=settings.gcp_billing)
            for project in sorted(projects, key=lambda p: p.account_id == DEFAULT_GCP_ACCOUNT_ID):
                try:
                    run_sync_gcp_billing_summary(engine, settings=project, queue_attribution=True)
                    source = CostAttributionSource("gcp", project.account_id)

                    def refresh(day, project=project, source=source):
                        run_sync_gcp_kubernetes_workload_allocations(
                            engine, settings=project, usage_start_date=day, usage_end_date=day,
                            verify_empty=True,
                        )
                        run_refresh_cost_attribution_from_summary(
                            engine, source=source, start_date=day, end_date=day,
                            tcms_allocation_table=settings.tcms_allocation.allocation_table,
                        )

                    if drain_days(engine, "gcp", project.account_id, refresh, yield_on_failure=True):
                        failed.append(project.account_id)
                except Exception:
                    logging.getLogger(__name__).exception("GCP daily failed for %s", project.account_id)
                    failed.append(project.account_id)
            print(json.dumps({"failed_accounts": failed}))
            return int(bool(failed))
        finally:
            engine.dispose()

    if args.command == "sync-gcp-billing-summary":
        if args.replace_existing_partitions and (
            args.export_partition_start is None or args.export_partition_end is None
        ):
            raise ValueError(
                "--replace-existing-partitions requires --export-partition-start and --export-partition-end"
            )
        if (args.replace_usage_start_date is None) != (args.replace_usage_end_date is None):
            raise ValueError(
                "--replace-usage-start-date and --replace-usage-end-date must be set together"
            )
        if args.replace_usage_start_date and not args.replace_existing_partitions:
            raise ValueError("scoped usage-date replacement requires --replace-existing-partitions")
        if args.replace_usage_start_date and not args.account_id:
            raise ValueError("scoped usage-date replacement requires --account-id")
        engine = build_engine(settings)
        try:
            summaries = []
            for gcp_settings in _resolve_gcp_sources(
                engine,
                settings=settings.gcp_billing,
                account_id=args.account_id,
            ):
                summaries.append(
                    run_sync_gcp_billing_summary(
                        engine,
                        settings=gcp_settings,
                        export_partition_start=args.export_partition_start,
                        export_partition_end=args.export_partition_end,
                        earliest_usage_date=args.earliest_usage_date,
                        dry_run=args.dry_run,
                        limit=args.limit,
                        replace_existing_partitions=args.replace_existing_partitions,
                        replacement_usage_start_date=args.replace_usage_start_date,
                        replacement_usage_end_date=args.replace_usage_end_date,
                    )
                )
            print(json.dumps(_summaries_to_json(summaries), indent=2, sort_keys=True))
            return 0
        finally:
            engine.dispose()

    if args.command == "sync-azure-billing-summary":
        if args.replace_existing_partitions and (
            args.export_partition_start is None or args.export_partition_end is None
        ):
            raise ValueError(
                "--replace-existing-partitions requires --export-partition-start and --export-partition-end"
            )
        if (args.replace_usage_start_date is None) != (args.replace_usage_end_date is None):
            raise ValueError(
                "--replace-usage-start-date and --replace-usage-end-date must be set together"
            )
        if args.replace_usage_start_date and not args.replace_existing_partitions:
            raise ValueError("scoped usage-date replacement requires --replace-existing-partitions")
        if args.replace_usage_start_date and not args.account_id:
            raise ValueError("scoped usage-date replacement requires --account-id")
        if (
            args.replace_usage_start_date
            and args.export_partition_start != args.export_partition_end
        ):
            raise ValueError("scoped usage-date replacement requires one export partition")
        if args.export_partition_start and args.export_partition_end:
            if args.export_partition_start > args.export_partition_end:
                raise ValueError("export partition start date must be before or equal to end date")
            if (args.export_partition_end - args.export_partition_start).days + 1 > 5:
                raise ValueError("Azure sync supports a maximum five-day export window")
        engine = build_engine(settings)
        try:
            selected = [
                item
                for item in AZURE_SUBSCRIPTIONS
                if args.account_id is None or item[0] == args.account_id
            ]
            summaries = []
            for account_id, display_name in selected:
                summaries.append(
                    run_sync_azure_billing_summary(
                        engine,
                        settings=settings.azure_billing,
                        account_id=account_id,
                        display_name=display_name,
                        export_partition_start=args.export_partition_start,
                        export_partition_end=args.export_partition_end,
                        earliest_usage_date=args.earliest_usage_date,
                        dry_run=args.dry_run,
                        limit=args.limit,
                        replace_existing_partitions=args.replace_existing_partitions,
                    )
                )
            print(json.dumps(_summaries_to_json(summaries), indent=2, sort_keys=True))
            return 0
        finally:
            engine.dispose()

    if args.command == "sync-alibaba-billing-summary":
        if args.replace_existing_partitions and (
            args.export_partition_start is None or args.export_partition_end is None
        ):
            raise ValueError(
                "--replace-existing-partitions requires --export-partition-start and --export-partition-end"
            )
        if (args.replace_usage_start_date is None) != (args.replace_usage_end_date is None):
            raise ValueError(
                "--replace-usage-start-date and --replace-usage-end-date must be set together"
            )
        if args.replace_usage_start_date and not args.replace_existing_partitions:
            raise ValueError("scoped usage-date replacement requires --replace-existing-partitions")
        account_id = args.account_id or settings.alibaba_billing.account_id
        engine = build_engine(settings)
        try:
            summary = run_sync_alibaba_billing_summary(
                engine,
                settings=settings.alibaba_billing,
                account_id=account_id,
                display_name=ALIBABA_ACCOUNT_DISPLAY_NAMES.get(account_id, account_id),
                export_partition_start=args.export_partition_start,
                export_partition_end=args.export_partition_end,
                earliest_usage_date=args.earliest_usage_date,
                dry_run=args.dry_run,
                limit=args.limit,
                replace_existing_partitions=args.replace_existing_partitions,
                replacement_usage_start_date=args.replace_usage_start_date,
                replacement_usage_end_date=args.replace_usage_end_date,
            )
            print(json.dumps(_summary_to_json(summary), indent=2, sort_keys=True))
            return 0
        finally:
            engine.dispose()

    if args.command == "sync-tencent-billing-summary":
        if args.daily_attribution and (
            args.dry_run or args.bill_day_start is not None or args.bill_day_end is not None
        ):
            raise ValueError("--daily-attribution requires a complete scheduled Tencent import")
        if args.daily_attribution and settings.tencent_billing.account_id != _TENCENT_CI_SOURCE[1]:
            raise ValueError("--daily-attribution requires the configured Tencent CI account")
        if (args.bill_day_start is None) != (args.bill_day_end is None):
            raise ValueError("--bill-day-start and --bill-day-end must be set together")
        if args.dry_run and args.bill_day_start is None:
            raise ValueError("--dry-run requires --bill-day-start and --bill-day-end")
        engine = build_engine(settings)
        try:
            from cost_insight.jobs import resource_current
            if args.daily_attribution and resource_current.enabled():
                return _run_current_daily(engine, settings=settings, vendor='tencent', account=settings.tencent_billing.account_id)
            try:
                summary = run_sync_tencent_billing_summary(
                    engine,
                    settings=settings.tencent_billing,
                    bill_day_start=args.bill_day_start,
                    bill_day_end=args.bill_day_end,
                    dry_run=args.dry_run,
                    **({"queue_attribution": True} if args.daily_attribution else {}),
                )
            except Exception:
                if args.daily_attribution:
                    try:
                        _drain_tencent_attribution(engine, settings.tencent_billing.account_id)
                    except Exception as exc:  # noqa: BLE001 - preserve the original importer error
                        logging.getLogger(__name__).error(
                            "Tencent pending recovery deferred (%s)", type(exc).__name__,
                        )
                raise
            failed = (
                _drain_tencent_attribution(engine, settings.tencent_billing.account_id)
                if args.daily_attribution else []
            )
            result = _summary_to_json(summary)
            if args.daily_attribution:
                result["failed_usage_dates"] = [day.isoformat() for day in failed]
            print(json.dumps(result, indent=2, sort_keys=True))
            return int(bool(failed))
        finally:
            engine.dispose()

    if args.command == "allocate-tencent-ci-cost":
        engine = build_engine(settings)
        try:
            summary = run_allocate_tencent_ci_cost(
                engine,
                start_date=args.start_date,
                end_date=args.end_date,
                dry_run=args.dry_run,
            )
            print(json.dumps(_summary_to_json(summary), indent=2, sort_keys=True))
            return 0
        finally:
            engine.dispose()

    if args.command == "sync-aws-billing-summary":
        if args.daily_attribution and (not args.account_id or args.dry_run or args.limit is not None
                or args.replace_existing_partitions or args.replace_existing_dates or args.earliest_usage_date
                or args.export_partition_start or args.export_partition_end or args.usage_start_date or args.usage_end_date):
            raise ValueError("--daily-attribution requires one full scheduled --account-id import")
        if (args.usage_start_date is None) != (args.usage_end_date is None):
            raise ValueError("--usage-start-date and --usage-end-date must be set together")
        if args.usage_start_date and args.usage_end_date:
            if args.usage_start_date > args.usage_end_date:
                raise ValueError("usage start date must be before or equal to usage end date")
            if (args.usage_end_date - args.usage_start_date).days + 1 > 5:
                raise ValueError("AWS sync supports a maximum five-day usage window")
        if args.replace_existing_partitions and (
            args.export_partition_start is None or args.export_partition_end is None
        ):
            raise ValueError(
                "--replace-existing-partitions requires --export-partition-start and --export-partition-end"
            )
        if args.replace_existing_dates and (
            args.usage_start_date is None or args.usage_end_date is None
        ):
            raise ValueError(
                "--replace-existing-dates requires --usage-start-date and --usage-end-date"
            )
        engine = build_engine(settings)
        try:
            summaries = []
            sources = _resolve_aws_sources(
                engine,
                settings=settings.aws_billing,
                account_id=args.account_id,
            )
            if args.daily_attribution and (len(sources) != 1 or sources[0].schema_version != AWS_SPLIT_COST_SCHEMA_VERSION):
                raise ValueError("--daily-attribution requires an active AWS split-cost account")
            from cost_insight.jobs import resource_current
            if args.daily_attribution and resource_current.enabled():
                return _run_current_daily(engine, settings=settings, vendor='aws', account=sources[0].account_id, source=sources[0])
            daily_failed = False
            if args.replace_existing_dates and any(
                source.schema_version != AWS_SPLIT_COST_SCHEMA_VERSION for source in sources
            ):
                raise ValueError(
                    "--replace-existing-dates only supports split-cost source profiles; "
                    "use cutover-aws-split-cost for the approved 946646677266 cutover"
                )
            for source in sources:
                summary = run_sync_aws_billing_summary(
                    engine,
                    settings=settings.aws_billing,
                    account_id=source.account_id,
                    export_partition_start=args.export_partition_start,
                    export_partition_end=args.export_partition_end,
                    earliest_usage_date=args.earliest_usage_date,
                    dry_run=args.dry_run,
                    limit=args.limit,
                    replace_existing_partitions=args.replace_existing_partitions,
                    replace_existing_usage_dates=args.replace_existing_dates,
                    usage_start_date=args.usage_start_date,
                    usage_end_date=args.usage_end_date,
                    source=source,
                    queue_attribution=args.daily_attribution,
                )
                summaries.append(summary)
                split_usage_dates = tuple(
                    usage_date
                    for usage_date in summary.touched_usage_dates
                    if source.available_from is None or usage_date >= source.available_from
                )
                if source.schema_version == AWS_SPLIT_COST_SCHEMA_VERSION and split_usage_dates:
                    summaries.append(
                        run_sync_aws_parent_residual_allocations(
                            engine,
                            source=source,
                            usage_start_date=min(split_usage_dates),
                            usage_end_date=max(split_usage_dates),
                            export_partition_start=summary.export_partition_start,
                            export_partition_end=summary.export_partition_end,
                            page_size=settings.aws_billing.page_size,
                            dry_run=args.dry_run,
                            validate_guardrail=False,
                        )
                    )
                    summaries.append(
                        run_sync_aws_kubernetes_workload_allocations(
                            engine,
                            source=source,
                            usage_start_date=min(split_usage_dates),
                            usage_end_date=max(split_usage_dates),
                            dry_run=args.dry_run,
                            batch_size=settings.aws_billing.page_size,
                        )
                    )
                    # Keep split resource identities in step with the complete
                    # daily summary refresh, rather than the lagged weekly job.
                    if args.limit is None and not args.replace_existing_partitions:
                        try:
                            summaries.append(
                                run_sync_aws_unmatched_resources(
                                    engine,
                                    settings=settings.aws_billing,
                                    account_id=source.account_id,
                                    usage_start_date=min(split_usage_dates),
                                    usage_end_date=max(split_usage_dates),
                                    export_partition_start=summary.export_partition_start,
                                    export_partition_end=summary.export_partition_end,
                                    dry_run=args.dry_run,
                                    replace_existing_usage_dates=True,
                                    split_replacement_by_day=not args.replace_existing_dates,
                                    validate_guardrail=False,
                                    source=source,
                                )
                            )
                        except Exception:
                            daily_failed = True
                            # The summary is committed. Keep the shell's subsequent
                            # attribution refresh from being gated on resource details.
                            logging.getLogger(__name__).exception(
                                "AWS resource detail refresh failed for %s (%s..%s); "
                                "summary import succeeded and attribution refresh can continue",
                                source.account_id,
                                min(split_usage_dates),
                                max(split_usage_dates),
                            )
                if args.daily_attribution:
                    attr_source = CostAttributionSource("aws", source.account_id, source.schema_version)

                    def refresh(day, attr_source=attr_source, available_from=source.available_from):
                        if available_from is not None and day < available_from:
                            raise ValueError("Pending day predates the active AWS split source")
                        run_refresh_cost_attribution_from_summary(
                            engine, source=attr_source, start_date=day, end_date=day,
                            tcms_allocation_table=settings.tcms_allocation.allocation_table,
                        )

                    failed_days = drain_days(engine, "aws", source.account_id, refresh)
                    daily_failed |= bool(failed_days)
            print(json.dumps(_summaries_to_json(summaries), indent=2, sort_keys=True))
            return int(args.daily_attribution and daily_failed)
        finally:
            engine.dispose()

    if args.command == "sync-gcp-unmatched-resources":
        engine = build_engine(settings)
        try:
            summaries = []
            # The high-cardinality CI account must not starve smaller projects
            # when the shared weekly Job reaches its deadline.
            sources = sorted(
                _resolve_gcp_sources(engine, settings=settings.gcp_billing),
                key=lambda source: source.account_id == DEFAULT_GCP_ACCOUNT_ID,
            )
            for gcp_settings in sources:
                summaries.append(
                    run_sync_gcp_unmatched_resources(
                        engine,
                        settings=gcp_settings,
                        usage_start_date=args.usage_start_date,
                        usage_end_date=args.usage_end_date,
                        export_partition_start=args.export_partition_start,
                        export_partition_end=args.export_partition_end,
                        dry_run=args.dry_run,
                        limit=args.limit,
                    )
                )
            print(json.dumps(_summaries_to_json(summaries), indent=2, sort_keys=True))
            return 0
        finally:
            engine.dispose()

    if args.command == "sync-gcp-kubernetes-workload-allocations":
        engine = build_engine(settings)
        try:
            summaries = []
            for gcp_settings in _resolve_gcp_sources(engine, settings=settings.gcp_billing):
                summaries.append(
                    run_sync_gcp_kubernetes_workload_allocations(
                        engine,
                        settings=gcp_settings,
                        usage_start_date=args.usage_start_date,
                        usage_end_date=args.usage_end_date,
                        export_partition_start=args.export_partition_start,
                        export_partition_end=args.export_partition_end,
                        dry_run=args.dry_run,
                    )
                )
            print(json.dumps(_summaries_to_json(summaries), indent=2, sort_keys=True))
            return 0
        finally:
            engine.dispose()

    if args.command == "sync-aws-kubernetes-workload-allocations":
        engine = build_engine(settings)
        try:
            summaries = []
            for source in _resolve_aws_sources(engine, settings=settings.aws_billing):
                if source.schema_version != AWS_SPLIT_COST_SCHEMA_VERSION:
                    continue
                summaries.append(
                    run_sync_aws_kubernetes_workload_allocations(
                        engine,
                        source=source,
                        usage_start_date=args.usage_start_date,
                        usage_end_date=args.usage_end_date,
                        dry_run=args.dry_run,
                        batch_size=settings.aws_billing.page_size,
                    )
                )
            print(json.dumps(_summaries_to_json(summaries), indent=2, sort_keys=True))
            return 0
        finally:
            engine.dispose()

    if args.command == "sync-aws-unmatched-resources":
        engine = build_engine(settings)
        try:
            summaries = []
            sources = _resolve_aws_sources(engine, settings=settings.aws_billing)
            if args.replace_existing_dates and any(
                source.schema_version != AWS_SPLIT_COST_SCHEMA_VERSION for source in sources
            ):
                raise ValueError(
                    "--replace-existing-dates only supports split-cost source profiles; "
                    "use cutover-aws-split-cost for the approved 946646677266 cutover"
                )
            for source in sources:
                summaries.append(
                    run_sync_aws_unmatched_resources(
                        engine,
                        settings=settings.aws_billing,
                        account_id=source.account_id,
                        usage_start_date=args.usage_start_date,
                        usage_end_date=args.usage_end_date,
                        export_partition_start=args.export_partition_start,
                        export_partition_end=args.export_partition_end,
                        dry_run=args.dry_run,
                        limit=args.limit,
                        replace_existing_usage_dates=args.replace_existing_dates,
                        source=source,
                    )
                )
            print(json.dumps(_summaries_to_json(summaries), indent=2, sort_keys=True))
            return 0
        finally:
            engine.dispose()

    if args.command == "snapshot-aws-split-cost-shadow-legacy":
        engine = build_engine(settings)
        try:
            target = snapshot_aws_split_cost_shadow_legacy(
                engine,
                window_id=args.window_id,
                include_unmatched_resources=not args.skip_unmatched_resources,
                dry_run=args.dry_run,
            )
            print(json.dumps(_summary_to_json(target), indent=2, sort_keys=True))
            return 0
        finally:
            engine.dispose()

    if args.command == "sync-aws-split-cost-shadow":
        engine = build_engine(settings)
        try:
            summary = run_aws_split_cost_shadow(
                engine,
                settings=settings.aws_billing,
                window_id=args.window_id,
                include_unmatched_resources=not args.skip_unmatched_resources,
                dry_run=args.dry_run,
                limit=args.limit,
            )
            print(json.dumps(_summary_to_json(summary), indent=2, sort_keys=True))
            return 0
        finally:
            engine.dispose()

    if args.command == "cutover-aws-split-cost":
        if args.usage_start_date.replace(day=1) != args.usage_end_date.replace(day=1):
            raise ValueError(
                "cutover-aws-split-cost only accepts one billing month; "
                "promote cross-month windows separately"
            )
        engine = build_engine(settings)
        try:
            source = _resolve_aws_split_cutover_source(engine, settings=settings.aws_billing)
            export_partition_start = args.usage_start_date.replace(day=1)
            export_partition_end = args.usage_end_date.replace(day=1)
            with _atomic_cutover_engine(engine, dry_run=args.dry_run) as cutover_engine:
                summary = run_sync_aws_billing_summary(
                    cutover_engine,
                    settings=settings.aws_billing,
                    account_id=source.account_id,
                    export_partition_start=export_partition_start,
                    export_partition_end=export_partition_end,
                    earliest_usage_date=args.usage_start_date,
                    dry_run=args.dry_run,
                    limit=None,
                    replace_existing_usage_dates=True,
                    usage_start_date=args.usage_start_date,
                    usage_end_date=args.usage_end_date,
                    validate_guardrail=True,
                    source=source,
                )
                cutover_summaries = [summary]
                if not args.skip_unmatched_resources:
                    cutover_summaries.append(
                        run_sync_aws_unmatched_resources(
                            cutover_engine,
                            settings=settings.aws_billing,
                            account_id=source.account_id,
                            usage_start_date=args.usage_start_date,
                            usage_end_date=args.usage_end_date,
                            export_partition_start=export_partition_start,
                            export_partition_end=export_partition_end,
                            dry_run=args.dry_run,
                            limit=None,
                            replace_existing_usage_dates=True,
                            validate_guardrail=False,
                            source=source,
                        )
                    )
                residual_allocations = run_sync_aws_parent_residual_allocations(
                    cutover_engine,
                    source=source,
                    usage_start_date=args.usage_start_date,
                    usage_end_date=args.usage_end_date,
                    export_partition_start=export_partition_start,
                    export_partition_end=export_partition_end,
                    page_size=settings.aws_billing.page_size,
                    dry_run=args.dry_run,
                    validate_guardrail=False,
                )
                kubernetes_allocations = run_sync_aws_kubernetes_workload_allocations(
                    cutover_engine,
                    source=source,
                    usage_start_date=args.usage_start_date,
                    usage_end_date=args.usage_end_date,
                    dry_run=args.dry_run,
                    batch_size=settings.aws_billing.page_size,
                )
                attribution = run_refresh_cost_attribution_from_summary(
                    cutover_engine,
                    source=CostAttributionSource(vendor="aws", account_id=source.account_id),
                    start_date=args.usage_start_date,
                    end_date=args.usage_end_date,
                    dry_run=args.dry_run,
                    tcms_allocation_table=settings.tcms_allocation.allocation_table,
                )
                cutover_summaries.extend(
                    (residual_allocations, kubernetes_allocations, attribution)
                )
            print(
                json.dumps(
                    _summaries_to_json(cutover_summaries),
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0
        finally:
            engine.dispose()

    if args.command == "refresh-cost-attribution-from-summary":
        if (args.vendor is None) != (args.account_id is None):
            raise ValueError("--vendor and --account-id must be set together")
        engine = build_engine(settings)
        try:
            sources = _resolve_attribution_sources(
                engine,
                gcp_settings=settings.gcp_billing,
                aws_settings=settings.aws_billing,
            )
            if args.vendor is not None:
                sources = tuple(
                    source
                    for source in sources
                    if source.vendor == args.vendor and source.account_id == args.account_id
                )
                if not sources:
                    raise ValueError(f"Cost attribution source is not active: {args.vendor}/{args.account_id}")
            summaries = []
            for source in sources:
                summaries.extend(
                    _run_refresh_attribution_from_summary_command(
                        engine,
                        source=source,
                        args=args,
                        tcms_allocation_table=settings.tcms_allocation.allocation_table,
                    )
                )
            print(json.dumps(_summaries_to_json(summaries), indent=2, sort_keys=True))
            return 0
        finally:
            engine.dispose()

    if args.command == "validate-aws-reconciliation":
        if args.start_date >= args.end_date:
            raise ValueError("--start-date must be before --end-date")
        import boto3

        engine = build_engine(settings)
        try:
            result = run_aws_reconciliation(
                engine,
                bq_client=build_billing_bigquery_client(),
                ce_client=boto3.client("ce", region_name=args.aws_region),
                source=resolve_reconciliation_source(
                    engine,
                    account_id=args.account_id,
                    legacy_table=settings.aws_billing.billing_table,
                ),
                tenant=args.tenant,
                start_date=args.start_date,
                end_date=args.end_date,
                tenant_tag_key=args.tenant_tag_key,
            )
            print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
            return 0 if result.passed else 1
        finally:
            engine.dispose()

    if args.command == 'recover-current-costs':
        from cost_insight.jobs.current_refresh import recover
        engine = build_engine(settings)
        try:
            result = recover(engine, vendor=args.vendor, account_id=args.account_id, limit=args.limit, settings=settings)
            print(json.dumps(result, indent=2, sort_keys=True))
            return int(bool(result['failed']))
        finally:
            engine.dispose()

    if args.command == 'resource-current':
        from cost_insight.jobs import resource_current as protocol
        raw=json.loads(args.windows.read_text())
        windows=[protocol.window(w['vendor'],w['account_id'],w['usage_date'],w.get('basis_key','native')) for w in raw]
        if not windows or len({protocol.canonical(w) for w in windows})!=len(windows):
            raise ValueError('Explicit distinct nonempty window manifest is required')
        engine=build_engine(settings)
        try:
            if args.action=='recover-writer':
                if not args.expected_run: raise ValueError('Recovery requires an exact expected run')
                result=[protocol.recover_writer(engine,w,args.expected_run,args.expected_epoch) for w in windows]
            else:
                if not args.expected_token or not args.input_kind:
                    raise ValueError('Input recovery requires kind and exact expected token')
                result=[protocol.recover_input(engine,w,args.input_kind,args.expected_token) for w in windows]
            print(protocol.canonical(result))
            return 0
        finally:
            engine.dispose()

    if args.command == "materialize-resource-serving":
        if (args.processing_start_date is None) != (args.processing_end_date is None):
            raise ValueError("processing start and end dates must be provided together")
        if (args.vendor is None) != (args.account_id is None):
            raise ValueError("--vendor and --account-id must be provided together")
        if args.force and (args.vendor is None or args.account_id is None):
            raise ValueError('--force requires explicit --vendor and --account-id')
        engine = build_engine(settings)
        try:
            summary = run_materialize_resource_serving(
                engine,
                start_date=args.start_date,
                end_date=args.end_date,
                basis=args.basis,
                processing_start_date=args.processing_start_date,
                processing_end_date=args.processing_end_date,
                materialization_version=args.materialization_version,
                vendor=args.vendor,
                account_id=args.account_id,
                dry_run=args.dry_run,
                batch_size=settings.gcp_billing.page_size,
                **({'force': True} if args.force else {}),
            )
            print(json.dumps(_summary_to_json(summary), indent=2, sort_keys=True))
            return 0
        finally:
            engine.dispose()

    if args.command == "sync-gcs-cache-last-seen":
        if args.dry_run:
            summary = run_sync_gcs_cache_last_seen(
                settings=settings.gcs_cache,
                run_date=args.run_date,
                dry_run=True,
            )
        else:
            engine = build_engine(settings)
            try:
                summary = run_tracked_sync_gcs_cache_last_seen(
                    engine,
                    settings=settings.gcs_cache,
                    run_date=args.run_date,
                )
            finally:
                engine.dispose()
        print(json.dumps(_summaries_to_json([summary]), indent=2, sort_keys=True))
        return 0

    if args.command == "bootstrap-gcs-cache-last-seen":
        summary = run_bootstrap_gcs_cache_last_seen(
            settings=settings.gcs_cache,
            start_date=args.start_date,
            end_date=args.end_date,
            dry_run=args.dry_run,
        )
        print(json.dumps(_summaries_to_json([summary]), indent=2, sort_keys=True))
        return 0

    if args.command == "sync-gcs-cache-ac-references":
        summary = run_sync_gcs_cache_ac_references(
            settings=settings.gcs_cache,
            mode=args.mode,
            shard_start=args.shard_start,
            shard_end=args.shard_end,
            dry_run=args.dry_run,
            ensure_tables=not args.skip_ensure_tables,
        )
        print(json.dumps(_summaries_to_json([summary]), indent=2, sort_keys=True))
        return 0

    if args.command == "cleanup-gcs-cache":
        summary = run_cleanup_gcs_cache(
            settings=settings.gcs_cache,
            mode=args.mode,
            execute_kind=args.execute_kind,
            ac_retention_days=args.ac_retention_days,
            cas_retention_days=args.cas_retention_days,
            safety_buffer_days=args.safety_buffer_days,
            max_delete_objects=args.max_delete_objects,
            max_delete_ac_objects=args.max_delete_ac_objects,
            max_delete_cas_objects=args.max_delete_cas_objects,
            sample_limit=args.sample_limit,
        )
        print(json.dumps(_summaries_to_json([summary]), indent=2, sort_keys=True))
        return 0

    raise AssertionError(f"Unhandled command: {args.command}")  # pragma: no cover


def _run_current_daily(engine, *, settings, vendor, account, source=None):
    from cost_insight.jobs import resource_current
    from cost_insight.jobs.current_refresh import recover
    summary, error, failed_partition = None, None, None
    unknown_tencent_commit = False
    try:
        if vendor == 'aws':
            summary = run_sync_aws_billing_summary(engine, settings=settings.aws_billing, account_id=account,
                source=source, queue_attribution=True, daily_followup=True)
        else:
            summary = run_sync_tencent_billing_summary(engine, settings=settings.tencent_billing, queue_attribution=True)
    except Exception as exc:  # noqa: BLE001 - recover independent obligations after any import failure
        # Today's source outage must not gate already durable independent work.
        error = {'type': type(exc).__name__, 'window': getattr(exc, 'current_window', None)}
        if vendor == 'tencent':
            failed_partition = getattr(exc, 'tencent_bill_day', None)
            unknown_tencent_commit = isinstance(exc, resource_current.UnknownCommit)
    if unknown_tencent_commit:
        # An unconfirmed source COMMIT is not authority for immediate raw/A
        # replay. A later invocation must verify and fence the exact old scope.
        result = {'completed': 0, 'failed': [{'error': 'UnknownCommit', 'stage': 'source-confirmation-required'}],
            'protected': 0, 'public': 0}
    else:
        try:
            result = recover(engine, vendor=vendor, account_id=account, settings=settings,
                **({'blocked_tencent_partitions': {(account, failed_partition)}} if failed_partition else {}))
        except Exception as exc:
            if vendor != 'tencent':
                raise
            # The daily command emits a safe failure result, not a driver/SDK
            # traceback whose chained exception may contain parameters/payloads.
            from cost_insight.jobs.sync_tencent_billing_summary import _error_errno
            result = {'completed': 0, 'failed': [{'error': type(exc).__name__,
                'errno': _error_errno(exc), 'stage': 'recovery-initialization'}], 'protected': 0, 'public': 0}
    print(json.dumps({'summary': _summary_to_json(summary) if summary is not None else None,
                      'import_error': error, 'recovery': result}, indent=2, sort_keys=True))
    return int(error is not None or bool(result['failed']))


def _drain_tencent_attribution(engine, account: str) -> list[date]:
    def require_complete_raw() -> None:
        with engine.connect() as connection:
            source = get_cost_source(connection, vendor="tencent", account_id=account)
            if source is None or not source.is_active:
                raise ValueError(f"Cost source tencent/{account} is inactive or missing")
            require_complete_tencent_raw_input(connection, account_id=account)

    def refresh(day: date) -> str:
        require_complete_raw()
        publications = []
        run_allocate_tencent_ci_cost(
            engine, start_date=day, end_date=day, on_materialized=publications.append,
        )
        if (len(publications) != 1 or publications[0].windows_published != 1
                or publications[0].dry_run or not publications[0].materialization_version):
            raise RuntimeError("Tencent refresh did not publish its current native window")
        return publications[0].materialization_version

    require_complete_raw()
    return drain_days(engine, "tencent", account, refresh)


def _parse_date(value: str) -> date:
    return date.fromisoformat(value)


def _parse_positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}")
    return parsed


def _parse_non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a non-negative integer, got {value!r}") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError(f"expected a non-negative integer, got {value!r}")
    return parsed


def _run_refresh_attribution_from_summary_command(
    engine,
    *,
    source: CostAttributionSource,
    args,
    tcms_allocation_table: str,
):
    logger = logging.getLogger(__name__)
    if args.split_by_day:
        summaries = []
        for usage_date in _date_range(args.start_date, args.end_date):
            logger.info(
                "refresh-cost-attribution-from-summary day started",
                extra={
                    "vendor": source.vendor,
                    "account_id": source.account_id,
                    "usage_date": usage_date,
                },
            )
            summary = run_refresh_cost_attribution_from_summary(
                engine,
                source=source,
                start_date=usage_date,
                end_date=usage_date,
                dry_run=args.dry_run,
                tcms_allocation_table=tcms_allocation_table,
            )
            logger.info(
                "refresh-cost-attribution-from-summary day finished",
                extra={"summary": summary.__dict__},
            )
            summaries.append(summary)
        return summaries

    summary = run_refresh_cost_attribution_from_summary(
        engine,
        source=source,
        start_date=args.start_date,
        end_date=args.end_date,
        dry_run=args.dry_run,
        tcms_allocation_table=tcms_allocation_table,
    )
    logger.info(
        "refresh-cost-attribution-from-summary finished",
        extra={"summary": summary.__dict__},
    )
    return [summary]


def _date_range(start_date: date, end_date: date):
    if start_date > end_date:
        raise ValueError("--start-date must be before or equal to --end-date")
    current = start_date
    while current <= end_date:
        yield current
        current += timedelta(days=1)


def _resolve_gcp_sources(
    engine,
    *,
    settings: GcpBillingSettings,
    account_id: str | None = None,
) -> tuple[GcpBillingSettings, ...]:
    registered, sources = _list_legacy_sources(engine, vendor="gcp", account_id=account_id)
    if registered and not sources:
        return ()
    if account_id:
        if not any(source.account_id == account_id for source in sources):
            raise ValueError(f"GCP cost source is not active: {account_id}")
        return (replace(settings, account_id=account_id),)
    if not sources:
        return (settings,)
    return tuple(replace(settings, account_id=source.account_id) for source in sources)


def _resolve_aws_sources(
    engine,
    *,
    settings: AwsBillingSettings,
    account_id: str | None = None,
) -> tuple[AwsBillingSource, ...]:
    registered, sources = _list_legacy_sources(engine, vendor="aws", account_id=account_id)
    if registered and not sources:
        return ()
    if account_id and sources:
        sources = tuple(source for source in sources if source.account_id == account_id)
        if not sources:
            raise ValueError(f"AWS cost source is not active: {account_id}")
    if not account_id:
        # F04 is backfilled by its dedicated bounded job, never by the monthly sync.
        sources = tuple(
            source
            for source in sources
            if source.source_schema_version != AWS_TIDB_CLOUD_F04_SCHEMA_VERSION
        )
    if sources:
        resolved_sources = []
        for source in sources:
            schema_version = source.source_schema_version or AWS_CUR_LEGACY_SCHEMA_VERSION
            if schema_version == AWS_SPLIT_COST_SCHEMA_VERSION and not source.source_table:
                raise ValueError(
                    f"AWS source profile {source.account_id} uses {AWS_SPLIT_COST_SCHEMA_VERSION} "
                    "but has no source_table"
                )
            resolved_sources.append(
                AwsBillingSource(
                    account_id=source.account_id,
                    billing_table=source.source_table or settings.billing_table,
                    schema_version=schema_version,
                    available_from=source.source_available_from,
                )
            )
        return tuple(resolved_sources)
    fallback_account_id = account_id or settings.account_id
    if fallback_account_id:
        return (
            AwsBillingSource(
                account_id=fallback_account_id,
                billing_table=settings.billing_table,
            ),
        )
    logging.getLogger(__name__).warning(
        "No active AWS cost sources found in cost_sources and COST_INSIGHT_AWS_ACCOUNT_ID is not set."
    )
    return ()


def _resolve_aws_split_cutover_source(
    engine,
    *,
    settings: AwsBillingSettings,
) -> AwsBillingSource:
    sources = _resolve_aws_sources(engine, settings=settings)
    matches = [
        source
        for source in sources
        if source.account_id == AWS_7266_ACCOUNT_ID
        and source.schema_version == AWS_SPLIT_COST_SCHEMA_VERSION
        and source.available_from is not None
    ]
    if len(matches) != 1:
        raise ValueError(
            "cutover-aws-split-cost requires one active AWS 946646677266 "
            "source profile with aws_split_cost_v1 and source_available_from"
        )
    return matches[0]


def _resolve_attribution_sources(
    engine,
    *,
    gcp_settings: GcpBillingSettings,
    aws_settings: AwsBillingSettings,
) -> tuple[CostAttributionSource, ...]:
    registered, sources = _list_legacy_sources(engine, vendor=None)
    if registered:
        return tuple(
            CostAttributionSource(
                vendor=source.vendor,
                account_id=source.account_id,
                schema_version=source.source_schema_version if source.vendor == "aws" else None,
            )
            for source in sources
            if (source.vendor, source.account_id) != _TENCENT_CI_SOURCE
        )
    fallback_sources = [CostAttributionSource(vendor="gcp", account_id=gcp_settings.account_id)]
    if aws_settings.account_id:
        fallback_sources.append(
            CostAttributionSource(vendor="aws", account_id=aws_settings.account_id)
        )
    return tuple(fallback_sources)


def _list_legacy_sources(engine, *, vendor: str | None, account_id: str | None = None):
    sources = _list_sources(engine, vendor=vendor)
    public_accounts = {s.account_id for s in sources if getattr(s, 'source_schema_version', None) == PROFILE}
    if account_id in public_accounts:
        raise ValueError('Public source requires sync-pub-ci-qa-billing with a frozen input')
    # Empty registry permits legacy settings fallback; an all-public registry does not.
    return bool(sources), tuple(s for s in sources if getattr(s, 'source_schema_version', None) != PROFILE)


def _list_sources(engine, *, vendor: str | None):
    if not hasattr(engine, "begin"):
        return ()
    with engine.begin() as connection:
        return list_active_cost_sources(connection, vendor=vendor)


def _summaries_to_json(summaries: Sequence[object]) -> object:
    payload = [_summary_to_json(summary) for summary in summaries]
    return payload[0] if len(payload) == 1 else payload


def _summary_to_json(summary) -> dict[str, object]:
    return {key: _jsonable(value) for key, value in vars(summary).items() if value is not None}


def _jsonable(value):
    if isinstance(value, date):
        return value.isoformat()
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except TypeError:
            pass
    if isinstance(value, tuple):
        return [_jsonable(item) for item in value]
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if hasattr(value, "__dict__"):
        return {key: _jsonable(item) for key, item in vars(value).items() if item is not None}
    return value


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
