# MacAgent operations runbook

This runbook covers the cluster scheduler, `MacAgent` inventory and worker
maintenance. It assumes the chart is deployed with `controller.macAgent=true`,
`controller.scheduler=true`, and `worker.create=true`.

## Verify the fleet

```bash
kubectl get macagents
kubectl describe macagent <name>
kubectl get macbuilds -n ee-cd
```

A healthy worker is `Phase=Online` with `Ready=True` and a recent
`LastHeartbeatTime`. `kubectl describe` shows OS version/build, architecture,
CPU model/cores, memory, disk, load averages, conditions and assigned builds.

## Why a build is Pending

`kubectl describe macbuild <name> -n ee-cd` shows `Status.PhaseMessage`, for
example:

- `no MacAgents registered` — no worker has registered.
- `no schedulable MacAgent (...)` — check `Phase`, `Ready`, `spec.unschedulable`,
  `spec.drain`, capacity, `workerSelector`, and disk pressure.
- `agent <name> did not start the build ... reassigning` — the assignment lease
  expired; the build returns to `Pending` and is retried up to
  `--max-assignment-attempts`.

## Build logs

### Rollout

1. Provision a separate Ed25519 key pair for each worker and reader. Protect
   the PKCS#8 PEM private key outside the build workspace, isolated from build
   subprocesses. Never put private keys in the log policy or in Git. Use distinct
   keys in different clusters. Keep clocks synchronized.
2. Create an operator-owned ConfigMap in the release namespace. Its
   `grants.json` entry contains a JSON array as shown below. Use standard
   base64 of each raw 32-byte Ed25519 public key. Grant a key one role in
   one namespace. Use the exact MacAgent name for a writer or a list of
   MacBuild metadata UIDs for a reader. Obtain the latter with
   `kubectl get macbuild <name> -n ee-cd -o jsonpath='{.metadata.uid}'`.
   Restrict ConfigMap writes to policy administrators.
3. Drain active builds. Install the updated clients. Pass the worker installer
   `--log-key-file /absolute/path/to/key.pem` and configure readers with
   `MACBUILD_LOG_KEY_FILE`. An in-cluster agent uses `agent.logKeySecret`
   with a `key.pem` entry. Keep worker keys outside namespaces where other
   workers can read Secrets.
4. Deploy the matching image and chart together with `logServer.enabled=true`
   and `logServer.trustConfigMap` set to the ConfigMap name. Use one replica.
   The worker needs create/update on the named Service proxy. Readers need
   get on that proxy. Confirm the proxy preserves `X-MacBuild-Log-Proof`
   and `X-Chunk-SHA256`. Exclude these headers from access logs.
5. Verify a test build can upload and finalize. Verify an authorized reader
   can tail and follow it. Confirm unsigned calls, other readers and stale
   assignments are denied. If verification fails, retain local logs and
   disable remote logging until the policy and clients are corrected.

```json
[
  {"publicKey":"<worker public key>","namespace":"ee-cd","agent":"<MacAgent name>"},
  {"publicKey":"<reader public key>","namespace":"ee-cd","readUIDs":["<MacBuild UID>"]}
]
```

### Permissions and troubleshooting

The API proxy handles Kubernetes authentication. Each log request also carries
a signed proof valid for at most one minute, bound to its method, log path,
query and chunk digest. The operator verifies the worker key against the active
assignment, build UID and attempt using an uncached API read. Protect scheduler
assignment fields from unauthorized changes. A principal able to rewrite
MacBuild status can affect the assignment check. The per-process replay cache
resets on restart. Keep network isolation and protect the in-cluster HTTP hop.
Request signing does not encrypt log content.

The server re-reads the policy on each request. To rotate keys, add the new
grant, switch the client and remove the old grant. Allow time for ConfigMap
projection. Existing follow streams last until closed or timed out. A missing
or invalid policy denies access. A missing worker key leaves logs local.
UID-scoped storage prevents a recreated build from inheriting old logs.
Pre-upgrade name-based logs remain on the PVC subject to retention and are
unavailable through the new endpoint. A deleted MacBuild cannot authorize reads.

```bash
kubectl macbuild logs <build> -n ee-cd
kubectl macbuild logs <build> -n ee-cd -f --tail 200
```

- A 401 indicates a missing, invalid, expired or replayed proof. Verify the
  mounted policy, key, clock and proxy header handling.
- A 403 calls for checking Service proxy RBAC, the grant, current MacBuild and
  assignment. Port forwarding still requires a valid proof.
- A 404 can indicate that no log chunk has arrived for this UID.
- Size the PVC for `logServer.maxStoreBytes` and keep credentials out of logs.
  Redaction is best effort.

The agent retries finalization three times (`--log-finalize-timeout`, default
10s per attempt) and keeps the local copy if the service stays unavailable.

## Offline and reconnect

- 60s without a heartbeat marks the agent `Offline` (`Ready=False`,
  reason `HeartbeatLost`).
- Builds in `Preparing`/`Building`/`Publishing` keep a grace period
  (`spec.offlineGracePeriod`, default 10m). The phase message shows the failure
  deadline.
- If the agent returns within the grace period, the build continues.
- After the grace period the build becomes `Failed` with reason `AgentLost` and a
  message containing the agent, last heartbeat and last phase. The failure is
  not retried automatically; retrigger the build through tibuild-v2/Tekton.

## Disk pressure

When `status.runtime.diskFreeBytes` drops below `spec.minFreeDiskBytes`, the
agent sets `DiskPressure=True` and the scheduler stops assigning new builds.
The condition clears automatically when space is freed. A build that reaches
the worker with insufficient disk fails before cloning with an `insufficient
disk` message; free space and retrigger the build.

`DiskUnknown` means the worker could not read `df`; it also keeps the agent out
of scheduling. The agent retries with `--disk-check-attempts` (default 2) and
`--disk-check-retry-interval` (default 100ms) before failing a build with
`disk metrics unavailable`. Check the agent logs and the raw command, then
restart the LaunchAgent after fixing the runner:

```bash
ssh mac-worker 'df -k /; launchctl print gui/$(id -u)/net.pingcap.macbuild-agent | head -40'
```

Change the threshold per worker or for the whole cluster:

```bash
# Worker-local override (installer).
./deploy/macos-worker/install.sh --min-free-disk-bytes 53687091200

# New agents created by the chart.
helm upgrade mac-builder-operator charts/mac-builder-operator \
  --set agent.minFreeDiskBytes=53687091200
```

To recover:
1. Free space on the worker (`df -h /`, remove stale `macbuild-*` temp dirs).
2. Wait for the next heartbeat (20s) and confirm
   `kubectl describe macagent <name>` shows `DiskPressure=False`.
3. Retrigger the failed MacBuild.

### Metrics

The operator exposes:

- `macbuilder_agent_ready{agent}` — 1 when the agent is ready.
- `macbuilder_build_assignment_total{result}` — assignment outcomes
  (`assigned`, `reassigned`, `failed`, `no_candidate`).
- `macbuilder_agent_lost_total` — builds failed after the offline grace.
- `macbuilder_workspace_cleanup_failures_total` — stale workspace directories
  that could not be removed.

## Graceful shutdown

On SIGTERM the agent waits up to `--shutdown-grace` (default 10m) for active
builds to finish before stopping the manager. If the grace expires, the build is
interrupted and the persisted state causes a rerun (Preparing/Building) or a
failure (Publishing) on the next start. Prefer cordon/drain for planned
maintenance.

## Cordon, drain and upgrade

```bash
# Stop new assignments; active builds continue.
kubectl patch macagent <name> --type=merge -p '{"spec":{"unschedulable":true}}'

# Wait for active builds to finish.
kubectl get macagent <name> -o jsonpath='{.status.activeBuilds}'

# Stop the worker.
launchctl bootout gui/$(id -u) net.pingcap.macbuild-agent
```

Install the new agent binary with the installer, start it, verify `Phase=Online`
and the new `status.agentVersion`, then uncordon:

```bash
kubectl patch macagent <name> --type=merge -p '{"spec":{"unschedulable":false}}'
```

`spec.drain=true` is the same as cordon but keeps the phase `Draining` until
`activeBuilds=0`, then `Drained`. It never kills a running build. To force a
worker offline, stop the agent and use the normal `AgentLost` path.

## Stop-the-world cutover (Phase 1 only)

The agent protocol changed from self-claim to controller-assigned builds. The
first rollout is a maintenance window:

1. Announce the window and pause new macOS builds.
2. Stop all LaunchAgents on the workers.
3. Deploy the new controller/chart (CRDs, RBAC, MacAgent/scheduler flags).
4. Reinstall the agent on every worker with a fixed `--eeapps-ref`.
5. Verify `kubectl get macagents` shows every worker `Online`.
6. Run a small `push=false` smoke build and verify
   `Assigned -> Preparing -> Building -> Publishing -> Succeeded`.
7. Resume builds.

Rollback: roll the chart back, reinstall the old agent binary, and reset any
builds still in `Assigned` to `Pending` (only builds that have not started).
The old agent ignores `Assigned` builds, so leaving them would strand them.
