# EE Portal

A static React workspace at `https://prow.pingcap.net/web`. The home page lists
recent builds. `/web/tibuild`, `/web/tibuild/new` and `/web/tibuild/<id>` use
the existing TiBuild browser API. The old `/tibuild/web` stays available.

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

## TiBuild UI ownership during the pilot

Develop new DevBuild UI features in `src/features/tibuild`. Keep
[`tibuild/web`](../tibuild/web/README.md) available for existing users and
independent sign-in. Limit changes there to compatibility and critical fixes.
Leave the legacy redirect disabled until the Portal audience covers those users.

| Area | Portal behavior and coverage |
| --- | --- |
| List and detail | `e2e/tibuild.spec.ts` covers scope, creator, filters, sorting, pagination, success rate, desktop columns, pipeline and artifact links. A denied refresh hides cached results. |
| Create | `/web/tibuild/new` preserves list filters. The same suite covers product and edition dependencies, validation, denied reads and writes, and uncertain submissions. |
| Permissions | The browser uses the same TiBuild account, capabilities, list, detail and create endpoints. Portal access alone grants no API rights. Neither UI exposes rerun. |
| Sessions | `e2e/session.spec.ts` covers separate login, sign-out, expiry and account changes. After expiry, reconnect and check the build list before manually resubmitting. |
| Legacy links | The old app owns `?build=<id>` and its opt-in redirect tests. Portal uses `/web/tibuild/<id>`. Invalid nonnumeric paths return 404 at Nginx. |

The browser tests mock API responses. They do not establish the live Gateway
allowlist or replace pilot checks with real accounts.

## Rollout

The gateway owns Google sign-in and pilot access. The static server only
serves the listed paths and hashed assets. It has no business credentials,
API access or server-side session. Each API independently authorizes the
browser session. Never grant Portal Pods direct access to TiBuild.

Keep the existing API and legacy page during the pilot. Test guest, denied
and allowed sessions on the gateway before switching links. No automatic
write replay is allowed after login. Roll back by withdrawing the Portal
route or pinning a previous compatible image. Before a subsequent release,
stage both asset sets ahead of the HTML switch and keep the old assets for
active tabs. Missing chunks prompt a manual reload.

## Independent login and rollout

The gateway currently scopes login to each policy. Keep both sign-out
links through the transition. When the gateway shares a session, either
link signs the browser out of both applications on this host. If TiBuild needs login, open its
existing browser entry from the prompt and return to the Portal tab.
The account menu identifies the TiBuild account and provides separate
sign-out actions. An offline create fails immediately. A return to the tab
rechecks access before displaying a draft. Immediately before a build
submission, Portal rechecks its own access and the active TiBuild account.
A failed check sends no POST. TiBuild still authorizes every write.

For a routed installation, dispatch the EE Portal workflow on main with
the current image digest (including the sha256 prefix). After the tests
pass, the workflow publishes two tags, `rollout-<run-id>-<attempt>-stage`
and `rollout-<run-id>-<attempt>-switch`. Each includes both sets of hashed
assets. Confirm the deployed digest has not changed before pinning stage
in GitOps. Wait for all replicas and the Helm test before pinning switch.
Keep the clean build corresponding to the active HTML for the next cycle.

For a local rehearsal, run `bash prepare-rollout.sh OLD_DIST NEW_DIST OUTPUT`
on two clean Vite builds. Build two images using `OUTPUT/stage` and
`OUTPUT/switch` respectively as the Docker context's `dist` directory.
Deploy stage to all replicas first. It keeps the old HTML and adds the new
assets. Then deploy switch, which changes only HTML. Roll back to stage
if needed. The single-build image is suitable for an unrouted installation.
