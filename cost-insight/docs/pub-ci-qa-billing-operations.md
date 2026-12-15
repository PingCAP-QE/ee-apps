# Public CI/QA billing: opt-in frozen-day import

This is product support for `pub_ci_qa_usd_v1`, **not a production cutover approval**.
The migration design and its current approval boundaries remain authoritative.
No registry row is activated by migration `032`; no December rebuild runs by default.

## Contract and migration scope

- Only the four dedicated `warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost` views in
  `us-west1` and the fixed 13 accounts below are accepted. F04 requires both its account
  and `tag_used_by=prod-us-west-2-f04`, including conflict checks against raw tags.
- `list_price_usd` becomes USD `list_cost`, quantized once to nine decimal places
  with `ROUND_HALF_UP`. Original Decimal strings, payer metadata, full key/ledger,
  period/date, labels, charge/SKU and resource identities stay in the audit payload.
  Missing payer metadata stays NULL online; its original empty value is retained.
  Effective cost, credits and net cost remain strictly NULL.
- `billing_cutover_usage_date=2026-12-01` is independent of historical
  `source_available_from`. Earlier usage days cannot be imported by this entrypoint.
- GCP consumes the existing raw-label GKE classification, including the old
  non-NULL empty-workload boundary. It does not allocate the price a second time.
- **AWS `946646677266` is not migrating.** It retains the independent
  `pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost` table and
  `aws_split_cost_v1` profile, with no public cutover date. Its existing collection,
  amounts, parent/child/residual allocation, attribution, publication, monitoring,
  history and checkpoints remain unchanged. The public three-NULL amount rule does
  not apply to this legacy account. No public-price contract is awaited for it.
  Scope construction, query, CLI and frozen-input import reject it before source
  input reads or replacement SQL; old or forged frozen objects are also rejected.

The exact public migration identities are:

| Vendor | Accounts |
| --- | --- |
| GCP | `pingcap-testing-account`, `qa-infra-dev`, `gcp-qa-system-testing-dev`, `qa-kernel-test`, `gcp-qa-dbaas-dev` |
| AWS | `131464424160`, `296171618728`, `380838443567` (F04 tag boundary), `676546228356`, `986330900858` |
| Azure | `aaa5414d-7537-4e24-99bd-a7a841221810`, `abd27163-b965-4217-8cba-2a4c799579fe` |
| Alibaba | `5028760335873601` |

Tencent remains unchanged. Do not include 7266 in any December replacement,
rebuild, source activation, writer drain, checkpoint reset or rollback manifest.
Keep its existing `sync-aws-billing-summary --account-id 946646677266
--daily-attribution` chain and monitoring enabled. Backups/restores and DELETEs
for this migration must be scoped to the 13 identities, never whole shared tables
or a registry restore that overwrites 7266. The existing global API maintenance
switch remains global read isolation; it does not stop this legacy collector.

Dashboard freshness retains the existing `accountwide_diagnostic_only` observation
for `aws_split_cost_v1`; this is neither an exclusion nor a new BigQuery split
reader. Local missing/stale data and attribution gaps still alert. Latest integrity
continues checking all legacy amounts and publication. Ordinary warehouse or
public billing Jobs cannot defer 7266 anomalies as `processing`. A mistakenly
registered public profile is an explicit `invalid_registry` failure, including
when exclusion settings or active Jobs would otherwise defer checks. It does not
read the public view for 7266, auto-repair the registry or bypass legacy guards.

## Explicit entrypoint

`sync-pub-ci-qa-billing` requires all of:

- `--manifest <immutable manifest>`;
- `--vendor`, `--account-id`, and `--usage-date`, matching the manifest;
- `--enable-pub-billing` (off unless explicitly supplied);
- an active registry row with the exact public table/profile and cutover date.

See `config/pub-ci-qa-manifest.json.example`. It is deliberately incomplete and
non-authoritative. There is no automatic source discovery or registry update.
The source reader supports bounded collection and a shared cumulative scan/encoding
budget, but current implementation validation uses existing frozen files only;
no additional external queries have been approved.

A completed SELECT is not full-day replacement authority. The caller must provide
known revision, complete expected billing periods, exact input digest, explicit
approval identity and, for a correction, the complete predecessor binding digest.
Empty, truncated, missing-period or unknown-revision input cannot delete a day.
The local-fixture authority is accepted only for SQLite or the explicitly isolated
loopback implementation-test target; it is not a production escape hatch.

Use `reference_digest(connection, scope, tcms_table)` to freeze the existing
roster/group/PVC/TCMS inputs. It hashes inputs; it does not introduce a new matching
algorithm. Those inputs are rechecked in the guarded transactions. AWS/Azure must
explicitly configure a nonempty `tcms_allocation_table`: the source transaction
rejects omission before creating a run state or replacing facts. Existing identifier,
required-column and actual lookup-digest queries also run before replacement DML;
there is no default table. Correct the configuration before retrying the untouched
first import, rather than clearing state. Changed lookup inputs require a new
explicitly authorized binding, not a pending-run resume.

## Legacy export partitions: evidence before approval

For a **first legacy-to-L4 replacement**, old `export_partition_date` is not the
new billing period. GCP/Alibaba can retain several daily export partitions for
one usage day; older warehouse paths can retain month-start partitions. Do not
truncate dates to month starts or use the new billing-period list as old deletion
authority. Summary and detail partition sets may differ and must be bound separately.

Use the SELECT-only helper below on an **already approved read-only connection**
in one consistent database snapshot. The example does not configure credentials,
open a source query, create a file or grant replacement approval:

```python
from datetime import date
from cost_insight.jobs.sync_pub_ci_qa_billing import inspect_legacy_billing_day
from cost_insight.sources.pub_ci_qa_billing_export import BillingScope, canonical_json

scope = BillingScope("gcp", "pingcap-testing-account", date(2026, 12, 11),
                     (date(2026, 12, 1),))  # New complete periods, not old export days.
# connection is supplied by the separately approved read-only snapshot procedure.
print(canonical_json(inspect_legacy_billing_day(connection, scope)))
```

The result records exact vendor/account/usage day and, **for each of summary and
detail**, all actual partitions, row count and row-set SHA-256. Each persisted row
is canonical-JSON encoded (sorted keys, compact separators, UTF-8, Decimal/date
strings), hashed separately, then the sorted list of row hashes is canonical-JSON
encoded and hashed. Multiplicity, old amounts/NULLs, keys, labels, payload column,
IDs and timestamps are included; hashing row hashes avoids retaining a second set
of large serialized payloads. The detail table has no profile column: its
`(export_partition_date, source_summary_row_hash)` must resolve to an old summary
in this exact account/day. Known GCP NULL/`gke_cost_allocation_v1` summaries and
other migration vendors' NULL legacy profiles are accepted; L4/unknown profiles,
L4 payloads and orphan detail lineage are not. This is ownership/drift evidence,
not independent proof that the old or new bill is complete.

Capture and approve evidence **after the final schema and recovery point are
fixed**, with the deployed driver/tool version recorded. In particular, migration
032 adds `source_payload_json`; an earlier `SELECT *` digest will not match even
when all old business values are unchanged. Complete the separately approved
backup/restore rehearsal and writer drain, then freeze the final evidence together
with its approval reference in `authority.legacy_snapshot`. Store the entire
manifest immutably with its SHA-256 in the approved change record. The importer
never calls the inspection helper to auto-authorize its observed rows, never
writes/refreshes a manifest, and never activates a registry row.

Immediately before DELETE, the source transaction locks/re-reads summary and
detail and checks both against that exact approved snapshot. Missing tables or
partitions, wrong scope, changed counts/content (even within the same partition),
new rows, mixed sources or unknown lineage cause **zero DELETEs**. This does not
replace draining old binaries: snapshot/row checks alone cannot prove production
writer isolation. No old facts means explicit evidence has empty partitions and
count zero for both tables; an approved empty snapshot rejects later arrivals.
Without `legacy_snapshot`, admission is allowed only when both fact tables are
currently empty and no attribution/serving/publication output remains. Nonempty
legacy facts always require evidence, including month-start partitions. Orphan
outputs are not an empty day and require a separate reconciliation plan.

A committed first replacement retains the snapshot in its immutable run binding.
Resume/unknown-ACK recovery reuses that same manifest; it must not compare the old
snapshot with already committed L4 rows. An L4 correction instead supplies the
complete predecessor binding, full new periods and source revision, with
`legacy_snapshot` omitted/null. It rechecks existing L4 profiles/lineage and period
coverage; a lost state binding, mixed old/new rows, or reusing a legacy snapshot
cannot authorize a correction. Every nonempty stored binding must have all original
binding fields, a matching full SHA-256 and its matching materialization version.
A completed predecessor must still be `succeeded`/`complete`, own the current
native publication pointer and have no newer daily queue stamp, checked under the
source transaction fence. The new authority must explicitly name that full digest;
missing/null/empty or damaged predecessor data is not first-import authority. An
authorized correction may bind new lookup inputs; it does not require the old
lookup digest to equal the current one. Same-input ACK/resume still uses its original
intact binding.

F04 summary and serving tags retain their strict positive F04 proof. Old detail
and attribution additionally require valid summary lineage and must have no
conflicting value under any supported usedby alias. Empty child labels may inherit
only through that valid parent; an explicit non-F04 child label cannot be overridden
by a matching parent hash. Legacy bounded detail replacement also checks cutover
inside its initial DELETE/publication-invalidation transaction, before committing
any removal; its later batch fences and other target-table behavior are unchanged.
7266 is rejected before inspection as well as before importing.

## Atomicity and recovery

One guarded source transaction replaces the full authorized day across its billing
periods, writes summary and detail (including payload), invalidates native
publication, enqueues a unique stamp and persists the run/input binding. F04 mixed
old tags/lineage, an unprovable active version or another publication basis blocks
replacement rather than broadening deletion.

The existing attribution SQL and native resource materializer run under the same
binding fence. Publication, completion state and acknowledgement of that exact
queue stamp commit together. Old runs cannot invalidate a successor pointer or
acknowledge a newer stamp. The generic legacy daily drain deliberately leaves
public-profile work pending; resume through the same frozen manifest/binding.
Legacy import/repair/follow-up write transactions are fenced at the registry
cutover; generic discovery skips public sources rather than routing them to raw.

After an unknown COMMIT outcome, retain isolation and reconcile the same input,
owner/run, queue stamp and publication. Replay only the same manifest. Do not clear
failed state, replace a pending binding, generate a new run to bypass it, or assume
an exception means rollback. Overlapping known legacy owners block admission;
unrelated utilization/GCS state does not own billing facts.

## Production preconditions remain separate

Before any production change, obtain the separately approved dated scope, complete
source contract/revision/period evidence, backup and restore rehearsal, writer
inventory/drain (including old binaries), maintenance window and rollback plan.
New guards do not stop an already running old binary. Migration `032` is forward-only:
after partial failure inspect actual columns/indexes and resume only unapplied
statements. Do not blindly rerun or combine DDL with a data transaction.

The Dashboard's default-off `CI_DASHBOARD_COST_MAINTENANCE` returns 503/no-store
for all cost/weekly routes before business SQL and makes AWS billing metadata
unavailable before its first SQL. It does not pause collectors or ordinary CI APIs.
All API instances and in-flight readers must be isolated before replacement; a
single local TestClient pass is not evidence of production reader drain.

Local tests do not establish full billing-period completeness, independent public
prices, real employee coverage, production restore safety, TiKV/HA, historical
scale or accepted commercial rounding residuals. Missing-net display remains the
explicitly deferred existing UI behavior; do not manufacture a net value to hide it.
