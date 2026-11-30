"""V3 durable outbox/checkpoints and small guarded transactions; no network I/O.

A task's result, daily contribution and done transition commit together. Kafka is
at-least-once transport only. There are no weekly or fixed repo/Job rollup rows.
"""

import json
import re
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, date, timedelta

from sqlalchemy import Integer, and_, case, cast, func, literal_column, or_, select, text, tuple_
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError

from cost_insight.jobs.state_store import checkpoint_job_watermark
from cost_insight.utilization import aws, policy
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
MAX_TENCENT_DAILY_MACHINES = 5000
MACHINE_FIELDS = ("region", "cluster_id", "machine_id", "resource_class")
TERMINAL = ("done", "expired")
EC2_CONTRACT = "cloudwatch-ec2-cpu-daily-average-maximum-v1"
EC2_GUARD = f"utilization:aws-ec2:{aws.ACCOUNT_ID}"  # Reuse the original billing watermark.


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
        raise ValueError("utilization disabled/unhealthy: " + ",".join(health["reasons"]))


def _finish(connection, state, now=None, *, delta=0):
    if state is None:  # EC2 task operations do not share the Tencent admission budget.
        return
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


def _uncovered_machine_intervals(connection, payload, requested):
    sealed, superseded = [], []
    for task_id, status, start, end, snapshot in _machine_checkpoints(
        connection, payload, requested[0][0], requested[-1][1]
    ):
        stored = snapshot.get("intervals")
        intervals = [tuple(map(policy.utc_naive, bounds)) for bounds in stored] if stored else [(start, end)]
        for left, right in intervals:
            if not any(first < right and left < stop for first, stop in requested):
                continue
            if (
                {key: value for key, value in snapshot.items() if key != "intervals"} != payload
                or not any(first <= left < right <= stop for first, stop in requested)
            ):
                raise ValueError("overlapping task windows require explicit repair, never double-add")
            if stored is None and status not in TERMINAL:
                # A legacy worker cannot commit after this checkpoint is removed
                # under the same guard used to fence writes. Kafka refs become no-ops.
                superseded.append(task_id)
            else:
                sealed.append((left, right))
    remaining = []
    sealed.sort()
    for left, right in requested:
        cursor = left
        for first, stop in sealed:
            if stop <= cursor or first >= right:
                continue
            if cursor < first:
                remaining.append((cursor, first))
            cursor = stop
        if cursor < right:
            remaining.append((cursor, right))
    return remaining, superseded


def _enqueue(connection, state, target, start, end, clock, *, context_id=None, machine_intervals=None):
    start, end = policy.utc_naive(start), policy.utc_naive(end)
    if (
        start != minute(start)
        or end != minute(end)
        or not start < end
        or (machine_intervals is None and end - start > timedelta(minutes=30))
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
    superseded = []
    if machine_intervals is not None:
        intervals, superseded = _uncovered_machine_intervals(connection, payload, machine_intervals)
        if not intervals:
            return 0
        start, end = intervals[0][0], intervals[-1][1]
        payload["intervals"] = [[left.isoformat(), right.isoformat()] for left, right in intervals]
        key = identity(*selector, payload["intervals"], contract)
    else:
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
    if superseded:
        connection.execute(tasks.delete().where(tasks.c.id.in_(superseded)))
        state["retained_rows"] = max(0, state["retained_rows"] - len(superseded))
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


def _lock_ec2(connection):
    # First writer initializes the lock lazily; never reset a pre-cutover watermark.
    conflict = ("ON CONFLICT(job_name) DO NOTHING" if connection.dialect.name == "sqlite"
                else "ON DUPLICATE KEY UPDATE job_name=job_name")
    connection.execute(text("INSERT INTO cost_job_state (job_name,watermark_json) VALUES (:key,'{}') "
                            + conflict), {"key": EC2_GUARD})
    if connection.dialect.name != "sqlite":
        connection.execute(text("SELECT 1 FROM cost_job_state WHERE job_name=:key FOR UPDATE"),
                           {"key": EC2_GUARD}).scalar_one()


def _ec2_deadline(day):
    return policy.day_start(day + timedelta(days=365))


def plan_ec2_day(engine, day, snapshot, *, now=None):
    """Seed the billed population and its per-instance outbox in the same transaction."""
    if snapshot["account_id"] != aws.ACCOUNT_ID or snapshot["usage_date"] != day.isoformat():
        raise ValueError("EC2 inventory belongs to another account or usage day")
    instances = {(i["region"], i["instance_id"]) for i in snapshot["instances"]}
    if not 1 <= len(instances) <= aws.MAX_CANDIDATES:
        raise ValueError("invalid EC2 inventory size")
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
        existing = set(connection.execute(select(machines.c.region, machines.c.machine_id).where(
            machines.c.account_id == aws.ACCOUNT_ID, machines.c.usage_date == day,
            machines.c.resource_class == "ec2", machines.c.cluster_id == "",
        ).limit(aws.MAX_CANDIDATES + 1)))
        if existing - instances:
            raise ValueError("AWS EC2 billing would remove known instances")
        deadline_at = _ec2_deadline(day)
        planned = set(connection.execute(select(tasks.c.id).where(
            tasks.c.account_id == aws.ACCOUNT_ID, tasks.c.kind == "machine",
            tasks.c.deadline_at == deadline_at, tasks.c.window_start == start,
        ).limit(aws.MAX_CANDIDATES + 1)).scalars())
        fact_rows, task_rows = [], []
        for region, instance in sorted(instances):
            fields = {"region": region, "cluster_id": "", "machine_id": instance, "resource_class": "ec2"}
            key = identity("machine", aws.ACCOUNT_ID, region, "", instance, str(day), EC2_CONTRACT)
            # Only a successful remeasurement may replace a legacy weighted fact.
            if (region, instance) not in existing:
                if key in planned:
                    raise ValueError("missing billed EC2 fact for existing checkpoint; repair before replay")
                fact_rows.append({**fields, "account_id": aws.ACCOUNT_ID, "usage_date": day,
                                  **{k: None if k.endswith("_peak_percent") else 0 for k in MACHINE_STATS}})
            if key in planned:
                planned.remove(key)
                continue
            task_rows.append({"id": key, "account_id": aws.ACCOUNT_ID, "kind": "machine",
                              "payload_json": {**fields, "contract_version": EC2_CONTRACT},
                              "window_start": start, "window_end": end, "due_at": clock,
                              "deadline_at": deadline_at, "status": "pending"})
        if planned:
            raise ValueError("AWS EC2 billing would remove previously planned instances")
        for table, rows in ((machines, fact_rows), (tasks, task_rows)):
            for i in range(0, len(rows), MAX_BATCH):
                connection.execute(table.insert(), rows[i:i + MAX_BATCH])
        first = (policy.usage_date(clock) - timedelta(days=364)).isoformat()
        cursors = {k: v for k, v in cursors.items() if k >= first}
        checkpoint_job_watermark(connection, EC2_GUARD, {**cursors, str(day): latest})
        return {"usage_date": str(day), "candidates": len(instances), "planned": len(task_rows)}


def validate_tencent_machine_day(day, state, clock):
    today = policy.usage_date(clock)
    oldest = max(date.fromisoformat(state["start_date"]), today - timedelta(days=364))
    if type(day) is not date or not oldest <= day < today:
        raise ValueError("expected a completed Beijing usage day within the configured history")


def replace_tencent_machine_day(engine, day, targets, averages, *, now=None):
    """Replace only native averages, then reconcile the entire billed day before commit."""
    if not 1 <= len(targets) <= MAX_TENCENT_DAILY_MACHINES or len(targets) != len(averages):
        raise ValueError("expected 1..5000 billed machines and matching daily averages")
    keys = MACHINE_FIELDS[:3]
    native = ("cpu_daily_avg_percent", "memory_daily_avg_percent", "tencent_daily_imported")
    with transaction(engine) as connection:
        state, clock = _state(connection, lock=True), database_now(connection, now)
        _admit(state, clock)
        validate_tencent_machine_day(day, state, clock)
        scope = state["scope"]
        expected = {}
        for target in targets:
            key = tuple(target[k] for k in keys)
            region, cluster, entity = key
            cls = target["resource_class"]
            if (
                target.get("kind", "machine") != "machine"
                or target.get("account_id", policy.ACCOUNT_ID) != policy.ACCOUNT_ID
                or region not in scope["regions"]
                or not isinstance(entity, str) or not 1 <= len(entity) <= 255
                or not ((cls == "cvm" and cluster == "" and re.fullmatch(r"ins-[a-z0-9-]+", entity))
                        or (cls == "tke_native" and cluster == scope["cluster_id"]
                            and region == scope["cluster_region"] and re.fullmatch(r"np-[a-z0-9-]+", entity)))
            ):
                raise ValueError("invalid billed machine identity or source scope")
            if key in expected or key not in averages or averages[key].keys() != set(policy.METRICS):
                raise ValueError("conflicting billed machine or mismatched daily source keys")
            cpu, memory = (policy.finite(averages[key][m], nullable=True) for m in policy.METRICS)
            if any(value is not None and value > 100 for value in (cpu, memory)):
                raise ValueError("machine utilization percent outside 0..100")
            expected[key] = (cls, cpu, memory, True)

        day_rows = select(
            *(machines.c[k] for k in (*MACHINE_FIELDS, *native[:2])),
            cast(machines.c.tencent_daily_imported, Integer),  # require exactly 1, not any truthy TINYINT
        ).where(
            machines.c.account_id == policy.ACCOUNT_ID, machines.c.usage_date == day,
        ).limit(MAX_TENCENT_DAILY_MACHINES + 1)

        def read_day():
            return {row[:3]: row[3:] for row in connection.execute(day_rows)}

        existing = read_day()
        if existing.keys() - expected.keys() or any(
            values[0] != expected[k][0] for k, values in existing.items()
        ):
            raise ValueError("billing would remove or reclassify a known Tencent machine; check BillDays")
        delta = len(expected) - len(existing)
        _admit(state, clock, delta=delta)
        # Use multi-value INSERT, not an executemany UPDATE (one round trip per machine in PyMySQL).
        empty_stats = {k: None if k.endswith("_peak_percent") else 0 for k in MACHINE_STATS}
        rows = [
            {**dict(zip(keys, key, strict=True)), "account_id": policy.ACCOUNT_ID, "usage_date": day,
             "resource_class": values[0], **dict(zip(native, values[1:], strict=True)), **empty_stats}
            for key, values in expected.items() if existing.get(key) != values
        ]
        for i in range(0, len(rows), MAX_BATCH):
            batch = rows[i:i + MAX_BATCH]
            if connection.dialect.name == "sqlite":
                stmt = sqlite_insert(machines).values(batch)
                stmt = stmt.on_conflict_do_update(set_={k: stmt.excluded[k] for k in native})
            else:
                stmt = mysql_insert(machines).values(batch)
                stmt = stmt.on_duplicate_key_update(**{k: stmt.inserted[k] for k in native})
            connection.execute(stmt)
        if read_day() != expected:
            raise ValueError("Tencent machine day read-back differs from billed keys or native averages")
        _finish(connection, state, now, delta=delta)


def seed_billed_machines(engine, day, targets, *, now=None):
    """Publish the billed inventory even when no measured minutes are available."""
    with transaction(engine) as connection:
        state, clock = _state(connection, lock=True), database_now(connection, now)
        _admit(state, clock)
        keys = ("region", "cluster_id", "machine_id")
        existing = {tuple(row[k] for k in keys): row["resource_class"] for row in connection.execute(
            select(*(machines.c[k] for k in keys), machines.c.resource_class).where(
                machines.c.account_id == policy.ACCOUNT_ID, machines.c.usage_date == day,
            )
        ).mappings()}
        pending = []
        for target in targets:
            identity = tuple(target[k] for k in keys)
            cls = target["resource_class"]
            if identity in existing:
                if existing[identity] != cls:
                    raise ValueError("conflicting billed machine identity")
                continue
            existing[identity] = cls
            pending.append({"account_id": policy.ACCOUNT_ID, "usage_date": day,
                            "resource_class": cls, **dict(zip(keys, identity, strict=True)),
                            **{field: None if field.endswith("_peak_percent") else 0 for field in MACHINE_STATS}})
        _admit(state, clock, delta=len(pending))
        for i in range(0, len(pending), MAX_BATCH):
            connection.execute(machines.insert(), pending[i:i+MAX_BATCH])
        _finish(connection, state, now, delta=len(pending))
        return len(pending)


def enqueue_machine_day(engine, target, intervals, *, now=None, dry_run=False):
    if target["kind"] != "machine" or not 1 <= len(intervals) <= 720:
        raise ValueError("bounded machine-day intervals required")
    previous_end = None
    for left, right in intervals:
        if (
            left != minute(left) or right != minute(right) or left >= right
            or (previous_end is not None and previous_end >= left)
        ):
            raise ValueError("machine-day intervals must be disjoint, ordered and minute-aligned")
        previous_end = right
    if dry_run:
        return {"dry_run": True, "planned": 1}
    with transaction(engine) as connection:
        state, clock = _state(connection, lock=True), database_now(connection, now)
        _admit(state, clock)
        added = _enqueue(connection, state, target, intervals[0][0], previous_end, clock,
                         machine_intervals=intervals)
        _finish(connection, state, now, delta=added)
        return {"planned": added}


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


def _task_guard(connection, account_id, now, *, lock=False):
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
        _, clock = _task_guard(connection, account_id, now)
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
        elif any(day >= policy.usage_date(clock) for day in usage_days):
            raise ValueError("machine backfill requires completed Beijing usage days")
        refs = list(connection.execute(select(tasks.c.id).where(
            *scope,
            tasks.c.deadline_at > clock,
            tasks.c.due_at <= clock,
            or_(tasks.c.status.in_(("pending", "retry")),
                and_(tasks.c.status == "running", tasks.c.lease_until <= clock)),
        ).order_by(tasks.c.due_at, tasks.c.id).limit(limit)).scalars())
        statuses = dict(connection.execute(select(tasks.c.status, func.count()).where(*scope)
                                             .group_by(tasks.c.status)).all())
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
    """Read immutable grouping fields without acquiring leases."""
    with engine.connect() as connection:
        rows = connection.execute(
            select(tasks.c.id, tasks.c.account_id, tasks.c.kind, tasks.c.window_start, tasks.c.window_end,
                   tasks.c.payload_json)
            .where(tasks.c.account_id.in_((policy.ACCOUNT_ID, aws.ACCOUNT_ID)), tasks.c.id.in_(task_ids))
        ).mappings()
        return {row["id"]: row for row in rows}


def _task(connection, account_id, task_id):
    return connection.execute(select(tasks).where(
        tasks.c.id == task_id, tasks.c.account_id == account_id,
    )).mappings().first()


def claim_task(engine, task_id, *, now=None, account_id=policy.ACCOUNT_ID):
    with transaction(engine) as connection:
        state, clock = _task_guard(connection, account_id, now, lock=True)
        row = _task(connection, account_id, task_id)
        if (
            not row
            or row["status"] in TERMINAL
            or row["due_at"] > clock
            or row["deadline_at"] <= clock
            or (row["status"] == "running" and row["lease_until"] > clock)
        ):
            return None
        target = _task_target(connection, row, state)
        values = {
            "status": "running",
            "lease_token": uuid.uuid4().hex,
            "lease_until": min(row["deadline_at"], clock + timedelta(minutes=5)),
        }
        connection.execute(tasks.update().where(tasks.c.id == task_id).values(**values))
        _finish(connection, state, now)
        return {**dict(row), **values, "payload_json": target}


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
    # Legacy minute collection needs no native daily columns, including before migration 032.
    previous = connection.execute(
        select(*(table.c[k] for k in (*extra, *fields))).where(predicate)
    ).mappings().first()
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
    ).values(cpu_percent_sum=avg, cpu_peak_percent=peak, cpu_sample_minutes=0,
             memory_percent_sum=0, memory_sample_minutes=0, memory_peak_percent=None))
    if result.rowcount != 1:
        raise ValueError("missing billed EC2 fact for task")


def complete_task(engine, task_id, token, values, *, now=None, account_id=policy.ACCOUNT_ID):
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
        # Last decision under the guard, after all writes. If either fence has
        # passed, rollback both the contribution and its completion checkpoint.
        if database_now(connection, now) >= min(row["lease_until"], row["deadline_at"]):
            raise ValueError("task lease/deadline passed during result commit")
        return True


def fail_task(engine, task_id, token, *, now=None, account_id=policy.ACCOUNT_ID):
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
        connection.execute(
            tasks.update()
            .where(tasks.c.id == task_id)
            .values(
                status="retry",
                lease_token=None,
                lease_until=None,
                dispatched_at=None,
                due_at=min(row["deadline_at"], clock + policy.RETRY_INTERVAL),
            )
        )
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
