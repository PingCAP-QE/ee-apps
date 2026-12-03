# prow-clonerefs-broker

`clonerefs` with a `github-token-broker` git credential helper, so a Prow job Pod
can clone private repositories **without any standing credential** in the
namespace that runs pull-request code.

The image is published as
`ghcr.io/pingcap-qe/ee-apps/prow-clonerefs-broker` and replaces
`decoration_config.utility_images.clonerefs` on the affected presubmits. Jobs
live in [`PingCAP-QE/ci`](https://github.com/PingCAP-QE/ci); this directory only
owns the image.

## Why

Prow's decoration offers exactly three ways to give clonerefs a private-repo
credential, and all three put a long-lived credential into the Pod:

| decoration field | credential in the Pod | scope |
| --- | --- | --- |
| `oauth_token_secret` | org bot PAT | whatever the PAT has |
| `ssh_key_secrets` | deploy key | the repositories it is installed on |
| `github_app_private_key_secret` | App private key | **every** repository of the installation, every App permission (clonerefs requests an installation-wide token) |

The App private key is not an improvement over the PAT: it mints
installation-wide tokens, the private key does not expire on its own, and the
finding class is the same — a standing credential in `prow-test-pods`.

This image removes the credential instead of changing its type. The Pod's own
ServiceAccount token is exchanged for one **repository-scoped, `contents: read`**
installation token (~1 h) and handed to git through a credential helper.

## How it works

```
prow-controller-manager
  └─ Pod (decoration: no oauth_token_secret, no ssh key, no app key)
       ├─ clonerefs (this image)
       │    1. git-credential setup -broker-url …  → writes a gitconfig fragment
       │    2. exec clonerefs                       → git clone
       │         └─ git asks the credential helper for https://github.com/<org>/<repo>
       │              └─ helper: POST /v1/token {repo, permissions:{contents:read}}
       │                   Authorization: Bearer <Pod's projected SA token>
       │                   ← 200 {token: ghs_…, expires_at: +1h}
       └─ job containers (no credential anywhere)
```

Three properties fall out of using a credential helper rather than a token file:

- **Public repositories never reach the broker.** git only consults a helper
  after a `401`, so an anonymous clone of a public repository mints nothing.
  There is also no "App is not installed for this org" failure mode.
- **The token is not persisted.** clonerefs writes a token file into the clone's
  remote URL; a helper does not. `remote.origin.url` stays clean, so
  pull-request code cannot read the token from `.git/config`.
- **Scope is per repository.** The helper sets `credential.useHttpPath=true`, so
  the request names the repository being cloned and the broker narrows the token
  to it (the broker supports both `repositories` and `permissions` narrowing,
  which clonerefs' own App integration does not use).

The helper is the same binary the Tekton step action
`ci/tekton/v1/step-actions/setup-git-auth.yaml` already uses in production.

## Configuration

All knobs are environment variables; the image sets only `TOKEN_BROKER_URL`.

| variable | default | purpose |
| --- | --- | --- |
| `TOKEN_BROKER_URL` | broker in-cluster service (set in the Dockerfile) | empty means "delegate to clonerefs unchanged", i.e. an anonymous clone |
| `CLONEREFS_BROKER_HOME` | `/tmp/clonerefs-broker` | HOME used for the helper and the generated gitconfig |
| `CLONEREFS_BROKER_PERMISSIONS` | `contents=read` | permission set requested from the broker |
| `CLONEREFS_BROKER_HOSTS` | `github.com` | hosts the helper answers for |
| `CLONEREFS_BROKER_TOKEN_FILE` | `/var/run/secrets/kubernetes.io/serviceaccount/token` | the Pod's projected SA token |
| `CLONEREFS_BROKER_SETUP_ONLY` | unset | `1` configures the helper and hands over a shell (used by the tests) |

## Broker policy

Authorization is **not** in this repository or in any GitOps repository. The live
policy is the GCP Secret Manager secret `github-token-broker-policy`
(project `pingcap-testing-account`), synced into the `github-token-broker-policy`
Secret by an ExternalSecret. The broker hot-reloads it (`reload.interval: 5s`).

The policy is default-deny and matches on both namespace and ServiceAccount, so
every repository a presubmit clones — **including every private submodule and
its owner** — needs an entry:

```yaml
rules:
  - caller:
      namespace: prow-test-pods
      service_account: default
    allow:
      - owner: PingCAP-QE
        repositories: ["ee-infra"]
        max_permissions:
          contents: read
```

Prow presubmits run as the namespace's `default` ServiceAccount unless a job
sets `serviceAccountName`, so a second, narrower option is a dedicated
`prow-clonerefs` ServiceAccount plus one line per job. Whichever is chosen, the
rule grants `contents: read` only.

Changing the policy is an explicit operation against Secret Manager: add a new
secret version, then force the ExternalSecret to sync
(`kubectl -n github-token-broker annotate externalsecret github-token-broker-policy force-sync=$(date +%s) --overwrite`).

## Private submodules

clonerefs fetches submodules itself unless a job sets `skip_submodules: true`:

```go
// pkg/pod-utils/clone/clone.go:393
if !refs.SkipSubmodules {
    commands = append(commands, g.gitCommand("submodule", "update", "--init", "--recursive"))
}
```

That command runs in the same container and `HOME` as the clone, so the global
gitconfig — and therefore the credential helper — applies to every submodule:

- a private submodule gets its own repository-scoped token, minted on demand. No
  `ssh_key_secrets` is needed even when `.gitmodules` uses `git@github.com:`
  URLs: the fragment rewrites SSH to HTTPS
  (`url."https://github.com/".insteadOf`), which is what an installation token
  can authenticate;
- the **broker policy must list every submodule repository**, including other
  owners, or that submodule returns 403;
- relative URLs (`../x`) and same-owner submodules are covered by a single
  `owner` entry;
- `skip_submodules: true` is incompatible with this image: clonerefs then does
  not fetch them and the job container has no helper (the wrapper's `HOME` is
  container-local).

Failure mode to watch: clonerefs runs without `--fail`, so a denied submodule is
logged and the Pod continues with missing content. When rolling this out, read
the clonerefs log for `could not resolve token` or a broker 403 instead of
trusting the job's exit code.

## Build and publish

```sh
# local build, no push (run from this directory: Skaffold resolves the
# Dockerfile against the working directory)
cd prow-clonerefs-broker
skaffold build --push=false --platform linux/amd64

# tests (native control flow, then a docker round-trip against a fake broker)
./test/shell-logic.sh
./test/smoke.sh
```

Publishing follows the repository conventions: `.github/workflows/ci.yaml`
builds the image on pull requests without pushing, and
`.github/workflows/release.yaml` pushes it on merge to `main` with the standard
Skaffold tag (git describe). Pin a digest, not a tag, in the Prow job:

```sh
docker buildx imagetools inspect ghcr.io/pingcap-qe/ee-apps/prow-clonerefs-broker:<tag>
```

## Rollout (in `PingCAP-QE/ci`)

1. Add the broker policy rule for the repositories the job clones (see above).
2. Set `decoration_config.utility_images.clonerefs` to the digest above and
   delete `oauth_token_secret` from the job.
3. Trigger the job and confirm: the Pod is admitted, the clonerefs log says
   `broker credentials configured`, the clone succeeds, and the clone's
   `.git/config` carries no token.
4. Watch broker metrics for 403s and rate limits before widening to the next
   jobs.

## Verification status

- `test/shell-logic.sh` — control flow with stub binaries: helper installation,
  gitconfig fragment inclusion, `HOME` export, argument pass-through,
  delegation when no broker URL is set, warning when `oauth_token_secret` is
  still configured.
- `test/smoke.sh` — docker round-trip against a fake broker: the broker receives
  `{"repo": …, "permissions": {"contents": "read"}}` and git receives the minted
  token.
- The broker's serving certificate is
  `CN=github-token-broker.github-token-broker.svc.cluster.local`, issued by
  `CN=pingcap-internal-services-ca`, which is baked in (`ca/`).
- Not covered here: the private-submodule path (no accessible private repository
  with a private submodule yet). Cover it by cloning a repository that has one
  through the helper before relying on it.

## Risks and costs

- **The Pod's SA token is readable by pull-request code** (every container in
  the Pod has it). That code can mint the same read-only, per-repository tokens
  the clone uses. It cannot write, and it cannot mint for repositories outside
  the broker policy. This is strictly narrower than a PAT in `.git/config`,
  which carries the PAT's full scope.
- **Broker availability is on the clone path.** If `setup` fails the wrapper
  continues without broker auth: public clones still work, private clones fail
  loudly. If the broker is up but denies, git fails at clone time with the
  broker's 403 message.
- **Image maintenance.** clonerefs and the helper are pinned in the Dockerfile
  `ARG`s; rebuild on the same cadence as the other utility images and re-run the
  tests when either moves.
- **The CA is baked in.** A new internal CA or a public broker endpoint means a
  rebuild (see `ca/README.md`).
- **Rate limits.** Each repository (and submodule) costs one token request; the
  broker allows 120/min per caller. A job that clones many private submodules in
  parallel can approach that.

## Files

| path | purpose |
| --- | --- |
| `Dockerfile` | clonerefs + helper + internal CA, both base images pinned by ARG |
| `entrypoint.sh` | wrapper: configure the helper, then exec clonerefs |
| `ca/` | broker serving CA and its refresh procedure |
| `skaffold.yaml` | single-artifact build, linux/amd64 |
| `test/shell-logic.sh` | native control-flow test with stubs |
| `test/smoke.sh` + `test/fake-broker.py` | docker round-trip against a fake broker |
