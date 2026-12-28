# Dashboard backend identity boundary

## Policy and scope

Every company Workspace user may read Dashboard data. No team-level RBAC or new
login flow is required. Google Workspace Internal OIDC at Envoy remains the
browser login mechanism; the application independently verifies Google's signed
ID token so that a direct Service or Pod request cannot skip identity checks.
An explicitly scoped API Key is the alternative machine identity described below;
it does not grant company-user identity or general Dashboard access.

The 2026-10-29 read-only investigation found anonymous `200 application/json`
responses from `/api/v1/pages/cost-sources` over both Service and Pod IPs, including
from `jenkins/jenkins-0`. Public `/dashboard/api/...` requests instead redirected
to Google, and an external account was rejected with `403 org_internal`.
These observations demonstrate an internal bypass, not anonymous public access.
The GKE cluster's NetworkPolicy add-on was disabled, so a policy manifest alone
would not establish this boundary.

This change protects HTTP APIs, frontend/static files, and OpenAPI/docs before
routing, validation or SQL. Only exact GET/HEAD `/healthz`, `/livez` and `/readyz`
paths are exempt. Readiness still checks Google authentication configuration and DB
connectivity; liveness does not depend on either. API-key configuration is checked
only on key-bearing requests, so a malformed machine configuration does not evict
working browser-serving Pods. There are no WebSocket routes.

## Credential contract

Envoy forwards the **decrypted Google ID token**, not the opaque access token or
an email assertion, in exactly one `X-CI-Dashboard-ID-Token` request header.
The backend verifies:

- RS256 signature against public certificates from the fixed Google OAuth certs
  endpoint, with a bounded token size;
- Google issuer, the configured OAuth client audience, issued-at and expiration
  (with a 30-second clock-skew allowance);
- nonempty subject/email, and matching authorized party when `azp` is present;
- strict boolean `email_verified: true` and a signed `hd` Workspace domain from
  the configured exact allowlist. An email suffix alone does not grant access.

The Google verification library performs signature/time/audience verification.
Fetched PEM key material is parse-validated before caching; malformed provider
key material returns 503 with the retry cooldown, rather than caching a broken
key and misclassifying valid users as 401. Tests exercise Google's X.509 PEM
certificate format.
No client secret or signing private key is copied into the application. The
application ignores `Authorization`, cookies and self-reported identity headers.
A direct caller with a valid, intended-audience company ID token is authorized:
identity, not the network path, is the trust boundary. Token holders must keep
these bearer credentials confidential; the gate does not provide immediate
revocation before token expiry or replace database/workload isolation.

Certificate downloads have a five-second HTTP timeout, run off the ASGI event
loop, and are shared under a lock. Known, unexpired cached keys remain usable
without waiting for an unknown-key refresh. Other followers wait at most 100 ms
for an in-flight fetch, then return 503 rather than occupy worker threads for
the full download.
Certificate cache lifetime follows the advertised `max-age`, floored at 60 seconds
and capped at one hour; without `max-age`, it is one hour. Unknown key IDs may
force a refresh, but a ten-second cooldown after every successful or failed fetch
prevents attacker-controlled key IDs from causing repeated downloads. A newly
rotated key may return 401 during that cooldown, then succeeds after a refresh
retrieves it. Refresh failures return 503; valid unexpired cached keys remain
usable, but expired keys are never used during outages. Protected API responses
are `private, no-store`.
Credentials, claims and verifier exception details are not returned or logged.
Missing/invalid configuration logs only the affected environment variable name,
once per variable per process; values are never included.

## Machine API Key contract

The first machine client is `flaky`. The backend's `API_KEY_ALLOWED_PATHS` contains
17 exact GET paths: the eight `/api/v1/flaky/...` query APIs, `/api/v1/pages/flaky`,
and its eight finite JSON sections. These JSON APIs are not frontend HTML.
No wildcard, path template, Cost, Utilization, filter-discovery, freshness,
frontend/static, docs, or write access is granted. Existing query parameters and
validation remain unchanged; endpoint access is not repo/team row-level isolation.

Calls use exactly one `X-CI-Dashboard-API-Key` header containing a 43-character
base64url credential generated from 32 random bytes. Presence of this header
selects machine authentication; empty, duplicate, malformed, unknown, or expired
keys return 401, **without falling back to a valid Google credential**. A valid
key outside its exact path/method permissions returns 403 before routing/SQL.
Noncanonical encoded paths are denied rather than redirected into permissions.
Self-reported client/email headers, cookies and URL parameters are not credentials.

`CI_DASHBOARD_API_CLIENTS_JSON` is an app-only Secret-backed JSON array. Each
record has exactly `client_id`, `allowed_paths`, and `keys`; each key has exactly
`sha256` (64 lowercase hex characters) and `expires_at` (RFC3339 UTC ending in
`Z`). Client IDs match `[a-z0-9][a-z0-9_-]{0,63}` and are unique. Paths must be
nonempty literal members of the 17-path source allowlist. Normally one key is
active per app; at most two are accepted for rotation, with digests globally
unique. Unknown/duplicate JSON fields and malformed records fail closed.
See the [design schema](api-key-auth-design.md#41-一个配置不建数据库).

Missing configuration disables key access; `[]` revokes every client. Invalid
configuration returns 503 only for the key branch and logs the variable name
once per process, without values. Both successful and failed parsing are cached
until process replacement; expiry is checked on each request. Google requests
and shared readiness do not load this configuration. Every key-branch response,
including validation errors and unhandled 500s, is `private, no-store`.

Raw keys belong only in caller-specific Secret Manager Secrets. Dashboard gets
only hashes/expiry/permissions via `ee-gcp-sm` → ExternalSecret
`apps/ci-dashboard-api-clients` → Secret `ci-dashboard-api-clients`, key
`clients.json` → required app `secretKeyRef`. Missing this required Kubernetes
Secret/key can prevent new Pods starting: provision and verify it before rollout.
Never inject these settings into jobs, OAuth Secrets, Git, logs, or browser code.

The `ee-ops` source declares two exact-GET HTTPRoutes, `ci-dashboard-key-read`
(8 direct APIs) and `ci-dashboard-key-pages` (9 JSON aggregate/section APIs), on
`prow.pingcap.net`. They use the existing `/dashboard/api/v1/...` URLs and rewrite
to the same `/api/v1/...` handlers with query parameters preserved; no separate
`/dashboard-api/` prefix is used. Each match also requires the presence of
`X-CI-Dashboard-API-Key` (RegularExpression `.*`, including an empty value).
Without that header, requests retain the existing Google browser route. A present
invalid/empty key selects machine authentication, never Google fallback. Paths or
methods outside these matches may still follow the Google/CSRF browser route;
the public ingress need not return the backend's direct-request denial status.

Both Key routes have reviewed backend-auth boundary exceptions and no inherited
Google/CSRF policy. They strip `Cookie` and `X-CI-Dashboard-ID-Token` before
forwarding, and `Set-Cookie` from responses; browser ID-token forwarding and
OIDC/CSRF remain unchanged. The backend independently verifies keys even on
Service/Pod requests, where a present API-key header still takes precedence over
any Google token. `api_client_id` is audited, while `verified_company_email`
remains unset. No raw
key, digest, token, query or unregistered path is included in authentication logs.
The API also uses a standard logging filter to omit query strings from Uvicorn
access records while retaining method/path/status. This is tested with default
access logging, not `--no-access-log`; upstream gateway/LB log privacy still needs
its separately authorized rollout check.

**No machine route is enabled by merging application code alone.** Generate the
formal key immediately before the separately authorized deployment; ship a
verified supporting backend image and the Secret first. Then validate key access
and denials before opening both approved machine routes. Keep browser OIDC/CSRF intact;
do not guess a release tag or merge activation config before prerequisites exist.

Rotation is manual: publish a second hash, force-sync the ExternalSecret, confirm
the target Secret version, restart all app Pods and check real requests; switch
the caller, then remove the old hash and repeat. Revocation is not complete until
all serving Pods reject the old key. A Secret update does not refresh environment
variables. Emergency containment/rollback must remove **both** `ci-dashboard-key-read`
and `ci-dashboard-key-pages` through GitOps and verify neither exists
in the effective data plane after reconciliation. Removing just one leaves the
other API group exposed; removing both still does not revoke internal direct
access. Follow the [canonical ops runbook](https://github.com/PingCAP-QE/ee-ops/blob/main/docs/credential-rotation/dashboard-api-key.md)
for staged activation and all-replica credential revocation.

The approved initial callers are low-frequency (one in-flight request per app,
at least a minute between scheduled fetches, failure backoff). This is a caller
contract, not enforced throttling or demonstrated capacity/abuse protection.
For the probe limits and remaining rollout checks, see the
[isolated probe evidence](api-key-auth-probe.md).

## Required deployment configuration

**Application merge alone is not a production remediation.** Coordinate the
following `ee-ops` configuration with the application image rollout.

The deployed Envoy Gateway v1.9.0-rc.1 CRD supports `oidc.forwardIDToken`. Keep
OIDC, token encryption, CSRF, and refresh enabled. Retain the `openid`, `email`
and `profile` scopes: `email` is required for the email/verified-email claims.
Google must also emit a signed Workspace `hd` claim matching an approved domain;
requesting scopes or having a company-looking email address does not replace it.
Extend the existing
`apps/ci-dashboard-oidc` SecurityPolicy without adding auth pass-through:

```yaml
spec:
  oidc:
    # Keep the existing issuer, client references, scopes and redirectURL.
    forwardIDToken:
      header: X-CI-Dashboard-ID-Token
```

Do not forward an access token in place of the ID token, disable cookie token
encryption, or treat a forwarded email as a signed credential. Envoy owns the
forwarded token header; the backend nevertheless independently verifies it.
The actual deployed CRD and Envoy configuration must support this field, rather
than relying only on a manifest rendering successfully. The verified data-plane
version was Envoy v1.39.0. Its [OAuth2 filter source](https://github.com/envoyproxy/envoy/blob/v1.39.0/source/extensions/filters/http/oauth2/filter.cc#L885-L919)
removes a client-supplied forwarding header before authentication, then
[decrypts and forwards the ID token](https://github.com/envoyproxy/envoy/blob/v1.39.0/source/extensions/filters/http/oauth2/filter.cc#L1125-L1189).
[Refresh forwards the replacement token](https://github.com/envoyproxy/envoy/blob/v1.39.0/source/extensions/filters/http/oauth2/filter.cc#L1569-L1638)
only when the provider supplies a new `id_token`; this still needs real Google
session-refresh validation, not just source inspection.

Add these environment entries to the Dashboard **app** HelmRelease values:

```yaml
- name: CI_DASHBOARD_OIDC_CLIENT_ID
  valueFrom:
    secretKeyRef:
      name: ci-dashboard-oidc
      key: client-id
- name: CI_DASHBOARD_OIDC_HOSTED_DOMAINS
  value: pingcap.com
```

Confirm the approved Workspace `hd` domain(s) before rollout. Multiple approved
domains may be supplied as a comma-separated exact list, not wildcard/suffix
patterns. The audience must match the client used by the Dashboard OIDC policy.
`CI_DASHBOARD_AUTH_DISABLED` is no longer read by the application: no environment
value can disable authentication in the production entrypoint.

Authentication is always enforced by the production entrypoint. Missing/invalid configuration produces
503 for protected paths and readiness, never anonymous access. Missing, invalid,
expired or forged tokens produce 401; a verified noncompany/unverified-email
identity produces 403. Certificate unavailability produces 503, not fail-open.

### Rollout and validation

1. Prepare/review the gateway forwarding and app environment changes in
   `ee-ops/apps/gcp/ci-dashboard/{security-policy,release}.yaml`. They can precede
   the new image: the old application ignores the extra environment/header,
   but remains vulnerable until the new app is deployed. Confirm the live
   SecurityPolicy is Accepted before proceeding.
2. After app merge, derive the exact image tag from the successful release
   workflow and verify the published image; do not guess a future tag. Before
   replacing the working app, verify HTTPS egress from a Dashboard pod to the
   fixed Google certs endpoint. Use an authorized private canary of that new
   image, with the same app environment and Envoy OIDC forwarding, to exercise
   a company user's authenticated API request. Require 200 for that request and
   401 without credentials; this checks the actual forwarded token's audience,
   authorized party, Workspace domain and verified-email conditions. Record only
   pass/fail results: do not dump tokens or claims into logs, files or chat.
   Readiness alone is not sufficient: it checks configuration presence/shape,
   not a real token or ongoing certificate reachability. Halt the main rollout
   if the canary or cert egress fails. Canary/route changes require rollout
   authorization and are not performed by this code change.
3. Once the canary passes, roll out that same verified image with the required
   environment entries. No cluster CNI or database change
   is needed. A failed readiness check should stop the rolling replacement;
   do not replace the production entrypoint with the development server.
4. Confirm `/livez` and `/readyz`, company browser login and Cost/CI reads. Test
   session refresh as well as initial login. The browser needs no new header or
   frontend token storage: Envoy forwards the token after OIDC authentication.
5. Repeat unauthenticated Service and Pod requests from the worker and a
   separate namespace; sensitive paths must return 401, with no SQL/data access.
   Verify fabricated email headers and fake token signatures do not change this.
6. Confirm external accounts remain rejected, public anonymous API requests
   still redirect to Google, and cost/owner responses do not enter shared caches.
7. Only after these checks, submit the deployment and test evidence to security
   for verification. Do not claim a production fix or clean rescan from unit
   tests or PR merge alone.

Rollback to the previous image reopens the internal bypass and needs explicit
approval. Gateway forwarding/environment can remain in place during an approved
rollback. There is no production environment switch for disabling authentication.

## API container security defaults

The app image runs as UID/GID `10001:10001`; installed code and static files remain
root-owned and read-only to that user. The Dashboard chart defaults to non-root
UID/GID 10001, `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`,
`capabilities.drop: [ALL]`, and pod `seccompProfile.type: RuntimeDefault`.
The API writes no application files at runtime and bytecode generation is disabled;
no temporary writable volume is added. The existing optional CA Secret mount stays
read-only. These defaults apply only to the Dashboard API, not jobs, and do not
change resources. Confirm the effective security context and any `env`/volume
or command overrides during the separately authorized image/Helm rollout.

## Local development and regression tests

`make api` and `make api-tidb` launch the separate `scripts/dev_api.py` development
server, bound explicitly to `127.0.0.1`. A manual equivalent is
`PYTHONPATH=src python scripts/dev_api.py`. This entrypoint is outside the installed
Python package and is not copied into `Dockerfile.app`. Do not expose it externally
or use it with untrusted real data. `make api-tidb` retains its existing local DB
environment preparation; it does not install or start a database.

Only browser identity is omitted in the development app; no company email is
fabricated, so Utilization's email allowlist still denies anonymous access.
Any explicit API-key header (even empty/invalid/duplicate) still selects the
unchanged production key validator and exact permissions. Development readiness
checks the configured DB without requiring Google configuration. Production
readiness always checks Google configuration and returns 503 if it is missing,
regardless of the old `CI_DASHBOARD_AUTH_DISABLED` variable. `make api-tidb`
preparation reads Kubernetes Secrets using the current context; do not run it
without separate authorization for that environment. Use a local SQLite URL with
`make api` for offline development.

Existing query tests explicitly substitute this non-shipping development
middleware. The dedicated auth suite restores the production middleware and
uses generated RSA keys plus mocked public
certificate HTTP responses; no live credentials, provider calls or real cost
records are needed. It covers actual app routes, signed claim checks, signature
forgery, duplicate headers, clock skew, certificate rotation/caching/failure/concurrency,
fail-closed configuration, probes, and the authenticated cost-sources route.

```bash
cd ci-dashboard
PYTHONPATH=src python -m pytest tests/api/test_auth.py tests/test_api_main.py tests/test_dev_api.py
COVERAGE_FILE=/tmp/ci-dashboard.coverage python -m pytest \
  --cov=src/ci_dashboard --cov-report=term-missing
```

These are backend boundary tests, not a claim that real Google login, Envoy
forwarding, token refresh, or production deployment have been tested after this
change. Those checks belong to the authorized coordinated rollout above.
