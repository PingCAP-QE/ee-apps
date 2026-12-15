# Cost Insight

Cost Insight is an independent project for cloud cost and usage collection,
attribution, budget comparison, and cost exploration.

The current implementation supports multiple active sources through
`cost_sources`, including:

- GCP project `pingcap-testing-account`
- GCP project `qa-infra-dev`
- AWS account `946646677266` (`qa-infra-dev`)
- AWS account `131464424160` (`qa-infra-prod`, Essential V2 canary-release PRD)
- Azure subscription `aaa5414d-7537-4e24-99bd-a7a841221810` (`azure-testing-infra-dev`)
- Azure subscription `abd27163-b965-4217-8cba-2a4c799579fe` (`azure-testing-infra-prod-dataplane`)
- Alibaba Cloud owner account `5028760335873601` (`alicloud-testing-infra-dev`)
- Tencent Cloud organization account `100050658403` (disabled until validated)

Current design:

- [System design](docs/system-design.md)
- [BigQuery cost optimization design](docs/bigquery-cost-optimization-design.md)
- [AWS split-cost source adaptation design](docs/aws-split-cost-schema-migration.md)
- [F04 warehouse cutover and historical recovery](docs/f04-warehouse-recovery.md)
- [Opt-in public billing frozen-day import and recovery](docs/pub-ci-qa-billing-operations.md)
- [Scheduled GCP, AWS split and Azure recovery: rollout and verification](docs/scheduled-import-recovery.md)
- [Opt-in hourly delayed recovery for ordinary AWS failures](docs/warehouse-delayed-retry.md)
- [Alibaba billing import design](docs/alibaba-billing-import-design.md)
- [Tencent billing import design](docs/tencent-billing-import-design.md)
- [Tencent CI shared-cost allocation](docs/tencent-ci-native-shared-cost-allocation-design.md)
- [Target branch cost dimension design](docs/target-branch-cost-dimension-design.md)
- [GCS Bazel cache cleanup design](docs/gcs-bazel-cache-cleanup-design.md)
- [Cost schema retirement design](docs/cost-schema-retirement-design.md)
- [Unified cost allocation design](docs/cost-allocation-unification-design.md)
- [Resource serving materialization design (proposed)](docs/resource-serving-materialization-design.md)
- [Resource utilization V3 design: Tencent machine and workload CPU/memory](docs/resource-utilization-design-v3.md)
- [Resource utilization V4 design (draft): one GetMonitorData read path for every billed machine](docs/resource-utilization-design-v4.md)
- [Resource utilization runbook: opt-in rollout, replay and cleanup](docs/resource-utilization-operations.md)
- [AWS EC2 CPU utilization: billing planner and shared worker](docs/aws-ec2-utilization.md)
- [Azure resource utilization: contracts, evidence and opt-in operations](docs/azure-resource-utilization-design.md)
- [Azure UTC machine-day collection: source contract, Kafka messages and recovery limits](docs/azure-utilization-backfill.md)

The default-off public billing migration covers exactly 13 accounts (GCP 5,
AWS 5 including F04, Azure 2, Alibaba 1). AWS `946646677266` retains
`pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost` /
`aws_split_cost_v1`: its collection, amounts, allocation, attribution, publication,
monitoring, history and checkpoints are unchanged. It is rejected by public
scope/query/CLI/import and must not enter December replacement, rebuild or rollback.
The public three-NULL rule does not apply to its legacy amounts. Tencent is unchanged.
See the [exact account list and scoped operations](docs/pub-ci-qa-billing-operations.md).

Tencent resource utilization is off by default and does not change billing,
allocation or the ordinary cost pages. V1, V2 and the old cleanup draft remain
in Git history.

Azure Dev machine utilization remains explicitly invoked, with no new scheduled
job. Billing discovery reads only UTC day D from the approved public billing view
and publishes complete machine/day messages to a dedicated Kafka topic; workers
query that same UTC day and write existing machine-day facts without a task-state
table. CPU uses native daily average/maximum; memory is the complement of Azure
available-memory average/minimum. Duration stays unknown/N/A, independently of
valid CPU/memory readings. AWS/Tencent day semantics are unchanged.

Start with `config/azure-utilization.example.json` and the [current queue-based
collection and recompute commands](docs/azure-utilization-backfill.md).
Its null source timezone and empty billing evidence intentionally refuse discovery;
only an explicit UTC contract is accepted. Local validation can use an explicit
CLI credential; production needs source/identity evidence and separate rollout
authorization. The public view's SKU/name/subcategory must match the 24 existing
census-evidenced components in `westus3` and `japaneast`; an unknown component
rejects the entire plan. VMSS parents without member evidence are separately
reported, never expanded. Existing Beijing-day facts and queued messages require
an approved reconciliation plan before any UTC production recovery. Historical recompute explicitly republishes the selected day with
`--recompute`; ordinary failures retry only that machine's message. Kafka progress
is not proof that every machine produced valid measurements.
This PR does not apply DDL, enable collection or add lifecycle/availability/minute queries.

## Local Setup

```bash
cd cost-insight
python -m pip install -e '.[dev]'
```

The collector reads database settings from `COST_INSIGHT_DB_URL` first, then
falls back to `COST_DB_URL`, `CI_DASHBOARD_DB_URL`, `COST_INSIGHT_TIDB_*`,
`COST_TIDB_*`, or `TIDB_*`.

MySQL connections negotiate TLS and verify the server against the system trust
store by default. Point `COST_INSIGHT_TIDB_SSL_CA` (or `COST_TIDB_SSL_CA`,
`TIDB_SSL_CA`) at a CA file to trust a private CA instead, or set
`COST_INSIGHT_TIDB_SSL_MODE=disabled` (`COST_TIDB_SSL_MODE`, `TIDB_SSL_MODE`)
for a local database that has no TLS — the connection is unencrypted in that
case.

### Database transport resilience (jobs)

MySQL/PyMySQL connections retain `pool_pre_ping=True` and use these bounded
socket timeouts (seconds), independent of the API's shorter read deadline:

| Env | Default | Allowed |
| --- | --- | --- |
| `COST_INSIGHT_DB_CONNECT_TIMEOUT_SECONDS` | `10` | `1..60` |
| `COST_INSIGHT_DB_READ_TIMEOUT_SECONDS` | `600` | `1..3600` |
| `COST_INSIGHT_DB_WRITE_TIMEOUT_SECONDS` | `600` | `1..3600` |

These bound individual driver operations, not total job runtime or server SQL
execution. SQLite receives no MySQL driver options. A socket/query timeout is
**not** retried, even when reported as MySQL 2013.

Retries are explicit, not global: at most **3 total transaction attempts** on
MySQL transport disconnects (2006/2013, excluding timeouts), or an invalidated
connection with a known reset/broken-pipe origin. Each attempt enters a fresh
`engine.begin()`; SQLAlchemy discards disconnected MySQL connections. Backoff
is exponential with jitter: 0.5–1s, then 1–2s (2s cap). Validation, access,
schema, syntax, lock/query timeouts and unknown invalidation causes fail without
replay. Retry logs contain only the attempt number, never SQL/parameters.

Covered boundaries:

- `write_summary_rows`: the same frozen batch, deterministic cleanup and upsert
  identities, in one transaction (normal GCP/AWS/Azure paths).
- `replace_summary_partitions`, `replace_summary_partition_usage_dates`, and
  `replace_summary_usage_dates`: DELETE and **all** INSERT batches together.
  One-shot inputs are snapshotted into a private local temporary file before
  DELETE; callers with an existing frozen spool supply a row factory to rewind
  it without a second disk copy. Each attempt recreates batches/counts. A factory
  must return the same frozen input every time. Existing empty-source and
  scoped-row validation rules remain.
  This also covers the AWS/Azure warehouse runner's per-day summary writes.
- Summary-derived attribution: fixed vendor/account/date DELETE, all INSERTs,
  serving-publication invalidation, and success state remain one transaction.
  Downstream materialization is outside the retried transaction. Existing
  single-worker/source-snapshot and monetary validation requirements still apply;
  retries do not authorize concurrent writers or changing upstream snapshots.

A lost commit ACK is an **unknown outcome**, not proof of rollback. Covered
writes may replay only the same idempotent scope/input; they do not generate a
new publication version per attempt. Exhaustion re-raises the final original
error; an acknowledged-lost commit may already be durable. Warehouse terminal
success is not overwritten by failure cleanup: status/run ownership checks
remain enforced. Failure-bookkeeping errors cannot replace the original
warehouse, summary-sync or attribution exception. If attribution committed but
its ACK/replays failed, its success may be durable while materialization still
needs reconciliation.

Not covered: arbitrary SQL/SELECT retries, whole-pipeline replay, standalone
state/checkpoint retries, or an independent connection-establishment retry loop.
Native resource-serving stages one account/day into a private version. Each
transport retry uses the same loaded inputs and a new streaming iterator and
amount counters. After a lost staging COMMIT acknowledgement, a matching row
count for a newly generated private version confirms the validated stage without
rewriting it. Publication retries compare the previous pointer and confirm a
committed candidate without resetting TiFlash readiness; a superseded pointer
or an ambiguous missing pointer stops the run for reconciliation. An explicitly
supplied version must be private to the run and cannot already be active for a
processed window. Use a new version or narrow the dates when resuming a partial run.
Tencent `_import_bill_day` page writes are still not automatically replayed: mutable pagination
watermarks/counters and final evidence require a separate replay design. No
`ping(reconnect=True)`, schema changes, or automatic failed-state resets are used.

Warehouse workers resume validated `failed` checkpoints on their next invocation.
An orphaned `running` checkpoint requires proof that its recorded Pod is gone,
replaced, or terminal; a live/unknown owner is never displaced. Ownership is
rechecked under the database lock after the Pod lookup. The recovery pass finishes
the original window's unfinished account-days, including days now outside the
normal rolling window; the following normal invocation continues rolling refresh.
Each incomplete day repeats summary, attribution and publication checks before it
is marked complete. Source/schema/currency/monetary guards remain in force: a
persistent validation problem still fails instead of being silently accepted.
Malformed or unprovable checkpoints still require operator attention; do not
blindly clear state. See [checkpoint resume operations](docs/warehouse-resume-operations.md)
for runtime permissions and deployment requirements. Transaction retries and
checkpoint recovery do not fix or establish a network/provider root cause.
`pre_ping` checks checkout, not an active transaction.

Useful GCP settings:

| Env | Default |
| --- | --- |
| `COST_INSIGHT_GCP_BILLING_TABLE` | `warehouse-f80fbbe8e8.raw_gcp_billing.gcp_billing_export_resource_v1_01D088_8F9CF2_8AF1C6` |
| `COST_INSIGHT_GCP_ACCOUNT_ID` | `pingcap-testing-account` |
| `COST_INSIGHT_EARLIEST_USAGE_DATE` | `2026-01-01` |
| `COST_INSIGHT_SYNC_LAG_DAYS` | `5` |
| `COST_INSIGHT_EXPORT_OVERLAP_DAYS` | `0` |
| `COST_INSIGHT_SYNC_INITIAL_LOOKBACK_DAYS` | unset |
| `COST_INSIGHT_UNMATCHED_RESOURCE_LAG_DAYS` | `5` |
| `COST_INSIGHT_SYNC_PAGE_SIZE` | `5000` |

Useful Azure settings:

| Env | Default |
| --- | --- |
| `COST_INSIGHT_AZURE_BILLING_TABLE` | `gcp-digital-bi.azure_billing.azure_billing_cost_*` |
| `COST_INSIGHT_AZURE_EARLIEST_USAGE_DATE` | `2026-01-01` |
| `COST_INSIGHT_AZURE_SYNC_LAG_DAYS` | `5` |
| `COST_INSIGHT_AZURE_EXPORT_OVERLAP_DAYS` | `0` |
| `COST_INSIGHT_AZURE_SYNC_INITIAL_LOOKBACK_DAYS` | unset |
| `COST_INSIGHT_AZURE_SYNC_PAGE_SIZE` | `5000` |

Azure billing exports are monthly tables with `YYYYMMDD` suffixes. The sync
normalizes requested dates to month starts, accepts at most a five-day CLI
request window, and filters out non-numeric wildcard suffixes. A non-empty Azure
`tenant` resource tag is projected to summary `org` for attribution matching,
while the normalized tag object remains in `vendor_tags_json` for lineage.

Useful Alibaba Cloud settings:

| Env | Default |
| --- | --- |
| `COST_INSIGHT_ALIBABA_BILLING_TABLE` | `gcp-digital-bi.alibaba_cloud.daily_en_*` |
| `COST_INSIGHT_ALIBABA_ACCOUNT_ID` | `5028760335873601` |
| `COST_INSIGHT_ALIBABA_EARLIEST_USAGE_DATE` | `2026-01-01` |
| `COST_INSIGHT_ALIBABA_SYNC_LAG_DAYS` | `5` |
| `COST_INSIGHT_ALIBABA_EXPORT_OVERLAP_DAYS` | `0` |
| `COST_INSIGHT_ALIBABA_SYNC_INITIAL_LOOKBACK_DAYS` | unset |
| `COST_INSIGHT_ALIBABA_SYNC_PAGE_SIZE` | `5000` |

Useful Tencent Cloud settings:

| Env | Default |
| --- | --- |
| `COST_INSIGHT_TENCENT_ACCOUNT_ID` | `100050658403` |
| `COST_INSIGHT_TENCENT_EARLIEST_BILL_DAY` | required for the first scheduled run |
| `COST_INSIGHT_TENCENT_IMPORT_LAG_DAYS` | `3` |
| `COST_INSIGHT_TENCENT_VERIFY_LAG_DAYS` | `5` |
| `COST_INSIGHT_TENCENT_PAGE_SIZE` | `100` |

Tencent credentials use the SDK environment variables `TENCENTCLOUD_SECRET_ID` and
`TENCENTCLOUD_SECRET_KEY`. The source seeded by `sql/025_add_tencent_billing_cost_source.sql`
starts disabled; enable it only after an authenticated dry run and currency migration validation.
Set its `source_available_from` migration value to the same date as
`COST_INSIGHT_TENCENT_EARLIEST_BILL_DAY`.

Useful AWS settings:

| Env | Default |
| --- | --- |
| `COST_INSIGHT_AWS_BILLING_TABLE` | `gcp-digital-bi.stg_cloud_billing.stg_aws_billing` |
| `COST_INSIGHT_AWS_ACCOUNT_ID` | unset |
| `COST_INSIGHT_AWS_EARLIEST_USAGE_DATE` | `2026-01-01` |
| `COST_INSIGHT_AWS_EXPORT_OVERLAP_MONTHS` | `1` |
| `COST_INSIGHT_AWS_SYNC_INITIAL_LOOKBACK_MONTHS` | `2` |
| `COST_INSIGHT_AWS_SYNC_PAGE_SIZE` | `5000` |

The Python BigQuery SDK requires Application Default Credentials. For local
validation with a user account:

```bash
gcloud auth application-default login
gcloud auth application-default set-quota-project pingcap-testing-account
```

### Warehouse billing identity and source cutover

Billing exporters (including unmatched resources and reconciliation) support these
optional settings; unset values preserve ADC client defaults:

| Env | Meaning |
| --- | --- |
| `COST_INSIGHT_BILLING_BQ_PROJECT` | Query-job and impersonation quota project; required with impersonation |
| `COST_INSIGHT_BILLING_BQ_LOCATION` | Query location, e.g. `us-west1` (not `US`) |
| `COST_INSIGHT_BILLING_BQ_IMPERSONATE_SERVICE_ACCOUNT` | Target SA for short-lived, keyless impersonation |

Use [config/warehouse-billing.env.example](config/warehouse-billing.env.example)
as a **staged** profile. It defaults to direct Workload Identity and explicitly
unsets impersonation, so a pod already bound to the target GSA does not request
a self-impersonation hop. The target needs query-job permission and table access;
its approved access expires on **2027-04-25**.

For local ADC, explicitly opt in **after** sourcing the profile:

```bash
source config/warehouse-billing.env.example
export COST_INSIGHT_BILLING_BQ_IMPERSONATE_SERVICE_ACCOUNT=hxprog-e5d756e67e8641f386ab0e9@warehouse-f80fbbe8e8.iam.gserviceaccount.com
```

That local/cross-identity caller needs permission to impersonate the target SA.
An explicit billing query project is required with impersonation; missing it
fails before credential/client creation instead of charging an ambient ADC
project. The shared `ci-dashboard` GSA was verified to lack
`iam.serviceAccounts.getAccessToken` on this target. Billing settings do not
change GCS cache storage/BigQuery clients or their project.

The GCP default now points at the schema-compatible warehouse raw export. The new
comparison sources for the other vendors are:

- `warehouse-f80fbbe8e8.mart_cloud_cost.aws_member_daily_cost`
- `warehouse-f80fbbe8e8.mart_cloud_cost.azure_daily_cost`
- `warehouse-f80fbbe8e8.mart_cloud_cost.alibaba_daily_cost`

AWS query builders support explicit `warehouse_raw=True` for full CUR data.
The legacy import commands retain their existing source routing. The separate
`sync-warehouse-billing-summary` command below uses permanent raw warehouse
sources for ordinary AWS and Azure accounts.

These marts are **not drop-in importer sources**: they omit detail/attribution
fields (especially AWS tenant/usedby and split-cost lineage). Do not change the
existing AWS source profiles or point legacy importers at them before the
small-sample amount and dimension checks pass. Temporary `_stage`/`_before`
tables are not stable source contracts either. Keep legacy billing reads in a
separate invocation/profile because their regions and access identities differ.
No backfill or production-writer cutover is implied by this profile. See the
[2026-10-27 cutover validation report](docs/warehouse-billing-cutover-2026-10-27.md)
for the AWS amount/dimension checks and remaining cutover gates.

## Seed Active Sources

After `sql/001_create_cost_tables.sql` is applied, apply the forward source-profile
and source-purpose migrations before the seed:

```bash
mysql < sql/010_add_aws_split_cost_dimensions.sql
mysql < sql/019_add_cost_source_purpose.sql
mysql < sql/002_seed_initial_cost_sources.sql
mysql < sql/027_add_cost_source_category.sql
mysql < sql/024_add_cost_currency.sql
mysql < sql/025_add_tencent_billing_cost_source.sql
```

Legacy recurring summary, unmatched-resource, and attribution jobs discover active
sources from `cost_sources`. Their env account IDs are fallback values for
local validation when the registry table is empty. The warehouse daily command
instead requires explicit account IDs and validates each against the registry.

## Warehouse Daily Synchronization

Run the same image command for ordinary AWS or Azure sources:

```bash
cost-insight sync-warehouse-billing-summary --vendor aws \
  --account-id 131464424160 --account-id 296171618728 --dry-run
cost-insight sync-warehouse-billing-summary --vendor azure \
  --account-id aaa5414d-7537-4e24-99bd-a7a841221810 --dry-run
```

Set `COST_INSIGHT_BILLING_BQ_PROJECT` and `COST_INSIGHT_BILLING_BQ_LOCATION`
explicitly. This command also uses that project for source table names:
`raw_aws_billing.cur_line_items` or numeric monthly
`raw_azure_billing.azure_billing_cost_YYYYMM01` tables. Azure uses explicit MCA
physical tables, never a mixed-schema wildcard query. Missing/expiring tables,
inactive/custom/split profiles, non-USD data and missing source days fail closed.
It does not change registry entries or resume legacy importers.

The dedicated F04 profile (`aws_tidb_cloud_f04_v1`, account `380838443567`)
can also use this command **after** the guarded source-route migration. It runs
separately, retaining the exact `prod-us-west-2-f04` tag boundary and its own
failure latch; it is never an account-wide ordinary AWS import. Complete F04
queries use a separately reviewed fixed **64 GiB/query** cap and billing-month
splitting, while ordinary AWS uses **4 GiB/query** and Azure retains **2 GiB/query**.
F04-only historical repairs
accept `--start-date` and `--end-date` for 1..5 inclusive days, with both bounds
required and no skipped backlog. See the [F04 recovery runbook](docs/f04-warehouse-recovery.md)
for deployment gates, query-cost evidence and batched recovery instructions.

For each explicitly requested account, discover the latest actual usage date
not later than UTC yesterday, then reread its trailing **five days** sequentially.
Discovery is limited to 14 days and rejects a source more than seven days old.
Every query is dry-run first with a fixed per-query cap (**4 GiB for ordinary
AWS**, **2 GiB for Azure**, or the separate F04 cap above) and finite timeouts;
source metadata must remain stable. Ordinary AWS's five-day usage window can
span two monthly CUR partitions; the larger cap does not widen that window or
change the query, account scope, or monetary calculations. Canonical hash collisions are
merged before exact account/billing-partition/day replacement. All source
windows for eligible accounts are validated before facts are written. An ordinary
AWS account's registry/source/preflight or write failure does not prevent other
requested accounts from completing; a changed or unverifiable **shared source
snapshot**, including a source query's own metadata guards, still stops all
pending reads/writes. Each day then refreshes
attribution and verifies the active native publication conserves all four
monetary fields. Other accounts, sibling days and unqueried partitions remain
untouched. Recent billing dates remain provisional; revisions older than five
days require a separately reviewed repair rather than a wider automatic scan.

`--dry-run` performs source reads and database SELECTs only, including no job-state
writes. Removing it enables writes **inside GKE only**. Ordinary AWS progress and
errors use `sync_aws_warehouse_daily:aws:<account_id>`; Azure keeps
`sync_azure_warehouse_daily`, and F04 keeps `sync_aws_f04_warehouse_daily`.
Under the [checkpoint recovery and ownership rules](docs/warehouse-resume-operations.md#automatic-recovery),
the next invocation can resume an account's validated checkpoint in its original
unfinished window, never silently skip it. An unverified failed or
live/unknown running account blocks only itself. Multi-account CLI output includes
per-account status/error/progress even after a shared snapshot abort, and any
account failure returns a nonzero exit.
There is no concurrent execution or whole-pipeline retry within an invocation.

Before ordinary AWS uses account keys, it atomically fences the old singleton as
`account_scoped`, which old workers cannot acquire. A legacy running owner must
first be proven stopped using the same Kubernetes proof and database recheck as
checkpoint recovery. A valid, attributable failed/interrupted singleton is split
without losing any account's saved window or completed days; completion still
requires native-publication verification. The original singleton evidence/error
is retained. Multi-account legacy failures without a valid write-phase
`current_account_day`, malformed scope/checkpoints, or overlapping old/new state
fail closed **globally** before source reads or fact writes and require operator
inspection. Do not clear the fence/latches or run an old-key worker to bypass them.
After the fence is set, rolling back the image alone cannot restore ordinary AWS
writes: the previous image cannot acquire `sync_aws_warehouse_daily`. Keep an
account-scoped image for writes unless an operator explicitly approves a rollback
plan that reconciles the saved account checkpoints.
For diagnosis, extend the [resume runbook's query](docs/warehouse-resume-operations.md#scope-changes-and-failed-checkpoints)
with the affected `sync_aws_warehouse_daily:aws:<account_id>` keys; keep the
singleton row in the query to inspect the fence.

Deploy the application image first, validate both dry runs, then switch both ops
CronJobs to this command and remove mounted workers. Preserve legacy-source holds
and avoid overlapping old/new writers during the switch.

## Billing Summary Pipeline

The refined pipeline avoids scanning resource-level billing export columns for
regular dashboard summaries:

```bash
cost-insight sync-gcp-billing-summary \
  --export-partition-start 2026-05-17 \
  --export-partition-end 2026-05-23
```

Azure summary import uses the same `cost_bq_export_summary_daily` table:

```bash
cost-insight sync-azure-billing-summary \
  --account-id aaa5414d-7537-4e24-99bd-a7a841221810 \
  --export-partition-start 2026-04-01 \
  --export-partition-end 2026-04-05
```

Use `--account-id` to import one subscription; omitting it imports both registered
subscriptions. `--replace-existing-partitions` requires explicit partition bounds,
and scoped replacement additionally requires `--replace-usage-start-date`,
`--replace-usage-end-date`, and a single export partition. Each explicit request
may span at most five calendar days.

Alibaba Cloud summary import uses the same `cost_bq_export_summary_daily` table:

```bash
cost-insight sync-alibaba-billing-summary \
  --account-id 5028760335873601 \
  --export-partition-start 2026-08-01 \
  --export-partition-end 2026-08-31 \
  --earliest-usage-date 2026-08-01
```

The importer selects `owner_account_id`, preserves `partition_date` as the export
partition independently from `DATE(usage_start_time)`, and maps the Alibaba gross
amount to `list_cost`. See [Alibaba billing import design](docs/alibaba-billing-import-design.md)
for all dimensions and amount mappings.

Tencent organization billing import uses page checkpoints and preserves invoice CNY:

```bash
cost-insight sync-tencent-billing-summary \
  --bill-day-start 2026-09-13 \
  --bill-day-end 2026-09-13 \
  --dry-run
```

For the configured Tencent CI account's coordinated scheduled import and recovery:

```bash
cost-insight sync-tencent-billing-summary --daily-attribution
```

This imports D+3 `BillDay` partitions and retries persisted attribution/publication work, even
without newly changed raw dates. See [scheduled recovery](docs/scheduled-import-recovery.md) for
activation, manual-mode boundaries, rollback and existing gaps; see
[Tencent billing import design](docs/tencent-billing-import-design.md) for D+5 and month close.

For an explicitly scoped manual allocation/repair only (not after the coordinated command),
use the existing allocator below. Only historical scopes lacking stable ProductCode metadata in
`vendor_tags_json` or billing-time `project` (falling back to `service`) need a separately approved
raw reimport first; otherwise reuse completed raw input. Allocation preserves each cloud
service and Project, and resource serving projects the daily build weights back onto the
original Tencent resource IDs and labels.

```bash
cost-insight allocate-tencent-ci-cost --start-date 2026-09-13 --end-date 2026-09-13
```

AWS summary import uses the same `cost_bq_export_summary_daily` table:

```bash
cost-insight sync-aws-billing-summary \
  --export-partition-start 2026-05-01 \
  --export-partition-end 2026-05-01
```

After summary rows are imported, refresh attribution from the summary table:

```bash
cost-insight refresh-cost-attribution-from-summary \
  --start-date 2026-05-17 \
  --end-date 2026-05-23 \
  --split-by-day
```

### AWS reconciliation canary

`validate-aws-reconciliation` is a read-only check: it only issues AWS Cost
Explorer, BigQuery, and TiDB `SELECT` requests. It neither runs imports nor
updates job state. It compares the CE `UnblendedCost` stream (Usage and
SavingsPlanCoveredUsage) with the AWS raw export, summary, and attribution
facts after independently rounding each amount to cents.

```bash
cost-insight validate-aws-reconciliation \
  --start-date 2026-08-10 \
  --end-date 2026-08-11 \
  --account-id 296171618728 \
  --tenant 1372813089209272198
```

The caller must use AWS credentials for the payer/management account and have
read access to Cost Explorer; the source table and schema version are read from
`cost_sources` when registered. Cost Explorer uses `us-east-1` by default; pass
`--aws-region` when your AWS setup requires another region. Set
`--tenant-tag-key` if Cost Explorer uses a cost-allocation tag name other than
`tenant`.

Resource-level investigation data is imported separately for a stable usage
week:

```bash
cost-insight sync-gcp-unmatched-resources \
  --usage-start-date 2026-05-17 \
  --usage-end-date 2026-05-23
```

At first native GKE cutover, re-import each affected export partition with
`sync-gcp-billing-summary --replace-existing-partitions`; Kubernetes dimensions
change GKE source hashes, so ordinary upsert is not sufficient. After the
detailed billing export has settled, synchronize native GKE Cost Allocation
residuals. Provider-assigned workload costs pass through unchanged;
idle and system-overhead residuals use direct workload list-cost shares within
the same day, project, cluster, SKU, and component. Unsupported or unknown
residuals remain visible and unallocated.

```bash
cost-insight sync-gcp-kubernetes-workload-allocations \
  --usage-start-date 2026-05-17 \
  --usage-end-date 2026-05-23
```

For a usage-date-bounded historical repair, replace one GCP export partition at
one time. The scoped replacement preserves rows in that partition outside the
requested usage range. BigQuery export partitions may contain late rows for
older usage dates, so the usage range is intentionally independent from the
export partition date:

```bash
cost-insight sync-gcp-billing-summary \
  --account-id pingcap-testing-account \
  --export-partition-start 2026-08-25 \
  --export-partition-end 2026-08-25 \
  --earliest-usage-date 2026-07-01 \
  --replace-existing-partitions \
  --replace-usage-start-date 2026-07-01 \
  --replace-usage-end-date 2026-08-24
```

The derived Kubernetes/EQ allocation perspectives are retired. Dashboard cost
queries use native attribution, and resource drilldown uses only the native
resource-serving projection. After removing the old writer schedule and
deploying a binary without its CLI, apply
`sql/026_retire_materialized_cost_allocations.sql` to drop the unused
`cost_allocation_daily` and `cost_allocation_publication` tables.

AWS unmatched resources use the same investigation table. Successful resource imports and
attribution refreshes automatically republish their affected source/date resource-serving
windows; `materialize-resource-serving` remains available for standalone repair/backfill.
Complete `aws_split_cost_v1` summary syncs also attempt to replace resource details
for the same source, export partitions, and touched usage dates before returning.
This keeps QA resource drilldown aligned with daily billing instead of waiting for
the weekly resource job. Detail-refresh failures are logged without failing the
summary command, so the scheduled attribution refresh can still publish current
costs. Failed details can be retried by a later complete summary sync or an explicit
`sync-aws-unmatched-resources --replace-existing-dates` repair.
Limited/partition-replacement runs do not trigger this replacement; dry-runs retain
their existing no-follow-up behavior. The scheduled attribution refresh must still
run after the summary command succeeds to publish current costs.

This adds a resource-level BigQuery scan of the same overlap partitions (one billing
month by default, two with `COST_INSIGHT_AWS_EXPORT_OVERLAP_MONTHS=2`) and rewrites
resource serving for every touched day, not just recent days. Shortening only the
detail window while replacing older summary dates would break source-hash/lineage
parity; reducing this work requires narrowing the summary replacement window too.

```bash
cost-insight sync-aws-unmatched-resources \
  --usage-start-date 2026-05-17 \
  --usage-end-date 2026-05-23
```

See [docs/bigquery-cost-optimization-design.md](docs/bigquery-cost-optimization-design.md)
for the detailed table design, query shapes, and cost estimates.

## GCS Bazel Cache Cleanup

Summarize one day of access logs into BigQuery object last-seen tables:

```bash
cost-insight sync-gcs-cache-last-seen --run-date 2026-06-08
```

Bootstrap the current last-seen table from the historical audit-log window in
one scan:

```bash
cost-insight bootstrap-gcs-cache-last-seen --start-date 2026-05-25 --end-date 2026-06-09
```

This command rebuilds `gcs_cache_object_last_seen_current` directly from the
raw audit-log window. It is intended for one-time historical seeding before the
daily incremental sync continues.

Validate the query shape without writing BigQuery summary tables:

```bash
cost-insight sync-gcs-cache-last-seen --run-date 2026-06-08 --dry-run
```

Build an index-based dry-run candidate report from the current last-seen table:

```bash
cost-insight cleanup-gcs-cache --mode dry-run --execute-kind cas-from-index
```

The dry-run report does not run the post-delete catch-up or live `by_ac`
recheck used by delete mode, so the CAS delete candidate count is an upper
bound. A real delete may block additional CAS if newly indexed AC refs appear
before the manifest is exported.

Override retention windows during validation:

```bash
cost-insight cleanup-gcs-cache \
  --mode dry-run \
  --ac-retention-days 14 \
  --cas-retention-days 21 \
  --safety-buffer-days 1
```

Run a real-delete steady-state canary with `500 ac + 500 cas`:

```bash
cost-insight cleanup-gcs-cache \
  --mode delete \
  --execute-kind cas-from-index \
  --max-delete-objects 500
```

Run a real-delete CAS cleanup wave with an explicit hard cap. The job performs
one full `by_cas` rebuild, prefers orphan CAS, only expands linked ACs when the
orphan backlog no longer fills the CAS budget, and rechecks live `by_ac`
references before exporting the CAS delete manifest:

```bash
cost-insight cleanup-gcs-cache \
  --mode delete \
  --execute-kind cas-from-index \
  --max-delete-objects 10000000 \
  --max-delete-ac-objects 100000
```
