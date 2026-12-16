# Broker repository scope implementation plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan in the current session.

**Goal:** Make issued credentials respect backend repository authorization by default.

**Architecture:** Normalize the requested repository set before authorization, cache lookup and App issuance. Default to the target singleton; additional repositories require literal authorization in the same grant. Reject source credentials whose repository scope cannot be guaranteed.

**Tech Stack:** Go, Goa v3, GitHub App installation tokens, YAML policy.

**Spec:** The user requested a backend security fix, chose to reject absent/empty repository lists and unscoped GSA PATs, and requested repository patterns such as `tidb-gsa-*` while retaining the existing `"*"` wildcard.

## Design and constraints

- No opt-in restriction flag: safe token scope is the default.
- Missing, null or empty `allow.repositories` is a configuration error.
- Repository names and case-insensitive glob patterns match targets; `"*"` matches any target. Patterns only authorize the current target; additional repositories must be named literally in the grant and explicitly requested.
- Any one grant must cover the full repository set and permissions; grants remain additive, without combining permissions or imposing restrictions on other grants.
- Deny raw GSA PAT issuance with HTTP 403; App issuance failures are terminal 403 responses to prevent existing clients from substituting static PATs.
- Preserve request/response schema compatibility; update generated descriptions when the Goa design changes.
- Existing issued/client-cached tokens are not revoked. Invalid reloads retain the last valid policy. Do not change live policies or deploy.

## Approaches

The earlier PR used an optional restriction flag; the user instead chose to repair backend behavior by default. Requiring clients to narrow credentials cannot enforce a server authorization boundary. Enumerating all repositories matching a pattern would unnecessarily widen tokens, so patterns authorize one requested target at a time.

## Review focus

- Default and empty requests cannot receive installation-wide tokens or reuse their cache entries.
- Wildcards cannot authorize explicitly requested extra repositories; finite grants can.
- Policy changes take effect before cache lookup, including repository removals.
- GSA configuration and App failures cannot return an unscoped credential or trigger HTTP-client PAT fallback.
- Empty-list policies, broad-token consumers and GSA delegation require documented migration.

## Tasks

- [x] Add failing policy, configuration-loading, service and GitHub-wire regressions for the agreed scope.
- [x] Enforce default single-repository App issuance and safe cache keys; keep explicit authorized multi-repository requests.
- [x] Validate repository policies and implement target-only glob authorization, with additive-grant regression coverage.
- [x] Deny unscoped GSA issuance and terminalize App issuance errors; update service/HTTP regression expectations.
- [x] Update examples, API descriptions and migration documentation; regenerate Goa.
- [x] Run broker/client race tests, vet, builds, Helm render tests, and review the final diff.
- [x] Fix the independent review's truncated-denial client boundary: reproduce static PAT fallback after partial 401/403 bodies, preserve the terminal denial, rerun client race tests/vet/build.

## Validation

Run commands from `github-token-broker/`: `go test -race -count=1 ./...`, `go vet ./...`, `go build ./...`, and `go test -count=1 ../charts/github-token-broker/tests/render_test.go`. From its `client/`: `go test -race -count=1 ./...` and `go vet ./...`. Use local fakes only; no live token issuance.

All listed checks passed, as did client build, the final authz race suite after adding overlapping-grant tests, Gitleaks on the working diff, and `git diff --check`. OpenAPI v2/v3 JSON schemas were compared against HEAD after stripping descriptions: wire schemas are unchanged.

## Review decisions

- Independent read-only review found no backend regression. The pre-existing truncated-denial client bypass was treated as a required security fix, reproduced RED and verified GREEN in the complete client race suite.
- Organization-level permissions remain governed by explicit owner/max-permissions grants; GitHub cannot make them repository-scoped. This change constrains repository access, not unrelated owner permissions.
- Previously issued/client-cached tokens and network failures without an authorization response remain outside this backend fix; migration documentation requires clearing old caches and revoking or expiring old credentials. This limits immediate rollout enforcement until all consumers and brokers are upgraded.
- GSA refusal and terminal App errors are intentional user choices. No deferred review findings remain. Verification used local fakes without live deployment or credential changes.
