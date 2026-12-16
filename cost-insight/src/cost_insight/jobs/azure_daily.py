"""Azure Dev UTC T-3 daily publication and fail-closed whole-day drain."""
import contextlib
import json
import os
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from cost_insight.jobs.azure_daily_state import (
    DailyState,
    bypass_identity,
    identity_hash,
    validate_publish,
)
from cost_insight.utilization import azure, azure_queue, transport
from cost_insight.utilization.schema import machines

TOPIC = "azure-dev-utilization-daily-v1"
GROUP = TOPIC + "-workers"
COUNTERS = ("processed", "done", "retry", "bypass", "rows_inserted", "db_errors",
            "consecutive_db_errors")


def require_runtime():
    import kafka

    if kafka.__version__ != "2.2.3":
        raise ValueError("Azure daily requires verified Kafka SDK 2.2.3")
    if (os.environ.get("UTILIZATION_KAFKA_TOPIC") != TOPIC
            or os.environ.get("UTILIZATION_KAFKA_GROUP") != GROUP):
        raise ValueError("Azure daily requires its dedicated topic and worker group")


def target_day(now=None):
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("daily clock must be timezone aware")
    now = now.astimezone(UTC)
    if now.hour < 10:
        raise ValueError("Azure daily cannot start before 18:00 Asia/Shanghai")
    return (now.date() - timedelta(days=3)).isoformat()


def broker_snapshot(consumer):
    from kafka import TopicPartition
    from kafka.admin import KafkaAdminClient

    if consumer.partitions_for_topic(TOPIC) != {0}:
        raise ValueError("daily topic must have exactly one partition")
    tp = TopicPartition(TOPIC, 0)
    result = {"begin": consumer.beginning_offsets([tp])[tp],
              "committed": consumer.committed(tp), "end": consumer.end_offsets([tp])[tp]}
    if (any(type(result[k]) is not int or result[k] < 0 for k in ("begin", "end"))
            or result["begin"] > result["end"]
            or (result["committed"] is not None and (
                type(result["committed"]) is not int
                or not result["begin"] <= result["committed"] <= result["end"]))):
        raise ValueError("invalid daily broker offsets or lost unconsumed messages")
    admin = KafkaAdminClient(**transport._config())
    try:
        groups = admin.describe_consumer_groups([GROUP])
        if len(groups) != 1 or groups[0].error_code or groups[0].members:
            raise ValueError("daily Kafka worker group is not confirmed idle")
    finally:
        admin.close()
    return result


def idle_snapshot(consumer):
    for attempt in range(6):
        try:
            return broker_snapshot(consumer)
        except ValueError as exc:
            if str(exc) != "daily Kafka worker group is not confirmed idle" or attempt == 5:
                raise
            time.sleep(0.5)


def require_baseline(observed, *, committed, end):
    if (observed["committed"] != committed or observed["end"] != end
            or observed["begin"] > (0 if committed is None else committed)):
        raise ValueError("daily publication/settled broker baseline changed")


def read_rows(engine, day):
    statement = select(machines).where(machines.c.account_id == azure.ACCOUNT_ID,
                                       machines.c.usage_date == date.fromisoformat(day))
    with engine.connect() as connection:
        rows = [dict(row) for row in connection.execute(statement.limit(azure.MAX_CANDIDATES + 1)).mappings()]
    if len(rows) > azure.MAX_CANDIDATES:
        raise ValueError("daily SQL row cap exceeded")
    return rows


def sql_evidence(rows, day):
    indexed, complete = {}, set()
    for row in rows:
        azure.validate_identity(row["region"], row["machine_id"], row["resource_class"])
        key = row["region"] + "|" + row["machine_id"]
        if (key in indexed or row["account_id"] != azure.ACCOUNT_ID or str(row["usage_date"]) != day
                or row["cluster_id"] != "" or row["cpu_sample_minutes"] != 0
                or row["memory_sample_minutes"] != 0):
            raise ValueError("daily SQL identity/duration contract changed")
        ready = True
        for metric in ("cpu", "memory"):
            avg, peak = row[metric + "_percent_sum"], row[metric + "_peak_percent"]
            if peak is None:
                if avg != 0:
                    raise ValueError("daily missing metric has invented aggregate")
                ready = False
            elif (avg is None or not Decimal(str(avg)).is_finite() or not Decimal(str(peak)).is_finite()
                  or not 0 <= avg <= peak <= 100):
                raise ValueError("invalid daily SQL measurement")
        indexed[key] = row
        if ready:
            complete.add(key)
    return indexed, complete


def verify_final(rows, old_rows, bypasses, day, publication):
    indexed, complete = sql_evidence(rows, day)
    old, _ = sql_evidence(old_rows, day)
    for key, row in old.items():
        if key not in indexed or indexed[key]["resource_class"] != row["resource_class"]:
            raise ValueError("existing daily SQL identity changed")
        for metric in ("cpu", "memory"):
            fields = (metric + "_percent_sum", metric + "_peak_percent")
            if row[fields[1]] is not None and any(indexed[key][f] != row[f] for f in fields):
                raise ValueError("existing valid daily metrics changed")
    hashed = {bypass_identity(*key.split("|", 1)): key for key in indexed}
    skipped = set(bypasses)
    complete_hashes = {bypass_identity(*key.split("|", 1)) for key in complete}
    union = set(hashed) | skipped
    # The identity digest is over individually hashed identities so a redacted
    # bypass can account for an absent SQL row without persisting a raw ARM ID.
    if (set(hashed) - complete_hashes - skipped or len(union) != publication["candidates"]
            or identity_hash(union) != publication["identity_sha256"]
            or (not skipped and identity_hash(indexed) != publication["key_sha256"])):
        raise ValueError("whole-day SQL/bypass identities do not match publication")
    return {"candidates": len(union), "success": len(complete_hashes - skipped),
            "bypass": len(skipped), "sql_rows": len(rows), "sql_complete": len(complete),
            "missing_rows": len(skipped - set(hashed)), "identity_sha256": identity_hash(union),
            "coverage_state": "incomplete" if skipped else "complete"}


def close_once(stack, consumer):
    closed = False

    def close():
        nonlocal closed
        if not closed:
            closed = True  # Unknown close outcomes must not be retried.
            consumer.close()
    stack.callback(close)
    return close


def publish(engine, profile, state, day):
    previous = state.current()
    missed_days = validate_publish(day, previous)
    with contextlib.ExitStack() as stack:
        consumer = transport.consumer()
        stack.callback(consumer.close)
        before = broker_snapshot(consumer)
        if previous is None:
            require_baseline(before, committed=None, end=0)
        else:
            require_baseline(before, committed=previous["end_offset"], end=previous["end_offset"])
        snapshot = azure.fetch_inventory(date.fromisoformat(day), profile, require_source_dates=True)
        if (snapshot["account_id"] != azure.ACCOUNT_ID or snapshot["usage_date"] != day
                or snapshot["selected_source_dates"] != [day]
                or snapshot["source_snapshots"]["table"] != azure.BILLING_TABLE):
            raise ValueError("daily inventory source contract changed")
        instances = snapshot["instances"]
        # Formal inventory is whole-day and unknown-duration; never admit message overrides.
        if any(x.get("billed_minutes") is not None or x.get("memory_supported") is not True for x in instances):
            raise ValueError("daily inventory requires unknown durations and supported memory")
        keys = [x["region"] + "|" + x["machine_id"] for x in instances]
        old, _ = sql_evidence(read_rows(engine, day), day)
        if set(old) - set(keys):
            raise ValueError("daily SQL contains identities outside billing inventory")
        result = {"candidates": len(keys), "key_sha256": identity_hash(keys),
                  "inventory_sha256": identity_hash(x["machine_id"] for x in instances),
                  "identity_sha256": identity_hash(bypass_identity(x["region"], x["machine_id"]) for x in instances),
                  "selected_source_dates": [day], "start_offset": before["end"],
                  "start_committed": before["committed"]}
        def before_publish():
            require_baseline(broker_snapshot(consumer), committed=before["committed"], end=before["end"])
            state.claim_publish(day, previous)
            if missed_days:
                print(json.dumps({"event": "azure_daily_gap", "previous_day": previous["day"],
                                  "day": day, "missed_days": missed_days}, sort_keys=True))

        producer = transport.Producer()
        stack.callback(producer.close)
        published = azure_queue.publish_day(snapshot, producer, recompute=False, before_publish=before_publish)
        require_baseline(broker_snapshot(consumer), committed=before["committed"], end=before["end"] + published)
        if published != len(keys):
            raise ValueError("daily publication count mismatch")
        result.update(published=published, end_offset=before["end"] + published)
    state.finish(day, "publish", result)
    return state.current()


def publication_for_day(state, day):
    # Covers publisher scheduling delay + its one-hour deadline; read-only wait.
    deadline = time.monotonic() + 65 * 60
    for attempt in range(131):
        if attempt and time.monotonic() >= deadline:
            break
        current = state.current()
        if isinstance(current, dict) and current.get("day") == day and current.get("status") == "published":
            return current
        waiting = current is None or (isinstance(current, dict)
                                      and current.get("day") == day and current.get("status") == "publishing")
        if isinstance(current, dict) and current.get("status") == "settled":
            validate_publish(day, current)
            waiting = True
        if not waiting:
            raise ValueError("wrong day or unavailable publication state; no consumption")
        remaining = deadline - time.monotonic()
        if remaining <= 0 or attempt == 130:
            break
        time.sleep(min(30, remaining))
    raise ValueError("same-day successful publication unavailable; no consumption")


def validate_originals(result, publication):
    retries = result.get("retry_keys")
    if (any(type(result.get(k)) is not int or result[k] < 0 for k in COUNTERS)
            or result["processed"] != publication["candidates"]
            or result["processed"] != result["done"] + result["retry"] or result["bypass"] != 0
            or result["consecutive_db_errors"] >= 5
            or not isinstance(retries, list) or any(not isinstance(k, str) for k in retries)
            or len(retries) != result["retry"] or len(set(retries)) != len(retries)
            or result.get("input_key_sha256") != publication["key_sha256"]
            or result.get("retry_key_sha256") != identity_hash(retries)):
        raise ValueError("daily parallel original evidence invalid")


def drain(engine, profile, state, day):
    from cost_insight.utilization.azure_parallel import ObservedReader, retry_tail, run_originals

    publication = publication_for_day(state, day)
    if (type(publication.get("candidates")) is not int or not 1 <= publication["candidates"] <= azure.MAX_CANDIDATES
            or publication.get("published") != publication["candidates"]
            or publication["end_offset"] - publication["start_offset"] != publication["candidates"]):
        raise ValueError("daily publication evidence invalid")
    old_rows = read_rows(engine, day)
    sql_evidence(old_rows, day)
    with contextlib.ExitStack() as stack:
        consumer = transport.consumer()
        close_originals = close_once(stack, consumer)
        before = broker_snapshot(consumer)
        require_baseline(before, committed=publication["start_committed"], end=publication["end_offset"])
        if (publication["start_offset"] != (0 if before["committed"] is None else before["committed"])
                or (before["committed"] is None and "recent.json" in state.read()[1])):
            raise ValueError("daily original start offset changed or noninitial commit missing")
        state.claim_drain(day, publication)
        producer = transport.Producer()
        stack.callback(producer.close)
        original = run_originals(engine, lambda: ObservedReader(azure.AzureReader(profile)), consumer, producer,
                                 day=day, replay_days=3, record_bypass=lambda e: state.save_bypass(day, e),
                                 start_offset=publication["start_offset"], topic=TOPIC,
                                 expected_input_key_sha256=publication["key_sha256"], count=publication["candidates"])
        validate_originals(original, publication)
        close_originals()
        monitor = transport.consumer()
        close_monitor = close_once(stack, monitor)
        after_originals = idle_snapshot(monitor)
        require_baseline(after_originals, committed=publication["end_offset"],
                         end=publication["end_offset"] + original["retry"])
        close_monitor()
        tail = {k: 0 for k in COUNTERS}
        tail["consecutive_db_errors"] = original["consecutive_db_errors"]
        if original["retry"]:
            consumer = transport.consumer()
            close_tail = close_once(stack, consumer)
            require_baseline(broker_snapshot(consumer), committed=publication["end_offset"],
                             end=after_originals["end"])
            native = azure.AzureReader(profile)
            stack.callback(native.close)
            tail = retry_tail(engine, ObservedReader(native), consumer, producer,
                              day=day, replay_days=3, record_bypass=lambda e: state.save_bypass(day, e),
                              original=original, start_offset=publication["end_offset"], topic=TOPIC)
            close_tail()
        if (any(type(tail.get(k)) is not int or tail[k] < 0 for k in COUNTERS)
                or tail["consecutive_db_errors"] >= 5
                or tail["processed"] != tail["done"] + tail["retry"] + tail["bypass"]):
            raise ValueError("daily retry tail counters invalid")
        final_monitor = transport.consumer()
        close_once(stack, final_monitor)
        after = idle_snapshot(final_monitor)
        totals = {k: original[k] + tail[k] for k in COUNTERS[:-1]}
        require_baseline(after, committed=publication["start_offset"] + totals["processed"],
                         end=publication["end_offset"] + totals["retry"])
        if after["committed"] != after["end"] or totals["done"] + totals["bypass"] != publication["candidates"]:
            raise ValueError("whole-day queue not settled")
        final = verify_final(read_rows(engine, day), old_rows, state.bypasses(day), day, publication)
        if final["success"] != totals["done"] or final["bypass"] != totals["bypass"]:
            raise ValueError("whole-day SQL/bypass outcome counters mismatch")
        result = {**totals, "sql_final": final, "committed": after["committed"], "end_offset": after["end"],
                  "originals": {k: original[k] for k in COUNTERS}, "tail": {k: tail[k] for k in COUNTERS}}
    state.finish(day, "drain", result)
    return state.current()


def run_daily(engine, *, phase, profile, client, now=None):
    require_runtime()
    if phase not in ("publish", "drain"):
        raise ValueError("unknown daily phase")
    profile = azure.validate_profile(profile, enabled=True)
    if (profile["billing_timezone"] != "UTC" or profile["replay_days"] != 3
            or profile["credential"] != "workload_identity"):
        raise ValueError("Azure daily requires workload_identity, UTC and replay_days=3")
    state = DailyState(client)
    return {"phase": phase, **{"publish": publish, "drain": drain}[phase](
        engine, profile, state, target_day(now))}
