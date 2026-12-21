# TiBuild browser cutover

## Release decision

Keep the redirect disabled through the Workspace expansion. On 2026-12-21 the GCP Gateway accepted
both routes and OIDC policies. Both use Google and the host-only
`ee-apps-v1` cookie suffix. The initial pilot required both the `pingcap.com` hosted
domain and a single email. The target policy accepts all verified Google
Workspace identities with `hd=pingcap.com` and no email exceptions. TiBuild serves two hosts. Its
registered browser reads use authzd observe mode and its exact create POST
enforces `capability:tibuild.devbuild.create`. A shared login does not grant
a shared audience. Keep the machine and privileged routes unchanged.

The pilot cannot establish that all readers belong to the Workspace.
In a 24-hour authzd sample on 2026-12-21, two browser principals
had relationship denials on observed reads. Three other read checks
reported OpenFGA errors from 06:41:53 to 06:42:04 UTC, within the MySQL
pod startup window (06:41:43 to 06:42:21 UTC). This timing does not
establish causality. The audit sample is not a full user inventory.
Do not infer read eligibility from write grants or turn on read
enforcement as part of the UI change. Verify reader coverage before enabling the redirect.
Do not grant exceptions based on the email suffix.
Keep `prow.tidb.net/tibuild/web` independent until that host has its own
approved migration. Never forward its query or credentials across hosts.

## Recheck before each wave

From a current ee-ops checkout with the GCP Prow context selected, record
the Git revision, image pins and running digests in the change record.
Check that Flux has reconciled the intended revision. Avoid printing
OAuth secrets, cookies, redirect state or raw identity logs.

```sh
python3 scripts/check_gcp_oidc_sessions.py
kubectl -n apps get httproute/ee-portal securitypolicy/ee-portal-oidc -o yaml
kubectl -n tibuild get httproute/v2-tibuild-v2 securitypolicy/tibuild-v2-oidc -o yaml
kubectl -n apps get externalsecret ee-portal-oidc
kubectl -n tibuild get externalsecret tibuild-v2-oidc
kubectl -n ee-portal get helmrelease ee-portal
kubectl -n ee-authz get deploy authzd -o jsonpath='{.spec.template.spec.volumes[*].configMap.name}'
for ns in ee-portal tibuild; do
  kubectl -n "$ns" get deploy -o custom-columns='NAME:.metadata.name,READY:.status.readyReplicas,IMAGE:.spec.template.spec.containers[*].image'
  kubectl -n "$ns" get pods -o custom-columns='NAME:.metadata.name,DIGEST:.status.containerStatuses[*].imageID'
done
```

Require current Accepted and ResolvedRefs route conditions, accepted
policies, Ready external secrets, successful Helm test and all replicas
ready. Compare the mounted authzd registry with the reviewed browser rules.
Investigate OpenFGA errors separately from missing relationships. Verify
the Portal GET and HEAD use identical authorization. Test with approved
accounts in isolated browser profiles before each expansion.

| Case | Required result |
| --- | --- |
| Guest | Both applications challenge through Google with their own callback paths. No automatic POST. |
| Excluded user | Portal refuses access. The opt-in legacy entry remains usable for a permitted TiBuild reader. |
| Reader without create | List, filtered detail, artifacts and refresh work. A controlled denied create returns 403 and never creates a build. |
| Creator | Verify the displayed account matches TiBuild. Use an authorized test build for exactly one POST and verify its owner. |
| Session expiry or account change | No old draft under a new account, no replay. Verify both logout paths in disposable sessions. Independent sign-in uses GET /tibuild/api/v2/me. |
| Existing links | Check both hosts, valid and invalid IDs, filters, bookmarks and notification links. A failed probe retains the old page. |

## Local rehearsal

Use Node 24 and the installed Playwright Chromium. From ee-portal with
dependencies installed in both modules, set PREVIOUS_DIST to a clean
previous Portal build. All browser traffic in the rehearsal is intercepted.
The image suite independently checks Nginx response headers.

```sh
set -eu
work=$(mktemp -d)
npm test
npm run build
bash test-image.sh
bash prepare-rollout.sh "${PREVIOUS_DIST:?}" dist "$work/rollout"
(cd ../tibuild/web && npm test && VITE_EE_PORTAL_REDIRECT=true npm run build -- --outDir "$work/enabled" && VITE_EE_PORTAL_REDIRECT=false npm run build)
node rehearse-cutover.mjs ../tibuild/web/dist "$work/enabled" "$work/rollout"
```

## Production sequence

1. Keep the TiBuild flag off. Follow [Portal packaging](README.md#shared-login-and-independent-recovery)
   with the current GHCR digest. In ee-ops pin the stage image in
   `apps/gcp/ee-portal/release.yaml`, wait for all replicas and Helm tests,
   then pin switch. Verify active tabs still load chunks. Check the account
   recovery flow with the legacy page unavailable in the test browser.
2. Expand only through reviewed changes to `apps/gcp/ee-portal/security-policy.yaml`
   and its policy tests. Keep default deny, Google token validation, CSRF,
   Workspace checks and API authorization. Recheck the matrix after each
   wave. Hold if a legitimate reader lacks access or a write grant changes.
3. After coverage is confirmed, release a TiBuild server build with
   `VITE_EE_PORTAL_REDIRECT=true` supplied to the web build in the Skaffold
   hook. This is a build-time flag. Keep a compatible flag-off image from
   the same backend revision. Pin the server in `apps/gcp/tibuild/v2/release.yaml`
   independently of the worker. Keep the old page, assets and API routes.
4. Verify an authenticated HEAD to the mapped destination returns 200 and
   `X-EE-Portal: tibuild-v1` before URL replacement. Monitor login loops,
   401/403/5xx, authzd failures, missing assets, build ownership and duplicate
   requests against the pre-change baseline. Switch published links only
   after the matrix passes. Retire the legacy bundle in a separate change.

## Rollback

Stop on an access regression, redirect loop, stale identity, unexpected
write, missing assets or sustained errors. Use `/tibuild/web?legacy=1` for
immediate per-visit recovery. Restore the flag-off server image first and
verify that both hosts serve the old page without a Portal request. Restore
published links. Roll Portal back to the matching stage image to retain both
asset sets. Revert any audience change to its recorded policy and recheck
guest, denied and allowed access. For unintended exposure withdraw the
Portal route immediately. Recheck existing tabs and never replay a POST.
If shared login itself must be withdrawn, use the ee-ops withdrawn stage
with two fresh suffixes. Reusing old names can revive existing sessions.
