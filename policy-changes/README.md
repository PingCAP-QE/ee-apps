# Broker change rehearsal

This Go library is for isolated tests. Run `go test -race ./...` from this
directory with both sibling modules checked out. Nothing registers its HTTP
handler, opens a listener, deploys a job or writes to a cloud API. Tests use
fictional actors, an ephemeral private directory and in-memory sources.
The production Portal previews are local illustrations only.

## Private contract under test

Use either `/github-broker/api/v1` or `/gsa-broker/api/v1` as the prefix.
An injected authorizer checks each domain and operation separately. A future
deployment must enforce these on the broker HTTPRoutes via authzd and verify
the trusted session subject, verified workspace email and role at the boundary.
Do not accept identity from a form or an untrusted forwarding header.

| Method and path | Permission | Result |
| --- | --- | --- |
| POST /changes | propose | 202 with immutable change ID and digest. Use Idempotency-Key (16–96 URL-safe letters, digits, underscore or dash). |
| GET /changes/{id} | read | Protected proposal, review, publication and latest observation |
| POST /changes/{id}/review | review | Another person submits the exact digest and decision approve or reject |
| GET /events?change={id} | audit | Latest 100 transitions in this domain, optionally filtered by ID |

POST requires the Portal origin and application/json with a single object
up to 32 KiB. Supply baseVersion, reason (never credentials) and one edit.
The source version comes from the trusted private source, never from a
loaded-policy fingerprint. No arbitrary document, source locator, recipient
or publisher is accepted. For example, the two changes in TestReview are

```json
{"baseVersion":"C","reason":"test scoped grant","github":{"action":"add","caller":"ci/runner","grant":{"owner":"example","repositories":["docs"],"maxPermissions":{"contents":"read"}}}}
```

```json
{"baseVersion":"NEW_VERSION","reason":"restore original scope","github":{"action":"revoke","caller":"ci/runner","rule":1,"entry":2}}
```

Each needs a separate review. Replace uses the same 1-based coordinates
and a complete new grant. New grants require a trusted positive inventory
of ordinary repositories. GSA edits use the existing discovery upstream,
pause or resume plus advisory, or revise plus a new revision, leaseSeconds
(keep the current duration or choose up to 86400 seconds), renewBefore and
optional notAfter. The renewal window must be positive and shorter than the
lease. Once shortened, a previous long duration has no exemption. Omission
of notAfter retains the cutoff.
Resume needs fresh durable pause and cleanup evidence and advances generation.
Fixed registrations, build and delivery actions are out of scope.

## Test evidence and limitations

- TestManagement checks operation separation, input ambiguity, denial, audit,
  independent review, publication and partial then complete rollout.
- TestReview races workers, invalidates a stale decision on source drift and
  restores the original access as a newly reviewed version. TestGSARecovery
  reopens the journal before each release.
- TestTamperOrUncertain stops a changed payload or uncertain write. Never retry
  blindly. Freeze the resource, reconcile against private source history and
  the durable change ID, then recover under separate operator review.

The publisher rechecks the plan within an hour of review and requires a
serialized conditional writer covering **all** writers. A successful write
only means published. The observer needs fresh version and digest reports
for all independently expected instances (GCP for GSA, both GCP and Tencent
for shared GitHub policy). The rehearsal uses synthetic serialized-source digests. Live reports hash
normalized policy and delegation settings and require a separate mapping.
A trusted collector assigns increasing batch sequences before transport.
Reports expire after one minute. Projection delays
and existing credentials need their own revocation and emergency response.

The local bbolt journal is single-process. Its audit events are append-only
through this library, not tamper-proof against the storage operator. Before
any real writes, provision isolated identities and private durable storage,
an independently protected audit sink, authenticated inventory and reports,
review-role revalidation, a fenced publisher and an emergency stop and
revocation procedure. Never use this repo, public PRs or CI logs for real
proposals. There is no publish endpoint or approval via code review.
