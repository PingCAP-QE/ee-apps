# Authorization

The TiBuild API verifies credentials locally, including for direct Service
traffic. Only the main listener's GET /healthz and GET /livez probes bypass
authentication. Missing or invalid credentials return 401 in every mode.
Legacy trusted_headers and service_identity settings cannot authenticate API
traffic. X-User-* assertions are retained only for auditing.

## Reads

- Browsers use the gateway's X-Authzd-Id-Token. The browser verifier checks
  the issuer, signature, expiry, browser audience and verified email. TiBuild
  also requires the signed Workspace hd claim to equal pingcap.com. Browser
  credentials are accepted for GET and HEAD and designated build operations.
- Workloads use Authorization Bearer credentials with Google ID token
  verification or Kubernetes TokenReview. A rejected bearer never falls back
  to browser credentials.
  The mutation allowlist does not restrict authenticated reads.
- GSA listener restrictions, personal scope and account checks still apply.

Restrict direct access to reviewed workloads in the deployment. NetworkPolicy
controls which pods can connect. TokenReview authenticates the service account
and checks the audience. Neither grants method-specific permissions. The main
listener accepts both Google and Kubernetes credentials, including on direct
connections.

Before rollout, confirm the gateway forwards ID tokens and all direct clients
send credentials on reads, including polling requests. Prefer projected tokens
with audience `tibuild` and retire the API server audience after migration.

## Mutations

The allowlist mode applies to authenticated callers on the machine path.
Off skips the allowlist. Observe records would-be denials. Enforce rejects
unlisted writers with 403. An unset mode means enforce and unknown values
fail validation. The dedicated browser create and gateway-authorized build
routes still require verified Workspace credentials.

## Build ownership

A mutation on an existing build (`rerun`) is also checked against the build
itself, after the principal is established:

- automation (a service-account principal) may act on any build, because that is
  how CI reruns one;
- a person may act only on a build recorded under their own address.

The rule reads the authenticated principal only, never a payload `createdBy`.
That is deliberate: the value stored on the build used to be caller-supplied, so
a check that compared the two could be satisfied by naming the right creator.
`create` now prefers the authenticated person over a payload `createdBy` and
logs the disagreement; automation keeps the `createdBy` it supplied because it
carries no person, and that value is display/paging data rather than an
authorization input.
