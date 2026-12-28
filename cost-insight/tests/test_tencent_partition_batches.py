"""Transaction bounds are independent of Tencent's API pagination (CI execution only)."""
import pickle
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text

from cost_insight.common.config import TencentBillingSettings
from cost_insight.common.row_utils import bind_decimal_rows
from cost_insight.jobs import cli, current_refresh, state_store
from cost_insight.jobs import resource_current as p
from cost_insight.jobs import sync_tencent_billing_summary as job
from cost_insight.sources.tencent_billing import TencentBillPage
from test_resource_current_review_regressions import schema as schema  # noqa: PLC0414
from test_tencent_loaded_partitions import (
    ACCOUNT, BILL, DAY, NAME, NOW, SETTINGS, incoming, item, normalized, prepared as prepared, raw, run,
)


def observe_writes(engine):
    inserts, deletes, checkpoints = [], [], []
    def observe(c, cursor, statement, parameters, context, many):
        sql = ' '.join(statement.replace('`', '').upper().split())
        if sql.startswith('INSERT INTO COST_BQ_EXPORT_SUMMARY_DAILY'):
            inserts.append(deepcopy(context.compiled_parameters))
        elif sql.startswith('DELETE FROM COST_BQ_EXPORT_SUMMARY_DAILY'):
            deletes.append(sql)
        elif sql.startswith('UPDATE COST_JOB_STATE'):
            checkpoints.extend(row for row in context.compiled_parameters if row.get('job_name', '').startswith(NAME))
    event.listen(engine, 'before_cursor_execute', observe)
    return observe, inserts, deletes, checkpoints


def test_noop_has_no_raw_write_or_page_checkpoints_but_keeps_pending_followup(prepared):
    engine, _, _ = prepared
    run(engine)
    with engine.connect() as c:
        before = {d: deepcopy(p.load(c, p.window('tencent', ACCOUNT, d))) for d in (DAY, BILL)}
    listener, inserts, deletes, checkpoints = observe_writes(engine)
    try:
        result = job.run_sync_tencent_billing_summary(engine, settings=SETTINGS,
            bill_day_start=BILL, bill_day_end=BILL,
            fetch_page=lambda **kw: TencentBillPage(tuple(incoming()[kw['offset']:kw['offset']+2]), 2, None),
            sleep=lambda _: None)
    finally:
        event.remove(engine, 'before_cursor_execute', listener)
    assert result.rows_written == 0 and result.touched_usage_dates == ()
    assert not inserts and not deletes
    assert len(checkpoints) == 3  # start, registration, one validated completion; no page loop
    with engine.connect() as c:
        for day, state in before.items():
            assert p.load(c, state['W']) == state
            assert p.queue(c, state['W']) == state['queue_gen']
    # A source NOOP must not lose the already pending A/publication/ACK work.
    outcome = current_refresh.recover(engine, vendor='tencent', account_id=ACCOUNT,
        settings=SimpleNamespace(tencent_billing=SETTINGS))
    assert outcome['failed'] == [] and outcome['completed'] == 2
    with engine.connect() as c:
        for state in before.values():
            actual = p.load(c, state['W'])
            assert actual['ack_receipt'] == p.ack_request(actual, p.verify_certificate(c, state['W']))
            assert p.queue(c, state['W']) is None


@pytest.mark.parametrize('count', [999, 1000, 1001, 2000])
def test_write_batches_cross_api_pages_and_keep_exact_eof_counts(prepared, monkeypatch, count):
    engine, _, _ = prepared
    values = [item(BILL, 10000+n, usage=BILL) for n in range(count)]
    listener, inserts, deletes, checkpoints = observe_writes(engine)
    try:
        result, calls = run(engine, values)
    finally:
        event.remove(engine, 'before_cursor_execute', listener)
    assert [len(rows) for rows in inserts] == [1000]*(count//1000) + ([count%1000] if count%1000 else [])
    assert len(calls) == count//SETTINGS.page_size+1
    assert result.outer_rows_seen == result.component_rows_seen == result.rows_written == count
    assert not deletes  # Fresh authoritative partition has no old IDs to delete.
    assert len(checkpoints) == 2 + len(inserts)  # start, registration, each write/completion
    with engine.connect() as c:
        mark = state_store.get_job_state(c, NAME).watermark
        proof = mark['pending_verification'][str(BILL)]
        assert proof['outer_row_count'] == proof['component_row_count'] == count
        assert not mark.get('inflight_bill_day')


def test_partial_date_change_writes_only_its_rows_and_expands_once(prepared, monkeypatch):
    engine, _, _ = prepared
    run(engine)
    values = incoming()
    values[1]['Tags'].append({'TagKey': 'changed', 'TagValue': 'same count'})
    calls = []
    original = job.expand_tencent_bill_details
    def expand(details, **kwargs):
        calls.append(len(details))
        return original(details, **kwargs)
    monkeypatch.setattr(job, 'expand_tencent_bill_details', expand)
    listener, inserts, deletes, _ = observe_writes(engine)
    try:
        result = job.run_sync_tencent_billing_summary(engine, settings=SETTINGS,
            bill_day_start=BILL, bill_day_end=BILL,
            fetch_page=lambda **kw: TencentBillPage(tuple(values[kw['offset']:kw['offset']+2]), 2, None),
            sleep=lambda _: None)
    finally:
        event.remove(engine, 'before_cursor_execute', listener)
    assert calls == [2, 0]
    assert result.rows_written == 1 and result.touched_usage_dates == (BILL,)
    assert len(inserts) == len(deletes) == 1
    assert {str(row['usage_date']) for rows in inserts for row in rows} == {str(BILL)}


def test_unknown_commit_in_daily_entrypoint_does_not_immediately_recover_or_replay(monkeypatch, capsys):
    monkeypatch.setattr(cli, 'run_sync_tencent_billing_summary',
        lambda *a, **kw: (_ for _ in ()).throw(p.UnknownCommit('sensitive payload')))
    monkeypatch.setattr(current_refresh, 'recover', lambda *a, **kw: pytest.fail('unverified source replay'))
    status = cli._run_current_daily(object(), settings=SimpleNamespace(tencent_billing=SETTINGS),
        vendor='tencent', account=ACCOUNT)
    assert status == 1
    output = capsys.readouterr().out
    assert 'UnknownCommit' in output and 'sensitive payload' not in output


def test_batch_byte_limit_splits_without_changing_api_offsets(prepared, monkeypatch):
    engine, _, _ = prepared
    values = [item(BILL, 300+n, usage=BILL) for n in range(6)]
    for value in values:
        value['Tags'].append({'TagKey': 'padding', 'TagValue': 'x'*1000})
    row_size = max(len(pickle.dumps(('row', row))) for row in normalized(BILL, values))
    monkeypatch.setattr(job, '_CURRENT_BATCH_BYTES', row_size+16)
    listener, inserts, _, _ = observe_writes(engine)
    try:
        result, calls = run(engine, values)
    finally:
        event.remove(engine, 'before_cursor_execute', listener)
    assert 1 < len(inserts) <= len(values)
    assert sum(map(len, inserts)) == result.rows_written == len(values)
    assert calls == [(BILL, n) for n in (0, 2, 4, 6)]


def verification_run(engine, fetch):
    return job.run_sync_tencent_billing_summary(engine,
        settings=TencentBillingSettings(account_id=ACCOUNT, page_size=2,
            earliest_bill_day=DAY, import_lag_days=5, verify_lag_days=5),
        now=NOW+timedelta(days=4), queue_attribution=True, fetch_page=fetch,
        fetch_month_summary=lambda **_: pytest.fail('unexpected month request'), sleep=lambda _: None)


@pytest.mark.parametrize('resume_phase', ['probe', None, 'verification'])
def test_smaller_full_fetch_or_verification_reentry_never_registers_or_deletes(prepared, resume_phase):
    engine, _, _ = prepared
    run(engine)
    before_raw = raw(engine)
    with engine.begin() as c:
        before = {d: deepcopy(p.load(c, p.window('tencent', ACCOUNT, d))) for d in (DAY, BILL)}
        if resume_phase != 'probe':
            mark = state_store.get_job_state(c, NAME).watermark
            mark.update(inflight_bill_day=str(BILL), next_offset=1)
            if resume_phase:
                mark['inflight_phase'] = resume_phase
            state_store.checkpoint_job_watermark(c, NAME, mark)
    requests = []
    def fetch(**request):
        requests.append(request['limit'])
        return TencentBillPage((incoming()[0],), 2 if request['limit'] == 1 else 1, None)
    listener, inserts, deletes, _ = observe_writes(engine)
    try:
        with pytest.raises(p.CurrentConflict, match='total decreased'):
            verification_run(engine, fetch)
    finally:
        event.remove(engine, 'before_cursor_execute', listener)
    assert requests == ([1, 2] if resume_phase == 'probe' else [2])
    assert not inserts and not deletes and raw(engine) == before_raw
    with engine.connect() as c:
        assert all(p.load(c, state['W']) == state for state in before.values())
        assert state_store.get_job_state(c, NAME).watermark['pending_verification'][str(BILL)]['outer_row_count'] == 2


@pytest.mark.parametrize('legacy_checkpoint', [False, True])
def test_interrupted_verification_resumes_once_and_does_not_reimport_completed_days(prepared, monkeypatch, legacy_checkpoint):
    engine, _, _ = prepared
    run(engine)
    # Both rows use BILL so the second DB batch fails after a durable prefix.
    values = [item(BILL, 700+n, usage=BILL) for n in range(2)]
    monkeypatch.setattr(job, '_CURRENT_BATCH_ROWS', 1)
    writes = []
    def fail(c, cursor, statement, *args):
        if ' '.join(statement.replace('`', '').upper().split()).startswith('INSERT INTO COST_BQ_EXPORT_SUMMARY_DAILY'):
            writes.append(True)
            if len(writes) == 2:
                raise RuntimeError('private synthetic payload')
    def fetch(**request):
        offset, limit = request['offset'], request['limit']
        return TencentBillPage(tuple(values[offset:offset+limit]), len(values), None)
    event.listen(engine, 'before_cursor_execute', fail)
    try:
        with pytest.raises(p.UnknownCommit):
            verification_run(engine, fetch)
    finally:
        event.remove(engine, 'before_cursor_execute', fail)
    with engine.connect() as c:
        mark = state_store.get_job_state(c, NAME).watermark
        assert mark['inflight_phase'] == 'verification' and mark['inflight_bill_day'] == str(BILL)
        assert mark['next_offset'] == 0 and mark['component_rows_written'] == 1  # split API page
    if legacy_checkpoint:
        with engine.begin() as c:
            mark = state_store.get_job_state(c, NAME).watermark
            mark.pop('inflight_phase')  # deployed checkpoints had no purpose field
            state_store.checkpoint_job_watermark(c, NAME, mark)
    requests = []
    def resumed(**request):
        requests.append((request['bill_day'], request['offset'], request['limit']))
        return fetch(**request)
    result = verification_run(engine, resumed)
    assert requests == [(BILL, 0, 2), (BILL, 2, 2)]
    assert result.bill_days_completed == result.bill_days_verified == (BILL,)
    with engine.connect() as c:
        mark = state_store.get_job_state(c, NAME).watermark
        assert mark['last_completed_bill_day'] == mark['last_verified_bill_day'] == str(BILL)
        assert not mark.get('inflight_bill_day') and str(BILL) not in mark['pending_verification']
    verification_run(engine, lambda **_: pytest.fail('completed verification replayed'))


def test_verification_completion_unknown_commit_preserves_durable_new_watermark(prepared):
    engine, _, _ = prepared
    run(engine)
    armed = []
    def checkpoint(c, cursor, statement, parameters, context, many):
        if not statement.lstrip().upper().startswith('UPDATE COST_JOB_STATE'):
            return
        for row in context.compiled_parameters:
            if row.get('job_name') != NAME:
                continue
            mark = state_store._parse_watermark(row['watermark_json'])
            if not armed and mark.get('last_verified_bill_day') == str(BILL):
                armed.append(True)
                def lose_ack(connection):
                    connection.connection.driver_connection.commit()
                    raise RuntimeError('sensitive COMMIT response')
                event.listen(engine, 'commit', lose_ack, once=True)
    event.listen(engine, 'after_cursor_execute', checkpoint)
    try:
        with pytest.raises(p.UnknownCommit):
            verification_run(engine, lambda **kw: TencentBillPage(
                tuple(incoming()[kw['offset']:kw['offset']+kw['limit']]), 2, None))
    finally:
        event.remove(engine, 'after_cursor_execute', checkpoint)
    assert armed
    with engine.connect() as c:
        state = state_store.get_job_state(c, NAME)
        assert state.last_status == 'failed'
        assert state.watermark['last_verified_bill_day'] == str(BILL)
        assert not state.watermark.get('inflight_bill_day')
        assert str(BILL) not in state.watermark['pending_verification']
        assert 'sensitive' not in state.last_error
    verification_run(engine, lambda **_: pytest.fail('durable completion was overwritten'))


def test_other_account_same_date_and_inflight_range_remain_isolated(prepared):
    engine, _, _ = prepared
    other = ACCOUNT+'0'
    original = raw(engine)[0]
    with engine.begin() as c:
        row = {k: v for k, v in original.items() if k not in ('id', 'created_at', 'updated_at')}
        row.update(account_id=other, export_partition_date=str(BILL), usage_date=str(BILL))
        keys = tuple(row)
        c.execute(text('INSERT INTO cost_bq_export_summary_daily ('+','.join(keys)+') VALUES ('+
            ','.join(':'+key for key in keys)+')'), bind_decimal_rows([row]))
        w = p.window('tencent', other, BILL)
        state = p.lock(c, w, create_mode='live')
        state_store.mark_job_started(c, NAME.replace(ACCOUNT, other)+f':range:{BILL}:{BILL}',
            {'account_id': other, 'inflight_bill_day': str(BILL)})
    before_raw = [r for r in raw(engine) if r['account_id'] == other]
    run(engine)
    assert [r for r in raw(engine) if r['account_id'] == other] == before_raw
    with engine.connect() as c:
        assert p.load(c, w) == state
        job.require_complete_tencent_raw_input(c, account_id=ACCOUNT)


def test_recovery_initialization_exception_is_a_safe_nonzero_daily_result(monkeypatch, capsys):
    monkeypatch.setattr(cli, 'run_sync_tencent_billing_summary', lambda *a, **kw: None)
    monkeypatch.setattr(current_refresh, 'recover',
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('private SQL params')))
    assert cli._run_current_daily(object(), settings=SimpleNamespace(tencent_billing=SETTINGS),
        vendor='tencent', account=ACCOUNT) == 1
    output = capsys.readouterr().out
    assert 'recovery-initialization' in output and 'private SQL params' not in output


def test_failed_original_source_scope_is_attempted_only_once_across_its_usage_windows(prepared, monkeypatch):
    engine, _, _ = prepared
    run(engine)
    with engine.begin() as c:
        mark = state_store.get_job_state(c, NAME).watermark
        scope = p.load(c, p.window('tencent', ACCOUNT, BILL))['inputs']['S']['scope']
        mark.update(inflight_bill_day=str(BILL), inflight_phase='verification', current_partition_scope=scope)
        state_store.checkpoint_job_watermark(c, NAME, mark)
        for day in (DAY, BILL):
            state = p.lock(c, p.window('tencent', ACCOUNT, day))
            state['inputs']['S']['status'] = 'unknown'
            p.revoke(c, state)
            p.save(c, state)
    requests = []
    def unavailable(**request):
        requests.append(request['bill_day'])
        raise ValueError('private SDK payload')
    monkeypatch.setattr(job, 'fetch_tencent_bill_detail_page', unavailable)
    monkeypatch.setattr(job.time, 'sleep', lambda _: None)
    result = current_refresh.recover(engine, vendor='tencent', account_id=ACCOUNT,
        settings=SimpleNamespace(tencent_billing=SETTINGS))
    assert len(result['failed']) == 2 and result['completed'] == 0
    assert requests == [BILL]*3  # one bounded provider retry loop, not one per W


def test_successor_generic_owner_fences_the_next_batch_and_late_failure(prepared, monkeypatch):
    engine, _, _ = prepared
    monkeypatch.setattr(job, '_CURRENT_BATCH_ROWS', 1)
    values = [item(BILL, 900+n, usage=BILL) for n in range(2)]
    fired = []
    def insert(c, cursor, statement, *args):
        if fired or not ' '.join(statement.replace('`', '').upper().split()).startswith('INSERT INTO COST_BQ_EXPORT_SUMMARY_DAILY'):
            return
        fired.append(True)
        def successor(connection):
            mark = state_store.get_job_state(connection, NAME).watermark
            mark[state_store.CURRENT_SOURCE_OWNER] = 'successor-owner'
            connection.execute(text('UPDATE cost_job_state SET watermark_json=:payload WHERE job_name=:name'),
                {'payload': p.canonical(mark), 'name': NAME})
        event.listen(engine, 'commit', successor, once=True)
    event.listen(engine, 'after_cursor_execute', insert)
    try:
        with pytest.raises(p.CurrentConflict, match='checkpoint superseded'):
            run(engine, values)
    finally:
        event.remove(engine, 'after_cursor_execute', insert)
    assert fired
    assert sum(str(row['export_partition_date']) == str(BILL) for row in raw(engine)) == 1
    with engine.connect() as c:
        state = state_store.get_job_state(c, NAME)
        assert state.last_status == 'running'
        assert state.watermark[state_store.CURRENT_SOURCE_OWNER] == 'successor-owner'
        assert state.watermark['component_rows_written'] == 1


def test_one_api_row_with_many_components_still_has_bounded_db_batches(prepared):
    engine, _, _ = prepared
    value = item(BILL, 1200, usage=BILL)
    component = value['ComponentSet'][0]
    value['ComponentSet'] = [{**component, 'ComponentCode': f'component-{n}'} for n in range(1001)]
    listener, inserts, _, _ = observe_writes(engine)
    try:
        result, calls = run(engine, [value])
    finally:
        event.remove(engine, 'before_cursor_execute', listener)
    assert calls == [(BILL, 0)]
    assert result.outer_rows_seen == 1 and result.component_rows_seen == result.rows_written == 1001
    assert [len(rows) for rows in inserts] == [1000, 1]


def test_partition_deletes_are_bounded_and_keep_other_partitions(prepared):
    engine, _, _ = prepared
    values = [item(BILL, 2000+n, usage=BILL) for n in range(1001)]
    run(engine, values)
    before = [r for r in raw(engine) if str(r['export_partition_date']) != str(BILL)]
    for value in values:
        value['Tags'].append({'TagKey': 'new', 'TagValue': 'same count'})
    deletes = []
    def observe(c, cursor, statement, parameters, context, many):
        if ' '.join(statement.replace('`', '').upper().split()).startswith('DELETE FROM COST_BQ_EXPORT_SUMMARY_DAILY'):
            row = context.compiled_parameters[0]
            deletes.append(len(row['ids']) if 'ids' in row else sum(key.startswith('ids_') for key in row))
    event.listen(engine, 'before_cursor_execute', observe)
    try:
        result = job.run_sync_tencent_billing_summary(engine, settings=SETTINGS,
            bill_day_start=BILL, bill_day_end=BILL,
            fetch_page=lambda **kw: TencentBillPage(tuple(values[kw['offset']:kw['offset']+2]), 1001, None),
            sleep=lambda _: None)
    finally:
        event.remove(engine, 'before_cursor_execute', observe)
    assert deletes == [1000, 1] and result.rows_written == 1001
    assert [r for r in raw(engine) if str(r['export_partition_date']) != str(BILL)] == before


@pytest.mark.parametrize('fault', ['second-delete', 'second-delete-commit-ack'])
def test_partial_partition_delete_recovers_only_its_original_frozen_scope(prepared, monkeypatch, fault):
    from cost_insight.jobs import tencent_loaded_partitions as loaded

    engine, _, _ = prepared
    values = incoming()+[item(BILL, 3100, usage=BILL)]
    run(engine, values)
    assert current_refresh.recover(engine, vendor='tencent', account_id=ACCOUNT,
        settings=SimpleNamespace(tencent_billing=SETTINGS))['failed'] == []
    windows = [p.window('tencent', ACCOUNT, day) for day in (DAY, BILL)]
    with engine.begin() as c:
        receipts = {w['usage_date']: deepcopy(p.load(c, w)['ack_receipt']) for w in windows}
        assert all(receipts.values())
        assert all(p.verify_certificate(c, w) for w in windows)
        # Same bill/usage dates in another account must survive every DELETE.
        other = ACCOUNT+'0'
        row = {k: v for k, v in normalized(BILL, [values[1]])[0].items() if k != 'is_split_source'}
        row['account_id'] = other
        keys = tuple(row)
        c.execute(text('INSERT INTO '+loaded.TABLE+' ('+','.join(keys)+') VALUES ('+
            ','.join(':'+key for key in keys)+')'), bind_decimal_rows([row]))
        other_w = p.window('tencent', other, BILL)
        other_state = deepcopy(p.lock(c, other_w, create_mode='live'))
        fields = loaded.business_fields(c)
    original = raw(engine)
    target = [r for r in original if r['account_id'] == ACCOUNT and str(r['export_partition_date']) == str(BILL)]
    assert len(target) == 3
    isolated = [r for r in original if r not in target]
    for value in values:
        value['Tags'].append({'TagKey': 'replacement', 'TagValue': 'same-count-new-content'})
    replacement = normalized(BILL, values)
    expected_payload = loaded.snapshot(replacement, fields)
    expected_base = {w['usage_date']: loaded.snapshot((r for r in isolated
        if r['vendor'] == w['vendor'] and r['account_id'] == w['account_id']
        and str(r['usage_date']) == w['usage_date']), fields) for w in windows}
    expected_windows = {w['usage_date']: loaded.snapshot([r for r in isolated+replacement
        if r['vendor'] == w['vendor'] and r['account_id'] == w['account_id']
        and str(r['usage_date']) == w['usage_date']], fields) for w in windows}
    monkeypatch.setattr(job, '_CURRENT_BATCH_ROWS', 1)
    deletes, inserts, durable = [], [], []
    def interrupt(c, cursor, statement, parameters, context, many):
        sql = ' '.join(statement.replace('`', '').upper().split())
        if sql.startswith('INSERT INTO '+loaded.TABLE.upper()):
            inserts.append(True)
        if not sql.startswith('DELETE FROM '+loaded.TABLE.upper()):
            return
        row = context.compiled_parameters[0]
        ids = row['ids'] if 'ids' in row else [value for key, value in row.items() if key.startswith('ids_')]
        assert len(ids) == 1
        deletes.append(ids[0])
        if len(deletes) == 2:
            # The next DELETE sees the first batch from a distinct transaction.
            with engine.connect() as reader:
                remaining = reader.execute(text('SELECT id FROM '+loaded.TABLE+' WHERE vendor=:vendor '
                    'AND account_id=:account AND export_partition_date=:bill ORDER BY id'),
                    {'vendor': 'tencent', 'account': ACCOUNT, 'bill': BILL}).scalars().all()
            durable.append(remaining)
            assert remaining == [r['id'] for r in target[1:]]
            if fault == 'second-delete':
                raise RuntimeError('synthetic second DELETE failed before execution')
            def lose_ack(connection):
                connection.connection.driver_connection.commit()
                raise RuntimeError('synthetic durable second DELETE lost COMMIT response')
            event.listen(engine, 'commit', lose_ack, once=True)
    served, requests = values, []
    def fetch(**request):
        requests.append((request['bill_day'], request['offset'], request['limit']))
        offset, limit = request['offset'], request['limit']
        return TencentBillPage(tuple(served[offset:offset+limit]), len(served), None)
    event.listen(engine, 'before_cursor_execute', interrupt)
    try:
        with pytest.raises(p.UnknownCommit):
            verification_run(engine, fetch)
    finally:
        event.remove(engine, 'before_cursor_execute', interrupt)
    assert durable and deletes == [r['id'] for r in target[:2]] and inserts == []
    partial = raw(engine)
    committed = 1 if fault == 'second-delete' else 2
    assert [r['id'] for r in partial if r['account_id'] == ACCOUNT
        and str(r['export_partition_date']) == str(BILL)] == [r['id'] for r in target[committed:]]
    assert [r for r in partial if not (r['account_id'] == ACCOUNT
        and str(r['export_partition_date']) == str(BILL))] == isolated
    with engine.connect() as c:
        checkpoint = deepcopy(state_store.get_job_state(c, NAME).watermark)
        scope = deepcopy(checkpoint[loaded.SCOPE_KEY])
        assert checkpoint['inflight_bill_day'] == str(BILL) and checkpoint['inflight_phase'] == 'verification'
        assert checkpoint['next_offset'] == checkpoint['outer_rows_written'] == checkpoint['component_rows_written'] == 0
        assert checkpoint['expected_total'] == checkpoint['pending_verification'][str(BILL)]['outer_row_count'] == 3
        assert scope['usage_manifest'] == [str(DAY), str(BILL)]
        assert scope['payload'] == expected_payload and scope['base'] == expected_base
        assert scope['candidate'] == expected_windows
        failed_tokens = {w['usage_date']: p.load(c, w)['inputs']['S']['token'] for w in windows}

    def assert_unpublished(status):
        with engine.connect() as c:
            for w in windows:
                state = p.load(c, w)
                assert state['inputs']['S']['status'] == status and state['inputs']['S']['scope'] == scope
                if status == 'unknown':
                    assert state['inputs']['S']['token'] == failed_tokens[w['usage_date']]
                    assert p.queue(c, w) is None
                assert 'A' not in state['inputs'] and p.current_certificate(c, state) is None
                with pytest.raises(p.CurrentConflict):
                    p.verify_certificate(c, w)
                # A historical receipt may remain, but cannot acknowledge this S.
                assert state['ack_receipt'] == receipts[w['usage_date']]
                assert state['ack_receipt']['s'] != state['inputs']['S']['generation']
                assert state['ack_receipt']['r'] != state['source_revision']
            assert p.load(c, other_w) == other_state
    assert_unpublished('unknown')
    monkeypatch.setattr(job, 'fetch_tencent_bill_detail_page', fetch)

    def reject_reentry(message):
        mutations = []
        def observe(c, cursor, statement, *args):
            sql = ' '.join(statement.replace('`', '').upper().split())
            if sql.startswith(tuple(verb+' '+loaded.TABLE.upper() for verb in ('INSERT INTO', 'DELETE FROM', 'UPDATE'))):
                mutations.append(sql)
        event.listen(engine, 'before_cursor_execute', observe)
        try:
            with pytest.raises(p.CurrentConflict, match=message):
                job.resume_current_bill_day(engine, settings=SETTINGS, scope=scope)
        finally:
            event.remove(engine, 'before_cursor_execute', observe)
        assert mutations == []
        assert_unpublished('unknown')

    # Each proof is exercised on the actual partially deleted partition, before
    # exact-scope recovery; none may be inferred from next_offset or old ACKs.
    served = deepcopy(values)
    served[0]['Tags'].append({'TagKey': 'payload-drift', 'TagValue': 'must-reject'})
    reject_reentry('payload/base')
    served = values
    retained = next(r for r in isolated if r['account_id'] == ACCOUNT)
    with engine.begin() as c:
        c.execute(text('UPDATE '+loaded.TABLE+' SET net_cost=net_cost+1 WHERE id=:id'), {'id': retained['id']})
    reject_reentry('payload/base')
    with engine.begin() as c:
        c.execute(text('UPDATE '+loaded.TABLE+' SET net_cost=:cost WHERE id=:id'),
            {'id': retained['id'], 'cost': retained['net_cost']})
        narrowed = deepcopy(checkpoint)
        narrowed[loaded.SCOPE_KEY]['usage_manifest'] = [str(BILL)]
        state_store.checkpoint_job_watermark(c, NAME, narrowed)
    reject_reentry('manifest')
    with engine.begin() as c:
        state_store.checkpoint_job_watermark(c, NAME, checkpoint)
    assert raw(engine) == partial
    requests.clear()
    evidence, usage_dates = job.resume_current_bill_day(engine, settings=SETTINGS, scope=scope)
    assert requests == [(BILL, 0, 2), (BILL, 2, 2)]
    assert evidence['source_rows_written'] == evidence['component_row_count'] == evidence['outer_row_count'] == 3
    assert usage_dates == (DAY, BILL)
    assert_unpublished('complete')
    final = raw(engine)
    assert [r for r in final if not (r['account_id'] == ACCOUNT
        and str(r['export_partition_date']) == str(BILL))] == isolated
    assert loaded.snapshot((r for r in final if r['account_id'] == ACCOUNT
        and str(r['export_partition_date']) == str(BILL)), fields) == expected_payload
    with engine.connect() as c:
        for w in windows:
            assert loaded.snapshot(loaded.read_window(c, w), fields) == expected_windows[w['usage_date']]
            state = p.load(c, w)
            assert state['inputs']['S']['token'] != failed_tokens[w['usage_date']]
            assert p.queue(c, w) == state['queue_gen'] and p.queue(c, w) != receipts[w['usage_date']]['q']
    outcome = current_refresh.recover(engine, vendor='tencent', account_id=ACCOUNT,
        settings=SimpleNamespace(tencent_billing=SETTINGS))
    assert outcome['failed'] == [] and outcome['completed'] == 2
    with engine.connect() as c:
        for w in windows:
            state = p.load(c, w)
            assert state['inputs']['S']['scope'] == scope
            assert state['ack_receipt'] == p.ack_request(state, p.verify_certificate(c, w))
            assert p.queue(c, w) is None
        assert p.load(c, other_w) == other_state
    assert requests == [(BILL, 0, 2), (BILL, 2, 2)]
    assert raw(engine) == final


def test_final_full_business_verification_remains_mandatory(prepared):
    engine, _, _ = prepared
    def corrupt(c, cursor, statement, *args):
        if ' '.join(statement.replace('`', '').upper().split()).startswith('INSERT INTO COST_BQ_EXPORT_SUMMARY_DAILY'):
            c.execute(text('UPDATE cost_bq_export_summary_daily SET region=:region '
                'WHERE vendor=:vendor AND account_id=:account AND export_partition_date=:day'),
                {'region': 'corrupted', 'vendor': 'tencent', 'account': ACCOUNT, 'day': BILL})
    event.listen(engine, 'after_cursor_execute', corrupt)
    try:
        with pytest.raises(p.UnknownCommit):
            run(engine)
    finally:
        event.remove(engine, 'after_cursor_execute', corrupt)
    with engine.connect() as c:
        for day in (DAY, BILL):
            state = p.load(c, p.window('tencent', ACCOUNT, day))
            assert state['inputs']['S']['status'] == 'unknown'
            assert p.queue(c, state['W']) is None and p.current_certificate(c, state) is None


def test_failure_logs_and_persisted_error_contain_no_sdk_payload_or_traceback(prepared, caplog):
    engine, _, _ = prepared
    private = 'PRIVATE-BILL-IDENTIFIER-AND-SDK-PAYLOAD'
    def unavailable(**request):
        raise OSError(2013, private)
    with pytest.raises(OSError):
        job.run_sync_tencent_billing_summary(engine, settings=SETTINGS, now=NOW,
            queue_attribution=True, fetch_page=unavailable, sleep=lambda _: None)
    assert 'stage=fetch-freeze' in caplog.text and 'errno=2013' in caplog.text
    assert private not in caplog.text
    assert all(record.exc_info is None for record in caplog.records if record.name.startswith('cost_insight.jobs'))
    with engine.connect() as c:
        error = state_store.get_job_state(c, NAME).last_error
        assert '2013' in error and private not in error


def test_oversized_normalized_row_fails_before_registration_or_raw_write(prepared, monkeypatch):
    engine, _, _ = prepared
    before = raw(engine)
    monkeypatch.setattr(job, '_CURRENT_BATCH_BYTES', 1)
    with pytest.raises(ValueError, match='byte budget'):
        run(engine)
    assert raw(engine) == before
    with engine.connect() as c:
        assert p.load(c, p.window('tencent', ACCOUNT, DAY))['mode'] == 'snapshot_only'
        assert state_store.get_job_state(c, p.job_name(p.window('tencent', ACCOUNT, BILL))) is None


def test_essd_freeze_error_keeps_its_safe_stage_for_recovery(monkeypatch):
    from cost_insight.jobs import resource_essd
    def fail(*args):
        raise ValueError('private frozen resource payload')
    monkeypatch.setattr(resource_essd, 'compact_rows', fail)
    with pytest.raises(ValueError) as error:
        p.materialize(object(), w=p.window('tencent', ACCOUNT, BILL), source_rows=(),
            serving_rows=(), captured_revision=0, currency='CNY')
    assert error.value.tencent_stage == 'essd-freeze'


def test_unknown_ack_stops_this_pass_then_resumes_without_republishing(prepared, monkeypatch, caplog):
    engine, _, _ = prepared
    run(engine)
    original = p.acknowledge
    def fail(*args, **kwargs):
        raise p.UnknownCommit('private ACK response')
    monkeypatch.setattr(p, 'acknowledge', fail)
    result = current_refresh.recover(engine, vendor='tencent', account_id=ACCOUNT,
        settings=SimpleNamespace(tencent_billing=SETTINGS))
    assert result['completed'] == 0 and len(result['failed']) == 1
    assert 'stage=verify-exact-ack' in caplog.text and 'private ACK response' not in caplog.text
    with engine.connect() as c:
        published = [deepcopy(p.load(c, p.window('tencent', ACCOUNT, day))) for day in (DAY, BILL)]
        published = [state for state in published if state['writer']['phase'] == 'succeeded']
    assert len(published) == 1
    monkeypatch.setattr(p, 'acknowledge', original)
    result = current_refresh.recover(engine, vendor='tencent', account_id=ACCOUNT,
        settings=SimpleNamespace(tencent_billing=SETTINGS))
    assert result['failed'] == [] and result['completed'] == 2
    with engine.connect() as c:
        actual = p.load(c, published[0]['W'])
        assert actual['writer'] == published[0]['writer']
        assert actual['inputs']['A'] == published[0]['inputs']['A']
        assert actual['ack_receipt'] == p.ack_request(actual, p.verify_certificate(c, actual['W']))
        assert p.queue(c, actual['W']) is None
