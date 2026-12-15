"""Single-message recovery worker, mounted beside ops.py in /run/config.

Reuse the released Azure handler unchanged. This is not the shared worker CLI or
permission to publish a day, reset offsets, delete facts, or declare completion.
"""
import json
import logging
from datetime import date
from time import monotonic

from pymysql.err import OperationalError as MySQLOperationalError
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from cost_insight.common.db_retry import is_transport_disconnect
from cost_insight.utilization import azure, azure_queue
from cost_insight.utilization.schema import machines

LOG = logging.getLogger(__name__)
DB_ERROR_LIMIT = 5
# Local recovery policy only: network connect/read/write, lock wait and deadlock.
_TRANSIENT_DB_CODES = {2003, 2006, 2013, 1205, 1213}


class WorkerStopped(RuntimeError):
    """Fail closed with static diagnostics, never an SDK/SQL exception payload."""


def _db_code(error):
    origin = error.orig if isinstance(error, DBAPIError) else error
    if isinstance(origin, MySQLOperationalError) and origin.args:
        code = origin.args[0]
        if type(code) is int:
            return code
    return None


def _fact(engine, message):
    # Same exact-key SELECT as ops.fact; never infer persistence from reader.last.
    keys = {key: message[key] for key in ("account_id", "region", "machine_id")}
    keys.update(cluster_id="", usage_date=date.fromisoformat(message["usage_date"]))
    with engine.connect() as connection:
        row = connection.execute(select(machines).where(
            *(machines.c[key] == value for key, value in keys.items())
        )).mappings().first()
    return dict(row) if row is not None else None


def _verify(before, after, message, reader):
    if after is None:
        raise ValueError("fact transaction did not persist")
    if (after["resource_class"] != message["resource_class"]
            or after["cpu_sample_minutes"] != 0 or after["memory_sample_minutes"] != 0):
        raise ValueError("SQL source identity or unknown duration mismatch")
    values = reader.last[message["machine_id"]]
    for metric in ("cpu", "memory"):
        avg, peak = metric + "_percent_sum", metric + "_peak_percent"
        if before is not None and before[peak] is not None:
            if (after[avg], after[peak]) != (before[avg], before[peak]):
                raise ValueError("ordinary delivery overwrote a known metric pair")
        elif (values[metric + "_peak_percent"] is not None
              and (after[avg], after[peak]) != (values[metric + "_avg_percent"],
                                               values[metric + "_peak_percent"])):
            raise ValueError("database values differ from measured native values")
        if after[avg] is None or after[peak] is None or not 0 <= after[avg] <= after[peak] <= 100:
            raise ValueError("SQL metrics remain incomplete or invalid")


def process_one(engine, reader, consumer, producer, *, day, replay_days,
                record_bypass, consecutive_db_errors):
    """Return None on empty poll, otherwise done/retry/bypass and input retry.

    The caller owns the sole partition and carries consecutive_db_errors across
    calls (including resumed input retry=1). record_bypass must durably and
    idempotently persist the identity before returning; any failure escapes with
    no ACK. A bypass is incomplete, never a successful measurement.
    """
    if (type(day) is not str or date.fromisoformat(day).isoformat() != day
            or type(consecutive_db_errors) is not int or consecutive_db_errors < 0):
        raise ValueError("invalid worker day or database error counter")
    if consecutive_db_errors >= DB_ERROR_LIMIT:
        raise WorkerStopped("consecutive database error limit reached")
    batches = consumer.poll(timeout_ms=1000, max_records=1)
    records = [record for batch in batches.values() for record in batch]
    if not records:
        return None
    if len(records) != 1 or len(batches) != 1:
        raise WorkerStopped("expected exactly one record from the owned partition")
    started, phase = monotonic(), "validate"
    message = None
    reader.last = None
    try:
        raw = records[0].value
        if isinstance(raw, (bytes, str)):
            if len(raw) > 4096:
                raise ValueError("oversized Azure message")
            raw = json.loads(raw)
        message = azure_queue.validate_message(raw)
        if (message["usage_date"] != day or message["recompute"]
                or message["billed_minutes"] is not None or not message["memory_supported"]
                or message["retry"] > azure_queue.MAX_RETRIES):
            raise ValueError("unexpected window or recovery message contract")
        azure.validate_day(date.fromisoformat(day), replay_days=replay_days)
        phase = "pre_read"
        before = _fact(engine, message)
        phase = "handle_message"
        azure_queue.handle_message(engine, message, reader, replay_days=replay_days)
        # Only a successful handler reaches the success assertion. MissingMetrics
        # may have persisted partial facts; it is not evidence of complete SQL.
        phase = "post_read"
        after = _fact(engine, message)
        phase = "verify"
        _verify(before, after, message, reader)
    except Exception as error:  # noqa: BLE001 -- classify narrowly and redact before reporting.
        code = _db_code(error)
        database_error = isinstance(error, DBAPIError) or code is not None
        transient_db = database_error and (
            is_transport_disconnect(error) or code in _TRANSIENT_DB_CODES
        )
        missing = phase == "handle_message" and isinstance(error, azure_queue.MissingMetrics)
        transient_source = (phase == "handle_message" and not database_error
                            and azure.transient_error(error))
        counter = consecutive_db_errors + 1 if database_error else 0
        diagnostic = {
            "phase": phase, "db_code": code, "http_status": azure.http_status(error),
            "error_class": ("DatabaseError" if database_error else azure.error_class(error)),
            "elapsed_ms": round((monotonic() - started) * 1000),
            "consecutive_db_errors": counter,
        }
        # Unknown programs, malformed data, identity/raw/SQL mismatches, auth and
        # permissions are not machine gaps. No retry, bypass, or ACK for them.
        if not (transient_db or missing or transient_source) or counter >= DB_ERROR_LIMIT:
            LOG.error("Azure recovery stopped diagnostic=%s", json.dumps(diagnostic, sort_keys=True))
            raise WorkerStopped(json.dumps(diagnostic, sort_keys=True)) from None
        reason = ("verification_unavailable" if transient_db and phase == "post_read"
                  else "database_error" if transient_db
                  else "missing_metrics" if missing else "source_transient")
        result = {key: message[key] for key in ("region", "machine_id", "resource_class", "retry")}
        result.update(inserted=False, reason=reason, **diagnostic)
        if message["retry"] < azure_queue.MAX_RETRIES:
            retry = {**message, "retry": message["retry"] + 1}
            # The released transport waits for acks=all before publish returns.
            producer.publish(retry, key=azure_queue.message_key(retry))
            result["status"] = "retry"
        else:
            entry = {key: message[key] for key in ("account_id", "region", "machine_id", "resource_class")}
            entry.update(day=day, retry=message["retry"], attempts=message["retry"] + 1,
                         reason=reason, **diagnostic)
            record_bypass(entry)
            result["status"] = "bypass"
        LOG.warning("Azure recovery %s diagnostic=%s", result["status"],
                    json.dumps(diagnostic, sort_keys=True))
    else:
        result = {key: message[key] for key in ("region", "machine_id", "resource_class", "retry")}
        result.update(status="done", inserted=before is None, consecutive_db_errors=0)
    # SQL + verification, confirmed requeue, or durable bypass precedes ACK.
    # Do not catch publish/persistence/commit failures or advance another offset.
    consumer.commit()
    return result
