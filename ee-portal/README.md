# EE Portal

A static React workspace at `https://prow.pingcap.net/web`. The home page lists
recent builds. `/web/tibuild`, `/web/tibuild/new` and `/web/tibuild/<id>` use
the TiBuild browser API.
`/web/tibuild/gsa` lists GSA builds. Start a build from an open pull request on an advisory at `/web/gsa`.
The GSA form selects a private fork and an open PR from the same-origin
directory. Gateway routing and authzd govern repository-scoped access.

## Supported links and ownership

Use the same host for these paths. The static server handles GET and HEAD.
A page URL never grants access. Each service owns authorization on its API.

| Feature | Link targets for people and notifications | API or service owner |
| --- | --- | --- |
| Development builds | `/web/tibuild`, `/web/tibuild/new`, `/web/tibuild/<id>` | [TiBuild](../tibuild/README.md) |
| Advisory builds | `/web/gsa`, `/web/tibuild/gsa` | TiBuild and the scoped GSA catalog |
| Delivery | `/web/delivery/new`, `/web/delivery/requests`, `/web/delivery/requests/<id>`, `/web/delivery/pending` | [Delivery Approval](../delivery-approval/README.md) |
| Discovery | `/web/gsa/snapshots`, `/web/gsa/policies` | [GSA Broker](../gsa-broker/README.md) |
| Grants and simulation | `/web/github/policies`, `/web/github/permissions` | [GitHub Token Broker](../github-token-broker/README.md) |

Replace bookmarks for the retired TiBuild console with the links above.
Open My requests or Pending for old approval cards. Never republish a retired
form, use the legacy YAML registry or send a browser to an API proxy.
Keep machine endpoints and the independent Dashboard outside this change.

[Portal maintainers](OWNERS) review dependencies, generated API clients,
static packaging and browser compatibility. Route feature failures to the
corresponding service above. Use the [GitOps handoff](https://github.com/PingCAP-QE/ee-ops/tree/main/apps/gcp/ee-portal)
for access review, traffic investigation and recovery. Keep review assignments
separate from production permissions.

## Local development

Use Node 24 from this directory in an ee-apps checkout. The OpenAPI types
come from `../tibuild/internal/service/gen/http/openapi3.yaml`.

```sh
npm ci
npm run dev
```

Visit `http://127.0.0.1:5183/web/`. The development server sends TiBuild
requests to `http://127.0.0.1:8080` by default. Set `TIBUILD_API_TARGET`
to change the local API target. Production Nginx has no proxy.

## Verification and packaging

```sh
npm test
bash test-rollout.sh
npm run build
npx playwright install chromium
bash test-image.sh
skaffold build --push=false --platform linux/amd64
helm lint ../charts/ee-portal
```

Build the bundle before building the image. The PR job exercises desktop
and mobile clients against the read-only Nginx image with mocked API
responses. The main job publishes `ee-portal:sha-<commit>` for both platforms.
The dedicated workflow is [ee-portal.yaml](../.github/workflows/ee-portal.yaml).

## TiBuild release

Publish [Development builds](https://prow.pingcap.net/web/tibuild) directly
to the PingCAP Workspace. Use `/web/tibuild/<id>` for detail links and
`/web/tibuild/new` to open the create form.

Develop new DevBuild UI features in `src/features/tibuild`. Portal uses the
existing TiBuild browser API. Google Workspace admission at the Gateway
and TiBuild's OpenFGA create permission apply separately.

## Login and account recovery

Portal, TiBuild and Delivery Approval share a Google session on
`prow.pingcap.net`. All three authorize separately.
The account menu lists the affected services. Any member logout, including
`/web/logout`, ends the shared session. Dashboard stays independent.
In shared mode, sign in again on the original approval page. The TiBuild recovery
link opens the read-only TiBuild account endpoint in a new tab. After
Google login, close the account JSON tab and return to the original page.
No legacy HTML or assets are required for recovery.

An offline create fails immediately. A return to the tab
rechecks access before displaying a draft. Immediately before a build
submission, Portal rechecks its own access and the active TiBuild account.
A failed check sends no POST. TiBuild still authorizes every write.

## Deploy and verify

1. Run the checks above. For the production bundle use `delivery_shared=true`,
   `gsa=true`, `github_policy=true` and `hold_gsa_builds=false`. Confirm against
   the last successful deployment before dispatching on main. A push image
   omits opt-in features and cannot replace a production rollout.
2. Supply the registry digest of the **currently serving** Portal image.
   `prepare-rollout.sh` uses Python 3 to verify each shell's entry assets
   and rejects conflicting filenames before publication. The workflow
   produces `rollout-<run-id>-<attempt>-stage` and `-switch` with the same assets.
3. Pin stage in GitOps. Wait for Flux, Helm tests and both replicas.
   Check the previous shell and both asset sets. Only then pin switch in
   a separate change. Compare both replicas with the intended image and
   open deep links in a signed-in browser. Check anonymous redirects and
   account recovery. Exercise writes only with synthetic data in isolation.
4. For a UI regression restore the matching stage tag. Verify the old shell
   and retained chunks before proceeding. Keep API authorization in place.
   For suspected exposure stop the affected feature at its backend and
   involve the service and authorization maintainers immediately.

### Delivery Approval releases

Push builds leave `VITE_DELIVERY` unset. Run `VITE_DELIVERY=true npm run build` and
`VITE_DELIVERY=true bash test-image.sh` to exercise the preview against simulated approvals.
Refresh the checked-in browser types with `npm run api:delivery` when the sibling service
contract is present. CI checks for drift and exercises both UI builds on pull requests.

The browser calls `/dl/grants/api/v1` on the same origin. The grants service
verifies the user's identity and permissions on every request. The gateway
controls session membership. A UI flag cannot join a session group.

Dispatch the EE Portal workflow on main with the live digest. For deployments
after the shared gateway rollout, select `delivery_shared` on every release.
This enables Delivery and a single sign-out for Portal, TiBuild and Delivery
Approval. If both options are selected, shared mode takes precedence.
Select only `delivery` to restore independent account checks before withdrawing
Approval from the group. Leave both off to omit Delivery. Push builds keep
Delivery off. The workflow tests the selected configuration and publishes
compatible stage and switch images.

Use `/web/delivery/new` for single-file drafts. A build ID reloads visible
artifacts and grants no access. If a submission is uncertain, check My requests
before creating another one. Historical links to service pages are retired.

### Delivery sign-in

The independent preview uses `/dl/grants/login` to open an authenticated
tab and returns to the Portal request list. Restoring the original tab checks
both accounts again without submitting anything. Only turn on
`VITE_DELIVERY_SHARED=true` together with `VITE_DELIVERY=true` after verifying
that the gateway places both applications in the same login group. Revert
to the independent build before separating those sessions.

Shared mode reads the approval profile on Delivery pages. A Portal card can
be reviewed during a TiBuild outage. Only the optional build picker requires
TiBuild data. Keep Portal details available once new card links are issued.
The new request page accepts repository, tag, file, files and note as a draft.
Check every target before submitting. Neither the query nor the request ID
grants permission.

### Delivery URLs

- `/web/delivery/new` is the shared entry point for new delivery requests.
  Links without `artifact` open the file form, including existing TiBuild
  links with `repository`, `tag` and `file`, and the `buildId` file picker.
  `artifact=file` also selects the file form. Reserve `artifact=image` for a
  future container image form on the same path. Publish image links once that
  form is available. Unavailable or repeated artifact types show a message.
- `/web/delivery/requests/{id}` is the permanent address for a submitted
  request. Portal links and cards using this path keep working as artifact types
  are added. When adding a type, render its details using the artifact type
  returned by the request API. Treat responses without a type as file requests.

### GSA read-only pilot

The TiBuild fork catalog has a separate rollout. Set `hold_gsa_builds=true`
(locally `VITE_HOLD_GSA_BUILDS=true`) to withhold its navigation and build
forms until its API is ready. This does not change broker permissions.

Enable the `gsa` input (locally `VITE_GSA=true`) only after the dedicated
management API and gateway session are verified. Keep `delivery_shared` on
in production. No pilot identifiers or private repository settings enter
this build. The snapshot entry appears only when the management account check passes.

`/web/gsa/snapshots` lists the trial reader's visible scope while GSA builds are enabled.
The snapshot list is at `/web/gsa` when builds are held. `/web/gsa/policies` shows lease
settings and `/web/gsa/<opaque-id>` shows observed progress. These pages
perform only same-origin GETs to `/gsa-broker/api/v1`. The snapshot cannot
authorize credential issuance. Disable the API route to revoke access.
Run `npm run api:gsa` after updating the broker contract.

### GitHub policy diagnostics

Enable the workflow input `github_policy` (locally `VITE_GITHUB_POLICY=true`)
only with the backend HTTPRoute, shared session and authzd enforcement in place.
Preserve the independently selected Delivery, GSA and TiBuild inputs. Use
`/web/github/policies` for GCP grants and `/web/github/permissions` to simulate
a request. The read grant controls the entire loaded GCP snapshot. The POST
also requires the simulation capability. The browser does no authorization.

Caller and repository filters stay in memory. The UI lists potential matches,
including primary repository patterns. Only the server evaluates the complete
request against a single policy entry. No token, GitHub installation or GSA
credential lookup is part of a simulation. Reports compare each observed
replica with its locally projected target. Tencent Cloud is not connected.
Disable the UI first when withdrawing the API. Revoke grants at authzd/OpenFGA
to stop access independently of browser assets.

### Local policy previews

Authorized readers can open **Preview change** on GitHub grants, configured
GSA discovery policies and discovery advisory details. Use **Discard preview**
to clear the editor. Navigating away from the editor also drops its state.
The preview compares one proposed edit with the displayed snapshot. It never
invokes the simulation, token issuance, build, delivery or approval APIs.

GitHub comparisons use the GCP snapshot. The shared source affects GCP and
Tencent Cloud, but the latter is unobserved. Exact names and permission levels
are checked locally. Repository eligibility, overlapping grants and propagation
are not certified. GSA revision previews keep the cutoff unchanged.
An existing lease longer than one day may be retained. Changed durations
are capped at one day. The renewal window must stay shorter than the lease. Resuming
requires a new generation and proof of cleanup. An actual change would need
fresh source validation and independent approval. No change history or write
route is connected. See [the isolated rehearsal](../policy-changes/README.md).
