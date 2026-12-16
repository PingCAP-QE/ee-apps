# Azure machine-day collection and explicit historical recompute

Current execution model: **billing candidates -> complete Kafka messages -> Azure
worker -> `machine_utilization_daily` -> Kafka offset commit**. Azure does not
create/read/update `utilization_task`, an execution ledger, round/member/receipt
state, or GC tables. Shared AWS/Tencent tables and workers are unchanged.

## Source contract

- Scope remains the verified Azure Dev subscription, `westus3` / `japaneast`,
  admitted VM and Uniform VMSS instance identities and billing components.
- One machine / **UTC natural day D**. Discovery reads only billing day D;
  metrics query `[D 00:00:00Z, D+1 00:00:00Z)`, and messages/facts retain D.
  D-2 and the configured replay horizon are evaluated against the current UTC
  date, including around Beijing midnight. Manual discovery requires an explicit
  day; the scheduled command selects only UTC T-3.
  AWS/Tencent retain their existing Beijing-day semantics.
- CPU is native Average/Maximum. Memory used is `100 - available Average` /
  `100 - available Minimum`.
- No minute sampling, new asset inventory source, Pod, network or disk collection.
- Discovery uses only the approved
  `warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.azure_resource_daily_cost` view in
  `us-west1`, not the old raw monthly source or a fallback. Query scope is the
  verified account, positive compute Usage in `1 Hour`, one UTC day, at most
  50,000 source rows / 5,000 complete machine IDs. Dry-run and execution have a
  1 GiB cap, cache disabled and a 120-second result collection limit.
- The view exposes SKU/name/subcategory, not raw `additionalInfo.ServiceType` or
  `VMName`. Those three exposed component fields must match the existing exact
  allowlist. Full VM / VMSS child ARM IDs are admitted; VMSS parents are counted
  separately as `skipped_parent_ids` / `skipped_parent_rows`, never expanded by
  guessing members or interpreting quantity as a member count. This is not
  all-account inventory coverage.
- Duration stays unknown/N/A even when quantity is present; this fix does not
  enable a new duration calculation. Zero/100 are valid supported metric values;
  missing metrics are not zero. Duplicate billing fragments do not multiply
  candidates or metrics.
- View type/location/etag/modified metadata must be valid and unchanged across
  the read. This checks the view definition, **not an immutable snapshot of its
  underlying data** or billing-day completeness. `--require-source-dates` checks
  observed rows on D only; it never reads D-1 or proves the bill is final.
- `config/azure-utilization.example.json` intentionally refuses discovery until
  explicit `billing_timezone: "UTC"` and billing evidence are supplied. Beijing
  profiles are rejected, not silently reinterpreted. `replay_days` defaults to 2;
  approved historical source windows can explicitly use 2..90. An expired source
  day is not replayable. The UTC direction was validated on a bounded two-day,
  five-machine/six-machine-day sample, not the entire historical range.

## Daily UTC T-3

`cost-insight azure-utilization-daily --phase publish --profile /run/config/azure-profile.json`
starts the daily collection at 18:00 Asia/Shanghai (10:00 UTC). The `drain` phase
runs at 18:05 under the separate Azure reader identity. Each invocation selects
**the current UTC date minus three calendar days**, never a rolling 72-hour
window. For example, December 17 targets December 14, 00:00–24:00 UTC.
The profile must explicitly allow UTC, workload identity and `replay_days: 3`.
The billing view can change after discovery; this schedule does not guarantee
that late bills will be collected. It neither recomputes nor backfills older days.

Use the `ee-ops` manifests under `apps/gcp/cost-insight` for activation and
recovery. The daily path requires the dedicated single-partition topic
`azure-dev-utilization-daily-v1`, group `azure-dev-utilization-daily-v1-workers`
and the `apps/azure-dev-utilization-daily-state` ConfigMap. Never point a manual
worker at these resources. The publisher records the target day, expected
machine set digest and broker boundaries. The reader requires a matching
completed publication. It checks the original messages before processing,
uses up to three Azure readers and one ordered SQL writer, and confirms the
specific next offset rather than the prefetched position. Only transient
**read-only offset checks** are retried by this confirmation logic. It never
reissues a write or a commit to recover a failed check.

The daily worker fills missing pairs only. It handles retries at the queue tail
with a fresh consumer. After the initial attempt and three queue retries, a
permanent gap is recorded before acknowledgment; a bypass is not a success.
Check the final SQL identity counts, bypass records and committed/end offsets,
not just the CronJob result. A previous calendar day may be older than yesterday:
publication can continue for the current UTC T-3 only when the previous execution
is settled and its known end offset equals both broker committed and end. The
`recent.json` summary retains that actual previous settled day, not a synthetic
adjacent day. A skipped calendar day emits a redacted JSON event
`azure_daily_gap` with `previous_day`, `day` and integer `missed_days`; it does not
automatically backfill the missing days or send an external notification. A first
execution without history cannot infer a gap. Same-day duplicates, future or
invalid previous dates, unknown offsets and unsettled executions remain blocked.
The drain waits for today's publication even after older settled history, within
its existing 65-minute bound; it never consumes an older day instead.

Billing inventory, SQL and candidate validation, producer initialization and the
final read-only broker baseline check precede the publication claim. A read-only
failure therefore fails the Job without leaving a publishing intent. Immediately
before the first possible Kafka send, resourceVersion CAS must still match the
exact previous summary used for those reads; a concurrent or changed baseline
cannot be adopted. Once claimed, an uncertain state write, Kafka publication,
SQL write or ACK still cannot be taken over or automatically retried. If a day is
unsettled, do not clear the state, reset offsets or republish the day. Suspend
both schedules and reconcile publication, queue and SQL evidence before any
separately authorized repair.

## Manual queue scope and commands

Use an existing authorised broker and a **dedicated** `azure-*` topic and consumer
group. Explicit `UTILIZATION_KAFKA_TOPIC` and `UTILIZATION_KAFKA_GROUP` are required;
there is no fallback to the shared task-id topic. The transport uses the existing
TLS/SCRAM bootstrap, username, password and CA environment configuration. Do not
put credentials into messages, arguments or logs. Topic/user/ACL creation is an
operator action, never performed by these commands.

```bash
# Billing read only: no database or Kafka connection.
cost-insight plan-azure-utilization --profile PROFILE --usage-day YYYY-MM-DD --dry-run

# Publish one complete message per candidate, no task registration or DB connection.
cost-insight plan-azure-utilization --profile PROFILE --usage-day YYYY-MM-DD

# Each worker handles/commits one record at a time; scale with Kafka partitions
# and independent consumers in the same dedicated group, not a day executor.
cost-insight azure-utilization-worker --profile PROFILE --limit 100

# Explicit whole-day historical recompute: same discovery and queue path, but
# replace existing valid day measurements instead of merely filling missing pairs.
cost-insight plan-azure-utilization --profile PROFILE --usage-day YYYY-MM-DD --recompute
```

Messages carry `account_id`, `region`, `resource_class`, full lowercase ARM
`machine_id`, ISO `usage_date` and `retry=0`, plus `billed_minutes` (nullable),
`memory_supported` and `recompute`. They are keyed by account/date/machine so the
same identity is routed to one partition. Full inventory validation precedes the
first publish. A publisher interruption can leave partial delivery: rerun that
explicit day; repeated deliveries are safe, no progress cursor is required.

## Manual worker writes, retries and completion

- A complete source read occurs outside SQL. Valid metric pairs are written in
  one fact transaction, with the existing machine-day unique key. No source error
  is turned into a successful zero. Missing/unsupported metrics stay N/A.
- Ordinary messages fill missing pairs and unknown billing duration; they do not
  replace existing valid measurements or known duration. `--recompute` permits
  replacement, including a corrected lower known billing duration. Missing new
  pairs never clear old valid values, and are not a successful fresh recompute.
- Commit the consumed Kafka position only after the fact transaction succeeds,
  or after Kafka confirms the replacement retry message. A retry publish failure
  propagates without committing the original position. Database commit uncertainty
  may cause replay, which is safe for the keyed fact update.
- `retry=0` is the initial execution; `1..3` are the three allowed queue retries.
  On failure publish `retry+1`. A message above 3 raises the exhausted condition;
  the outer worker logs its account/date/machine error and retires that message.
  No automatic whole-day retry or new failure-state table is created. Existing
  bounded HTTP transport retries remain inside one source read; queue attempts
  are not an exact upper bound on HTTP requests or crash redeliveries.
- Malformed messages are logged and retired without source/SQL access. The worker
  returns exit2 if this invocation encountered invalid/exhausted messages; exit1
  means startup/queue/commit failure, exit0 means the invocation settled its work
  (which may include confirmed retry publications). Logs must be collected by the
  existing runtime; Kafka lag alone does not prove complete successful coverage.

## GKE recovery single-message worker (separately authorised campaign)

The historical campaign mounted its frozen worker beside `ops.py` in
`/run/config`. New jobs use `cost_insight.utilization.azure_backfill_worker`
from the released image. Do not mount a new compatibility wrapper into an
older image that lacks the packaged module. This helper alone does not launch a Job,
consume a whole day, publish inventory, reset offsets or authorise production
execution. The caller still owns queue/account/day/inventory checks and final
exact SQL identity-set verification.

The caller supplies the existing `ops.ObservedReader`, native single-partition
consumer, released `transport.Producer` and a synchronous durable callback:

```python
result = process_one(
    engine, observed, consumer, producer,
    day=day, replay_days=profile["replay_days"],
    record_bypass=record_bypass,
    consecutive_db_errors=consecutive_db_errors,
)
if result is not None:
    consecutive_db_errors = result["consecutive_db_errors"]
```

- Empty poll returns `None`; otherwise the result includes `status`
  (`done`/`retry`/`bypass`), `region`, `machine_id`, `resource_class`, the **input**
  `retry`, `inserted` and `consecutive_db_errors`. Only `done` means the handler
  and independent post-write SQL/raw-value checks both succeeded. `inserted`
  means that successful call observed no pre-existing row; it is not an exact
  count of physical inserts across unknown commits or crash redelivery.
- Pre-read, released transaction/commit, and post-read transient database
  failures share one queue-attempt budget. The local recovery whitelist includes
  common classified disconnects plus PyMySQL 2003/2006/2013 (including explicit
  network read/write timeouts), 1205 lock wait and 1213 deadlock. This does not
  broaden the common retry helper or retry arbitrary SQL/permission failures.
  Explicit `MissingMetrics` and the released source-transient classifier also
  have bounded queue retries. Identity/contract/oracle/SQL mismatches,
  unauthorised HTTP responses, malformed messages and unknown program errors
  stop without ACK or silent bypass.
- Attempts are **0, 1, 2, 3**: initial plus three queue-tail retries. Unlike the
  shared CLI's terminal-control delivery, this helper never emits retry4.
  For the interrupted 11/18 campaign, the remaining 414 deliveries are 413
  untouched originals plus the failed 147th machine's existing retry1. That
  machine has already spent retry0 and has only **three actual attempts left**
  (1/2/3), not four new attempts. Continue the owned queue; do not republish it.
- A retry is broker-confirmed before ACK. An unknown database commit is not
  declared successful: queue replay uses the same ordinary fill-missing handler,
  then rechecks SQL. Previously valid pairs are never replaced; newly filled
  pairs must equal `ObservedReader.last`, and all four SQL values must be valid.
  Metrics remain UTC native daily values and duration remains unknown/zero
  sample-minutes, not fabricated billing duration.
- On retry3 failure there is no fifth processing attempt or additional queue
  retry. `record_bypass(entry)` must persist before ACK. Entries identify
  `day/account_id/region/machine_id/resource_class`, `reason`, `attempts`
  (input retry + 1, including pre-resume attempts), last `phase`, database code,
  source HTTP status, safe error category, elapsed milliseconds and consecutive
  database-error count. A post-read disconnect is
  `reason=verification_unavailable`, **not a missing row or successful write**;
  its fact may already be complete. Original-value or SQL mismatches always
  stop instead. Partial/missing facts stay as-is, never filled with fake zeros.
- The callback must be idempotent on account/day/region/machine, bounded by its
  storage capacity, and return only after durable readback confirmation. Compare
  stable outcome fields when reconciling duplicates; elapsed time and the
  process-local consecutive-error counter are diagnostics, not identity or a
  reason to overwrite an existing entry. Persistence failures escape before
  ACK. A crash after persistence but before ACK can redeliver the same bypass.
- Carry the returned database-error count across messages. Success or a
  non-database recoverable outcome resets it; empty poll does not change it.
  The fifth consecutive database failure stops **before** publish, bypass or
  ACK, so a database outage cannot drain the campaign as successful work.
  A supplied count already at five refuses to poll. Do not automatically reset
  this guard in a loop or auto-restart to bypass it.
- Retry/persistence/offset-commit failures propagate. Publish confirmation loss
  can cause duplicate delivery; there is no exactly-once guarantee. All new
  diagnostics use fixed categories, numeric codes and phase/elapsed fields,
  never SQL text/parameters, credentials or raw SDK exception messages.

A durable bypass is **incomplete**, even if its SQL row is complete. Queue drain
alone is not completion. The coordinating campaign must reconcile the exact
frozen inventory with SQL and durable bypass identities, report unique success
and incomplete counts separately, and retain its independently reviewed final
verification. The helper does not relax the shared CLI or the original
all-success completion gate.

Local fault-injection tests are in `tests/test_azure_backfill_worker.py` and use
the actual Azure parser, handler, SQLite transactions and released producer
confirmation method. Setting `AZURE_BACKFILL_OPS_PATH` to the frozen campaign
`ops.py` also executes its real Decimal oracle; without it the repository suite
uses a small reader-protocol stand-in around the same native parser. These are
offline tests, not live TiDB/Kafka or GKE recovery acceptance. The script needs
its own coverage report: the default package coverage excludes `scripts/`.

## Cutover and limits

**The UTC code fix is not production recovery authorization.** Existing Beijing-day
facts have the same machine/date keys as UTC facts. Ordinary fill-missing preserves
old valid measurements and can report done without correcting their window.
Do not restart the previous backfill or mix queued old-day messages with this
worker. Reconcile old facts (including candidates no longer present on UTC D),
queued retries and offsets under a separately approved data-repair/recovery plan.
No deletion, overwrite/recompute, offset reset, production restart, DDL, IAM or
release is performed by this fix. Explicit `--recompute` capability is unchanged;
its existence does not authorize running it against old production facts.

This replaces the old Azure task-id/day-drain/GKE round coordinator path. Stop and
resolve old Azure producers/consumers before enabling the new dedicated topic;
old task-id messages are not converted or silently repaired. No DROP, production
migration, legacy task cleanup, deploy, scheduling or cloud permission change is
performed by this implementation. Migration 033 remains the historical GUID-width
migration; the unapplied round-evidence migration 034 is removed.

The existing fact table is retained. No production data is deleted. Integration
fixtures prove only their explicit source/runtime scope, not live Azure access,
serverless/distributed TiDB equivalence, production throughput or natural broker
failure/rebalance behavior.
