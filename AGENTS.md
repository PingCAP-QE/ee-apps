# AGENTS.md

## Repository Overview

Monorepo for PingCAP Engineering Effectiveness (EE) tools. Each subdirectory is an **independent module** — there is no `go.work` file. Go modules and Python projects coexist. CI is path-filtered: only changed subprojects are tested.

## Project Map

| Directory | Language | Framework | Binary Entrypoints |
|-----------|----------|-----------|-------------------|
| `tibuild/` | Go | Goa v2 + Ent ORM | `cmd/tibuild/`, `cmd/tibuild-cli/` |
| `cloudevents-server/` | Go | Gin + Kafka + Ent | `cmd/server/` |
| `dl/` | Go | Goa | `cmd/server/`, `cmd/server-cli/` |
| `chatops-lark/` | Go | Lark WebSocket | `cmd/server/` |
| `delivery-approval/` | Go | net/http + Ent ORM | `cmd/server/` (`-mode=migrate` for schema jobs) |
| `ci-dashboard/` | Python | FastAPI + React | uvicorn + npm |
| `cost-insight/` | Python | BigQuery/GCS | jobs only |
| `roster/` | Python | Lark API sync | jobs only |

**Archive convention:** retired subprojects live under `archived/` and are not built, published, or deployed. See [`archived/README.md`](archived/README.md).

## Build & Test Commands

**Always `cd` into the subproject directory first.** There are no root-level build commands.

### Go projects (cloudevents-server, dl, chatops-lark, delivery-approval)
```bash
go test ./...
go build ./...
```

### tibuild
```bash
cd tibuild
go test -v ./...
go build ./cmd/tibuild && go build ./cmd/tibuild-cli
```
CI workflow (`.github/workflows/ci-tibuild-v2.yaml`) runs exactly these commands.

### Python projects (ci-dashboard, cost-insight, roster)
```bash
cd <project>
make test     # pytest
make lint     # ruff check
```
ci-dashboard also: `make test-cov` (90% coverage threshold), `make api` (dev server).

## Code Generation

**Run `go generate` after modifying these source files:**

| Project | Trigger file | Command | What it generates |
|---------|-------------|---------|-------------------|
| `dl/` | `design/design.go` | `go generate ./...` | Goa service interfaces |
| `tibuild/` | `internal/service/design/design.go` + `internal/database/schema/*.go` | `go generate ./internal/` | Goa + Ent ORM code |
| `cloudevents-server/` | `ent/schema/*.go` | `go generate ./ent/` | Ent ORM code |

## Container Builds

Build definitions use **Skaffold v4beta6**. CI Dashboard and cost-insight publish `linux/amd64` images for their GCP and Tencent application runtimes; other services retain their configured platforms, generally `linux/amd64,linux/arm64`.

Dashboard Actions call `.github/workflows/build-dashboards.yaml`: changed images build in parallel with Buildx and per-image GitHub Actions layer caches; Skaffold dry-run preserves existing release tags. `.github/dashboard-image-paths.json` selects actual image inputs, excluding tests and design docs. CI app/jobs are selected together with the same tag because deployment shares it; only deploy after both builds succeed. Cached dependency versions refresh when their layer inputs change or the build cache is deliberately bypassed. Check these contracts with `python3 -m unittest discover -s .github/tests -v` (Python 3.11+).

```bash
# Build without push (CI)
skaffold build --push=false -f <subproject>/skaffold.yaml

# Build with push (release)
skaffold build -f <subproject>/skaffold.yaml
```

Build methods: Dockerfile (dl, cloudevents-server, ci-dashboard, cost-insight, roster) or Ko (chatops-lark, tibuild-v2).

## Helm Charts

Located in `charts/`. Published to `oci://ghcr.io/pingcap-qe/ee-apps/charts`.
Charts: `chatops-lark`, `ci-dashboard`, `cloudevents-server`, `dl`, `delivery-approval`, `tibuild-v2`.

## CI Workflows (`.github/workflows/`)

| File | Trigger | Scope |
|------|---------|-------|
| `ci.yaml` | PR to main | Skaffold build (no push) for changed services |
| `ci-tibuild-v2.yaml` | PR to main (tibuild-v2 changes) | `go test` + `go build` |
| `release.yaml` | Push to main/tags | Build + push (dashboard Buildx jobs; other services Skaffold) |
| `build-dashboards.yaml` | Called by CI/release | Parallel AMD64 builds, existing Skaffold tags, per-image layer cache |
| `charts-release.yaml` | Push to main (chart changes) | Helm package + push to OCI |
| `weekly-release.yaml` | Weekly cron (Sunday UTC) | Creates `vYYYY.M.D` tag + release |

## Git Commit Convention

Follow [Conventional Commits](https://www.conventionalcommits.org/):

```
type(scope): description
```

- **Types**: `feat`, `fix`, `docs`, `chore`, `refactor`, `test`
- **Scope**: subproject name — `tibuild-v2`, `ci-dashboard`, `cost-insight`, `dl`, `chatops-lark`, `cloudevents-server`, `roster`, `charts`
- **No scope** for cross-cutting changes (e.g. `fix: auto fixes from pre-commit.com hooks`)
- **Lowercase** description, no trailing period
- English preferred; Chinese acceptable for clarity

## Pull Request Convention

- PR titles and descriptions **MUST be written in English**
- Follow the same Conventional Commits prefix for PR titles as commit messages

Examples:
```
feat(notifier): show all PipelineRuns instead of only the first one
fix(ci-dashboard): keep sticky flaky table cells opaque
docs: add AGENTS.md and update README with project overview
```

## Pre-commit Hooks

```yaml
- end-of-file-fixer
- trailing-whitespace
- gitleaks  # secret scanning — blocks commits with leaked secrets
```

## Key Patterns

- **Goa framework** (dl, tibuild-v2): Design-first API generation. Edit `design/*.go`, run `go generate`, generated code lands in `gen/` or `service/gen/`.
- **Ent ORM** (cloudevents-server, tibuild-v2): Schema files in `ent/schema/` or `database/schema/`. Run `go generate` after schema changes.
