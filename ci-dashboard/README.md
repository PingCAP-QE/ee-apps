# CI Dashboard

This directory contains the first implementation slice for the CI dashboard V1 project.

Current scope in this scaffold:

- SQL migrations for the three V1-owned tables
- shared Python config and database helpers
- job state persistence helpers
- build URL normalization and exact retest parsing helpers
- implemented data jobs:
- `ci-sync-builds`
- `ci-sync-pr-events`
- `ci-sync-flaky-issues`

`sync-flaky-issues` may call the GitHub API to recover issue/PR metadata when the read-only `github_tickets` source omits it. In Kubernetes, the job authenticates to the in-cluster `github-token-broker` with its ServiceAccount (`serviceAccountName: ci-dashboard`) and requests repository-scoped App installation tokens. A static `GITHUB_TOKEN` is used only when `CI_DASHBOARD_GITHUB_PAT_FALLBACK=true` is set explicitly; broker failures otherwise fail the job instead of silently degrading to a PAT.
  - `ci-refresh-build-derived`
  - `backfill-range` for idempotent date-window re-imports
  - one-off Kubernetes backfill helpers under `k8s/backfill/`
  - recurring flaky issue sync helper under `k8s/cronjobs/`
- implemented read-only FastAPI query endpoints for:
  - `/api/v1/status/freshness`
  - `/api/v1/filters/*`
  - `/api/v1/builds/*`
  - `/api/v1/flaky/trend`
  - `/api/v1/flaky/composition`
  - `/api/v1/flaky/distinct-case-counts`
  - `/api/v1/flaky/issue-weekly-rates`
  - `/api/v1/flaky/top-jobs`
  - `/api/v1/flaky/top-cases`
  - `/api/v1/flaky/period-comparison`
  - `/api/v1/failures/*`
- first React dashboard shell under `web/`, including:
  - `Overview`
  - `Build Trend`
  - `Flaky`
- project docs under `docs/`, including `functional-design/`

Not implemented yet:

- deeper build/failure drill-down pages and richer table views
- infra / Jenkins specific pages

## Backend authentication

The app requires a verified company Google ID token by default, including on
in-cluster Service/Pod requests. Deployment needs Envoy ID-token forwarding and
explicit client-ID/Workspace-domain configuration; merging code alone is not a
production fix. See [the authentication and rollout contract](docs/backend-auth.md).
Approved server applications can alternatively use an individually scoped API Key
in `X-CI-Dashboard-API-Key`; only the 17 approved Flaky GET JSON endpoints can be
configured. Keys/expiry/permissions come from the app-only Secret-backed
`CI_DASHBOARD_API_CLIENTS_JSON`; missing configuration disables this alternative.
The separate `/dashboard-api/v1/...` machine routes and real keys must be prepared
in a separately authorized deployment—merging app code does not enable access.
Google browser authentication and Utilization's email restriction stay unchanged.
`make api` / `make api-tidb` opt out only for loopback local development.

**Resource Utilization** additionally requires the verified Google login email
in the API deployment's `CI_DASHBOARD_UTILIZATION_ALLOWED_EMAILS` (comma-separated
exact company email addresses; case-insensitive). Set it in the deployment's
existing Helm `env` or `secretEnvFrom` configuration alongside
`CI_DASHBOARD_UTILIZATION_ENABLED=true`. An unset/empty list or disabled company
authentication does not grant utilization access. Other dashboard pages retain
the existing company-only policy. The UI checks `/api/v1/utilization/access`;
all utilization data endpoints enforce the same allowlist independently.

## Cost maintenance read isolation

`CI_DASHBOARD_COST_MAINTENANCE` defaults to `false`. When explicitly enabled, all
cost and weekly-cost page APIs return HTTP 503 with `Cache-Control: no-store`
before business SQL. AWS utilization billing metadata returns its existing
unavailable response with reason `maintenance`, also before SQL. Ordinary CI APIs,
Tencent metadata and collectors are not disabled by this setting.

This is a coordinated maintenance window, not an automatic cutover: isolate all
API instances and drain in-flight readers before any separately authorized billing
replacement. Enabling one process does not prove production read isolation.
The switch does not stop writers or collectors. For the opt-in public billing
contract, exact 13-account scope, unchanged 7266/Tencent paths and monitoring rules,
see [the billing operations guide](../cost-insight/docs/pub-ci-qa-billing-operations.md).

## Local Test Run

This scaffold supports local unit tests with sqlite and does not require a remote TiDB instance.

Recommended local setup:

```bash
cd ci-dashboard
python3 -m venv .venv
./.venv/bin/pip install -e '.[dev]'
PYTHONPATH=src ./.venv/bin/python -m pytest --cov=src/ci_dashboard --cov-report=term-missing
make sync-builds
make sync-pr-events
make sync-flaky-issues
make refresh-build-derived
./.venv/bin/python -m ci_dashboard.jobs.cli backfill-range --start-date 2025-12-01 --end-date 2025-12-07
make api
make web-install
make web-dev
make web-build
```

Notes:

- tests use sqlite fixtures and run locally
- production-style DB config still uses `TIDB_*`
- database limits default to a `10 + 10` connection pool, a 5-second pool/connect wait, a 30-second query/write deadline, and a 35-second read deadline; the query timeout must not exceed the read timeout; override them with the `CI_DASHBOARD_DB_POOL_SIZE`, `CI_DASHBOARD_DB_MAX_OVERFLOW`, `CI_DASHBOARD_DB_POOL_TIMEOUT_SECONDS`, `CI_DASHBOARD_DB_CONNECT_TIMEOUT_SECONDS`, `CI_DASHBOARD_DB_READ_TIMEOUT_SECONDS`, `CI_DASHBOARD_DB_WRITE_TIMEOUT_SECONDS`, and `CI_DASHBOARD_DB_QUERY_TIMEOUT_SECONDS` environment variables
- PyMySQL connection establishment retries a transient transport failure once, with short jitter and only while the configured connect budget remains. Greeting/TLS/init-command I/O uses the remaining connect budget; normal read/write timeouts are restored before business SQL. Only the API also allows a second fresh connection on a transport timeout during connection establishment. With the default 5-second connect budget it reserves about 2.5 seconds for the first attempt. TCP dials divide the remaining attempt budget equally among the answers not yet dialed in that attempt (initially about 1.25 seconds per peer with two DNS answers). Fast failures leave more time for the next peer, but a slow TCP handshake can exceed its share. After a failed greeting, a retry starts with the next untried DNS answer, or with the peer that reached TCP if all answers were tried. Address selection is local to one fresh connection, and TLS still uses the configured hostname. DNS resolution and successive handshake I/Os are not under a hard wall-clock deadline. Authentication rejection is not retried, and jobs still do not retry connect timeouts. `pool_pre_ping` remains enabled. In both the API and jobs, pool validation (`COM_PING`) and SQLAlchemy connection setup (`SET NAMES`) cap each socket wait at the smaller of its usual timeout and the connect timeout (5 seconds by default), not the 35-second business read timeout. A failed ping lets SQLAlchemy replace the connection before business SQL starts; this is not a total HTTP request deadline. Pooled connections are recycled on checkout after 900 seconds (before the production NAT's 1200-second idle timeout).
- No in-flight API SQL or transaction is automatically replayed. A query read timeout still fails instead of repeating an expensive query beyond the HTTP deadline; slow-query optimization remains separate from reconnect handling.
- MySQL/PyMySQL connection failures emit a failure-only `database_connection_failure` WARNING with numeric local/connected-peer tuples, UTC capture/error times, elapsed time since that DBAPI connect attempt began (including earlier dials; connection age for pooled failures), process/connection IDs, attempt/dial numbers, and error class/integer code. The API copies endpoints before the driver takes ownership; jobs cache endpoints only after their DBAPI connection succeeds, so jobs' earlier handshake failures have unknown (`null`) endpoints. Pool reuse preserves the connection identity; reconnects replace it. DNS/dial, combined MySQL setup, SQLAlchemy connection setup, statement, COMMIT/rollback and pool cleanup are distinguished where the actual boundary is known; pre-ping invalidations conservatively use `pool_invalidation`. Failed COMMIT remains `commit_outcome=unknown`, never a replay authorization.
- These new records contain no SQL, parameters, exception text, credentials or business content. Endpoint/clock/logger errors are best-effort only. There are no success logs, extra network calls, new settings or dependencies; at most one new metadata line is attempted per failed physical dial/connection (aggregate volume scales with failures, without a lifetime cap/sampler). Existing logs are unchanged. The endpoint is the socket peer, potentially a proxy; Pod-to-node SNAT and a unique match to GCP network logs are not established by this record. No historical sockets or network root cause can be reconstructed from it alone.
- Example MySQL overrides (positive integers; timeouts in seconds, pool limits in connections). Keep the query timeout no greater than the read timeout, and choose budgets for your HTTP gateway:

  ```sh
  export CI_DASHBOARD_DB_POOL_SIZE=10
  export CI_DASHBOARD_DB_MAX_OVERFLOW=10
  export CI_DASHBOARD_DB_POOL_TIMEOUT_SECONDS=5
  export CI_DASHBOARD_DB_CONNECT_TIMEOUT_SECONDS=5
  export CI_DASHBOARD_DB_QUERY_TIMEOUT_SECONDS=10
  export CI_DASHBOARD_DB_READ_TIMEOUT_SECONDS=12
  export CI_DASHBOARD_DB_WRITE_TIMEOUT_SECONDS=10
  ```

- local development can use `CI_DASHBOARD_DB_URL=sqlite+pysqlite:///./ci-dashboard.sqlite`; MySQL/TiDB pool and timeout controls are ignored for SQLite URLs
- FastAPI serves the built frontend from `web/dist` after `make web-build`
- set `CI_DASHBOARD_STATIC_DIR` when the built frontend lives outside the default repo or container layout
- CI analytics and filter-option APIs default omitted dates to the last 30 UTC
  calendar days including today. Every bucket granularity supports up to one
  calendar year: End must be strictly before Start plus 12 calendar months,
  clamped to the target month's last day when needed. This permits more than
  90 days, including 366-day leap-year windows; it is not a fixed 365-day cap.
  Both dates must be supplied together; a single date or
  an oversized range returns HTTP 422 before SQL. Reversed ranges retain HTTP
  400. Dates must fall between `1970-01-01` and `9999-12-24` inclusive to leave
  room for previous-period windows, two-day lookahead and weekly arithmetic.
  Flaky period comparison applies the same limits to each period. Undated direct
  migration-comparison requests also use today's UTC date as their end anchor;
  the UI already sends explicit dates. Fixed historical baseline windows are
  unchanged. Branch choices are scoped to the selected dates, matching job/cloud-phase choices.
- comma-separated `job_name`, `cost_source`, and owner/team/project include/exclude
  filters accept at most 100 raw entries and 8192 UTF-8 bytes per parameter;
  empty and duplicate entries count toward the request budget before normal
  trimming/deduplication. These limits apply to CI, filter-option, comparison
  job lists, and shared Cost filter parsing; Cost date-window rules are unchanged.
  Oversized filters return HTTP 422 before splitting, SQL bind expansion or DB
  reads. Background jobs and direct query helpers retain their existing behavior.
- before deploying the Top 10 flaky case endpoint, apply
  `sql/033_add_flaky_report_time_index.sql` to the serving database. Its narrow
  `(flaky, report_time)` index supports report-time range scans even with all repos
  or all branches selected; verify those scopes with `EXPLAIN` after applying it.
- the Flaky tab's Top 10 case table ranks distinct builds affected by a flaky case
  (`problem_case_runs.flaky = 1`) in the selected UTC report-time window. Repo and
  branch refer to the tested code, not the triggering build or the tracking Issue.
  Job filters use attributable CI builds; cloud filters follow the reported build
  controller. A build may eventually pass after retry: “Affected builds” counts
  builds where the case was reported, not final failed build states, and is not a
  flaky rate. Expanding a row lists at most the 10 most recent build URLs, on the
  controller that reported them. Associations use tracked Issues
  with the same repo and case name, regardless of Issue branch, status, or lifetime;
  they do not confirm the same failure cause. Cases without a matching Issue remain
  visible. Issue status and bucket granularity do not change this ranking.
- the Cost and CI details insight tabs are always available
- the Cost tab prioritizes its top spend/breakdown requests: share and trend
  charts have independent loading/error states, and Engineering Group shares
  load after those requests settle for the selected filter scope. Changing only
  the breakdown grouping or drilldown does not refetch Engineering Group data.
  Resource details remain on demand, including while other charts are loading.
  Summary cards show placeholders until spend is available instead of displaying
  pending or failed queries as zero spending.
- CI and QA Cost Weekly use the previous complete **Sunday–Saturday UTC** week,
  including WoW, eight-week histories, weekly budgets, and allocation panels.
  Their budget-period cumulative charts use Sunday-based weekly buckets too.
  Monthly/daily scopes and other dashboards' week buckets are unchanged. This
  adds a day of billing-arrival buffer for Tuesday Beijing-time review, not a
  completeness guarantee; late imports/corrections can still change totals.
  See [QA calendar rules](docs/weekly-cost-design.md#calendar-and-data-contract)
  and [CI report rules](docs/ci-weekly-cost-design.md#weekly-calendar-and-billing-delay).
- the Cost tab uses T+3 data availability in UTC. End has a hover/focus info hint,
  its calendar and URL filters cap End at the latest available date, and the
  default End date uses the same three-day lag.
- the Cost tab supports Day, Week, and Month buckets. Day is limited to 14 days
  including both dates. Week requires the end date to be strictly before the
  start date plus two calendar months (clamped to the target month's last day
  when necessary): July 1 through August 31 allows Week, but July 1 through
  September 1 requires Month. The UI disables incompatible options and
  automatically coarsens invalid Day/Week selections; the Cost API enforces these limits.
  Month requests require the end date to be strictly before the start date plus
  12 calendar months, using the same month-end clamping rule. For example,
  July 1, 2025 through June 30, 2026 is allowed; July 1, 2026 is not.
  Cost API requests without dates default to the last eight complete weeks for
  Week or the last 12 complete calendar months for Month. Day requires both
  dates explicitly. Supplying only one date, a reversed range, or an oversized
  range returns HTTP 422 before any cost query runs. The monthly limit is
  enforced server-side even when the UI or a direct caller requests a longer range.
- during UI iteration, run `make api` and `make web-dev` in separate terminals
- `backfill-range` is stateless and does not update `ci_job_state`, so the same time window can be re-imported safely
- `CI_DASHBOARD_REFRESH_BUILD_LIMIT` controls how many impacted builds one `refresh-build-derived` run will process before checkpointing and continuing in the next CronJob run; the default is `5000`, valid values are positive integers, and smaller values trade shorter/faster runs for more CronJob passes before backlog catch-up finishes
- `CI_DASHBOARD_FORCE_FLAKY_STALE_CLEANUP=true` lets `sync-flaky-issues` apply stale flaky issue cleanup after an intentional large `flaky-test` label purge; empty source sets still skip cleanup, and the one-off Job renderer exposes this as `--force-flaky-stale-cleanup true`
- `CI_DASHBOARD_GITHUB_BROKER_URL` selects the GitHub token broker used by `sync-flaky-issues` (default `http://github-token-broker.github-token-broker.svc`; an empty value disables the broker). `CI_DASHBOARD_GITHUB_BROKER_TOKEN_FILE` overrides the projected ServiceAccount token path, and `CI_DASHBOARD_GITHUB_PAT_FALLBACK=true` opts into a logged `GITHUB_TOKEN` fallback.
- `scripts/render_backfill_job.sh` renders a one-off Kubernetes Job manifest for GKE backfill runs
- `scripts/render_flaky_issue_sync_cronjob.sh` renders a recurring Kubernetes CronJob manifest for daily flaky issue sync
- `scripts/render_jenkins_worker_deployment.sh` renders the V3 Jenkins event worker Deployment manifest
- `scripts/render_archive_error_logs_cronjob.sh` renders the V3 Jenkins error-log archive CronJob manifest
- When a Jenkins finished event's `PROW_JOB_ID` matches an existing build, its
  canonical build URL must also agree. Relative URLs and
  `jenkins.jenkins.svc.cluster.local` URLs are controller-ambiguous: their full
  canonical path must match, then the worker keeps the Prow-matched row's
  controller for the build, audit URL, cloud phase, and timings request. This
  includes Tencent (`do.pingcap.net`); the topic is not assumed to be GCP-only.
  Explicit public controller URLs must agree with the stored controller too.
  Normalization accepts trailing-slash/redirect variants while keeping different
  jobs, build numbers, and staging paths distinct. A conflicting, missing, or
  invalid stored URL fails closed: no build row is updated or inserted via a
  fallback, and no timings enrichment is queued.
  The failed event remains in the audit table; Kafka offsets follow the existing
  audited-failure commit policy, so these events are not retried automatically.
  Repair the stored identity using the trusted Prow sync, then explicitly replay
  the failed event with the same event ID; replay stays failed until the conflict
  is resolved. Without a Prow-ID match, existing new-build and URL-only merge
  behavior (including the GCP default for ambiguous URLs) is unchanged.
- Jenkins updates also check the matched URL and compatible Prow ID in the write
  predicate so a stale lookup cannot overwrite a changed merge target. SQLAlchemy
  enables MySQL/PyMySQL matched-row counting, so identical deliveries still match
  rather than being mistaken for identity changes. Conflict audit reasons include
  the row/Prow IDs and canonical event/stored URLs, not raw URL credentials. The
  authoritative `sync-builds` reconciliation rules, new-build ingestion, and
  URL-based merging of events without a Prow ID are unchanged. These checks
  are defense in depth, not producer authentication: `/events` authentication,
  producer authorization, and Kafka producer ACLs still require separate review.
- Jenkins finished events asynchronously enrich the canonical build row from the
  Jenkins `/timings/` page. This fetch is best-effort and does not block Kafka
  offset commits.
- `backfill-jenkins-timings --lookback-days 30` provides a one-off historical
  repair command; it is intentionally not deployed as a recurring CronJob.
- `CI_DASHBOARD_JENKINS_INTERNAL_BASE_URL` overrides only `prow.tidb.net` (GCP)
  Jenkins requests. `do.pingcap.net` (Tencent) and other controllers keep their
  original host for console logs, pipeline-node APIs, and timings.
- Jenkins console-signal enrichment scans a bounded prefix, not just the tail:
  at most 8 MiB of UTF-8 log data, with one lookahead byte and a streaming chunk
  of at most 64 KiB of read-ahead. OOM/eviction signals within that window retain
  their surrounding lines; the excerpt remains capped at 16 KiB. Larger logs
  include an explicit scan-truncation notice, so missing later signals are not
  presented as a complete scan. This `consoleText` request requires identity
  encoding and rejects unexpected compression before reading the body to avoid
  decompression bypassing the byte budget. Existing tail and pipeline-node log
  retrieval are separate paths and are unchanged by this enrichment limit.
- Error Catalog excludes effective `OTHERS / SUPERSEDED_BY_NEWER_BUILD`
  cancellations, including from its trends, rankings, drilldowns, and coverage.
  Raw build states and taxonomy records remain unchanged. Historical Tencent
  archive recovery is described in [the repair runbook](docs/tencent-jenkins-error-archive-repair.md).

## Local Frontend Against TiDB

For local UI iteration with real TiDB data:

```bash
cd ci-dashboard
make prepare-local-tidb-env
make PYTHON=./.venv/bin/python api-tidb
```

In a second terminal:

```bash
cd ci-dashboard
make web-install
make web-dev
```

Notes:

- `make prepare-local-tidb-env` reads the current Kubernetes secrets:
  - `apps/ci-dashboard-eq-prd-insight-db`
  - `apps/ci-dashboard-backfill-ca` as CA fallback when the DB secret exposes a container-only `TIDB_SSL_CA` path
- it writes local-only files under `ci-dashboard/.local/`
- Vite proxies `/api/*` to `http://127.0.0.1:8000`, so the browser still talks only to the local dev server
- you can verify the chain with:
  - `curl http://127.0.0.1:8000/api/v1/status/freshness`
  - `curl http://127.0.0.1:5173/api/v1/status/freshness`

## Resource utilization

`CI_DASHBOARD_UTILIZATION_ENABLED=true` enables the read-only utilization APIs.
The **Resource Utilization** page defaults to Tencent. Select **AWS EC2** to
read billing-discovered instance-days for account `946646677266` from the
shared `machine_utilization_daily` table (`resource_class='ec2'`, empty `cluster_id`). AWS has CPU only; there is no
memory or Pod view.

The account-aware page reads `GET /api/v1/utilization/daily?account_id=946646677266`
for AWS daily detail, with the same `metrics.cpu.sample_minutes` contract as Tencent.
The compatibility endpoint `GET /api/v1/utilization/aws-ec2/daily` accepts paired `start_date` and
`end_date` within the last 365 Beijing dates, including today. When omitted,
the default is the previous Beijing week plus the current week to date.
Optional exact `instance_id` and `region` filters and bounded `page`/`page_size`
parameters apply to the returned rows. Mean and peak CPU are CloudWatch's native
daily `Average` and `Maximum`. Planning records every billed instance-day; until
the worker obtains both statistics, mean and peak show as N/A. A measured zero remains 0%. An empty result denotes no stored rows, not
zero utilization or proof that no instance ran.

Both clouds use the existing database column `cpu_sample_minutes` and expose
CPU duration through the same API path, **`metrics.cpu.sample_minutes`**, built
by the shared machine-metric serializer. AWS memory metrics are unknown because
this collector is CPU-only. The shared **Duration** column identifies AWS time as a
billed runtime estimate in its tooltip. It uses CUR billed runtime usage,
rounded down to whole minutes (for example, 82 seconds becomes `1 min`, not `0.0 h`), not
billing bucket boundaries or CloudWatch sample counts. Positive integers
`1..1440` are returned unchanged; historical `0` and `NULL` values return `null`
and display as N/A. Negative, fractional, or over-1440 values in returned rows make the response
unavailable with `invalid_data`. Billed rows awaiting CPU measurement remain in daily detail
but are excluded from fleet observations; range summaries do not infer monitoring coverage. This is not CloudWatch effective coverage and
is never a denominator or weight for the native AWS daily CPU statistics.
Tencent observation semantics are unchanged; no new database field or DDL is required.

Machine daily detail shows flagged / total distinct machines and average daily
flagged / total machines for the current detail scope. Both daily averages use
the same dates with stored machine rows; days without stored facts are not treated
as zero. Expand the daily counts for each recorded date. Totals include machines
with missing required measurements, whose separate assessment count prevents
interpreting missing data as healthy utilization.

**Focus only** filters the full detail result before sorting and pagination:
AWS requires a CPU daily peak below 1% and more than 120 recorded CPU minutes;
Tencent additionally requires CPU mean below 1%, Memory mean and peak below 10%,
and more than 120 recorded minutes for both metrics. Existing low-utilization
badges do not require the duration threshold. The review cards retain the original
scope when focus filtering is on. Duration is per Beijing day, not machine age or
continuous idle time; Tencent legacy durations may be observed rather than billed
minutes. Missing metrics or duration never qualify. No collector or schema change
is needed.

Machine metadata dialogs also offer Tencent monitoring links for the supported
Beijing and Hong Kong regions. CVM links open the selected instance's Beijing
calendar day in Tencent's preset dashboard. Native-node links copy the `np-*`
ID on click and open the cluster's TKE node list; users paste/search the ID,
select the matching row, click **Monitor**, and choose the report date manually.
Nodes no longer present in the list cannot be selected through this entry.
Clipboard failure is shown in the original dialog with a manual-copy hint and
does not block navigation. Browser context-menu navigation does not activate
copying; copy the node ID manually when using that instead of clicking the link.
Use the Tencent Cloud account shown in the dialog; links do not switch accounts.
AWS EC2 dialogs offer the same **View this day's monitoring** entry, opening
CloudWatch `AWS/EC2:CPUUtilization` Average and Maximum curves for that row's
instance and region. The full Beijing calendar day is passed as an absolute UTC
window (midnight Beijing is 16:00 UTC on the preceding date); the console's display
timezone is not overridden. Curves use five-minute periods, or hourly periods
when the window starts more than 63 days ago, following CloudWatch retention.
Use the AWS account shown in the dialog; the link does not switch accounts and
AWS may ask you to select an existing session. No memory metrics are added.
Commercial AWS regions are supported; China/GovCloud endpoints are not.
Links remain available independently of billing metadata loading or failure.
An empty CloudWatch graph is not evidence of zero CPU; access, retained data and
instance history can limit what the console displays. Collection and database
schemas are unchanged.

### Azure Dev

Select **Azure Dev** for subscription `aaa5414d-7537-4e24-99bd-a7a841221810`.
The shared daily, machine-report and status APIs accept the full subscription GUID;
`azure_vm` and `azure_vmss` are machine classes with an empty cluster ID and a
complete lowercase ARM machine ID. The existing utilization enable switch and
verified-email allowlist still apply. Azure metadata, Pod queries, Focus and
low-utilization screening are not supported.

Azure rows represent **billing candidates**, not an exact running inventory or
proof that billing is complete. CPU uses provider-native daily mean/maximum;
memory uses the **available-memory complement** (100 minus native daily average,
100 minus native daily minimum), not necessarily Linux used memory. Both means
are stored directly, never multiplied or divided by billing minutes. A measured
0% remains valid even with unknown duration; a NULL peak means missing measurement.
Range means weight each metric's valid days equally, peaks use the largest daily
peak, and fleet means weight observed machines equally per metric.

Both duration columns hold the same **billed compute approximation**, not separate
CPU/memory monitoring coverage; never add them together. Zero encoding displays
as N/A, not confirmed zero runtime. Range duration is N/A if any selected day is
unrecorded or has unknown duration; it is never uptime. Responses include
`statistic_basis=provider_daily`, `duration_basis=billed_compute_approx` and
`population_basis=billing_candidates`. Status counts retained candidate
machine-days, both metrics saved, partially missing, fully missing, and unsettled
metric tasks; completion of metrics does not certify duration or billing completeness.

The read-side configuration marker is `cost_job_state.job_name =
utilization:azure:aaa5414d-7537-4e24-99bd-a7a841221810`, with
`watermark_json.provider_contract = "azure-vm-native-daily-v1"`. No Tencent
maintenance/Pod fields are required. Deploying the read path does not configure
Azure collection or grant production access; default-off collection, the account
column-width migration, production identity and source validation remain separate.

## Daily cost source freshness

The existing `check-data-freshness` job can also compare each active cost account's
BigQuery availability against imported summary and attribution dates. It is opt-in:
set `FRESHNESS_COST_BQ_ENABLED=true`, an explicit `FRESHNESS_COST_BQ_PROJECT`, and
`FRESHNESS_COST_BQ_LOCATION=us-west1`. Use the existing dedicated warehouse Workload
Identity, not shared-account impersonation. Lark messages contain only failures
and concise delay/allowance details; healthy runs send nothing. Full signed date
diffs and scope diagnostics stay in logs. Cost DATE checks use UTC calendar-day
allowances; `FRESHNESS_DRY_RUN=true` reads and prints without sending.

See [the design and rollout contract](docs/cost-source-freshness-design.md) for
bounded query budgets, importer eligibility, explicit dormant-source exceptions,
and AWS split/F04 scope limitations. Even when upstream scope is unverified,
per-account local summary data older than seven UTC days or missing from the
observation window raises an alert (with a bounded initial grace for explicitly
dated new sources). This is not a claim that account-wide source dates verify
the F04 tenant boundary. The checker does not import or repair data.

## Container Builds

This project now provides two container entrypoints:

- `Dockerfile.app` for the FastAPI + React dashboard app
- `Dockerfile.jobs` for CLI-driven sync and backfill jobs

Recommended image repositories:

- `ghcr.io/pingcap-qe/ee-apps/ci-dashboard`
- `ghcr.io/pingcap-qe/ee-apps/ci-dashboard-jobs`

Repository-local image build wiring is defined in `skaffold.yaml`:

```bash
cd ci-dashboard
skaffold build --push=false --default-repo ghcr.io/pingcap-qe/ee-apps
```

Notes:

- `Dockerfile.app` builds the frontend with production base path `/dashboard/`
- `Dockerfile.jobs` now installs directly from source and no longer depends on a prebuilt wheel in `dist/`
- local-only files under `.local/` are excluded from the Docker build context and are not baked into images
