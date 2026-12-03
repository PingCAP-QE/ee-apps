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
| `prow-clonerefs-broker/` | Shell + Dockerfile | Prow clonerefs with a broker credential helper | image only (no Go code) |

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

### prow-clonerefs-broker (shell + Dockerfile)
```bash
cd prow-clonerefs-broker
./test/shell-logic.sh   # control flow with stubs, no docker
./test/smoke.sh         # builds the image and drives the helper against a fake broker
```

## Code Generation

**Run `go generate` after modifying these source files:**

| Project | Trigger file | Command | What it generates |
|---------|-------------|---------|-------------------|
| `dl/` | `design/design.go` | `go generate ./...` | Goa service interfaces |
| `tibuild/` | `internal/service/design/design.go` + `internal/database/schema/*.go` | `go generate ./internal/` | Goa + Ent ORM code |
| `cloudevents-server/` | `ent/schema/*.go` | `go generate ./ent/` | Ent ORM code |

## Container Builds

Local **Skaffold v4beta6** platform settings stay unchanged. Dashboard Actions use `.github/workflows/build-dashboards.yaml` for parallel AMD64 builds and Skaffold dry-run tags; other services keep their existing build paths.

- Callers must declare permissions explicitly: dashboard PR calls are `contents: read` + `pull-requests: read`; release adds `packages: write`. The callee inherits, never elevates.
- PRs only restore caches; release exports `max` app / `min` jobs caches. Changed PR layers are not saved, so dependency changes or missing main caches may be cold on every rerun.
- Dependencies come from `pyproject.toml` before source COPY; project installation retains PEP 517 isolation. Cache/input changes control dependency refresh; dockerignore only reduces context, not build triggers.
- CI app/jobs share a tag; deploy only after both builds succeed. Image formats and schema-safe rollback checks belong in the [cutover runbook](ci-dashboard/docs/ci-dashboard-v2.5-cutover-runbook.md#141-image-format-checks-for-a-schema-compatible-rollback).

```bash
# Local build without push
skaffold build --push=false -f <subproject>/skaffold.yaml

# Local build with push (requires publication authorization)
skaffold build -f <subproject>/skaffold.yaml
```

Build methods: Dockerfile (dl, cloudevents-server, ci-dashboard, cost-insight, roster) or Ko (chatops-lark, tibuild-v2).

## Helm Charts

Located in `charts/`. Published to `oci://ghcr.io/pingcap-qe/ee-apps/charts`.
Charts: `chatops-lark`, `ci-dashboard`, `cloudevents-server`, `dl`, `delivery-approval`, `tibuild-v2`.

## CI Workflows (`.github/workflows/`)

| File | Trigger | Scope |
|------|---------|-------|
| `ci.yaml` | PR to main | Build without push (dashboard Buildx jobs; other services Skaffold) |
| `ci-tibuild-v2.yaml` | PR to main (tibuild-v2 changes) | `go test` + `go build` |
| `ci-prow-clonerefs-broker.yaml` | PR to main (image changes) | shell control-flow test + docker round-trip against a fake broker |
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
