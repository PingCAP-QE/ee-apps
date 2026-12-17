# Public CI/QA billing: frozen-day import and recovery

`pub_ci_qa_usd_v1` is **opt-in**, not production cutover approval. Migration `032`
does not activate registry rows or schedule a rebuild. Production scope, source
completeness, backups, maintenance and rollback require separate approval.

## Source and amount contract

Only the four `{vendor}_resource_daily_cost` views in
`warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost`, location `us-west1`, are accepted:

| Vendor | Migration accounts |
| --- | --- |
| GCP | `pingcap-testing-account`, `qa-infra-dev`, `gcp-qa-system-testing-dev`, `qa-kernel-test`, `gcp-qa-dbaas-dev` |
| AWS | `131464424160`, `296171618728`, `380838443567` (F04 only), `676546228356`, `986330900858` |
| Azure | `aaa5414d-7537-4e24-99bd-a7a841221810`, `abd27163-b965-4217-8cba-2a4c799579fe` |
| Alibaba | `5028760335873601` |

- F04 requires `account_id=380838443567 AND tag_used_by=prod-us-west-2-f04`;
  conflicting raw usedby aliases are rejected, not overridden.
- Source `list_price_usd` becomes USD `list_cost`, rounded once to nine decimal
  places with `ROUND_HALF_UP`. Effective cost, credits and net cost stay NULL.
  Original input is used only in temporary memory for validation and the input
  digest, never persisted in facts, labels, state, logs or a replacement snapshot.
  Online rows retain the existing business dimensions/labels and source identity
  hashes, not a recoverable original bill or unrounded amounts. Empty payer metadata
  stays NULL online. Zero/negative and unidentified-resource charges remain.
- `billing_cutover_usage_date=2026-12-01` does not replace historical
  `source_available_from`; this importer refuses earlier usage days. GCP reuses
  existing raw-label GKE classification, including non-NULL empty workloads,
  without allocating the price again.
- **AWS `946646677266` is not migrating.** Keep its
  `pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost` /
  `aws_split_cost_v1` registration without a public cutover date, original amounts,
  allocations, history and checkpoints. Keep its
  `sync-aws-billing-summary --account-id 946646677266 --daily-attribution` chain
  and monitoring enabled. Public scope/query/CLI/import/inspection reject it,
  including forged frozen objects. The three-NULL rule does not apply to it.
  Tencent also remains unchanged.

Backups, DELETEs, rebuilds, writer drains, registry restores and rollbacks must
use the exact 13-account manifest, never whole shared tables or all AWS accounts.
For 7266, Dashboard's existing `accountwide_diagnostic_only` is not a split-detail
completeness check or exclusion: local stale/missing data and attribution gaps
still alert; ordinary/public Jobs cannot defer them as `processing`. A mistaken
public registration reports `invalid_registry` even under exclusions or active
Jobs; monitoring neither reads its public view nor auto-repairs its registration.

## Shanghai T-3 daily billing (new days only)

After the exact public registry and historical migration are complete, schedule
one explicit account per invocation:

```sh
cost-insight sync-public-billing-daily --vendor gcp --account-id qa-kernel-test --enable-pub-billing
```

The daily allowlist is narrower than the manual migration list above:

| Vendor | Daily accounts |
| --- | --- |
| GCP | `pingcap-testing-account`, `qa-infra-dev`, `gcp-qa-system-testing-dev`, `qa-kernel-test`, `gcp-qa-dbaas-dev` |
| AWS | `131464424160`, `676546228356`, `986330900858`, `380838443567` (**F04 only**) |
| Azure | Dev `aaa5414d-7537-4e24-99bd-a7a841221810` only |
| Alibaba | `5028760335873601` |

Never discover all active accounts or include AWS `296171618728`/`946646677266`,
Azure Prod or Tencent in this daily command. Both discovery and fact queries for
F04 require the exact account and `tag_used_by=prod-us-west-2-f04`; conflicting
usedby aliases still fail. Labels, GKE classification, TCMS rules and monetary
semantics are unchanged: USD list, with effective/credit/net remaining NULL.

All eleven accounts append consecutive missing **usage dates** from December 1,
2026 through **Asia/Shanghai today minus three days**, inclusive. Completed manual
historical bindings are accepted only with intact identity/digest, succeeded
status, no queue and their exact active native pointer. Do not select dates from
MAX(usage_date), replay completed days or use the legacy export overlap. With
December 1–14 published, December 16 has target December 13 without regressing
anything; December 17 has no due day; December 18 first imports December 15.
A run with no due day does not even construct a BigQuery client. The application
owns attribution and native publication; do not run a second generic refresh.

`sync-alibaba-public-daily --account-id 5028760335873601 --enable-pub-billing`
remains a compatibility command, now using the same T-3 cutoff. Its existing
`alibaba-public-daily-t2-v1` owner/authorization identity deliberately remains
unchanged: existing pending bindings resume without rewriting their digest,
revision, queue generation or publication version. Other accounts use
`public-billing-daily-t3-v1`. A foreign/manual pending binding is not adopted.

Use existing configuration: `COST_INSIGHT_BILLING_BQ_PROJECT=warehouse-f80fbbe8e8`,
`COST_INSIGHT_BILLING_BQ_LOCATION=us-west1`, existing workload identity and database
secret. AWS/Azure must pass the existing `COST_INSIGHT_TCMS_ALLOCATION_TABLE`
(default `tcms_cost.resource_allocation`); its identity and actual lookup content
are bound and rechecked. Missing/invalid configuration or changed lookup input
must fail, never silently fall back to generic attribution. No manifest or raw
billing file is read or written by either daily command; errors print only their
exception type, not SDK/SQL payloads.

Discovery and facts share one per-invocation `QueryBudget`: **2 GiB total scan**,
150,000 cumulative rows, 256 MiB canonical input, 100,000 rows per query/day and
120 seconds per query. All queries retain dry-run admission, actual-byte/count
validation and cancellation guards. Only F04 gets a **640 MiB/query** ceiling:
its observed single-day dry scan of 535,328,568 bytes is too close to 512 MiB.
Other accounts retain 512 MiB/query. Discovery consumes the same cumulative
budget as facts, including during multi-day catch-up. Exhaustion fails the run;
previously completed days stay complete and the next invocation resumes at the
first unfinished day. A partial run is not whole-backlog success.

This is standing first-import authority, not historical replacement authority.
T-3 is an operational cutoff, not warehouse finality. Each due day discovers all
currently visible billing months and counts, then reads those partitions and
requires every count to match. These two queries are not one BigQuery snapshot;
a new period added after discovery is outside that run's scope. Late historical
additions need separate reviewed correction. Empty/failed/incomplete reads do
not advance progress. The first failure stops the invocation; a matching owned
pending day resumes under the original binding. Input/period/config/lookup,
queue, owner, integrity or pointer drift stops instead of clearing checkpoints.

For empty old days of **GCP pingcap-testing-account only**, after proving the
serving domain is native-only, the MySQL path uses the existing group/date index
for at most 127 non-NULL groups plus NULL. Ordered group enumeration is read-only;
only existence checks for the exact vendor/account/usage_date acquire requested
row locks. All native versions count as potential orphans. Excess domains fail
closed. Other accounts, SQLite and unproven/mixed basis domains keep their prior
checks; attribution/publication orphan rejection and registry/day writer fencing
remain intact. There is no production SQL event hook or new index/table.

Preparing this CLI does not enable schedules, release historical holds, clear
legacy owners or change shared/automatic-recovery jobs. Merge, image publication
and production rollout retain their separate approval and acceptance gates. The
manual frozen-manifest procedure below remains separate.

## Current resource serving: new public days only

`COST_RESOURCE_SERVING_MODE` still defaults to `old`. In explicit `new` mode,
public daily and frozen-manifest imports may publish **new empty account-days**
through the current protocol. The 11-account Shanghai T-3 daily policy, 13-account
manual allowlist, Alibaba compatibility owner, F04 tag restriction, TCMS inputs,
cutover and shared query budgets above are unchanged. This is not a rollout flag
recommendation or permission to migrate historical data.

S and D are registered, written and completed on the same connection and source
transaction as the public binding/queue. D=0 is a completed detail input, not a
no-detail exemption. Attribution and every current write phase retain the exact
public binding/lookup/queue guards under the current window lock. The final
transaction validates the actual current business set and USD/strict-NULL
contract, writes the completion certificate, records the public receipt, and
acknowledges exactly the bound queue generation. A failed phase cannot leave a
false complete receipt. Current rows remain empty/partially readable during a
refresh; the certificate is **not** an online read gate.

A pending retry must use the same serving protocol, frozen input, periods,
lookup and public binding. A current writer with an unresolved live lease needs
`resource-current --windows windows.json --action recover-writer --expected-run RUN
--expected-epoch EPOCH`, using the exact run **and epoch** from the window control;
a run ID can be reused by a later epoch. Input recovery uses `--action recover-input
--input-kind S|D|A --expected-token TOKEN` instead. Each recovery validates its
target under the window lock. Completed inputs (including S/D of a pending public
binding) and succeeded writers are no-ops, never certificate/receipt revocations;
only unresolved attempts may be fenced. Do not clear state or manufacture a new
binding. Replay of a completed explicit input checks
its actual output/certificate and exact receipt before returning. A newer queue,
changed input or damaged receipt is not a successful replay.

Daily continuity verifies historical old completions against their old pointer
and skips them without rewriting, querying their warehouse source or creating
current rows/certificates. Current history uses bounded batches of control and
certificate metadata (100,000-row limits), not a per-day resource-table scan.
The latest-integrity consumer checks the actual latest current set plus its
public receipt/ACK; it does not fall back to old outputs. Pending protocol
mismatches and unowned attribution queues fail before daily source discovery.

In `new` mode, `predecessor` and `legacy_snapshot` authority is rejected: this
implementation does not authorize corrections, overwrites, historical conversion
or adoption of orphan current rows/certificates/control. Old-mode manual
replacement behavior remains unchanged. Old history does not become visible in
current just because the daily importer can append new days; historical migration
requires its separately approved job and consumer/cutover plan.

Migration `034_create_resource_serving_current.sql` defines current `resource_id`
as `VARCHAR(1024)` to preserve the public source contract without truncation.
ID-only display identity retains its existing 512-character restriction. New-only
installations need not create old serving/publication tables; when old tables
exist, orphan, non-native and F04 all-version checks still apply. `CREATE TABLE IF
NOT EXISTS` does not widen an already-created 512-column table: inspect its schema
and obtain separate authorization for any forward DDL before enabling writers.
No migration, schedule, API mode or production state is changed by this code.

## Explicit input and replacement authority

Run `sync-pub-ci-qa-billing` with `--manifest`, matching `--vendor`, `--account-id`
and `--usage-date`, and `--enable-pub-billing` (default off). The registry must be
active with the exact public view/profile/cutover. There is no automatic discovery
or registry update. `config/pub-ci-qa-manifest.json.example` is incomplete and
**does not grant authority**.

The manifest binds the caller-provided read-only input file for this attempt and
its SHA-256, known revision, complete expected billing-period set, input digest,
`owner`, `run_id`, `lookup_digest`, and explicit `authority.authorization_id` /
`complete_day`. The importer does not archive original bills or require a permanent
raw archive. The order-independent input digest remains sensitive to every original
field and its full precision; private in-memory input rebuilds the mutable summary
and detail projections before database access, rather than trusting a self-reported
hash. Original input is excluded from frozen-object repr and SQL bindings.
A completed SELECT alone grants no DELETE authority: empty, truncated,
missing-period or unknown-revision input cannot replace a day. Azure no-row
observations remain `observed_empty`/`no_data_unknown`, not zero-cost evidence.
`local_fixture` authority works only with SQLite or the explicitly isolated
loopback implementation-test target, never as production authority.

`fetch_billing_day` supports bounded collection with a shared `QueryBudget`:
dry-run then one SELECT, server scan cap bounded by both per-query and remaining
budget, full paging, row/deadline checks and canonical UTF-8 budgeting **before
encoding**. Defaults are 512 MiB/query, 2 GiB cumulative scan, 256 MiB canonical
input, 100,000 rows/day, 150,000 cumulative rows and 120 seconds/query. Unknown or
failed results stop that budget; there is no raw fallback. A frozen manifest file
is also bounded to 256 MiB. These limits do not authorize external queries or
prove a complete billing period.

Freeze actual roster/group/PVC/TCMS inputs with
`reference_digest(connection, scope, tcms_table)`; guarded transactions recheck
them using existing matching rules. AWS/Azure require an explicit nonempty
`tcms_allocation_table`. Missing configuration, invalid identifiers/columns or a
changed lookup digest reject replacement before facts change. Correct a first
import's configuration and retry without clearing state; changed lookup inputs
require a new authorized binding, not a pending-run resume.

## First legacy replacement: approve the actual old snapshot

Old `export_partition_date` is **not** the new billing period: daily GCP/Alibaba
export partitions and month-start warehouse partitions may coexist. Summary and
detail can have different partition sets. Do not normalize old dates or use the
new period list as old deletion authority.

After final schema, backup/restore rehearsal and writer drain, capture evidence
in one separately approved consistent read-only snapshot:

```python
from datetime import date
from cost_insight.jobs.sync_pub_ci_qa_billing import inspect_legacy_billing_day
from cost_insight.sources.pub_ci_qa_billing_export import BillingScope, canonical_json

scope = BillingScope("gcp", "pingcap-testing-account", date(2026, 12, 11),
                     (date(2026, 12, 1),))  # New periods, not old export days.
# connection comes from the separately approved read-only snapshot procedure.
print(canonical_json(inspect_legacy_billing_day(connection, scope)))
```

The SELECT-only result contains vendor/account/day and, separately for summary
and detail, actual partitions, count and row-set SHA-256. Each persisted row is
canonical JSON (sorted keys, compact separators, UTF-8, Decimal/date strings),
hashed separately; the sorted list of row hashes is canonical-JSON encoded and
hashed. Multiplicity and **all columns**, including IDs, timestamps, old amounts,
NULLs and labels, count. Use all columns actually present in the old schema;
`032` adds only the cutover date and lineage index, not a raw-input column.
Record the driver/tool version and final recovery point, approve the result as
`authority.legacy_snapshot`, then store the
whole immutable manifest and its SHA-256 in the approved change record. Inspection
does not authorize itself, write a manifest, activate a source or prove bill completeness.

Immediately before DELETE, the transaction locks/re-reads both fact tables and
compares the approved scope/partitions/count/content. Known GCP NULL or
`gke_cost_allocation_v1` summaries and other migration vendors' NULL legacy
profiles are accepted; unknown/L4/mixed profiles are not. Detail
has no profile column: `(export_partition_date, source_summary_row_hash)` must
resolve to a summary in this exact account/day. Drift, omitted partitions or
unknown lineage cause zero DELETEs. An approved empty snapshot rejects later
arrivals. Without a snapshot, both fact tables must be empty with no orphan
attribution/serving/publication outputs. Nonempty old facts always require approval.

F04 summary and **all** native serving versions require positive F04 tags. Detail
and attribution require valid summary lineage with no conflicting usedby alias;
empty child labels may inherit only through a proven parent. An unprovable active
version or non-native publication dependency blocks replacement, not broadens it.

## Transactions, corrections and recovery

One source transaction replaces the authorized whole day, writes summary/detail,
invalidates native publication, enqueues a unique stamp and persists the binding.
Existing attribution and native materialization run under the same registry,
lookup, owner/run/input fence. Publication, completion and acknowledgement of
that exact queue stamp commit together. Legacy writers are fenced at cutover,
including the initial bounded-detail DELETE and every later write transaction;
generic discovery skips public sources and the legacy queue drain leaves their
work pending. These guards do **not** stop old binaries that lack them.

- **Resume / unknown COMMIT ACK:** retain read isolation and reconcile the same
  manifest, owner/run/input, state, queue and pointer. Re-provide the same input
  matching both file SHA-256 and input digest; stop if it is unavailable or changed.
  TiDB cannot reconstruct the unrounded original bill. Reuse the original binding
  and legacy snapshot, without comparing that snapshot to already committed L4
  rows. An exception is not proof of rollback. Never clear failed state, replace
  a pending binding or invent a new run/job key to bypass ownership. Overlapping
  failed/running legacy owners block admission; utilization/GCS state does not.
- **Correction:** supply a new complete revision/period/input authority and the
  full predecessor binding digest; omit/null `legacy_snapshot`. All predecessor
  fields and SHA-256/version must be intact; completed state must remain
  `succeeded`/`complete`, own the current native pointer and have no newer queue.
  Existing rows must have L4 profiles, valid lineage and covered periods. Missing
  or damaged state is not first-import authority. A correction may authorize new
  lookups; a same-input resume must retain the original ones.
- **Production window:** separately approve dated scope, source completeness,
  backup/restore rehearsal, all writers/old-binary drain, maintenance and rollback.
  Old-partition approval digests and recoverable old-fact backups remain mandatory;
  these protect replacement/restore and are separate from original source bills.
  `032` is forward-only: after partial DDL failure inspect actual columns/indexes
  and resume only unapplied statements; never blindly rerun or assume DDL/data
  transaction atomicity. Restore all affected facts/versions/pointers/state/config
  together, excluding 7266, and verify before reopening readers.

Default-off `CI_DASHBOARD_COST_MAINTENANCE` returns 503/no-store for all cost/weekly
routes before business SQL and makes AWS billing metadata unavailable before its
first SQL. It globally isolates reads, including Tencent/7266 cost display, but
does not stop collectors or ordinary CI APIs. Isolate **all** API instances and
in-flight readers before replacement; a local TestClient pass cannot prove drain.
Local tests do not establish full-period completeness, independent public prices,
real employee coverage, production restore safety, TiKV/HA, historical scale or
accepted rounding residuals. Missing-net display remains deferred; never invent
net values to hide it.
