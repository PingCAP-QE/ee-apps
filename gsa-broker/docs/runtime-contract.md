# Runtime contract and deployment prerequisites

The onboarding worker is trusted control-plane software. The long-term
`security-ci` execution environment runs candidate code and requires separate
validation. A successful onboarding ledger does not establish CI isolation.

## Verified current GCP state (2026-12-14)

Read-only `gcloud container clusters describe prow --zone=us-central1-c
--project=pingcap-testing-account` confirmed:

| Field | Observed value |
| --- | --- |
| `addonsConfig.networkPolicyConfig.disabled` | `true` |
| `networkPolicy` | empty |
| `workloadIdentityConfig.workloadPool` | `pingcap-testing-account.svc.id.goog` |
| `loggingConfig.componentConfig.enableComponents` | `SYSTEM_COMPONENTS`, `WORKLOADS` |

The existing ee-ops `apps/gcp/tekton/configs/networkpolicy.yaml` is explicitly
declarative-only and does not restrict egress. Adding a namespace and policy
objects to this cluster cannot establish the required network boundary by
itself. The current workload logging configuration also requires an explicit
review of log routing and readers before handling private candidate output.

## First infrastructure change

The selected target is the **existing GCP `prow` cluster** in
`pingcap-testing-account / us-central1-c`. This is the long-term environment,
not a canary-only cluster. Use separate `security-ci-control` and `security-ci`
namespaces for trusted onboarding and candidate execution. No separate cluster
is planned. Prepare inactive ee-ops configuration before activation; the
environment must provide:

- An isolated, long-lived execution boundary for `security-ci`, with default-deny
  ingress/egress and measured allowed dependencies. The controller/source-fetch
  and untrusted build workloads have distinct identities and access paths.
- Effective network enforcement on the shared cluster. The current inventory
  has nine node pools, fourteen nodes and twenty-two existing NetworkPolicies.
  Enabling enforcement recreates nodes and activates existing policies too;
  traffic review and an approved maintenance plan are required.
- Workload identities limited to each role and GCS object/bucket set. The build
  identity receives no GitHub PAT, signing keys, or hotfix registry credentials.
- Separate verify/release staging, protected source input and cache boundaries;
  final images continue to use the existing hotfix GAR repository after release
  gates. No dedicated security GAR repository is required.
- Restricted dashboard/API, Kubernetes log and Cloud Logging readers. Private
  output must not inherit the ordinary company-wide CI visibility.
- Live probes from the actual workload identities, including denied GitHub/PAT,
  TiUP, cross-run storage/cache and arbitrary egress paths, and approved dependency
  reads. Policy YAML alone is not acceptance evidence.

For the trusted onboarding worker itself, prepare one replica, a private POSIX
ReadWriteOnce ledger volume, recreate upgrades, a non-root security context,
three separately mounted credential Secrets and operator-only registration
configuration. Do not attach these credentials to candidate TaskRuns. The
ee-ops foundation remains outside the parent Flux Kustomization, with zero
worker replicas and a zero-Pod candidate quota until activation gates pass.
A dedicated namespaced SecretStore must use a separately scoped sync identity.
The current project has unconditional Secret Accessor grants to shared secret
sync/CI identities; those inherited paths must be closed for all GSA keys before
uploading long-term credentials. Dedicated per-secret grants do not override
inherited access. Validate allowed and denied reads with actual identities.

The inactive manifests and shared-cluster change review are in
[ee-ops#3103](https://github.com/PingCAP-QE/ee-ops/pull/3103).

## Remaining rollout work

1. Configure separate invitation/source PATs and a scoped management identity;
   validate rotation, actual invitation scope and organization restrictions.
2. Run the worker against an approved no-vulnerability advisory, covering restart,
   missing registrations, unknown invitations and concurrent membership edits.
3. Review and apply environment-specific infrastructure, then execute the actual
   workload isolation probes before any real advisory or candidate execution.
4. Implement trusted fixed-SHA source bundles and manifests, tibuild triggering,
   and a single-component Linux amd64 verify build. `access_ready` alone is not
   build authorization. Extend to multi-platform release and hotfix delivery only
   after their independent gates pass.

Reference: [GKE network policy enforcement](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/network-policy).
