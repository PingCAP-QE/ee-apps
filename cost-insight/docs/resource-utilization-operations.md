# Tencent utilization V3: opt-in operations

Implementation: [V3 design](resource-utilization-design-v3.md). The initial version
uses only Tencent billing detail reads for discovery; importing discovery evidence
from Cost Insight billing is a separate, gated cutover.
This PR does not run a migration, create a topic, deploy workloads, or enable
collection. All four generated CronJobs are suspended. The example profile is
intentionally unverified and cannot enable ingestion.

## Scope and data

Only Tencent CICD account `100050658403`; explicit regions, one cluster and CI
namespaces. Run dispatcher, Kafka and workers in Tencent, not via GCP brokers.
Cost Insight receives no Kubernetes token or RBAC. The existing CI Dashboard
watcher reads Kubernetes and exports approved Pod context; Node LIST only resolves
historical query selectors. No new usage sampler, person/disk reporting, or change
to billing and personal allocation.

V3 retains four tables:

- `machine_utilization_daily`: one billed machine/Beijing day, even without a
  measurement. Keep observed minute sum/count/peak separate from nullable
  `historical_avg_json` estimates. Zero observed minutes plus no estimate means
  that metric is missing, not 0%. No machine specifications or capacity/group metrics.
- `pod_utilization_context`: immutable query identity/requests/label snapshots for
  confirmed intervals, with a planning cursor and bounded tail. A missing cloud
  instance ID never falls back to an IP query.
- `utilization_task`: durable outbox, lease and completion checkpoint. Pod tasks
  refer to retained contexts instead of duplicating snapshots. Kafka carries
  `task_id` only. No raw responses, result JSON, or attempt history.
- `workload_utilization_daily`: per-date approved label combinations, not request
  buckets or Pod history. Matching usage/request integrals give a weighted mean;
  matched/expected Pod-minutes give time coverage, not capacity coverage. Only
  current and previous Beijing weeks are retained. Small label groups should not
  be called anonymous; use stable, approved non-personal values.

The unapplied [SQL 031](../sql/031_create_utilization.sql) creates only the four
V3 tables and their indexes. Apply [SQL 032](../sql/032_add_historical_machine_utilization.sql)
separately before using the new image, including on fresh installs after 031.
It adds one nullable estimate column, with no historical rewrite. Verify the
column on the target TiDB version before rollout. After a partial DDL failure,
inspect `SHOW CREATE TABLE machine_utilization_daily` before retrying. Do not
enable against a V1/V2 schema.

## Before opting in

Validate in an isolated canary:

1. Real Tencent billing ID/region mapping, fee times, short-page completion and
   headroom for both products. Record `Total` and actual rows/pages per partition;
   the cap is 30,000 rows per product/day (300 pages of 100), and a scan that
   cannot prove completion within it fails closed.
2. Each source's 60-second average units, bucket alignment, memory conversion,
   billing/reporting delay, minimum replay horizon and safety margin. Verify
   enough replay time remains after billing discovery.
3. Target TiDB query plans and cleanup indexes, pessimistic locking, lease
   fencing, JSON SQL, concurrency, result-plus-checkpoint atomicity, and failure
   recovery. Measure RU, backlog and cleanup throughput under realistic volumes;
   cleanup must catch up faster than the workset can grow. Offline dialect
   compilation does not prove runtime TiDB behavior.
4. Watcher's bounded shared Node LIST volume, identity confirmation delay and
   unresolved selector rate by Pod runtime, including short Pods. Verify expiry
   and stop/drain behavior with backlog, Kafka redelivery and stale readers.
5. Tencent Kafka Ready/connectivity/TLS/SCRAM/ACLs, broker capacity and an isolated
   end-to-end topic test. Earlier GKE Kafka health is not Tencent runtime proof.
6. Actual candidate/label cardinality, API calls/bytes/QPS, job runtime and
   data/index storage. ¥100/month is a calibration budget, not measured cost or a
   billing cap.

Each real-source or infrastructure canary and rollout requires separate opt-in;
none has been run for V3. Keep production off until approved canaries pass and
maintenance and alerts are working.

## Configuration and credentials

Use a read-only Tencent identity for billing, STS and monitor APIs, supplied as `TENCENTCLOUD_SECRET_ID`, `TENCENTCLOUD_SECRET_KEY`, and
optional `TENCENTCLOUD_TOKEN`. Do not put values in arguments, manifests or logs.

Complete `config/tencent-utilization.example.json` with reviewed horizon/scales,
ISO verification time, evidence reference and timestamp-alignment confirmation.
Rerun `utilization-configure` with the same settings to refresh verification
metadata. The evidence timestamp and reference do not change task identity;
monitor semantics, scope, and replay-window limits remain pinned. When machine
sources have different verified limits, set `measurement.machine_replay_windows`
with keys `cvm` and/or `tke_native`. Each supplied entry must contain its own
`verified_horizon_seconds`, `safety_margin_seconds`, `horizon_verified_at`,
`evidence_reference`, and `timestamp_alignment_verified`; there is no field-level
fallback to another source's evidence. Omitted entries use the top-level
measurement, as before. The planner and worker use the limits for the machine's
own class; a TKE horizon gap does not prevent valid CVM work on the same usage day.
The CLI still reports such a gap as incomplete (exit 2). Choose the measured
limits before initializing a new machine registry; do not repin an existing one.

For a separately measured Pod source, `measurement.pod_replay_window` can override the horizon,
margin, alignment confirmation and verification metadata for Pods only. It does
not permit expanding a registered horizon in place. Before enabling Pods, both
metrics must have a verified horizon minus its safety margin strictly greater
than 20 minutes (10-minute maximum window plus 10-minute reporting lag). Databases
used for earlier, unpublished versions are not upgraded in place.
`labels` is an explicit bounded list of approved non-personal business keys;
standard repo/job/test-project keys are defaults, not fixed schema columns.
Configure watcher `CI_DASHBOARD_UTILIZATION_LABEL_KEYS` to the same comma-separated
list. Use stable Repo/Job values, not person or run identifiers. Known identity
keys such as `pod_uid`, `build_id` and `test_execution_id` are rejected regardless
of case or `.`/`_`/`-` separators; approved business keys retain their original
spelling. Do not encode instance or run identifiers in approved values. Empty
labels and unknown requests remain valid; missing is not zero. `pod_collection_enabled`
defaults to false, independently of machine collection. A machine-only profile
can omit Pod metric settings.

DB uses the existing Cost Insight database configuration. Kafka clients require:

| Variable | Value / source |
| --- | --- |
| `UTILIZATION_KAFKA_BOOTSTRAP_SERVERS` | Tencent internal broker endpoint, e.g. `cluster-cd-kafka-bootstrap.kafka.svc:9094` |
| `UTILIZATION_KAFKA_USERNAME` | Dedicated scoped KafkaUser name |
| `UTILIZATION_KAFKA_PASSWORD` | Secret reference, never inline |
| `UTILIZATION_KAFKA_CA_FILE` | Mounted cluster CA, e.g. `/etc/kafka/ca.crt` |
| `UTILIZATION_KAFKA_TOPIC` | Default `tencent-utilization-tasks` |
| `UTILIZATION_KAFKA_GROUP` | Default `tencent-utilization-workers` |

The standalone [topic/user template](../k8s/utilization/kafka.yaml) targets Tencent
namespace `kafka`, label `strimzi.io/cluster: cluster-cd`. It is not referenced by
auto-deploy configuration. Topic auto-creation is not assumed. Review the template
and provision through the Tencent GitOps process; map the operator-generated
credential and CA into the jobs namespace with the existing secret mechanism.
Do not reuse the Jenkins topic or broaden its existing consumer ACLs.

## Ordered activation

After review and explicit production approval:

1. Apply the reviewed V3 migration to the correct DB; keep producers off.
2. Prepare profile, scoped Kafka topic/user/CA/secret references and watcher Node
   read-only binding. No Kubernetes access is granted to Cost Insight.
3. Initialize the disabled registry, then run independent maintenance:

   ```bash
   cost-insight utilization-configure --profile /etc/utilization/profile.json \
     --start-date YYYY-MM-DD
   cost-insight utilization-maintain
   ```

4. Render (do not apply automatically) the suspended Tencent workloads:

   ```bash
   python scripts/render-utilization-cronjobs.py \
     --namespace ee-cd --image IMAGE \
     --db-secret DB_SECRET --credential-secret CLOUD_SECRET \
     --profile-configmap PROFILE_CONFIGMAP \
     --kafka-secret KAFKA_ENV_SECRET --kafka-ca-secret KAFKA_CA_SECRET
   ```

   Schedules: maintenance every 15 min; historical machine planning daily at
   06:30; dispatcher and bounded worker batches every minute, all Asia/Shanghai.
   The watcher and API opt-in remains `CI_DASHBOARD_UTILIZATION_ENABLED=true`.
   Watcher Pod export also requires the configured V3 registry to opt in.

5. After healthy cleanup/statistics and source canaries, explicitly configure the
   same registry with `--enable --confirm-source-horizons`. Unsuspend maintenance
   first, then reviewed producers/workers. This document does not authorize that
   operation or a PR merge.

## Commands and recovery

Run source commands only in an authorized canary; even a machine planner dry
run reads Tencent billing.

```bash
# A single BillDay capability sample; no database.
cost-insight utilization-probe --profile PROFILE --bill-day 2026-11-21

# Replay the original BillDay partitions together (not usage dates).
cost-insight sync-tencent-utilization --profile PROFILE --bill-day 2026-11-21 --bill-day 2026-11-22 --dry-run
cost-insight sync-tencent-utilization --profile PROFILE --bill-day 2026-11-21 --bill-day 2026-11-22

# Bound a historical batch to one Beijing usage day.
cost-insight sync-tencent-utilization --profile PROFILE \
  --usage-day 2026-11-21 --bill-day 2026-11-21 --bill-day 2026-11-22 --dry-run

# No per-Pod timers: dispatcher plans confirmed ten-minute windows and due tails.
cost-insight utilization-dispatch --profile PROFILE --limit 100
cost-insight utilization-worker --profile PROFILE --limit 100
cost-insight utilization-maintain --dry-run
```

The machine planner defaults to Beijing `BillDay` partitions D-4 and D-3. To
replace that set, repeat `--bill-day` for up to eight distinct dates from
1970-01-01 through today in Beijing. The probe accepts one `--bill-day` (defaults
to yesterday in Beijing), and samples capabilities; it does not verify the full
horizon or metric units. A historical `BillDay` is valid independently of
utilization retention; Tencent may still reject partitions it no longer serves.
With `--usage-day`, pass explicit `--bill-day` partitions with fee evidence for
that usage day; the planner clips the fee windows before reporting or enqueueing.
The planner scans both machine billing products; remove `--resource-class` from
old commands and do not resume a legacy coordinator that alternates products.
An empty result is not evidence that no other billing partition contains fees for
the usage day.

For the first backfill day, compare the `sync-tencent-utilization` result's
`billed_machine_days` count with the stored machine-day inventory, checking the
IDs against billing. Reconcile CPU and memory separately: observed minutes,
labelled estimates, and missing. `horizon_gaps` reports gaps in exact minute
replay even where an estimate is available. `historical_rows_updated` counts
rows changed by that run, not how many have estimates.

### One-off machine backfill

Use billing as the single machine inventory. CVM and native-node billing IDs
use different Monitor interfaces, but both write the same machine daily table.
The collector does not enumerate Kubernetes nodes or pools. The source class and
cluster identifiers remain in stored records and checkpoints for reader routing,
replay bounds and compatibility; they are not collection or reporting groups.
Do not infer aliases between `ins-…` and `np-…` from names or IPs. The daily
machine API and page offer machine ID and region filters, not class or cluster.
Remove `resource_class` and `cluster_id` from old requests; retired API filters
return HTTP 422 rather than silently widening the result.

With regular utilization dispatch and workers stopped, use the existing worker
in direct mode for up to five completed Beijing usage days:

```bash
cost-insight utilization-worker --profile PROFILE \
  --machine-usage-day 2026-11-26 --machine-usage-day 2026-11-27 --limit 1000
```

Direct mode processes only already-planned machine tasks for the selected days.
It bypasses the broker and leaves Pod tasks and Kafka state untouched. `--limit`
caps the number of ready checkpoints selected, without a resource-class barrier.
If a combined source read fails, the worker tries each machine separately within
its existing lease and the shared reader budget, unless the group's window is
already outside the source replay horizon. If the shared per-run budget (2,000
API call attempts and 1 GiB of response bytes) is exhausted, affected tasks are
scheduled to retry in five minutes, subject to lease and deadline fencing. Each
run starts with a fresh budget.

`--dry-run` inspects checkpoint counts without claiming tasks or contacting
Monitor. `outstanding_tasks` and exit 2 flag unfinished checkpoints still present,
including expired ones. Maintenance deletes expired checkpoints, so zero
outstanding tasks or exit 0 does not prove coverage. The CI Dashboard status API's
`latest_machine_usage_date` is `MAX(usage_date)`: a billed row with zero
observations, even for the in-progress Beijing day, can advance it. It measures
row presence, not coverage or observation freshness. Keep the existing
maintenance/admission requirements; direct mode is not an override.

Expired native node days now try 5-minute then hourly Monitor averages for each
missing metric. For completed recent native days, an otherwise successful minute
read can supplement a missing metric the same way; failed minute requests are
still retried. Estimates report overlap with billed time, not actual observed
minutes or a minute peak. Existing minute consumers must not reinterpret the
estimate as a minute observation. Nothing fabricates readings for a short-lived
machine when the source has no data.

Complete bounded scans of both billing products and all requested partitions
precede any task writes. Full pages continue past a cached `Total`; out-of-scope
same-month partition rows count toward the page budget, not candidate discovery.
`BillDay` may be a date or the same Beijing date serialized at midnight.
A CVM full-hour bill of the form `hh:00:00` through `hh:59:59` is treated as
ending at the next hour (exclusive), including at Beijing midnight. Partial
CVM intervals and TKE intervals are not extended. Only overlapping or adjacent fee intervals of the
same canonical machine are merged. The actual interval determines usage dates,
including across months.
Machine planner `--dry-run` checks source reachability/contracts and counts
candidate machine-days; it does **not** exercise enqueue scope, admission, expiry or
existing-window snapshot/overlap checks. Configure/maintenance dry runs only
return registry state. Verify enqueue behavior against an enabled, isolated
canary before production.

The planner groups each machine's eligible billing intervals in one Beijing usage
day. CVM pulls 60-second data once per metric per API batch, from the
first eligible interval's start to the last eligible interval's end. TKE splits
that same bounding span into Monitor requests of at most 30 minutes. Returned
points in gaps or already-settled minutes are filtered out; no query chunk is a
separate checkpoint. A failed request retries the task without a partial commit. A full-day TKE read takes 48 sequential Monitor calls per batch of tasks
with identical bounds. For the Kafka worker, `--limit 100` counts messages, not
API calls. Both modes use the same per-run reader budgets and retry rules. Pods
settle before machine reads, and each machine group is claimed just before its
read so time spent on earlier groups does not consume its lease.
A `fenced` worker outcome logs `result fenced` with the task ID. Pod windows
remain 10 min with a 10 min reporting allowance.
Short Pods can have a tail of confirmed whole minutes.
When Pod export is enabled, one shared bounded Node LIST refreshes selector
evidence every minute. A new binding requires later Node evidence and a Node
that predates the assignment. A mature window with no trusted historical
`node_instance_id` or no positive request for either metric contributes only
expected minutes. The planner writes those minutes and advances the context
cursor in one transaction without creating a task. One positive request is
sufficient to enqueue; there is never an IP fallback.

Tasks, daily contributions and completion use the shared V3 guard and DB clock.
Lease/deadline fencing rejects stale workers. Broker-confirmed publish precedes
marking dispatched; DB result/done commit precedes offset acknowledgement.
The worker can combine up to ten already-claimed Pod tasks in the same ten-minute
bucket and source contract; it does not wait for a batch to fill. Monitor results
are matched to the exact cluster, Node instance ID, namespace and Pod name, then
clipped to each task's window before independent settlement. A truncated or
invalid combined response is discarded. If the response is rejected, or the
oldest start in a mixed-start batch is already outside the verified horizon, the
worker tries each task's exact window once within the existing reader budget.
Expired windows are still rejected before a Monitor request. Network errors,
empty targets, and failed singleton reads keep the fixed retry interval and the
original deadline. If all returned machine points fall outside eligible intervals,
the worker logs `has no eligible observations` with the task ID and rereads the
bounding span on each five-minute retry until the original deadline. Look for
that log and the task's retry status instead of a daily fact: if the condition
persists and no other task contributed observations, there will be no daily row.
Maintenance never creates empty machine facts; before purging unfinished Pod
work, it records confirmed missing Pod-minutes for dates still retained.
Crash replays may repeat messages or an unfinished source read but not its
committed contribution. A bill extension can add only disjoint, uncovered
minutes; a cut through a retained interval or a conflicting snapshot is an error.
New machine planning closes at the usage day's earliest possible task expiry, so
shifted bounds cannot replace a purged checkpoint. Do not clear done checkpoints.

When upgrading from 30-minute machine tasks, stop old planners and workers first.
Inventory existing machine task states and facts by class and usage day. Before
starting the new dispatcher/worker, replay the complete original BillDay set for
any still-replayable day with unfinished legacy work, checking for errors. This
replaces covered unfinished legacy tasks under the guard; completed contributions
and terminal checkpoints remain untouched. Old Kafka references to replaced IDs
are ignored. Do not use the old worker after creating new day tasks: it does not
understand disjoint eligible intervals. For a canary, check for other actionable
backlog first because the dispatcher and worker are shared.
Machine planning reports per-candidate snapshot/overlap validation failures in each
usage day's `errors` list (machine ID, region, reason), while continuing unrelated
machines and days. Conflicts roll back the affected candidate/day transaction.

The JSON result separates scanned `bill_days` from the affected usage `days`.
If a long fee interval has a tail after the source reporting cutoff, `deferred`
reports the unplanned UTC range and BillDay partitions. Replay **all partitions
in that entry's `bill_days` together in one invocation**, with one `--bill-day`
per partition. Separate invocations may fail the existing-window overlap check.
Run after the tail's end plus the reporting allowance, before the relevant
usage-day horizon closes. For long tails, run periodic retries before earlier
usage days close. Nonempty `deferred` or `errors`, or nonzero `horizon_gaps`,
makes the CLI exit 2. Retry the relevant original partition set before the
usage-day planning deadline; the default D-4/D-3 scan does not revisit older
failed partitions. A complete scan still does not prove an entire usage day's
population is final: other partitions may contain late records.

## Maintenance and stop

Ended contexts are removed by independent maintenance only after all confirmed
whole minutes are finalized and their tasks are drained. Orphaned watcher
intervals close at their last confirmation after 15 min; closed work has a 24 h
evidence/deadline bound. The watcher cannot mutate expired contexts or revive
purged intervals; genuine same-UID reobservation starts at the current observation
clock.
If a context expires before the dispatcher plans its entire tail, maintenance
adds missing expected workload statistics directly for the **unplanned** whole
minutes, with no fabricated observations and no overlap with planned tasks.
Statistics and planning-cursor advancement commit atomically under the shared
guard, even while collection is paused; dispatcher recovery is not required.
Windows remain ten-minute-aligned and split at Beijing midnight. Dates outside
the current and prior Beijing weeks (or before the configured start date) are
advanced past without recreating results. Pending-task expiry is handled separately.

Maintenance commits small batches: at most 1,000 context rows and 1,000 unplanned
windows per transaction (`batch_size` defaults to and caps at 1,000), with a
50,000 deleted-row cap and a 5 min loop budget per run. Each context is visited
once per run; a tail exceeding the window budget remains for later runs, without
repeating committed contributions. Cleanup is independent of active cost sources
and never deletes billing or lifecycle rows; the machine query's one-year horizon
is not a dedicated machine fact sweep. Keep maintenance running while paused. Use
bounded Kafka retention, Job history and logs; no permanent DLQ, full Pod export,
raw-minute archive or object-store quarantine. Physical TiDB space can lag
logical deletion because of MVCC/GC; measure both. After DB restore, keep producers
off until maintenance has rechecked expiry and capacity.

Watch backlog/oldest due task, source errors, workload time coverage, retained
rows, table+index bytes, maintenance time
and pause reasons (`row_budget`, `byte_budget`, `bytes_unreliable`, `cleanup_backlog`).
A failed byte-statistics query invalidates previously healthy evidence if the
maintenance transaction can still update the guard. If the DB transaction cannot
write, the maintenance command fails instead of claiming it persisted a pause.
The workload API flags a selected date range as partial while the account has
unsettled Pod windows or confirmed unplanned evidence in the range; this is a
conservative warning across label filters. Coverage then describes settled windows
only. Machine status is a latest-observed-day signal, not proof of complete
coverage of that day or of the whole account.
Warn at 1M retained rows or 4 GiB of observed data plus indexes (maintenance
`warnings`); pause at 2M rows or 8 GiB, when maintenance/statistics are more than
4 h stale, when expiry backlog is more than 4 h overdue, or when counts/bytes
are unreliable. All four tables count, including machine facts. Byte thresholds
are observed limits, not physical quotas. Recover a paused producer only after
healthy statistics, cleared overdue work and counts/bytes below warning levels.
A DB outage can delay deletion; do not resume ingestion before maintenance recovers.

To stop only Pod collection, configure `pod_collection_enabled: false` with
`--enable` so machines continue. The shared DB cutoff blocks new Pod admission.
Keep workers and maintenance running to drain registered tasks on their old Pod
contract and settle only confirmed pre-cutoff unplanned tails. Completed workload
history remains queryable; even before a first fact, a stopped source with pending
retained work is still draining and its affected results are partial. Wait for
that workset to drain before re-enabling or changing the Pod contract. Machine and
Pod contract versions are independent; a stale reader retries new-version tasks
without querying or settling them. To stop all new collection, configure without
`--enable` and keep maintenance running. Disabled/missing-schema utilization
states must not break ordinary cost pages.

## Prior evidence (not rollout approval)

- **Historical Tencent read-only sample (2026-11-25, BillDay 2026-11-20):**
  `p_cvm` returned 96 records for four still-live CVMs; each had 1,440 distinct
  CPU and memory minute points after excluding the closing boundary. The
  `p_011691` `Total` of 8,804 was a sampled bill record count (29.3% of the cap),
  not a full product scan or machine count. Three sampled native nodes no longer
  appeared in the current instance query but had historical metric points.
  [Earlier `un_instance_id` Pod samples](tencent-utilization-validation-and-cost-estimate.md#2-已验证的端到端链路)
  prove the selector is usable, not the watcher's mapping or short-Pod coverage.
  These probes used the billing and monitor APIs, not a COS object; five-day
  sample success does not guarantee a fourteen-day horizon or establish D+3
  billing availability.
- **Independent offline check of pre-simplification `d3575e6e`:** a joint replay
  grew one usage day from 10 to 1,070 minutes, then added zero on replay; an
  incomplete last page wrote nothing. Small-batch maintenance left an expired
  open context unchanged, ignored redelivery of the old task, and a new same-UID
  observation added exactly 2 minutes to the prior 10. A stale reader made zero
  SDK calls for new-version work; the new reader settled it at the correct scale.
  Focused suites passed: Cost Insight 308, CI Dashboard 338, web 121, plus the web
  build. Local evidence: `.review-loop/pr947-v3-session-loop/09-v3-change.out`
  (ignored) and `/tmp/ee947-v3-d3575e.pExdRl/` on the verification host.
- **Author's historical full offline suites:** Cost Insight 1,386 passed / 43
  skipped (93.27% coverage); CI Dashboard 2,137 passed / 4 failed (92.47%). The
  four renderer failures also reproduced on exact main; they are not passes.
  Web 121 passed and the build succeeded. These results do not verify the
  simplification or authorize migration, collection or deployment.
