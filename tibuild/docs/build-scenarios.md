# Build scenarios

`scenario` selects the build scene: `dev`, `hotfix`, or `gsa`. The API keeps
`isHotfix` as a deprecated compatibility input. If `scenario` is absent, true
maps to `hotfix` and false/omitted maps to `dev`; conflicting inputs are rejected.
List requests use `scenario` with the same legacy `hotfix=true` fallback.
Responses always return the normalized scenario, including historical rows.

The server resolves destinations from its configuration, never from a build
request. For example:

```yaml
devbuild:
  scenario_registries:
    dev: us-docker.pkg.dev/pingcap-testing-account/dev
    hotfix: us-docker.pkg.dev/pingcap-testing-account/hotfix
    gsa: us-docker.pkg.dev/pingcap-testing-account/security
```

When the map is absent, existing dev/hotfix destinations remain compatible.
An explicit map is authoritative: omitted scenes are disabled and GSA never
falls back to a public destination. Entries must be distinct GAR repository
bases; image paths, tags, schemes, and unknown scenes are rejected at reload.
New records store the resolved destination and normalized scene. Reruns retain
both, together with the original commit SHA, even after configuration changes.
Historical records resolve their destination from the current mapping when
rerun for the first time.

CloudEvent JSON contains `tibuild.scenario` and `tibuild.registry`, covered by
the existing request-body HMAC. The CI receiver validates the scene against
the event type and consumes this signed destination. No registry header or
request-supplied destination is accepted. Deploy the compatible CI receiver
before this sender; old receivers ignore the configured destination. The new
receiver continues to accept old senders with existing dev/hotfix defaults.

This migration prepares the enum and policy boundary. GSA create and rerun
remain rejected until the registered private-source adapter is connected;
configuring its GAR alone does not activate private builds. GSA reads require
login and GSA records are excluded from the default dev list. The shared Lark
notifier skips GSA records. A later adapter must preserve these restrictions
and connect authorized source resolution, fixed-SHA checkout, and build-only
artifact handling before enabling the scene.
