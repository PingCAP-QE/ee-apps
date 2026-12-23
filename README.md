# EE Applications

Internal tooling and services for PingCAP Engineering Effectiveness.

## Projects

| Directory | Description | Language | Docs |
|-----------|-------------|----------|------|
| [`ee-portal/`](ee-portal/) | [Workspace](https://prow.pingcap.net/web) for builds, Delivery Approval and read-only broker diagnostics | React | [Release and handoff](ee-portal/README.md) |
| [`tibuild/`](tibuild/) | Build orchestration platform (DevBuild, Hotfix, Tekton/Jenkins triggers) — Goa + Ent ORM | Go | [README](tibuild/README.md) |
| [`cloudevents-server/`](cloudevents-server/) | CloudEvents router — receives Tekton events, dispatches via Kafka | Go | [README](cloudevents-server/README.md) |
| [`dl/`](dl/) | Download server for OCI artifacts and GCS objects | Go | [README](dl/README.md) |
| [`delivery-approval/`](delivery-approval/) | Delivery request/approval service in front of dl capability links | Go | [README](delivery-approval/README.md) |
| [`github-token-broker/`](github-token-broker/) | Workload token issuance and separate management reads | Go | [README](github-token-broker/README.md) |
| [`gsa-broker/`](gsa-broker/) | Trusted, persisted GSA collaborator onboarding worker | Go | [README](gsa-broker/README.md) |
| [`chatops-lark/`](chatops-lark/) | Lark (Feishu) ChatOps bot — devbuild, hotfix, cherry-pick commands | Go | [README](chatops-lark/README.md) |
| [`ci-dashboard/`](ci-dashboard/) | CI metrics dashboard — FastAPI backend, React frontend | Python | [README](ci-dashboard/README.md) |
| [`cost-insight/`](cost-insight/) | Cloud cost collection and attribution (GCP BigQuery, AWS) | Python | [README](cost-insight/README.md) |
| [`roster/`](roster/) | Team roster sync from Lark for cost attribution | Python | [README](roster/README.md) |
| [`charts/`](charts/) | Helm charts for all deployable services | Helm | — |

Retired subprojects are removed from the working tree; their source remains available in Git history.

## Repository Structure

Each subproject is an independent module with its own build system. There is no root-level `Makefile` or `go.work` — always `cd` into the subproject first.

## Quick Start

```bash
# Go services
cd tibuild && go test ./... && go build ./cmd/tibuild

# Python services
cd ci-dashboard && make test && make lint

# Container build (any service with skaffold.yaml)
skaffold build --push=false -f tibuild/skaffold.yaml
```

## CI

Pull requests trigger path-filtered builds — only changed subprojects are tested. See [`.github/workflows/`](.github/workflows/) for details.

## License

[MIT](LICENSE)
