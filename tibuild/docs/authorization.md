# Authorization

TiBuild verifies forwarded ID tokens and Kubernetes service account tokens.
The Gateway handles browser sessions and Workspace policy.

## Separate Gateway and cluster listeners

With `-gateway-build-addr=:8081`, the Gateway forwards all
TiBuild API requests to 8081 after authzd authorization. Restrict that port
to the Gateway data plane with NetworkPolicy. TiBuild verifies Google ID
tokens and accepts browser sessions on scenario and account metadata routes.
The socket establishes the trust boundary. A request header cannot select it.

The main HTTP listener accepts only TokenReview-authenticated Kubernetes
service accounts. Each read or write requires an entry in
`authorization.allow_routes` for that account. Use an exact method and API
path, including a concrete build scenario. The publish status route accepts
the router's `{id}` parameter. Missing credentials return 401 and missing
grants return 403. Only GET probes at `/healthz` and `/livez` are anonymous.
Legacy mode, email grants and identity fallbacks cannot override these checks.

Setting the Gateway address enables both listeners and their isolation
together. For an upgrade that already sets this address, coordinate the API
image, Gateway routes, NetworkPolicy and service account grants in one cutover.
An image-only upgrade would reject Gateway calls still routed to the main
listener and deny service accounts without route grants.

## Single listener

Omit `-gateway-build-addr` or leave its value empty to serve one listener.
The main listener retains the behavior below for unscoped accounts.
An account in `allow_routes` always requires a verified scoped grant.

| Block | Question it answers |
| --- | --- |
| `identity` | May this process believe the `X-User-*` headers, and who is the principal when it may not? |
| `authorization` | When are checks enforced, and who may perform a mutation? |

## Identity

`identity.trusted_headers` is `false` by default. While it is false a header
value is recorded (`identity.AssertedFromContext`) for audit and **never**
becomes a principal, so a caller cannot choose which colleague it claims to be.
Requests then fall back to `identity.service_identity`, marked
`User.Service`.

Turn `trusted_headers` on only after the Gateway strips client-supplied
`X-User-*` headers and injects verified claims. That normalizer is a Gateway
change, not a service change.

`identity.service_identity` is the escape hatch for a cluster whose callers are
all automation, and it is empty by default. Setting it makes **every** request
that carries no trusted user act as that identity, so authorization can no
longer tell automation from an untrusted caller. It is a transitional
convenience, not a substitute for the normalizer.

## Authorization

`authorization.mode` applies to both reads and mutations:

- `off` — pre-existing behaviour. Every request is allowed and nothing is
  recorded. It has to be written explicitly.
- `observe` — every request is allowed, and a decision that *would* deny is
  logged with `mode=observe`. This is the rollout step.
- `enforce` — the request is denied: `401` when no principal was established,
  `403` when the principal is not allowed to mutate.

The block is validated when the configuration is loaded, and a rejected revision
keeps the previous one serving (`pkg/config`, `Service.Validate`). Two mistakes
that used to fail open are now load errors:

- an **unset** mode is not `off`. It is read as `enforce`, so a deployment that
  forgets the block denies mutations instead of allowing them;
- any **other value** (`enforcing`, `on`, …) is refused, so a typo cannot
  silently degrade enforcement.

In `enforce` mode, API reads (`GET`, `HEAD`, `OPTIONS`) require a verified
credential. Identity headers and the default service identity cannot authorize
a read. The main listener's `GET /healthz` and `GET /livez` probes are exempt.
Anonymous reads pass through in `observe` and `off` modes.

Only mutations checked by this policy use `authorization.allow_principals`.
Entries are exact addresses or `*@domain` patterns. An empty list allows nobody.
Blank entries and wildcard-only patterns (`*`, `**`) fail validation.

Rollout: `observe` is still available as a deliberate shadow step — deploy it,
check the `authorization would deny` log lines for a full publish/rerun cycle,
then set `enforce`. The shipped `configs/config_example.yaml` uses `enforce`, so
a deployment that copies the example does not start in the shadow state.

## Build ownership

A mutation on an existing build (`rerun`) is also checked against the build
itself, after the principal is established:

- automation (a service-account principal) may act on any build, because that is
  how CI reruns one;
- a person may act only on a build recorded under their own address;
- without a principal the answer follows `authorization.mode`: `enforce` — and
  an unset or unreadable mode, which is the same thing — refuses with `401`;
  only an explicit `observe` or `off` records the decision and allows it.

The rule reads the authenticated principal only, never a payload `createdBy`.
That is deliberate: the value stored on the build used to be caller-supplied, so
a check that compared the two could be satisfied by naming the right creator.
`create` now prefers the authenticated person over a payload `createdBy` and
logs the disagreement; automation keeps the `createdBy` it supplied because it
carries no person, and that value is display/paging data rather than an
authorization input.
