# Scheduled billing recovery

## Activate after releasing the application image

In `ee-ops/apps/gcp/cost-insight`, pin a released image containing these commands. Replace the **whole** shell command for each CronJob below; do not append another attribution pass. Keep the existing account registry, BigQuery guardrails, schedules, deadlines, `concurrencyPolicy: Forbid` and service accounts. Do not overlap these writers with an ad hoc repair or the old Job during rollout.

| CronJob | Command |
|---|---|
| `cost-insight-sync-gcp-billing-summary` | `cost-insight sync-gcp-daily` |
| `cost-insight-sync-aws-billing-summary` (QA split account only) | `cost-insight sync-aws-billing-summary --account-id 946646677266 --daily-attribution` |
| `cost-insight-sync-tencent-billing-summary` (configured Tencent CI account only) | `cost-insight sync-tencent-billing-summary --daily-attribution` |
| `cost-insight-sync-azure-warehouse-summary` | Existing `sync-warehouse-billing-summary --vendor azure --account-id …`, new image |

The Nov 29 GCP manifest ran `cost-insight sync-gcp-billing-summary` **without flags**, followed by `sync-gcp-kubernetes-workload-allocations` and `refresh-cost-attribution-from-summary --split-by-day` over a shared date range. `sync-gcp-daily` preserves that summary upsert/overlap; it is **not** a substitute for `--replace-existing-partitions`. Compare the actual shell at rollout; stop if the importer or flags differ.

Before activation, inventory all raw-import, allocation and materialization CronJobs/ad hoc Jobs
for the account. Remove any duplicate standalone Tencent allocator schedule from the new daily
path; `concurrencyPolicy: Forbid` on one CronJob does not exclude a different/manual writer.

These are application changes, not a deployment. Switching only the image while retaining the old GCP/AWS/Tencent shell does **not** activate the coordinated pending-day recovery. For Tencent replace the raw-import → JSON `touched_usage_dates` → per-date allocator shell with the single flagged existing command; do not retain or append its old allocation loop. Existing raw-only/manual Tencent, bounded, dry-run, ordinary AWS and F04 commands retain their original scopes.

## How work is admitted and acknowledged

- **GCP:** a successful summary import records every touched usage day alongside its success checkpoint. Process each active project separately, large CI project last. Each day replaces the project's GKE allocations **and their source lineage** together, then refreshes attribution and the active native publication. A transport loss replays only that fenced day, not the whole range. If a project fails, leave its unfinished days pending, try its siblings, then return nonzero. A partial scheduled summary scan resumes from its recorded first export partition rather than advancing past a historical correction. An empty GKE input is normal for a non-GKE project; do not publish over unexplained old allocation facts. For `No GKE billing inputs but previous allocations remain`, compare that day’s source export and both GKE tables. Restore missing summary inputs through the existing scoped repair, or obtain separate approval to reconcile a confirmed source deletion; then rerun the schedule without clearing its marker.
- **AWS split:** queue the *entire* replaced usage range in the same transaction as the summary, including interior days with no replacement rows. Keep the original overlap and resource scans. A detail failure is not a reason to skip the attribution pass, but it **does** fail the scheduled command; inspect the separate detail job state and reconcile the unmatched-resource rows. Attribution completion is not proof the details are complete.
- **Tencent:** admit every completed BillDay partition's actual usage dates in the same transaction as its final raw page and completion checkpoint, including D+5 increased-count replay. Retry/next-day runs drain existing markers even if `touched_usage_dates` is empty; that field still means only newly changed raw dates. Check the active-source registry and existing scheduled/canonical explicit-range raw states before the drain and each date; do not allocate while a known raw scope is running or has an in-flight partition, including a failed manual range awaiting resume. A failed range must also prove `last_completed_bill_day` reaches its requested end, even when it has no in-flight partition: failure between BillDays is not completion. Resume that exact range separately before draining; do not erase its marker or automatically widen the scheduled import. This readiness check is not a lock: preserve the single-account writer constraint, including manual imports. A failed date does not erase siblings. A missing-migration/skipped materializer cannot acknowledge against an old pointer: require one actual published window, its exact active version, and the original pending generation. Month-close mismatch remains nonzero but does not starve safe admitted work after raw completion. Normal generated-private serving writes use at most 1,000 rows/transaction; wide raw JSON keeps its smaller statement batches. No queue table, DDL, new command or repair service is added.
- **AWS detail and publication:** spool the complete split detail input before replacing any day. Each day commits its deletion, all detail batches, native pointer invalidation and completion watermark together. Lost commit acknowledgement checks the owner and watermark before rewinding the spool. Split attribution computes the original TCMS grouping against short, repeatable input snapshots, rejects changed inputs, and checks lineage and all four amounts before one atomic day replacement. The native materialization follows separately. The ID manifest and calculated output are private temporary files: allow writable temporary disk for the day and check `summary_rows`, `staged_rows` and `spool_bytes` in the job log. A single indivisible source-hash group over 1,000 input IDs, insufficient temporary space, or a changed input (including a roster update) fails closed. Do not bypass reconciliation; retry from the pending day after the inputs settle or capacity is restored.
- **Azure:** if post-write verification disconnects, retry the SELECTs on a fresh checkout, not the preceding write. After recovering a checkpoint, the scheduled command discovers at most one more five-day window, and rechecks ownership and source snapshot before publishing. It does not widen a manual repair. If the recovery consumed half the 90-minute deadline, the request covers multiple accounts, or a fresh window would skip intervening days, the command reports `pending_fresh_discovery` or `pending_fresh_window` and exits nonzero. Record the old and eligible end dates; verify the intervening account-days before treating a subsequent fresh import as caught up. A `no_newer_eligible_day` result means the source discovery found no newer usage, not that the source reached yesterday.
- **Pending days:** each pending `cost_job_state` row is scoped to a vendor, account and usage day. A later import renews its generation. Try the newest day first, then older outstanding work in admission order. Remove a marker only after attribution and native publication return successfully, a native version pointer exists for that account/day (including published zero days), and the generation still matches. Tencent additionally requires the exact version returned by its current materializer invocation; existing GCP/AWS callbacks retain their pointer/invalidation protocol. A skipped Tencent materialization does not clear the marker. A crash before acknowledgement leaves the day eligible for replay. A failed AWS day does not stop the remaining attribution days. Pending rows survive the end of an export month. No extra production queue, daemon or DDL is required.

Inspect the pending account/day names and first admission times (database session time zone):

```sql
SELECT job_name, last_started_at
FROM cost_job_state
WHERE last_status = 'pending' AND job_name LIKE 'daily!_attribution:%' ESCAPE '!'
ORDER BY last_started_at, job_name;
```

A date-named Tencent range marker with malformed/non-object watermark state also fails closed.
Inspect and explicitly repair that scope's state before resuming; do not skip or delete an unknown
marker merely to make the coordinator run. Readiness checks never repair corrupted metadata.

Malformed pending generations remain failed for their valid usage day while independent days
continue. An invalid date-named pending marker cannot be represented as a usage date; retain it,
process independent valid siblings, then report a controlled failure requiring state inspection.

This list concerns scheduled **attribution**, not upstream ingestion, detail repair or proof of complete source coverage. An empty queue alone is not an all-clear. Do not clear it by hand or infer completeness from `MAX(usage_date)`. On rollback disable the new commands as well as changing the image. The old image will ignore pending rows; record and reconcile them or drain them after restoring the new image. Do not run old and new writers simultaneously.

## Pre-activation Tencent debt

The new Tencent queue does **not** discover gaps created before activation. Record those exact
account/usage-day scopes and obtain a separate bounded repair/admission authorization; do not
infer repair from an empty queue or trigger an all-history scan. The existing manual
`allocate-tencent-ci-cost --start-date DATE --end-date DATE` can rebuild an explicitly approved
scope, but is not an automatic discovery/admission mechanism.

Follow the rollback precautions above; for Tencent also remove `--daily-attribution` before
restoring an image whose parser does not support it. Do not bypass a native conservation failure.
Neither this document nor an application PR authorizes deployment, data repair, or rollback execution.

## Verify a canary

1. Record the deployed CronJob/Pod image digest, vendor/account, source usage and export dates, and the list of touched/pending days. For Azure distinguish a recovered window from current eligible source usage.
2. For **each** affected account/day and currency, compare the four monetary amounts (list, effective, credit, net) from source controls / summary to attribution. Compare by source hash where available, not only the grand total. Check allocation/detail lineage, including duplicates across billing partitions and mixed empty/nonempty days.
3. Verify the active native publication pointer references the intended version; reconcile its rows and totals, including legitimate fallback and provider-specific adjustments. For AWS compare resource detail counts and source-hash coverage independently. For GCP verify GKE allocation/source tables as well as the attribution ledger.
4. Check job exit status, remaining pending days, elapsed read/transaction time and TiDB resource consumption. A transport retry is bounded; a validation mismatch, stale snapshot or server resource limit is not permission to publish partial results. If faults recur, correlate the UTC timestamps, stage, SQL digest and connection ID (when available) with the DB/gateway provider; don't raise blanket retry limits.
