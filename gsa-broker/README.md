# GSA onboarding controller

The single-instance worker supports fixed registrations and optional
[automatic discovery, authorization and renewable leases](docs/discovery-lifecycle.md).
For each configured upstream it discovers draft advisories, follows the private
fork binding, and lists PRs before onboarding the bot. The private ledger tracks
policy, renewal and terminal cleanup. No registration API is served. Restrict
configuration and ledger access to trusted operators.

The worker preserves other collaborators, adds the bot to the advisory, accepts
only a matching `write` repository invitation, and independently checks access
with the source credential. It persists grant intent before calling GitHub,
reconciles lost acceptance responses by actual access, and stops re-granting an
operation once its collaborator has been removed.

## Build and verify

```bash
go test -race ./...
go vet ./...
go build ./...
```

The catalog and credential HTTP APIs are defined in `internal/service/design`.
After editing the design, run `go generate ./internal` and commit the generated
service and HTTP server code, OpenAPI documents, and Goa version metadata in
`internal/service/gen`.

GitHub operations use `go-github/v93` and require Go 1.26 or later.

The Skaffold configuration follows the
repository's Ko build path. PR builds do not push images. Normal release builds
publish the trusted controller image through the existing release workflow.

## Configure and run

Start with `config.example.json`. Mount three **different** PATs from separate
Secrets: management, invitation acceptance, and source reading. The manager
must authenticate the configured admin ID; both bot credentials must authenticate
the configured bot ID. The source token is also used for advisory, private-fork,
PR and branch metadata probes. The invitation token never provides evidence of
source-read readiness. No GitHub App-token or shared PAT fallback is used.

Credentials are snapshotted at the beginning of each reconciliation and checked
before use, avoiding a token change between identity verification and mutation.
The next reconciliation reloads mounted token files, supporting Secret rotation.
The canary's existing single `repo` PAT cannot satisfy this worker's required
credential separation; isolated invitation/source token rollout and rotation
remain deployment prerequisites. `repo:invite` is a candidate scope for the
invitation credential and needs the target organization's canary validation.

A fixed registration has this shape (example IDs only).

```json
{
  "operation_id": "approved-operation-001",
  "approved_by": "security-operator",
  "approved_at": "2026-12-14T12:00:00Z",
  "expires_at": "2026-12-15T12:00:00Z",
  "enabled": true,
  "upstream_repo_id": 10,
  "upstream": "owner/upstream",
  "ghsa": "GHSA-aaaa-bbbb-cccc",
  "fork_repo_id": 20,
  "fork": "owner/private-fork",
  "inviter_user_ids": [1]
}
```

Add it to `registrations`. IDs and names are verified against GitHub; guessed
fork names and event-supplied invitation IDs cannot authorize access. Duplicate
JSON keys, unknown fields, duplicate operations/scopes and incomplete approvals
are rejected. Changing approval inputs requires a new `operation_id`.

```bash
go run ./cmd/gsa-broker -config /etc/gsa/config.json -ledger /var/lib/gsa-broker/ledger
```

`-once` processes a single reconciliation for controlled validation; exit zero
means the pass completed, not that every registration reached readiness. The
worker reloads configuration and credentials every minute by default. A mounted
configuration that changes identity, fork or approval input under an existing
operation is blocked. Process logs contain no GHSA identifiers, response bodies
or credentials; inspect the restricted ledger for operation-level diagnostics.

## States, revocation and persistence

The states are `registered`, `granting`, `awaiting_acceptance`, `access_ready`,
`revoked` and `blocked`. `access_ready` means source metadata and PR/branch
access were verified. It does **not** authorize a build or release: fixed-SHA
checkout and authenticated integration with the existing CI build path remain subsequent
slices. The current milestone reuses shared CI execution resources and requires
login-protected task/log reads; product tests, test gates and dedicated runtime
isolation are deferred. See [the current runtime contract](docs/runtime-contract.md).
Readiness also requires an empty `reason`, fresh `verified_at`, and an unexpired approval; an old ledger state is
not a reusable authorization decision.

For fixed registrations, removing the entry, setting `enabled=false`, or expiring it marks its
operation revoked. A bot grant made by this worker is then removed, preserving
other users and teams. Pre-existing grants are left alone; their operation is
locally revoked. Re-enabling the **same** operation does not reactivate it. A
new approval and operation ID are required. A new operation cannot race an
unfinished managed withdrawal of the previous operation on the same scope.

The ledger uses a private `0700` directory, `0600` files, atomic replacement,
file/directory fsync and an exclusive process lock. Run **one replica** on a POSIX
ReadWriteOnce persistent volume, using a recreate upgrade strategy. Restore the
ledger together with the approved configuration after disaster recovery; dropping
it loses revocation/ownership history and requires operator reconciliation.
A failed persistence operation stops the worker before further reconciliation.
This initial backend is not suitable for multiple replicas or shared network
filesystems without equivalent locking/durability guarantees.

Full-set collaborator updates have no documented compare-and-swap guarantee.
Coordinate operator membership edits with this worker; post-update checks detect
lost existing members but cannot make an external UI writer atomic. Remaining
rollout validation includes multiple users/teams, real credential rotation,
unknown/expired invitations, permission revocation and controller restart.

The standalone worker retains all three logical credential clients inside the
trusted control plane. It does not execute candidate code, fetch source bundles,
mount credentials into CI jobs, or implement disclosure, hotfix promotion or TiUP
publishing. The current rollout reuses existing CI resources without a dedicated namespace. Login access
to actual task/log read paths must be verified before exposing private builds;
this is not a claim of candidate-code or cross-run sandbox isolation.

Protocol references: [advisory updates](https://docs.github.com/en/rest/security-advisories/repository-advisories#update-a-repository-security-advisory),
[repository invitations](https://docs.github.com/en/rest/collaborators/invitations).

## Internal source credential endpoint

The controller can optionally serve `POST /v1/source-credential` over internal
HTTPS using `-credential-listen`, `-credential-policy`, `-credential-tls-cert`
and `-credential-tls-key`. With no listener configured it remains the original
worker. With the listener enabled, `-interval` must be at most one minute,
leaving two minutes of the readiness window for reconciliation latency.
Certificate files are re-read at TLS handshake time for renewal.

The endpoint accepts `{"repo":"example-org/private-fork"}` only from the
configured GitHub token broker ServiceAccount. `Authorization` carries the
relay's Kubernetes proof and `X-GSA-Caller-Token` carries the original workload
proof; both are independently validated with TokenReview. A separate policy
file holds relay/caller identities, not repository registrations:

```json
{"relay":{"namespace":"github-token-broker","service_account":"github-token-broker"},"callers":[{"namespace":"ee-cd","service_account":"gsa-checkout"}]}
```

Source credentials are released only for exactly one matching enabled,
unexpired registration, matching bot/fingerprint and fresh access-ready ledger
(no older than three minutes). Readiness includes a SHA-256 fingerprint of the
source credential snapshot validated by the controller. Rotation or a legacy
ledger without that fingerprint denies issuance until reconciliation validates
the new credential, including distinct credential and source-read checks. No
plaintext credential is written to the ledger. Each request rechecks source identity,
upstream/fork IDs, draft advisory and bot collaborator membership through GitHub.
It rechecks registration/ledger and token rotation after these live calls.
Registration failures are denied; no collaborator mutation is performed by this
endpoint. Responses/logs never expose upstream bodies or registration details
on errors. The controller remains the only ledger writer; API requests read
atomic on-disk snapshots, so they do not race on the mutable controller map.
GitHub/TokenReview transport failures, rate limits and service errors return a
sanitized 503; genuine identity or membership denials remain 401/403.

The response is `{"token":"...","source":"gsa"}` with no fake expiry and
`Cache-Control: no-store`. This is the existing source PAT, with its original
GitHub permissions and lifetime. Management/invitation tokens are never read by
the endpoint. Request concurrency, body/header sizes and upstream timeouts are
bounded. No API/GitHub credential is placed in the candidate source workspace.

GSA owns advisory registrations and the source caller allowlist. A new advisory
needs no duplicate caller/repository grant in GitHub token broker's App policy.
The general broker authenticates the caller and delegates only a single-repository
`contents: read` request matching its deployment-level `gsa.repository_patterns`
route, after App installation discovery explicitly returns not found. It checks
coverage without minting when App policy denies the request; an App-covered
repository stays subject to App policy and is never delegated to bypass it.
Configure a stable route once (for example `"*/*"`), then onboard each advisory
here. URL-only configuration still disables delegation. This endpoint independently
TokenReviews the relay/original caller and authorizes the exact registered fork;
a route match is not approval. Expired, disabled, revoked or unready registrations
are denied on every request. The returned PAT retains its original permissions
and lifetime, without the App token's repository-scope guarantee.

Deploy the service, TokenReview RBAC, TLS and caller policy first. Upgrade the git
helper and all HTTP client consumers before enabling the broker URL and fork
patterns. Checkout uses its projected Kubernetes identity instead of a source-PAT
Secret. The trusted controller and operator CLI retain their configured credentials
for reconciliation and source-pin validation. Publishing this service does not
enable common tibuild GSA creation.

### Optional read-only management API

The default process has no management listener. To enable the
[GET API](api/management.openapi.yaml), supply a separate `-management-listen`,
`-management-tls-cert`, `-management-tls-key`, `-management-audience` (Google
client ID), `-management-reader` (one verified Workspace email) and
`-management-upstream` (one approved numeric repository ID). Restrict ingress
to the gateway before enabling the listener. Use authenticated backend TLS,
remove cookies and Authorization at the route and forward only the OIDC ID
token in `X-Gsa-Id-Token`. The service verifies that token again.

After each round the single writer atomically publishes a detached summary.
A missing scope, startup or a failed configuration reload returns 503. A
partial round is marked incomplete. Always display observation age and treat
readiness as historical. Only the credential API can determine eligibility.
A reader cannot enable discovery, change policy, refresh a lease or request
credentials. To withdraw access remove the route, then the listener flags.
Keep the ledger, its single writer and the v2-compatible image.

## Advisory fork API

Set `-catalog-listen` (or `GSA_CATALOG_LISTEN`) to enable the dedicated HTTPS
listener. It uses the same TLS files as the credential listener. Requests to
`GET /v1/upstreams/{upstream}/advisory-forks` use an `owner~repository` key such as
`pingcap~tidb`. A proxy can publish the API under any external prefix.

The response lists advisory IDs, private fork repositories and open PR
numbers observed on each fork. It includes currently access-ready forks
with a fresh automatic discovery snapshot, even when a fork has no open
PRs. A fork onboarded solely by fixed registration has no discovery snapshot
and is absent.

```json
{
  "forks": [
    {
      "advisoryId": "GHSA-aaaa-bbbb-cccc",
      "repository": "example/private-fork",
      "openPullRequestNumbers": [7]
    }
  ]
}
```

Deploy the listener behind an authenticating gateway and restrict direct
network access to the gateway. Repository grants belong in the gateway's
authorization service. Broker reads its config and ledger to produce the
catalog for the requested upstream.
