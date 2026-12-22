# github-token-broker

In-cluster service that mints least-privilege GitHub App installation tokens
for CI workloads. It replaces long-lived Personal Access Tokens and user SSH
keys for automation, including repositories in SAML SSO enforced organizations,
where user credentials are blocked but GitHub App installation tokens are not.

## How it works

1. A workload (CI step, service, or agent) calls `POST /v1/token` with its
   Kubernetes ServiceAccount token.
2. The broker authenticates the caller with the Kubernetes `TokenReview` API.
3. App token issuance requires the configured caller/repository/permission
   policy (default deny). Tokens are restricted to the authorized repository set;
   an omitted or empty request repository list defaults to the target alone.
4. An eligible GSA source read does not require a duplicate App-policy grant.
   If App policy denies it, the broker checks installation coverage **without
   minting a token**. An App-covered repository remains denied by App policy.
5. Delegate to GSA broker only after a definitive installation lookup miss,
   with `gsa.url` configured, a matching `gsa.repository_patterns` route, and a
   single-repository `contents: read` request. GSA owns the caller allowlist and
   exact approved registration, expiry and revocation. No per-advisory grant is
   needed in the general broker. An empty pattern list disables delegation.

The GitHub App private key only ever lives in the broker pod (mounted from a
Secret). Callers receive short-lived installation tokens (about one hour).

Successful issuance emits a token-free caller, repository, permission and source
audit event. Non-delegated App issuance failures return the fixed message
`repository-scoped App authorization is unavailable`; server logs record a
sanitized failure category. HTTP clients treat this 403 as terminal, suppressing
static-token fallback for these failures. Network failures before reaching the
broker and clients' own credentials are outside the broker's guarantee.

### Explicit GSA delegation

```yaml
gsa:
  url: https://gsa-onboarding.tibuild.svc:8443
  ca_file: /etc/github-token-broker/gsa-ca/ca.crt
  repository_patterns:
    # One deployment-level route; GSA still authorizes each exact registration.
    - "*/*"
```

Patterns match the complete `owner/repository` name case-insensitively. They
select which requests may consult GSA; they are not App grants or GSA approvals.
Use a stable deployment-level route such as `"*/*"` to onboard advisories only
in GSA, or a narrower organization route if required by the deployment. Do not
copy advisory registrations into App policy or configure one route per advisory.
App-covered repositories always require their existing App policy grants.
The GSA broker separately TokenReviews the relay and original caller and checks the
approved registration, immutable fork identity, expiry, fresh readiness, source
credential fingerprint and live membership. URL-only configuration is not a
global fallback. App mint failures, transport errors and rate limits never delegate.

GSA owns the source PAT and returns `source: "gsa"` without an App installation ID
or claimed expiry. The PAT retains its original GitHub permissions and lifetime;
the App token's repository-scope guarantee does not apply to it. Neither broker
nor updated clients cache GSA credentials. GSA denials return 403; GSA outages
return terminal 503 with `goa-error: gsa_unavailable`, suppressing static-token
fallback. Upgrade the git helper and all HTTP client consumers before enabling
delegation. The general broker stores no PAT and never chooses one locally.

For rollout, deploy this broker version before removing legacy exact-fork
App-policy grants. Configure the stable delegation route once, verify the GSA
relay/caller policy, then remove only those duplicate grants from the current
private policy while preserving unrelated App grants. GSA registrations and
caller permissions stay exclusively in GSA; no source PAT is added to this broker.

The implementation uses
[`google/go-github`](https://github.com/google/go-github) and
[`bradleyfalzon/ghinstallation`](https://github.com/bradleyfalzon/ghinstallation)
for App authentication and API calls. The HTTP API is designed with
[Goa](https://goa.design) (`internal/service/design/design.go`) and the
transport/server skeleton is generated (`go generate ./internal`); business
logic lives in `internal/service/impl`. Images are built with
[ko](https://ko.build) (no Dockerfile).

Metrics use the OpenTelemetry API with a Prometheus exporter (`/metrics`), so
switching to an OTLP exporter is a local change.

## API

```http
POST /v1/token
Authorization: Bearer <projected ServiceAccount token>
Content-Type: application/json

{
  "repo": "example-org/example-repo",
  "repositories": ["example-repo"],
  "permissions": {"contents": "read"}
}
```

`repositories` and `permissions` are optional:

- omitted `permissions` defaults to `{"contents": "read"}`;
- omitted or empty `repositories` defaults to the target repository for both
  read and write requests; App tokens never cover the entire installation by default;
- an explicit list must include the target, and any additional repositories must
  be named literally in the same policy grant. Request lists contain repository
  names, not policy patterns.

Response:

```json
{
  "token": "ghs_...",
  "expires_at": "2026-10-20T08:00:00Z",
  "installation_id": 65036159,
  "source": "app"
}
```

## Policy

Policies are denied by default. Rules can be defined inline in the main
configuration or loaded from a separate file:

```yaml
policy:
  # A mounted Secret/ConfigMap path; takes precedence over inline rules.
  file: /etc/github-token-broker/policy/policy.yaml
```

The policy file contains a top-level `rules:` list:

```yaml
rules:
  - caller:
      namespace: ci
      service_account: checkout
    allow:
      - owner: example-org
        repositories: ["*"]
        max_permissions:
          contents: read
```

Mount the policy from a Secret or ConfigMap when it must not live in the
GitOps repository. Inline rules look like this:

```yaml
policy:
  rules:
    - caller:
        namespace: ci
        service_account: checkout
      allow:
        - owner: example-org          # or "*" for any owner
          repositories: ["*"]       # required nonempty names or target patterns
          max_permissions:
            contents: read
```

Requested permissions must be a subset of `max_permissions`; write access is
only granted when the policy allows it.

### Evaluation semantics

For a caller, the broker evaluates all matching `allow` entries. An entry
matches when:

- the owner matches (`*` matches any owner);
- the target repository matches a name or glob pattern in the entry's required,
  nonempty `repositories` list (case-insensitive);
- every explicitly requested additional repository is listed literally in that
  same entry; patterns only authorize the current target;
- `max_permissions` covers the requested permissions (`write` implies `read`).

The request is allowed when **any** matching entry grants it. Entries for the
same owner are additive, so a policy can grant `contents: write` to one
repository and `contents: read` to another under the same owner.
One entry must cover the full repository set and all requested permissions;
permissions are never combined across entries.

Patterns such as `tidb-gsa-*` and `*-gsa-*` are examples of general glob
matching, with no special meaning assigned to `tidb` or `gsa`. They select target
repositories. `"*"`
continues to match any target. Matching does not enumerate other repositories or
add them to the token. For example, `["tidb-gsa-*", "tools-repo"]` permits a
target `tidb-gsa-123` plus an explicitly requested `tools-repo`, but does not
permit adding `tidb-gsa-456` through the pattern. Patterns use Go's
`path.Match` syntax and cannot contain an owner/path prefix. Missing, null,
empty or malformed repository lists reject configuration loading.

Repository restrictions constrain repository-level permissions. Organization-level
permissions such as `members` are still controlled by the owner's
`max_permissions` and are not made repository-scoped by GitHub's repository list.

When no entry grants the request, the broker returns HTTP 403 with one of:

- `caller is not allowed`: the caller has no rule, or no rule matches the owner;
- `repository is not allowed: <repo>`: the caller has rules, but no entry covers
  the target repository or the requested `repositories` narrowing;
- `permission is not allowed: <permission>=<level> (max <level>)`: the
  repository is covered, but the requested permission exceeds the grant.

Error responses never include token material.

### Upgrade and compatibility

Request and response formats are unchanged, and existing `"*"` policies still
load. The following behavior changes are intentional:

- Set missing/null/empty `allow.repositories` to concrete names or an intentional
  target pattern before upgrading. Invalid startup policies prevent startup;
  invalid hot reloads retain the previous valid policy.
- Default read tokens only cover the target. Submodule workflows must request
  credentials for each repository, or explicitly request a finite repository set
  authorized by literal names in one grant. `"*"` no longer authorizes additional
  repositories in one token.
- GSA delegation requires both `gsa.url` and matching `gsa.repository_patterns`.
  Existing URL-only configurations no longer delegate. GSA's independent approval
  checks and original source-PAT permissions remain unchanged.
- Non-delegated App discovery, mint, timeout and upstream failures now return
  terminal 403 responses rather than triggering HTTP clients' compatibility PAT fallback.

Upgrade every broker instance before adding new patterns: older versions treat
`tidb-gsa-*` in caller policy as a literal name. Also upgrade every binary consuming
the configuration before adding `gsa.repository_patterns`, even an empty list:
older binaries reject this unknown field and retain their previous configuration
on reload. Until all instances are upgraded, old brokers can still issue broad
App tokens or delegate from URL-only configuration. The new broker authorizes the effective repository set
before cache lookup, so it cannot reuse installation-wide or differently scoped
entries. This does not revoke previously issued tokens or invalidate client
caches; clear those caches and revoke old credentials or wait for their expiry
when enforcing the new boundary.

## Configuration

See [config.example.yaml](./config.example.yaml). Notable settings:

- `github.app_id`, `github.private_key_path`: GitHub App credentials.
- `cache.ttl_margin`: stop using a cached token this long before expiry.
- `cache.min_remaining`: least lifetime a caller may be handed (default `15m`).
  Entries are keyed by the requested repository set and permissions, not by the
  caller, so without this floor a slow job can be handed a token that expires
  while it is still working. Tokens below it are re-minted.
- `rate_limit.per_minute`: per-caller fixed-window limit (0 disables it).
- `reload.interval`: how often the configuration and policy files are polled
  for changes (default `5s`; set `reload.disabled: true` to turn it off).

## Optional native HTTPS

HTTP remains on `server.address` (default `:8080`). To add an HTTPS listener
with the same API, health and metrics handlers, configure:

```yaml
server:
  tls:
    enabled: true
    address: ":8443"
    cert_file: /etc/github-token-broker/tls/tls.crt
    key_file: /etc/github-token-broker/tls/tls.key
```

TLS 1.2 or newer is required. Missing, malformed or mismatched certificate/key
files, or failure to bind either listener, fail startup with a nonzero exit;
the broker never silently falls back to HTTP-only mode when TLS is enabled.
The certificate/key are read on every new TLS handshake, independently of
configuration reload. Mount their Secret as a directory, not `subPath`, so
Kubernetes projected Secret rotations take effect without restart. Invalid
rotated files reject new handshakes until repaired; established connections
are unaffected. Listener addresses, file paths and enabling TLS require restart.

Clients must use HTTPS and trust the issuing CA (including the broker Service
DNS name in the certificate SANs). Do not use `insecureSkipVerify` or `curl -k`.
HTTP remains enabled for existing clients, probes and monitoring; this is an
additive migration feature, **not** an HTTPS-only security boundary.

## Configuration reload

The broker polls the configuration file (and `policy.file`, when configured)
every `reload.interval` and swaps valid configurations atomically. Invalid
files are rejected and the previous configuration is kept.

Hot-reloadable settings: policy rules, rate limit, cache TTL
margin, and the policy file path. Server listener settings and GitHub App
credentials/Auth settings require a restart (a warning is logged when they
change).

Kubernetes ConfigMap/Secret volumes are mounted as directories (not
`subPath`), so projected updates are visible to the poller.

## Health checks

- `GET /healthz` (liveness): the process is running.
- `GET /readyz` (readiness): the configuration is loaded **and** the Kubernetes
  API is reachable via the broker's ServiceAccount (`GET /version`). Failures
  return `503` and a `not_ready` error.

Both endpoints are part of the Goa design and generated transport.

## Metrics and rate limiting

`GET /metrics` exposes Prometheus metrics:

- `github_token_broker_requests_total{source,result}`
- `github_token_broker_errors_total{reason}`
- `github_token_broker_rate_limited_total`
- `github_token_broker_mint_seconds` (histogram)

Requests are limited per calling ServiceAccount (`namespace/serviceaccount`) in
a fixed one-minute window. Rejected requests get HTTP 429 with `Retry-After`.

## Helm chart

The chart lives in [`../charts/github-token-broker`](../charts/github-token-broker):

```bash
helm template github-token-broker ../charts/github-token-broker --namespace ci
```

Before enabling TLS, pin `image.tag` to a build containing native HTTPS support.
The default `appVersion` image (`0.1.0`) predates `server.tls` and rejects that
configuration at startup. HTTP-only chart renders omit `server.tls` and are
unaffected. The chart accepts `server.address: ":8080"` for HTTP access and
`server.address: "127.0.0.1:8080"` for loopback-only HTTP with HTTPS Pod access.

To enable the additional HTTPS Service port using an existing TLS Secret:

```yaml
server:
  tls:
    enabled: true
    port: 8443
    existingSecret: github-token-broker-tls
    certKey: tls.crt
    keyKey: tls.key
service:
  httpsPort: 443
```

For a deployment that exposes only HTTPS, Chart 0.2.4 also supports:

```yaml
server:
  address: "127.0.0.1:8080"
  tls:
    enabled: true
    existingSecret: github-token-broker-tls
```

This uses the existing application's bind-address setting; it does not change
application routing or require a new image beyond native HTTPS support. HTTP is
reachable only inside the Pod's network namespace. The chart publishes only the
HTTPS Service/container port, uses HTTPS for kubelet health/readiness probes, and
omits HTTP NetworkPolicy ingress rules. No NetworkPolicy enforcement is needed
to prevent another Pod from connecting to the HTTP listener. TLS must be enabled,
and the chart's HTTP-only ServiceMonitor must be disabled in this mode. Kubelet
HTTPS probes skip certificate verification and carry no bearer credentials;
API clients and gateways must continue verifying CA trust and server identity.

The chart does not create certificates or Secrets. It mounts selected Secret
keys at `/etc/github-token-broker/tls/tls.crt` and `tls.key`, exposes the named
`https` port, and adds that container port to the existing NetworkPolicy
namespace allowlist. The HTTP Service port, probes and ServiceMonitor remain
unchanged after successful activation. Invalid TLS credentials or either listener's
startup failure stops the process rather than silently running HTTP-only, so a
bad activation also affects existing HTTP consumers. Both listeners drain
concurrently on shutdown; an exhausted shutdown timeout still exits nonzero,
preserving the previous server's shutdown-error contract. A missing Secret name
or invalid/conflicting HTTPS port fails Helm rendering; the container TLS port
must be unprivileged (1024 or above) for the default non-root security context. To run the chart contract tests locally (Go and Helm required):

```bash
go test ../charts/github-token-broker/tests/render_test.go
```

## Local development

Requires Go 1.27+.

```bash
go generate ./internal   # regenerate the Goa transport after changing the design
go test ./...
go run ./cmd/broker -config config.example.yaml
```

The broker needs a reachable Kubernetes API for `TokenReview`; for local tests
set `auth.kubernetes_api_url` and `auth.token_file` to a kubeconfig-backed API
server token, or exercise the packages with `go test`.

## Container build

Images are built with [ko](https://ko.build) through Skaffold; there is no
Dockerfile to maintain:

```bash
skaffold build --push=false -f skaffold.yaml
```

The same Skaffold config publishes two images:

| Image | Purpose |
|---|---|
| `github-token-broker` | the broker server (`distroless/static`) |
| `github-token-broker-git-credential` | git credential helper used by CI steps; Alpine base so a Tekton step can install the statically linked helper into a build pod's shared `$HOME` |

## Git credential helper

`cmd/git-credential` is a
[git credential helper](https://git-scm.com/docs/gitcredentials) for workloads
that need GitHub credentials without a PAT — Tekton checkout steps and build
steps that fetch private Go, Cargo or npm dependencies.

```bash
# invoked by git as: credential.helper = /path/to/git-credential
git-credential get      # reads the request from stdin, prints username/password
git-credential erase    # drops the cached token after a rejected credential
```

It authenticates to the broker with the pod ServiceAccount token, requests
`contents: read` (configurable) for the repository in the git request and caches
App tokens on disk until 5 minutes before expiry, so a build longer than one
hour keeps working without minting on every git operation.

| Variable | Default | Purpose |
|---|---|---|
| `GIT_AUTH_BROKER_URL` | `http://github-token-broker.github-token-broker.svc` | broker base URL |
| `GIT_AUTH_BROKER_TOKEN_FILE` | `/var/run/secrets/kubernetes.io/serviceaccount/token` | caller ServiceAccount token |
| `GIT_AUTH_PERMISSIONS` | `contents=read` | `name=level` pairs separated by `;` |
| `GIT_AUTH_HOSTS` | `github.com` | comma-separated hosts allowed to receive a token |
| `GIT_AUTH_CACHE_DIR` | user cache dir | minted token cache |
| `GIT_AUTH_STATE_FILE` | unset | records the credential source (`app` or `gsa`) for auditing |
| `GIT_AUTH_TIMEOUT` | `10s` | per-request timeout |

The helper never receives the App private key and never logs token material.
GSA credentials are never cached. Broker failures return an error without reading
local `.git-credentials`. The legacy `-fallback-credentials` setup flag accepts
only an empty value for compatibility with existing Tekton setup steps; nonempty
legacy flag, environment or JSON fallback settings are rejected.

## Security notes

- Tokens are never logged; only the caller, repository, permissions and source
  are recorded.
- The App private key must only be mounted into this service.
- Always keep `max_permissions` minimal; the GitHub App itself has broad
  permissions, so the broker narrows each token.
- The broker authenticates callers by ServiceAccount; deploy it in a namespace
  whose ServiceAccounts are trusted, and restrict network access with a
  NetworkPolicy.

## Read-only policy diagnostics

The optional GCP management plane is separate from the token host. `-diagnostics`
starts only the browser service. It uses a dedicated TLS certificate, the shared
Google audience, an expected replica count, the internal CA and a private reader
proof. It needs no Kubernetes token, issuer private key or GSA credentials.
Only the Envoy data plane may reach it. The management HTTPRoute must enforce
browser identity and OpenFGA via authzd for every path before rollout. Use
`github.policy.read` for the three GETs and require both read and
`github.policy.simulate` on the
same-origin JSON POST. Recheck Google identity at the service. Do not forward
Cookie or Authorization. See `api/management.openapi.yaml`.

The issuer chart defaults to management disabled. Enabling it requires a TLS
listener, network isolation and a separate Secret containing a random `proof`
of at least 32 bytes. Use a headless Service and allow only diagnostic pods on
9443. Recreate the proof and restart both workloads together to rotate it.
The diagnostic service talks only to the fixed GCP reader service over verified
TLS. The reader uses the same immutable configuration as issuance. Simulation
calls `Policy.Authorize` locally and never invokes GitHub, GSA or the token API.
It checks the optional policy digest, returning 409 on drift. Wildcards can
cover the target, while additional repositories require literal grants in the
same entry. A GSA candidate requires a separate live decision after an App
installation miss. No diagnostic result is redeemable.

Reports compare the normalized policy and delegation routing SHA-256 with the current projected file
on each ready replica. A failed reload keeps the previous policy. Reported
consistency covers the observed DNS inventory and configured replica count
only. It cannot attest to an external provider's latest version, or to a
different cluster. Keep private filters out of browser URLs and access logs.
Roll back by removing the management route first, then disabling the optional
reader and its diagnostic workload. Leave issuance and policy data in place.
