# Runtime contract and current rollout scope

The current milestone is **build-only** on the existing GCP `prow` cluster
(`pingcap-testing-account / us-central1-c`). Reuse the build implementation in
`PingCAP-QE/ci` and its existing execution resources. No dedicated Kubernetes
namespace, node pool, network-policy rollout or new isolated source/staging
system is required for this milestone.

## Current implementation boundary

The onboarding worker is trusted control-plane software. It verifies approved
identity/repository bindings, grants collaborator access, accepts matching
invitations and reconciles revocation using its persistent ledger. It does not
execute candidate code or trigger builds. `access_ready` verifies metadata and
PR/branch access; it is not build-request authorization or a test/release verdict.

The worker's own deployment still needs one replica, a private POSIX ledger,
recreate upgrades, scoped credentials and operator-controlled registrations.
These are requirements for this worker, not a requirement to introduce a new
namespace or replace the shared CI runtime. Existing manually completed bot
onboarding can be used to prove the first fixed-SHA build independently of
rolling out the automatic controller.

## First build integration

1. Adapt GSA source resolution to produce a fixed private-repository ID and SHA.
   Explicitly select the bot credential for the existing checkout path; do not
   expect an installation token to read the advisory private fork or silently
   fall back to another identity/public source.
2. Reuse `ci/tekton/v1/pipelines/pingcap-build-package-linux.yaml`, its builder and
   upload tasks, and the hotfix output settings. Prove one component on Linux
   amd64 before expanding the existing platform matrix.
3. Protect GSA task lists, details, parameters, status APIs and logs with the
   existing CI login system. Check real backend and raw-storage routes too.
   The current read policy is coarse: existing authenticated CI users may view;
   existing create/retry permissions remain separate. Do not promise per-advisory
   access control or candidate-code sandbox isolation in this shared runtime.
4. Record actual commit/tree, platform and artifact digest/checksum. Report
   build completion separately from `tests=not_run`. Reuse hotfix locations,
   keep publisher notifications disabled and do not trigger TiUP or automatic
   public promotion. No dedicated security GAR repository is planned.

## Deferred work

Product CI test tasks, test matrices and test gates belong to the next milestone.
Signing, coordinated merge/disclosure checks and automatic promotion follow
separately. Dedicated namespaces, default-deny networking, cross-run cache/log
isolation and finer read authorization are optional future proposals requiring
their own design; they do not block the current build-only milestone.

The inactive namespace foundation in
[ee-ops#3103](https://github.com/PingCAP-QE/ee-ops/pull/3103) is superseded by this
scope decision and must not be activated as the current rollout plan. It has
not been deployed. The current design does not call for recreating GKE nodes.

## Recorded operational observations

Read-only inspection on 2026-12-14 found NetworkPolicy enforcement disabled,
the existing Workload Identity pool, and workload log collection enabled. The
project also has broad shared Secret Accessor grants. These observations remain
relevant to future permission/rotation work; they do not establish isolation.
Do not put tokens or private advisory parameters in the public CI repository,
command output or shared notifications. The existing secret-management trust
boundary and long-term credential separation/rotation must be described honestly
when the automatic worker is deployed.
