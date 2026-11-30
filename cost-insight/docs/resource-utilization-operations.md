# Tencent utilization V3: opt-in operations

Implementation: [V3 design](resource-utilization-design-v3.md). The initial version
uses only Tencent billing detail reads for discovery; importing discovery evidence
from Cost Insight billing is a separate, gated cutover.
This PR does not run a migration, create a topic, deploy workloads, or enable
collection. All four generated CronJobs are suspended. The example profile is
intentionally unverified and cannot enable ingestion.

## Scope and data

Only Tencent CICD account `100050658403`; explicit regions, one cluster and CI
namespaces. Machine imports read billing and Monitor and write TiDB directly;
they do not use Kafka, a dispatcher or a machine worker. For Pods, keep the
dispatcher, Kafka and workers in Tencent, not on GCP brokers.
Cost Insight receives no Kubernetes token or RBAC. The existing CI Dashboard
watcher reads Kubernetes and exports approved Pod context; Node LIST only resolves
historical query selectors. No new usage sampler, person/disk reporting, or change
to billing and personal allocation.

V3 retains four tables:

- `machine_utilization_daily`: one billed machine/Beijing day, even without a
  measurement. For rows with `tencent_daily_imported=true`, read the nullable
  `cpu_daily_avg_percent` and `memory_daily_avg_percent` independently: `0` is
  an observation, `NULL` is missing. Do not fall back to legacy minutes for
  imported rows. Retain old minute columns and label any averages from
  not-yet-imported rows as legacy minute observations.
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

[SQL 031](../sql/031_create_utilization.sql) creates the four V3 tables and their
indexes. Apply [SQL 032](../sql/032_add_tencent_machine_daily_averages.sql)
**after 031 and before deploying either the native daily writer or the reader**.
It adds the two nullable averages and a non-null import flag (default `false`)
to the existing machine table. It does not convert old facts or delete tasks.
If a prior version was independently applied, inspect schema and state and review
an explicit migration; do not enable against a V1/V2 schema.

## Before opting in

Validate in an isolated canary:

1. Real Tencent billing ID/region mapping, fee times, short-page completion and
   headroom for both products. Record `Total` and actual rows/pages per partition;
   the cap is 30,000 rows per product/day (300 pages of 100), and a scan that
   cannot prove completion within it fails closed.
2. Machine Monitor daily average units and Beijing midnight alignment, including
   a true zero, a missing metric, and exclusion of the next midnight. Check
   billing/reporting delay and daily replay availability independently of any
   old minute replay limit. For Pods, continue verifying the 60-second units,
   bucket alignment, memory conversion, replay horizon and safety margin.
3. Target TiDB query plans and cleanup indexes, pessimistic locking, lease
   fencing, JSON SQL, concurrency, result-plus-checkpoint atomicity, and failure
   recovery. Measure RU, backlog and cleanup throughput under realistic volumes;
   cleanup must catch up faster than the workset can grow. Offline dialect
   compilation does not prove runtime TiDB behavior.
4. Watcher's bounded shared Node LIST volume, identity confirmation delay and
   unresolved selector rate by Pod runtime, including short Pods. Verify expiry
   and stop/drain behavior with backlog, Kafka redelivery and stale readers.
5. For Pod collection: Tencent Kafka Ready/connectivity/TLS/SCRAM/ACLs, broker
   capacity and an isolated end-to-end topic test. Earlier GKE Kafka health is not Tencent runtime proof.
6. Actual candidate/label cardinality, API calls/bytes/QPS, job runtime and
   data/index storage. ¥100/month is a calibration budget, not measured cost or a
   billing cap.

Each real-source or infrastructure canary and rollout requires separate opt-in;
historical observations are not rollout approval. Keep production off until
approved canaries pass and maintenance and alerts are working.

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
measurement, as before. These minute replay settings still describe legacy
contracts; they do not establish the retention of native daily data.
Do not repin the registry to backfill old daily values.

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

DB uses the existing Cost Insight database configuration. Machine daily imports
do not need Kafka secrets. For Pod dispatch/collection, Kafka clients require:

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

1. Verify 031 on the target DB and apply 032 **before** rolling out the new
   collector or CI Dashboard reader. Keep old minute coordinators stopped; do
   not truncate old facts or purge checkpoints to prepare for this change.
2. Prepare the reviewed profile. Only Pod collection needs the scoped Kafka
   topic/user/CA/secret references and watcher Node read-only binding. No
   Kubernetes access is granted to Cost Insight.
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

   Schedules: maintenance every 15 min; machine daily import at 06:30; Pod
   dispatcher and bounded worker batches every minute, all Asia/Shanghai.
   The watcher and API opt-in remains `CI_DASHBOARD_UTILIZATION_ENABLED=true`.
   Watcher Pod export also requires the configured V3 registry to opt in.

5. After healthy cleanup/statistics and source canaries, explicitly configure the
   same registry with `--enable --confirm-source-horizons`. Unsuspend maintenance
   first, then only the separately approved jobs. A machine-only rollout does
   not require starting workers. This document does not authorize activation.

## Commands and recovery

### Machine daily import

`cost-insight sync-tencent-utilization --profile PROFILE [--usage-day YYYY-MM-DD] [--bill-day EXTRA]... [--dry-run]`

One invocation handles one completed Beijing usage day D (default: Beijing
**today minus three days**). It always scans the **D−1, D and D+1** BillDay
partitions for both `p_cvm` and `p_011691`. `--bill-day` requires an explicit
`--usage-day` and **adds** partitions containing late bills; it never replaces
the default three. Up to eight distinct partitions total are allowed. A BillDay
is not a usage day: membership requires a positive billed interval intersecting
`[D 00:00, D+1 00:00)` in Beijing, even across a month boundary. Deduplicate by
region, cluster and machine ID. Do not infer `ins-…` / `np-…` aliases from IPs.

Run these examples only with explicit authorization. `--dry-run` requires the
configured registry/DB and **reads both live billing and Monitor**; it does
not write machine facts. It is not an offline preview or a write-path test.

```bash
# Routine schedule, preview only: import one usage day (Beijing today − 3).
cost-insight sync-tencent-utilization --profile PROFILE --dry-run

# First backfill day; scans 2026-10-30, 2026-10-31 and 2026-11-01.
cost-insight sync-tencent-utilization --profile PROFILE --usage-day 2026-10-31 --dry-run

# Example only: if a late 2026-11-02 partition contains fees for that usage day.
cost-insight sync-tencent-utilization --profile PROFILE --usage-day 2026-10-31 \
  --bill-day 2026-11-02 --dry-run
```

Complete every required billing scan before importing a day. Full pages
continue past a cached `Total`; same-month records outside the requested
partition count toward the scan budget, not the inventory. Completion of the
default three scans does not prove that no late partition contains fees. A
full-hour CVM fee ending at `hh:59:59` includes that second; do not extend
partial CVM or TKE intervals. Bill duration determines membership, never the
weight or query range of a Monitor value.

Read only `Period=86400` data for D: explicit `AvgValues` for CVM and `avg` for
TKE. Never substitute default values or a maximum for a daily mean. A valid
response with no observation for an ID/metric is missing, not zero. If neither
metric has a reading for any billed machine, the command fails (including a
dry run) and leaves existing facts unchanged. A source error, truncated or
conflicting response is **not** missing data: stop and investigate, do not
commit a partial day. Before commit the writer checks the
entire billed set and both metrics against the stored day, rejecting a set that
would remove or reclassify known machines. A rerun with unchanged inputs must
leave row counts and values unchanged. No minute reads, machine tasks, worker
or Kafka replay are part of this procedure.

### One-off machine backfill

**Acceptance window: 2026-10-31 through 2026-11-29 inclusive** (30 completed
Beijing usage days). This is an approval-gated sequence, not a bulk command.

1. **Start with 2026-10-31 only.** Use the dated dry run above and independently
   establish the billed ID set and the native Monitor CPU and memory averages
   for that day. The reference set has 855 machines: 4 CVMs and 851 TKE nodes.
   All 4 CVMs have both values. Of the 851 TKE nodes, 847 have CPU and 849 have
   memory (847 both, 2 memory-only, 2 neither). These counts apply only to this
   day; they are not percentages or a reason to drop unobserved machines.
2. Once the isolated checks, schema migration and production write are approved,
   repeat the same command without `--dry-run`. Keep the same late BillDays, if
   any. For **every billed ID**, compare CPU and memory at three points:
   Monitor, TiDB and the CI Dashboard daily report. Use the same account,
   region and Beijing day. For the first day's TiDB comparison:

   ```sql
   SELECT region, cluster_id, machine_id, tencent_daily_imported,
          cpu_daily_avg_percent, memory_daily_avg_percent
   FROM machine_utilization_daily
   WHERE account_id = '100050658403' AND usage_date = '2026-10-31'
   ORDER BY region, cluster_id, machine_id;
   ```

   In `/api/v1/utilization/daily`, set `kind=machine` and `start_date` and
   `end_date` to the same usage day. Compare **all pages** against the same
   billed IDs; require `tencent_daily_imported=true` in TiDB and native daily
   values in the report. Compare before display rounding. A real zero must
   appear as `0%`, `NULL` as `N/A`, including when old minute observations
   exist. A matching row count or job exit code alone is not acceptance.
3. Rerun that usage day against unchanged inputs and verify identical counts,
   IDs and values. Do not proceed on any unexplained missing/extra ID, value
   difference or stale legacy fallback. If the inventory is incomplete, find
   the late BillDay and replay **that day** with the extra partition; never
   delete old facts or task checkpoints to bypass the check.
4. Only after the first day passes, repeat the same import and per-ID comparison
   **one day at a time** for 2026-11-01 through 2026-11-29. Use each day's own
   billed inventory; stop at the first mismatch. For a range, CPU and memory
   each average their non-null daily means equally and report their own valid
   day counts. A native daily point supplies neither peak nor sample minutes.

### Pod commands (unchanged)

```bash
cost-insight utilization-dispatch --profile PROFILE --limit 100
cost-insight utilization-worker --profile PROFILE --limit 100
cost-insight utilization-maintain --dry-run
```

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
original deadline. Maintenance never creates empty machine facts; before purging
unfinished Pod work, it records confirmed missing Pod-minutes for dates still
retained. Crash replays may repeat messages or an unfinished source read but
not its committed contribution.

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
