# Account-scoped cost freshness and latest-day integrity

## Goal and boundaries

Extend the existing `check-data-freshness` daily CronJob, not a second CronJob.
For every active `cost_sources` identity, show BigQuery availability, imported
summary and attribution watermarks together. One healthy account must not hide
another stalled account behind a table-wide `MAX(usage_date)`.

The upstream comparison remains **read-only watermark observation**. A separate
local integrity check compares **only the latest imported billing day for each
account**, including Tencent, with same-day attribution and native publication.
It does not reconcile every day in a lookback window: a healthy latest day can
still coexist with historical holes. No importer, backfill, IAM change, schema
migration or automatic repair runs from this checker.

The existing SQL queries remain unchanged. Cost `usage_date` checks compare UTC
calendar dates, not elapsed hours since midnight: at the 09:10 CST check, D−4 is
within the four-day allowance for the previous day's GCP importer (three-day
export lag). D−5 fails. Timestamp-based CI checks still use elapsed hours.
The new comparison is opt-in, so an
older CronJob identity without BigQuery access does not unexpectedly start
cloud queries when the application image is upgraded.

## Result contract

Each row includes `vendor/account_id`, source scope/profile, bounded observation
window, BigQuery `source_latest`, importer-eligible `eligible_latest`, local
`summary_latest` and `attribution_latest`. Dates are UTC calendar dates.

Signed differences remain visible:

- `raw-summary = source_latest - summary_latest`
- `eligible-summary = eligible_latest - summary_latest`
- `summary-attr = summary_latest - attribution_latest`

Local dates ahead of the scheduled eligibility window are legitimate after an
ad hoc import. Dates ahead of the **actual observed source** are instead an
explicit `local_ahead` warning: different source definitions or bounded-window
limitations need investigation, not clamping to a healthy zero.

Registry, local SQL, ADC, permission, missing table/column, timeout and query
budget failures become visible failed results. Failure of one vendor must not
prevent the other vendors or the original CI checks from being reported.

## Sources and date semantics

The query project and all source tables belong to the explicitly configured
warehouse project (`warehouse-f80fbbe8e8` in production), in `us-west1`.

| Vendor | Stable relation | Scope / date |
|---|---|---|
| GCP | `raw_gcp_billing.gcp_billing_export_resource_v1_01D088_8F9CF2_8AF1C6` | `project.id`, `DATE(usage_start_time)`; bound ingestion `_PARTITIONDATE` |
| Azure | `raw_azure_billing.azure_billing_cost_*` | `SubscriptionId`, `date`; numeric month-first table suffixes only (MCA), not EA `cn_`/`us_` tables |
| Alibaba | `raw_alibaba_billing.daily_en_*` | `owner_account_id`, `DATE(usage_start_time)`; export suffix and `partition_date` are separate bounds |
| AWS ordinary CUR | `mart_cloud_cost.aws_member_daily_cost` | USD account-level availability; `usage_date`; physical `billing_period` bounds required |

AWS ordinary CUR accepts all line-item types in its existing importer; the
availability query does not quietly switch to a Usage-only row domain. It is
an account-level availability comparison, not a claim that the mart contains
all importer dimensions or identical monetary facts.

`aws_split_cost_v1`, `aws_tidb_cloud_f04_v1` and other unverified profiles retain
account-wide source dates **only as diagnostics**. The mart lacks split lineage
and F04's `usedby=prod-us-west-2-f04` tenant boundary. These rows are
`scope_unverified` (diagnostic only, neither failed nor healthy) **only when
local data is recent and summary/attribution agree**, pending an authorized
stable source with that exact scope. Account-wide date differences must not
trigger import-delay alerts for these profiles. Independent local safeguards
still fail at MEDIUM severity:

- `local_data_stale`: the account's local summary usage date is more than **7 UTC
  calendar days** old, even if attribution has caught up to that same old date.
  Exactly seven days is within the allowance.
- `local_data_missing`: no local summary exists in the bounded observation
  window, including when an old latest date rolls out of the 14-day window.
  A recent attribution without summary also fails; it is not a new-source grace case.
- Existing summary-to-attribution missing/mismatched dates remain failures.

For a never-imported profile with neither local summary nor attribution, an
explicit `source_available_from` in the future or within the past seven days
gets `waiting_import_lag`. At day eight it must alert; a missing availability
date does not authorize indefinite silence. Inactive sources and explicit
confirmed-dormancy exclusions retain their existing behavior. The messages
state local staleness/absence and unverified upstream scope, not a proven
F04-specific source-to-import delay; operators must confirm stalled ingestion
versus legitimate no consumption. These source-watermark safeguards retain their existing bounded DB/cloud
queries and do not introduce broader scan windows or automatic repairs. The
independent local checks below add latest-day reads, not historical audits.
Expiring `_stage_*` tables are never scheduled sources.

Tencent uses its billing API, not BigQuery. Its upstream row is explicitly
`non_bigquery` and is not added to the healthy BigQuery comparison count.
**This does not exempt Tencent from local latest-day integrity checks.** Unknown vendors/profiles
must not be guessed into a supported scope. An unsupported vendor is a LOW
configuration failure (`scope=unknown_vendor`), not a log-only scope diagnostic;
it triggers an alert and a nonzero CLI exit.

### Eligibility and the existing morning schedule

The check runs at **09:10 Asia/Shanghai**. For the twelve accounts in the
[public daily importer](../../cost-insight/docs/pub-ci-qa-billing-operations.md#shanghai-t-3-daily-billing-new-days-only),
require a valid `pub_ci_qa_usd_v1` registration. The previous Shanghai night's
T-3 run should have reached `expected_latest = Shanghai check date − 4 days`.
Apply this rule only for targets on or after the December 1, 2026 cutover.
Keep the actual `source_latest` and `eligible_latest` dates visible.

For example, on December 17 a December 13 summary with matching attribution
is on time even if the source has December 16 data. If the source has reached
December 13 but the summary stops on December 12, report `ingestion_delay`
with no extra grace day. If the source itself has not reached the target,
report `source_not_ready` unless an existing failure such as missing data,
stale source or attribution mismatch applies. These are latest-date checks,
not proof of continuity. AWS `296171618728` uses this same daily target: a
December 21 morning check expects December 17 after the December 20 T-3 run.
Azure Prod, AWS Split Cost, Tencent and legacy registrations do not acquire this
target.

For the existing legacy export schedules, use the previous UTC calendar day
as the last scheduled importer day, then apply its export lag:

| Vendor | Eligible export cutoff |
|---|---|
| GCP | previous UTC day minus 3 days; restrict which ingestion partitions contribute to `eligible_latest` |
| Alibaba | previous UTC day minus 5 days; restrict export/partition dates contributing to `eligible_latest` |
| Azure | month containing previous UTC day minus 3 days; eligible month tables can contain usage later than that cutoff |
| AWS ordinary | current bounded account availability; one-day ingestion allowance |

The policy mirrors this deployment's cadence; moving the check after the
importers or changing their lag requires reviewing this policy together.
For accounts without a scheduled public target, ingestion is delayed when
`eligible-summary > 1 day`; the one-day grace avoids
calling an export update between daily runs a failed import. Attribution must
keep up with the available summary (zero-day allowance). When both import and
attribution lag, the status is `ingestion_delay` and the alert shows both gaps
and their allowances. An attribution date newer than summary is also a lineage
anomaly.

A new source with no eligible export yet and no local rows is
`waiting_import_lag`, not an ingestion failure or a healthy check. Empty source
windows and missing expected local rows are explicit failures. A source older
than seven days that local data has caught up with is
`source_stale_or_no_recent_usage`: MAX dates alone cannot distinguish upstream
stoppage from a legitimate period without consumption. If summary still trails
that stale source within the one-day ingestion allowance, it is instead
`source_stale_with_import_gap` (failed); the allowance must not hide source staleness.

Alibaba prepaid renewals illustrate why export and usage cannot be conflated:
a real USD 157 charge was exported/paid on October 14 but starts usage on
October 17. This checker follows the existing importer's usage date, not the
mart's billing-day placement. Export observation includes the previous month
where possible, capped at 62 days. It does not claim an unbounded historical
MAX or infer completeness for prepaid usage exported outside that window.

## Local latest imported day

For every active, non-excluded `vendor/account_id`, independently of BigQuery
support or successful upstream queries:

1. Anchor on `MAX(usage_date)` in `cost_bq_export_summary_daily` for that identity,
   excluding future UTC usage dates. Do not compare independent table-wide MAX
   dates or silently substitute attribution's latest date.
2. On **that day only**, compare summary and attribution `list_cost`,
   `effective_cost`, `credit_amount` and `net_cost`, grouped by native currency.
   Do not convert or mix currencies. Use the publisher's `0.000000001` absolute
   native-currency conservation tolerance. Zero cost is not evidence of data
   presence. Attribution's latest update must not predate the summary update.
3. Require a `basis_key='native'` publication for that account/day and rows for
   its **active materialization version**. Validate publication currency,
   `source_row_count`, `total_list_cost` and `published_at` against attribution.
   The publication list basis preserves the existing GCP exclusion of
   `Compute Flexible Committed Use Discounts%`; full summary-to-attribution
   monetary comparison still includes those charges.
4. Probe active-version resource existence with an indexed `LIMIT 1`, not a
   full resource-row count or money scan. Publication metadata validation is
   not a cryptographic or row-by-row verification of the published payload.

The existing seven-UTC-day local-age safeguard also applies here. Missing
summary/attribution, inconsistent currencies or amounts, absent/stale/empty
native publication, registry errors and SQL failures are evaluated failures.
First-import grace uses the existing explicit `source_available_from` and
seven-day allowance only when both local ledgers are empty. The local result
does not prove Tencent API completeness or detect a missed older billing day.

### Processing is not success

The Tencent importer marks its own state succeeded **before** downstream
allocation/materialization finishes. Neither that flag nor a recent source
`updated_at` proves that the downstream work is running or finished.

Only when local inconsistency is observed, read Kubernetes Jobs with the
existing in-cluster identity (GET/list only; 15-second API timeout, no developer
credential fallback). Defer an anomaly as `processing` only for a matching
nonterminal cost writer with `status.active`, a real `startTime` and a positive
`activeDeadlineSeconds`, while the observed clock is inside that actual run
budget, evaluated at the Job observation rather than the check's start time.
Executable vendor scope takes precedence over the Job name and advisory source
label; stale cross-vendor labels cannot broaden a writer's scope. Match account
selectors where declared; registry-wide jobs cover their actual source domain.
Explicit CLI account flags override fallback settings/labels. The Tencent env
account is evidence only for its importer, not a generic materializer/refresher.
A Tencent importer with unknown configured-account scope cannot defer arbitrary
accounts; the Tencent CI allocator covers only its existing fixed CI account.
Generic summary attribution refresh explicitly excludes the Tencent CI source;
it cannot defer that source's missing allocator output. Dry-run Jobs are not
writers. Approved rebuilds identify themselves with the existing
`managed-by=gke-batched-data-rebuild` and `source=<vendor>-<account>` labels.
Utilization collectors, retry coordinators and validators are not cost writers.

Failed, completed, expired or unbounded Jobs never authorize indefinite skips.
Unavailable Kubernetes evidence does not suppress an inconsistent account.
Raw activity-read diagnostics stay in structured `error` fields and logs, not
Feishu text; the alert only says writer state could not be confirmed.
The KSA needs existing namespace `list jobs` permission; no new RBAC is applied
by this change. A final local recheck when there is no verified writer avoids
alerting on a writer that finished between DB and Job observations. Processing
rows remain in logs/`Report.cost_latest`, but are neither failed nor healthy.
No grace period is invented from import lag or importer success timestamps.
Existing upstream-delay and legacy failure checks remain independent.

## Execution and limits

- Enumerate active sources from the shared TiDB registry. Preserve excluded,
  unsupported and missing identities in the result rather than silently
  dropping them.
- Read local summary and attribution dates per vendor/account in a bounded
  window. Reuse existing source/date indexes; do not hold the DB connection
  across ADC or BigQuery requests.
- Batch account IDs in the existing vendor/public-scope groups. Each group
  uses one BigQuery execution, except AWS public: first query the latest three
  usage days, then query only missing accounts over the non-overlapping
  remainder of the configured lookback (at most two executions). Both usage
  windows retain the original full-lookback billing-month bounds: billing month
  is independent of usage day. A recent MAX is newer than every date in the
  remaining window, so it needs no older scan.
  Bind account arrays and date parameters; warehouse relation names are fixed,
  with a validated project ID.
- GCP uses ingestion partition bounds, AWS uses monthly billing partitions,
  and Azure/Alibaba use explicit numeric suffix ranges. No `LIMIT` is used as
  a substitute for scan control.
- Dry-run every query before execution. Both stages set the hard byte cap;
  execution never automatically increases it. An unknown/oversized estimate
  is a failed result. Each query/result operation has a deadline and no
  unbounded SDK retry; successful queries may use BigQuery's valid cache.
- Default lookback: 14 usage days. Default cap remains **2 GiB per existing
  vendor/scope group**. AWS public shares this cap across both windows: reserve
  each execution's server cap from the dry estimate rounded up to MiB, with a
  10 MiB minimum, and deduct that entire reservation before considering another
  query. The server caps sum to no more than the configured group cap, including
  cached queries and failures with unknown actual cost. Unknown/invalid estimates
  or insufficient remaining budget fail closed. Other groups retain their
  existing single-query caps. The minimal GCP 14-day/5-project query was dry-run
  at 1,118,126,285 bytes on October 28, just over 1 GiB;
  therefore the default is a measured bound rather than an always-failing
  1 GiB configuration. This is not permission to increase it on failure.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `FRESHNESS_COST_BQ_ENABLED` | `false` | Opt in to upstream comparisons, local latest-day integrity and failure-only alerts |
| `FRESHNESS_COST_BQ_PROJECT` | unset | Required explicit warehouse/query project when enabled |
| `FRESHNESS_COST_BQ_LOCATION` | `us-west1` | Explicit BigQuery query location |
| `FRESHNESS_COST_BQ_LOOKBACK_DAYS` | `14` | Bounded usage window; validated 8..62 |
| `FRESHNESS_COST_BQ_MAXIMUM_BYTES_BILLED` | `2147483648` | Per-query hard cap, including dry-run estimate validation |
| `FRESHNESS_COST_BQ_TIMEOUT_SECONDS` | `30` | Individual query/result operation timeout |
| `FRESHNESS_COST_BQ_EXCLUDED_SOURCES` | empty | Explicit comma-separated `vendor/account` exceptions |

Exclusions are retained in job logs and the in-process report, not counted as
healthy. For example, the production
Azure subscription `azure/abd27163-b965-4217-8cba-2a4c799579fe` was independently
confirmed to have no new consumption since June 24; if operators approve
excluding it, declare that exception rather than inferring dormancy from an
empty query or changing `cost_sources.is_active` from this job.

The Lark notifier sends only when an evaluated check fails, whether or not
BigQuery comparison is enabled. Messages contain one summary and one short line
per failure, with the affected account, delay and allowance/excess where known.
Healthy accounts, exclusions, pending eligibility and recent scope diagnostics
are not sent. An unverified profile's stale/empty local data is an evaluated
failure and is sent; full watermarks, profiles, date windows and errors remain
in job logs.
Structured rows exist only in the returned in-process `Report.cost_sources`
and `Report.cost_latest`; the CLI does not persist or expose them. Use job logs for rollout verification.
`FRESHNESS_DRY_RUN` still performs the bounded reads, prints the concise alert
(or a one-line all-clear for evaluated checks), and sends no
message. Source failures participate in the failed count and nonzero CLI exit.
Explicit skips, pending eligibility and unverified scopes are not counted as
healthy. An empty active source still alerts with an unknown gap until its
no-consumption/retirement status is confirmed and explicitly excluded.

## Deployment and rollback

1. Merge/release the application change and verify the published
   `ci-dashboard-jobs` version tag. Do not invent a future image tag.
2. Update **only** the existing freshness CronJob in ee-ops: use its shared DB
   and Lark secrets unchanged; set the explicit project/location and enable
   the feature. Use `serviceAccountName: cost-insight-gcp-billing` in `apps`:
   this existing dedicated KSA is directly bound to the approved warehouse
   GSA. No self-impersonation, shared-SA TokenCreator role or project-wide
   IAM expansion is needed. Validate 09:10 scheduling and allow a 900-second
   job deadline if operators want room for multiple timeout reports.
3. Use `scripts/render_data_freshness_check_cronjob.sh --image <released-tag>
   --schedule "10 9 * * *" --time-zone Asia/Shanghai
   --service-account cost-insight-gcp-billing --cost-bq-project warehouse-f80fbbe8e8`
   as a rendering example. The script requires an explicit KSA when enabling
   cloud reads; do not apply its unrelated defaults over existing production
   DB/Lark settings. Production uses Lark app credentials and an open_id.
4. Roll back by setting `FRESHNESS_COST_BQ_ENABLED=false`. Original SQL checks
   and failure-only notification semantics remain available. This does not
   resume paused importers or alter existing backfill safety holds.

This PR prepares application behavior and rendering, not a production rollout.
No new canary CronJob, source mutation, production configuration or alert send
is part of implementation validation. Offline tests cover scope, bound/lag
semantics and fault isolation; any live validation must be SELECT-only with
notifications disabled or by directly invoking the read-only collector.
