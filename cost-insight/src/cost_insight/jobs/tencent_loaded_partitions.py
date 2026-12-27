"""Exact, operator-approved loaded observations; never infer history from a watermark."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from sqlalchemy import inspect, text

from cost_insight.jobs import resource_current as p
from cost_insight.jobs import state_store

TABLE = 'cost_bq_export_summary_daily'
EVIDENCE_ENV = 'COST_INSIGHT_TENCENT_LOADED_BASE_EVIDENCE'
SCOPE_KEY = 'current_partition_scope'
HISTORY_GRADES = frozenset({'historical_eof_count', 'historical_eof_key_amount'})
IGNORED = {'id', 'created_at', 'updated_at', 'source_export_time'}


def business_fields(connection):
    return sorted(col['name'] for col in inspect(connection).get_columns(TABLE) if col['name'] not in IGNORED)


def row_digest(row, fields):
    value = {key: row.get(key) for key in fields}
    for key, item in value.items():
        if item is None:
            continue
        if key in ('list_cost', 'effective_cost', 'credit_amount', 'net_cost'):
            value[key] = format(Decimal(str(item)).quantize(Decimal('0.000000001'), rounding=ROUND_HALF_UP), 'f')
        elif key.endswith('_json') and isinstance(item, str):
            value[key] = json.loads(item)
        elif isinstance(item, date):
            value[key] = item.isoformat()
    return p.digest(value)


def snapshot(rows, fields):
    """Order-independent digest of ALL persisted business columns, including NULLs."""
    hashes, partitions, identities = [], {}, set()
    for row in rows:
        day = str(row['export_partition_date'])
        identity = (day, row['source_row_hash'])
        if identity in identities:
            raise p.CurrentConflict('Tencent observation has duplicate persisted identities')
        identities.add(identity)
        fingerprint = row_digest(row, fields)
        hashes.append(fingerprint)
        partitions.setdefault(day, []).append(fingerprint)
    return {'row_count': len(hashes), 'business_digest': p.digest(sorted(hashes)),
        'partitions': {day: {'row_count': len(values), 'business_digest': p.digest(sorted(values))}
                       for day, values in sorted(partitions.items())}}


def read_window(connection, w):
    return [dict(row) for row in connection.execute(text('SELECT * FROM '+TABLE+' WHERE '+p.where()), w).mappings()]


def freeze_loaded_window(connection, w, history):
    """Read-only helper for an authorized operator, NOT automatic admission.

    history must enumerate independently verified *complete BillDay* observations:
    {day: {grade, completion_ref, complete_partition_row_count}}. The returned file
    explicitly accepts current loaded content, not original payload immutability.
    """
    if w['vendor'] != 'tencent':
        raise ValueError('Tencent evidence requires a Tencent window')
    frozen = snapshot(read_window(connection, w), business_fields(connection))
    if set(history) != set(frozen['partitions']) or not history:
        raise p.CurrentConflict('History must exactly cover the loaded window partitions')
    for day, proof in history.items():
        _require_history(proof)
        count = connection.execute(text('SELECT COUNT(*) FROM '+TABLE+
            ' WHERE vendor=:vendor AND account_id=:account_id AND export_partition_date=:day'),
            {**w, 'day': day}).scalar_one()
        if count != proof['complete_partition_row_count']:
            raise p.CurrentConflict('Historical completion count differs from loaded complete partition')
        frozen['partitions'][day]['history'] = proof
    frozen['control_digest'] = p.digest(p.load(connection, w))
    return frozen


def _require_history(proof):
    if (not isinstance(proof, dict) or proof.get('grade') not in HISTORY_GRADES
            or not isinstance(proof.get('completion_ref'), str) or not proof['completion_ref'].strip()
            or type(proof.get('complete_partition_row_count')) is not int
            or proof['complete_partition_row_count'] <= 0):
        raise p.CurrentConflict('Missing verified historical completion provenance')


def _admission_evidence(connection, w, rows, fields):
    path = os.environ.get(EVIDENCE_ENV)
    if not path:
        raise p.CurrentConflict('Protected Tencent window requires explicit loaded-base evidence')
    try:
        evidence = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise p.CurrentConflict('Cannot read Tencent loaded-base evidence') from exc
    if (evidence.get('version') != 1 or evidence.get('vendor') != 'tencent'
            or evidence.get('account_sha256') != hashlib.sha256(w['account_id'].encode()).hexdigest()
            or evidence.get('contract') != 'accepted_loaded_observations_v1'):
        raise p.CurrentConflict('Tencent loaded-base evidence identity/contract mismatch')
    approved = evidence.get('windows', {}).get(w['usage_date'])
    actual = snapshot(rows, fields)
    if not isinstance(approved, dict) or not actual['partitions']:
        raise p.CurrentConflict('Protected Tencent window is not approved')
    if approved.get('control_digest') != p.digest(p.load(connection, w)):
        raise p.CurrentConflict('Tencent frozen protected control changed')
    expected_parts = approved.get('partitions', {})
    if (approved.get('row_count') != actual['row_count']
            or approved.get('business_digest') != actual['business_digest']
            or expected_parts.keys() != actual['partitions'].keys()):
        raise p.CurrentConflict('Tencent frozen loaded base changed')
    for day, part in actual['partitions'].items():
        expected = expected_parts[day]
        _require_history(expected.get('history'))
        if any(expected.get(key) != value for key, value in part.items()):
            raise p.CurrentConflict('Tencent frozen loaded partition changed')
        count = connection.execute(text('SELECT COUNT(*) FROM '+TABLE+
            ' WHERE vendor=:vendor AND account_id=:account_id AND export_partition_date=:day'),
            {**w, 'day': day}).scalar_one()
        if count != expected['history']['complete_partition_row_count']:
            raise p.CurrentConflict('Tencent complete partition count changed since historical acceptance')
    return approved


def register_partition(source, *, state_job_name, watermark, account, bill_day, incoming_rows, windows, profile):
    """Persist replay contract and admit under ALL old/new W locks, before raw SQL."""
    saved = watermark.get(SCOPE_KEY)
    recovering = isinstance(saved, dict) and saved.get('bill_day') == str(bill_day)
    if recovering:
        if saved.get('account') != account or saved.get('kind') != 'tencent_loaded_partition_v1':
            raise p.CurrentConflict('Tencent persisted partition scope is invalid')
        original_days = saved.get('usage_manifest', [])
        if not original_days or not {str(day) for day in windows} <= set(original_days):
            raise p.CurrentConflict('Tencent recovery changed its complete usage manifest')
        windows = {date.fromisoformat(day) for day in original_days}
    manifest = [p.window('tencent', account, day) for day in sorted(windows)]
    with source.engine.begin() as c:
        def json_value(path):
            expression = f"JSON_EXTRACT(watermark_json, '{path}')"
            return expression if c.dialect.name == 'sqlite' else 'JSON_UNQUOTE('+expression+')'
        pending = c.execute(text('SELECT watermark_json FROM cost_job_state WHERE '
            + json_value('$.W.vendor')+'=:vendor AND '+json_value('$.W.account_id')+'=:account '
            'AND '+json_value('$.inputs.S.scope.bill_day')+'=:bill_day AND '
            +json_value('$.inputs.S.status')+" IN ('running','failed','unknown')"),
            {'vendor': 'tencent', 'account': account, 'bill_day': str(bill_day)}).scalars()
        for raw in pending:
            state = state_store._parse_watermark(raw)
            if not recovering or state['inputs']['S']['scope'] != saved or state['W'] not in manifest:
                raise p.CurrentConflict('Tencent original complete recovery manifest is missing or changed')
        states = {w['usage_date']: p.lock(c, w, create_mode='live') for w in sorted(manifest, key=p.canonical)}
        fields = business_fields(c)
        incoming = list(incoming_rows())
        payload = snapshot(incoming, fields)
        loaded = {w['usage_date']: read_window(c, w) for w in manifest}
        retained = {day: [r for r in rows if str(r['export_partition_date']) != str(bill_day)]
                    for day, rows in loaded.items()}
        base = {day: snapshot(rows, fields) for day, rows in retained.items()}
        if recovering:
            scope = saved
            if scope.get('payload') != payload or scope.get('base') != base:
                raise p.CurrentConflict('Tencent same-scope recovery payload/base digest mismatch; manual resolution required')
            for state in states.values():
                slot = state['inputs'].get('S', {})
                if slot.get('status') in ('running', 'unknown', 'failed') and slot.get('scope') != scope:
                    raise p.CurrentConflict('Tencent recovery does not match all original source windows')
        else:
            scope = {'kind': 'tencent_loaded_partition_v1', 'bill_day': str(bill_day), 'account': account,
                'usage_manifest': [w['usage_date'] for w in manifest], 'base': base,
                'payload': payload, 'accepted_history': {}}
        candidates = [r for rows in retained.values() for r in rows] + incoming
        expected = {w['usage_date']: snapshot((r for r in candidates if str(r['usage_date']) == w['usage_date']), fields)
                    for w in manifest}
        if recovering and scope.get('candidate') != expected:
            raise p.CurrentConflict('Tencent frozen candidate changed')
        scope['candidate'] = expected

        unchanged_revisions = {}
        registered = False

        def before_takeover(connection, w):
            if recovering:
                raise p.CurrentConflict('Tencent recovery cannot newly admit a protected window')
            # Called only AFTER the native full-business comparison found change.
            scope['accepted_history'][w['usage_date']] = _admission_evidence(
                connection, w, loaded[w['usage_date']], fields)

        def guard(connection):
            # Full business reads occur only at registration/reentry and final
            # completion. Page transactions use the original all-W lock/fence.
            for w in sorted(manifest, key=p.canonical):
                state = p.lock(connection, w)
                if w['usage_date'] in unchanged_revisions and state['source_revision'] != unchanged_revisions[w['usage_date']]:
                    raise p.CurrentConflict('Tencent unchanged manifest window changed during source write')
            if source.attempt is not None:
                for w in source.attempt['windows']:
                    p.input_guard(connection, source.attempt, w)
            job = state_store.get_job_state(connection, state_job_name, for_update=True)
            if (not job or job.watermark.get(state_store.CURRENT_SOURCE_OWNER) != source.owner
                    or (registered and job.watermark.get(SCOPE_KEY) != scope)):
                raise p.CurrentConflict('Tencent original partition checkpoint superseded')

        def complete(connection):
            old_days = {str(d) for d in connection.execute(text('SELECT DISTINCT usage_date FROM '+TABLE+
                ' WHERE vendor=:vendor AND account_id=:account_id AND export_partition_date=:day'),
                {'vendor': 'tencent', 'account_id': account, 'day': bill_day}).scalars()}
            if not old_days <= set(scope['usage_manifest']):
                raise ValueError('Tencent completed partition exceeds original usage manifest')
            for w in manifest:
                if snapshot(read_window(connection, w), fields) != expected[w['usage_date']]:
                    raise ValueError('Tencent completed source differs from frozen full business candidate')

        # W -> job ordering matches every guarded write and protocol recovery.
        job = state_store.get_job_state(c, state_job_name, for_update=True)
        if not job or job.watermark.get(state_store.CURRENT_SOURCE_OWNER) != source.owner:
            raise p.CurrentConflict('Tencent source owner superseded before registration')
        source.transaction_guard, source.on_complete = guard, complete
        source.register_changed(manifest, scope, candidates, replacement=True,
            detail_profile=profile, connection=c, before_takeover=before_takeover)
        # Admission evidence, exact S scope and original checkpoint commit atomically.
        watermark[SCOPE_KEY] = scope
        state_store.checkpoint_job_watermark(c, state_job_name, watermark)
        registered = True
        unchanged_revisions.update({w['usage_date']: p.load(c, w)['source_revision']
            for w in manifest if w['usage_date'] not in source.selected})
    return scope
