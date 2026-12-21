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
The experimental Portal CI and compiler stay separate during migration.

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
