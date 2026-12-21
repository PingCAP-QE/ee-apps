# Legacy TiBuild browser entry

Develop new DevBuild UI features in [EE Portal](../../ee-portal/README.md).
Maintain this entry for compatibility, rollback and critical fixes during the pilot.

Keep `VITE_EE_PORTAL_REDIRECT` unset during Workspace expansion.
The regular bundle continues to serve `/tibuild/web`. After the Portal is
available to the full TiBuild audience, building with
`VITE_EE_PORTAL_REDIRECT=true` enables a client-side replacement for
`https://prow.pingcap.net/tibuild/web`. The destination is fixed to the
same host under `/web/tibuild`. Build IDs and supported list filters survive.
The other hostname and API routes are unaffected. To undo, deploy the previous
bundle or rebuild with the flag unset. No permanent HTTP redirect is cached.

When enabled the client probes the mapped page with a same-origin HEAD.
Only HTTP 200 with `X-EE-Portal: tibuild-v1` permits replacement. Login
redirects, access denial, missing headers and network errors retain this UI.
Use `/tibuild/web?legacy=1&build=42` to bypass the probe for a single visit.
See the [cutover runbook](../../ee-portal/tibuild-cutover.md) before enabling.
