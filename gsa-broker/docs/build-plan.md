# Registered private PR build plans

`gsa-build-plan` is an operator CLI, also published as a separate Ko image. It
reads the approved registration, a private read-only controller ledger snapshot,
the source bot PAT, and trusted scene-to-GAR configuration. It independently
verifies the source bot identity, advisory membership, private-fork ID, open PR
head, and Git commit/tree. It performs no collaborator mutations and executes
no source code. Initial scope is TiDB, Linux amd64, release profile, build only.

Readiness must be no older than three minutes and match the full registration
fingerprint. Disabled, expired, revoked, changed, or stale operations fail before
GitHub access. A moved head requires an explicit new SHA request. Each plan gets
a random opaque attempt ID and expires after at most 15 minutes or when its
registration expires, whichever comes first.

The trusted policy has the same mapping shape as tibuild configuration:

```json
{
  "scenario_registries": {
    "dev": "us-docker.pkg.dev/pingcap-testing-account/dev",
    "hotfix": "us-docker.pkg.dev/pingcap-testing-account/hotfix",
    "gsa": "us-docker.pkg.dev/pingcap-testing-account/security"
  }
}
```

There is no default GSA destination or request-level registry override. The
mapping must match the cluster's `ee-cd/tibuild-build-scenarios` ConfigMap. CI
checks its own mounted `gsa` mapping before checkout. Provision the destination
as a private GAR repository before using it; a matching address alone does not
prove its IAM. Keep dev/hotfix distinct from GSA.

With private inputs mounted or copied through approved operator access:

```sh
go run ./cmd/gsa-build-plan \
  --config /private/onboarding.json \
  --ledger-file /private/ledger.json \
  --build-policy /private/build-policy.json \
  --operation "$OPERATION" --pr "$PR" --sha "$FULL_SHA" \
  --requested-by "$OPERATOR" --out /private/build-plan.json
```

The configuration's `source_token_file` points to the source PAT file. Management
and invitation credentials are not loaded by this command. Output is exclusively
created with mode 0600 and contains private source metadata; do not attach it to
public PRs or shared logs. The CLI logs only the opaque plan ID. Its operator
attribution flag is informational; the actual Kubernetes write identity and
audit authorize/attribute submission.

The document contains `plan` and `pipeline_run`. Review it privately, then create
only `pipeline_run` using the existing Kubernetes build-write identity. Creation
is a separate explicit operation: this CLI does not submit or approve a build,
and a plan file is not an authorization token. Expired or edited requests must
be regenerated and revalidated, rather than reusing approval metadata.

The existing GCP Linux pipeline contract must be deployed first. It checks plan
expiry, configured destination, full commit/tree and supported build inputs,
binds `gsa-source-token` only to checkout, bypasses the App credential path, and
skips publisher/TiUP delivery. Later compilation Tasks have no source PAT
workspace. This is step credential scoping within the existing shared runtime,
not namespace or candidate-code isolation.

Run output includes actual commit/tree, candidate version, binary OCI references,
and image references. Save the private run snapshot and verify uploaded artifact
digests/checksums before reporting completion; CI resource retention is not a
durable build record. `tests=not_run` remains explicit. Validate anonymous denial
on dashboard, API and log paths before the first canary, then validate logged-in
reads and artifact retrieval with that run. GSA stays disabled in the common
tibuild API until a registered-source integration connects those records.
