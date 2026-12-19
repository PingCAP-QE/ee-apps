"""Opt-in Shanghai T-3 first imports; never replay completed public billing days."""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import ExitStack
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import bindparam, inspect, text

from cost_insight.jobs.refresh_attribution_daily import _quote_table_identifier
from cost_insight.jobs.sync_pub_ci_qa_billing import (
    ReplacementAuthority,
    _assert_registry,
    reference_digest,
    sync_billing_day,
    validate_current_receipt,
)
from cost_insight.sources.pub_ci_qa_billing_export import (
    CUTOVER,
    F04,
    PROFILE,
    BillingScope,
    QueryBudget,
    canonical_json,
    fetch_daily_billing_day,
)

DAILY_ACCOUNTS = {
    'gcp': frozenset(('pingcap-testing-account', 'qa-infra-dev', 'gcp-qa-system-testing-dev',
                      'qa-kernel-test', 'gcp-qa-dbaas-dev')),
    'aws': frozenset(('131464424160', '296171618728', '380838443567', '676546228356',
                      '986330900858')),
    'azure': frozenset(('aaa5414d-7537-4e24-99bd-a7a841221810',)),
    'alibaba': frozenset(('5028760335873601',)),
}
# Keep existing Alibaba bindings resumable; changing the cutoff does not rename ownership.
ALIBABA_POLICY = 'alibaba-public-daily-t2-v1'
POLICY = 'public-billing-daily-t3-v1'
SHANGHAI = timezone(timedelta(hours=8), 'Asia/Shanghai')
MAX_STATE_ROWS = 100_000
# Observed F04 single-day dry scan: 535,328,568 bytes. Reserve bounded headroom only here.
F04_QUERY_SCAN_BYTES = 640 * 1024**2
_BINDING_KEYS = frozenset((
    'profile', 'vendor', 'account_id', 'usage_date', 'billing_periods', 'input_digest',
    'owner', 'run_id', 'lookup_digest', 'tcms_allocation_table', 'revision',
    'authorization_id', 'predecessor', 'legacy_snapshot',
))


def validate_daily_account(vendor, account_id):
    if account_id not in DAILY_ACCOUNTS.get(vendor, ()):
        raise ValueError('Unapproved public billing daily account')


def _validate_state(row, day, vendor, account_id, tcms_allocation_table):
    wm = row['watermark_json']
    wm = json.loads(wm) if isinstance(wm, str) else wm
    if not isinstance(wm, dict) or not _BINDING_KEYS <= wm.keys():
        raise ValueError('Public day binding is incomplete')
    digest = hashlib.sha256(canonical_json({key: wm[key] for key in _BINDING_KEYS}).encode()).hexdigest()
    if (wm.get('binding_digest') != digest or wm.get('materialization_version') != 'pub_' + digest[:60]
            or (wm['profile'], wm['vendor'], wm['account_id'], wm['usage_date']) != (
                PROFILE, vendor, account_id, day.isoformat())):
        raise ValueError('Public day binding is damaged')
    if (not isinstance(wm['input_digest'], str)
            or re.fullmatch('[0-9a-f]{64}', wm['input_digest']) is None
            or not isinstance(wm['billing_periods'], list) or not wm['billing_periods']):
        raise ValueError('Public day input binding is invalid')
    periods = tuple(date.fromisoformat(p) for p in wm['billing_periods'])
    BillingScope(vendor, account_id, day, periods)
    from cost_insight.jobs import resource_current as current
    protocol = wm.get('serving_protocol', 'old')
    if protocol not in ('old', 'current_v1'):
        raise ValueError('Unknown public serving protocol')
    if ((protocol == 'current_v1' and not current.enabled())
            or (wm.get('stage') != 'complete' and (protocol == 'current_v1') != current.enabled())):
        raise ValueError('Public serving protocol cannot change on recovery')
    policy = ALIBABA_POLICY if vendor == 'alibaba' else POLICY
    if wm.get('stage') == 'complete':
        # Completed manual historical bindings are valid predecessors for daily append.
        if protocol == 'current_v1':
            validate_current_receipt(current.window(vendor, account_id, day), wm,
                                     row.get('current_control'), row.get('current_certificate'))
        if (row['last_status'] != 'succeeded' or row['queue_name'] is not None
                or (wm.get('serving_protocol', 'old') == 'old'
                    and row['active_materialization_version'] != wm['materialization_version'])):
            raise ValueError('Completed day publication/status changed')
    elif (wm.get('stage') != 'pending' or row['last_status'] not in ('running', 'failed')
          or wm['owner'] != policy or wm['run_id'] != day.isoformat()
          or wm['authorization_id'] != policy or wm['predecessor'] is not None
          or wm['legacy_snapshot'] is not None
          or wm['tcms_allocation_table'] != tcms_allocation_table
          or wm['revision'] != 'sha256:' + wm['input_digest']):
        raise ValueError('Pending day is not owned by this daily policy')
    if wm['stage'] == 'pending':
        queue = row['queue_watermark']
        queue = json.loads(queue) if isinstance(queue, str) else queue
        stamp = wm.get('queue_stamp')
        if (not isinstance(queue, dict) or row['queue_status'] != 'pending'
                or not isinstance(stamp, str) or re.fullmatch('[0-9a-f]{32}', stamp) is None
                or queue.get('generation') != stamp or queue.get('profile') != PROFILE
                or queue.get('binding_digest') != digest
                or row['active_materialization_version'] not in (None, wm['materialization_version'])):
            raise ValueError('Pending day queue/publication changed')
    return wm


def run_sync_public_billing_daily(engine, *, vendor: str, account_id: str, enabled: bool = False,
                                   tcms_allocation_table: str | None = None, client=None,
                                   client_factory=None, now: datetime | None = None) -> dict:
    if not enabled:
        raise ValueError('Public billing requires explicit opt-in --enable-pub-billing')
    validate_daily_account(vendor, account_id)
    if vendor in ('aws', 'azure'):
        if not tcms_allocation_table:
            raise ValueError('AWS/Azure daily billing requires a TCMS allocation table')
        _quote_table_identifier(tcms_allocation_table)
    else:
        tcms_allocation_table = None
    now = now or datetime.now(SHANGHAI)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('Public daily policy requires an aware clock')
    target = now.astimezone(SHANGHAI).date() - timedelta(days=3)
    result = {'account_id': account_id, 'target_usage_date': target.isoformat(),
              'completed_usage_dates': []}
    if target < CUTOVER:
        return result
    prefix = f'pub_billing:{vendor}:{account_id}:'
    queue_prefix = f'daily_attribution:{vendor}:{account_id}:'
    from cost_insight.jobs import resource_current as current
    with engine.connect() as c:
        scope = BillingScope(vendor, account_id, CUTOVER, (CUTOVER,))
        _assert_registry(c, SimpleNamespace(scope=scope))
        has_legacy = not current.enabled() or inspect(c).has_table('cost_resource_serving_publication')
        pointer = 'p.active_materialization_version' if has_legacy else 'NULL AS active_materialization_version'
        legacy_join = ('LEFT JOIN cost_resource_serving_publication p ON p.vendor=:vendor AND p.account_id=:account '
            "AND p.usage_date=SUBSTR(s.job_name,LENGTH(:prefix)+1) AND p.basis_key='native' "
            if has_legacy else '')
        rows = c.execute(text(
            'SELECT s.job_name,s.watermark_json,s.last_status,q.job_name AS queue_name,'
            'q.watermark_json AS queue_watermark,q.last_status AS queue_status,'
            + pointer + ' FROM cost_job_state s '
            "LEFT JOIN cost_job_state q ON q.job_name=REPLACE(s.job_name,'pub_billing:','daily_attribution:') "
            + legacy_join +
            'WHERE s.job_name>=:first AND s.job_name<=:last ORDER BY s.job_name LIMIT :limit'
        ), {'vendor': vendor, 'account': account_id, 'prefix': prefix,
            'first': prefix + CUTOVER.isoformat(), 'last': prefix + target.isoformat(),
            'limit': MAX_STATE_ROWS + 1}).mappings().all()
        if len(rows) > MAX_STATE_ROWS:
            raise ValueError('Public daily state read budget exceeded')
        states = {row['job_name']: dict(row) for row in rows}
        queues = c.execute(text('SELECT job_name FROM cost_job_state WHERE job_name>=:first '
            'AND job_name<=:last ORDER BY job_name LIMIT :limit'),
            {'first': queue_prefix + CUTOVER.isoformat(), 'last': queue_prefix + target.isoformat(),
             'limit': MAX_STATE_ROWS + 1}).scalars().all()
        if len(queues) > MAX_STATE_ROWS:
            raise ValueError('Public daily queue read budget exceeded')
        if any(prefix + name[len(queue_prefix):] not in states for name in queues):
            raise ValueError('First daily import conflicts with an existing attribution queue')
        current_days = {}
        for row in states.values():
            wm = row['watermark_json']
            wm = json.loads(wm) if isinstance(wm, str) else wm
            if isinstance(wm, dict) and wm.get('serving_protocol') == 'current_v1':
                day = date.fromisoformat(row['job_name'][len(prefix):])
                current_days[current.job_name(current.window(vendor, account_id, day))] = row
        if current_days:
            names = list(current_days)
            for offset in range(0, len(names), 500):
                controls = c.execute(text('SELECT job_name,watermark_json FROM cost_job_state WHERE job_name IN :names')
                    .bindparams(bindparam('names', expanding=True)), {'names': names[offset:offset+500]}).mappings()
                for control in controls:
                    wm = control['watermark_json']
                    current_days[control['job_name']]['current_control'] = json.loads(wm) if isinstance(wm, str) else wm
            certificates = c.execute(text(f'SELECT * FROM {current.PUBLICATION} WHERE vendor=:vendor '
                'AND account_id=:account AND usage_date BETWEEN :first AND :last LIMIT :limit'),
                {'vendor': vendor, 'account': account_id, 'first': CUTOVER, 'last': target,
                 'limit': MAX_STATE_ROWS + 1}).mappings().all()
            if len(certificates) > MAX_STATE_ROWS:
                raise ValueError('Public daily certificate read budget exceeded')
            for certificate in certificates:
                row = states.get(prefix + str(certificate['usage_date']))
                if row is not None:
                    row['current_certificate'] = certificate
    budget = QueryBudget(**({'per_query_scan_bytes': F04_QUERY_SCAN_BYTES} if account_id == F04 else {}))
    policy = ALIBABA_POLICY if vendor == 'alibaba' else POLICY
    day = CUTOVER
    with ExitStack() as resources:
        while day <= target:
            row = states.get(prefix + day.isoformat())
            previous = _validate_state(row, day, vendor, account_id, tcms_allocation_table) if row else None
            if previous and previous['stage'] == 'complete':
                day += timedelta(days=1)
                continue
            if client is None:
                if client_factory is None:
                    raise ValueError('Due public billing requires a source client factory')
                client = client_factory()
                resources.callback(client.close)
            frozen = fetch_daily_billing_day(client, vendor, account_id, day, budget=budget)
            frozen = replace(frozen, revision='sha256:' + frozen.input_digest)
            if previous and (previous['input_digest'] != frozen.input_digest
                             or previous['billing_periods'] != [p.isoformat() for p in frozen.scope.billing_periods]):
                raise ValueError('Pending input changed; no automatic correction is authorized')
            with engine.connect() as c:
                lookup = reference_digest(c, frozen.scope, tcms_allocation_table)
            if previous and lookup != previous['lookup_digest']:
                raise ValueError('Pending attribution lookup changed')
            authority = ReplacementAuthority(frozen.input_digest, frozen.scope.billing_periods,
                frozen.revision, policy, complete_day=True)
            state = sync_billing_day(engine, frozen, owner=policy, run_id=day.isoformat(),
                lookup_digest=lookup, authority=authority, enabled=True, require_empty_first_day=True,
                tcms_allocation_table=tcms_allocation_table)
            if state['stage'] != 'complete':
                raise ValueError('Daily public billing publication did not complete')
            result['completed_usage_dates'].append(day.isoformat())
            day += timedelta(days=1)
    return result
