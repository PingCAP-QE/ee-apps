# tekton-logs-bridge

Serves Tekton Dashboard step logs from Cloud Logging, so a finished TaskRun
keeps its logs after the pod is gone.

Tekton deletes the TaskRun pod when the run finishes (spot-node eviction makes it
worse), and the Dashboard reads logs through the Kubernetes API. Once the pod is
gone the detail page shows `Unable to fetch logs`. This service implements the
Dashboard's [`--external-logs`](https://github.com/tektoncd/dashboard/blob/main/docs/walkthrough/walkthrough-logs.md)
contract on top of Cloud Logging, which outlives both the pod and the node.

## Contract

The Dashboard calls, for each step container:

```
GET <external-logs base url>/{namespace}/{pod}/{container}
```

| Case | Response |
| --- | --- |
| entries found | `200`, `text/plain; charset=utf-8`, oldest line first |
| no entries (not collected, pruned, wrong name) | `404` |
| namespace outside `-allow-namespaces` | `403` |
| Cloud Logging query failed | `502` |
| `GET /healthz` | `200` |

`textPayload` is returned verbatim. For `jsonPayload` the first present string
field of `message`, `log`, `msg` is used. When a response would exceed
`-max-bytes`, the oldest lines are dropped and
`… truncated by tekton-logs-bridge …` is printed at the top.

The service does not authenticate callers. As a Dashboard sidecar, bind it to
`127.0.0.1:8080` and set Dashboard's `--external-logs` to
`http://127.0.0.1:8080/logs`. Do not expose it through a Service, Ingress or
HTTPRoute unless another control authenticates or isolates the caller.

## Flags

| Flag | Default | Meaning |
| --- | --- | --- |
| `-addr` | `:8080` | listen address |
| `-project` | — | GCP project holding the logs (required) |
| `-log-view` | — | Full `projects/P/locations/L/buckets/B/views/V` resource in `-project`; query only that view. Helm: `bridge.logView` |
| `-lookback` | `168h` | only search logs newer than this |
| `-max-bytes` | `8388608` | response size cap; `0` means unlimited |
| `-allow-namespaces` | "" (all) | comma-separated namespaces the bridge may read |

## IAM

For a sidecar, the Pod's containers share its Kubernetes ServiceAccount and
Workload Identity. Give that identity `roles/logging.viewAccessor` restricted
to a [log view](https://cloud.google.com/logging/docs/logs-views) filtered to
the desired cluster and namespace. Pass the same resource to `-log-view`.
Do not grant project-wide `roles/logging.viewer` to Dashboard. The
`-allow-namespaces` flag limits what the HTTP endpoint serves, not what the
Pod's identity can read.

For existing standalone installs without `-log-view`, project mode is
unchanged and uses a separate Workload Identity:

- GSA `tekton-logs-bridge@<project>.iam.gserviceaccount.com`
- `roles/logging.viewer` on the project (read-only; do **not** use
  `privateLogsViewer`)
- `roles/iam.workloadIdentityUser` for
  `serviceAccount:<project>.svc.id.goog[tekton-pipelines/tekton-logs-bridge]`

The KSA needs the matching annotation
`iam.gke.io/gcp-service-account: <gsa email>`.

`WORKLOADS` log collection must be enabled on the cluster
(`logging_config.enable_components`), otherwise the containers never reach Cloud
Logging and every request returns `404`.

## Local run

```bash
gcloud auth application-default login
go run ./cmd/tekton-logs-bridge \
  -project pingcap-testing-account \
  -lookback 168h \
  -allow-namespaces ee-cd
```

```bash
curl -s "localhost:8080/logs/ee-cd/<taskrun-pod>/step-build" | head
```

## Development

```bash
go test ./... -race
go test ./internal/... -coverprofile=coverage.out && go tool cover -func=coverage.out | tail -1
helm lint charts/tekton-logs-bridge
helm template release charts/tekton-logs-bridge | kubeconform -strict -summary
```

Images are built by the repository's skaffold release (`skaffold.yaml` here,
`.github/workflows/release.yaml` at the root).
