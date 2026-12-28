"""Single-window current protocol. Readers do not depend on completion certificates."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import bindparam, text
from sqlalchemy.exc import StatementError

from cost_insight.common.row_utils import bind_decimal_rows
from cost_insight.jobs import state_store

DAILY = 'cost_resource_serving_current_daily'
PUBLICATION = 'cost_resource_serving_current_publication'
PREFIX = 'resource_current:'
LEASE_SECONDS = 600
LOG = logging.getLogger(__name__)


class CurrentConflict(RuntimeError):
    """Busy, superseded, incomplete or protected window; never assume success."""


class UnknownCommit(CurrentConflict):
    """No positive proof of a submitted transaction; do not replay its writes."""


def hide_statement_parameters(error):
    """Redact SQL parameters before wrapping, retaining original diagnostics/causes."""
    pending, seen = [error], set()
    while pending:
        exc = pending.pop()
        if exc is None or id(exc) in seen:
            continue
        seen.add(id(exc))
        if isinstance(exc, StatementError):
            exc.hide_parameters = True
        pending.extend((exc.__cause__, exc.__context__))


def enabled():
    value = os.environ.get('COST_RESOURCE_SERVING_MODE', 'old')
    if value not in ('old', 'new'):
        raise ValueError('COST_RESOURCE_SERVING_MODE must be old or new')
    return value == 'new'


def window(vendor, account_id, usage_date, basis_key='native'):
    if not vendor or vendor != vendor.lower().strip() or basis_key != 'native' or not account_id or account_id != account_id.strip():
        raise ValueError('Window requires canonical native/vendor/account identity')
    # Keep existing task identities stable; current data tables no longer store basis_key.
    return {'basis_key': basis_key, 'vendor': vendor, 'account_id': account_id,
                'usage_date': date.fromisoformat(str(usage_date)).isoformat()}


def canonical(value):
    def scalar(item):
        if isinstance(item, Decimal):
            return format(item, 'f')
        if isinstance(item, date):
            return item.isoformat()
        raise TypeError(type(item).__name__)
    return json.dumps(value, default=scalar, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def job_name(w):
    return PREFIX + digest(w)


def initial(w, mode):
    if mode not in ('copy', 'live', 'snapshot_only'):
        raise ValueError('Invalid current mode')
    return {'W': w, 'protocol_version': 1, 'mode': mode, 'source_revision': 0, 'inputs': {},
                'writer': {'epoch': 0, 'phase': 'idle'}, 'queue_gen': None,
                'queue_fulfilled': None, 'ack_receipt': None}


def load(connection, w):
    state = state_store.get_job_state(connection, job_name(w))
    if not state or state.watermark.get('W') != w:
        raise CurrentConflict('Missing or colliding current window control')
    return state.watermark


def lock(connection, w, *, create_mode=None):
    if connection.dialect.name != 'sqlite':
        # Only protocol transactions: no global setting or API transaction change.
        connection.execute(text("SET SESSION tidb_txn_mode='pessimistic'"))
    name = job_name(w)
    if create_mode:
        suffix = ('ON CONFLICT(job_name) DO NOTHING' if connection.dialect.name == 'sqlite'
                  else 'ON DUPLICATE KEY UPDATE job_name=job_name')
        connection.execute(text(f'''INSERT INTO cost_job_state(job_name,watermark_json,last_status)
            VALUES(:name,:payload,'never') {suffix}'''),
            {'name': name, 'payload': canonical(initial(w, create_mode))})
    if connection.dialect.name == 'sqlite':
        connection.execute(text('UPDATE cost_job_state SET job_name=job_name WHERE job_name=:name'), {'name':name})
    state = state_store.get_job_state(connection, name, for_update=True)
    if not state or state.watermark.get('W') != w:
        raise CurrentConflict('Missing or colliding current window control')
    return state.watermark


def save(connection, state):
    state_store.checkpoint_job_watermark(connection, job_name(state['W']), state, _current_control=True)


def database_now(connection):
    sql = ("SELECT CAST(strftime('%s','now') AS INTEGER)" if connection.dialect.name=='sqlite'
           else 'SELECT UNIX_TIMESTAMP(CURRENT_TIMESTAMP)')
    return int(connection.execute(text(sql)).scalar_one())


def revoke(connection, state):
    state['source_revision'] += 1
    connection.execute(text(f'DELETE FROM {PUBLICATION} WHERE ' + where()), state['W'])


def where(alias=''):
    return ' AND '.join(f'{alias}{key}=:{key}' for key in ('vendor','account_id','usage_date'))


def queue_name(w):
    return f'daily_attribution:{w["vendor"]}:{w["account_id"]}:{w["usage_date"]}'


def queue(connection, w):
    state = state_store.get_job_state(connection, queue_name(w), for_update=True)
    return state.watermark.get('generation') if state else None


def complete(connection, state):
    slots = state['inputs']
    if (any(slots.get(kind,{}).get('status')!='complete' for kind in ('S','A'))
            or slots.get('D',{}).get('status') not in ('complete','not_applicable')):
        return False
    if slots['A'].get('dependencies') != [slots['S'].get('generation'), state['queue_gen']]:
        return False
    q = queue(connection, state['W'])
    if q is not None:
        return q == state['queue_gen']
    return state['queue_gen'] is None or state['queue_fulfilled'] == [state['queue_gen'], slots['S']['generation']]


def scope_covers(previous, candidate):
    if not isinstance(previous,dict) or not isinstance(candidate,dict):
        return previous==candidate
    if previous.keys()!=candidate.keys():
        return False
    covered=set()
    for start,end in (('start','end'),('usage_start','usage_end'),('export_start','export_end'),
                      ('usage_start_date','usage_end_date'),('export_partition_start','export_partition_end')):
        if start in previous and end in previous:
            if not (candidate[start]<=previous[start] and candidate[end]>=previous[end]):
                return False
            covered.update((start,end))
    for key,value in previous.items():
        if key in covered:
            continue
        if key=='earliest_usage_date':
            if candidate[key]>value:
                return False
        elif not scope_covers(value,candidate[key]):
            return False
    return True


def begin_input(engine, windows, kind, *, scope, owner, recover=False, detail_profile=None,
                connection=None, transaction_guard=None):
    """Register a fixed manifest before source writes, including zero-return dates.

    Recovery fences the old token only after obtaining each W lock. It may not
    narrow an unresolved scope. `detail_profile` is explicit source evidence,
    never inferred from an empty detail table.
    """
    if kind not in ('S','A','D') or not owner or not scope:
        raise ValueError('Input requires kind, owner and fixed nonempty scope')
    scope = json.loads(canonical(scope))
    manifest = sorted(windows, key=canonical)
    if not manifest or len({canonical(w) for w in manifest}) != len(manifest):
        raise ValueError('Input manifest must contain distinct windows')
    if detail_profile is not None:
        profiles={'aws_tidb_cloud_f04_v1':'aws','azure_native':'azure','azure_warehouse':'azure',
                  'alibaba_native':'alibaba','tencent_ci':'tencent'}
        if (kind!='S' or not isinstance(detail_profile,dict)
                or profiles.get(detail_profile.get('profile'))!=detail_profile.get('vendor')
                or not isinstance(detail_profile.get('evidence'),dict) or not detail_profile['evidence']
                or any((w['vendor'],w['account_id'])!=(detail_profile.get('vendor'),detail_profile.get('account_id')) for w in manifest)):
            raise ValueError('Unsupported or unscoped no-detail source profile')
        detail_profile=json.loads(canonical(detail_profile))
    tokens = {}
    with (engine.begin() if connection is None else nullcontext(connection)) as c:
        for w in manifest:
            state = lock(c, w, create_mode='live')
            if transaction_guard:
                transaction_guard(c)
            if state['mode'] != 'live' or state['writer']['phase']=='rolled_back':
                raise CurrentConflict('Protected historical/copy/rolled-back window needs explicit source recovery')
            previous = state['inputs'].get(kind, {})
            if previous.get('status') in ('running','failed','unknown'):
                expired = previous.get('lease_expires',float('inf')) <= database_now(c)
                if previous['status']=='running' and not expired:
                    raise CurrentConflict('Input is busy; revoke the exact token or wait for its lease')
                if not scope_covers(previous.get('scope'),scope) or (not recover and not expired):
                    raise CurrentConflict('Unresolved input scope; explicit same-scope recovery required')
            if kind == 'A' and state['inputs'].get('S', {}).get('status') != 'complete':
                raise CurrentConflict('Attribution requires completed summary')
            followup = state['inputs'].get('S', {}).get('followup')
            if kind == 'A' and followup and any(followup.get(k) != 'complete' for k in ('parent', 'kubernetes', 'detail')):
                raise CurrentConflict('AWS attribution requires its durable source follow-up')
            token = uuid4().hex
            generation = token if kind == 'S' else previous.get('generation', token)
            slot = {'token': token, 'generation': generation, 'owner': owner, 'scope': scope,
                        'status': 'running', 'lease_expires': database_now(c)+LEASE_SECONDS}
            if kind == 'A':
                slot['dependencies'] = [state['inputs']['S']['generation'], state['queue_gen']]
            state['inputs'][kind] = slot
            if kind == 'S':
                state['inputs'].pop('A', None)
                detail=state['inputs'].get('D',{})
                if detail_profile is not None and detail.get('status') in (None,'not_applicable'):
                    state['inputs']['D']={'status': 'not_applicable','profile': detail_profile}
                elif detail_profile is None and detail.get('status')=='not_applicable':
                    # A different source profile cannot inherit a previous
                    # no-detail exemption. Real D attempts are never erased.
                    state['inputs'].pop('D')
            revoke(c, state)
            save(c, state)
            tokens[canonical(w)] = token
    return {'kind': kind, 'scope': scope, 'owner': owner, 'tokens': tokens, 'windows': manifest}


def input_guard(c, attempt, w):
    state = lock(c, w)
    slot = state['inputs'].get(attempt['kind'], {})
    if (state['mode'] != 'live' or slot.get('token') != attempt['tokens'].get(canonical(w))
            or slot.get('owner') != attempt['owner'] or slot.get('status') != 'running'):
        raise CurrentConflict('Input attempt was superseded or is not running')
    if attempt['kind'] == 'A' and slot.get('dependencies') != [state['inputs']['S']['generation'], state['queue_gen']]:
        raise CurrentConflict('Summary/queue superseded attribution')
    return state, slot


def finish_input(engine, attempt, *, eof, proof, connection=None):
    if not eof or not proof:
        raise CurrentConflict('Full scope EOF and source completion proof are required')
    with (engine.begin() if connection is None else nullcontext(connection)) as c:
        for w in attempt['windows']:
            state, slot = input_guard(c, attempt, w)
            slot.update(status='complete', completion_proof=proof)
            revoke(c, state)
            save(c, state)


def fail_input(engine, attempt, *, unknown=False):
    with engine.begin() as c:
        for w in attempt['windows']:
            try:
                state, slot = input_guard(c, attempt, w)
            except CurrentConflict:
                continue  # Late failure cannot overwrite a successor.
            slot['status'] = 'unknown' if unknown else 'failed'
            revoke(c, state)
            save(c, state)


def enqueue(connection, w, generation):
    state = lock(connection, w, create_mode='live')
    state['queue_gen'] = generation
    state['inputs'].pop('A', None)
    revoke(connection, state)
    save(connection, state)


def identity(row):
    return digest([row['owner_key'], row['resource_key'],
                   {'is_null': row['target_branch'] is None, 'value':row['target_branch']}, row['currency']])


def business_rows(rows: Iterable[Mapping]):
    result = []
    for row in rows:
        value = {key: item for key, item in dict(row).items()
                 if key not in ('id','materialization_version','calculated_at')}
        for key in ('detail_list_cost','fallback_list_cost','list_cost','effective_cost','credit_amount','net_cost'):
            if value.get(key) is not None:
                value[key] = Decimal(str(value[key])).quantize(Decimal('0.000000001'))
        if value.get('usage_seconds') is not None:
            value['usage_seconds'] = Decimal(str(value['usage_seconds'])).quantize(Decimal('0.01'))
        if 'usage_date' in value:
            value['usage_date'] = str(value['usage_date'])
        labels = value.get('representative_labels_json')
        if isinstance(labels, str):
            value['representative_labels_json'] = json.loads(labels)
        result.append(value)
    return sorted(result, key=lambda row: row['row_identity'])


def verify_rows(rows, expected):
    if business_rows(rows) != business_rows(expected):
        raise CurrentConflict('Actual current business set differs from frozen expected output')


def writer_guard(c, w, request, phase):
    state = lock(c, w)
    writer = state['writer']
    if (state['mode'] != 'live' or writer.get('run') != request['run']
            or writer['epoch'] != request['epoch'] or writer['phase'] != phase
            or state['source_revision'] != request['r'] or not complete(c, state)):
        raise CurrentConflict('Writer was superseded, inputs changed, or phase is closed')
    return state


def writer_batch(engine, w, request, phase, seq, payload, write, *, transaction_guard=None):
    fingerprint = digest(payload)
    try:
        with engine.begin() as c:
            state = lock(c, w)
            if transaction_guard:
                transaction_guard(c)
            writer = state['writer']
            if (writer.get('run') == request['run'] and writer['epoch'] == request['epoch']
                    and writer.get('last_seq') == seq and writer.get('last_digest') == fingerprint):
                return  # Positive historical confirmation, never writes again.
            state = writer_guard(c, w, request, phase)
            if seq != state['writer']['last_seq'] + 1:
                raise CurrentConflict('Writer batch sequence/digest mismatch')
            write(c)
            state['writer'].update(last_seq=seq, last_digest=fingerprint, lease_expires=database_now(c)+LEASE_SECONDS)
            save(c, state)
    except CurrentConflict:
        raise
    except Exception as exc:
        hide_statement_parameters(exc)
        with engine.begin() as c:
            state = lock(c, w)
            writer = state['writer']
            if (writer.get('run') == request['run'] and writer['epoch'] == request['epoch']
                    and writer.get('last_seq') == seq and writer.get('last_digest') == fingerprint):
                return
        raise UnknownCommit('Current batch outcome unknown; do not replay, restart with a new epoch') from exc


def materialize(engine, *, w, source_rows, serving_rows, captured_revision, currency, batch_size=1000, run_id=None,
                transaction_guard=None, publication_complete=None):
    if batch_size < 1:
        raise ValueError('batch_size must be positive')
    source_rows = tuple(source_rows)
    from cost_insight.jobs import resource_essd
    from cost_insight.jobs.materialize_resource_serving import _assert_conserved
    def checked():
        for row in serving_rows:
            if row['currency'] != currency:
                raise CurrentConflict('Frozen output has a foreign currency')
            yield row
    started = time.monotonic()
    if w['vendor'] == 'tencent':
        LOG.info('Tencent billing stage started stage=essd-freeze usage_date=%s', w['usage_date'])
    try:
        bundle = resource_essd.compact_rows(checked(), w)
    except Exception as exc:
        if w['vendor'] == 'tencent':
            exc.tencent_stage = 'essd-freeze'
        raise
    if w['vendor'] == 'tencent':
        LOG.info('Tencent billing stage complete stage=essd-freeze usage_date=%s logical_rows=%d ordinary_rows=%d disks=%d members=%d elapsed_s=%.3f',
            w['usage_date'], bundle.logical_count, len(bundle.ordinary), len(bundle.disks), len(bundle.members), time.monotonic()-started)
    expected = bundle.ordinary
    started = time.monotonic()
    if w['vendor'] == 'tencent':
        LOG.info('Tencent billing stage started stage=current-publication usage_date=%s', w['usage_date'])
    _assert_conserved(source_rows, [{'currency': currency, **bundle.totals}])
    run_id = uuid4().hex if run_id is None else run_id
    if not isinstance(run_id,str) or not run_id or len(run_id)>64:
        raise ValueError('Current run identifier must be 1..64 characters')
    request = {'run': run_id, 'r': captured_revision}
    with engine.begin() as c:
        state = lock(c, w)
        if transaction_guard:
            transaction_guard(c)
        if state['mode'] != 'live' or not complete(c, state) or state['source_revision'] != captured_revision:
            raise CurrentConflict('Cannot claim protected/incomplete/changed window')
        if (state['writer']['phase'] not in ('idle','failed','unknown','succeeded')
                and (state['writer']['phase'] not in ('deleting','inserting','validating')
                     or state['writer'].get('lease_expires',float('inf')) > database_now(c))):
            raise CurrentConflict('Current window is busy or rolled back; explicit fenced recovery is required')
        request['epoch'] = state['writer']['epoch'] + 1
        state['writer'] = {'epoch': request['epoch'], 'run': request['run'], 'phase': 'deleting',
                               'last_seq': 0, 'last_digest': None,
                               'lease_expires': database_now(c)+LEASE_SECONDS}
        compact_schema = resource_essd.tables_available(c, w)
        if bundle.disks and not compact_schema:
            raise CurrentConflict('ESSD current tables are required before compact writes')
        if bundle.disks:
            state['writer']['output_format'] = resource_essd.FORMAT
        c.execute(text(f'DELETE FROM {PUBLICATION} WHERE '+where()), w)
        save(c, state)
    # Disks disappear before their vectors; all vectors are inserted before any
    # disk references them. Partial current reads never see a truncated vector.
    tables = [(DAILY, 'row_identity')] + ([(resource_essd.DISKS, 'resource_group_key'),
        (resource_essd.MEMBERS, 'allocation_fingerprint,member_index')] if compact_schema else [])
    seq = 0
    try:
        for table, ordering in tables:
            while True:
                with engine.connect() as c:
                    ids = list(c.execute(text(f'SELECT id FROM {table} WHERE '+where()+
                                             f' ORDER BY {ordering} LIMIT :limit'), {**w,'limit':min(batch_size,400)}).scalars())
                if not ids:
                    break
                seq += 1
                statement = text(f'DELETE FROM {table} WHERE '+where()+' AND id IN :ids').bindparams(bindparam('ids', expanding=True))
                writer_batch(engine, w, request, 'deleting', seq, ['delete',table,ids],
                             lambda c, stmt=statement, ids=ids: c.execute(stmt, {**w,'ids':ids}), transaction_guard=transaction_guard)
        with engine.begin() as c:
            state = writer_guard(c, w, request, 'deleting')
            if transaction_guard:
                transaction_guard(c)
            state['writer']['phase'] = 'inserting'
            save(c, state)
        for table, values in ((resource_essd.MEMBERS, bundle.members), (DAILY, expected),
                              (resource_essd.DISKS, bundle.disks)):
            for offset in range(0,len(values),min(batch_size,1000)):
                chunk = values[offset:offset+min(batch_size,1000)]
                seq += 1
                columns = tuple(chunk[0])
                statement = text(f'INSERT INTO {table} ('+','.join(columns)+') VALUES ('+','.join(':'+key for key in columns)+')')
                writer_batch(engine,w,request,'inserting',seq,['insert',table,chunk],
                             lambda c, stmt=statement, chunk=chunk: c.execute(stmt, bind_decimal_rows(chunk) if c.dialect.name=='sqlite' else chunk),
                             transaction_guard=transaction_guard)
        with engine.begin() as c:
            state = writer_guard(c,w,request,'inserting')
            if transaction_guard:
                transaction_guard(c)
            state['writer']['phase'] = 'validating'
            save(c,state)
        with engine.begin() as c:
            state = writer_guard(c,w,request,'validating')
            if transaction_guard:
                transaction_guard(c)
            actual = resource_essd.read_bundle(c, w)
            verify_rows(actual.ordinary, expected)
            if (resource_essd.normalize(actual.disks, ('resource_group_key',)) != resource_essd.normalize(bundle.disks, ('resource_group_key',))
                    or resource_essd.normalize(actual.members, ('allocation_fingerprint','member_index')) != resource_essd.normalize(bundle.members, ('allocation_fingerprint','member_index'))
                    or actual.logical_count != bundle.logical_count):
                raise CurrentConflict('Actual ESSD business set differs from frozen expected output')
            proof = {**{key: w[key] for key in ('vendor','account_id','usage_date')},
                     'refresh_epoch':request['epoch'],
                     'source_revision':captured_revision,'output_row_count':actual.logical_count,
                     'output_digest':actual.output_digest(), 'currency':currency,
                     'source_row_count':sum(int(row.get('source_rows') or 1) for row in source_rows),
                     'total_list_cost':bundle.totals['list_cost']}
            columns = tuple(proof)
            c.execute(text(f'INSERT INTO {PUBLICATION} ('+','.join(columns)+') VALUES ('+','.join(':'+key for key in columns)+')'),
                      bind_decimal_rows([proof])[0] if c.dialect.name=='sqlite' else proof)
            state['writer']['phase'] = 'succeeded'
            save(c,state)
            if publication_complete:
                publication_complete(c)
        if w['vendor'] == 'tencent':
            LOG.info('Tencent billing stage complete stage=current-publication usage_date=%s write_batches=%d logical_rows=%d source_rows=%d elapsed_s=%.3f',
                w['usage_date'], seq, proof['output_row_count'], proof['source_row_count'], time.monotonic()-started)
        return proof
    except Exception as exc:
        hide_statement_parameters(exc)
        if w['vendor'] == 'tencent':
            exc.tencent_stage = 'current-publication'
        with engine.begin() as c:
            state = lock(c,w)
            if (state['writer'].get('run') == request['run'] and state['writer']['epoch'] == request['epoch']
                    and state['writer']['phase'] != 'succeeded'):
                state['writer']['phase'] = 'unknown'
                save(c,state)
        raise


def current_certificate(connection, state):
    """Cheap scheduling proof; payload verification remains mandatory for ACK."""
    certificate = connection.execute(text(f'SELECT * FROM {PUBLICATION} WHERE '+where()), state['W']).mappings().one_or_none()
    if (certificate and state['mode'] == 'live' and state['writer']['phase'] == 'succeeded'
            and complete(connection, state) and certificate['source_revision'] == state['source_revision']
            and certificate['refresh_epoch'] == state['writer']['epoch']):
        return certificate
    return None


def verify_certificate(connection, w):
    state = load(connection,w)
    certificate = connection.execute(text(f'SELECT * FROM {PUBLICATION} WHERE '+where()),w).mappings().one_or_none()
    if (not certificate or state['mode'] != 'live' or state['writer']['phase'] != 'succeeded'
            or not complete(connection,state) or certificate['source_revision'] != state['source_revision']
            or certificate['refresh_epoch'] != state['writer']['epoch']):
        raise CurrentConflict('No valid live current completion certificate')
    from cost_insight.jobs import resource_essd
    bundle = resource_essd.read_bundle(connection, w)
    if (state['writer'].get('output_format') not in (None, resource_essd.FORMAT)
            or bool(bundle.disks) != (state['writer'].get('output_format') == resource_essd.FORMAT)
            or bundle.logical_count != certificate['output_row_count']
            or bundle.output_digest() != certificate['output_digest']):
        raise CurrentConflict('Current completion certificate differs from actual output')
    return certificate


def recover_input(engine,w,kind,expected_token):
    with engine.begin() as c:
        state=lock(c,w)
        slot=state['inputs'].get(kind,{})
        if state['mode']!='live' or slot.get('token')!=expected_token:
            raise CurrentConflict('Input recovery target changed or is protected')
        if slot.get('status') == 'complete':
            return  # Completion is not an unresolved attempt, including pending public S/D.
        if slot.get('status') not in ('running', 'failed', 'unknown'):
            raise CurrentConflict('Input recovery requires an unresolved attempt')
        slot['status']='failed'
        revoke(c,state)
        save(c,state)


def recover_writer(engine, w, expected_run, expected_epoch=None):
    # Explicit revocation under W lock drains any old transaction; never deletes the fence row.
    with engine.begin() as c:
        state = lock(c,w)
        writer = state['writer']
        if state['mode'] != 'live' or writer.get('run') != expected_run:
            raise CurrentConflict('Recovery target changed or is protected')
        if writer['phase'] == 'succeeded':
            return  # A late recovery must not revoke a completed publication/receipt.
        if (expected_epoch is None or writer['epoch'] != expected_epoch
                or writer['phase'] not in ('deleting', 'inserting', 'validating', 'failed', 'unknown')):
            raise CurrentConflict('Recovery requires the exact unresolved writer epoch')
        state['writer'] = {'epoch': writer['epoch']+1, 'phase': 'idle'}
        c.execute(text(f'DELETE FROM {PUBLICATION} WHERE '+where()),w)
        save(c,state)


def ack_request(state, certificate):
    return {'W': state['W'], 'q': state['queue_gen'], 's': state['inputs']['S']['generation'],
            'run': state['writer']['run'], 'epoch': certificate['refresh_epoch'],
            'r': certificate['source_revision'], 'output_digest': certificate['output_digest']}


def acknowledge_connection(c, w, request, *, state=None):
    """Exact ACK inside an existing W-locked publication transaction."""
    state = lock(c, w) if state is None else state
    if state['ack_receipt'] == request:
        return
    if state['mode'] != 'live' or not complete(c, state):
        raise CurrentConflict('Cannot acknowledge incomplete window')
    cert = c.execute(text(f'SELECT * FROM {PUBLICATION} WHERE ' + where()), w).mappings().one_or_none()
    if cert is not None and (state['writer']['phase'] != 'succeeded'
            or cert['refresh_epoch'] != state['writer']['epoch']
            or cert['source_revision'] != state['source_revision']):
        raise CurrentConflict('Completion does not match the current writer or inputs')
    expected = None if cert is None else ack_request(state, cert)
    if request != expected or request['r'] != state['source_revision'] or queue(c, w) != request['q']:
        raise CurrentConflict('ACK request/certificate/queue changed')
    generation = ("watermark_json ->> '$.generation'" if c.dialect.name == 'sqlite'
                  else "JSON_UNQUOTE(JSON_EXTRACT(watermark_json,'$.generation'))")
    deleted = c.execute(text(f'''DELETE FROM cost_job_state WHERE job_name=:name
        AND last_status='pending' AND {generation}=:q'''), {'name': queue_name(w), 'q': request['q']})
    if deleted.rowcount != 1:
        raise CurrentConflict('ACK did not delete exact W/q')
    state['queue_fulfilled'] = [request['q'], request['s']]
    state['ack_receipt'] = request
    save(c, state)


def acknowledge(engine, w, request, *, transaction_guard=None):
    """Exact historical receipt confirms only this ACK, including after q2 arrives."""
    try:
        with engine.begin() as c:
            state = lock(c,w)
            if state['ack_receipt'] != request and transaction_guard:
                transaction_guard(c)
            acknowledge_connection(c, w, request, state=state)
    except CurrentConflict:
        raise
    except Exception as exc:
        hide_statement_parameters(exc)
        with engine.begin() as c:
            state = lock(c,w)
            if state['ack_receipt'] == request:
                return
        raise UnknownCommit('ACK outcome unknown; absence/fulfilled are not an exact receipt') from exc
