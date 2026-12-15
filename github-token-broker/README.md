# github-token-broker

In-cluster service that mints least-privilege GitHub App installation tokens
for CI workloads. It replaces long-lived Personal Access Tokens and user SSH
keys for automation, including repositories in SAML SSO enforced organizations,
where user credentials are blocked but GitHub App installation tokens are not.

## How it works

1. A workload (CI step, service, or agent) calls `POST /v1/token` with its
   Kubernetes ServiceAccount token.
2. The broker authenticates the caller with the Kubernetes `TokenReview` API.
3. The caller is authorized against the configured policy (default deny).
4. The broker resolves the GitHub App installation for the target repository
   and mints an installation token. Tokens can be narrowed to specific
   repositories and permissions.
5. If repository installation discovery returns not found and `gsa.url` is
   configured, delegate to GSA broker. It independently authenticates both the
   relay and original caller, and validates registration and current access.
   If `gsa.url` is empty, preserve the original not-found response immediately.
   Policy denials, mint failures, rate limits, timeouts and upstream errors never
   trigger delegation. The broker has no local PAT fallback.

The GitHub App private key only ever lives in the broker pod (mounted from a
Secret). Callers receive short-lived installation tokens (about one hour).

GSA credentials have `source: "gsa"` and no `expires_at`: they are the source
bot's original PAT, not a narrowed or short-lived installation token. Neither
broker nor the updated git helper caches them. The helper reports the actual
source and supports `check-gsa-support` so checkout can reject older helper
images before requesting a PAT. HTTP responses prohibit caching. GSA failure
is terminal; it does not fall back to a locally stored PAT. A delegation outage
returns HTTP 503 with `goa-error: gsa_unavailable`; the HTTP client preserves
that error and suppresses its static-token fallback. Actual GSA denials remain
403. Unsupported GSA scopes keep the original App not-found result without
calling GSA. Successful App and GSA issuance both emit token-free caller,
repository, permission and source audit events.

Upgrade every HTTP client consumer (including tibuild and chatops) and the git
helper before enabling `gsa.url`. Older HTTP clients do not recognize the new
terminal error and may cache GSA credentials.

Optional configuration (disabled by default):

```yaml
gsa:
  url: https://gsa-onboarding.tibuild.svc:8443
  ca_file: /etc/github-token-broker/gsa-ca/ca.crt
```

The relay uses `auth.token_file` for its own service identity and forwards the
original caller's verified bearer proof for independent TokenReview. GSA broker
owns the allowed caller list and all advisory registrations. Existing broker
policy still authorizes the caller/repository/permissions before App discovery.
Only a single repository with `contents: read` can be delegated; no additional
client scenario or credential-selection parameter is introduced. Requests covered
by `restrict_to_repository: true` never delegate, even when GSA is configured.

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
- with existing policies, `repositories` omitted means the token covers the
  whole installation (useful for submodules). For requests that include any
  `write` permission the broker narrows the token to the target repository unless
  `repositories` is given;
- when a matching target grant enables `restrict_to_repository`, the token always
  covers only the target repository. Explicit additional repositories are denied
  (HTTP 403), not silently removed.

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
          repositories: ["*"]       # repository names, ["*"], or [] for all
          max_permissions:
            contents: read
```

Requested permissions must be a subset of `max_permissions`; write access is
only granted when the policy allows it.

### Evaluation semantics

For a caller, the broker evaluates all matching `allow` entries. An entry
matches when:

- the owner matches (`*` matches any owner);
- the target repository and any `repositories` narrowing are covered by the
  entry's `repositories` list (`["*"]` or an empty list covers all repositories
  of the owner);
- `max_permissions` covers the requested permissions (`write` implies `read`).

The request is allowed when **any** matching entry grants it, subject to the
opt-in restriction below. Entries for the same owner are additive, so a policy
can grant `contents: write` to one repository and `contents: read` to another
under the same owner. One entry must cover all requested permissions; permissions
from different entries are not combined.

### Opt-in target repository restriction

Each `allow` entry may set `restrict_to_repository: true` in either inline rules
or a separate policy file:

```yaml
allow:
  - owner: example-org
    repositories: [example-repo]
    restrict_to_repository: true
    max_permissions: {contents: read}
```

The field defaults to `false`; omitted and explicit `false` preserve existing
repository, permission, cache and GSA behavior. When enabled:

- A restriction applies whenever the caller, owner and **target repository**
  match the entry, regardless of that entry's permission limits or the requested
  additional repositories. All overlapping entries/rules are checked, so a
  broader grant cannot bypass it through rule order, extra repositories or
  different/mixed permissions. Different targets/callers/owners are unaffected
  unless they also match a restricted entry. Owner/repository wildcards retain
  their usual matching behavior.
- Only `contents` access is supported. Any other permission, alone or mixed with
  `contents`, is denied (HTTP 403), including repository permissions such as
  `pull_requests` and organization permissions such as `members`. The normal
  `max_permissions` checks still apply; `contents: write` requires a grant that
  allows write. Omitting permissions still defaults to `contents: read`.
- Omitted/empty `repositories` becomes the target singleton **before cache
  lookup and minting**. An explicit repository list may contain only that target
  (case-insensitive duplicates are allowed). Additional repositories are denied,
  even if another grant allows them. Existing malformed-request checks remain.
- Once the broker identifies a restricted request, any App mint failure
  (including missing installation, upstream failure or timeout) returns HTTP 403
  with the fixed message `repository-restricted App authorization is unavailable`,
  without upstream details or GSA delegation. Existing HTTP clients treat this as
  terminal rather than using their configured static-token fallback. Unrestricted
  requests retain their original errors. Requests that never reach the broker
  are outside this guarantee; general client/network fallback is unchanged.

The flag is hot-reloadable. Enabling it does not reuse an installation-wide or
multi-repository cache entry, and cached tokens do not bypass current policy
checks. It does not revoke tokens already issued to clients. Upgrade **all
binaries consuming the shared policy** before adding the field (even `false`):
older binaries reject it and, on reload, keep their previous policy. Do not treat
a rejected reload or a mixed-version rollout as enforcement of the restriction.

When no entry grants the request, the broker returns HTTP 403 with one of:

- `caller is not allowed`: the caller has no rule, or no rule matches the owner;
- `repository is not allowed: <repo>`: the caller has rules, but no entry covers
  the target repository or the requested `repositories` narrowing;
- `permission is not allowed: <permission>=<level> (max <level>)`: the
  repository is covered, but the requested permission exceeds the grant.

Error responses never include token material.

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
- `github_token_broker_restricted_mint_failures_total{reason}`: internal causes
  (`not_installed`, `timeout`, `upstream`) behind restricted HTTP 403 responses;
  separate from HTTP error counts so failures are not counted twice there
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
