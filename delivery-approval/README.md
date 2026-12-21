# delivery-approval

Delivery approval service for the `dl` capability links. It owns:

- the OIDC-protected request form and approval pages (Phase 2),
- the request/approval state machine and audit trail (Ent + TiDB),
- per-file calls to `dl`'s `POST /api/v1/shares` and `DELETE /api/v1/shares/{id}`,
- encrypted, one-time `download_url` storage and Lark delivery (later phases).

`dl` stays the low-level capability service. This module talks to it over HTTP;
it does not import `dl` and does not share its database.

The operator runbook — request lifecycle, approval/revocation, audit queries,
log fields and the Lark/TiDB/`dl` degradation paths — is
[`docs/approval.md`](docs/approval.md).

## Phase 1 scope

This phase adds the service skeleton, configuration and storage:

- private probe listener (`/livez`, `/healthz`, `/metrics`);
- application listener with no business routes yet (all 404) — the form lands in
  the next phase;
- `config` package with defaults, validation and hot reload;
- Ent schemas for `requests`, `request_files` and `request_events`;
- TiDB store with conditional status transitions and an append-only event table;
- a separate migration command.

## Phase 2 scope

- Validate the Google ID token forwarded in `X-Approval-Id-Token` (signature,
  audience, `email_verified`, allowed domain) and never trust other identity
  headers.
- Server-rendered request form (`GET /`), request creation (`POST /requests`),
  my-request list (`GET /requests`) and detail (`GET /requests/{id}`).
- CSRF cookie with a hidden form token bound to the verified account (reload after account changes), plus strict same-origin form action, CSP
  `default-src 'self'`, no inline scripts, `X-Frame-Options: DENY`.
- Per-requester limits: pending count and requests in the last 24 hours.
- Exact, unambiguous artifact input: one `request_file` per requested
  repository/tag/filename (a single repository with up to 10 files in this
  phase; the form accepts several repositories per request since the multi-target
  change below).

## Phase 3 scope

- Approver actions on the detail page: approve / reject with a note, and revoke
  for the requester or an approver.
- `GET /pending` for approvers, plus the pending section on `GET /requests`.
- Every approval decision is an atomic store transition: conditional
  `UPDATE ... WHERE status='pending'` plus an append-only `request_event` in the
  same transaction.
- A 60s expiry sweeper moves `pending`/`approved` requests past `expires_at` to
  `expired`; approved requests also revoke their issued shares best-effort.
  The revoker is nil until the dl client phase, so today it only expires the
  request.
- Self-approval and non-approver decisions are rejected in the app, not by the
  route config.

## Phase 4 scope

- `internal/dl`: client for `POST /api/v1/shares` and `DELETE /api/v1/shares/{id}` with
  issuer bearer auth, fixed error classes and retries for 429/5xx/timeouts.
- `internal/secure`: AES-256-GCM sealing for the one-time `download_url`.
- `internal/delivery`: issues one share per file, stores `share_id` + sealed URL,
  builds links by decrypting in memory, retries notification up to 5 times, and
  revokes every issued share + clears sealed URLs on failure.
- Approval now triggers delivery asynchronously (5-minute budget); the Lark
  notifier is added in Phase 5. Until then `Delivery` is nil in the server wiring,
  so this phase does not change runtime behavior.

## Phase 5 scope

- `internal/lark`: outbound-only Lark OpenAPI client (no WebSocket, no event
  subscription, no card callback).
  - approval card containing the review link and no download token; when
    `lark_notification_chat_id` is set it goes to that group, when empty it is
    sent privately to every configured approver;
  - optional app-level urgent (`lark_buzz`) in group mode, with email → open_id
    lookup and a cache; DM mode does not call urgent because the card is
    already a private message; a partial DM failure is logged, and only a
    total failure of every approver is returned as an error;
  - private text message with the one-time delivery links and each file's
    pinned `sha256` (omitted when `dl` reported none);
  - private rejection/revocation messages and a fixed-class delivery-failure
    message (no upstream error body or token).
- Approval cards are patched after the decision: `request_events` stays the
  audit log, `approval_cards` stores one `(request_id, approver_email,
  message_id)` row per delivered card, and approve/reject/revoke/expire patch
  each card to its decided state so nobody clicks a stale button. Patching is
  best effort (Lark only patches cards sent in the last 14 days) and never
  changes a decision.
- Server wiring enables delivery when `DL_APPROVAL_LARK_APP_ID`,
  `DL_APPROVAL_LARK_APP_SECRET`, `DL_APPROVAL_DL_ISSUER_SECRET` and
  `DL_APPROVAL_URL_ENCRYPTION_KEY` are present. `lark_notification_chat_id` is
  optional: empty means per-approver DM. A partially configured provider fails
  startup.
- The expiry sweeper now uses the same `dl` client as revoker.

## Later changes

- Form prefill from `repository`/`tag`/`file`/`files` and TTL presets with an
  optional override; TTL is displayed as a standard duration.
- Decided cards state the outcome in the header colour, the decision line and the
  button label, and the expiry sweep also DMs the requester (see
  `docs/approval.md`).
- Multi-target requests: the form asks for one `<repository> <tag> <filename>`
  line per file, up to 30 per request, so one approval can cover several
  repositories. There is no append-after-submit path on purpose — an approver
  must see the whole set before deciding. The approval card lists the same lines.

## Configuration

```bash
cp config.example.yaml config.yaml
```

The `config.yaml` file is validated strictly (unknown fields are rejected) and
reloaded every 30 seconds when the mounted Secret file changes. Secrets are not
part of this file:

| Environment variable | Purpose |
| --- | --- |
| `DL_APPROVAL_DATABASE_DSN` | TiDB MySQL-protocol DSN for the runtime role |
| `DL_APPROVAL_LARK_APP_ID` / `DL_APPROVAL_LARK_APP_SECRET` | dedicated delivery-approval Lark app |
| `DL_APPROVAL_DL_ISSUER_SECRET` | bearer secret for `dl` management API |
| `DL_APPROVAL_URL_ENCRYPTION_KEY` | base64 32-byte AES-256 key for sealed URLs |

Both `listen` and `health_address` are separate listeners. Never expose
`health_address` through the Gateway or a Service.

`public_url` is the browser-facing base of the pages, and its path is also the
mount point: the HTTP route publishes `/dl/grants`, rewrites that prefix to `/`
before forwarding, and the handler rebuilds it for every link and redirect.
Changing the mount point therefore means changing both the route and
`public_url`, and keeping the two in sync.

## Pages

`public_url` is the browser-facing base, and its path is also the mount point:
the HTTP route publishes `/dl/grants`, rewrites the prefix to `/`, and the
handler rebuilds it for every link and redirect.

The form asks for a target block: one line per file, whitespace separated, up to
30 lines per request. A request may span several repositories, and one approval
covers exactly the list that was submitted.

```text
registry.example.com/project/hub/package      v8.5.4  tidb.tar.gz
registry.example.com/project/hub/package      v8.5.4  tikv.tar.gz
registry.example.com/project/hotfix/package   v8.5.4  tikv-hotfix.tar.gz
```

Every line is validated on its own (`repository`, `tag`, `filename`), an error
names the offending line, and an identical repository/tag/filename is only kept
once — the store's unique index is per request. The approver card lists the same
lines, so what was approved is what gets issued.

The form can also be prefilled from the query string, which lets an existing
`/dl/oci-file/<repository>?file=…&tag=…` link be turned into an approval request
by pointing it at the form:

```text
<public_url path>?repository=registry.example.com/project/hub/package&tag=v8.5.4
                 &file=tidb.tar.gz&file=tikv.tar.gz&note=customer%20asked
```

- `file` may repeat; `files` also accepts a newline- or comma-separated list.
  Each entry becomes one `<repository> <tag> <filename>` line using the query's
  `repository`/`tag`; edit the lines to add another repository.
- `ttl` is **not** read from the query: it always starts at
  `default_ttl_seconds`. In the form it accepts seconds (`86400`) or a Go
  duration with hour/minute/second units (`24h`, `1m`, `30s`, `2h30m`), bounded
  by `max_ttl_seconds`; day and week units are rejected so each TTL has one
  spelling. The request stores seconds and the detail page renders the standard
  duration form (`24h0m0s (86400s)`).
- Unknown or malformed values are ignored; the query never influences
  authorization.

## Database

The runtime role has no DDL. Run the migration Job once with the migration DSN:

```bash
DL_APPROVAL_DATABASE_DSN='dl_approval_migrate:...@tcp(...)/delivery_approval?...' \
  go run ./cmd/server -mode=migrate
```

The server refuses to start when the schema is missing. Database/user creation
is described in the ee-ops `apps/gcp/dl-approval/README.md` runbook.

## Run and test

```bash
go test ./...
go build ./...
# TiDB integration tests (disposable database):
DL_APPROVAL_TEST_TIDB_DSN='root@tcp(127.0.0.1:4000)/test?parseTime=true&loc=UTC' \
  go test -race ./...
```

Ent code is generated from `internal/database/schema`:

```bash
go generate ./internal/database/...
```

## Layout

```text
cmd/server/          server + private probe listeners; -mode=migrate runs the
                     one-shot schema migration in the same image
internal/approval/   Expiry sweeper and share-revoker interface
internal/delivery/   dl issuance + sealed URL delivery orchestration
internal/dl/         dl capability API client
internal/lark/       outbound Lark card/urgent/DM client
internal/secure/     AES-256-GCM sealed URL
internal/auth/       Google ID-token validation and identity context
internal/config/     YAML defaults, validation, hot reload
internal/web/        HTML form/list/detail/pending, approval actions, CSRF, CSP, rate limits
internal/database/   Ent schemas and generated client
internal/store/      domain model, Store interface, TiDB implementation
internal/metrics/    aggregate counters on the private listener
internal/server/     HTTP surface wiring (form/API placeholder in Phase 1)
```

## Design notes

- **Why `internal/store` instead of using Ent types in handlers:** Ent is the
  persistence layer; the store is the transaction/invariant boundary. It owns
  the atomic "request + files + created event" transaction, the conditional
  `UPDATE ... WHERE status='pending'`, the append-only event insert, and the
  encrypted URL lifecycle. Keeping generated Ent types out of the HTTP layer
  also lets the form/approval tests use a fake store instead of a database.
  Later phases will put the approval state machine in a service package that depends
  on this interface.
- **Why not Goa:** the approval surface is server-rendered HTML (form, detail,
  approve/reject) plus a handful of JSON endpoints. Goa's design-first
  server/client codegen is a good fit for the machine APIs in `dl/` and
  `tibuild/`, but adds generated transport code and a DSL without a client here.
  If the service later exposes a stable API for other callers, adding a Goa
  service (or a separate API package) is straightforward.
- **Go and Ent versions:** `go.mod` keeps the language minimum at Go 1.25.8
  because Ent v0.14.6 (the latest release, 2026-03-17) has no newer version and
  its code generator is not compatible with Go 1.27 export data. The
  `toolchain go1.27.3` line makes normal builds/tests use Go 1.27.3; only
  `go generate` pins `GOTOOLCHAIN=go1.25.8` for the Ent loader. When Ent ships a
  generator compatible with Go 1.27, the minimum can be raised and the pin
  removed.

## Portal API rollout

The [browser contract](api/openapi.yaml) is served on the existing authenticated
`/dl/grants/api/v1` prefix after the Gateway strips `/dl/grants`. Leave
`server.config.portal_api` unset or false until every replica understands the
new configuration. Old binaries reject unknown keys. Deploy the backend first,
verify the existing HTML form, then opt in under the canonical HTTPS origin
from `public_url`. No migration or new database grants are required.

The Portal checks that the independent approval login matches the workspace
account. Send that email as `X-Approval-Account` on every call after `/me`.
Only the verified ID token grants access. Fetch `/csrf` in memory before writes.
Create requires a fresh random `Idempotency-Key` per submission. An identical
request by the same subject resolves to the existing ID. Different content
returns 409. Revocation requires the observed pending or approved status.
After an uncertain response check the request list before submitting again.

Verify allowed and denied accounts, stale decisions, download issuance and
revocation with synthetic files before enabling navigation. Keep legacy card
links and HTML POSTs available. Roll back the navigation first, remove the
config key and verify the API returns 404, then roll back the binary if needed.
Check failed share revocations in request events and reconcile with the
issuer. Do not replay an approval or expose sealed links in diagnostics.

The existing issuer has no create deduplication key. An ambiguous POST result
fails delivery without replay. If no share ID was received, check the issuer
audit trail. Known grants on revoked or failed requests remain eligible for
idempotent deletion until their expiry or a successful per-file revoke event.
The sweeper retries on startup and on each tick. Detail pages report
`cleanupPending` while confirmation is outstanding. Failure to confirm an
immediate withdrawal returns 503 after recording the decision. Refresh the
detail page before taking any further action.

These issuance and cleanup safeguards also apply to existing HTML traffic
as soon as the binary is deployed. The API flag only gates the new routes.
Before rollout, review the cleanup query cost against production volumes and
check outstanding failed or revoked grants. Existing quota checks are soft
limits for simultaneous distinct submissions across replicas. An identical
idempotency key still resolves to one request at the quota boundary.

### Migrating historical links

Enable `portal_api` only after deploying compatible binaries. The authenticated
`GET /dl/grants/login` lands on the Portal request list so a second tab can
complete independent login without the old HTML form. Once Portal is ready,
set `portal_url` to the exact same HTTPS origin as `public_url` followed by
`/web/delivery`. Keep `public_url` unchanged for the API and old forms.

1. Enable `portal_cards` to point newly created and updated Lark buttons at
   `/web/delivery/requests/{id}`. Check a previously sent button as well.
2. Separately enable `portal_redirect` to redirect historical GET and HEAD
   links, including the old form prefill. These redirects are not cached.
   Current forms can still POST. The API, callback and logout do not move.
3. To restore HTML, turn off redirects first and then the card switch. Keep
   Portal and the API available for already-issued direct Portal links.
   Do not remove legacy POST handling until the observation window ends.

Both switches default to false. Neither flag changes who can approve a request.
