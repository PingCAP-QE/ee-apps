"""V3 durable outbox/checkpoints and small guarded transactions; no network I/O.

A task's result, daily contribution and done transition commit together. Kafka is
at-least-once transport only. There are no weekly or fixed repo/Job rollup rows.
"""

import hashlib
import json
import random
import time
import uuid
from contextlib import contextmanager, suppress
from datetime import UTC, date, timedelta

from pymysql.err import OperationalError as DriverOperationalError
from sqlalchemy import (
    Integer,
    and_,
    bindparam,
    case,
    cast,
    func,
    literal_column,
    or_,
    select,
    text,
    tuple_,
)
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError

from cost_insight.common.db_retry import is_transport_disconnect
from cost_insight.jobs.state_store import checkpoint_job_watermark
from cost_insight.utilization import aws, azure, policy
from cost_insight.utilization.aggregate import identity, minute, summarize_window, validate_stats
from cost_insight.utilization.contracts import contract_semantics
from cost_insight.utilization.schema import (
    MACHINE_STATS,
    TABLES,
    WORKLOAD_STATS,
    contexts,
    machines,
    tasks,
    workloads,
)

MAX_BATCH = 1000
MACHINE_FIELDS = ("region", "cluster_id", "machine_id", "resource_class")
TERMINAL = ("done", "expired")
EC2_CONTRACT = "cloudwatch-ec2-cpu-daily-average-maximum-v1"
EC2_GUARD = f"utilization:aws-ec2:{aws.ACCOUNT_ID}"  # Reuse the original billing watermark.
AZURE_GUARD = f"utilization:azure:{azure.ACCOUNT_ID}"


class AzureCollectionDisabled(ValueError):
    """A frozen Azure account cannot claim or publish in-flight results."""


@contextmanager
def transaction(engine):
    with engine.connect() as connection:
        if connection.dialect.name != "sqlite":
            connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        connection.exec_driver_sql(
            "BEGIN IMMEDIATE" if connection.dialect.name == "sqlite" else "BEGIN PESSIMISTIC"
        )
        try:
            yield connection
            connection.commit()
        except BaseException:
            # A broken connection must not hide the original database error.
            with suppress(BaseException):
                connection.rollback()
            raise


def database_now(connection, now=None):
    if now is not None:
        if connection.dialect.name != "sqlite":
            raise ValueError("clock injection is offline SQLite only")
        return policy.utc_naive(now)
    query = (
        "SELECT CURRENT_TIMESTAMP"
        if connection.dialect.name == "sqlite"
        else "SELECT UTC_TIMESTAMP(6)"
    )
    return policy.utc_naive(connection.execute(text(query)).scalar_one())


def _state(connection, *, lock=False, key=policy.GUARD_KEY):
    suffix = " FOR UPDATE" if lock and connection.dialect.name != "sqlite" else ""
    value = connection.execute(
        text("SELECT watermark_json FROM cost_job_state WHERE job_name=:key" + suffix),
        {"key": key},
    ).scalar()
    return value if isinstance(value, dict) else json.loads(value) if value else {}


def load_state(engine):
    with engine.connect() as connection:
        return _state(connection)


def _save(connection, state):
    checkpoint_job_watermark(connection, policy.GUARD_KEY, state)


def _admit(state, clock, *, delta=0):
    health = policy.health(state, clock, projected_rows=state.get("retained_rows", 0) + delta)
    if not health["allowed"]:
        raise policy.MachineDayError("utilization disabled/unhealthy: " + ",".join(health["reasons"]))


def _finish(connection, state, now=None, *, delta=0):
    if state is None or state.get("provider_contract") == azure.CONTRACT:
        return  # Native machine tasks do not share the Tencent admission budget.
    clock = database_now(connection, now)
    _admit(state, clock, delta=delta)
    state["retained_rows"] += delta
    _save(connection, state)
    return clock


def configure(engine, profile, *, start_date, enabled=False, dry_run=False, now=None):
    from cost_insight.utilization.tencent import collection_scope, validate_profile

    validate_profile(profile)
    if isinstance(start_date, str):
        start_date = date.fromisoformat(start_date)
    machine_scope = collection_scope(profile)
    pod_enabled = bool(enabled and profile.get("pod_collection_enabled", False))
    contracts = {k: profile["contracts"][k] for k in ("cvm", "tke_native")}
    scope = machine_scope
    if pod_enabled:
        contracts["pod"] = profile["contracts"]["pod"]
        scope = collection_scope(profile, kind="pod")
    if len(json.dumps(contracts)) > 65536:
        raise ValueError("unbounded source contract")
    if enabled:
        for metrics in contracts.values():
            for entry in metrics.values():
                policy.validate_source_window(entry)
                if not entry.get("horizon_verified_at") or not entry.get("evidence_reference"):
                    raise ValueError("record source canary evidence before enabling")
    if dry_run:
        return {"dry_run": True, "state": load_state(engine)}
    with transaction(engine) as connection:
        state = _state(connection, lock=True)
        clock = database_now(connection, now)
        if start_date > policy.usage_date(clock):
            raise ValueError("collection start is in the future")
        if state:
            registered = contract_semantics(state.get("contracts", {}))
            supplied = contract_semantics(contracts)
            if (
                state.get("version") != policy.GUARD_VERSION
                or state["contract_version"] != profile["contract_version"]
                or any(registered.get(k) != supplied[k] for k in ("cvm", "tke_native"))
                or any(state["scope"].get(k) != value for k, value in machine_scope.items())
                or state["start_date"] != start_date.isoformat()
            ):
                raise ValueError("incompatible machine registry; never reinterpret existing history")
            was_enabled = state.get("pod_collection_enabled") is True
            if pod_enabled:
                if was_enabled:
                    if (
                        state.get("pod_contract_version") != profile["pod_contract_version"]
                        or registered.get("pod") != supplied["pod"]
                        or state["scope"] != scope
                    ):
                        raise ValueError("stop and drain Pod collection before changing its contract")
                else:
                    if _pod_work_remaining(connection):
                        raise ValueError("drain Pod tasks and contexts before reopening collection")
                    state.update(
                        contracts=contracts,
                        scope=scope,
                        pod_contract_version=profile["pod_contract_version"],
                        pod_start_at=clock.replace(tzinfo=UTC).isoformat(),
                    )
            elif was_enabled:
                # The guard stops writes and planning now; maintenance closes the
                # confirmed intervals in bounded batches using this same boundary.
                state["pod_stop_at"] = clock.replace(tzinfo=UTC).isoformat()
            # Refresh evidence without changing either task identity. An off
            # profile cannot overwrite the old Pod contract while it drains.
            state["contracts"].update(contracts)
            state.update(enabled=bool(enabled), pod_collection_enabled=pod_enabled)
            _save(connection, state)
        else:
            state = {
                "version": policy.GUARD_VERSION,
                "enabled": bool(enabled),
                "contracts": contracts,
                "scope": scope,
                "start_date": start_date.isoformat(),
                "contract_version": profile["contract_version"],
                "pod_collection_enabled": pod_enabled,
                "pod_stop_at": None,
                "maintenance_at": None,
                "paused": True,
                "pause_reasons": ["maintenance_uninitialized"],
                "retained_rows": 0,
                "counts_reliable": False,
                "observed_bytes": None,
                "bytes_observed_at": None,
            }
            if pod_enabled:
                state.update(
                    pod_contract_version=profile["pod_contract_version"],
                    pod_start_at=clock.replace(tzinfo=UTC).isoformat(),
                )
            connection.execute(
                text(
                    "INSERT INTO cost_job_state (job_name,watermark_json,last_status,updated_at) "
                    "VALUES (:key,:state,'configured',CURRENT_TIMESTAMP)"
                ),
                {"key": policy.GUARD_KEY, "state": json.dumps(state)},
            )
        return dict(state)


def _pod_work_remaining(connection):
    return any(
        connection.execute(select(table.c.id).where(
            table.c.account_id == policy.ACCOUNT_ID, predicate
        ).limit(1)).first()
        for table, predicate in ((contexts, True), (tasks, tasks.c.kind == "pod"))
    )


def _contract_version(state, kind):
    return state["pod_contract_version" if kind == "pod" else "contract_version"]


def _entry(state, target, metric):
    return state["contracts"]["pod" if target["kind"] == "pod" else target["resource_class"]][
        metric
    ]


def deadline(state, target, start, end):
    ends = []
    for metric in policy.METRICS:
        entry = _entry(state, target, metric)
        policy.validate_source_window(entry)
        ends.append(
            start
            + timedelta(
                seconds=entry["verified_horizon_seconds"] - entry.get("safety_margin_seconds", 0)
            )
        )
    if target["kind"] == "pod":
        ends.extend((policy.expires_at(policy.usage_date(start)), end + timedelta(hours=24)))
    return min(ends)


def _machine_checkpoints(connection, payload, start, end):
    return connection.execute(
        select(tasks.c.id, tasks.c.status, tasks.c.window_start, tasks.c.window_end, tasks.c.payload_json)
        .where(
            tasks.c.account_id == policy.ACCOUNT_ID,
            tasks.c.kind == "machine",
            tasks.c.payload_json["machine_id"].as_string() == payload["machine_id"],
            tasks.c.payload_json["region"].as_string() == payload["region"],
            tasks.c.payload_json["cluster_id"].as_string() == payload["cluster_id"],
            tasks.c.window_start < end,
            tasks.c.window_end > start,
        ).order_by(tasks.c.window_start)
    )


def _enqueue(connection, state, target, start, end, clock, *, context_id=None):
    start, end = policy.utc_naive(start), policy.utc_naive(end)
    if (
        start != minute(start)
        or end != minute(end)
        or not start < end
        or end - start > timedelta(minutes=30)
    ):
        raise ValueError("invalid completed task window")
    day = policy.usage_date(start)
    if day != policy.usage_date(end - timedelta(microseconds=1)):
        raise ValueError("split task at Beijing midnight")
    if day < date.fromisoformat(state["start_date"]):
        return 0
    if end > clock:
        raise ValueError("cannot collect a future window")
    if target.get("account_id", policy.ACCOUNT_ID) != policy.ACCOUNT_ID:
        raise ValueError("wrong task account")
    if (
        target["kind"] not in {"machine", "pod"}
        or target["region"] not in state["scope"]["regions"]
    ):
        raise ValueError("task outside configured source")
    kind = target["kind"]
    is_machine = kind == "machine"
    if not is_machine and (
        context_id is None
        or state.get("pod_collection_enabled") is not True
        or target["cluster_id"] != state["scope"]["cluster_id"]
        or target["namespace"] not in state["scope"]["namespaces"]
    ):
        raise ValueError("Pod tasks require an enabled, in-scope historical context")
    contract = _contract_version(state, kind)
    payload = {"contract_version": contract}
    if is_machine:
        # Billing bounds and current/historical specs are not query parameters.
        payload.update({key: target.get(key, "") for key in MACHINE_FIELDS})
        resource_class, machine_id = payload["resource_class"], payload["machine_id"]
        expected_cluster = "" if resource_class == "cvm" else state["scope"]["cluster_id"]
        if (
            resource_class not in ("cvm", "tke_native")
            or not isinstance(machine_id, str)
            or not 1 <= len(machine_id) <= 255
            or payload["cluster_id"] != expected_cluster
            or (expected_cluster and payload["region"] != state["scope"]["cluster_region"])
        ):
            raise ValueError("invalid canonical machine identity or source scope")
    selector = (
        kind,
        policy.ACCOUNT_ID,
        target["region"],
        target.get("cluster_id", ""),
        target.get("machine_id") or target.get("pod_uid"),
    )
    key = identity(*selector, start.isoformat(), end.isoformat(), contract)
    previous = connection.execute(
        select(tasks.c.payload_json, tasks.c.context_id).where(tasks.c.id == key)
    ).first()
    if previous:
        if previous.payload_json != payload or previous.context_id != context_id:
            raise ValueError("conflicting snapshot for existing window; explicit repair required")
        return 0
    if is_machine:
        # Legacy windows may reuse retained checkpoints only as an exact prefix.
        cursor = start
        for _, _, first, stop, snapshot in _machine_checkpoints(connection, payload, start, end):
            if (
                first != cursor
                or not cursor < stop <= end
                or stop != minute(stop)
                or snapshot != payload
            ):
                raise ValueError("overlapping task windows require explicit repair, never double-add")
            cursor = stop
        if cursor == end:
            return 0
        if cursor != start:
            start = cursor
            key = identity(*selector, start.isoformat(), end.isoformat(), contract)
    limit = deadline(state, target, start, end)
    if limit <= clock and context_id is None:
        raise ValueError("source window has expired; never recreate a purged checkpoint")
    if is_machine and deadline(state, target, policy.day_start(day), end) <= clock:
        # Once the day's earliest checkpoint could have expired, a shifted
        # boundary must not re-add time already represented in the daily fact.
        raise ValueError("machine usage day has expired; never reopen purged checkpoints")
    # The Pod cursor advances atomically with each plan; different context
    # versions are already disjoint by the watcher's interval admission rules.
    due = clock if is_machine else max(clock, end + policy.POD_REPORTING_LAG)
    connection.execute(
        tasks.insert().values(
            id=key,
            account_id=policy.ACCOUNT_ID,
            kind=target["kind"],
            context_id=context_id,
            payload_json=payload,
            window_start=start,
            window_end=end,
            due_at=due,
            deadline_at=limit,
            status="pending",
        )
    )
    return 1


def _lock_ec2(connection, *, key=EC2_GUARD):
    # First writer initializes the account lock lazily; never reset a watermark.
    conflict = ("ON CONFLICT(job_name) DO NOTHING" if connection.dialect.name == "sqlite"
                else "ON DUPLICATE KEY UPDATE job_name=job_name")
    connection.execute(text("INSERT INTO cost_job_state (job_name,watermark_json) VALUES (:key,'{}') "
                            + conflict), {"key": key})
    if connection.dialect.name != "sqlite":
        connection.execute(text("SELECT 1 FROM cost_job_state WHERE job_name=:key FOR UPDATE"),
                           {"key": key}).scalar_one()


class AzureWriteUncertain(RuntimeError):
    """The guarded durable scope no longer proves either transaction outcome."""


def _azure_fact_key(task):
    payload = task["payload_json"]
    return (policy.usage_date(task["window_start"]), payload["region"], payload.get("cluster_id", ""),
            payload["machine_id"])


def _azure_scope(connection, *, day=None, task_ids=None, state=None):
    state = _state(connection, key=AZURE_GUARD) if state is None else state
    if day is None and task_ids is None:
        scope = state
    else:
        scope = {key: state.get(key) for key in (
            "enabled", "provider_contract", "profile", "start_date", "lease_epoch")}
        if day is not None:
            scope.update(planning=state.get("planning", {}).get(str(day)),
                         ledger=state.get("days", {}).get(str(day)))
            start = policy.day_start(day)
            task_query = select(tasks).where(
                tasks.c.account_id == azure.ACCOUNT_ID, tasks.c.window_start >= start,
                tasks.c.window_start < start + timedelta(days=1)).with_hint(
                    tasks, "FORCE INDEX (ix_utilization_task_due)", "mysql")
            # Account-prefix access avoids a cold-statistics global task scan;
            # it still scans retained Azure tasks, not a physical per-day 5000 cap.
            fact_query = select(machines).where(
                machines.c.account_id == azure.ACCOUNT_ID, machines.c.usage_date == day)
        else:
            rows = connection.execute(select(tasks).where(
                tasks.c.account_id == azure.ACCOUNT_ID, tasks.c.id.in_(task_ids)).order_by(tasks.c.id)).mappings()
            scope["tasks"] = [dict(row) for row in rows]
            keys = [_azure_fact_key(row) for row in scope["tasks"]]
            fact_query = select(machines).where(machines.c.account_id == azure.ACCOUNT_ID,
                tuple_(machines.c.usage_date, machines.c.region, machines.c.cluster_id, machines.c.machine_id).in_(keys))
            task_query = None
        for name, query, table in (("facts", fact_query, machines), ("tasks", task_query, tasks)):
            if query is not None:
                rows = [dict(row) for row in connection.execute(
                    query.order_by(table.c.id).limit(azure.MAX_CANDIDATES + 1)).mappings()]
                if len(rows) > azure.MAX_CANDIDATES:
                    raise ValueError("Azure reconciliation scope exceeds candidate bound")
                scope[name] = rows
    return scope


def _fingerprint(scope):
    return hashlib.sha256(json.dumps(scope, sort_keys=True, default=str, separators=(",", ":")).encode()).digest()


def _azure_disconnect(error, *, connecting=False):
    if is_transport_disconnect(error):
        return True
    # 2003 is safe only before business writes, or for an entirely read-only operation.
    origin = error.orig if isinstance(error, DBAPIError) else error
    cause, seen = origin, set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, TimeoutError) or any(
            word in str(cause).lower() for word in ("timeout", "timed out")
        ):
            return False
        cause = cause.__cause__ or cause.__context__
    return (connecting and isinstance(origin, DriverOperationalError)
            and bool(origin.args) and origin.args[0] == 2003)


def _azure_pause(attempt):
    time.sleep(random.uniform(0.5, 1.0) * min(2 ** attempt, 2))


def _azure_read(operation):
    for attempt in range(3):
        try:
            return operation()
        except Exception as exc:
            if attempt == 2 or not _azure_disconnect(exc, connecting=True):
                raise
            _azure_pause(attempt)


def _azure_commit_check(connection, expires_at, now):
    if expires_at is not None and database_now(connection, now) >= expires_at:
        raise ValueError("Azure lease/deadline expired during commit")


def _azure_transaction(engine, operation, *, day=None, task_ids=None, now=None, final_check=None, expected_epoch=None):
    if task_ids is not None and not 1 <= len(task_ids) <= azure.MAX_BATCH:
        raise ValueError("Azure checkpoint batch must contain 1..3 references")
    expected_before = None
    for attempt in range(3):
        before = after = None
        started = False
        try:
            with transaction(engine) as connection:
                if task_ids is None:
                    _lock_ec2(connection, key=AZURE_GUARD)  # Configure can initialize the row.
                guard = _state(connection, key=AZURE_GUARD, lock=task_ids is not None)
                _check_azure_epoch(guard, expected_epoch)
                scope = _azure_scope(connection, day=day, task_ids=task_ids, state=guard)
                before = _fingerprint(scope)
                if expected_before is not None and before != expected_before:
                    raise AzureWriteUncertain("Azure write scope changed before retry; refusing replay")
                started = True
                if task_ids is None:
                    del scope  # Do not retain the whole day snapshot during planning or the AFTER read.
                    result = operation(connection)
                else:
                    _azure_enabled(guard)
                    groups = {(row["window_start"], row["window_end"], row["payload_json"]["region"],
                               row["payload_json"]["resource_class"]) for row in scope["tasks"]}
                    if len(groups) > 1:
                        raise ValueError("incompatible Azure checkpoint group")
                    result, expires_at = operation(connection, guard, scope, database_now(connection, now))
                # Fingerprint durable casts/defaults, never the intended writes.
                after = _fingerprint(_azure_scope(connection, day=day, task_ids=task_ids,
                                     state=guard if task_ids is not None else None))
                if task_ids is not None:
                    _azure_commit_check(connection, expires_at, now)
                if final_check is not None:
                    final_check(connection)  # Last DB admission, after proof reads and hashing.
            return result
        except Exception as exc:
            if not _azure_disconnect(exc, connecting=not started):
                raise
            if before is not None:
                def readback():
                    with transaction(engine) as connection:
                        # This lock waits for the disconnected transaction to settle.
                        _lock_ec2(connection, key=AZURE_GUARD)
                        return _fingerprint(_azure_scope(connection, day=day, task_ids=task_ids))
                try:
                    durable = _azure_read(readback)
                except Exception as read_error:
                    raise AzureWriteUncertain("Azure write outcome could not be reconciled") from read_error
                if after is not None and durable == after:
                    return result
                if durable != before:
                    raise AzureWriteUncertain("Azure write scope changed; refusing replay") from exc
                # Readback released its lock; the next transaction must prove this scope again.
                expected_before = before
            if attempt == 2:
                raise
            _azure_pause(attempt)


def load_azure_state(engine):
    def read():
        with engine.connect() as connection:
            return _state(connection, key=AZURE_GUARD)
    return _azure_read(read)


def azure_day_progress(engine, day, *, now=None, expected_epoch=None):
    """Read the complete, validated day, never a worker-limit-sized population.

    Returns usage_day, candidates, task_ids, task_states, task_details,
    checkpoint_counts, cpu_measured, memory_measured, memory_supported,
    lease_epoch, provider_contract and enabled. Details contain only identity,
    status, memory_supported and four nullable metric fields; never lease tokens.
    """
    def read():
        with engine.connect() as connection:
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN")
            else:
                connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                # TiDB rejects READ ONLY syntax; this snapshot executes SELECTs only.
                connection.exec_driver_sql("BEGIN OPTIMISTIC")
            state, clock = _task_guard(connection, azure.ACCOUNT_ID, now, expected_epoch=expected_epoch)
            profile = azure.validate_profile(state["profile"], enabled=True)
            azure.validate_day(day, now=clock, replay_days=profile["replay_days"])
            if day < date.fromisoformat(state["start_date"]):
                raise ValueError("Azure day precedes the configured start")
            start = policy.day_start(day)
            deadline = start + timedelta(days=profile["replay_days"] + 1)
            if clock >= deadline:
                raise ValueError("Azure day deadline expired")
            facts = list(connection.execute(select(machines).where(
                machines.c.account_id == azure.ACCOUNT_ID, machines.c.usage_date == day,
            ).limit(azure.MAX_CANDIDATES + 1)).mappings())
            checkpoints = list(connection.execute(select(tasks).where(
                tasks.c.account_id == azure.ACCOUNT_ID, tasks.c.window_start >= start,
                tasks.c.window_start < start + timedelta(days=1),
            ).with_hint(tasks, "FORCE INDEX (ix_utilization_task_due)", "mysql")
                .limit(azure.MAX_CANDIDATES + 1)).mappings())
            candidates = state.get("days", {}).get(str(day), {}).get("candidates")
            if (type(candidates) is not int or not 1 <= candidates <= azure.MAX_CANDIDATES
                    or len(facts) != candidates or len(checkpoints) != candidates):
                raise ValueError("Azure day has no complete planned population")
            by_id = {}
            for fact in facts:
                azure.validate_identity(fact["region"], fact["machine_id"], fact["resource_class"])
                if (fact["cluster_id"] != "" or fact["cpu_sample_minutes"] != fact["memory_sample_minutes"]
                        or not 0 <= fact["cpu_sample_minutes"] <= 1440):
                    raise ValueError("invalid Azure daily identity or billing minutes")
                task_id = identity("machine", azure.ACCOUNT_ID, fact["region"], "", fact["machine_id"],
                                   str(day), azure.CONTRACT)
                if task_id in by_id:
                    raise ValueError("duplicate Azure daily identity")
                by_id[task_id] = fact
            details, counts = {}, {}
            cpu_measured = memory_measured = memory_supported = 0
            for task in checkpoints:
                fact = by_id.pop(task["id"], None)
                payload = task["payload_json"]
                supported = payload.get("memory_supported")
                if fact is None or type(supported) is not bool:
                    raise ValueError("Azure task does not match a daily fact")
                expected = {key: fact[key] for key in ("region", "cluster_id", "machine_id", "resource_class")}
                expected.update(memory_supported=supported, contract_version=azure.CONTRACT)
                if (payload != expected or task["kind"] != "machine" or task["context_id"] is not None
                        or task["window_start"] != start or task["window_end"] != start + timedelta(days=1)
                        or task["deadline_at"] != deadline
                        or task["status"] not in ("pending", "running", "retry", "done", "expired")):
                    raise ValueError("invalid Azure checkpoint identity, contract or fixed deadline")
                detail = {key: fact[key] for key in ("region", "machine_id", "resource_class")}
                detail.update(status=task["status"], memory_supported=supported)
                measured = {}
                for metric in policy.METRICS:
                    peak = fact[f"{metric}_peak_percent"]
                    stored_avg = fact[f"{metric}_percent_sum"]
                    if peak is None and stored_avg != 0:
                        raise ValueError("invalid Azure missing metric sentinel")
                    avg = stored_avg if peak is not None else None
                    if peak is not None:
                        avg, peak = policy.finite(avg), policy.finite(peak)
                        if avg > peak + 1e-9 or peak > 100:
                            raise ValueError("invalid Azure stored metric pair")
                    detail.update({f"{metric}_avg_percent": avg, f"{metric}_peak_percent": peak})
                    measured[metric] = peak is not None
                if task["status"] == "done" and not (
                    measured["cpu"] and (not supported or measured["memory"])
                ):
                    raise ValueError("Azure done checkpoint has missing supported metrics")
                cpu_measured += measured["cpu"]
                memory_measured += measured["memory"]
                memory_supported += supported
                counts[task["status"]] = counts.get(task["status"], 0) + 1
                details[task["id"]] = detail
            if by_id or database_now(connection, now) >= deadline:
                raise ValueError("Azure day is inconsistent or expired")
            return {"usage_day": str(day), "candidates": candidates, "task_ids": sorted(details),
                    "task_states": {key: details[key]["status"] for key in sorted(details)},
                    "task_details": details, "checkpoint_counts": counts,
                    "cpu_measured": cpu_measured, "memory_measured": memory_measured,
                    "memory_supported": memory_supported, "lease_epoch": state["lease_epoch"],
                    "provider_contract": state["provider_contract"], "enabled": True}
    return _azure_read(read)


def azure_day_population_hash(engine, day, *, expected_epoch=None):
    """Planner receipt binding, using the same validated immutable population as a round."""
    from cost_insight.utilization.azure_rounds import Rounds, digest, task_identity
    epoch = expected_epoch if expected_epoch is not None else load_azure_state(engine).get("lease_epoch")
    rounds = Rounds(engine, epoch)
    with rounds.locked() as (connection, guard):
        rows, _ = rounds.population(connection, day, guard)
        return digest([(row["id"], digest(task_identity(row))) for row in rows])


def _check_azure_epoch(state, expected_epoch):
    if expected_epoch is not None and (
        type(expected_epoch) is not str or not expected_epoch or state.get("lease_epoch") != expected_epoch
    ):
        raise AzureCollectionDisabled("Azure run epoch was superseded")


def configure_azure(engine, profile, *, start_date, enabled=False, dry_run=False, now=None, expected_epoch=None):
    """Explicit opt-in; source contracts stay closed until evidence is recorded."""
    profile = azure.validate_profile(profile, enabled=enabled)
    start_date = date.fromisoformat(start_date) if isinstance(start_date, str) else start_date
    if dry_run:
        state = load_azure_state(engine)
        _check_azure_epoch(state, expected_epoch)
        return {"dry_run": True, "state": state}
    def operation(connection):
        state = _state(connection, key=AZURE_GUARD)
        _check_azure_epoch(state, expected_epoch)
        clock = database_now(connection, now)
        if type(start_date) is not date or start_date > policy.usage_date(clock):
            raise ValueError("invalid Azure collection start date")
        if state:
            if state.get("provider_contract") != azure.CONTRACT or state["start_date"] != str(start_date):
                raise ValueError("incompatible Azure registry; never reinterpret history")
            if (enabled and any(state["profile"].get(k) != profile.get(k)
                                for k in ("billing_timezone", "replay_days"))
                    and connection.execute(select(tasks.c.id).where(
                        tasks.c.account_id == azure.ACCOUNT_ID).limit(1)).first()):
                raise ValueError("drain Azure tasks before changing source contracts")
        unchanged = enabled and state.get("enabled") is True and state["profile"] == profile
        epoch = state.get("lease_epoch")
        if epoch is None or (state.get("enabled") is True and not enabled):
            epoch = uuid.uuid4().hex
        state = {**state, "provider_contract": azure.CONTRACT, "enabled": bool(enabled), "lease_epoch": epoch,
                 "start_date": str(start_date), "profile": dict(profile) if enabled or not state else state["profile"],
                 "planning": state.get("planning", {}) if unchanged else {}, "days": state.get("days", {})}
        checkpoint_job_watermark(connection, AZURE_GUARD, state)
        return state
    return _azure_transaction(engine, operation, expected_epoch=expected_epoch)


def _ec2_deadline(day):
    return policy.day_start(day + timedelta(days=365))


def begin_azure_plan(engine, day, *, profile=None, now=None, expected_epoch=None):
    """Fence discovery before source I/O, not merely its final database writes."""
    profile = dict(profile) if profile is not None else None
    expires_at = None
    def operation(connection):
        nonlocal expires_at
        state, clock = _task_guard(connection, azure.ACCOUNT_ID, now, expected_epoch=expected_epoch)
        if profile is not None and profile != state["profile"]:
            raise ValueError("Azure profile differs from the configured registry")
        azure.validate_day(day, now=clock, replay_days=state["profile"]["replay_days"])
        if day < date.fromisoformat(state["start_date"]):
            raise ValueError("Azure day precedes the configured start")
        plans = state.setdefault("planning", {})
        previous = plans.get(str(day))
        if previous and policy.utc_naive(previous["lease_until"]) > clock:
            raise ValueError("Azure planner already owns this usage day")
        token = uuid.uuid4().hex
        lease_until = clock + timedelta(minutes=20)
        expires_at = min(lease_until, policy.day_start(day) + timedelta(days=state["profile"]["replay_days"] + 1))
        plans[str(day)] = {"token": token, "lease_until": lease_until.isoformat()}
        checkpoint_job_watermark(connection, AZURE_GUARD, state)
        return token
    return _azure_transaction(engine, operation, day=day, expected_epoch=expected_epoch,
                              final_check=lambda c: _azure_commit_check(c, expires_at, now))


def release_azure_plan(engine, day, token):
    def operation(connection):
        state = _state(connection, key=AZURE_GUARD)
        if state.get("planning", {}).get(str(day), {}).get("token") != token:
            return False
        del state["planning"][str(day)]
        checkpoint_job_watermark(connection, AZURE_GUARD, state)
        return True
    return _azure_transaction(engine, operation, day=day)


def plan_azure_day(engine, day, snapshot, token, *, now=None):
    """Seed candidates/tasks together; refresh only attributable billing minutes."""
    if snapshot["account_id"] != azure.ACCOUNT_ID or snapshot["usage_date"] != str(day):
        raise ValueError("Azure inventory belongs to another account or day")
    instances = {}
    for item in snapshot["instances"]:
        azure.validate_identity(item["region"], item["machine_id"], item["resource_class"])
        key = item["region"], item["machine_id"]
        minutes = item.get("billed_minutes")
        if (key in instances or type(item.get("memory_supported")) is not bool
                or (minutes is not None and (type(minutes) is not int or not 0 <= minutes <= 1440))):
            raise ValueError("invalid Azure inventory or billing minutes")
        instances[key] = dict(item)
    if not 1 <= len(instances) <= azure.MAX_CANDIDATES:
        raise ValueError("invalid Azure inventory size")
    start = policy.day_start(day)
    expires_at = None
    def operation(connection):
        nonlocal expires_at
        state, clock = _task_guard(connection, azure.ACCOUNT_ID, now)
        owner = state.get("planning", {}).get(str(day), {})
        if owner.get("token") != token or policy.utc_naive(owner["lease_until"]) <= clock:
            raise ValueError("Azure planner ownership expired or was superseded")
        profile = state["profile"]
        azure.validate_day(day, now=clock, replay_days=profile["replay_days"])
        if profile["billing_timezone"] != "Asia/Shanghai" and any(
            item.get("billed_minutes") is not None for item in instances.values()
        ):
            raise ValueError("Azure billing minutes require verified Beijing source days")
        previous = {(row["region"], row["machine_id"]): row for row in connection.execute(
            select(machines).where(machines.c.account_id == azure.ACCOUNT_ID,
                                   machines.c.usage_date == day).limit(azure.MAX_CANDIDATES + 1)).mappings()}
        if previous.keys() - instances.keys():
            raise ValueError("Azure billing would remove known candidates")
        deadline = start + timedelta(days=profile["replay_days"] + 1)
        expires_at = min(policy.utc_naive(owner["lease_until"]), deadline)
        planned = dict(connection.execute(select(tasks.c.id, tasks.c.payload_json).where(
            tasks.c.account_id == azure.ACCOUNT_ID, tasks.c.window_start == start,
            tasks.c.deadline_at == deadline,
        ).limit(azure.MAX_CANDIDATES + 1)).all())
        fact_rows, task_rows, durations = [], [], []
        for key, item in sorted(instances.items()):
            fields = {k: item[k] for k in ("region", "machine_id", "resource_class")}
            fields["cluster_id"] = ""
            payload = {**fields, "memory_supported": item["memory_supported"],
                       "contract_version": azure.CONTRACT}
            task_id = identity("machine", azure.ACCOUNT_ID, item["region"], "", item["machine_id"], str(day), azure.CONTRACT)
            old = previous.get(key)
            if old and (old["resource_class"] != item["resource_class"] or old["cluster_id"] != ""):
                raise ValueError("conflicting Azure candidate identity")
            if task_id in planned:
                if planned.pop(task_id) != payload or old is None:
                    raise ValueError("conflicting Azure checkpoint or missing fact")
            elif old is not None:
                raise ValueError("missing Azure checkpoint; explicit repair required")
            else:
                minutes = item.get("billed_minutes") or 0
                fact_rows.append({**fields, "account_id": azure.ACCOUNT_ID, "usage_date": day,
                    **{k: None if k.endswith("_peak_percent") else 0 for k in MACHINE_STATS},
                    "cpu_sample_minutes": minutes, "memory_sample_minutes": minutes})
                task_rows.append({"id": task_id, "account_id": azure.ACCOUNT_ID, "kind": "machine",
                    "payload_json": payload, "window_start": start, "window_end": start + timedelta(days=1),
                    "due_at": clock, "deadline_at": deadline, "status": "pending"})
            minutes = item.get("billed_minutes")
            if old is not None and minutes is not None and any(
                old[f"{metric}_sample_minutes"] != minutes for metric in policy.METRICS
            ):
                durations.append({"billing_fact_id": old["id"], "billing_minutes": minutes})
        if planned:
            raise ValueError("Azure billing would remove previously planned candidates")
        for table, rows in ((machines, fact_rows), (tasks, task_rows)):
            for offset in range(0, len(rows), MAX_BATCH):
                connection.execute(table.insert(), rows[offset:offset + MAX_BATCH])
        update_duration = machines.update().where(
            machines.c.account_id == azure.ACCOUNT_ID, machines.c.id == bindparam("billing_fact_id"),
        ).values(cpu_sample_minutes=bindparam("billing_minutes"), memory_sample_minutes=bindparam("billing_minutes"))
        for offset in range(0, len(durations), MAX_BATCH):
            connection.execute(update_duration, durations[offset:offset + MAX_BATCH])
        state["days"][str(day)] = {"candidates": len(instances), "planned_at": clock.isoformat()}
        oldest = str(policy.usage_date(clock) - timedelta(days=90))
        for field in ("days", "planning"):
            state[field] = {k: v for k, v in state[field].items() if k >= oldest}
        state["planning"].pop(str(day), None)
        checkpoint_job_watermark(connection, AZURE_GUARD, state)
        if database_now(connection, now) >= min(policy.utc_naive(owner["lease_until"]), deadline):
            raise ValueError("Azure planner lease/deadline expired during commit")
        return {"usage_date": str(day), "candidates": len(instances), "planned": len(task_rows)}
    return _azure_transaction(engine, operation, day=day,
                              final_check=lambda c: _azure_commit_check(c, expires_at, now))


def plan_ec2_day(engine, day, snapshot, *, now=None):
    """Seed the billed population and its per-instance outbox in the same transaction."""
    if snapshot["account_id"] != aws.ACCOUNT_ID or snapshot["usage_date"] != day.isoformat():
        raise ValueError("EC2 inventory belongs to another account or usage day")
    instances = {(i["region"], i["instance_id"]): i.get("cpu_sample_minutes") for i in snapshot["instances"]}
    if not 1 <= len(instances) <= aws.MAX_CANDIDATES or len(instances) != len(snapshot["instances"]):
        raise ValueError("invalid EC2 inventory size")
    if any(value is not None and (type(value) is not int or not 0 <= value <= 1440)
           for value in instances.values()):
        raise ValueError("invalid EC2 billing minutes")
    start = policy.day_start(day)
    end = start + timedelta(days=1)
    latest = snapshot["latest_usage_end"]
    if policy.utc_naive(latest) < end:
        raise ValueError("incomplete EC2 billing watermark")
    with transaction(engine) as connection:
        _lock_ec2(connection)
        clock = database_now(connection, now)
        aws.validate_day(day, now=clock)
        cursors = _state(connection, key=EC2_GUARD)
        if str(day) in cursors and policy.utc_naive(cursors[str(day)]) > policy.utc_naive(latest):
            raise ValueError("AWS EC2 billing progress would regress")
        previous_minutes = {(region, instance): minutes for region, instance, minutes in connection.execute(
            select(machines.c.region, machines.c.machine_id, machines.c.cpu_sample_minutes).where(
                machines.c.account_id == aws.ACCOUNT_ID, machines.c.usage_date == day,
                machines.c.resource_class == "ec2", machines.c.cluster_id == "",
            ).limit(aws.MAX_CANDIDATES + 1))}
        existing = previous_minutes.keys()
        if existing - instances.keys():
            raise ValueError("AWS EC2 billing would remove known instances")
        deadline_at = _ec2_deadline(day)
        planned = dict(connection.execute(select(tasks.c.id, tasks.c.payload_json).where(
            tasks.c.account_id == aws.ACCOUNT_ID, tasks.c.kind == "machine",
            tasks.c.deadline_at == deadline_at, tasks.c.window_start == start,
        ).limit(aws.MAX_CANDIDATES + 1)).tuples().all())
        fact_rows, task_rows, task_durations = [], [], []
        for region, instance in sorted(instances):
            fields = {"region": region, "cluster_id": "", "machine_id": instance, "resource_class": "ec2"}
            key = identity("machine", aws.ACCOUNT_ID, region, "", instance, str(day), EC2_CONTRACT)
            # Only a successful remeasurement may replace a legacy weighted fact.
            if (region, instance) not in existing:
                if key in planned:
                    raise ValueError("missing billed EC2 fact for existing checkpoint; repair before replay")
                fact_rows.append({**fields, "account_id": aws.ACCOUNT_ID, "usage_date": day,
                                  **{k: None if k.endswith("_peak_percent") else 0 for k in MACHINE_STATS},
                                  "cpu_sample_minutes": instances[region, instance] or 0})
            if key in planned:
                payload = planned.pop(key)
                if (instances[region, instance] is not None
                        and payload.get("cpu_sample_minutes") != instances[region, instance]):
                    task_durations.append({"bill_task": key, "bill_payload": {
                        **payload, "cpu_sample_minutes": instances[region, instance]}})
                continue
            task_rows.append({"id": key, "account_id": aws.ACCOUNT_ID, "kind": "machine",
                              "payload_json": {**fields, "contract_version": EC2_CONTRACT,
                                               "cpu_sample_minutes": instances[region, instance] or 0},
                              "window_start": start, "window_end": end, "due_at": clock,
                              "deadline_at": deadline_at, "status": "pending"})
        if planned:
            raise ValueError("AWS EC2 billing would remove previously planned instances")
        for table, rows in ((machines, fact_rows), (tasks, task_rows)):
            for i in range(0, len(rows), MAX_BATCH):
                connection.execute(table.insert(), rows[i:i + MAX_BATCH])
        # Billing-only refresh also reaches completed tasks, without resetting CPU facts or leases.
        durations = [{"bill_region": region, "bill_machine": instance, "bill_minutes": value}
                     for (region, instance), value in instances.items()
                     if (region, instance) in existing and value is not None
                     and previous_minutes[region, instance] != value]
        update_duration = machines.update().where(
            machines.c.account_id == aws.ACCOUNT_ID, machines.c.usage_date == day,
            machines.c.resource_class == "ec2", machines.c.cluster_id == "",
            machines.c.region == bindparam("bill_region"), machines.c.machine_id == bindparam("bill_machine"),
        ).values(cpu_sample_minutes=bindparam("bill_minutes"))
        for i in range(0, len(durations), MAX_BATCH):
            connection.execute(update_duration, durations[i:i + MAX_BATCH])
        # A leased worker reads this payload under the same account guard, so a late
        # billing refresh cannot be overwritten by the task's earlier estimate.
        update_task = tasks.update().where(
            tasks.c.account_id == aws.ACCOUNT_ID, tasks.c.id == bindparam("bill_task"),
        ).values(payload_json=bindparam("bill_payload"))
        for i in range(0, len(task_durations), MAX_BATCH):
            connection.execute(update_task, task_durations[i:i + MAX_BATCH])
        first = (policy.usage_date(clock) - timedelta(days=364)).isoformat()
        cursors = {k: v for k, v in cursors.items() if k >= first}
        checkpoint_job_watermark(connection, EC2_GUARD, {**cursors, str(day): latest})
        return {"usage_date": str(day), "candidates": len(instances), "planned": len(task_rows)}


def replace_tencent_machine_day(engine, day, billed, averages, coverage, *, now=None):
    """Replace this account/day only, with percent-minutes, billed minutes and the daily peak."""
    columns = (*MACHINE_FIELDS, *MACHINE_STATS)
    expected = {}
    for key, target in billed.items():
        row = {k: target[k] for k in MACHINE_FIELDS}
        minutes = coverage[key]
        for metric in policy.METRICS:
            value, peak = averages[key][metric], averages[key][f"{metric}_peak"]
            if value is None or not minutes or peak is None:
                # The reader requires a positive minute count and a peak for a measured
                # machine-day, so a day point missing either one is written as no data.
                value, peak = None, None
            elif not value - 1e-9 <= peak <= 100:
                raise policy.MachineDayError("daily peak is below the daily mean or outside 0..100")
            # percent_sum stays a sum of one-minute percentages: daily mean x observed minutes.
            row.update({f"{metric}_percent_sum": 0 if value is None else value * minutes,
                        f"{metric}_sample_minutes": 0 if value is None else minutes,
                        f"{metric}_peak_percent": peak})
        expected[key] = row
    scope = (machines.c.account_id == policy.ACCOUNT_ID, machines.c.usage_date == day)
    with transaction(engine) as conn:
        state, clock = _state(conn, lock=True), database_now(conn, now)
        _admit(state, clock)
        start = policy.day_start(day)
        if day < policy.usage_date(clock) - timedelta(days=364):
            raise policy.MachineDayError("machine day expired during import")
        if conn.execute(select(tasks.c.id).where(
            tasks.c.account_id == policy.ACCOUNT_ID, tasks.c.kind == "machine", tasks.c.status.not_in(TERMINAL),
            tasks.c.window_start >= start, tasks.c.window_start < start + timedelta(days=1),
        ).limit(1)).first():
            raise policy.MachineDayError("unsettled minute tasks for this machine day; drain old workers first")
        query = select(*(machines.c[k] for k in columns)).where(*scope)

        def read_day():
            return {tuple(r[k] for k in MACHINE_FIELDS[:3]): dict(r) for r in conn.execute(query).mappings()}

        before = read_day()
        if before.keys() - expected.keys() or any(before[k]["resource_class"] != expected[k]["resource_class"] for k in before):
            raise policy.MachineDayError("billing would remove or reclassify a known machine; check BillDays")
        delta = len(expected) - len(before)
        _admit(state, clock, delta=delta)
        rows = [dict(row, account_id=policy.ACCOUNT_ID, usage_date=day) for k, row in expected.items() if row != before.get(k)]
        for i in range(0, len(rows), MAX_BATCH):
            batch = rows[i:i + MAX_BATCH]
            if conn.dialect.name == "sqlite":
                stmt = sqlite_insert(machines).values(batch)
                stmt = stmt.on_conflict_do_update(set_={k: stmt.excluded[k] for k in MACHINE_STATS})
            else:
                stmt = mysql_insert(machines).values(batch)
                stmt = stmt.on_duplicate_key_update(**{k: stmt.inserted[k] for k in MACHINE_STATS})
            conn.execute(stmt)
        if read_day() != expected:
            raise policy.MachineDayError("stored machine day differs from billing/monitor")
        first = (policy.usage_date(clock) - timedelta(days=364)).isoformat()
        state["imported_days"] = sorted(
            {value for value in (*state.get("imported_days", ()), day.isoformat()) if value >= first})
        _finish(conn, state, now, delta=delta)


def enqueue_windows(engine, windows, *, now=None, dry_run=False):
    if len(windows) > MAX_BATCH:
        raise ValueError("bounded task batch required")
    if dry_run:
        return {"dry_run": True, "planned": len(windows)}
    with transaction(engine) as connection:
        state, clock = _state(connection, lock=True), database_now(connection, now)
        _admit(state, clock)
        added = sum(
            _enqueue(connection, state, target, start, end, clock) for target, start, end in windows
        )
        _finish(connection, state, now, delta=added)
        return {"planned": added}


def _pod_target(row, state):
    target = {
        key: row[key]
        for key in (
            "account_id",
            "cluster_id",
            "namespace",
            "pod_uid",
            "pod_name",
            "node_instance_id",
            "cpu_request_cores",
            "memory_request_bytes",
            "labels_json",
        )
    }
    return {**target, "kind": "pod", "region": state["scope"]["cluster_region"]}


def _task_target(connection, task, state):
    if task["kind"] == "machine":
        target = {k: task[k] for k in ("kind", "account_id")}
        target.update({k: task["payload_json"][k] for k in MACHINE_FIELDS})
        if "intervals" in task["payload_json"]:
            target["intervals"] = task["payload_json"]["intervals"]
        if task["account_id"] == azure.ACCOUNT_ID:
            target["memory_supported"] = task["payload_json"]["memory_supported"]
    else:
        row = connection.execute(select(contexts).where(
            contexts.c.id == task["context_id"], contexts.c.account_id == task["account_id"]
        )).mappings().one()
        target = _pod_target(row, state)
    return {**target, "contract_version": task["payload_json"]["contract_version"]}


def _context_ready_to_plan(connection, clock):
    """Require a whole due minute for a tail, or a due 10-minute boundary if open."""
    observed = contexts.c.observed_until
    closed = contexts.c.closed_at.is_not(None)
    cutoff = minute(clock - policy.POD_REPORTING_LAG)
    width = policy.POD_WINDOW_MINUTES
    last_due_boundary = cutoff.replace(minute=cutoff.minute // width * width)
    # A closed context can stop before its next boundary, but only if its
    # confirmed end is itself due. Do not create a synthetic cutoff window.
    due = or_(
        contexts.c.planned_until <= last_due_boundary - timedelta(minutes=1),
        and_(closed, observed < cutoff + timedelta(minutes=1)),
    )
    # Truncate before arithmetic: SQLite can round fractional seconds forward.
    if connection.dialect.name == "sqlite":
        observed_minute = cast(func.substr(observed, 15, 2), Integer)
        back = case((closed, 1), else_=observed_minute % width + 1)
        confirmed = (
            func.datetime(func.substr(observed, 1, 16) + ":00", func.printf("-%d minutes", back))
            + ".000000"
        )
    else:
        back = case((closed, 1), else_=func.minute(observed) % width + 1)
        confirmed = func.timestampadd(
            literal_column("MINUTE"), -back, func.date_format(observed, "%Y-%m-%d %H:%i:00")
        )
    return and_(due, contexts.c.planned_until <= confirmed)


def _settle_missing_pod(connection, state, target, start, end, clock):
    day = policy.usage_date(start)
    if day < max(date.fromisoformat(state["start_date"]), policy.workload_start_date(clock)):
        return 0
    return _apply(
        connection,
        {"kind": "pod", "payload_json": target, "window_start": start, "window_end": end},
        summarize_window([], target, start, end),
        clock,
    )


def plan_contexts(engine, *, now=None, limit=1000):
    if not 1 <= limit <= MAX_BATCH:
        raise ValueError("invalid context planning limit")
    with transaction(engine) as connection:
        state, clock = _state(connection, lock=True), database_now(connection, now)
        _admit(state, clock)
        if state.get("pod_collection_enabled") is not True:
            return {"planned": 0}
        # Limit new Pod tasks by real headroom; an empty planning batch must
        # still let the dispatcher publish existing tasks.
        limit = min(limit, policy.ROW_LIMIT - 1 - state["retained_rows"])
        if limit <= 0:
            return {"planned": 0}
        rows = (
            connection.execute(
                select(contexts)
                .where(
                    contexts.c.account_id == policy.ACCOUNT_ID,
                    contexts.c.expires_at > clock,
                    _context_ready_to_plan(connection, clock),
                )
                .order_by(contexts.c.planned_until, contexts.c.id)
                .limit(limit)
            )
            .mappings()
            .all()
        )
        added = settled_rows = processed = 0
        for row in rows:
            if processed == limit:
                break
            cursor, end = minute(row["planned_until"], ceil=True), minute(row["observed_until"])
            if cursor >= end:
                continue
            target = _pod_target(row, state)
            needs_query = target["node_instance_id"] and any(
                target[key] for key in ("cpu_request_cores", "memory_request_bytes")
            )
            while cursor < end and processed < limit:
                width = policy.POD_WINDOW_MINUTES
                boundary = cursor.replace(minute=cursor.minute // width * width) + policy.POD_WINDOW
                stop = min(boundary, end)
                if not row["closed_at"] and boundary > end:
                    break
                if stop + policy.POD_REPORTING_LAG > clock:
                    break
                if needs_query:
                    added += _enqueue(
                        connection, state, target, cursor, stop, clock, context_id=row["id"]
                    )
                else:
                    settled_rows += _settle_missing_pod(connection, state, target, cursor, stop, clock)
                cursor = stop
                processed += 1
            connection.execute(
                contexts.update().where(contexts.c.id == row["id"]).values(planned_until=cursor)
            )
        _finish(connection, state, now, delta=added + settled_rows)
        return {"planned": added}


def _azure_enabled(state):
    if (state.get("provider_contract") != azure.CONTRACT or state.get("enabled") is not True
            or not state.get("lease_epoch")):
        raise AzureCollectionDisabled("Azure utilization is disabled")


def _task_guard(connection, account_id, now, *, lock=False, expected_epoch=None):
    if account_id != azure.ACCOUNT_ID and expected_epoch is not None:
        raise AzureCollectionDisabled("Azure epoch fence cannot be used for another account")
    if account_id == azure.ACCOUNT_ID:
        if lock:
            _lock_ec2(connection, key=AZURE_GUARD)
        state = _state(connection, key=AZURE_GUARD)
        _azure_enabled(state)
        _check_azure_epoch(state, expected_epoch)
        return state, database_now(connection, now)
    if account_id == aws.ACCOUNT_ID:
        if lock:
            _lock_ec2(connection)
        return None, database_now(connection, now)
    if account_id != policy.ACCOUNT_ID:
        raise ValueError("unsupported utilization account")
    state, clock = _state(connection, lock=lock), database_now(connection, now)
    _admit(state, clock)
    return state, clock


def due_tasks(engine, *, now=None, limit=100, account_id=policy.ACCOUNT_ID):
    def read():
        return _due_tasks(engine, now=now, limit=limit, account_id=account_id)
    return _azure_read(read) if account_id == azure.ACCOUNT_ID else read()


def _due_tasks(engine, *, now, limit, account_id):
    if not 1 <= limit <= MAX_BATCH:
        raise ValueError("invalid dispatch limit")
    with engine.connect() as connection:
        _, clock = _task_guard(connection, account_id, now)
        # Missing daily EC2 data can stay absent for the entire replay horizon.
        # Explicit date backfills retry it; the dispatcher only recovers abandoned leases.
        dispatchable = ("pending",) if account_id == aws.ACCOUNT_ID else ("pending", "retry")
        return [
            dict(row)
            for row in connection.execute(
                select(tasks)
                .where(
                    tasks.c.account_id == account_id,
                    tasks.c.due_at <= clock,
                    tasks.c.deadline_at > clock,
                    or_(
                        tasks.c.status.in_(dispatchable),
                        and_(tasks.c.status == "running", tasks.c.lease_until <= clock),
                    ),
                    or_(
                        tasks.c.dispatched_at.is_(None),
                        tasks.c.dispatched_at <= clock - timedelta(minutes=5),
                    ),
                )
                .order_by(tasks.c.due_at, tasks.c.id)
                .limit(limit)
            ).mappings()
        ]


def machine_backfill_tasks(engine, usage_days, *, now=None, limit=100, account_id=policy.ACCOUNT_ID):
    """Read only explicitly selected machine-day checkpoints, independently of Kafka."""
    usage_days = tuple(usage_days)
    def read():
        return _machine_backfill_tasks(engine, usage_days, now=now, limit=limit, account_id=account_id)
    return _azure_read(read) if account_id == azure.ACCOUNT_ID else read()


def _machine_backfill_tasks(engine, usage_days, *, now, limit, account_id):
    if not 1 <= len(usage_days) <= 5 or any(type(day) is not date for day in usage_days):
        raise ValueError("select 1..5 Beijing machine usage days")
    if not 1 <= limit <= MAX_BATCH:
        raise ValueError("bounded machine backfill batch required")
    starts = [policy.day_start(day) for day in sorted(set(usage_days))]
    scope = (
        tasks.c.account_id == account_id,
        tasks.c.kind == "machine",
        or_(*(and_(tasks.c.window_start >= start, tasks.c.window_start < start + timedelta(days=1))
              for start in starts)),
    )
    with engine.connect() as connection:
        state, clock = _task_guard(connection, account_id, now)
        if account_id == aws.ACCOUNT_ID:
            for day in usage_days:
                aws.validate_day(day, now=clock)
            # Full-day tasks have one indexed expiry per day. An empty/mixed unplanned
            # selection is not a successful backfill even if it has no pending work.
            scope += (tasks.c.deadline_at.in_([_ec2_deadline(day) for day in usage_days]),)
            planned = set(connection.execute(select(tasks.c.window_start).distinct().where(*scope)).scalars())
            missing = [str(policy.usage_date(start)) for start in starts if start not in planned]
            if missing:
                raise ValueError("no planned EC2 tasks for usage days: " + ", ".join(missing))
        elif account_id == azure.ACCOUNT_ID:
            profile = state["profile"]
            for day in usage_days:
                azure.validate_day(day, now=clock, replay_days=profile["replay_days"])
            scope += (tasks.c.deadline_at.in_([
                policy.day_start(day) + timedelta(days=profile["replay_days"] + 1) for day in usage_days
            ]),)
            planned = set(connection.execute(select(tasks.c.window_start).distinct().where(*scope)).scalars())
            missing = [str(policy.usage_date(start)) for start in starts if start not in planned]
            if missing:
                raise ValueError("no planned Azure tasks for usage days: " + ", ".join(missing))
        elif any(day >= policy.usage_date(clock) for day in usage_days):
            raise ValueError("machine backfill requires completed Beijing usage days")
        refs = list(connection.execute(select(tasks.c.id).where(
            *scope,
            tasks.c.deadline_at > clock,
            tasks.c.due_at <= clock,
            or_(tasks.c.status.in_(("pending", "retry")),
                and_(tasks.c.status == "running", tasks.c.lease_until <= clock)),
        ).order_by(tasks.c.due_at, tasks.c.id).limit(limit)).scalars())
        status_query = select(tasks.c.status, func.count()).where(*scope).group_by(tasks.c.status)
        if account_id == azure.ACCOUNT_ID:
            # Cold TiDB stats can otherwise scan the retained account history via the due index.
            status_query = status_query.with_hint(tasks, "USE INDEX (ix_utilization_task_expiry)", "mysql")
        statuses = dict(connection.execute(status_query).all())
    return refs, statuses


def mark_dispatched(engine, task_id, *, now=None, account_id=policy.ACCOUNT_ID):
    with transaction(engine) as connection:
        state, clock = _task_guard(connection, account_id, now, lock=True)
        connection.execute(
            tasks.update()
            .where(
                tasks.c.id == task_id,
                tasks.c.account_id == account_id,
                tasks.c.status.in_(("pending", "retry", "running")),
            )
            .values(dispatched_at=clock)
        )
        _finish(connection, state, now)


def task_hints(engine, task_ids):
    """Read immutable grouping fields without acquiring leases; mixed-provider safe."""
    task_ids = tuple(task_ids)
    return _azure_read(lambda: _task_hints(engine, task_ids))


def _task_hints(engine, task_ids):
    with engine.connect() as connection:
        rows = connection.execute(
            select(tasks.c.id, tasks.c.account_id, tasks.c.kind, tasks.c.window_start, tasks.c.window_end,
                   tasks.c.payload_json)
            .where(tasks.c.account_id.in_((policy.ACCOUNT_ID, aws.ACCOUNT_ID, azure.ACCOUNT_ID)), tasks.c.id.in_(task_ids))
        ).mappings()
        return {row["id"]: row for row in rows}


def _task(connection, account_id, task_id):
    return connection.execute(select(tasks).where(
        tasks.c.id == task_id, tasks.c.account_id == account_id,
    )).mappings().first()


def _claim(connection, row, state, clock, now):
    if (not row or row["status"] in TERMINAL or row["due_at"] > clock or row["deadline_at"] <= clock
            or (row["status"] == "running" and row["lease_until"] > clock)):
        return None
    target = _task_target(connection, row, state)
    epoch = state["lease_epoch"] if row["account_id"] == azure.ACCOUNT_ID else ""
    values = {"status": "running", "lease_token": epoch + uuid.uuid4().hex,
              "lease_until": min(row["deadline_at"], clock + timedelta(minutes=5))}
    connection.execute(tasks.update().where(tasks.c.id == row["id"]).values(**values))
    _finish(connection, state, now)
    return {**row, **values, "payload_json": target}


def claim_azure_tasks(engine, task_ids, *, now=None, expected_epoch=None):
    task_ids = tuple(task_ids)
    if any(not isinstance(ref, str) or len(ref) != 64
           or any(char not in "0123456789abcdef" for char in ref) for ref in task_ids):
        raise ValueError("invalid Azure checkpoint reference")
    def operation(connection, guard, scope, clock):
        rows = {row["id"]: row for row in scope["tasks"]}
        machine_ids = set()
        for row in rows.values():
            target = row["payload_json"]
            if (row["kind"] != "machine" or target.get("contract_version") != azure.CONTRACT
                    or target.get("cluster_id") != ""):
                raise ValueError("Azure immutable task contract does not match")
            azure.validate_identity(target["region"], target["machine_id"], target["resource_class"])
            if target["machine_id"] in machine_ids:
                raise ValueError("duplicate Azure machine identity in checkpoint group")
            machine_ids.add(target["machine_id"])
        # A duplicate Kafka reference must not acquire a second token.
        claims = [_claim(connection, rows.pop(ref, None), guard, clock, now) for ref in task_ids]
        return claims, min((row["lease_until"] for row in claims if row), default=None)
    return _azure_transaction(engine, operation, task_ids=task_ids, now=now, expected_epoch=expected_epoch)


def claim_task(engine, task_id, *, now=None, account_id=policy.ACCOUNT_ID, expected_epoch=None):
    if account_id == azure.ACCOUNT_ID:
        return claim_azure_tasks(engine, [task_id], now=now, expected_epoch=expected_epoch)[0]
    with transaction(engine) as connection:
        state, clock = _task_guard(connection, account_id, now, lock=True, expected_epoch=expected_epoch)
        return _claim(connection, _task(connection, account_id, task_id), state, clock, now)


def _apply(connection, task, values, clock):
    target = task["payload_json"]
    machine = task["kind"] == "machine"
    validate_stats(values, machine=machine)
    day = policy.usage_date(task["window_start"])
    minutes = (task["window_end"] - task["window_start"]) // timedelta(minutes=1)
    keys = {"account_id": target["account_id"], "usage_date": day}
    if machine:
        if "intervals" in target:
            minutes = sum((policy.utc_naive(right) - policy.utc_naive(left)) // timedelta(minutes=1)
                          for left, right in target["intervals"])
        samples = [values[f"{metric}_sample_minutes"] for metric in policy.METRICS]
        if max(samples) > minutes:
            raise ValueError("machine samples exceed task window")
        if not any(samples):
            return 0
        # A provider daily point is not a minute total; never mix the two encodings.
        if connection.execute(select(machines.c.id).where(
            machines.c.account_id == target["account_id"], machines.c.usage_date == day,
            or_(machines.c.cpu_sample_minutes == -1, machines.c.memory_sample_minutes == -1),
        ).limit(1)).first() or day.isoformat() in (_state(connection).get("imported_days") or ()):
            raise ValueError("cannot add minutes to an imported machine day")
        table, fields = machines, MACHINE_STATS
        keys.update({k: target[k] for k in ("region", "cluster_id", "machine_id")})
        extra = {"resource_class": target["resource_class"]}
    else:
        if day < policy.workload_start_date(clock):
            raise ValueError("workload day is expired")
        if values["expected_pod_minutes"] != minutes:
            raise ValueError("Pod expected minutes differ from task window")
        table, fields = workloads, WORKLOAD_STATS
        labels = target["labels_json"]
        allowed = _state(connection)["scope"]["labels"]
        if (
            not isinstance(labels, dict)
            or set(labels) - set(allowed)
            or len(json.dumps(labels).encode()) > 8192
            or any(not isinstance(value, str) or not value or len(value) > 512 for value in labels.values())
        ):
            raise ValueError("unbounded/unapproved labels")
        keys["group_key"] = identity(labels)
        extra = {"labels_json": labels}
    predicate = and_(*(table.c[k] == v for k, v in keys.items()))
    previous = connection.execute(select(table).where(predicate)).mappings().first()
    stats = {field: values[field] for field in fields}
    if previous:
        if any(previous[k] != value for k, value in extra.items()):
            raise ValueError("conflicting daily fact snapshot")
        for field, value in stats.items():
            if field.endswith("_peak_percent"):
                stats[field] = max((v for v in (previous[field], value) if v is not None), default=None)
            else:
                stats[field] = previous[field] + value
        connection.execute(table.update().where(predicate).values(**stats))
        return 0
    connection.execute(table.insert().values(**keys, **extra, **stats))
    return 1


def _replace_ec2_cpu(connection, task, values):
    avg = policy.finite(values["cpu_avg_percent"])
    peak = policy.finite(values["cpu_peak_percent"])
    if avg > 100 or avg > peak + 1e-9 or peak > 100:
        raise ValueError("inconsistent EC2 CPU percentages")
    target = task["payload_json"]
    result = connection.execute(machines.update().where(
        machines.c.account_id == aws.ACCOUNT_ID, machines.c.usage_date == policy.usage_date(task["window_start"]),
        machines.c.region == target["region"], machines.c.machine_id == target["machine_id"],
        machines.c.cluster_id == "", machines.c.resource_class == "ec2",
    ).values(cpu_percent_sum=avg, cpu_peak_percent=peak,
             cpu_sample_minutes=target.get("cpu_sample_minutes", 0),
             memory_percent_sum=0, memory_sample_minutes=0, memory_peak_percent=None))
    if result.rowcount != 1:
        raise ValueError("missing billed EC2 fact for task")


def _replace_azure_daily(connection, task, values, old):
    target = task["payload_json"]
    if not old or old["cluster_id"] != "" or old["resource_class"] != target["resource_class"]:
        raise ValueError("missing or incompatible billed Azure fact for task")
    updates, ready = {}, []
    for metric in policy.METRICS:
        if metric == "memory" and not target["memory_supported"]:
            ready.append(True)  # Confirmed unsupported is permanent N/A, not a retryable gap.
            continue
        avg, peak = values.get(f"{metric}_avg_percent"), values.get(f"{metric}_peak_percent")
        if avg is not None or peak is not None:
            avg, peak = policy.finite(avg), policy.finite(peak)
            if avg > peak + 1e-9 or peak > 100:
                raise ValueError("inconsistent Azure daily percentages")
            if old[f"{metric}_peak_percent"] is None:
                updates.update({f"{metric}_percent_sum": avg, f"{metric}_peak_percent": peak})
        ready.append(old[f"{metric}_peak_percent"] is not None or peak is not None)
    if updates:
        # Billing minutes are owned solely by the planner; never restore a leased snapshot.
        connection.execute(machines.update().where(machines.c.id == old["id"]).values(**updates))
    return all(ready)


def _retry_values(row, clock):
    return {"status": "retry", "lease_token": None, "lease_until": None, "dispatched_at": None,
            "due_at": min(row["deadline_at"], clock + policy.RETRY_INTERVAL)}


def settle_azure_tasks(engine, entries, *, now=None, expected_epoch=None):
    """Settle one native group. None values mean source failure; missing pairs remain retryable."""
    entries = {ref: (token, dict(values) if values is not None else None) for ref, (token, values) in entries.items()}
    def operation(connection, guard, scope, clock):
        rows = {row["id"]: row for row in scope["tasks"]}
        facts = {(row["usage_date"], row["region"], row["cluster_id"], row["machine_id"]): row for row in scope["facts"]}
        results, expiries = [], []
        for ref, (token, values) in entries.items():
            row = rows.get(ref)
            if (not row or row["status"] != "running" or row["lease_token"] != token
                    or not (token or "").startswith(guard["lease_epoch"])
                    or clock >= min(row["lease_until"], row["deadline_at"])):
                results.append(False)
                continue
            if values is not None and row["payload_json"].get("contract_version") != azure.CONTRACT:
                raise ValueError("task contract differs from registry")
            done = values is not None and _replace_azure_daily(connection, row, values, facts.get(_azure_fact_key(row)))
            updates = {"status": "done", "lease_token": None, "lease_until": None} if done else _retry_values(row, clock)
            connection.execute(tasks.update().where(tasks.c.id == ref).values(**updates))
            results.append(True if done else "retry")
            expiries.append(min(row["lease_until"], row["deadline_at"]))
        expires_at = min(expiries, default=None)
        if any(values is not None for _, values in entries.values()):
            _azure_commit_check(connection, expires_at, now)  # Reject late results even before the AFTER read.
        return results, expires_at
    return _azure_transaction(engine, operation, task_ids=tuple(entries), now=now, expected_epoch=expected_epoch)


def complete_task(engine, task_id, token, values, *, now=None, account_id=policy.ACCOUNT_ID):
    """Settle atomically: True=done, False=fenced, 'retry'=saved Azure partial pair."""
    values = dict(values)
    if account_id == azure.ACCOUNT_ID:
        return settle_azure_tasks(engine, {task_id: (token, values)}, now=now)[0]
    with transaction(engine) as connection:
        state, clock = _task_guard(connection, account_id, now, lock=True)
        row = _task(connection, account_id, task_id)
        if (
            not row
            or row["status"] != "running"
            or row["lease_token"] != token
            or clock >= row["lease_until"]
            or clock >= row["deadline_at"]
        ):
            return False
        expected = EC2_CONTRACT if account_id == aws.ACCOUNT_ID else _contract_version(state, row["kind"])
        if row["payload_json"].get("contract_version") != expected:
            raise ValueError("task contract differs from registry")
        if account_id == aws.ACCOUNT_ID:
            _replace_ec2_cpu(connection, row, values)
            delta = 0  # The planner already seeded the fact.
        else:
            target = _task_target(connection, row, state)
            delta = _apply(connection, {**row, "payload_json": target}, values, clock)
        connection.execute(
            tasks.update()
            .where(tasks.c.id == task_id)
            .values(status="done", lease_token=None, lease_until=None)
        )
        _finish(connection, state, now, delta=delta)
        if database_now(connection, now) >= min(row["lease_until"], row["deadline_at"]):
            raise ValueError("task lease/deadline passed during result commit")
        return True


def fail_task(engine, task_id, token, *, now=None, account_id=policy.ACCOUNT_ID):
    if account_id == azure.ACCOUNT_ID:
        return bool(settle_azure_tasks(engine, {task_id: (token, None)}, now=now)[0])
    with transaction(engine) as connection:
        state, clock = _task_guard(connection, account_id, now, lock=True)
        row = _task(connection, account_id, task_id)
        if (
            not row
            or row["status"] != "running"
            or row["lease_token"] != token
            or clock >= row["lease_until"]
        ):
            return False
        # Only maintenance settles expired tasks; retries never change the deadline.
        connection.execute(tasks.update().where(tasks.c.id == task_id).values(**_retry_values(row, clock)))
        _finish(connection, state, now)
        return True


def _bytes(connection):
    names = [t.name for t in TABLES]
    if connection.dialect.name == "sqlite":
        total = 0
        for name in names:
            total += connection.execute(
                text(
                    "SELECT COALESCE(SUM(pgsize),0) FROM dbstat WHERE name IN "
                    "(SELECT name FROM sqlite_master WHERE tbl_name=:name)"
                ),
                {"name": name},
            ).scalar_one()
        return int(total)
    placeholders = ",".join(f":t{i}" for i in range(len(names)))
    row = (
        connection.execute(
            text(
                "SELECT COUNT(*) AS n, COUNT(DATA_LENGTH+INDEX_LENGTH) AS measured, "
                "SUM(DATA_LENGTH+INDEX_LENGTH) AS size FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
                f"AND TABLE_NAME IN ({placeholders})"
            ),
            {f"t{i}": name for i, name in enumerate(names)},
        )
        .mappings()
        .one()
    )
    if row["n"] != len(names) or row["measured"] != len(names):
        raise ValueError("complete table and index byte statistics required")
    return int(row["size"])


def maintain_azure(engine, *, now=None, dry_run=False, round_id=None, round_action=None,
                   retention_seconds=None, round_batch_size=100):
    """Bounded cleanup; durable evidence maintenance is explicit, never TTL-enabled."""
    if round_id is not None or round_action is not None or retention_seconds is not None:
        from cost_insight.utilization.azure_rounds import Rounds
        if round_id is None or round_action not in ("recover", "retire", "gc") or dry_run:
            raise ValueError("explicit round/action required; evidence maintenance does not support dry-run")
        if retention_seconds is not None and round_action != "retire":
            raise ValueError("retention is only set during explicit retirement")
        rounds = Rounds(engine, None, now=now)
        rounds.key(round_id)
        if round_action == "recover":
            return {"round_id": round_id, "recovered": rounds.recover(round_id, round_batch_size)}
        if round_action == "retire":
            return {"round_id": round_id, **rounds.retire(round_id, retention_seconds)}
        return {"round_id": round_id, **rounds.gc(round_id, round_batch_size)}
    with (engine.connect() if dry_run else transaction(engine)) as connection:
        if not dry_run:
            _lock_ec2(connection, key=AZURE_GUARD)
        clock = database_now(connection, now)
        scope = (tasks.c.account_id == azure.ACCOUNT_ID, tasks.c.kind == "machine",
                 tasks.c.deadline_at <= clock)
        expiring = list(connection.execute(select(tasks.c.id).where(
            *scope, tasks.c.status.notin_(TERMINAL),
        ).order_by(tasks.c.deadline_at, tasks.c.id).limit(MAX_BATCH)).scalars())
        first = policy.day_start(policy.usage_date(clock) - timedelta(days=90))
        deletable = list(connection.execute(select(tasks.c.id).where(
            *scope, tasks.c.status.in_(TERMINAL), tasks.c.window_start < first,
        ).order_by(tasks.c.deadline_at, tasks.c.id).limit(MAX_BATCH - len(expiring))).scalars())
        if dry_run:
            return {"dry_run": True, "expiring": len(expiring), "deletable": len(deletable)}
        if expiring:
            connection.execute(tasks.update().where(*scope, tasks.c.id.in_(expiring)).values(
                status="expired", lease_token=None, lease_until=None))
        if deletable:
            connection.execute(tasks.delete().where(*scope, tasks.c.id.in_(deletable)))
        return {"expired": len(expiring), "deleted": len(deletable)}


def maintain_ec2(engine, *, now=None, dry_run=False):
    """Prune one bounded batch of unreplayable EC2 checkpoints; keep daily facts."""
    with (engine.connect() if dry_run else transaction(engine)) as connection:
        _, clock = _task_guard(connection, aws.ACCOUNT_ID, now, lock=not dry_run)
        first = policy.day_start(policy.usage_date(clock) - timedelta(days=364))
        scope = (tasks.c.account_id == aws.ACCOUNT_ID, tasks.c.kind == "machine",
                 tasks.c.deadline_at <= clock, tasks.c.window_start < first)
        ids = list(connection.execute(select(tasks.c.id).where(*scope)
                   .order_by(tasks.c.deadline_at, tasks.c.id).limit(MAX_BATCH)).scalars())
        if dry_run:
            return {"dry_run": True, "candidates": len(ids)}
        if ids:
            connection.execute(tasks.delete().where(*scope, tasks.c.id.in_(ids)))
        return {"deleted": len(ids)}


def maintain(engine, *, now=None, dry_run=False, batch_size=1000, max_rows=50000, max_seconds=300):
    if not 1 <= batch_size <= 1000 or not 1 <= max_rows <= 50000 or not 0 < max_seconds <= 300:
        raise ValueError("invalid maintenance budget")
    if dry_run:
        return {"dry_run": True, "state": load_state(engine)}
    started, deleted, context_cursor = time.monotonic(), 0, 0
    with transaction(engine) as connection:
        state, clock = _state(connection, lock=True), database_now(connection, now)
        if state.get("version") != policy.GUARD_VERSION:
            raise ValueError("configure V3 before maintenance")
    # A successful ended Pod's work is removed immediately, not retained for weeks.
    while deleted < max_rows and time.monotonic() - started < max_seconds:
        with transaction(engine) as connection:
            state, clock = _state(connection, lock=True), database_now(connection, now)
            stop_at = state.get("pod_stop_at") if not state.get("pod_collection_enabled") else None
            stopped = policy.utc_naive(stop_at) if stop_at is not None else None
            retained_from = policy.workload_start_date(clock)
            rows = (
                connection.execute(
                    select(contexts)
                    .where(
                        contexts.c.account_id == policy.ACCOUNT_ID,
                        or_(
                            stopped is not None,
                            contexts.c.closed_at.is_not(None),
                            contexts.c.observed_until <= clock - timedelta(minutes=15),
                        ),
                        contexts.c.id > context_cursor,
                    )
                    .order_by(contexts.c.id)
                    .limit(batch_size)
                )
                .mappings()
                .all()
            )
            if rows:
                context_cursor = rows[-1]["id"]
            # Close interrupted watcher intervals in the same bounded keyset batches.
            orphan_ids = [row["id"] for row in rows if row["closed_at"] is None]
            if orphan_ids:
                confirmed = contexts.c.observed_until
                if stopped is not None:
                    confirmed = case((confirmed > stopped, stopped), else_=confirmed)
                connection.execute(
                    contexts.update().where(contexts.c.id.in_(orphan_ids))
                    .values(closed_at=confirmed, observed_until=confirmed)
                )
            removable, finalized = [], 0
            for row in rows:
                planned_until = row["planned_until"]
                end = minute(min(row["observed_until"], stopped) if stopped else row["observed_until"])
                if (stopped is not None or row["expires_at"] <= clock) and finalized < batch_size:
                    # A stopped or expired context cannot return to the planner.
                    # Settle only its unplanned tail even while admission is paused.
                    cursor = minute(planned_until, ceil=True)
                    target = _pod_target(row, state)
                    while cursor < end and finalized < batch_size:
                        width = policy.POD_WINDOW_MINUTES
                        boundary = cursor.replace(minute=cursor.minute // width * width) + policy.POD_WINDOW
                        stop = min(boundary, end)
                        state["retained_rows"] += _settle_missing_pod(
                            connection, state, target, cursor, stop, clock
                        )
                        cursor = stop
                        finalized += 1
                    planned_until = cursor
                    connection.execute(
                        contexts.update()
                        .where(contexts.c.id == row["id"])
                        .values(planned_until=planned_until)
                    )
                has_pending = connection.execute(
                    select(tasks.c.id)
                    .where(
                        tasks.c.context_id == row["id"], tasks.c.status.notin_(TERMINAL)
                    )
                    .limit(1)
                ).first()
                if not has_pending and minute(planned_until, ceil=True) >= end:
                    removable.append(row["id"])
            # A failed Pod window still contributes its confirmed population.
            expiring = (
                connection.execute(
                    select(tasks)
                    .where(
                        tasks.c.account_id == policy.ACCOUNT_ID,
                        tasks.c.deadline_at <= clock,
                        tasks.c.status.notin_(TERMINAL),
                    )
                    .order_by(tasks.c.deadline_at)
                    .limit(batch_size)
                )
                .mappings()
                .all()
            )
            for task in expiring:
                if (
                    task["kind"] == "pod"
                    and policy.usage_date(task["window_start"]) >= retained_from
                ):
                    target = _task_target(connection, task, state)
                    missing = summarize_window([], target, task["window_start"], task["window_end"])
                    state["retained_rows"] += _apply(
                        connection, {**task, "payload_json": target}, missing, clock
                    )
                connection.execute(
                    tasks.update()
                    .where(tasks.c.id == task["id"])
                    .values(status="expired", lease_token=None, lease_until=None)
                )
            # Generic expiry sweep; machine facts are deliberately not here.
            targets = [
                (
                    tasks,
                    and_(tasks.c.deadline_at <= clock, tasks.c.status.in_(TERMINAL)),
                ),
                (workloads, workloads.c.usage_date < retained_from),
            ]
            changed = 0
            for table, predicate in targets:
                budget = min(batch_size, max_rows - deleted - changed)
                if budget <= 0:
                    break
                keys = tuple(table.primary_key.columns)
                selected = connection.execute(
                    select(*keys).where(table.c.account_id == policy.ACCOUNT_ID, predicate)
                    .order_by(*keys).limit(budget)
                ).all()
                if selected:
                    match = (keys[0].in_([row[0] for row in selected]) if len(keys) == 1
                             else tuple_(*keys).in_(selected))
                    changed += connection.execute(
                        table.delete().where(match, table.c.account_id == policy.ACCOUNT_ID)
                    ).rowcount
            for ctx_id in removable:
                budget = min(batch_size, max_rows - deleted - changed)
                if budget <= 0:
                    break
                ids = (
                    connection.execute(
                        select(tasks.c.id)
                        .where(
                            tasks.c.account_id == policy.ACCOUNT_ID,
                            tasks.c.context_id == ctx_id,
                            tasks.c.status.in_(TERMINAL),
                        )
                        .limit(budget)
                    )
                    .scalars()
                    .all()
                )
                if ids:
                    changed += connection.execute(
                        tasks.delete().where(tasks.c.id.in_(ids))
                    ).rowcount
                if (
                    changed < max_rows - deleted
                    and not connection.execute(
                        select(tasks.c.id).where(tasks.c.context_id == ctx_id).limit(1)
                    ).first()
                ):
                    changed += connection.execute(
                        contexts.delete().where(
                            contexts.c.id == ctx_id, contexts.c.account_id == policy.ACCOUNT_ID
                        )
                    ).rowcount
            state["retained_rows"] = max(0, state.get("retained_rows", 0) - changed)
            _save(connection, state)
        deleted += changed
        if not changed and not rows:
            break
    with transaction(engine) as connection:
        state, clock = _state(connection, lock=True), database_now(connection, now)
        count = sum(
            connection.execute(
                select(func.count()).select_from(
                    select(table.c.account_id)
                    .where(table.c.account_id == policy.ACCOUNT_ID)
                    .limit(policy.ROW_LIMIT + 1)
                    .subquery()
                )
            ).scalar_one()
            for table in TABLES
        )
        try:
            size = _bytes(connection)
        except ValueError:  # Known incomplete measurements must invalidate old healthy evidence.
            size = None
        except DBAPIError as error:
            if error.connection_invalidated:
                raise  # A lost DB connection cannot persist guard state in this transaction.
            size = None
        overdue = []
        for expiry in (contexts.c.expires_at, tasks.c.deadline_at):
            earliest = connection.execute(
                select(func.min(expiry)).where(
                    expiry.table.c.account_id == policy.ACCOUNT_ID, expiry <= clock
                )
            ).scalar()
            if earliest is not None:
                overdue.append(earliest)
        oldest_workload = connection.execute(select(func.min(workloads.c.usage_date)).where(
            workloads.c.account_id == policy.ACCOUNT_ID,
            workloads.c.usage_date < policy.workload_start_date(clock),
        )).scalar()
        if oldest_workload is not None:
            overdue.append(policy.expires_at(oldest_workload))
        oldest = min(overdue, default=None)
        if (
            not state.get("pod_collection_enabled") and "pod" in state["contracts"]
            and not _pod_work_remaining(connection)
        ):
            del state["contracts"]["pod"]
            state.pop("pod_contract_version", None)
        recovering = state.get("paused") and "maintenance_uninitialized" not in state.get(
            "pause_reasons", []
        )
        reasons = []
        if count >= (policy.ROW_WARNING if recovering else policy.ROW_LIMIT):
            reasons.append("row_budget")
        if size is None:
            reasons.append("bytes_unreliable")
        elif size >= (policy.BYTE_WARNING if recovering else policy.BYTE_LIMIT):
            reasons.append("byte_budget")
        if oldest is not None and (recovering or clock - oldest > timedelta(hours=4)):
            reasons.append("cleanup_backlog")
        hard = bool(reasons)
        state.update(
            retained_rows=count,
            counts_reliable=True,
            observed_bytes=size,
            bytes_observed_at=clock.isoformat() if size is not None else None,
            maintenance_at=clock.isoformat(),
            paused=hard,
            pause_reasons=reasons,
        )
        _save(connection, state)
        return {
            "deleted": deleted,
            "retained_rows": count,
            "paused": hard,
            "warnings": policy.health(state, clock)["warnings"],
        }
