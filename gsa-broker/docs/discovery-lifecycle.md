# Automatic discovery and access lifecycle

Discovery is opt-in. The worker runs **Advisory discovery → private fork →
open PR → automatic authorization → lease renewal** on each reconciliation
interval. Operators configure upstream policies once. Builds remain a separate
release operator action through tirelease. No registration API or UI is exposed.

## Discovery and authorization

```mermaid
flowchart LR
    P["Security / operations owner<br/>Configure upstream scope and automatic policy"]
    A["GSA broker<br/>Discover advisories"]
    F["GSA broker<br/>Resolve authoritative private_fork"]
    R["GSA broker<br/>Discover PRs"]
    G["GSA broker<br/>Register, grant bot access, accept invitation and verify"]
    L["GSA broker<br/>Revalidate and renew finite lease"]
    X["GSA broker<br/>Stop issuance/renewal, clean up owned access and archive"]
    B["Release operator / tirelease<br/>Select PR and start build"]
    T["tibuild<br/>Pin SHA and submit build"]
    P --> A --> F --> R --> G --> L
    L -->|still eligible| L
    A -->|published / closed| X
    F -->|confirmed old-fork deletion| X
    L -->|terminal / revoked| X
    G -->|source access ready| B
    B -. "tibuild API" .-> T
    classDef manual fill:#fff3df,stroke:#d88720,color:#583800;
    classDef planned fill:#f0e7ff,stroke:#8054c7,color:#472576;
    classDef automatic fill:#e8f5e9,stroke:#489657,color:#184524;
    class P,B manual;
    class A,F,R,G,L,X planned;
    class T automatic;
```

Scan only explicitly configured upstreams, paginate, and deduplicate advisories by
upstream repository ID/GHSA. Resolve the fork from the advisory's `private_fork`;
never infer authorization from its name. Wait when no fork or PR exists. Track
known advisories individually as well as listing drafts, so publication or closure
cannot silently disappear from the discovery set.

Discover PRs using a trusted discovery/management identity with verified access
to the private fork. A source bot not yet onboarded cannot be assumed to read PRs.
Preflight this access before enabling the requested order; otherwise report
`blocked_discovery_access` instead of waiting for a PR that cannot be enumerated.
Store necessary IDs, PR states/base/head SHA and observation times, not patch or
vulnerability bodies. After the chain succeeds, create desired registration in
the single store and reuse managed collaborator/invitation/readiness reconciliation.
No discovery task starts a build, publishes an advisory or creates/deletes a fork.

## Policy and renewable leases

Add an optional `discovery` array to the existing broker config. This example
allows seven-day leases, checked every worker interval (default one minute)
and renewed within the last day. Set these values according to operating policy.
Use the exact canonical upstream name and numeric ID. Omit the array or set
it to `[]` to disable automatic grants and retire existing automatic operations.

```json
{
  "discovery": [
    {
      "upstream": "example-org/example-repo",
      "upstream_repo_id": 10,
      "owner": "security-team",
      "revision": "r1",
      "lease_seconds": 604800,
      "renew_before_seconds": 86400,
      "inviter_user_ids": [12345],
      "paused": [],
      "resume_generation": {}
    }
  ]
}
```

The worker takes the management identity as the default inviter when no inviter
IDs are supplied. Optional `not_after` is an RFC3339 hard stop. The existing
credential caller allowlist still applies. A change in the upstream policy
(including revision, except per-advisory pause/recovery controls) retires the old
generation before onboarding under the new policy. Each automatic record carries
the controller actor, policy owner/revision, policy hash and original approval.
Use a renewal window longer than the scan duration and expected retry delays.

To pause an advisory add its GHSA to `paused`. Wait until the catalog records
the pause. Removing the entry alone will not restore it. To explicitly restore
it, remove it from `paused` and increase `resume_generation` for the GHSA above
the last observed value, for example `{"GHSA-aaaa-bbbb-cccc":1}`. The same
recovery mechanism applies to external bot removal and reopened advisories.
An existing manual registration takes precedence while configured. Removed
manual registrations require explicit recovery after withdrawal before automatic
adoption. A new automatic grant requires an open PR whose head belongs to the
verified private fork. Its base must match the pinned upstream or the same fork
by repository ID. Existing grants can renew when individual PRs close.

Separate immutable source identity/authorization generation from mutable
`lease_expires_at`, last verified time and renewal audit. Renew only near expiry,
after fresh checks of policy, draft state, fork ID/privacy, bot membership and
source access. Persist renewal atomically; do not re-add collaborators or accept
invitations on every renewal. Respect any policy hard deadline. A lease does not
extend or narrow the underlying GitHub PAT.

Manual registrations retain fixed `expires_at` and their original fingerprints.
The first scan upgrades the private ledger atomically to a version 2 document
with `records` and a `catalog` keyed by upstream ID/GHSA. Each lease lives on its
own record. Renewal updates the lease deadline and audit event without changing
the original approval fingerprint. The existing ledger writer lock and file
permissions apply. Credential reads check current policy, catalog status and
lease, then repeat the check after live GitHub verification under a read lock
that excludes ledger replacement until the response is written.

A temporary failed check cannot renew a lease. Retry with backoff; source issuance
still requires fresh readiness and live validation. If an expired lease has been
withdrawn, recovery uses a new generation after prior managed cleanup. Manual
pause/revoke, including externally observed removal of the managed bot, creates
a durable suppression at advisory scope. Scanning, renewal or fork replacement
cannot undo it; explicit recovery is required.

## Lifecycle behavior

| Observation | Action |
| --- | --- |
| No fork / no PR yet | Record waiting state and retry; do not grant initial access. |
| Eligible draft/fork/PR and active policy | Automatically register/onboard; issue only after verified readiness; renew on successful checks. |
| PR update/close/merge | Refresh PR metadata; retain pinned build history. One PR ending does not terminate a multi-PR advisory. |
| Authoritative advisory state is published or closed | Persist terminal state, stop new issuance/renewal and pending onboarding, clean up managed access and archive even if the fork still exists. Explicit recovery is required after reopening. |
| Fork missing/null or inaccessible | Suspend issuance and renewal. Recheck the binding on a later pass. Repeated absence of the binding plus a 404 for the previous repository ends the old grant as `fork_removed`. A 404 alone does not prove deletion. Absence from a draft list triggers a direct check. |
| Old-fork deletion confirmed by authoritative binding and access checks | End the old lease/generation, clean up owned access and keep audit history. Never bind by reused name. A newly bound fork ID requires the full discovery chain and a new generation, respecting suppression. |
| GitHub failure, rate limit, management/source permission loss | Mark unavailable/blocked, stop issuance/renewal and retry; do not classify as publication/deletion or blindly re-grant. |
| Expiry, policy disabled or upstream removed | Stop issuance/renewal and withdraw managed access. |
| Manual pause/revoke or externally removed bot | Stop and persist suppression; no automatic reactivation. |

Unknown deletion stays unknown/blocked. Metadata discovery is eventually
consistent; source issuance retains live checks. Local issuance blocking and
external cleanup have separate status: clean up only ledger-owned bot grants,
preserving other collaborators. Cleanup must handle published advisories and
missing forks without reusing draft-only grant preconditions. If GitHub cannot
confirm or perform removal, keep `cleanup_pending`/`cleanup_blocked` and retry or
surface it; do not report success. Already issued PAT access converges through
GitHub withdrawal, not merely local lease changes.

Keep advisory/fork/PR IDs, policy revisions, generations, renewal and cleanup
events after resource removal. Keep built artifacts and customer-link expiry
independent; no automatic deletion of artifacts or extension of delivery links.

## Activation and recovery

Back up the PVC and configuration before enabling the first upstream. The
version 2 reader accepts old ledgers. Once discovery has saved a snapshot,
use a version 2 capable binary for recovery, even after removing the policy.
Restoring a pre-discovery backup without reconciling subsequent grants loses
withdrawal history. To stop automation, remove the discovery policies and let
this worker complete outstanding cleanups. Inspect the private catalog and
records for unresolved membership changes before retiring the worker.

Restarts and redeployments must mount the same persistent volume. A missing
ledger file initializes an empty store. Discovery cannot reconstruct prior
ownership, withdrawals or suppression from GitHub alone. To migrate, stop the
old writer, snapshot the volume or copy the committed `ledger.json`, and
verify the restored file checksum, ownership and permissions (0700 directory,
0600 file) before starting one replica with matching policies and identities.
Check managed grants and pending cleanups against GitHub before resuming
issuance. The file lock cannot coordinate writers on separate volume copies.

Verify the management identity can list draft advisories and read PRs before
the bot joins using a non-sensitive canary. Check actual invitation senders.
Do not treat a successful empty list as proof of access. A scan follows GitHub
pagination and honors rate limit retry timestamps. Each authorized request
still checks membership, source identity and fresh readiness. TokenReview and
its RBAC remain required until NetworkPolicy enforcement and trusted identity
propagation through unified authentication are verified separately.

References: [repository advisories API](https://docs.github.com/en/rest/security-advisories/repository-advisories#list-repository-security-advisories),
[PR list API](https://docs.github.com/en/rest/pulls/pulls#list-pull-requests).
