"""Tencent machine day imports and shared utilization workers. Task timers live in the database."""

import json
import logging
import threading
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, timedelta

from sqlalchemy.exc import DBAPIError

from cost_insight.utilization import aws, azure, policy, store
from cost_insight.utilization.aggregate import minute, summarize_window
from cost_insight.utilization.contracts import contract_semantics
from cost_insight.utilization.tencent import (
    PodBatchResponseError,
    SourceReplayExpired,
    TencentReader,
)

LOG = logging.getLogger(__name__)
MAX_BILL_DAYS = 8
MAX_MACHINE_CANDIDATES = 5_000  # Tencent day inventory, separate from the retention budget.


class AzureSourceFailure(RuntimeError):
    """A permanent/unknown Azure source failure must stop, never be mistaken for N/A."""


def _ready(engine, profile, now=None):
    state = store.load_state(engine)
    registered = contract_semantics(state.get("contracts", {}))
    supplied = contract_semantics(profile["contracts"])
    if (
        state.get("version") != policy.GUARD_VERSION
        or state.get("contract_version") != profile.get("contract_version")
        or any(registered.get(kind) != supplied.get(kind) for kind in ("cvm", "tke_native"))
    ):
        raise policy.MachineDayError("configure the exact V3 machine profile before collection")
    if state.get("pod_collection_enabled") and (
        state.get("pod_contract_version") != profile.get("pod_contract_version")
        or not supplied.get("pod")
        or registered.get("pod") != supplied["pod"]
    ):
        raise policy.MachineDayError("configure the exact V3 Pod profile before collection")
    with engine.connect() as connection:
        clock = store.database_now(connection, now)
    return state, clock


def sync_machine_daily(engine, profile, *, usage_day=None, bill_days=None, dry_run=False, now=None, reader=None):
    """Import an explicit Beijing day, or run D-3 and retry D-4 independently."""
    state, clock = _ready(engine, profile, now)
    if not dry_run:
        store._admit(state, clock)
    today = policy.usage_date(clock)
    if usage_day is None and bill_days:
        raise policy.MachineDayError("--bill-day requires an explicit --usage-day")
    oldest = max(today - timedelta(days=364), date.fromisoformat(state["start_date"]))
    reader = reader or TencentReader(profile)  # Share the request/byte budgets across both days.
    if usage_day is not None:
        if type(usage_day) is not date or not oldest <= usage_day < today:
            raise policy.MachineDayError("expected a completed Beijing usage day within the configured history")
        return _sync_machine_day(engine, reader, usage_day, today, bill_days, dry_run, now)

    days = []
    for lag in (3, 4):
        day = today - timedelta(days=lag)
        if day >= oldest:
            try:
                days.append(_sync_machine_day(engine, reader, day, today, None, dry_run, now))
            except Exception as exc:  # noqa: BLE001 -- isolate days, including SDK and DB errors.
                days.append({"usage_date": str(day), "error": policy.machine_day_error_message(exc)})
    return {"days": days, "dry_run": dry_run}


def _billed_minutes(spans, left, right):
    """Whole minutes of the Beijing day covered by the union of its charge intervals."""
    merged = []
    for start, end in sorted((max(s, left), min(e, right)) for s, e in spans):
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return int(sum((end - start).total_seconds() // 60 for start, end in merged))


def _sync_machine_day(engine, reader, day, today, bill_days, dry_run, now):
    one_day = timedelta(days=1)
    partitions = {day - one_day, day, day + one_day, *(bill_days or ())}
    if len(partitions) > MAX_BILL_DAYS or any(
        type(p) is not date or not date(1970, 1, 1) <= p <= today for p in partitions
    ):
        raise policy.MachineDayError(f"expected at most {MAX_BILL_DAYS} valid Beijing BillDays through today")

    reader.verify_account()
    left, right = policy.day_start(day), policy.day_start(day + one_day)
    billed, spans = {}, {}
    for partition in sorted(partitions):
        for row in reader.billing_candidates(partition, merge=False):
            # Even a sub-minute bill proves membership; its minutes still come from the union.
            if row["observed_from"] < right and row["observed_until"] > left:
                key = (row["region"], row["cluster_id"], row["machine_id"])
                billed[key] = {**row, "kind": "machine", "account_id": policy.ACCOUNT_ID}
                spans.setdefault(key, []).append((row["observed_from"], row["observed_until"]))
    if not 1 <= len(billed) <= MAX_MACHINE_CANDIDATES:
        raise policy.MachineDayError(f"billed machine inventory must contain 1..{MAX_MACHINE_CANDIDATES} identities; got {len(billed)}")
    averages = reader.machine_daily(day, list(billed.values()))
    if averages.keys() != billed.keys():
        raise policy.MachineDayError("daily source result does not account for every billed identity")
    observed = {metric: sum(row[metric] is not None for row in averages.values()) for metric in policy.METRICS}
    if not any(observed.values()):
        raise policy.MachineDayError(f"Tencent Monitor returned no CPU or memory readings for {len(billed)} billed machines on {day}")
    coverage = {key: _billed_minutes(intervals, left, right) for key, intervals in spans.items()}
    if not dry_run:
        store.replace_tencent_machine_day(engine, day, billed, averages, coverage, now=now)
    return {"usage_date": str(day), "timezone": "Asia/Shanghai", "account_id": policy.ACCOUNT_ID,
            "bill_days": [str(p) for p in sorted(partitions)], "billed_machines": len(billed),
            "observed": observed, "missing": {m: len(billed) - n for m, n in observed.items()},
            "verified_rows": 0 if dry_run else len(billed), "dry_run": dry_run}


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


def work_batch(engine, profile, task_ids, *, now=None, reader=None, ec2_reader=None, azure_reader=None, sources=None,
               isolate_machine_failures=False, azure_epoch=None):
    """Coalesce already available compatible tasks; never delay a consumer to fill a batch."""
    if not 1 <= len(task_ids) <= 10:
        raise ValueError("worker batches contain 1..10 task references")
    pod_groups, machine_groups, results = {}, {}, []
    hints = store.task_hints(engine, task_ids)
    sources = {} if sources is None else sources
    azure_hints = [row for row in hints.values() if row["account_id"] == azure.ACCOUNT_ID]
    azure_fenced = False
    if azure_hints:
        azure_state = store.load_azure_state(engine)
        if azure_epoch is None:
            azure_epoch = azure_state.get("lease_epoch")
        azure_fenced = not azure_state.get("enabled") or azure_epoch != azure_state.get("lease_epoch")
        if not azure_fenced and any(row["kind"] != "machine" or not isinstance(row["payload_json"], dict)
                or row["payload_json"].get("contract_version") != azure.CONTRACT for row in azure_hints):
            # Reject a known bad immutable contract before leasing unaffected siblings.
            raise AzureSourceFailure("Azure immutable task contract does not match")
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
        account = hints[task_id]["account_id"]
        ec2 = account == aws.ACCOUNT_ID
        scope = {"account_id": account} if ec2 else {}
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
        if hint["account_id"] == azure.ACCOUNT_ID and azure_fenced:
            results.append("fenced")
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

    def settle_azure(batch, daily):
        nonlocal azure_fenced
        entries = {t["id"]: (t["lease_token"], daily.get(t["payload_json"]["machine_id"])) for t in batch}
        try:
            outcomes = store.settle_azure_tasks(engine, entries, now=now, expected_epoch=azure_epoch)
        except store.AzureCollectionDisabled:
            outcomes = [False] * len(batch)
        azure_fenced |= not all(outcomes)
        results.extend("retry" if outcome == "retry" else "done" if outcome else "fenced" for outcome in outcomes)
        return any(outcomes)

    def settle(batch):
        start = min(task["window_start"] for task in batch)
        end = max(task["window_end"] for task in batch)
        account = batch[0]["account_id"]
        ec2, is_azure = account == aws.ACCOUNT_ID, account == azure.ACCOUNT_ID
        scope = {"account_id": account} if ec2 else {}
        # Registry/DB failures must escape the provider retry boundary before Kafka ACK.
        azure_profile = (store.load_azure_state(engine)["profile"]
                         if is_azure and "azure" not in sources and azure_reader is None else None)
        try:
            if ec2:
                if "ec2" not in sources:
                    sources["ec2"] = ec2_reader or aws.EC2Reader()
                daily = sources["ec2"].daily(policy.usage_date(start), batch[0]["payload_json"]["region"],
                                              [task["payload_json"]["machine_id"] for task in batch])
            elif is_azure:
                if "azure" not in sources:
                    sources["azure"] = azure_reader or azure.AzureReader(azure_profile)
                target = batch[0]["payload_json"]
                daily = sources["azure"].daily(policy.usage_date(start), target["region"], target["resource_class"],
                                                [task["payload_json"]["machine_id"] for task in batch])
            else:
                points = reader.window(start, end, [task["payload_json"] for task in batch])
        except Exception as exc:  # durable source retry, no source payload in logs
            if is_azure and isinstance(exc, DBAPIError):
                raise  # A database failure must never become source retry or Kafka ACK.
            permanent_azure = is_azure and not azure.transient_error(exc)
            replay_subset = isinstance(exc, SourceReplayExpired) and any(
                task["window_start"] > start for task in batch
            )
            is_pod = batch[0]["kind"] == "pod"
            split = (isinstance(exc, PodBatchResponseError) or replay_subset) if is_pod else (
                not ec2 and not is_azure and isolate_machine_failures and not isinstance(exc, SourceReplayExpired)
            )
            if len(batch) > 1 and split:
                LOG.warning("utilization %s batch %s; trying exact windows",
                            "Pod" if is_pod else "machine", type(exc).__name__)
                # At most one extra window per claimed task, using the same reader budget.
                for task in batch:
                    settle([task])
                return
            if is_azure:
                LOG.warning("utilization source attempt failed: %s status=%s", azure.error_class(exc), azure.http_status(exc))
                saved = settle_azure(batch, {})
                if permanent_azure and saved:
                    raise AzureSourceFailure("Azure source authentication, contract or unknown failure; stopping") from None
            else:
                LOG.warning("utilization source attempt failed: %s", type(exc).__name__)
                for task in batch:
                    store.fail_task(engine, task["id"], task["lease_token"], now=now, **scope)
                    results.append("retry")
            return
        if is_azure:
            settle_azure(batch, daily)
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
        is_azure = hints[refs[0]]["account_id"] == azure.ACCOUNT_ID
        width = azure.MAX_BATCH if is_azure else 10
        for offset in range(0, len(refs), width):
            group = refs[offset:offset + width]
            if is_azure:
                if not azure_fenced:
                    try:
                        claims = store.claim_azure_tasks(engine, group, now=now, expected_epoch=azure_epoch)
                    except store.AzureCollectionDisabled:
                        azure_fenced = True
                if azure_fenced:
                    results.extend(["fenced"] * len(group))
                    continue
                batch = [t for t in claims if t is not None]
                results.extend(["ignored"] * (len(group) - len(batch)))
            else:
                batch = [t for ref in group if (t := claim(ref)) is not None]
            if batch:
                settle(batch)
    return results


def work_azure_round(rounds, day, number, reader_factory, *, concurrency=1, stop=None):
    """Day-only executor: a slot exists before claim, and source I/O owns no DB lease.

    Kafka/work_one keep their existing synchronous, task-only contract. Each
    executor thread owns its reader and credential; neither crosses slots.
    """
    if type(concurrency) is not int or concurrency not in (1, 4):
        raise ValueError("Azure concurrency must be 1 or 4 (the locally verified range)")
    _, remaining = rounds.resume(day, number)
    hints = store.task_hints(rounds.engine, remaining) if remaining else {}
    groups = {}
    for ref in remaining:
        task = hints[ref]
        target = task["payload_json"]
        groups.setdefault((task["window_start"], task["window_end"], target["region"], target["resource_class"]), []).append(ref)
    batches = iter(refs[i:i + azure.MAX_BATCH] for refs in groups.values()
                   for i in range(0, len(refs), azure.MAX_BATCH))
    stop = stop if stop is not None else threading.Event()
    local, readers, errors = threading.local(), [], []
    readers_lock = threading.Lock()

    def worker(refs):
        if stop.is_set() or rounds.stopped.is_set():
            return
        claims = rounds.claim(number, refs)
        if not claims:
            return
        try:
            if not hasattr(local, "reader"):
                local.reader = reader_factory()
                with readers_lock:
                    credential = getattr(local.reader, "credential", None)
                    if any(source is local.reader or (credential is not None and
                           getattr(source, "credential", None) is credential) for source in readers):
                        raise ValueError("Azure slots cannot share readers or credentials")
                    readers.append(local.reader)
            target = claims[0]["payload_json"]
            daily = local.reader.daily(day, target["region"], target["resource_class"],
                                       [row["payload_json"]["machine_id"] for row in claims])
            if not isinstance(daily, dict) or set(daily) != {row["payload_json"]["machine_id"] for row in claims}:
                raise ValueError("incomplete Azure source response identities")
            if any(not isinstance(values, dict) for values in daily.values()):
                raise ValueError("invalid Azure source measurement object")
        except DBAPIError:
            rounds.stopped.set()
            raise
        except Exception as exc:  # noqa: BLE001 -- classify source failures without exposing payloads.
            rounds.stopped.set()
            rounds.settle(number, claims, None, source_error={"class": azure.error_class(exc),
                                                           "http_status": azure.http_status(exc)})
            raise AzureSourceFailure("Azure source failed; not a legitimate missing result") from None
        try:
            return rounds.settle(number, claims, daily)
        except BaseException:
            rounds.stopped.set()
            raise

    try:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            active = set()
            while True:
                while not stop.is_set() and not rounds.stopped.is_set() and len(active) < concurrency:
                    refs = next(batches, None)
                    if refs is None:
                        break
                    active.add(pool.submit(worker, refs))
                if not active:
                    break
                done, active = wait(active, return_when=FIRST_COMPLETED)
                for future in done:
                    try:
                        future.result()
                    except BaseException as exc:  # noqa: BLE001 -- drain admitted writers before propagating interrupts.
                        rounds.stopped.set()
                        errors.append(exc)
    finally:
        # Executor context drains every admitted writer before disposing readers.
        for source in readers:
            close = getattr(source, "close", None)
            if close is not None:
                try:
                    close()
                except BaseException as exc:  # noqa: BLE001 -- close all slots without masking Unknown/Fenced.
                    rounds.stopped.set()
                    errors.append(exc)
    if errors:
        raise errors[0]
    return {"stopped": stop.is_set() or rounds.stopped.is_set()}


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
                                     azure_reader=source if account_id == azure.ACCOUNT_ID else None,
                                     isolate_machine_failures=True, sources=sources))
            if account_id in (aws.ACCOUNT_ID, azure.ACCOUNT_ID) and (counts["retry"] or counts["fenced"]):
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
