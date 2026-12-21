# EE Portal

A static React workspace at `https://prow.pingcap.net/web`. The home page lists
recent builds. `/web/tibuild`, `/web/tibuild/new` and `/web/tibuild/<id>` use
the TiBuild browser API.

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

Portal and TiBuild share a Google session on `prow.pingcap.net` while
retaining separate authorization checks. One action at `/web/logout` ends both
sessions on this host. It leaves independent sessions such as Delivery
Approval and Dashboard alone. Before withdrawing sharing, restore the
previous dual-action bundle and verify both logout endpoints. The recovery
link opens the read-only TiBuild account endpoint in a new tab. After
Google login, close the account JSON tab and return to the original page.
No legacy HTML or assets are required for recovery.

The account menu identifies the active TiBuild account. An offline create fails immediately. A return to the tab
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

### Delivery Approval preview

Keep `VITE_DELIVERY` unset for normal releases. Run `VITE_DELIVERY=true npm run build` and
`VITE_DELIVERY=true bash test-image.sh` to exercise the preview against simulated approvals.
Refresh the checked-in browser types with `npm run api:delivery` when the sibling service
contract is present. CI checks for drift and exercises both UI builds on pull requests.

Only enable navigation in a separate release after backend review, rollout of the opt-in API
and role checks. The browser calls `/dl/grants/api/v1` on the same origin. The grants service
keeps independent sign-in and permissions. Its account must match the workspace.
For the independent rollout, select `delivery` when dispatching the EE Portal
workflow on main with the live digest. This tests and publishes the same
configuration for the stage and switch rollout. Leave the switch unchecked
to build without Delivery. Push builds keep Delivery off. Until the release
default changes, select the option again on every rollout that must retain
Delivery. This option never enables shared login.

Existing `/dl/grants` forms and single-file links remain available. A build ID selects a
source for reloading visible artifacts. It grants no access. If a submission is uncertain,
check My requests before creating another one. Roll back navigation before removing the
server flag. Preserve pending requests, approvals and issuance history.

### Delivery link migration

The independent preview needs the compatibility release of delivery-approval
with `portal_api` enabled. `/dl/grants/login` opens a separate authenticated
tab and returns to the Portal request list. Restoring the original tab checks
both accounts again without submitting anything. Only turn on
`VITE_DELIVERY_SHARED=true` together with `VITE_DELIVERY=true` after verifying
that the gateway places both applications in the same login group. Revert
to the independent build before separating those sessions.

Shared mode reads the approval profile on Delivery pages. A legacy card can
be reviewed during a TiBuild outage. Only the optional build picker requires
TiBuild data. Keep Portal details available once new card links are issued.
The old root query accepts repository, tag, file, files and note as a draft.
Check every target before submitting. Neither the query nor the request ID
grants permission.
