# EE Portal

A static React workspace at `https://prow.pingcap.net/web`. The home page lists
recent builds. `/web/tibuild`, `/web/tibuild/new` and `/web/tibuild/<id>` use
the TiBuild browser API.
`/web/tibuild/gsa` lists GSA builds. Start a build from an open pull request on an advisory at `/web/gsa`.
The GSA form selects a private fork and an open PR from the same-origin
directory. Gateway routing and authzd govern repository-scoped access.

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

Portal and TiBuild share a Google session on `prow.pingcap.net`. Delivery
Approval joins after the gateway rollout. All three authorize separately.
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

1. Dispatch the EE Portal workflow on main with the current deployed GHCR
   image digest. It publishes `rollout-<run-id>-<attempt>-stage` and
   `rollout-<run-id>-<attempt>-switch` with both sets of hashed assets.
   Pin stage in GitOps and wait for all replicas and the Helm test, then
   pin switch. Keep the clean build for the next release.
2. Release the Workspace policy in ee-ops with the exact verified Google
   `hd=pingcap.com` claim and no individual overrides. Check that Flux
   reconciled the revision and the Gateway route and policy are accepted.
3. Open the Portal URL directly as an eligible Workspace user outside the
   original pilot. Verify account, list, detail and artifacts. Check an
   anonymous login redirect, an excluded account denial, and TiBuild's
   existing create grant with an authorized test build. The browser suite
   uses mocked APIs and cannot verify live audience membership.

If the UI regresses, restore the matching stage image to retain both sets
of assets. If access regresses, revert the Workspace policy and its matching
guard.

### Delivery Approval releases

Keep `VITE_DELIVERY` unset for normal releases. Run `VITE_DELIVERY=true npm run build` and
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
  request. Existing links and approval cards keep working as artifact types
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
