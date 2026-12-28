# Daily account/day cost checkpoints

## Scope

Extend only the existing `check-data-freshness` CronJob: **09:10 Asia/Shanghai**,
`activeDeadlineSeconds: 3600`, `backoffLimit: 0`. No second job, importer, repair,
API change, database write or automatic fault localization is introduced.
Non-Cost checks and the weekly `cost_unmatched_resource_daily` check are retained.
The explicit Azure Prod exclusion remains
`azure/abd27163-b965-4217-8cba-2a4c799579fe`.

For every active, non-excluded account, evaluate three consecutive **usage days**:

| Registration | Target days relative to Shanghai check date T |
|---|---|
| `pub_ci_qa_usd_v1` | T−4, T−5, T−6 |
| Tencent | T−4, T−5, T−6 |
| Ordinary AWS (registered 7266 split CUR) | T−2, T−3, T−4 |

An unsupported registration is an explicit unknown/failure, never silently mapped
to a different source. Missing source rows do not prove zero spend or retirement.

## Three checkpoints

- **CP1 — target day exists in Dashboard overview.** Read account/day presence in
  `cost_attribution_daily`, not the latest summary date or a global watermark.
- **CP2 — authoritative source vs Dashboard overview.** Compare amounts on the
  same account, usage day and native currency. Read actual displayed overview
  facts, not summary or publication metadata.
- **CP3 — Dashboard overview vs actual current resource details.** Aggregate
  `cost_resource_serving_current_daily`. For Tencent CI also include ESSD disks:
  first aggregate members by account/day/currency/allocation fingerprint, then
  associate that vector total with each disk. Never expand disks × members.

The overview reuses the existing API list-cost expression for GCP, including the
public-profile exception to the flexible CUD exclusion. Its GCP comparison
requires USD, so the checker never compares a converted value as native CNY.
Other comparisons use native amounts directly, without mixing currencies.

Comparable metrics are public `list_cost` only, and ordinary AWS/Tencent
`list_cost` plus `net_cost`. Unavailable public net/effective/credit values are
not coerced to zero. No daily summary→attribution internal ledger check remains.
For each comparable metric, finite `Decimal` values pass when the same-currency
absolute difference is **≤ 0.01**, inclusive. NULL amounts, missing rows,
currency mismatches, unsupported scope, query errors and timeouts are distinct
unknown states; none becomes zero or a reported monetary difference.

## Authoritative sources

### Public

Use only the registered, allowlisted
`warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.<vendor>_resource_daily_cost`, in
`us-west1`, with the December 1, 2026 cutover contract. The account allowlist
includes the existing thirteen registrations; Azure Prod remains excluded by
configuration, not deleted from the registry.

For the three usage days, first discover **all visible `billing_period` values**
by usage date. The amount query binds that discovered period set. Never infer
billing months from the usage-day month: late/cross-month billing must not be
cut off. Sum `ROUND(CAST(list_price_usd AS BIGNUMERIC), 9)` row by row (half-away
from zero, matching importer `ROUND_HALF_UP`). F04 account `380838443567` retains
`tag_used_by='prod-us-west-2-f04'` in both queries.

Masked columns, policy or permission failures are direct failed/unknown checks.
Do not substitute raw exports, bypass masking or initiate diagnostic probes.

### Ordinary AWS 946646677266

Require registered profile `aws_split_cost_v1` and exact table
`pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost`.
Run in project `pingcap-testing-account`, location `US`, separate from the public
warehouse query project/location. Use `DATE(line_item_usage_start_date)` and
bounded `DATE(bill_billing_period_start_date)` month partitions, matching this
source's importer scope.

- List: unblended cost for `Usage` and `SavingsPlanCoveredUsage`, zero for other
  line-item types.
- Net: all `line_item_unblended_cost`.

This is not a public account and does not use split child cost or the accountwide
warehouse mart as a fallback.

### Tencent

Call **`DescribeBillDetailForOrganization`** for each of the three target
**BillDays**, with complete pagination (`Limit=100`, `Offset`, `Context`, stable
known `Total`). A short page is not EOF. Missing/changing totals, premature
empty pages, repeated pages, source-scope mismatch or page-budget/deadline
exhaustion invalidate the source observation, not just its last page.

Aggregate each returned component's `Cost` and `RealCost` as CNY list/net. The
usage day is the importer's calendar date of **`FeeBeginTime`**, not `BillDay`.
Cross-day rows in the collected BillDays contribute to their target usage day;
usage dates outside the three targets (including monthly charges beginning on
the first day) are not mixed into target totals. This is a **bounded three-BillDay
observation, not proof that those BillDays contain every possible fee for a usage
day**. Before comparing a target day, check local summary provenance: if it has
a NULL or out-of-window `export_partition_date`, report **来源范围不可确认**, not a
monetary discrepancy or a pass. Late fees outside both the observed source window
and local imported facts cannot be detected by this bounded daily check.

Requests are paced at no more than two per second; SDK HTTP timeout is explicit,
with no configured SDK retryer. The tested planning evidence reported 1,349 pages
in 786 seconds, so Tencent gets up to 1,800 seconds within the total budget.

## Execution and reporting

The existing entry point establishes a 3,300-second read budget, leaving five
minutes inside the Kubernetes deadline for engine disposal, alert formatting and
the existing two 15-second Lark HTTP operations. Legacy checks have a 300-second
budget, local Cost observations at most 900 seconds, each account/day at most
60 seconds, and each BigQuery account at most 120 seconds. These share the total
budget, not additional time after it. All local CP1/CP3 results are collected
before upstream requests; Tencent runs last so its page failure cannot hide
other providers. Account failures are isolated and no DB connection is held
while cloud credentials/queries/pages can block.

Main-thread CLI `SIGALRM` bounds credential/SDK/SQL work. Explicit monotonic
checks between and after SDK operations prevent continued paging if an SDK
catches a signal. A non-main-thread invocation fails closed rather than pretending
to offer a hard deadline. A failed/partial source never replaces already known
local checkpoints with healthy values.

Every BQ query is dry-run before execution, uses a hard server byte cap and job
runtime limit, and disables automatic query/result retries. Unknown or excessive
dry estimates fail closed. Public discovery and amount executions **share the
2 GiB account budget**: reserve each execution's rounded-up MiB server cap from
the estimate (minimum 10 MiB), even on a cache hit. Never increase a cap on error.
A source error does not trigger a raw-table or alternate-provider fallback.

Results are in-process `Report.cost_sources` account/day records plus job logs.
No endpoint or persistent table is added. Lark sends failures only, merged into
one Chinese line per account, with date and failed CP labels. Monetary differences
include both observed values, currency and explicit signed direction:

```text
🟡 aws/example: 2026-12-26：CP2 net_cost 源值=49.98，Dashboard=50，差额(源值-Dashboard)=-0.02 USD
```

Successful checkpoints/accounts and raw SQL/SDK errors do not appear in the
message; raw diagnostics remain in logs. Any evaluated unknown or discrepancy
keeps the existing nonzero CLI exit. Exclusions are neither failed nor healthy.
`FRESHNESS_DRY_RUN=true` still performs reads but prints instead of sending.

Removed checks are the legacy F04 task-state check, global GCP summary watermark,
global attribution watermark, old serving mode/version/publication/digest and
writer-job localization checks. The now-unreferenced cost-job activity helper
and its dedicated tests were removed; no writer-side code was changed.

## Configuration and identity dependencies

| Variable | Default / behavior |
|---|---|
| `FRESHNESS_COST_BQ_ENABLED` | `false`; opt in to all Cost checkpoints |
| `FRESHNESS_COST_BQ_PROJECT` | required explicit public query project |
| `FRESHNESS_COST_BQ_LOCATION` | `us-west1` for public |
| `FRESHNESS_COST_BQ_MAXIMUM_BYTES_BILLED` | `2147483648` per account observation |
| `FRESHNESS_COST_BQ_TIMEOUT_SECONDS` | `30`, SDK/query-operation timeout |
| `FRESHNESS_COST_BQ_EXCLUDED_SOURCES` | explicit comma-separated vendor/account exclusions |

The obsolete lookback option is removed: the authorized schedule fixes three
usage days. Keep the existing shared DB/Lark references and dedicated
`cost-insight-gcp-billing` KSA. The existing
`cost-insight-tencent-billing` Secret supplies only `TENCENTCLOUD_SECRET_ID` and
`TENCENTCLOUD_SECRET_KEY` through individual `optional: true` key references.
A missing Secret/key therefore fails Tencent's check, not Pod startup or another
source's DB credentials. No IAM, RBAC or Secret resource is created/changed. Before a separately approved
rollout, operators must verify that this identity has the required read/query
permissions in **both** BQ projects and access to the existing Tencent Secret;
local tests cannot prove those permissions.

The renderer defaults to the approved schedule/deadline and zero Job retries.
`--cost-bq-project` requires an explicit `--service-account` and adds the existing
optional Tencent credential-key references. `--notify-open-id` renders the existing `roster-lark`
DM app-key references. The unused webhook option was removed because the notifier
only sends DMs. Rendering is not deployment and must not overwrite production
DB/Lark settings or invent an unreleased image tag.

## Verification boundary

Approved prior real-source samples (four accounts × three days) were reported by
the coordinator before implementation. They are planning evidence, not a live
execution of this new build. Implementation validation is local SQLite, canned
external SDK responses, CLI/notification tests, lint, diff checks and offline
Kustomize. Production queries, notification delivery, IAM changes, deployment,
backfill and source mutation require separate authorization and are not part of
this change's validation.
