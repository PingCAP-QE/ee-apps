"""Billing planners and shared utilization workers. Task timers live in the database."""

import json
import logging
from collections import Counter
from datetime import date, timedelta

from cost_insight.utilization import aws, policy, store
from cost_insight.utilization.aggregate import minute, summarize_window
from cost_insight.utilization.contracts import contract_semantics
from cost_insight.utilization.tencent import (
    MACHINE_BILLING_PRODUCTS,
    PodBatchResponseError,
    SourceReplayExpired,
    TencentReader,
)

LOG = logging.getLogger(__name__)
MAX_BILL_DAYS = 8


def _ready(engine, profile, now=None):
    state = store.load_state(engine)
    registered = contract_semantics(state.get("contracts", {}))
    supplied = contract_semantics(profile["contracts"])
    if (
        state.get("version") != policy.GUARD_VERSION
        or state.get("contract_version") != profile.get("contract_version")
        or any(registered.get(kind) != supplied.get(kind) for kind in ("cvm", "tke_native"))
    ):
        raise ValueError("configure the exact V3 machine profile before collection")
    if state.get("pod_collection_enabled") and (
        state.get("pod_contract_version") != profile.get("pod_contract_version")
        or not supplied.get("pod")
        or registered.get("pod") != supplied["pod"]
    ):
        raise ValueError("configure the exact V3 Pod profile before collection")
    with engine.connect() as connection:
        clock = store.database_now(connection, now)
    return state, clock


def sync_machine_daily(engine, profile, *, usage_day=None, bill_days=None, dry_run=False, now=None, reader=None):
    """Import one completed Beijing usage day directly; no minute reads, tasks or Kafka."""
    state, clock = _ready(engine, profile, now)
    if not dry_run:
        store._admit(state, clock)
    today = policy.usage_date(clock)
    if usage_day is None and bill_days:
        raise ValueError("--bill-day requires an explicit --usage-day")
    day = today - timedelta(days=3) if usage_day is None else usage_day
    if not max(today - timedelta(days=364), date.fromisoformat(state["start_date"])) <= day < today:
        raise ValueError("expected a completed Beijing usage day within the configured history")
    one_day = timedelta(days=1)
    partitions = {day - one_day, day, day + one_day, *(bill_days or ())}
    if len(partitions) > MAX_BILL_DAYS or any(
        type(p) is not date or not date(1970, 1, 1) <= p <= today for p in partitions
    ):
        raise ValueError(f"expected at most {MAX_BILL_DAYS} valid Beijing BillDays through today")

    reader = reader or TencentReader(profile)
    reader.verify_account()
    left, right = policy.day_start(day), policy.day_start(day + one_day)
    billed = {}
    for partition in sorted(partitions):
        for row in reader.billing_candidates(partition, merge=False):
            # Even a sub-minute bill proves membership, not a fraction/weight of the day point.
            if row["observed_from"] < right and row["observed_until"] > left:
                key = (row["region"], row["cluster_id"], row["machine_id"])
                billed[key] = {**row, "kind": "machine", "account_id": policy.ACCOUNT_ID}
    if not 1 <= len(billed) <= 5000:
        raise ValueError("empty or over-limit machine inventory; verify BillDay coverage before retrying")
    averages = reader.machine_daily(day, list(billed.values()))
    if averages.keys() != billed.keys():
        raise ValueError("daily source result does not account for every billed identity")
    observed = {metric: sum(row[metric] is not None for row in averages.values()) for metric in policy.METRICS}
    if not any(observed.values()):
        raise ValueError(f"Tencent Monitor returned no CPU or memory readings for {len(billed)} billed machines on {day}")
    if not dry_run:
        store.replace_tencent_machine_day(engine, day, billed, averages, now=now)
    return {"usage_date": str(day), "timezone": "Asia/Shanghai", "account_id": policy.ACCOUNT_ID,
            "bill_days": [str(p) for p in sorted(partitions)], "billed_machines": len(billed),
            "observed": observed, "missing": {m: len(billed) - n for m, n in observed.items()},
            "verified_rows": 0 if dry_run else len(billed), "dry_run": dry_run}


def _first_open_machine_day(state, kind, clock, oldest):
    horizons = []
    retained_seconds = (clock - policy.day_start(oldest)).total_seconds()
    for entry in state["contracts"][kind].values():
        policy.validate_source_window(entry)
        horizons.append(entry["verified_horizon_seconds"] - entry.get("safety_margin_seconds", 0))
    horizon = min(horizons)
    if horizon > retained_seconds:
        return policy.day_start(oldest)
    # Match the store fence: once any early checkpoint could have expired,
    # no new windows can be planned for that whole usage day.
    last_closed_day = policy.usage_date(clock - timedelta(seconds=horizon))
    return policy.day_start(last_closed_day + timedelta(days=1))


def plan_machines(
    engine, profile, *, bill_day=None, bill_days=None, usage_day=None,
    dry_run=False, now=None, reader=None,
):
    """Legacy minute-task planner for pre-cutover coordinators; not the daily sync CLI."""
    state, clock = _ready(engine, profile, now)
    if not dry_run:
        store._admit(state, clock)
    today = policy.usage_date(clock)
    oldest = today - timedelta(days=364)
    if usage_day is not None:
        if type(usage_day) is not date or not oldest <= usage_day <= today:
            raise ValueError("Usage day outside the last 365 Beijing days")
        if bill_day is None and bill_days is None:
            raise ValueError("A usage day requires explicit BillDay partitions")
        usage_start = policy.day_start(usage_day)
        usage_end = usage_start + timedelta(days=1)
    if bill_day is not None and bill_days is not None:
        raise ValueError("supply bill_day or bill_days, not both")
    partitions = sorted(set(bill_days if bill_days is not None else (
        [bill_day] if bill_day else [today - timedelta(days=n) for n in (4, 3)]
    )))
    if not 1 <= len(partitions) <= MAX_BILL_DAYS or any(
        not date(1970, 1, 1) <= part <= today for part in partitions
    ):
        raise ValueError(f"scan 1..{MAX_BILL_DAYS} distinct BillDays between 1970-01-01 and today")
    first_open = {
        kind: _first_open_machine_day(state, kind, clock, oldest)
        for kind in MACHINE_BILLING_PRODUCTS
    }
    reader = reader or TencentReader(profile)
    reader.verify_account()
    # No DB writes until the billing inventory is complete for every requested partition.
    by_machine = {}
    for partition in partitions:
        for row in reader.billing_candidates(partition, merge=False):
            if row["resource_class"] not in first_open:
                raise ValueError("Unsupported billing machine source")
            key = (row["region"], row["cluster_id"], row["machine_id"])
            rows, source_days = by_machine.setdefault(key, ([], set()))
            rows.append(row)
            source_days.add(partition)
    summaries, machine_days, billed, deferred = {}, {}, {}, []
    billed_minutes = Counter()
    cutoff = minute(clock - timedelta(minutes=10))
    first_billed_day = policy.day_start(max(oldest, date.fromisoformat(state.get("start_date", str(oldest)))))

    def summary(day):
        return summaries.setdefault(
            day,
            {"usage_date": day.isoformat(), "candidates": 0, "planned": 0,
             "horizon_gaps": 0, "errors": []},
        )

    merged = ((row, source_days) for rows, source_days in by_machine.values()
              for row in TencentReader._merge_snapshots(rows))
    for candidate, source_days in merged:
        raw_start, raw_end = candidate["observed_from"], candidate["observed_until"]
        if usage_day is not None:
            raw_start, raw_end = max(raw_start, usage_start), min(raw_end, usage_end)
        target = {**candidate, "kind": "machine", "account_id": policy.ACCOUNT_ID}
        cursor, billed_end = max(raw_start, first_billed_day), min(raw_end, clock)
        key = (target["region"], target["cluster_id"], target["machine_id"])
        while cursor < billed_end:
            day = policy.usage_date(cursor)
            midnight = policy.day_start(day + timedelta(days=1))
            billed.setdefault(day, {})[key] = target
            # Exact denominator for complete one-minute observations, excluding
            # partial boundary minutes but keeping every positive billed interval.
            complete = minute(min(billed_end, midnight)) - minute(cursor, ceil=True)
            billed_minutes[str(day)] += max(0, complete // timedelta(minutes=1))
            summary(day)
            cursor = midnight
        start, fee_end = minute(raw_start, ceil=True), minute(raw_end)
        tail_start = max(start, cutoff)
        if tail_start < fee_end:
            deferred.append({
                "machine_id": candidate["machine_id"], "region": candidate["region"],
                "cluster_id": candidate["cluster_id"], "start": tail_start.isoformat(),
                "end": fee_end.isoformat(), "bill_days": [day.isoformat() for day in sorted(source_days)],
            })
        end = min(fee_end, cutoff)
        if start >= end:
            continue
        floor = first_open[candidate["resource_class"]]
        if start < floor:
            # Report one gap for the unreplayable prefix instead of iterating
            # arbitrarily long expired/prepaid billing intervals.
            expired = summary(policy.usage_date(start))
            expired["candidates"] += 1
            expired["horizon_gaps"] += 1
            start = floor
        while start < end:
            day = policy.usage_date(start)
            day_end = min(end, policy.day_start(day + timedelta(days=1)))
            key = (day, target["region"], target["cluster_id"], target["machine_id"])
            _, intervals = machine_days.setdefault(key, (target, []))
            intervals.append((start, day_end))
            start = day_end
    if not dry_run:
        for day, targets in sorted(billed.items()):
            store.seed_billed_machines(engine, day, targets.values(), now=now)
    for (day, *_), (target, intervals) in machine_days.items():
        result = summary(day)
        result["candidates"] += 1
        # A conflicting snapshot rolls back only this machine's usage day.
        try:
            outcome = store.enqueue_machine_day(engine, target, intervals, now=now, dry_run=dry_run)
            result["planned"] += outcome["planned"]
        except ValueError as exc:
            result["errors"].append(
                {"machine_id": target["machine_id"], "region": target["region"], "error": str(exc)}
            )
    return {
        "bill_days": [day.isoformat() for day in partitions],
        **({"usage_day": usage_day.isoformat()} if usage_day is not None else {}),
        "days": [summaries[day] for day in sorted(summaries)],
        "billed_machine_days": {str(day): len(targets) for day, targets in sorted(billed.items())},
        "billed_complete_minutes": dict(sorted(billed_minutes.items())),
        "deferred": deferred,
        "source": reader.stats,
        "dry_run": dry_run,
    }


def dispatch(engine, profile, producer, *, now=None, limit=100, dry_run=False, account_id=policy.ACCOUNT_ID):
    if account_id == policy.ACCOUNT_ID:
        _ready(engine, profile, now)
    if dry_run:
        return {"dry_run": True, "sent": 0}
    planned = store.plan_contexts(engine, now=now, limit=limit) if account_id == policy.ACCOUNT_ID else {}
    sent = 0
    for task in store.due_tasks(engine, now=now, limit=limit, account_id=account_id):
        producer.publish({"task_id": task["id"]})  # Broker acknowledgement before marking sent.
        store.mark_dispatched(engine, task["id"], now=now, account_id=account_id)
        sent += 1
    return {**planned, "sent": sent}


def _worker_reader(profile, state):
    # An off profile may omit Pod settings while previously admitted tasks drain.
    return TencentReader({
        **profile,
        **state["scope"],
        "contracts": state["contracts"],
        "pod_contract_version": state.get("pod_contract_version"),
        "pod_collection_enabled": bool(state.get("pod_collection_enabled")),
    })


def _record_result(engine, task, points, *, now, allow_empty=False):
    start, end = task["window_start"], task["window_end"]
    try:
        if task["kind"] == "pod":
            # A union query may return observations outside this Pod's task.
            left, right = policy.utc_naive(start), policy.utc_naive(end)
            points = [point for point in points if left <= policy.utc_naive(point["timestamp"]) < right]
        if allow_empty or any(point.get("value") is not None for point in points):
            values = summarize_window(points, task["payload_json"], start, end)
            # A bounding-span read may return data exclusively in an excluded gap.
            if task["kind"] == "pod" or any(values[f"{metric}_sample_minutes"] for metric in policy.METRICS):
                if store.complete_task(engine, task["id"], task["lease_token"], values, now=now):
                    return "done"
                LOG.warning("utilization task %s result fenced", task["id"])
                return "fenced"
            LOG.warning("utilization machine task %s has no eligible observations", task["id"])
    except ValueError:
        LOG.warning("utilization task result rejected")
    store.fail_task(engine, task["id"], task["lease_token"], now=now)
    return "retry"


def work_batch(engine, profile, task_ids, *, now=None, reader=None, ec2_reader=None, sources=None,
               isolate_machine_failures=False):
    """Coalesce already available compatible tasks; never delay a consumer to fill a batch."""
    if not 1 <= len(task_ids) <= 10:
        raise ValueError("worker batches contain 1..10 task references")
    pod_groups, machine_groups, results = {}, {}, []
    hints = store.task_hints(engine, task_ids)
    sources = {} if sources is None else sources
    if any(row["account_id"] == policy.ACCOUNT_ID for row in hints.values()):
        if profile is None:
            raise ValueError("a Tencent task requires its configured profile")
        state, _ = _ready(engine, profile, now)
        if reader is None:
            if "tencent" not in sources:
                initial = sources.get("initial_state") or state
                sources["tencent"] = _worker_reader(profile, initial)
            reader = sources["tencent"]

    def claim(task_id):
        ec2 = hints[task_id]["account_id"] == aws.ACCOUNT_ID
        scope = {"account_id": aws.ACCOUNT_ID} if ec2 else {}
        task = store.claim_task(engine, task_id, now=now, **scope)
        if task is None:
            results.append("ignored")
            return None
        version_key = "pod_contract_version" if task["kind"] == "pod" else "contract_version"
        expected = store.EC2_CONTRACT if ec2 else state[version_key]
        if task["payload_json"].get("contract_version") != expected:
            store.fail_task(engine, task["id"], task["lease_token"], now=now, **scope)
            results.append("retry")
            return None
        return task

    for task_id in task_ids:
        hint = hints.get(task_id)
        if hint is None:
            results.append("ignored")
            continue
        if hint["kind"] == "machine":
            target = hint["payload_json"]
            key = (hint["account_id"], target["region"], target["cluster_id"], target["resource_class"],
                   hint["window_start"], hint["window_end"])
            machine_groups.setdefault(key, []).append(task_id)
            continue
        task = claim(task_id)
        if task is None:
            continue
        target = task["payload_json"]
        if not target.get("node_instance_id"):
            # This immutable context cannot acquire a selector retroactively.
            results.append(_record_result(engine, task, [], now=now, allow_empty=True))
            continue
        start, end = task["window_start"], task["window_end"]
        stamp = minute(start)
        width = policy.POD_WINDOW_MINUTES
        bucket = stamp.replace(minute=stamp.minute // width * width)
        window = (bucket,) if policy.utc_naive(end) <= bucket + policy.POD_WINDOW else (
            start, end, target["pod_uid"]
        )
        key = (target["region"], target["cluster_id"], target["contract_version"], *window)
        # Context splits and name reuse can make a UID or monitor selector
        # ambiguous within a bucket. Query those windows independently.
        selector_fields = ("node_instance_id", "namespace", "pod_name")
        for existing in pod_groups.get(key, ()):
            other = existing["payload_json"]
            if target["pod_uid"] == other["pod_uid"] or all(
                target[field] == other[field] for field in selector_fields
            ):
                key = (*key, task["id"])
                break
        pod_groups.setdefault(key, []).append(task)

    def settle(batch):
        start = min(task["window_start"] for task in batch)
        end = max(task["window_end"] for task in batch)
        ec2 = batch[0]["account_id"] == aws.ACCOUNT_ID
        scope = {"account_id": aws.ACCOUNT_ID} if ec2 else {}
        try:
            if ec2:
                if "ec2" not in sources:
                    sources["ec2"] = ec2_reader or aws.EC2Reader()
                daily = sources["ec2"].daily(policy.usage_date(start), batch[0]["payload_json"]["region"],
                                              [task["payload_json"]["machine_id"] for task in batch])
            else:
                points = reader.window(start, end, [task["payload_json"] for task in batch])
        except Exception as exc:  # noqa: BLE001 -- durable retry, no source payload in logs
            replay_subset = isinstance(exc, SourceReplayExpired) and any(
                task["window_start"] > start for task in batch
            )
            is_pod = batch[0]["kind"] == "pod"
            split = (isinstance(exc, PodBatchResponseError) or replay_subset) if is_pod else (
                not ec2 and isolate_machine_failures and not isinstance(exc, SourceReplayExpired)
            )
            if len(batch) > 1 and split:
                LOG.warning("utilization %s batch %s; trying exact windows",
                            "Pod" if is_pod else "machine", type(exc).__name__)
                # At most one extra window per claimed task, using the same reader budget.
                for task in batch:
                    settle([task])
                return
            LOG.warning("utilization source attempt failed: %s", type(exc).__name__)
            for task in batch:
                store.fail_task(engine, task["id"], task["lease_token"], now=now, **scope)
                results.append("retry")
            return
        for task in batch:
            target = task["payload_json"]
            if ec2:
                values = daily.get(target["machine_id"])
                if values is None:
                    failed = store.fail_task(engine, task["id"], task["lease_token"], now=now, **scope)
                    results.append("retry" if failed else "fenced")
                else:
                    done = store.complete_task(engine, task["id"], task["lease_token"], values, now=now, **scope)
                    results.append("done" if done else "fenced")
                continue
            entity = target.get("machine_id") or target["pod_uid"]
            own = [point for point in points if point["entity"] == entity]
            results.append(_record_result(engine, task, own, now=now))

    # Settle already-claimed Pods before any long machine reads. Machine leases
    # start only when their group is ready to query, not when its message arrives.
    for batch in pod_groups.values():
        settle(batch)
    for refs in machine_groups.values():
        batch = [task for task_id in refs if (task := claim(task_id)) is not None]
        if batch:
            settle(batch)
    return results


def work_one(engine, profile, task_id, *, now=None, reader=None):
    return work_batch(engine, profile, [task_id], now=now, reader=reader)[0]


def collect_machine_backfill(engine, profile, usage_days, *, limit=100, dry_run=False, now=None, reader=None,
                             account_id=policy.ACCOUNT_ID):
    """Attempt an explicit set of already-planned machine days without a class barrier or Kafka."""
    state = _ready(engine, profile, now)[0] if account_id == policy.ACCOUNT_ID else None
    refs, statuses = store.machine_backfill_tasks(engine, usage_days, limit=limit, now=now, account_id=account_id)
    result = {"usage_days": [str(day) for day in sorted(set(usage_days))], "dry_run": dry_run,
              "selected_ready_tasks": len(refs)}
    if not dry_run and refs:
        counts = Counter()
        source = reader or (_worker_reader(profile, state) if state is not None else None)
        sources = {}
        for offset in range(0, len(refs), 10):
            counts.update(work_batch(engine, profile, refs[offset:offset + 10], now=now, reader=source,
                                     isolate_machine_failures=True, sources=sources))
            if account_id == aws.ACCOUNT_ID and (counts["retry"] or counts["fenced"]):
                break
        result.update(counts)
        _, statuses = store.machine_backfill_tasks(engine, usage_days, limit=1, now=now, account_id=account_id)
    return {**result, "checkpoint_counts": statuses,
            "outstanding_tasks": sum(count for status, count in statuses.items() if status != "done")}


def consume(engine, profile, consumer, *, max_messages=100, now=None, reader=None):
    if not 1 <= max_messages <= 1000:
        raise ValueError("bounded worker batch required")
    # Pin the Tencent reader to its initial contract while a poll drains. Admission
    # and contract checks on Tencent references must not gate EC2-only batches.
    sources = {"initial_state": store.load_state(engine)} if profile is not None else {}
    counts = {"done": 0, "ignored": 0, "retry": 0, "fenced": 0, "invalid": 0}
    processed = 0
    while processed < max_messages:
        batches = consumer.poll(timeout_ms=1000, max_records=min(10, max_messages - processed))
        if not batches:
            break
        references = []
        for records in batches.values():
            for record in records:
                message = record.value
                try:
                    if isinstance(message, (str, bytes)):
                        if len(message) > 256:
                            raise ValueError("oversized task reference")
                        message = json.loads(message)
                    key = message["task_id"]
                    if (
                        set(message) != {"task_id"}
                        or len(key) != 64
                        or any(c not in "0123456789abcdef" for c in key)
                    ):
                        raise ValueError("invalid task reference")
                except (ValueError, KeyError, TypeError):
                    counts["invalid"] += 1
                else:
                    references.append(key)
                processed += 1
        for offset in range(0, len(references), 10):
            for result in work_batch(
                engine, profile, references[offset : offset + 10], now=now, reader=reader, sources=sources
            ):
                counts[result] += 1
        # A DB failure escapes before this commit; all fetched references have
        # either an idempotent committed result or a durable retry disposition.
        consumer.commit()
    return {"processed": processed, **counts}
