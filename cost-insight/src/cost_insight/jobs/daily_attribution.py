"""Pending usage days for the scheduled attribution follow-up (not a MAX watermark)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from datetime import date
from uuid import uuid4

from sqlalchemy import text

from cost_insight.jobs import resource_current

LOG = logging.getLogger(__name__)


def _prefix(vendor: str, account: str) -> str:
    return f"daily_attribution:{vendor}:{account}:"


def enqueue_days(connection, vendor: str, account: str, days: Iterable[date]) -> None:
    # A new import supersedes even an in-flight refresh of the same date. Its
    # predecessor may not acknowledge the new work after it finishes publishing.
    prefix = _prefix(vendor, account)
    stamp = json.dumps({"generation": uuid4().hex})
    days = sorted(set(days))
    rows = [{"name": prefix + day.isoformat(), "stamp": stamp} for day in days]
    if not rows:
        return
    if resource_current.enabled():
        generation = json.loads(stamp)['generation']
        for day in days:
            resource_current.enqueue(connection, resource_current.window(vendor, account, day), generation)
    conflict = (
        "ON CONFLICT(job_name) DO UPDATE SET watermark_json=excluded.watermark_json"
        if connection.dialect.name == "sqlite"
        else "ON DUPLICATE KEY UPDATE watermark_json=VALUES(watermark_json)"
    )
    connection.execute(
        text(f"""INSERT INTO cost_job_state
        (job_name, watermark_json, last_status, last_started_at)
        VALUES (:name, :stamp, 'pending', CURRENT_TIMESTAMP) {conflict}"""),
        rows,
    )


def drain_days(
    engine,
    vendor: str,
    account: str,
    refresh: Callable[[date], object],
    *,
    yield_on_failure: bool = False,
) -> list[date]:
    """A string result is the just-published version (an empty string cannot ACK).

    Non-string legacy results require only the existing pointer/generation proof.
    Callbacks must not return unrelated status/job-id strings as their result.
    """
    prefix = _prefix(vendor, account)
    with engine.connect() as connection:
        pending = list(
            connection.execute(
                text("""SELECT job_name, watermark_json
            FROM cost_job_state WHERE job_name BETWEEN :first AND :last AND last_status='pending'
            ORDER BY last_started_at, job_name DESC"""),
                {
                    "first": prefix + date.min.isoformat(),
                    "last": prefix + date.max.isoformat(),
                },
            )
        )
    if not pending:
        return []
    # First give the freshest day a shot; then service older outstanding work
    # before newly admitted overlap corrections so a deadline can't starve it.
    newest = max(range(len(pending)), key=lambda i: pending[i][0])
    pending.insert(0, pending.pop(newest))
    failed = []
    for name, raw in pending:
        day = date.fromisoformat(name.removeprefix(prefix))
        payload = json.loads(raw) if isinstance(raw, str) else raw
        stamp = payload["generation"]
        if payload.get('profile') == 'pub_ci_qa_usd_v1':
            LOG.warning('Public billing day requires its frozen-input bound resume: %s', name)
            failed.append(day)
            continue
        try:
            result = refresh(day)
            expected_version = result if isinstance(result, str) else None
            if resource_current.enabled():
                w = resource_current.window(vendor, account, day)
                with engine.connect() as connection:
                    state = resource_current.load(connection, w)
                    cert = connection.execute(text(f'SELECT * FROM {resource_current.PUBLICATION} WHERE '+resource_current.where()),w).mappings().one()
                    request = {"W": w,"q": stamp,"s": state['inputs']['S']['generation'],
                        "run": state['writer']['run'],"epoch": cert['refresh_epoch'],
                        "r": cert['source_revision'],"output_digest": cert['output_digest']}
                resource_current.acknowledge(engine,w,request)
                continue
            with engine.begin() as connection:
                generation = (
                    "json_extract(watermark_json, '$.generation')"
                    if connection.dialect.name == "sqlite"
                    else "JSON_UNQUOTE(JSON_EXTRACT(watermark_json, '$.generation'))"
                )
                deleted = connection.execute(
                    text(f"""DELETE FROM cost_job_state
                    WHERE job_name=:name AND last_status='pending' AND {generation}=:stamp
                      AND EXISTS (SELECT 1 FROM cost_resource_serving_publication
                        WHERE basis_key='native' AND vendor=:vendor AND account_id=:account
                          AND usage_date=:day AND active_materialization_version <> ''
                          AND (:expected_version IS NULL
                               OR active_materialization_version=:expected_version))"""),
                    {"name": name, "stamp": stamp, "vendor": vendor, "account": account,
                     "day": day, "expected_version": expected_version},
                )
                if deleted.rowcount != 1:
                    LOG.warning("Refusing acknowledgement for %s/%s/%s: generation or publication changed",
                                vendor, account, day)
                    raise RuntimeError("Attribution generation or native publication changed")
        except Exception as exc:  # noqa: BLE001 - keep the failed day, allow independent work
            # Do not repeat SQL text / bound billing rows in the scheduler log.
            LOG.error(
                "Daily attribution remains pending: %s/%s/%s (%s)",
                vendor,
                account,
                day,
                type(exc).__name__,
            )
            failed.append(day)
            if yield_on_failure:
                break
    return failed
