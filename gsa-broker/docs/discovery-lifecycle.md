# Automatic discovery and access lifecycle (target design)

Decision: 2026-12-17. Planned, not implemented or enabled by the registration API
PR. The target is a periodic chain of **Advisory discovery → private-fork discovery
→ PR discovery → automatic authorization → automatic lease renewal**, including
published/closed advisories and deleted private forks. Operators configure the
trusted upstream scope and policy once; individual advisories do not require a
manual approval on every discovery or renewal. Builds still start from tirelease.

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
    G -->|available PRs| B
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

Automatic policy names trusted upstream IDs/names, enabled state, allowed callers,
lease duration, renewal window and scan/retry intervals. Audit its owner/revision;
automatic actions record controller identity and policy provenance rather than
claiming a human approved each advisory.

Separate immutable source identity/authorization generation from mutable
`lease_expires_at`, last verified time and renewal audit. Renew only near expiry,
after fresh checks of policy, draft state, fork ID/privacy, bot membership and
source access. Persist renewal atomically; do not re-add collaborators or accept
invitations on every renewal. Respect any policy hard deadline. A lease does not
extend or narrow the underlying GitHub PAT.

Current manual registrations retain fixed `expires_at`. That field is part of
`Registration.Fingerprint()`: implement a versioned model and explicit migration
before enabling renewal. Do not edit it repeatedly, or simulate renewal by posting
successive registrations that withdraw/re-grant access. Preserve existing manual
fingerprints and withdrawal history. Issuance, renewal and revocation must share
a consistent durable/concurrency boundary.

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
| Fork missing/null, repository 404 or item absent from a list | Suspend issuance/renewal and recheck binding and permissions. A single response or incomplete list does not prove deletion or successful withdrawal. |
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

## Implementation and activation

The registration API PR remains the manual API/single-store foundation. Follow-up
PRs add the discovery catalog, policy mode, versioned leases, automatic onboarding,
renewal and terminal cleanup. Existing live registrations are not automatically
converted or extended by this document change.

Validate with a non-sensitive canary: draft/fork/PR discovery permissions,
pagination/empty lists, deduplication, automatic access, renewal over restart,
manual suppression, publication, deletion versus permission loss, and uncertain
cleanup/retry. Enable selected upstreams in a separately reviewed deployment
change. Keep TokenReview until the NetworkPolicy/unified-authentication gates in
[the registration design](registration-api.md#planned-authentication-consolidation)
pass; this lifecycle plan does not remove them.

References: [repository advisories API](https://docs.github.com/en/rest/security-advisories/repository-advisories#list-repository-security-advisories),
[PR list API](https://docs.github.com/en/rest/pulls/pulls#list-pull-requests).
