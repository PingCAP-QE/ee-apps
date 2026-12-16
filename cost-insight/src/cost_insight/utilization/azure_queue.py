"""Azure machine-day messages and idempotent facts; no task or execution tables."""
import json
import logging
import os
from datetime import date

from sqlalchemy import case, func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from cost_insight.utilization import azure, policy, store
from cost_insight.utilization.schema import MACHINE_STATS, machines

LOG = logging.getLogger(__name__)
MAX_RETRIES = 3
_FIELDS = {"account_id", "region", "resource_class", "machine_id", "usage_date", "retry",
           "billed_minutes", "memory_supported", "recompute"}
_METRICS = {f"{metric}_{stat}_percent" for metric in policy.METRICS for stat in ("avg", "peak")}


class RetriesExhausted(ValueError):
    """The initial attempt and three message retries have been consumed."""


class MissingMetrics(ValueError):
    """Valid source gaps are N/A, not successful complete measurements."""


def validate_message(message):
    required = _FIELDS - {"billed_minutes", "memory_supported", "recompute"}
    if (not isinstance(message, dict) or not required <= message.keys()
            or message.keys() - _FIELDS or message["account_id"] != azure.ACCOUNT_ID):
        raise ValueError("invalid Azure machine-day message")
    azure.validate_identity(message["region"], message["machine_id"], message["resource_class"])
    day = date.fromisoformat(message["usage_date"])
    if str(day) != message["usage_date"]:
        raise ValueError("Azure message requires an ISO usage date")
    retry = message["retry"]
    minutes = message.get("billed_minutes")
    if (type(retry) is not int or not 0 <= retry < 2**31
            or (minutes is not None and (type(minutes) is not int or not 0 <= minutes <= 1440))
            or type(message.get("memory_supported", True)) is not bool
            or type(message.get("recompute", False)) is not bool):
        raise ValueError("invalid Azure retry, duration or metric contract")
    return {**message, "billed_minutes": minutes,
            "memory_supported": message.get("memory_supported", True),
            "recompute": message.get("recompute", False)}


def handle_message(engine, message, reader, *, now=None, replay_days=2):
    """Fetch one machine outside SQL, then atomically fill/replace its daily fact."""
    message = validate_message(message)
    if message["retry"] > MAX_RETRIES:
        raise RetriesExhausted("Azure message retry limit exceeded")
    day = date.fromisoformat(message["usage_date"])
    azure.validate_day(day, now=now, replay_days=replay_days)
    daily = reader.daily(day, message["region"], message["resource_class"], [message["machine_id"]])
    if not isinstance(daily, dict) or daily.keys() != {message["machine_id"]}:
        raise ValueError("Azure response does not match the message identity")
    values = daily[message["machine_id"]]
    if not isinstance(values, dict) or values.keys() != _METRICS:
        raise ValueError("Azure response omits metric pairs")
    row = {key: None if key.endswith("_peak_percent") else 0 for key in MACHINE_STATS}
    row.update(account_id=azure.ACCOUNT_ID, region=message["region"], cluster_id="",
               machine_id=message["machine_id"], resource_class=message["resource_class"], usage_date=day)
    complete = True
    for metric in policy.METRICS:
        if metric == "memory" and not message["memory_supported"]:
            continue
        avg, peak = values[f"{metric}_avg_percent"], values[f"{metric}_peak_percent"]
        if avg is None and peak is None:
            complete = False
            continue
        avg, peak = policy.finite(avg), policy.finite(peak)
        if not avg <= peak <= 100:
            raise ValueError("inconsistent Azure daily percentages")
        row.update({f"{metric}_percent_sum": avg, f"{metric}_peak_percent": peak})
    minutes = message["billed_minutes"]
    if minutes is not None:
        row.update(cpu_sample_minutes=minutes, memory_sample_minutes=minutes)
    keys = ("account_id", "region", "cluster_id", "machine_id", "usage_date")
    predicate = [machines.c[key] == row[key] for key in keys]
    with store.transaction(engine) as connection:
        old_class = connection.execute(select(machines.c.resource_class).where(*predicate)).scalar_one_or_none()
        if old_class is not None and old_class != message["resource_class"]:
            raise ValueError("Azure daily fact has an incompatible resource class")
        insert = sqlite_insert if connection.dialect.name == "sqlite" else mysql_insert
        statement = insert(machines).values(**row)
        incoming = statement.excluded if connection.dialect.name == "sqlite" else statement.inserted
        updates = {}
        for metric in policy.METRICS:
            avg, peak = f"{metric}_percent_sum", f"{metric}_peak_percent"
            replace = incoming[peak].is_not(None) if message["recompute"] else machines.c[peak].is_(None)
            updates[avg] = case((replace, incoming[avg]), else_=machines.c[avg])
            updates[peak] = (func.coalesce(incoming[peak], machines.c[peak]) if message["recompute"]
                             else func.coalesce(machines.c[peak], incoming[peak]))
        if minutes is not None:
            for field in ("cpu_sample_minutes", "memory_sample_minutes"):
                updates[field] = (incoming[field] if message["recompute"] else
                                  case((machines.c[field] == 0, incoming[field]), else_=machines.c[field]))
        statement = (statement.on_conflict_do_update(index_elements=list(keys), set_=updates)
                     if connection.dialect.name == "sqlite" else statement.on_duplicate_key_update(**updates))
        connection.execute(statement)
        saved = connection.execute(select(machines.c.cpu_peak_percent, machines.c.memory_peak_percent)
                                   .where(*predicate)).one()
    # Recompute requires fresh supported pairs; ordinary redelivery may reuse valid facts.
    ready = saved[0] is not None and (not message["memory_supported"] or saved[1] is not None)
    if not ready or (message["recompute"] and not complete):
        raise MissingMetrics("Azure supported daily metrics remain missing")
    return "done"


def require_kafka_scope():
    """Never send complete messages to the shared task-id topic by default."""
    if any(not os.environ.get(name, "").startswith("azure-")
           for name in ("UTILIZATION_KAFKA_TOPIC", "UTILIZATION_KAFKA_GROUP")):
        raise ValueError("explicit dedicated azure-* Kafka topic and group are required")


def message_key(message):
    return f"{message['account_id']}|{message['usage_date']}|{message['machine_id']}".encode()


def publish_day(snapshot, producer, *, recompute=False, before_publish=None):
    """Validate the full billed inventory, then publish one complete message per machine."""
    instances = snapshot["instances"]
    if not isinstance(instances, list) or not 1 <= len(instances) <= azure.MAX_CANDIDATES:
        raise ValueError("Azure inventory must contain a bounded complete candidate set")
    messages, identities = [], set()
    for instance in instances:
        message = validate_message({
            "account_id": snapshot["account_id"], "usage_date": snapshot["usage_date"],
            **{key: instance[key] for key in ("region", "resource_class", "machine_id")},
            "billed_minutes": instance.get("billed_minutes"),
            "memory_supported": instance.get("memory_supported", True),
            "recompute": recompute, "retry": 0,
        })
        if message["machine_id"] in identities:
            raise ValueError("Azure inventory contains duplicate machine identities")
        identities.add(message["machine_id"])
        messages.append(message)
    if before_publish is not None:
        before_publish()
    for message in messages:
        producer.publish(message, key=message_key(message))
    return len(messages)


def consume(engine, reader, consumer, producer, *, limit=100, now=None, replay_days=2):
    """Process/commit one record at a time; a retry must be broker-confirmed before ACK."""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Azure consumer requires a bounded message limit")
    counts = {"processed": 0, "done": 0, "retry": 0, "failed": 0, "invalid": 0}
    while counts["processed"] < limit:
        batches = consumer.poll(timeout_ms=1000, max_records=1)
        records = [record for batch in batches.values() for record in batch]
        if not records:
            break
        if len(records) != 1:
            raise ValueError("Azure consumer must poll one message before committing")
        raw = records[0].value
        counts["processed"] += 1
        try:
            if isinstance(raw, (bytes, str)):
                if len(raw) > 4096:
                    raise ValueError("oversized Azure message")
                raw = json.loads(raw)
            message = validate_message(raw)
        except (ValueError, TypeError, KeyError):
            LOG.error("Invalid Azure queue message; retiring without source access")
            counts["invalid"] += 1
        else:
            try:
                handle_message(engine, message, reader, now=now, replay_days=replay_days)
            except RetriesExhausted:
                LOG.error("Azure retries exhausted account=%s day=%s machine=%s retry=%d",
                          message["account_id"], message["usage_date"], message["machine_id"], message["retry"])
                counts["failed"] += 1
            except Exception as exc:  # noqa: BLE001 -- retry only this message; never log SDK/SQL payloads.
                retry = {**message, "retry": message["retry"] + 1}
                producer.publish(retry, key=message_key(retry))
                LOG.warning("Azure message requeued day=%s machine=%s retry=%d error=%s",
                            message["usage_date"], message["machine_id"], retry["retry"], azure.error_class(exc))
                counts["retry"] += 1
            else:
                counts["done"] += 1
        # No commit if SQL processing/retry publishing/terminal reporting escapes.
        # At most one polled record means this cannot skip unfinished partition offsets.
        consumer.commit()
    return counts
