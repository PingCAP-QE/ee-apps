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
multiple bill partitions. A changed protected Tencent W therefore remains
blocked with a reported source conflict unless a separately validated complete-W
input path is supplied. This release does **not** infer that proof from raw table
non-emptiness, source counts or a release flag, and does not implement a historical
Tencent raw reconstruction. It does not migrate the 420 rolling windows.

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
