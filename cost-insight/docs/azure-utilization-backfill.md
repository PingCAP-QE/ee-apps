# Azure Dev native-daily backfill

This is an explicitly enabled, GKE-owned historical run, not a new recurring collector. It reuses the existing daily facts, tasks and Azure registry. Default configuration remains off (`billing_timezone: null`, replay 2). Durable day execution additionally requires the two Azure-only evidence tables authored in migration034; collection never installs them. The migration is not executed or production-approved by local fixture acceptance. No new fact table or queue is introduced.

## Scope and evidence

The approved run covers **2026-11-01 through 2026-12-08, inclusive: 38 Beijing dates**, Dev subscription `aaa5414d-7537-4e24-99bd-a7a841221810`, all observed regions: `westus3` and `japaneast`. Prod is excluded. These dates do not roll forward during execution.

The operator selected **UTC interpretation of source billing dates**. This is not independently verified upstream timezone evidence. Each Beijing day discovers positive compute usage from its two intersecting UTC source dates. Billing duration stays unknown/N/A: no 8/16-hour prorating, allocation or runtime inference.

The December 10 read-only census returned 57,172 positive compute rows and 24 exact component groups over the required source dates. `azure.py` admits only those full meter ID/name/subcategory/ServiceType combinations. Unknown regions/components and contradictory normalized identities reject the entire day. Historical planner Jobs explicitly require actual admitted rows on every selected source date; selected bounds are recorded separately from observed dates. This is a run-specific disappearance check, not a rule that every account/day or every machine must have two billing dates. Raw `additionalInfo` remains a STRING decoded with Python `json.loads` last-key-wins semantics. The shared physical-month relation uses strict `UNION ALL BY NAME`, not positional column matching.

Native daily semantics are unchanged:

- CPU mean = FULL Average; CPU peak = FULL Maximum.
- Memory-used mean = 100 − available-memory Average; peak = 100 − available-memory Minimum.
- No minute requests, runtime derived from Count, local minute aggregation or billing weighting.
- Missing stays N/A, never zero; actual 0 and 100 remain measurements.
- Missing historical samples do not establish unsupported memory or prove resource deletion.

Historical regional samples include positive Dsv6, Esv6, Lsv4, Basv2 and Dlsv6 pairs; retained Esv7 evidence is separate. Same-response independent Decimal calculation is **not** independent endpoint confirmation. Historical ARM controls returned 404; this is not proof of deletion, complete retention or fleet-wide availability.

## Commands and completion semantics

All mutation commands require the existing explicit Azure registry/profile admission.

```text
plan-azure-utilization --profile FILE --usage-day YYYY-MM-DD
# Atomically seeds the complete billing population, not just canary rows.

drain-azure-utilization-day --account-id aaa5414d-7537-4e24-99bd-a7a841221810 --usage-day YYYY-MM-DD
# One bounded pass over every validated checkpoint, including populations >1000.

# Optional first-day canary: repeat --canary-task-id for 1..3 exact planned references.
# This does not limit planning or count as completing the whole day.

rebuild-azure-utilization --run-config FILE
# API-only parent: no DB, BigQuery or Azure credentials.
```

The existing `utilization-worker --limit`, single-task/mixed-provider interfaces and synchronous Kafka ACK contract are unchanged. The day command creates a durable account-sequence round and returns `round_id`, `population_hash` and the original `round_deadline`. To resume, explicitly supply the returned `--round-id N`; omission creates a new round, never guesses the latest or revives a different epoch. A round freezes the complete member population, immutable payloads and initial valid-done full-fact/billing proofs. Legal missing/partial attempts remain skipped in that same round even after task retry becomes due. A new round may query them again only under the original due/deadline rules.

`--concurrency` defaults to **1**; the locally verified alternative is **4**. A source slot becomes available before its group is claimed. Each slot owns a separate Reader/credential, with source I/O outside DB transactions/connections. Native groups are at most three in this verified scope, not a claimed Azure service hard limit. The day CLI bounds the SQL pool to the slot count, zero overflow and a 30-second borrow timeout; other callers retain their prior pool behavior. Normal stop drains admitted work and reports incomplete; incomplete day receipts exit2, source/fence/DB errors exit1, successful processing or canary exits0.

**Processing completeness and measured coverage are different.** A successful day means every fixed round member has a validated initial-done proof or a committed legal source settlement in that same round; the proof survives process exit. As with AWS/Tencent missing daily pairs, Azure's explicit native `NotFound`/resource-unresolvable response keeps only the exactly identified requested machine N/A; remaining Batch members are still queried (at most one request per original member). An HTTP200 metric-level `NotFound` with empty series also stays N/A without discarding healthy metrics or other machines. It does not prove deletion or unsupported metrics. Valid empty or resource-unavailable pairs remain durable `retry`/N/A and are reported as missing, not measured/done. Source exceptions, unattempted/running/expired/fenced work, changed epoch/population or uncertain DB writes prevent successful day completion. Canary success additionally requires a fresh live source read even for already-done checkpoints, complete supported pairs and agreement between source values, committed values and the configured oracle within absolute 1e-9 percentage points.

Only known source HTTP throttling/server statuses or typed network failures use the existing durable due timer. Authentication, schema/contract and unknown source failures stop. DB exceptions escape the source boundary and must never become source retry or Kafka ACK. No source I/O occurs inside a DB retry closure.

## DB recovery and query bounds

Configure/plan and the unchanged shared single-task worker retain their original scope-based commit proof. All Azure mutations retain READ COMMITTED, `BEGIN PESSIMISTIC`, the account guard, immutable inputs, leases, fixed deadlines and freeze epochs. At most three transaction attempts are allowed, only for narrowly classified transport loss. After an ambiguous commit, a fresh guarded read waits for settlement: an exact AFTER scope returns the original result/token; an exact BEFORE scope permits bounded retry; anything else raises `AzureWriteUncertain`. The BEFORE admission proof is rechecked after backoff, so a freeze or billing/ownership change cannot be undone by replay. Every post-configure GKE child carries a literal `--expected-epoch` from its run: planner acquisition, each new claim and the final freeze compare it under the same guard before mutating. A receipt mismatch is not a substitute for this write fence. The original lease/deadline is checked again after the AFTER-proof read, immediately before commit admission. Permanent SQL/auth/schema errors, deadlocks and client timeouts are not replayed.

The durable day path claims and settles each compatible region/class/day group (at most three machines) in two separate guarded transactions, in addition to bounded round create/resume/close lifecycle work. Fact/task/member changes and an exact immutable operation receipt commit together. Reconciliation checks request, round, kind and epoch before restoring the exact result; identity mismatch stays fenced. Serialized absence becomes known rollback only after a cancellation/fence commits under the account guard. Readback failure is Unknown: stop admission, drain owned work, do not blindly replay. A durable completion pointer is unique per member. Initial done must still match its full fact including billing before a hot skip.

Round headers are at most 4KiB in dedicated `cost_job_state` keys; members and receipts stay in the two narrow tables. A permanent account high-water mark prevents deleted round/operation lifecycles from being recreated. Operation allocation has a constant-size header counter and a per-round cap. **Evidence GC eligibility is disabled by default.** `--retention-seconds` is an explicit local/operational parameter, not an enabled production policy. Exact-round maintenance uses `utilization-maintain --account-id ACCOUNT --round-id N --round-action recover|retire|gc`; GC deletes at most `--round-batch-size` rows (1..100), is reentrant, and refuses open/unresolved/active rounds or rounds without an elapsed explicit retention. Retirement closes only expired incomplete rounds and never reports processing complete. The Job controller's pre-existing seven-day Job TTL does not enable database evidence retention.

The progress reader is SELECT-only and consistent (TiDB REPEATABLE READ/optimistic snapshot). It verifies ledger population = facts = tasks, exact deterministic identities, immutable payload/window/deadline and valid supported pairs for done tasks. It never emits lease tokens.

The two day-scope task queries force the existing account-leading due index to avoid a global task-table access path under cold statistics. This scans **retained Azure-account tasks**, not only one day: `LIMIT 5001` bounds returned rows, not physical I/O. Local TiDB with 60,888 Azure + 16,000 other tasks confirmed the account range and unchanged bad-deadline detection. The forced path was slower in the analyzed local fixture; it is an access-scope safeguard, not a production latency SLA or a new index.

## GKE run contract

Only immutable published image digests may be used. Do not run the coordinator from the old image or a mutable tag. Deploy Japan-aware read consumers before publishing Japan facts.

The input JSON requires these keys (and permits only optional `concurrency` and `round_ids` additions):

```text
run_id, namespace, start_date, end_date, image,
config_map, progress_map, profile_key,
canary_task_ids, expected_canary_values
```

`concurrency` is 1 by default or explicitly 4. `round_ids` maps selected `YYYY-MM-DD` days to exact positive round sequences for explicitly resumed day children; it never changes the existing no-automatic-replay Job policy. Planner receipts bind the validated immutable population hash; day receipts must match that hash and any explicitly configured round. Canary remains live-read and is not a durable full-day round.

`namespace` is `apps`; `profile_key` is `azure-profile.json`. `config_map` must be immutable and contain the actual approved non-secret profile and run JSON. `progress_map` must be pre-created, mutable and initially have empty data. Canary IDs are deterministic planned references; oracle entries contain exact region/class/ARM identity and four real previously checked native values, never invented examples.

The run proceeds: configure → first-day full plan → canary → **one pilot acceptance hold** → full-day pass → later dates (plan/pass sequentially) → freeze. After real source/DB/read-query canary checks and scale-up approval (authenticated external Dashboard smoke is separate, not a backend login prerequisite), the operator patches the named progress CM's `data.canary_approval` to its exact `config_hash`. This hash binds immutable inputs; a stale/different hash cannot release the hold. Never prefill or approve before the durable canary hold: a premature approval is rejected, including on restart, rather than cleared or treated as later acceptance. The parent waits and heartbeats inside GKE, without rerunning the canary. This one approval is not a local loop controlling later windows. At most one writing child runs. Children use backoff0, restart Never, finite deadlines and seven-day retention. The parent has a 48-hour budget; all waiting, heartbeat and advancement happen inside GKE. Admit only one operator-owned run at a time: namespace Job inspection rejects known nonterminal foreign writers but is not a distributed lock against racing trusted Job creators. No local loop drives later writing windows.

- Parent: dedicated API-only KSA, no DB secret/GSA/Azure token. Namespaced Jobs get/list/create; Pods get/list for UID-owned termination receipts; input/progress ConfigMaps get and **only the named progress ConfigMap patch**. No create-CM, secret-get, Pod-log, exec or delete permission is needed. Existing `apps` Job-creator shared trust remains the operator-selected boundary, not isolation.
- Configure/plan/freeze: `cost-insight-gcp-billing`, existing Google workload identity and DB Secret reference.
- Canary/day worker: `cost-insight-azure-reader`, explicit Entra projected token (audience `api://AzureADTokenExchange`, mode 0440), fixed tenant/client and DB Secret reference. No client secret, static token or CLI fallback.
- All children: immutable image, UID/GID1000, read-only root, bounded writable temporary storage/resources, one date per writing window. Full-day timeout is 120 minutes (5,000 candidates at the 50/min capacity target plus 20 minutes); canary remains 45 minutes and other phases remain 20 minutes. These are exact manifest limits, not runtime overrides. Recheck the remaining **original** campaign cutoff and fixed DB deadlines before any successor; a new image does not reset either budget or turn a failed child into a receipt.

Progress is persisted with resourceVersion CAS and a scope hash binding config plus immutable profile. Percentage is floor(completed Beijing dates ×100/total); CPU/memory coverage applies only to processed dates and has its own denominator. ConfigMap progress alone is not proof: completed children require exact manifest/scope, a single matching UID-owned exit0 Pod and its bounded receipt, issued only after the child's DB reconciliation. Failed/uncertain children, missing proofs/holes, changed scope/epoch or uncertain POST/PATCH stop without automatic writing-Job replay. A CAS-persisted create intent also fences the last unacknowledged writer: losing that Job/Pod is not permission to create it a second time. An explicitly restarted parent reconciles existing children and durable high-water marks; it cannot reset/delete checkpoints to manufacture a resume.

Projected Kubernetes API tokens are re-read on every request. Offline public-boundary tests simulate rotation; short GKE probes are not proof of a real 48-hour credential run.

## Launch and verification gates

1. Merge/publish only with authorization for the specific PR; pin actual immutable app/jobs digests and deploy Japan-compatible reads.
2. Recheck real wall clock, replay/deadline headroom, disabled/enabled registry state, retained tasks and DB load/TTL overlap. The historical run recorded migration033 as applied; do not rerun it or disable another task's TTL job. Migration034 needs separately authorized schema application and inspection before using this candidate outside fixture-created private tables; local acceptance does not execute it. Never fake a clock or extend existing task deadlines.
3. Review and server-dry-run the exact parent, immutable inputs, progress CM and namespace RBAC. Verify the actual KSA/image/token projection. Do not activate from an unreviewed template.
4. Submit the initial manifests once. At `canary_awaiting_approval`, verify first-day **full population** plus ≤3 canary measurements and backend read-query native/N/A semantics; record authenticated external HTTP/UI smoke separately. Record the evidence-backed scale-up approval, then patch the matching `canary_approval` hash once; no later window is locally scheduled.
5. Inspect durable whole-range progress and measured coverage separately. At completion verify all 38 DB days/identities and final collector freeze; preserve facts/tasks and failed proofs.

Static/offline PASS, successful source probes and a published image are not production import completion. The implementation/probe phase created no production Azure facts/tasks/registry; actual import starts only after the controlled activation gates above.
