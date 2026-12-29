# authzd authorization core

This module contains the authzd service, the route registry parser and validator,
the OpenFGA model, and the relationship sync tool. Deployment repositories
own the production registry, which describes their Gateway routes and checks.

## Service

`cmd/authzd` serves Envoy's `envoy.service.auth.v3.Authorization/Check` gRPC
API over mutual TLS only. It takes the route ID and credential mode from Envoy
context extensions named `route_id` and `identity_mode`; it does not infer
route identity from client headers. Each credential mode selects its own
configured token header, JWKS endpoint, issuer, audience, and canonical
principal prefix. The JWT signature and claims are checked independently;
`X-User-*` and `X-Tenant-*` headers are never used as identity.
For rewritten routes, the ext_authz request path is matched first; an Envoy
route configuration may provide a trusted `upstream_path` context extension as
the rewritten candidate. The Gateway configuration that provides these values
still requires versioned render and runtime verification before use.

The private HTTP listener (`AUTHZD_PRIVATE_ADDR`) defaults to `127.0.0.1:9003` and serves
`/healthz`, `/readyz`, and `/metrics`. Keep this listener private when changing
its address. Audit output is structured JSON on stdout and contains decision
metadata only; raw authorization headers and tokens are not recorded.

Set the following environment variables and the five [gRPC mTLS settings](#grpc-mtls).

```sh
AUTHZD_REGISTRY_PATH=/etc/authzd/registry.json
AUTHZD_OPENFGA_URL=http://openfga:8080
AUTHZD_OPENFGA_STORE_ID=<store ULID>
AUTHZD_OPENFGA_MODEL_ID=<pinned model ULID>
AUTHZD_CREDENTIAL_MODES='{"machine":{"header":"authorization","jwks_url":"https://issuer.example/jwks","issuer":"https://issuer.example","audience":"authzd","principal_prefix":"workload:gcp/project/"}}'
```

JWT credential modes accept either the legacy `"audience": "value"` or
`"audiences": ["prow.tidb.net", "prow.pingcap.net"]`. A token must target at
least one configured audience; setting both forms or an empty audience is a
configuration error. Browser and machine modes from the same issuer must have
disjoint audience sets. A token containing an audience from the opposite mode
is rejected even if it also contains an accepted audience. Keep both machine
audiences during a hostname migration until all existing callers have moved.

`AUTHZD_OPENFGA_API_TOKEN` is optional and should come from secret management.
`AUTHZD_RESOURCE_CATALOG` may point to a trusted static JSON map for tests and
local integration. It is not a TiBuild resolver or an authoritative production
catalog. Without it, resource resolution returns an error; unknown resources
never get guessed. Do not enforce dynamic resource rules until a read-only,
authoritative ownership resolver is implemented and verified. This service
version resolves path and query IDs only; it does not parse request bodies, so
body-based rules such as the sample create policy remain observe-only.

Principal prefixes must be OpenFGA-safe: an identifier may not contain `:` after
the type prefix, so issuers appear as a short token (`user:google/sub/<sub>`,
`workload:google/sub/<sub>`) rather than as a URL. OpenFGA rejects the URL form
with `invalid relation: the 'user' field is malformed`.

An ID that the trusted catalog does not contain denies with reason
`resource_not_found`; only a catalog that cannot answer (unconfigured, backend
failure) is a dependency error. Neither case falls back to the path or body.

Credential extraction accepts exactly one token per header. Every identity
failure is distinguishable in the decision log:

| `reason_code` | Meaning |
| --- | --- |
| `identity_missing` | The configured credential header is absent |
| `identity_invalid` | The header is present but empty, ambiguous, or fails verification |
| `relationship_denied` | Identity verified, relation check failed |
| `resource_not_found` / `route_not_registered` | The catalog or registry has no entry |

A forwarded identity header counts as ambiguous when it carries a comma
(Envoy joins repeated headers with commas), embedded whitespace, or an empty
value. A Gateway that failed to overwrite a client-supplied copy of that header
therefore cannot authorize anything: the value is rejected instead of being
parsed as one token.

`AUTHZD_DECISION_MODE` bounds the strength of every response and defaults to
`enforce`:

| Mode | Behaviour |
| --- | --- |
| `off` | Allow everything. No decision is recorded. |
| `observe` / `shadow` | Allow every request and record the decision that `enforce` would have made, including `route_not_registered`, identity, resolver, OpenFGA and context-policy failures. |
| `enforce` | Rule modes decide; an unmatched route denies. |

Use `observe` when attaching `extAuth` to a live route for the first time: with
`enforce`, a route the registry does not list yet is denied for every path it
serves. At this service `shadow` and `observe` are identical, because Envoy only
reaches the ext_authz filter after its own authentication passed; the
distinction is which traffic reaches the filter, not how the decision is made.

Each rule in the registry also carries `off`, `observe`, `shadow`, or `enforce`; a
weaker global mode wins over a stronger rule mode, and rule modes only decide
when the global mode is `enforce`. Use them only after existing controls are
verified to run before this filter. Dependency errors in
`enforce` return a gRPC error and must be paired with Envoy
`failure_mode_allow: false`. This service does not yet prove that any live
Envoy route can only be reached through the verified Gateway.
An optional `ContextPolicyEvaluator` hook accepts normalized, verified
attributes for future ABAC rules; no OPA implementation is installed.

### gRPC mTLS

All five settings are required. The service ignores the retired
`AUTHZD_GRPC_ADDR` variable. GKE uses the following values.

```sh
AUTHZD_GRPC_MTLS_ADDR=:9004
AUTHZD_GRPC_MTLS_CERT_FILE=/var/run/authzd/server/tls.crt
AUTHZD_GRPC_MTLS_KEY_FILE=/var/run/authzd/server/tls.key
AUTHZD_GRPC_MTLS_CLIENT_CA_FILE=/var/run/authzd/trust/ca.crt
AUTHZD_GRPC_MTLS_CLIENT_DNS=eg-internal-authzd-client.infra.svc
```

Mount the `authzd-server-tls` Secret and `authzd-ca` ConfigMap as read-only
directories at the paths above. Keep the `eg-internal-authzd-client` key
with Envoy. Point the dedicated Service port `9002` at container port
`9004` and have Envoy verify `authzd-mtls.ee-authz.svc`. Restrict gRPC
ingress to the intended gateway pods.

The server requires a trusted client chain, a single exact DNS SAN and
explicit client-only EKU. Wildcards and common names cannot supply the
identity. Incomplete settings or unusable key files prevent startup.
Each new TLS handshake reloads the key pair and trust bundle. Avoid
`subPath` mounts so projected updates propagate. An invalid reload rejects
the new connection. Existing gRPC connections keep their original handshake
until reconnect, so drain them when retiring trust.

## Relationship sync

`cmd/tuple-sync` reconciles one reviewed snapshot into OpenFGA. It owns only the
object types and relations passed as `--object-type` and `--relation`, deletes
before it writes, refuses an incomplete snapshot, and refuses to empty its scope
without `--allow-empty`. Run it once per reviewed change or from a scheduled job:

```sh
go run ./cmd/tuple-sync \
  --snapshot ./policies/capability-grants.example.json \
  --object-type capability --relation caller --dry-run
```

`--dry-run` reports the plan as `outcome="planned"` without writing. The reviewed
grants file is kept outside this repository: it maps real subjects to capabilities.

The Google `browser` credential can set `google_workspace_domain` to derive
membership in `team:google-workspace/<domain>`. After verifying the ID token,
authzd requires both the Google `hd` claim and the verified email domain to
match. OpenFGA receives the membership as a contextual tuple scoped to the
check. Grant capabilities explicitly to that team's `#member` userset.

## Registry

`policies/registry-v1.json` is a reference fixture for this module's tests.
The GCP deployment registry lives in
`PingCAP-QE/ee-ops:apps/gcp/authzd/registry/registry-v1.json`.
The parser rejects unknown fields, invalid path templates,
ambiguous equal-priority overlaps, malformed objects, and missing checks.
A check can opt into `"principal_source": "google_workspace_email"`. Authzd
requires a browser login with a verified email from the configured Google
Workspace domain. OpenFGA checks `user:google/email/<lowercase-email>` for
that check. Checks without the field keep the stable token subject and the
existing Workspace team check. Audit events keep the stable token subject.
Revoke email-based relationships when an address is retired or reassigned.

Matching requires host, route identity, exact method, and a normalized path. It
checks external and upstream rewritten paths explicitly, and a miss has no
fallback. A `Store` only publishes fully parsed immutable snapshots.

Static checks use `object`; resource checks use both `object_from` and
`id_from`. A rule may intentionally have one check or several.

TiBuild checks `tibuild_scenario:<scenario>#access` on create, list, detail
and rerun. For Dev, grant `browser_builder` on `tibuild_scenario:dev` to
`team:google-workspace/pingcap.com#member`. Omit `principal_source` on Dev
browser checks so the stable subject carries verified, request-scoped
Workspace membership. Do not persist individual team memberships.
For other scenarios grant `browser_builder` to a verified Workspace email.
Grant
`machine_builder` to `workload:google/sub/<service-account-sub>`. These
grants include both read and build access. Keep production tuples in the
private deployment snapshot. The machine-only compatibility API has a separate
`tibuild_legacy:devbuilds#access` check through `machine_builder`. It covers
legacy reads and creation across Dev, Hotfix and GSA. It grants no access
to scenario URLs. The [TiBuild grant matrix](https://github.com/PingCAP-QE/ee-ops/pull/3371)
gives TiRelease Dev, Hotfix and GSA while retaining legacy access during migration.
TCMS uses only `tibuild_scenario:dev` after
[test-infra #6857](https://github.com/PingCAP-QE/test-infra/pull/6857).
Revoke its legacy grant to prevent access to Hotfix and GSA through the old API.
TiBuild still checks record ownership for human reruns.

Run the registry suite with:

```sh
go test -race -cover ./...
```

The committed model is validated and exercised by OpenFGA CLI v0.8.2 against
the golden decisions in `tests/authorization.fga.yaml`:

```sh
go install github.com/openfga/cli/cmd/fga@v0.8.2 # requires Go 1.26+
fga model validate --file models/authorization.fga
fga model test --allow-external-files --tests tests/authorization.fga.yaml
```

These tests verify the source model locally; they do not publish it or establish
a production model ID. Do not use this model or sample policy for enforcement
until the model and policy receive the required owner approvals.
