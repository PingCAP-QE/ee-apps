# Advisory registration API (draft)

Status: implementation for review; disabled by default, not deployed. This is the
next onboarding usability increment before P1 product tests/test gates.

## Advisory delivery flow

Orange nodes require a person; green nodes are automatic. Purple marks the
registration API under implementation. The dashed edge is tirelease calling
existing tibuild APIs; this PR does not change tirelease or add automatic builds.

```mermaid
flowchart TD
    M1["1. Repository maintainer / security owner<br/>Create draft advisory, private fork and fix PR"]
    M2["2. Security / operations operator<br/>Register advisory through GSA broker API<br/>IN IMPLEMENTATION"]
    A1["GSA broker<br/>Resolve source, grant bot access, accept invitation, verify readiness"]
    M3["3. Release operator via tirelease<br/>Start a GSA PR build"]
    A2["tibuild API / worker<br/>Pin SHA and submit synthetic PR event"]
    A3["GitHub token broker + GSA broker + Tekton<br/>Source credential, checkout, compile and package"]
    A4["Google Artifact Registry<br/>Store artifacts in private security repository"]
    M4["Employee<br/>Log in to tibuild / dl and download"]
    M5["4. Delivery requester<br/>Submit customer download request to delivery-approval"]
    M6["5. Another configured approver<br/>Review artifacts, purpose and expiry"]
    A5["delivery-approval + dl-management + Lark<br/>Issue timed link and notify requester"]
    M7["6. Delivery requester / customer<br/>Share link; customer downloads through dl-public"]
    M1 --> M2 --> A1 --> M3
    M3 -. "tibuild API call" .-> A2
    A2 --> A3 --> A4
    A4 --> M4
    A4 --> M5 --> M6 --> A5 --> M7
    classDef manual fill:#fff0d9,stroke:#df8b16,color:#402800;
    classDef automatic fill:#e8f5e9,stroke:#409457,color:#173d22;
    classDef implementing fill:#ede0ff,stroke:#8540c7,stroke-width:3px,color:#35145c;
    class M1,M3,M4,M5,M6,M7 manual;
    class A1,A2,A3,A4,A5 automatic;
    class M2 implementing;
```

Registration expiry controls source credentials and managed collaborator access.
Customer download expiry/revocation is independent. Merge, disclosure and formal
publication remain coordinated by security/release owners; neither a successful
build nor delivery approval performs those actions.

## Contract

The existing internal HTTPS listener hosts these opt-in endpoints:

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/v1/registrations` | Register an advisory asynchronously; requires `Idempotency-Key` |
| GET | `/v1/registrations/{id}` | Query the approved input and last observed controller status |
| POST | `/v1/registrations/{id}/revoke` | Disable the desired registration; repeat calls are harmless |

Create input has only `advisory_url` and `expires_at` (RFC3339). The server accepts
only canonical HTTPS github.com advisory paths, resolves the upstream/fork IDs
with the existing management identity, and verifies a draft/private-fork binding.
The operator cannot supply repo IDs, approval identity, bot identity, invitation
IDs, a PAT or a source credential. Approval time/actor and operation ID are server
assigned; invitation senders come from static management policy.

Successful create returns 202 and the registration ID/Location. Background
reconciliation grants/checks access; 202 is not access-ready or build success.
A same-actor/key/input retry returns the original registration without re-enabling
it. Key reuse with different input returns 409. Another active registration for
the same advisory/fork conflicts. A new operation after revocation or expiry
requires a new authenticated create; no update/renew endpoint silently changes
immutable approval inputs. Reconciliation withdraws the older operation before
granting the replacement.

This is the current manual-registration contract. The confirmed follow-up target
is [automatic discovery, authorization, renewable leases and lifecycle cleanup](discovery-lifecycle.md),
which uses an explicit upstream policy instead of per-advisory human approvals.
It requires a versioned lease model; this PR does not implement automatic renewal
or convert existing fixed-expiry registrations.

Read responses expose approved source metadata and observed state only, never
PATs, token-file paths, credential fingerprints, raw ledger events or upstream
error bodies. Revocation disables source issuance immediately after its durable
acknowledgement; bot removal is asynchronous. Existing issued PATs retain their
original permissions/lifetime until GitHub collaborator removal takes effect.

## Authentication and authorization

The current implementation uses `Authorization: Bearer
<Kubernetes-authenticated credential>`. TokenReview
returns the principal; exact `operators` may create/read/revoke, and optional
`readers` may query. `approved_by` is that principal, never a body/header actor.
GKE recognizes the existing operator's Google access token (read-only preflight
confirmed this); automation may use an explicitly allowed ServiceAccount subject.
No new Google SA is needed. Source callers/relay gain no management access.

### Planned authentication consolidation

Decision (2026-12-17): centralize authentication at the trusted entry points and
retain GSA authorization/lifecycle decisions in this service. Keep the two broker
deployments. This PR retains the existing TokenReview implementation and RBAC;
it does not introduce a bypass flag or remove authentication.

For source requests, the GitHub token broker's authenticated entry point verifies
the original workload. Enforced NetworkPolicy restricts application ingress to
the designated broker Pods/namespaces; the management listener accepts only its
designated authentication gateway. Keep TLS and restrict control over trusted
workloads/labels. NetworkPolicy alone cannot establish the original caller's
identity or HTTP permissions.

The trusted broker/gateway must remove or overwrite client-supplied identity
fields and convey the verified principal over the controlled connection. Missing,
conflicting or invalid identity fails closed. The exact identity propagation
protocol must be specified and reviewed in the migration PR. Browser management
uses the unified Google OIDC entry point; automation uses the unified machine
authentication entry point. Preserve the real operator as `approved_by`, rather
than substituting the relay's identity.

GSA keeps its caller allowlist, management `operators`/`readers`, allowed upstreams,
TTL limits, exact registrations, immutable IDs, expiry/revocation, fresh readiness
and live GitHub membership checks. Source access does not grant management access.
App authorization and the installation-first delegation rules remain unchanged.

Remove duplicate GSA TokenReview only in a separately reviewed follow-up after:

1. Data-plane tests prove the intended broker/gateway paths work and ordinary
   workloads cannot bypass them through Service addresses, Pod IPs or another
   application listener. Policy manifests or Ready Pods alone are insufficient.
2. Both machine and management entry points verify identities, overwrite forged
   identity fields and reject missing/invalid/duplicate identities and dependency
   failures. Observe-only decisions do not qualify as enforced authentication.
3. Positive App/GSA requests and negative caller/operator, registration,
   expiry/revocation/readiness, upstream-scope and permission tests pass without
   recording tokens in evidence.

Migrate and validate both entry points before removing the now-unused
`internal/credentials/tokenreview.go`, client initialization and dedicated
TokenReview ClusterRole/Binding. Retain them while either path still depends on
TokenReview. Roll back to the original authenticated path on failure; do not
restore service by allowing unauthenticated traffic or weakening network rules.

### Current management policy

The separate policy is hot-read from `-registration-policy`:

```json
{
  "operators": ["security-operator@example.com"],
  "readers": [],
  "allowed_upstreams": ["example-org/example-repo"],
  "max_ttl_seconds": 604800,
  "inviter_user_ids": [12345]
}
```

Use `"*"` in `allowed_upstreams` only as an explicit deployment-wide decision.
An omitted inviter list defaults to the configured management user. Empty operator
or upstream lists, invalid identities/TTL/inviter IDs fail closed. The API has
bounded body sizes/concurrency/timeouts and no browser cookie auth or frontend.

Example request (synthetic source; send operator proof only through an approved
local client, without recording the bearer token in shared logs):

```http
POST /v1/registrations
Authorization: Bearer <operator-proof>
Idempotency-Key: advisory-onboarding-001
Content-Type: application/json

{"advisory_url":"https://github.com/example-org/example-repo/security/advisories/GHSA-aaaa-bbbb-cccc","expires_at":"2026-12-23T00:00:00Z"}
```

Registration success returns a generated `reg-...` ID and a relative `Location`.
The query reports last observed controller state with `verified_at`; it is not
a reusable credential authorization decision. Source issuance continues to check
fresh readiness and live GitHub identity/membership on each request. Errors are
sanitized: 400 invalid input, 401 invalid proof, 403 denied principal/upstream,
404 unknown operation, 409 conflicting approval/idempotency key, 502 metadata
lookup failure, and 503 unavailable policy/storage/TokenReview or capacity.

## Persistence and migration

Keep the existing single replica, Recreate strategy, PVC and lifetime ledger lock.
Store desired registrations separately from reconciliation/ownership history in a
private registry JSON file next to `ledger.json`. API mutations serialize and use
atomic writes plus file/directory fsync. Source authorization shares a read lease
with management writes, so a revoke cannot acknowledge while a credential response
is being authorized/emitted. Controller writes remain single-threaded; HTTP
status reads use atomic disk snapshots rather than the controller's mutable map.
A registry persistence error poisons issuance and stops the process.

Migration is explicit and offline, using the same ledger lock:

1. Back up the existing ledger/config and stop the worker. Keep its PVC and IDs.
2. Run `-import-registrations` with the old config and `-registration-file` in the
   ledger directory. Import preserves approval fingerprints and withdrawal history;
   it never grants access and never overwrites an existing registry.
3. Remove registrations from the old GCP config once, retaining static identities,
   credential paths and PAT Secrets. Enable the new file and management-policy flags
   on the worker/HTTPS listener. File mode requires an empty legacy registration
   list and a valid registry file bound to the configured identities. Missing or
   corrupt files deny access without fallback. There is one desired source.
4. Validate readiness/denials before opening management access. Then new advisory
   operations use the API only; no general-broker policy or Secret updates per advisory.

Import command, run with the worker stopped and the same mounted PVC/config:

```bash
gsa-broker -config /etc/gsa/config.json -ledger /var/lib/gsa-broker/ledger \
  -registration-file /var/lib/gsa-broker/ledger/registry.json -import-registrations
```

Runtime adds `-registration-file /var/lib/gsa-broker/ledger/registry.json` and
`-registration-policy /etc/gsa/registration-policy.json` to the existing worker's
internal credential HTTPS listener/TLS/policy flags. A registration file without
the management policy/listener is rejected. Import cannot run with a listener,
`-once`, or a management policy; it does not read PAT files or contact GitHub.

Default legacy config mode is unchanged. Do not enable this draft in production
before review/migration. To roll back after API writes, stop the process and export
its current desired state while preserving the same ledger; never restart an old
binary against the stale pre-migration registration Secret.
