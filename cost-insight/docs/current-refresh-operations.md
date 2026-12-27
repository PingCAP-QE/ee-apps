# Change-driven current cost refresh

## Scope and safety

This applies only with `COST_RESOURCE_SERVING_MODE=new`. `old` keeps its existing
import, attribution and publication paths. There are no new tables or services.
The supported scheduled producers are ordinary AWS split daily, Tencent daily,
AWS unmatched detail, and the existing public daily producers. It does not enable
suspended source jobs or change organization, Build, allocation, currency or day
semantics. Organization/Build-only changes still require explicit attribution
repair; billing-triggered attribution uses the existing lookups.

**This document is not authorization to deploy, change CronJobs, migrate/reverse
historical data, or run a production repair.** Old binaries do not honor the W
fence: deployment and writer isolation remain separate operational requirements.

## Recurring recovery instead of a 31-day rebuild

Use the following command for pending work instead of rebuilding 31 days.
Source replay needs the selected providers' configuration and access, not just
DB access. This change does not modify any deployed CronJob.

```sh
COST_RESOURCE_SERVING_MODE=new cost-insight recover-current-costs --limit 100
```

Optional `--vendor aws|tencent --account-id ACCOUNT` narrows ordinary recovery.
There is no date cutoff: an old incomplete D-only window is discoverable without
an attribution queue. `--limit` bounds attempted incomplete obligations per
invocation, not calendar days. The scanner pages control metadata; it does not
load healthy serving payloads. Healthy controls are still scanned, so metadata
scan cost grows with the number of controls. A returned `completed` count means
successful selected obligations, not a full-history reconciliation or row count.
Original broad source scopes can finish more than one W in one attempt.

Window and orphan scans keep separate continuation cursors in existing
`cost_job_state` rows named `current_refresh_scan:*`, keyed by the exact
vendor/account filter (not by the limit). Both failures and excluded rows advance
the scan. Each invocation continues after its saved key, wraps once, and does not
visit a key twice; work inserted before the key is picked up on wrap. Changing
scope uses a separate cursor and does not reset another scope's progress. Cursor
updates use a revision CAS so a slower concurrent scan cannot rewind progress.
They are scheduling metadata, never input completion or an ACK.

Orphan identity predicates are applied before the query limit, including literal
account characters and account-only filters. At most `--limit` pending queue
metadata rows are inspected per invocation; public queues and queues with a W
also advance this independent cursor, so they cannot pin every future scan. The
window attempt budget remains `--limit`. A zero exit describes the inspected
slice only; it does not assert that uninspected pending queues are absent.

The exit code is nonzero if any selected obligation failed. Failures report a
hashed W and exception class, never raw SQL/billing rows. Protected baseline and
public counts are explicit exclusions, not successful live repairs. A missing
certificate is not repaired by inventing S/D/A completion or an ACK.

The ordinary daily commands also consume these durable obligations even if
today's import fails. They retain a nonzero exit for that import failure; old
independent work can nevertheless finish.

### Earliest unfinished stage

1. Recover an unresolved S/D from its persisted, original source request. A
   partially committed broad scope is never silently reduced to one date.
2. AWS daily persists parent-residual, Kubernetes and D prerequisites on the S
   generation. Their completion is committed with their real writes (or a
   source-backed empty/no-op stage); completed prerequisites are not repeated.
3. If A is missing/unresolved, use its original range and existing attribution
   implementation. A-complete + serving-incomplete runs only serving.
4. Serving-complete + queue-pending verifies the actual publication and performs
   only exact ACK. D-only with no queue publishes without creating an ACK or
   changing the historical ACK receipt.

An active token is not forcibly revoked by this scheduler. Existing input leases,
exact `resource-current --action recover-input|recover-writer` controls and unknown
COMMIT receipt checks still apply. An older unresolved token without a persisted
replay request is reported blocked: rerun its original explicit full-scope source
command; do not fabricate completion or guess its replacement semantics. Pending
legacy queues without a W are reported as `MissingCurrentControl` and retained;
they are not turned into source completion by this command. Public
pending is **never** consumed by the ordinary generic scheduler: the unchanged
`sync-public-billing-daily` / Alibaba wrapper resumes its frozen binding and
lookup, and continues to skip completed days.

## What is a real change?

The source is fully fetched into the existing private spool before admission.
Within W locks, normalized business rows are compared, including row identities,
amounts and NULLs, dimensions, routing/labels, and export-partition scope.
`id`, database timestamps and `source_export_time` alone do not cause a new
source generation. Equal totals/counts do not imply equal input. Duplicate
persisted row identities are rejected rather than treated as a complete source.

- Ordinary upsert compares only returned keys; missing rows never authorize
  deletion or zero. Its existing targeted superseded-identity cleanup remains.
- AWS split complete usage-range replacement can remove/zero only the dates in
  that authoritative range. Sparse changed days are retained individually; an
  unchanged middle day is not re-admitted or re-queued.
  Only ordinary automatic AWS split daily imports may retain an already published day with no pending queue, complete follow-ups and same-generation D when identities, non-money fields and NULLs match and each raw Decimal money difference, per row and per account/usage-day total, is at most `0.0001` in the original currency; ignored observations never rewrite the stored baseline, and explicit repair, recovery, historical admission and other sources remain strict.
- Tencent freezes the complete bill-day partition, including EOF and an exact
  fetched outer-row-count match with the first page's Total, before replacement.
  Missing/mismatched Total stops before admission or deletion. Other bill partitions remain intact, including late orders whose
  FeeBeginTime belongs to an older usage day. D+5 verification rechecks complete
  content for nondecreasing Total in current mode, not only the count. The
  existing smaller-Total/manual-repair policy is retained. A verified partition
  is not polled forever; later explicit source corrections use the same detector.

An equal S whose queue/A/serving is pending retains its S and queue generations;
the obligation consumer continues at the missing stage. A healthy unchanged W
retains its certificate/epoch and does not write A or serving. Source
`rows_seen` still counts fetched rows; AWS/Tencent `rows_written` counts admitted
upsert rows, not deleted rows.

## Historical ordinary baseline admission

A source with no actual change can preserve a protected baseline without taking
ownership; this is logged by hashed W and is not a live-source certificate.
Changed historical input requires an authoritative **whole-W** summary, not just
an incremental upsert or a complete export/bill partition.

Under the same W lock and transaction as S registration, admission validates the
existing `history_snapshot_v1` or `history_snapshot_essd_v2` receipt format,
terminal `protected` writer, full progress/frozen completion, exact pointer and
registry provenance, baseline certificate and actual current bundle. The registry
digest is deliberately exact (including stored registry metadata); a changed
registry receipt remains blocked, not auto-relaxed. Unchanged AWS checks do not
rewrite that registry row. It rejects
public binding/cutover, queue-bearing baselines, copying/unknown/rolled-back
controls, incompatible receipt shapes and changed identities/digests. The v2
format is restricted to its actual Tencent/CNY identity. No boolean `released`,
lease expiry or elapsed time substitutes for these checks.

Acquiring W drains in-flight copying transactions. Both historical workers
require the exact old snapshot control before every later write; changing to
live and advancing its fence makes those late attempts fail. Provenance is
retained. S starts from the real frozen source; A, certificate and ACK are not
manufactured. Until real completion, existing baseline rows may remain visible
as pending, consistent with the existing reader contract (not atomic old/new
visibility).

Tencent native bill-day input is not whole-usage-day EOF: one usage day can span
multiple bill partitions. The Tencent CI entrypoint can compose an explicitly
accepted loaded baseline with a new complete BillDay, as described below. Other
protected windows remain blocked. This does not migrate rolling windows or
reconstruct missing historical source payloads.

### Tencent CI: explicitly accepted loaded observations

A separately authorized operator may supply a read-only JSON file through
`COST_INSIGHT_TENCENT_LOADED_BASE_EVIDENCE`. This is **not** a release switch or
automatic approval of arbitrary inventory. Only an actually changed protected W
listed in the file can take ownership, and the unchanged strict baseline
admission above must still pass. For that takeover, no file, an unreadable file,
a different account/W, changed control or changed loaded business content fails
closed before any raw write. The existing exact full-business comparison comes
first: an unchanged protected W remains byte-for-byte protected, needs no file
or admission, and is neither registered nor queued. In particular, D+5 replays
of completed BillDays can preserve their unchanged protected usage days while a
different live W changes; no unsupported historical W is thereby released.
No production account, payload or evidence file belongs in Git.

The approved contract is a vector of existing loaded partition versions, not a
single cloud timestamp or the latest provider content. Historical evidence has
explicit levels: `historical_eof_count` means independently verified historical
short-page completion and matching complete-partition count;
`historical_eof_key_amount` additionally means the available historical identity,
amount and PayTime summaries match. **Neither level proves all historical tags
or per-key values have remained unchanged since original import.** The file
accepts the current loaded content and freezes it from now on; it must not be
presented as an original full-payload receipt. The enumerated BillDays are the
accepted horizon, not a MAX watermark or proof of unobserved negative space.

Use the read-only helper `tencent_loaded_partitions.freeze_loaded_window` with
independently reviewed history, not history invented from the current table:

```python
# connection and W are the explicitly authorized read-only production scope.
# history exactly lists the BillDays contributing to W, with independently
# verified complete-partition counts (not just their W-local row counts).
from hashlib import sha256
from cost_insight.jobs.tencent_loaded_partitions import freeze_loaded_window

history = {
    "YYYY-MM-DD": {
        "grade": "historical_eof_count",  # or historical_eof_key_amount
        "completion_ref": "sha256:<reviewed historical completion evidence>",
        "complete_partition_row_count": 123,
    },
}
evidence = {
    "version": 1,
    "vendor": "tencent",
    "account_sha256": sha256(W["account_id"].encode()).hexdigest(),
    "contract": "accepted_loaded_observations_v1",
    "windows": {W["usage_date"]: freeze_loaded_window(connection, W, history)},
}
```

The helper checks the exact history/loaded partition set and complete-partition
counts, then returns control digest, W row count/digest and W-local partition
counts/digests with their provenance. Canonicalization uses every SQL business
column except `id`, `created_at`, `updated_at`, `source_export_time`; four money
columns are fixed nine-decimal strings, JSON is parsed, dates use ISO format and
NULL remains NULL. Each row is hashed with `resource_current.digest`; a snapshot
is the digest of the sorted row-digest list, so order does not matter but duplicate
persisted `(BillDay, source_row_hash)` identities are rejected, including across
usage days. SQL-only absent values are NULL in the digest; unsupported schema
changes must be reviewed rather than silently dropping business columns.

The existing daily importer reads the new BillDay **from offset zero through a
real short-page EOF**, validates first Total against the full outer count and
validates normalized identities before registration. An empty scheduled response
is rejected before DELETE. Only an explicit range's complete authoritative empty
partition with proven old usage membership can remove existing rows; missing
responses or an already empty partition without membership are not completion.

Before the first raw write, one transaction locks the complete old/new usage-day
union, verifies the accepted protected controls and loaded base, and registers S
through strict admission. Its persisted `current_partition_scope` in the original
import job records the full W manifest, retained-base snapshots excluding only
the target BillDay, new full-payload snapshot, candidate snapshots and accepted
history. Each S slot holds that same scope. Raw DELETE/INSERT is restricted to
the target BillDay **and actually changed usage dates**; all other partitions,
IDs and timestamps stay untouched. Each page locks/fences the complete manifest,
checks selected tokens, unchanged-W revisions and job owner/scope. Full raw reads
are only at registration/reentry, comparison and final completion (three passes
per W), not once per API page. First admission additionally counts each accepted
complete historical partition once. For N retained rows and M incoming rows,
full business reads are O(N+M), independent of page count; metadata locks/checks
remain proportional to pages times manifest size.

Final full-candidate readback, actual S completion, pending-attribution generation
and original BillDay checkpoint commit together. Only changed W are enqueued.
The completed import removes the transient checkpoint scope so D+5 can start a
new observation; S retains the original proof. Once W is live, later daily inputs
and recovery do not need the old evidence file. Existing A, native ESSD/current,
certificate and exact ACK are still real separate stages, never fabricated here.

On failure use the existing `recover-current-costs` command or rerun the original
daily import; **do not edit inflight/pending/current state**. Recovery restores the
original full W manifest, obtains all its locks and refetches the entire original
BillDay from zero. Retained base, payload and full candidate must strongly match
before replacing anything or fencing a successor token. A revised provider
payload, changed base, missing/narrowed persisted manifest or superseded owner
stops for explicit manual investigation; never resume a page suffix or switch to
today's schedule. Active unexpired input leases still require the existing exact
token recovery control or lease expiry; this path does not bypass busy leases.
If final COMMIT persisted but its acknowledgement was lost, durable S/queue and
checkpoint state lead recovery directly to missing A/native/ACK without raw
replay. The legacy native pointer is not rewritten; current certificates are
revoked by admission and replaced only by real native publication.

## Explicit repair

Existing explicit source and attribution commands remain available. To repair a
serving payload whose certificate metadata still matches, without recomputing A:

```sh
COST_RESOURCE_SERVING_MODE=new cost-insight materialize-resource-serving \
  --vendor aws --account-id ACCOUNT --start-date YYYY-MM-DD --end-date YYYY-MM-DD \
  --basis native --force
```

`--force` bypasses only the healthy-metadata skip. It does not bypass public,
historical, source-input or writer ownership fences. Use the original source/A
scope if those stages are incomplete. Do not use a rolling date range as the
recurring recovery mechanism.

## Verification

Default pytest/CI collects the new offline entrypoint regressions. Opt-in
`tests/test_current_refresh_tidb.py` requires an exclusively owned, empty loopback
TiDB (`COST_REFRESH_TIDB_URL`), real released DDL and synthetic provider inputs.
It must never point at a shared database or a production tunnel. Local author
verification additionally restricts socket connections to the exact owned TiDB
port and shuts down/removes its temporary unistore after tests. SQLite checks do
not establish TiDB locking/COMMIT semantics; synthetic TiDB checks do not establish
provider completeness, production isolation, scale, or independent review.
`tests/test_tencent_loaded_partitions.py` additionally checks evidence rejection,
full scope/digest recovery, immutable old partitions, authoritative emptiness,
no-op/migration and page-independent read counts. Opt-in
`tests/test_tencent_loaded_partitions_tidb.py` injects real SQL/COMMIT failures and
uses a fresh Python process invoking `recover-current-costs` through the CLI to
finish original S/A, actual new ESSD/current publication and exact ACK; source
payloads remain explicitly synthetic.
