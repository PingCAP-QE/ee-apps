"""Consume durable current obligations, never a rolling business-date window."""
from __future__ import annotations

import json
import logging
import time
from datetime import date

from sqlalchemy import text

from cost_insight.jobs import resource_current as p
from cost_insight.jobs import state_store

LOG = logging.getLogger(__name__)


def _aws_followup_guard(c, w, source):
    """Bind one follow-up to its completed S, queue and registered source."""
    from cost_insight.jobs.cost_sources import get_cost_source

    state = p.lock(c, w)
    slot = state['inputs'].get('S', {})
    authority = p.canonical({key: slot.get(key) for key in ('token', 'generation', 'owner', 'scope', 'replay')})
    bounds = {key: slot.get('followup', {}).get(key) for key in ('export_start', 'export_end')}
    q, queue_gen = p.queue(c, w), state['queue_gen']

    def guard(c):
        state = p.lock(c, w)
        current = state['inputs'].get('S', {})
        registered = get_cost_source(c, vendor=w['vendor'], account_id=w['account_id'], for_update=True)
        replay = current.get('replay', {})
        available = str(source.available_from) if source.available_from else None
        if (state['mode'] != 'live' or state['writer']['phase'] == 'rolled_back'
                or current.get('status') != 'complete' or not current.get('followup')
                or p.canonical({key: current.get(key) for key in ('token', 'generation', 'owner', 'scope', 'replay')}) != authority
                or {key: current['followup'].get(key) for key in bounds} != bounds
                or p.queue(c, w) != q or state['queue_gen'] != queue_gen
                or (q is not None and q != queue_gen)):
            raise p.CurrentConflict('AWS daily source/queue follow-up superseded')
        if (w['vendor'] != 'aws' or source.account_id != w['account_id']
                or registered is None or not registered.is_active
                or registered.source_table != source.billing_table
                or registered.source_schema_version != source.schema_version
                or registered.source_available_from != source.available_from
                or replay.get('profile') != source.schema_version
                or replay.get('request', {}).get('billing_table') != source.billing_table
                or replay.get('available_from') != available):
            raise p.CurrentConflict('AWS daily source identity/profile changed')
        if state_store.get_job_state(c, f'pub_billing:{w["vendor"]}:{w["account_id"]}:{w["usage_date"]}'):
            raise p.CurrentConflict('Public window requires its original bound owner')
        return state

    guard(c)
    return guard


def prepare_aws(engine, w, *, settings, source, transaction_guard=None):
    """Each completed prerequisite is recorded in its real write transaction."""
    from cost_insight.jobs.sync_aws_kubernetes_workload_allocations import (
        run_sync_aws_kubernetes_workload_allocations,
    )
    from cost_insight.jobs.sync_aws_parent_residual_allocations import (
        run_sync_aws_parent_residual_allocations,
    )
    from cost_insight.jobs.sync_aws_unmatched_resources import run_sync_aws_unmatched_resources
    day = date.fromisoformat(w['usage_date'])
    with engine.begin() as c:
        state = p.lock(c, w)
        slot = state['inputs'].get('S', {})
        followup = slot.get('followup')
        generation = slot.get('generation')
        if not followup:
            return
        guard = transaction_guard or _aws_followup_guard(c, w, source)
        if transaction_guard:
            guard(c)
        detail_slot = state['inputs'].get('D', {})
        if source.schema_version == 'aws_split_cost_v1' and detail_slot.get('status') in ('running', 'failed', 'unknown'):
            scope = {'job': 'run_sync_aws_unmatched_resources', 'usage_start': w['usage_date'],
                'usage_end': w['usage_date'], 'export_start': followup['export_start'], 'export_end': followup['export_end']}
            replay = detail_slot.get('replay', {})
            previous_scope = detail_slot.get('scope', {})
            request = replay.get('request', {})
            if (not p.scope_covers(previous_scope, scope)
                    or replay.get('job') != scope['job']
                    or request.get('account_id') != w['account_id']
                    or any(request.get(key) != previous_scope.get(field) for key, field in (
                        ('usage_start_date', 'usage_start'), ('usage_end_date', 'usage_end'),
                        ('export_partition_start', 'export_start'), ('export_partition_end', 'export_end')))
                    or replay.get('profile') != source.schema_version
                    or replay.get('available_from') != (str(source.available_from) if source.available_from else None)
                    or replay.get('request', {}).get('billing_table') != source.billing_table):
                raise p.CurrentConflict('AWS daily detail requires its original scope/profile')
            if detail_slot['status'] == 'running' and detail_slot.get('lease_expires', float('inf')) > p.database_now(c):
                raise p.CurrentConflict('AWS daily detail input is busy')

    for stage in ('parent', 'kubernetes', 'detail'):
        def completed(c, stage=stage):
            state = guard(c)
            state['inputs']['S']['followup'][stage] = 'complete'
            p.save(c, state)
        with engine.begin() as c:
            state = guard(c)
            if state['inputs']['S']['followup'][stage] == 'complete':
                continue
            detail_slot = state['inputs'].get('D', {})
            if stage == 'detail' and detail_slot.get('status') == 'complete' and detail_slot.get('summary_generation') == generation:
                completed(c)
                continue
        shared = {'source': source, 'usage_start_date': day, 'usage_end_date': day,
                  'transaction_guard': guard, 'on_complete': completed}
        if stage == 'parent':
            run_sync_aws_parent_residual_allocations(engine, **shared,
                export_partition_start=date.fromisoformat(followup['export_start']),
                export_partition_end=date.fromisoformat(followup['export_end']),
                page_size=settings.page_size, validate_guardrail=False)
        elif stage == 'kubernetes':
            run_sync_aws_kubernetes_workload_allocations(engine, **shared, batch_size=settings.page_size)
        else:
            run_sync_aws_unmatched_resources(engine, **shared, settings=settings, account_id=w['account_id'],
                export_partition_start=date.fromisoformat(followup['export_start']),
                export_partition_end=date.fromisoformat(followup['export_end']),
                replace_existing_usage_dates=True, split_replacement_by_day=True, validate_guardrail=False,
                allow_empty_replacement=True)


def resume_window(engine, w, *, refresh=None, expected_generation=None, transaction_guard=None):
    """Resume A -> serving -> exact ACK; completed stages are not repeated."""
    with engine.begin() as c:
        state = p.lock(c, w)
        if transaction_guard:
            transaction_guard(c)
        public = state_store.get_job_state(c, f'pub_billing:{w["vendor"]}:{w["account_id"]}:{w["usage_date"]}')
        if public or state['mode'] != 'live':
            raise p.CurrentConflict('Protected/public window requires its original bound owner')
        q = p.queue(c, w)
        if expected_generation is not None and q != expected_generation:
            raise p.CurrentConflict('Refresh queue generation changed')
        slots = state['inputs']
        if slots.get('S', {}).get('status') != 'complete' or slots.get('D', {}).get('status') not in ('complete', 'not_applicable'):
            raise p.CurrentConflict('Source input requires its original scope recovery')
        needs_a = not p.complete(c, state)
        published = p.current_certificate(c, state) is not None
    day = date.fromisoformat(w['usage_date'])
    if needs_a:
        if refresh is None:
            raise p.CurrentConflict('Attribution requires its original scope recovery')
        refresh(day)
    elif not published:
        from cost_insight.jobs.materialize_resource_serving import run_materialize_resource_serving
        run_materialize_resource_serving(engine, start_date=day, end_date=day,
                                        vendor=w['vendor'], account_id=w['account_id'],
                                        **({'transaction_guard': transaction_guard} if transaction_guard else {}))
    ack_started = time.monotonic()
    if w['vendor'] == 'tencent':
        LOG.info('Tencent billing stage started stage=verify-exact-ack usage_date=%s', w['usage_date'])
    try:
        with engine.begin() as c:
            state = p.lock(c, w)
            if transaction_guard:
                transaction_guard(c)
            certificate = p.verify_certificate(c, w)
            q = p.queue(c, w)
            if q is None:
                return  # D-only completion never manufactures an ACK.
            if expected_generation is not None and q != expected_generation:
                raise p.CurrentConflict('Refresh queue superseded before ACK')
            request = p.ack_request(state, certificate)
        p.acknowledge(engine, w, request, **({'transaction_guard': transaction_guard} if transaction_guard else {}))
    except Exception as exc:
        if w['vendor'] == 'tencent':
            exc.tencent_stage = 'verify-exact-ack'
        raise
    if w['vendor'] == 'tencent':
        LOG.info('Tencent billing stage complete stage=verify-exact-ack usage_date=%s elapsed_s=%.3f',
            w['usage_date'], time.monotonic()-ack_started)


def resume_inputs(engine, w, *, settings):
    """Replay only the earliest unresolved original source/A scope."""
    from cost_insight.jobs.cost_sources import get_cost_source
    from cost_insight.jobs.refresh_attribution_daily import (
        CostAttributionSource,
        run_refresh_cost_attribution_from_summary,
    )
    from cost_insight.jobs.sync_aws_billing_summary import (
        AwsBillingSource,
        run_sync_aws_billing_summary,
    )
    from cost_insight.jobs.sync_aws_unmatched_resources import run_sync_aws_unmatched_resources
    with engine.begin() as c:
        state = p.lock(c, w)
        registered = get_cost_source(c, vendor=w['vendor'], account_id=w['account_id'])
        if registered is None or not registered.is_active:
            raise p.CurrentConflict('Recovery source is missing or inactive')
    transaction_guard = None
    if w['vendor'] == 'aws':
        source = AwsBillingSource(registered.account_id, registered.source_table, registered.source_schema_version, registered.source_available_from)
        for kind in ('S', 'D'):
            with engine.begin() as c:
                state = p.lock(c, w)
                slot = state['inputs'].get(kind, {})
                if kind == 'D' and source.schema_version == 'aws_split_cost_v1' and state['inputs'].get('S', {}).get('followup'):
                    transaction_guard = _aws_followup_guard(c, w, source)
            if kind == 'D' and (not slot or (state['inputs']['S'].get('followup')
                    and (source.schema_version == 'aws_split_cost_v1'
                         or slot.get('summary_generation') == state['inputs']['S'].get('generation'))
                    and slot.get('scope', {}).get('usage_start') == w['usage_date']
                    and slot.get('scope', {}).get('usage_end') == w['usage_date'])):
                prepare_aws(engine, w, settings=settings.aws_billing, source=source, transaction_guard=transaction_guard)
                with engine.begin() as c:
                    slot = p.lock(c, w)['inputs'].get(kind, {})
            if slot.get('status') in (('complete',) if kind == 'S' else ('complete', 'not_applicable')):
                continue
            replay = slot.get('replay')
            if replay is None:
                raise p.CurrentConflict('Source recovery requires its exact persisted replay scope')
            arguments = dict(replay['arguments'])
            request = replay['request']
            for key in ('export_partition_start', 'export_partition_end'):
                arguments[key] = request[key]
            if kind == 'S':
                arguments['earliest_usage_date'] = request.get('earliest_usage_date')
            for key, value in list(arguments.items()):
                if (key.endswith('_date') or key in ('export_partition_start', 'export_partition_end')) and value is not None:
                    arguments[key] = date.fromisoformat(value)
            if (request.get('billing_table') != source.billing_table or replay.get('profile') != source.schema_version
                    or replay.get('available_from') != (str(source.available_from) if source.available_from else None)):
                raise p.CurrentConflict('Recovery source registry changed')
            if kind == 'D' and (arguments.get('allow_empty_replacement') or transaction_guard):
                raise p.CurrentConflict('Daily detail follow-up requires its exact single-day scope')
            function = run_sync_aws_billing_summary if kind == 'S' else run_sync_aws_unmatched_resources
            function(engine, settings=settings.aws_billing, account_id=w['account_id'], source=source, **arguments)
        prepare_aws(engine, w, settings=settings.aws_billing, source=source, transaction_guard=transaction_guard)
    elif w['vendor'] == 'tencent':
        from cost_insight.jobs.sync_tencent_billing_summary import resume_current_bill_day
        with engine.begin() as c:
            slot = p.lock(c, w)['inputs'].get('S', {})
        if slot.get('status') != 'complete':
            resume_current_bill_day(engine, settings=settings.tencent_billing, scope=slot.get('scope'))
    else:
        raise p.CurrentConflict('Source recovery is limited to active ordinary AWS/Tencent producers')
    with engine.begin() as c:
        state = p.lock(c, w)
        if transaction_guard:
            transaction_guard(c)
        if p.complete(c, state):
            return transaction_guard
        slot = state['inputs'].get('A', {})
        scope = slot.get('scope', {})
    day = date.fromisoformat(w['usage_date'])
    first, last = date.fromisoformat(scope.get('start', str(day))), date.fromisoformat(scope.get('end', str(day)))
    if w['vendor'] == 'tencent':
        from cost_insight.jobs.allocate_tencent_ci_cost import run_allocate_tencent_ci_cost
        from cost_insight.jobs.sync_tencent_billing_summary import (
            require_complete_tencent_raw_input,
        )
        with engine.connect() as c:
            require_complete_tencent_raw_input(c, account_id=w['account_id'])
        try:
            run_allocate_tencent_ci_cost(engine, start_date=first, end_date=last)
        except Exception as exc:
            if not hasattr(exc, 'tencent_stage'):
                exc.tencent_stage = 'attribution'
            raise
    else:
        run_refresh_cost_attribution_from_summary(engine,
            source=CostAttributionSource('aws', w['account_id'], source.schema_version), start_date=first, end_date=last,
            tcms_allocation_table=settings.tcms_allocation.allocation_table,
            **({'transaction_guard': transaction_guard} if transaction_guard else {}))
    return transaction_guard


def _json_value(engine, expression, path):
    if engine.dialect.name == 'sqlite':
        return f"({expression} ->> '{path}')"
    return f"JSON_UNQUOTE(JSON_EXTRACT({expression},'{path}'))"


def _scope_equals(engine, expression, key):
    if engine.dialect.name != 'sqlite':
        expression = 'CAST('+expression+' AS BINARY)'
    return expression+'=:'+key


def _open_scan(engine, lane, scope, prefix):
    name = 'current_refresh_scan:'+lane+':'+p.digest(scope)
    payload = {'scope': scope, 'after': prefix, 'revision': 0}
    suffix = ('ON CONFLICT(job_name) DO NOTHING' if engine.dialect.name == 'sqlite'
              else 'ON DUPLICATE KEY UPDATE job_name=job_name')
    with engine.begin() as c:
        c.execute(text('INSERT INTO cost_job_state(job_name,watermark_json,last_status) '
            "VALUES(:name,:payload,'never') "+suffix), {'name': name, 'payload': p.canonical(payload)})
        saved = state_store.get_job_state(c, name, for_update=True).watermark
        if (saved.get('scope') != scope or not isinstance(saved.get('after'), str) or not saved['after'].startswith(prefix)
                or type(saved.get('revision')) is not int or saved['revision'] < 0):
            raise p.CurrentConflict('Recovery scan scope/cursor changed')
    return {'name': name, 'scope': scope, 'prefix': prefix, 'after': saved['after'],
            'expected': saved['after'], 'revision': saved['revision']}


def _advance_scan(engine, cursor, after):
    previous = cursor['expected']
    if previous is None or previous == after:
        return
    # Cursor progress is not a W completion receipt. CAS prevents a slow scanner
    # from rewinding a concurrent invocation; no scan lock spans business work.
    value = ':payload' if engine.dialect.name == 'sqlite' else 'CAST(:payload AS JSON)'
    with engine.begin() as c:
        changed = c.execute(text('UPDATE cost_job_state SET watermark_json='+value+
            ',updated_at=CURRENT_TIMESTAMP WHERE job_name=:name AND '+
            _json_value(engine, 'watermark_json', '$.after')+'=:previous AND '+
            _json_value(engine, 'watermark_json', '$.revision')+'=:revision'),
            {'name': cursor['name'], 'previous': previous, 'revision': cursor['revision'],
             'payload': p.canonical({'scope': cursor['scope'], 'after': after, 'revision': cursor['revision']+1})}).rowcount
    cursor['expected'] = after if changed == 1 else None
    cursor['revision'] += 1 if changed == 1 else 0


def _scan_rows(engine, cursor, page_size, where='', parameters=None):
    prefix, start = cursor['prefix'], cursor['after']
    segments = [(start, None)] + ([(prefix, start)] if start != prefix else [])
    for after, upper in segments:
        while True:
            with engine.connect() as c:
                rows = c.execute(text('SELECT job_name,watermark_json FROM cost_job_state '
                    "WHERE job_name LIKE :prefix ESCAPE '=' AND job_name>:after "
                    'AND (:upper IS NULL OR job_name<=:upper) '+where+' ORDER BY job_name LIMIT :size'),
                    {**(parameters or {}), 'after': after, 'upper': upper, 'size': page_size,
                     'prefix': prefix.replace('=', '==').replace('_', '=_').replace('%', '=%')+'%'}).mappings().all()
            for row in rows:
                yield row
                after = row['job_name']
            if len(rows) < page_size:
                break


def recover(engine, *, vendor=None, account_id=None, limit=100, settings=None, blocked_tencent_partitions=()):
    """Resume a fair bounded slice; scan cursors never acknowledge obligations."""
    if not p.enabled():
        raise ValueError('Current recovery requires COST_RESOURCE_SERVING_MODE=new')
    if not 1 <= limit <= 10000:
        raise ValueError('Recovery limit must be 1..10000')
    result = {'completed': 0, 'failed': [], 'protected': 0, 'public': 0}
    scope = {'vendor': vendor, 'account_id': account_id}
    # Filter the requested identity before LIMIT, including account-only scopes.
    tail = "SUBSTR(job_name,"+str(len('daily_attribution:')+1)+')'
    orphan_where = "AND last_status='pending'"
    if vendor is not None:
        identity = "SUBSTR("+tail+",1,INSTR("+tail+",':')-1)"
        orphan_where += ' AND '+_scope_equals(engine, identity, 'vendor')
    if account_id is not None:
        length = 'LENGTH' if engine.dialect.name == 'sqlite' else 'CHAR_LENGTH'
        identity = 'SUBSTR('+tail+',INSTR('+tail+",':')+1,"+length+'('+tail+")-INSTR("+tail+",':')-11)"
        orphan_where += ' AND '+_scope_equals(engine, identity, 'account_id')
    cursor = _open_scan(engine, 'orphans', scope, 'daily_attribution:')
    after, scanned = cursor['after'], 0
    try:
        for queued in _scan_rows(engine, cursor, min(200, limit), orphan_where, scope):
            after, scanned = queued['job_name'], scanned+1
            identity = after.removeprefix('daily_attribution:')
            queued_vendor, _, tail = identity.partition(':')
            queued_account, _, day = tail.rpartition(':')
            w = p.window(queued_vendor, queued_account, day)
            payload = state_store._parse_watermark(queued['watermark_json'])
            with engine.connect() as c:
                public = payload.get('profile') == 'pub_ci_qa_usd_v1' or state_store.get_job_state(c,
                    f'pub_billing:{queued_vendor}:{queued_account}:{day}')
                if not public and state_store.get_job_state(c, p.job_name(w)) is None:
                    result['failed'].append({'window': p.job_name(w), 'error': 'MissingCurrentControl'})
            if scanned >= limit:
                break
    finally:
        _advance_scan(engine, cursor, after)
    where = ''
    for key in ('vendor', 'account_id'):
        if scope[key] is not None:
            where += ' AND '+_scope_equals(engine, _json_value(engine, 'watermark_json', '$.W.'+key), key)
    cursor = _open_scan(engine, 'windows', scope, p.PREFIX)
    after, attempted = cursor['after'], 0
    failed_tencent_scopes = set()
    blocked_tencent_partitions = set(blocked_tencent_partitions)
    try:
        for row in _scan_rows(engine, cursor, min(200, limit), where, scope):
            after = row['job_name']
            state = json.loads(row['watermark_json']) if isinstance(row['watermark_json'], str) else row['watermark_json']
            w = state['W']
            if (vendor is not None and w['vendor'] != vendor) or (account_id is not None and w['account_id'] != account_id):
                continue
            tencent_scope, started = None, time.monotonic()
            try:
                with engine.begin() as c:
                    state = p.lock(c, w)
                    if state['mode'] != 'live':
                        result['protected'] += 1
                        continue
                    if state_store.get_job_state(c, f'pub_billing:{w["vendor"]}:{w["account_id"]}:{w["usage_date"]}'):
                        result['public'] += 1
                        continue
                    if p.current_certificate(c, state) is not None and p.queue(c, w) is None:
                        continue
                    if w['vendor'] == 'tencent':
                        for kind in ('S', 'A'):
                            slot = state['inputs'].get(kind, {})
                            if slot.get('status') in ('running', 'unknown', 'failed'):
                                tencent_scope = (w['account_id'], kind, p.canonical(slot.get('scope')))
                                if ((kind == 'S' and (w['account_id'], slot.get('scope', {}).get('bill_day'))
                                        in blocked_tencent_partitions) or tencent_scope in failed_tencent_scopes):
                                    raise p.CurrentConflict('Tencent original scope already failed in this invocation')
                                break
                attempted += 1
                transaction_guard = resume_inputs(engine, w, settings=settings) if settings is not None else None
                resume_window(engine, w, **({'transaction_guard': transaction_guard} if transaction_guard else {}))
                result['completed'] += 1
                if w['vendor'] == 'tencent':
                    LOG.info('Tencent billing stage complete stage=recovery-publication-ack usage_date=%s elapsed_s=%.3f',
                        w['usage_date'], time.monotonic()-started)
            except Exception as exc:  # noqa: BLE001 - retain failures and continue independent W
                p.hide_statement_parameters(exc)
                result['failed'].append({'window': p.job_name(w), 'error': type(exc).__name__})
                if w['vendor'] == 'tencent':
                    if tencent_scope is not None:
                        failed_tencent_scopes.add(tencent_scope)
                    from cost_insight.jobs.sync_tencent_billing_summary import _error_errno
                    LOG.error('Tencent billing failed stage=%s usage_date=%s error_type=%s errno=%s elapsed_s=%.3f',
                        getattr(exc, 'tencent_stage', 'recovery'), w['usage_date'], type(exc).__name__,
                        _error_errno(exc), time.monotonic()-started)
                    if isinstance(exc, p.UnknownCommit):
                        break  # Confirm/fence the outcome in a later invocation, never blindly replay.
            _advance_scan(engine, cursor, after)
            if attempted >= limit:
                break
    finally:
        _advance_scan(engine, cursor, after)
    return result
