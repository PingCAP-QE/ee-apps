# Build scenarios

`scenario` selects `dev`, `hotfix`, `gsa`, or `refresh`. Its effective default is `dev`.
The API keeps `isHotfix` as a deprecated compatibility input:

| Request | Normalized scene |
| --- | --- |
| Neither input, or only `isHotfix: false` | `dev` |
| Only `isHotfix: true` | `hotfix` |
| Only `scenario` | Explicit enum value |
| Both supplied | Must agree, otherwise reject |

The API field is `isHotfix` (camel case), not `is_hotfix`. The optional scenario
pointer stays unset during HTTP decoding so omitted input can still select
hotfix via the legacy boolean; a transport default of dev would hide that
omission and break compatibility. Normalization applies the default afterward.
Portal submits the scenario in the route. A conflicting request body is rejected.

New records always persist the normalized scene and derived legacy boolean.
Historical rows keep a nullable scene: reads, responses, filters and reruns
normalize from their existing boolean (`true` to hotfix, otherwise dev). This
change adds the enum column but does **not** bulk-backfill historical data or
rewrite rows during reads. Reruns write a new row with the normalized scene and
original SHA. List requests also retain the legacy `hotfix=true` filter.

TiBuild sends `tibuild.scenario` and, for a validated override, `tibuild.builderImage`
in the HMAC-protected CloudEvent body on create and rerun. An absent field selects
the component default. During migration the producer also emits the legacy
`ce-paramBuilderImage` header for old triggers. Deploy the producer first.
Updated consumers must use the verified body alone and ignore that header.

TiBuild
has no scene-to-GAR configuration, registry default, destination column or
registry event field. CI resolves destinations using its own trusted deployment
configuration; reruns retain source/scene while destination selection remains
CI-owned as before. Do not accept request-supplied registry overrides.

GSA create/rerun require a registered private fork and `pull/<positive PR number>`;
reruns retain the PR and recorded SHA. GSA reads require login, are excluded from
the default dev list and are skipped by shared Lark notification routing.

Notification cards display every scenario uniformly in the title and Scenario
field. Image sync shortcuts depend only on a configured valid sync URL, for all
scenarios.

## Build access and reruns

Use `/api/v2/builds/{scenario}` for create and list, `/{id}` for detail and
an empty POST to `/{id}/rerun` for replay. All four scenarios use the same
HTTP middleware. TiBuild checks the stored scenario against the URL before
returning a record or dispatching a rerun. A mismatch returns 404. A person
can only rerun their own build. Authorized automation can rerun any build
in the permitted scenario.

* Gateway traffic reaches the isolated listener on 8081 after authzd enforces
  `tibuild_scenario:<scenario>#access`. TiBuild verifies the forwarded browser
  ID token or Google service account bearer. Only the Gateway can reach this
  listener. Never expose it through the general Service.
* Direct build calls require a Kubernetes TokenReview service account on the
  deployment allowlist, including for reads. These accounts can use all four
  scenarios. Browser credentials, Google ID tokens and fallback identities
  cannot authorize direct build operations.
* Legacy `/api/v2/devbuilds` create, list and detail are machine compatibility
  routes for Dev, GSA and Hotfix. Gateway callers need the independent
  `tibuild_legacy:devbuilds#access` grant. It covers all three legacy
  scenarios regardless of the caller’s grants on the scenario URLs.
  TiRelease uses Hotfix and GSA on the new API. TCMS uses Dev.
  Browser clients must use scenario URLs. The product capabilities endpoint
  remains at `/api/v2/devbuilds/capabilities`. The old rerun URL is retired.

Publish the model from `authzd/models/authorization.fga` before activating the
registry. Coordinate the Gateway and TiBuild cutover using the
[grant migration and rollout guide](https://github.com/PingCAP-QE/ee-ops/blob/refresh-build/docs/gcp-route-csrf.md#refresh-build).

## Refresh Build

Open `/web/tibuild/refresh` to rebuild an eligible branch using the same
publication rules as a GitHub push. A Gateway caller needs an explicit
Refresh grant. The legacy API cannot create or read Refresh builds.

Use `POST /api/v2/builds/refresh` with a branch request such as

```json
{
  "request": {
    "product": "tidb",
    "githubRepo": "pingcap/tidb",
    "gitRef": "branch/release-8.5",
    "edition": "community",
    "platform": "linux/amd64"
  }
}
```

TiBuild resolves HEAD once, saves the SHA, and sends a signed
`net.pingcap.tibuild.devbuild.push` event per architecture. Dev and Hotfix share
this event type. The listener selects the dedicated Refresh triggers only
when the signed body has `tibuild.scenario == "refresh"`. The verified
body contains the push ref and SHA plus `tibuild.scenario`, `product`,
`edition` and `platform` inside the tibuild object. Tekton checks branch
eligibility and selects the official registry, profile and publisher.
Use `linux` or `darwin` to request both architectures. A component build
can also publish related packages, for example TiDB tools.

GET the same collection or its `/{id}` resource for the result. An accepted
event can match zero triggers. After ten minutes without a PipelineRun
for a requested platform, check the branch rules and trigger health.
A failed Dashboard query is retried. Check the registry and scanner for
each architecture when verifying a CVE fix. A single-platform build may
reuse an older image when assembling a multi-architecture tag.

The creator can POST to `/api/v2/builds/refresh/{id}/rerun` after completion.
This creates a new record with the original SHA. **Rerunning an older commit
can move branch tags backwards.** Create a new build to refresh current HEAD.

Deploy the ee-ops gateway and authenticated listener first, then the CI
refresh triggers, then TiBuild and Portal. Verify Ent has extended the
scenario enum before granting access. Revoke the refresh grant to pause
submissions and inspect in-flight runs before rolling back.

## DevBuild results

Use `status.pipelineViewURLs` for the list of run links. For run names, platforms
and individual links, use `status.tektonStatus.pipelines`.

Both lists in `status.buildReport` group artifacts by platform (multi-arch first),
then tag, then repository. Version tags take precedence over Git refs. Within a
family, commit-specific tags precede moving aliases. For example, the order is
`v8.5.6-2-gabcdef0123`, `pull-1-abcdef0`, then `pull-1`.

The binary publisher reports a primary `oci.tag` and may include `oci.tags`.
Each distinct tag produces one entry per file with matching download, checksum
and approval links. A moving ref may point to a later build. Use the version or
commit-specific link to identify a particular build. Previously stored reports
are sorted on read and retain only the tags recorded at build time.

### Cleanup after rollout

Ent leaves retired columns in existing databases. After all API and worker
replicas have upgraded and the rollback window has closed, run the following
once on databases that still contain the legacy Jenkins column. New databases
already omit it.

```sql
ALTER TABLE dev_builds_v2 DROP COLUMN pipeline_build_id;
```

## Unified event types

Dev, Hotfix and GSA use the existing `net.pingcap.tibuild.devbuild` prefix:

- `.push` for branch/commit inputs;
- `.pull_request` for PR inputs (the only allowed GSA input);
- `.create` for tag inputs.

The body remains the simulated GitHub payload plus top-level
`"tibuild":{"scenario":"dev|hotfix|gsa"}`. Event type identifies the source
action; the signed body identifies the scene. Existing scenario/legacy boolean
headers remain compatibility metadata, and CI does not use them to select GAR.

Deploy compatible CI receivers before this sender. Receivers accept the old
hotfix/GSA type aliases during rollout; only old events entirely lacking a
tibuild object infer dev/hotfix from the old type. Present but invalid body
metadata is rejected. The current EventListener already admits the unified
three types and selects the ordinary/GSA PR receivers. Remove its old aliases
only after upgraded senders are deployed and observed healthy. No database,
web, build Pipeline or GAR ownership change is needed for this migration.
