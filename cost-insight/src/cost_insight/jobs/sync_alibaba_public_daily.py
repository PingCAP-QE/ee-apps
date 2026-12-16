"""Opt-in Alibaba T-2 policy: append empty days, never correct published history."""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import text

from cost_insight.jobs.sync_pub_ci_qa_billing import (
    ReplacementAuthority,
    _assert_registry,
    reference_digest,
    sync_billing_day,
)
from cost_insight.sources.pub_ci_qa_billing_export import (
    CUTOVER,
    PROFILE,
    BillingScope,
    QueryBudget,
    canonical_json,
    fetch_alibaba_billing_day,
)

ACCOUNT_ID = '5028760335873601'
POLICY = 'alibaba-public-daily-t2-v1'
PREFIX = f'pub_billing:alibaba:{ACCOUNT_ID}:'
# Modern Shanghai dates (the cutover is 2026) do not require OS tzdata in jobs images.
SHANGHAI = timezone(timedelta(hours=8), 'Asia/Shanghai')
MAX_STATE_ROWS = 100_000
_BINDING_KEYS = frozenset((
    'profile', 'vendor', 'account_id', 'usage_date', 'billing_periods', 'input_digest',
    'owner', 'run_id', 'lookup_digest', 'tcms_allocation_table', 'revision',
    'authorization_id', 'predecessor', 'legacy_snapshot',
))


def _validate_state(row, day):
    wm = row['watermark_json']
    wm = json.loads(wm) if isinstance(wm, str) else wm
    if not isinstance(wm, dict) or not _BINDING_KEYS <= wm.keys():
        raise ValueError('Alibaba public day binding is incomplete')
    digest = hashlib.sha256(canonical_json({key: wm[key] for key in _BINDING_KEYS}).encode()).hexdigest()
    if (wm.get('binding_digest') != digest or wm.get('materialization_version') != 'pub_' + digest[:60]
            or (wm['profile'], wm['vendor'], wm['account_id'], wm['usage_date']) != (
                PROFILE, 'alibaba', ACCOUNT_ID, day.isoformat())):
        raise ValueError('Alibaba public day binding is damaged')
    if wm.get('stage') == 'complete':
        if (row['last_status'] != 'succeeded' or row['queue_name'] is not None
                or row['active_materialization_version'] != wm['materialization_version']):
            raise ValueError('Alibaba completed day publication/status changed')
    elif (wm.get('stage') != 'pending' or row['last_status'] not in ('running', 'failed')
          or wm['owner'] != POLICY or wm['run_id'] != day.isoformat()
          or wm['authorization_id'] != POLICY or wm['predecessor'] is not None
          or wm['legacy_snapshot'] is not None or wm['tcms_allocation_table'] is not None
          or wm['revision'] != 'sha256:' + wm['input_digest']):
        raise ValueError('Alibaba pending day is not owned by this daily policy')
    if wm['stage'] == 'pending':
        queue = row['queue_watermark']
        queue = json.loads(queue) if isinstance(queue, str) else queue
        stamp = wm.get('queue_stamp')
        if (not isinstance(queue, dict) or row['queue_status'] != 'pending'
                or not isinstance(stamp, str) or re.fullmatch('[0-9a-f]{32}', stamp) is None
                or queue.get('generation') != stamp or queue.get('profile') != PROFILE
                or queue.get('binding_digest') != digest
                or row['active_materialization_version'] not in (None, wm['materialization_version'])):
            raise ValueError('Alibaba pending day queue/publication changed')
    return wm


def run_sync_alibaba_public_daily(engine, *, account_id: str, enabled: bool = False,
                                  client=None, client_factory=None, now: datetime | None = None) -> dict:
    if not enabled:
        raise ValueError('Public billing requires explicit opt-in --enable-pub-billing')
    if account_id != ACCOUNT_ID:
        raise ValueError('Alibaba daily policy requires its approved account')
    now = now or datetime.now(SHANGHAI)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('Alibaba daily policy requires an aware clock')
    target = now.astimezone(SHANGHAI).date() - timedelta(days=2)
    result = {'account_id': account_id, 'target_usage_date': target.isoformat(),
              'completed_usage_dates': []}
    if target < CUTOVER:
        return result
    with engine.connect() as c:
        scope = BillingScope('alibaba', account_id, CUTOVER, (CUTOVER,))
        _assert_registry(c, SimpleNamespace(scope=scope))
        rows = c.execute(text(
            'SELECT s.job_name,s.watermark_json,s.last_status,q.job_name AS queue_name,'
            'q.watermark_json AS queue_watermark,q.last_status AS queue_status,'
            'p.active_materialization_version FROM cost_job_state s '
            "LEFT JOIN cost_job_state q ON q.job_name=REPLACE(s.job_name,'pub_billing:','daily_attribution:') "
            'LEFT JOIN cost_resource_serving_publication p ON p.vendor=:vendor AND p.account_id=:account '
            "AND p.usage_date=SUBSTR(s.job_name,LENGTH(:prefix)+1) AND p.basis_key='native' "
            'WHERE s.job_name>=:first AND s.job_name<=:last ORDER BY s.job_name LIMIT :limit'
        ), {'vendor': 'alibaba', 'account': account_id, 'prefix': PREFIX,
            'first': PREFIX + CUTOVER.isoformat(), 'last': PREFIX + target.isoformat(),
            'limit': MAX_STATE_ROWS + 1}).mappings().all()
    if len(rows) > MAX_STATE_ROWS:
        raise ValueError('Alibaba daily state read budget exceeded')
    states = {row['job_name']: row for row in rows}
    budget = QueryBudget()
    day = CUTOVER
    with ExitStack() as resources:
        while day <= target:
            row = states.get(PREFIX + day.isoformat())
            previous = _validate_state(row, day) if row else None
            if previous and previous['stage'] == 'complete':
                day += timedelta(days=1)
                continue
            if client is None:
                client = client_factory()
                resources.callback(client.close)
            frozen = fetch_alibaba_billing_day(client, day, budget=budget)
            frozen = replace(frozen, revision='sha256:' + frozen.input_digest)
            if previous and (previous['input_digest'] != frozen.input_digest
                             or previous['billing_periods'] != [p.isoformat() for p in frozen.scope.billing_periods]):
                raise ValueError('Alibaba pending input changed; no automatic correction is authorized')
            with engine.connect() as c:
                lookup = reference_digest(c, frozen.scope)
            if previous and lookup != previous['lookup_digest']:
                raise ValueError('Alibaba pending attribution lookup changed')
            authority = ReplacementAuthority(frozen.input_digest, frozen.scope.billing_periods,
                frozen.revision, POLICY, complete_day=True)
            state = sync_billing_day(engine, frozen, owner=POLICY, run_id=day.isoformat(),
                lookup_digest=lookup, authority=authority, enabled=True, require_empty_first_day=True)
            if state['stage'] != 'complete':
                raise ValueError('Alibaba daily publication did not complete')
            result['completed_usage_dates'].append(day.isoformat())
            day += timedelta(days=1)
    return result
