# Build scenarios

`scenario` selects `dev`, `hotfix`, or `gsa`. Its effective default is `dev`.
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
The web form continues omitting scenario and uses this server-side dev default.

New records always persist the normalized scene and derived legacy boolean.
Historical rows keep a nullable scene: reads, responses, filters and reruns
normalize from their existing boolean (`true` to hotfix, otherwise dev). This
change adds the enum column but does **not** bulk-backfill historical data or
rewrite rows during reads. Reruns write a new row with the normalized scene and
original SHA. List requests also retain the legacy `hotfix=true` filter.

Tibuild sends only `tibuild.scenario` in the HMAC-protected CloudEvent body. It
has no scene-to-GAR configuration, registry default, destination column or
registry event field. CI resolves destinations using its own trusted deployment
configuration; reruns retain source/scene while destination selection remains
CI-owned as before. Do not accept request-supplied registry overrides.

GSA create/rerun remain rejected until the registered private-source adapter is
connected. GSA reads require login, are excluded from the default dev list and
are skipped by shared Lark notification routing. This enum migration does not
move registry policy into tibuild.

Notification cards display every scenario uniformly in the title and Scenario
field. Image sync shortcuts depend only on a configured valid sync URL, for all
scenarios.
