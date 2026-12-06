# Hourly ordinary AWS recovery

This is opt-in configuration, **not an enabled production schedule**. It covers
only `apps/cost-insight-sync-aws-warehouse-summary`. GCP, Tencent, Azure, AWS split
and AWS F04 are not included.

## Behavior

- Inspect at `0 * * * *`, Asia/Shanghai. A scheduled Job becomes eligible two
  hours after its terminal `Failed` condition, not its first failed Pod.
  With healthy scheduling and no conflicting writer, this means a 2–3 hour wait.
- Consider only the latest scheduled Job of the current CronJob UID. Ignore old
  failures after a newer run, manual backfills, recovery Jobs and suspended or
  deleting CronJobs.
- Read existing account-scoped `cost_job_state` rows. Recover only failed,
  attributable ordinary-account checkpoints with saved windows and a known
  MySQL transport disconnect (2006/2013). Explicit timeouts, memory limits,
  budget/validation errors, malformed state and ambiguous ownership are not
  automatically retried. An orphaned `running` checkpoint is left to existing
  normal-run recovery/operator inspection, not guessed to be a disconnect.
- Start at most one recovery Job for the parent, containing only its failed
  accounts. Keep the parent's environment, ServiceAccount, resources and source
  scope. The worker rechecks each exact failed `run_id` under existing ownership
  compare-and-set rules. A changed/running/succeeded checkpoint cannot start a
  fresh rolling import. The permanent legacy `account_scoped` fence must already
  exist; recovery never bypasses an old singleton worker or migrates other
  accounts. Previously completed days are verified, not rewritten.
- Recovery Jobs use `backoffLimit: 0`, `restartPolicy: Never`, one Pod at a time,
  and the parent's deadline capped at three hours. A failed recovery is not
  recursively retried. If several accounts are selected and only some recover,
  the child fails visibly; successful accounts stay complete, and the remaining
  account checkpoints wait for the next normal daily run or an explicitly
  approved repair. The single recovery slot is not renewed for partial failure.
  Normal daily schedules remain unchanged.

No schema, external queue or new database state is required. The inspector only
issues database SELECTs. Existing freshness alerts remain necessary: a green Job
or a maximum date alone does not prove complete data.

## Deduplication and retention

The recovery Job name is deterministic from its parent's UID. Concurrent
inspectors POST the same name; Kubernetes permits one creation (409 means it
already exists). A lost POST response is not blindly retried.

The child is owned by the parent **Job**, not its CronJob, and has no independent
TTL. It remains the deduplication record, even after failure, until the parent is
garbage-collected by existing history/TTL policy. Deleting a recovery Job while
its parent is retained removes that record; do not do this as routine cleanup.
Deleting a parent can also garbage-collect its recovery, so coordinate manual
cleanup with any active worker. No delete/patch permission is given to the
inspector.

## Release and opt-in configuration

The inspector and child workers must use an explicit immutable released image
containing both `retry-failed-warehouse-jobs` and `--recover-run-id` support. An
old parent's image cannot be blindly reused: it does not understand the new
guard. Verify the release workflow's published image/digest; do not guess a tag
from a date or git-describe alone. Before enabling, run both
`cost-insight retry-failed-warehouse-jobs --help` and
`cost-insight sync-warehouse-billing-summary --help` **inside that exact released
image**, and require the latter to list `--recover-run-id`.

The parent must retain its existing direct `cost-insight` command/argument shape
and explicit `env` values for `COST_INSIGHT_BILLING_BQ_PROJECT` and
`COST_INSIGHT_BILLING_BQ_LOCATION`. Missing or Secret/ConfigMap-derived values
are rejected visibly rather than read with additional permissions or silently
guessed. The inspected production Job has the expected direct values. Kubernetes activity checks cover the source Job
label; the database ownership/CAS guard remains authoritative for an unlabelled
manual writer. Confirm retained configuration and checkpoints before enabling.

Render locally from `cost-insight/`:

```sh
python scripts/render-warehouse-recovery-inspector.py \
  --image "$RELEASED_IMAGE_DIGEST"
```

This prints a Kubernetes List and makes no cluster requests. It includes:

- an existing-namespace (`apps`) inspector ServiceAccount, Role and RoleBinding;
- `jobs: list/create`, `get` of the one named CronJob, and `pods: get` only;
- the existing database Secret reference, with no Secret-read RBAC or cloud IAM;
- an hourly CronJob with **`suspend: true`**, a five-minute deadline, no Job-level
  retry and bounded resource requests/limits.

Rendering is not deployment authorization. Release, GitOps integration, applying
RBAC/manifests and changing `suspend` require separate approval. Do not change
production images or the original daily CronJob merely to try this feature.

## Verification and operations

Read the inspector's structured `status`/`reason` output. It reports why a run
was skipped (`latest_parent_not_due`, `already_retried`, `writer_active`,
`no_recoverable_disconnect`, etc.) without emitting stored SQL/error payloads.
API permission/transport failures fail the inspector rather than treating missing
evidence as permission to take over.

For an actual recovery, verify all of the following:

1. exactly one child with the expected parent Job UID;
2. its account list, `recovered_from_run_id`, original windows and completed days;
3. successful Job/Pod exit and the final account checkpoint;
4. each recovered day's summary, attribution and active native publication,
   including all four amounts and publication pointers;
5. unchanged completed days and independent data freshness/serving health.

Unit tests cover the two-hour boundary, current scheduled parent selection,
failed-only admission, checkpoint races, API pagination/auth/error handling,
create conflicts, retained deduplication and the suspended hourly renderer.
One real recovery of AWS `131464424160` (Dec 3–5, 2026) was independently verified
before implementation; this does not establish runtime acceptance of the new
automatic inspector or other vendors. See also
[checkpoint resume operations](warehouse-resume-operations.md).
