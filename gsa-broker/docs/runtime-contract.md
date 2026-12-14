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

Prepare ee-ops configuration only after the target environment is selected and
its network enforcement is confirmed. The environment must provide:

- An isolated, long-lived execution boundary for `security-ci`, with default-deny
  ingress/egress and measured allowed dependencies. The controller/source-fetch
  and untrusted build workloads have distinct identities and access paths.
- An enforcement-capable GKE deployment or an independently isolated approved
  runner environment. Enabling policies on the existing shared cluster needs
  impact assessment; a separate cluster/project is a candidate to evaluate.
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
initial implementation does not ship an automatically reconciled deployment.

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
