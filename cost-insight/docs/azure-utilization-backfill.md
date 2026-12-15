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
  date, including around Beijing midnight. The CLI requires an explicit day.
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

## Queue scope and commands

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

## Writes, retries and completion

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
