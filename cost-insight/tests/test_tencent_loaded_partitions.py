"""Loaded observations are explicit local evidence, not a cloud snapshot or watermark."""
import hashlib
import json
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import event, inspect, text

from cost_insight.common.config import TENCENT_CI_SOURCE, TencentBillingSettings
from cost_insight.common.row_utils import bind_decimal_rows
from cost_insight.jobs import current_refresh, state_store
from cost_insight.jobs import resource_current as p
from cost_insight.jobs import resource_essd as essd
from cost_insight.jobs import sync_tencent_billing_summary as source
from cost_insight.jobs import tencent_loaded_partitions as loaded
from cost_insight.jobs.cost_sources import ensure_cost_source_enabled
from cost_insight.jobs.job_keys import source_job_name
from cost_insight.jobs.sync_gcp_billing_summary import _normalize_summary_row
from cost_insight.sources.tencent_billing import TencentBillPage, expand_tencent_bill_details
from test_current_tencent_refresh import setup
from test_resource_current_review_regressions import schema as schema  # noqa: PLC0414
from test_resource_essd import ESSD_SCHEMA, frozen_rows
from test_sync_tencent_billing_summary import _detail

DAY = date(2026, 12, 1)
BILL = DAY + timedelta(days=20)
ACCOUNT = TENCENT_CI_SOURCE[1]
W = p.window('tencent', ACCOUNT, DAY)
NAME = source_job_name(source.JOB_NAME, vendor='tencent', account_id=ACCOUNT)
SETTINGS = TencentBillingSettings(account_id=ACCOUNT, page_size=2, earliest_bill_day=DAY, import_lag_days=1)
NOW = datetime(2026, 12, 22, tzinfo=UTC)


def item(day, index, usage=DAY, cost='1.5'):
    value = _detail(index, day=str(day), cost=cost)
    value['FeeBeginTime'] = f'{usage} 01:00:00'
    value['FeeEndTime'] = f'{usage} 02:00:00'
    return value


def normalized(day, values):
    return [_normalize_summary_row(row, preserve_source_row_hash=True) for row in
            expand_tencent_bill_details(values, expected_bill_day=day, account_id=ACCOUNT)]


def raw(engine):
    with engine.connect() as c:
        return [dict(r) for r in c.execute(text('SELECT * FROM '+loaded.TABLE+' ORDER BY id')).mappings()]


def seed(engine, path, monkeypatch):
    if engine.dialect.name == 'sqlite':
        setup(engine)
        with engine.begin() as c:
            for statement in ESSD_SCHEMA:
                c.exec_driver_sql(statement)
            c.exec_driver_sql('CREATE TABLE cost_resource_serving_publication(vendor TEXT,account_id TEXT,usage_date TEXT,basis_key TEXT,active_materialization_version TEXT,currency TEXT,source_row_count INTEGER,total_list_cost NUMERIC,detail_list_cost NUMERIC)')
    else:
        with engine.begin() as c:
            c.exec_driver_sql('CREATE TABLE ci_l1_builds(start_time DATETIME,completion_time DATETIME,cloud_phase TEXT,author TEXT,org TEXT,repo TEXT,run_seconds DECIMAL(18,2),total_seconds DECIMAL(18,2))')
    with engine.begin() as c:
        ensure_cost_source_enabled(c, vendor='tencent', account_id=ACCOUNT, display_name=ACCOUNT, dry_run=False)
        columns = {r['name'] for r in inspect(c).get_columns(loaded.TABLE)}
        for n in range(20):
            day = DAY+timedelta(days=n)
            for row in normalized(day, [item(day, n+1)]):
                keys = sorted(columns & row.keys())
                c.execute(text('INSERT INTO '+loaded.TABLE+' ('+','.join(keys)+') VALUES ('+','.join(':'+k for k in keys)+')'), bind_decimal_rows([row]))
        state_store.mark_job_failed(c, NAME, {'account_id': ACCOUNT,
            'first_completed_bill_day': str(DAY), 'last_completed_bill_day': str(BILL-timedelta(days=1)),
            'pending_verification': {}}, 'synthetic historical downstream failure')
    # Explicit synthetic history_snapshot_essd_v2, validated by unmodified admit.
    rows = frozen_rows(2, day=str(DAY))
    bundle = essd.compact_rows(rows, W)
    with engine.begin() as c:
        for table, values in ((p.DAILY, bundle.ordinary), (essd.DISKS, bundle.disks), (essd.MEMBERS, bundle.members)):
            for row in values:
                keys = tuple(row)
                c.execute(text('INSERT INTO '+table+' ('+','.join(keys)+') VALUES ('+','.join(':'+k for k in keys)+')'), bind_decimal_rows([row]))
        actual = essd.read_bundle(c, W)
        registry = dict(c.execute(text('SELECT * FROM cost_sources WHERE vendor=:vendor AND account_id=:account_id'), W).mappings().one())
        c.execute(text("INSERT INTO cost_resource_serving_publication(vendor,account_id,usage_date,basis_key,active_materialization_version,currency,source_row_count,total_list_cost,detail_list_cost) VALUES (:vendor,:account_id,:usage_date,'native','synthetic-historical-native','CNY',20,40,40)"), W)
        pointer = dict(c.execute(text("SELECT * FROM cost_resource_serving_publication WHERE "+p.where()+" AND basis_key='native'"), W).mappings().one())
        cert = {**W, 'refresh_epoch': 0, 'source_revision': 0, 'output_row_count': actual.logical_count,
            'output_digest': actual.output_digest(), 'currency': 'CNY', 'source_row_count': 20, 'total_list_cost': Decimal(40)}
        cert.pop('basis_key')
        c.execute(text('INSERT INTO '+p.PUBLICATION+' ('+','.join(cert)+') VALUES ('+','.join(':'+k for k in cert)+')'), bind_decimal_rows([cert]))
        state = p.lock(c, W, create_mode='snapshot_only')
        state['writer'] = {'epoch': 1, 'phase': 'protected', 'last_seq': 1}
        counts = {p.DAILY: len(actual.ordinary), essd.DISKS: len(actual.disks), essd.MEMBERS: len(actual.members)}
        frozen = {'source': {'rows': actual.logical_count}, 'output': {'format': essd.FORMAT,
            'logical_rows': actual.logical_count, 'output_digest': actual.output_digest(), 'physical_batches': 1,
            'physical_counts': counts}, 'active_version': 'synthetic-historical-native',
            'runtime': {'source_commit': 'd9af1f21918486df1753ae49dab104d02a7c4d10'}}
        state['baseline_provenance'] = {'kind': 'history_snapshot_essd_v2', 'owner': {'run_id': 'OFFLINE-SYNTHETIC-ONLY',
            'manifest_sha256': 'b'*64, 'window_id': 'synthetic-w', 'batch_size': 400}, 'frozen': frozen,
            'registry_digest': p.digest(registry), 'progress': {'counts': counts}, 'active_version': 'synthetic-historical-native',
            'pointer_digest': p.digest(pointer), 'public_watermark_digest': None, 'output_digest': actual.output_digest()}
        p.save(c, state)
        history = {str(DAY+timedelta(days=n)): {'grade': 'historical_eof_key_amount' if n in (2, 3, 18, 19) else 'historical_eof_count',
            'completion_ref': 'SYNTHETIC verified EOF/count fixture', 'complete_partition_row_count': 1} for n in range(20)}
        proof = loaded.freeze_loaded_window(c, W, history)
    evidence = {'version': 1, 'vendor': 'tencent', 'account_sha256': hashlib.sha256(ACCOUNT.encode()).hexdigest(),
        'contract': 'accepted_loaded_observations_v1', 'windows': {str(DAY): proof}}
    path.write_text(json.dumps(evidence))
    monkeypatch.setenv(loaded.EVIDENCE_ENV, str(path))
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    return evidence, deepcopy(state), raw(engine), pointer, bundle.output_digest()


def incoming():
    return [{**row, 'ProductCode': 'sp_cbs_essd', 'BusinessCode': 'p_cbs',
        'ResourceId': 'disk-'+str(index), 'ResourceName': 'synthetic ESSD '+str(index)}
        for index, row in enumerate([item(BILL, 99, cost='-0.25'), item(BILL, 100, usage=BILL, cost='2.5')])]


def run(engine, values=None, **kwargs):
    values = incoming() if values is None else values
    requests = []
    def fetch(**request):
        requests.append((request['bill_day'], request['offset']))
        offset = request['offset']
        return TencentBillPage(tuple(values[offset:offset+SETTINGS.page_size]), len(values), None)
    result = source.run_sync_tencent_billing_summary(engine, settings=SETTINGS, now=NOW,
        queue_attribution=True, fetch_page=fetch,
        fetch_month_summary=lambda **_: pytest.fail('unexpected month request'), sleep=lambda _: None, **kwargs)
    return result, requests


def assert_preserved(engine, old, pointer, bundle_digest):
    assert [r for r in raw(engine) if str(r['export_partition_date']) != str(BILL)] == old
    with engine.connect() as c:
        assert dict(c.execute(text('SELECT * FROM cost_resource_serving_publication WHERE '+p.where()), W).mappings().one()) == pointer
        assert essd.read_bundle(c, W).output_digest() == bundle_digest


@pytest.fixture
def prepared(schema, tmp_path, monkeypatch):
    path = tmp_path/'evidence.json'
    return schema, path, seed(schema, path, monkeypatch)


def test_protected_first_handoff_real_queue_and_following_live_day(prepared, monkeypatch):
    engine, path, (_, original, old, pointer, digest) = prepared
    result, requests = run(engine)
    assert result.touched_usage_dates == (DAY, BILL) and result.rows_written == 2
    assert requests == [(BILL, 0), (BILL, 2)]
    assert_preserved(engine, old, pointer, digest)
    with engine.connect() as c:
        for day in (DAY, BILL):
            state = p.load(c, p.window('tencent', ACCOUNT, day))
            assert state['inputs']['S']['status'] == 'complete'
            assert state['inputs']['S']['scope']['usage_manifest'] == [str(DAY), str(BILL)]
            assert state['inputs']['D']['profile']['profile'] == 'tencent_ci'
            assert p.queue(c, state['W']) == state['queue_gen']
            job = state_store.get_job_state(c, p.queue_name(state['W']))
            assert job.last_status == 'pending' and job.watermark['generation'] == state['queue_gen']
        assert state_store.get_job_state(c, NAME).watermark.get(loaded.SCOPE_KEY) is None
        assert p.load(c, W)['baseline_provenance'] == original['baseline_provenance']
        assert c.execute(text('SELECT COUNT(*) FROM '+p.PUBLICATION)).scalar_one() == 0
    # Old evidence is irrelevant after takeover; next daily partition is not blocked.
    path.unlink()
    next_day = BILL+timedelta(days=1)
    source.run_sync_tencent_billing_summary(engine, settings=SETTINGS, now=NOW+timedelta(days=1),
        queue_attribution=True, fetch_page=lambda **_: TencentBillPage((item(next_day, 101),), 1, None),
        fetch_month_summary=lambda **_: pytest.fail('month'), sleep=lambda _: None)
    assert len(raw(engine)) == 23


@pytest.mark.parametrize('fault', ['missing_file', 'missing_window', 'wrong_account', 'wrong_contract',
    'control', 'missing_partition', 'part_count', 'part_digest', 'whole_digest', 'whole_count', 'history', 'full_count', 'raw_tag', 'strict_pointer'])
def test_evidence_fail_closed_before_any_raw_write(prepared, fault):
    engine, path, (evidence, _, old, _, _) = prepared
    proof = evidence['windows'][str(DAY)]
    part = proof['partitions'][str(DAY)]
    if fault == 'missing_file':
        path.unlink()
    elif fault == 'missing_window':
        evidence['windows'] = {}
    elif fault == 'wrong_account':
        evidence['account_sha256'] = 'a'*64
    elif fault == 'wrong_contract':
        evidence['contract'] = 'arbitrary-inventory'
    elif fault == 'control':
        proof['control_digest'] = 'a'*64
    elif fault == 'missing_partition':
        del proof['partitions'][str(DAY)]
    elif fault == 'part_count':
        part['row_count'] = 2
    elif fault == 'part_digest':
        part['business_digest'] = 'a'*64
    elif fault == 'whole_digest':
        proof['business_digest'] = 'a'*64
    elif fault == 'whole_count':
        proof['row_count'] = 19
    elif fault == 'history':
        part['history']['grade'] = 'watermark-only'
    elif fault == 'full_count':
        part['history']['complete_partition_row_count'] = 2
    elif fault == 'raw_tag':
        with engine.begin() as c:
            c.execute(text("UPDATE "+loaded.TABLE+" SET vendor_tags_json='{}' WHERE export_partition_date=:day"), {'day': DAY})
        old = raw(engine)
    elif fault == 'strict_pointer':
        with engine.begin() as c:
            c.execute(text("UPDATE cost_resource_serving_publication SET active_materialization_version='changed'"))
    if fault != 'missing_file':
        path.write_text(json.dumps(evidence))
    with pytest.raises(p.CurrentConflict):
        run(engine)
    assert raw(engine) == old
    with engine.connect() as c:
        assert p.load(c, W)['mode'] == 'snapshot_only'
        assert p.queue(c, W) is None


@pytest.mark.parametrize('fault', ['delete', 'partial', 'final_ack'])
def test_original_native_recovery_uses_full_manifest(prepared, monkeypatch, fault):
    engine, _, (_, _, old, pointer, digest) = prepared
    exercise_failure(engine, monkeypatch, old, pointer, digest, fault)


def exercise_failure(engine, monkeypatch, old, pointer, digest, fault, *, restart=False):
    fired, inserts = [], []
    def fail(c, cursor, statement, parameters, *args):
        clean = ' '.join(statement.replace('`', '').upper().split())
        if clean.startswith('INSERT INTO '+loaded.TABLE.upper()):
            inserts.append(True)
        if fired:
            return
        should_fail = (fault == 'delete' and clean.startswith('INSERT INTO '+loaded.TABLE.upper())
            or fault == 'partial' and len(inserts) == 2
            or fault == 'final_ack' and clean.startswith('INSERT INTO COST_JOB_STATE')
                and 'daily_attribution:tencent:' in str(parameters))
        if should_fail:
            fired.append(True)
            if fault == 'final_ack':
                def lose_ack(connection):
                    connection.connection.driver_connection.commit()
                    raise RuntimeError('synthetic durable COMMIT lost acknowledgement')
                event.listen(engine, 'commit', lose_ack, once=True)
            else:
                raise RuntimeError('synthetic source failure')
    # Force separate DB batches as well as API pages for the committed-prefix fault.
    monkeypatch.setattr(source, '_CURRENT_BATCH_ROWS', 1)
    original_settings = globals()['SETTINGS']
    globals()['SETTINGS'] = TencentBillingSettings(account_id=ACCOUNT, page_size=1, earliest_bill_day=DAY, import_lag_days=1)
    event.listen(engine, 'before_cursor_execute', fail)
    try:
        with pytest.raises(p.CurrentConflict):
            run(engine)
    finally:
        event.remove(engine, 'before_cursor_execute', fail)
        globals()['SETTINGS'] = original_settings
    assert fired
    assert_preserved(engine, old, pointer, digest)
    with engine.connect() as c:
        for day in (DAY, BILL):
            state = p.load(c, p.window('tencent', ACCOUNT, day))
            assert state['inputs']['S']['status'] == ('complete' if fault == 'final_ack' else 'unknown')
            assert state['ack_receipt'] is None and 'A' not in state['inputs']
            if fault != 'final_ack':
                assert p.queue(c, state['W']) is None
        before = deepcopy(p.load(c, W)['inputs']['S'])
    seen = []
    def fetch(**request):
        seen.append((request['bill_day'], request['offset']))
        values = incoming()
        return TencentBillPage(tuple(values[request['offset']:request['offset']+2]), len(values), None)
    monkeypatch.setattr(source, 'fetch_tencent_bill_detail_page', fetch)
    engine.dispose()
    if restart:
        outcome, fetched = recover_in_new_process(engine)
        assert fetched == ([] if fault == 'final_ack' else [[str(BILL), 0], [str(BILL), 2]])
    else:
        outcome = current_refresh.recover(engine, vendor='tencent', account_id=ACCOUNT,
            settings=SimpleNamespace(tencent_billing=SETTINGS))
        assert seen == ([] if fault == 'final_ack' else [(BILL, 0), (BILL, 2)])
    assert outcome['failed'] == [] and outcome['completed'] == 2
    assert len(raw(engine)) == len(old)+2
    with engine.connect() as c:
        for day in (DAY, BILL):
            w = p.window('tencent', ACCOUNT, day)
            state = p.load(c, w)
            cert = p.verify_certificate(c, w)
            assert state['inputs']['A']['status'] == 'complete'
            assert state['ack_receipt'] == p.ack_request(state, cert)
            assert p.queue(c, w) is None
            assert essd.read_bundle(c, w).disks, 'new native ESSD must be physically materialized'
        if fault == 'final_ack':
            assert p.load(c, W)['inputs']['S'] == before
        else:
            assert p.load(c, W)['inputs']['S']['token'] != before['token']
    assert current_refresh.recover(engine, vendor='tencent', account_id=ACCOUNT,
        settings=SimpleNamespace(tencent_billing=SETTINGS))['completed'] == 0


def test_same_input_noop_and_cross_month_old_new_union(prepared):
    engine, _, (_, _, old, pointer, digest) = prepared
    run(engine)
    with engine.connect() as c:
        states = {day: deepcopy(p.load(c, p.window('tencent', ACCOUNT, day))) for day in (DAY, BILL)}
    # The scheduled retry has nothing due; explicit authoritative same input exercises comparison.
    result = source.run_sync_tencent_billing_summary(engine, settings=SETTINGS, bill_day_start=BILL, bill_day_end=BILL,
        fetch_page=lambda **kw: TencentBillPage(tuple(incoming()[kw['offset']:kw['offset']+2]), 2, None), sleep=lambda _: None)
    assert result.rows_written == 0 and result.touched_usage_dates == ()
    with engine.connect() as c:
        assert all(p.load(c, p.window('tencent', ACCOUNT, d)) == s for d, s in states.items())
    changed = incoming()
    changed[0]['FeeBeginTime'] = '2026-11-30 01:00:00'
    changed[0]['FeeEndTime'] = '2026-11-30 02:00:00'
    result = source.run_sync_tencent_billing_summary(engine, settings=SETTINGS, bill_day_start=BILL, bill_day_end=BILL,
        fetch_page=lambda **kw: TencentBillPage(tuple(changed[kw['offset']:kw['offset']+2]), 2, None), sleep=lambda _: None)
    assert result.touched_usage_dates == (date(2026, 11, 30), DAY)
    assert_preserved(engine, old, pointer, digest)
    with engine.connect() as c:
        assert p.load(c, p.window('tencent', ACCOUNT, BILL)) == states[BILL]


def test_authoritative_empty_deletes_only_target_and_recomputes_old_usage(prepared):
    engine, _, (_, _, old, pointer, digest) = prepared
    run(engine)
    result = source.run_sync_tencent_billing_summary(engine, settings=SETTINGS, bill_day_start=BILL, bill_day_end=BILL,
        fetch_page=lambda **_: TencentBillPage((), 0, None), sleep=lambda _: None)
    assert result.touched_usage_dates == (DAY, BILL) and raw(engine) == old
    assert_preserved(engine, old, pointer, digest)


@pytest.mark.parametrize('fault', ['empty', 'total', 'duplicate'])
def test_source_validation_before_admission(prepared, fault):
    engine, _, (_, _, old, _, _) = prepared
    values = [] if fault == 'empty' else [incoming()[0], incoming()[0]] if fault == 'duplicate' else incoming()
    with pytest.raises((ValueError, p.CurrentConflict)):
        if fault == 'total':
            source.run_sync_tencent_billing_summary(engine, settings=SETTINGS, now=NOW,
                fetch_page=lambda **_: TencentBillPage((incoming()[0],), 2, None), sleep=lambda _: None)
        else:
            run(engine, values)
    assert raw(engine) == old


def recover_in_new_process(engine, *, in_process=False):
    """The child has no parent spool, monkeypatches, payload or Python state."""
    if in_process:
        result = current_refresh.recover(engine, vendor='tencent', account_id=ACCOUNT,
            settings=SimpleNamespace(tencent_billing=SETTINGS))
        return result, []
    import os
    import subprocess
    import sys
    from pathlib import Path
    code = '''
import io,json,sys
from contextlib import redirect_stdout
from sqlalchemy.engine import make_url
from test_tencent_loaded_partitions import ACCOUNT,SETTINGS,incoming
from cost_insight.common.config import load_settings
from cost_insight.jobs import cli
from cost_insight.jobs import sync_tencent_billing_summary as source
from cost_insight.sources.tencent_billing import TencentBillPage
url=make_url(sys.argv[1])
assert url.host=='127.0.0.1' and url.username=='root' and url.password is None
seen=[]
def fetch(**request):
    seen.append([str(request['bill_day']),request['offset']])
    values=incoming()
    return TencentBillPage(tuple(values[request['offset']:request['offset']+SETTINGS.page_size]),len(values),None)
source.fetch_tencent_bill_detail_page=fetch
cli.get_settings=lambda **_: load_settings({'COST_INSIGHT_DB_URL':sys.argv[1],'COST_INSIGHT_TENCENT_PAGE_SIZE':'2','COST_INSIGHT_TIDB_SSL_MODE':'disabled'})
output=io.StringIO()
with redirect_stdout(output):
    status=cli.main(['recover-current-costs','--vendor','tencent','--account-id',ACCOUNT,'--limit','100'])
assert status==0,output.getvalue()
print(json.dumps({'result':json.loads(output.getvalue()),'fetched':seen}))
'''
    root = Path(__file__).resolve().parents[1]
    process = subprocess.run([sys.executable, '-B', '-c', code, str(engine.url)],
        env={**os.environ, 'PYTHONPATH': str(root/'src')+os.pathsep+str(root/'tests'),
             'PYTHONDONTWRITEBYTECODE': '1'}, capture_output=True, text=True, timeout=120, check=False)
    assert process.returncode == 0, process.stderr
    output = json.loads(process.stdout.strip().splitlines()[-1])
    return output['result'], output['fetched']


@pytest.mark.parametrize('page_size', [1, 8])
def test_raw_read_amplification_is_not_per_page_and_writes_are_partition_bounded(prepared, monkeypatch, page_size):
    engine, _, (_, _, old, pointer, digest) = prepared
    monkeypatch.setattr(__import__(__name__), 'SETTINGS', TencentBillingSettings(account_id=ACCOUNT,
        page_size=page_size, earliest_bill_day=DAY, import_lag_days=1))
    values = [item(BILL, 200+n, usage=DAY if n%2 else BILL) for n in range(21)]
    reads, writes = [], []
    def observe(c, cursor, statement, parameters, context, many):
        clean = ' '.join(statement.replace('`', '').upper().split())
        if clean.startswith('SELECT * FROM '+loaded.TABLE.upper()):
            reads.append(clean)
            assert 'VENDOR=' in clean and 'ACCOUNT_ID=' in clean and 'USAGE_DATE=' in clean
        if clean.startswith(('INSERT INTO '+loaded.TABLE.upper(), 'DELETE FROM '+loaded.TABLE.upper(), 'UPDATE '+loaded.TABLE.upper())):
            writes.append(clean)
            assert not clean.startswith('UPDATE')
            if clean.startswith('DELETE'):
                assert 'EXPORT_PARTITION_DATE=' in clean and 'USAGE_DATE IN (' in clean
            for row in context.compiled_parameters:
                assert str(row.get('export_partition_date', row.get('bill_day'))) == str(BILL)
    event.listen(engine, 'before_cursor_execute', observe)
    try:
        result, requests = run(engine, values)
    finally:
        event.remove(engine, 'before_cursor_execute', observe)
    assert len(reads) == 4  # 2 W x (one lock-consistent comparison, final full verification)
    assert len(requests) == len(values)//page_size+1
    assert result.rows_written == len(values) and writes
    assert_preserved(engine, old, pointer, digest)


@pytest.mark.parametrize('fault', ['payload', 'base', 'missing_scope', 'narrow_scope'])
def test_recovery_strong_digest_and_complete_manifest_are_not_optional(prepared, monkeypatch, fault):
    engine, _, _ = prepared
    def fail(c, cursor, statement, *args):
        if ' '.join(statement.replace('`', '').upper().split()).startswith('INSERT INTO '+loaded.TABLE.upper()):
            raise RuntimeError('synthetic source interruption')
    event.listen(engine, 'before_cursor_execute', fail)
    try:
        with pytest.raises(p.UnknownCommit):
            run(engine)
    finally:
        event.remove(engine, 'before_cursor_execute', fail)
    with engine.begin() as c:
        before = deepcopy(p.load(c, W))
        scope = before['inputs']['S']['scope']
        if fault == 'base':
            c.execute(text("UPDATE "+loaded.TABLE+" SET net_cost=net_cost+1 WHERE export_partition_date=:day"), {'day': DAY})
        elif fault in ('missing_scope', 'narrow_scope'):
            job = state_store.get_job_state(c, NAME)
            changed = deepcopy(job.watermark)
            if fault == 'missing_scope':
                changed.pop(loaded.SCOPE_KEY)
            else:
                changed[loaded.SCOPE_KEY]['usage_manifest'] = [str(BILL)]
            # Negative control: emulate an external legacy checkpoint overwrite.
            c.execute(text('UPDATE cost_job_state SET watermark_json=:payload WHERE job_name=:name'),
                {'payload': p.canonical(changed), 'name': NAME})
    values = incoming()
    if fault == 'payload':
        values[0]['Tags'].append({'TagKey': 'new-tag', 'TagValue': 'revised during recovery'})
    monkeypatch.setattr(source, 'fetch_tencent_bill_detail_page', lambda **kw:
        TencentBillPage(tuple(values[kw['offset']:kw['offset']+2]), 2, None))
    snapshot = raw(engine)
    with pytest.raises(p.CurrentConflict):
        source.resume_current_bill_day(engine, settings=SETTINGS, scope=scope)
    assert raw(engine) == snapshot
    with engine.connect() as c:
        assert p.load(c, W) == before
        for day in (DAY, BILL):
            assert p.queue(c, p.window('tencent', ACCOUNT, day)) is None
    with pytest.raises(p.CurrentConflict, match='completed summary'):
        p.begin_input(engine, [W], 'A', scope={'start': str(DAY), 'end': str(DAY)}, owner='blocked-A')


def test_canonical_digest_preserves_nulls_and_json_semantics():
    fields = ['export_partition_date', 'source_row_hash', 'list_cost', 'credit_amount', 'vendor_tags_json']
    row = {'export_partition_date': DAY, 'source_row_hash': 'a'*64, 'list_cost': Decimal(1),
        'credit_amount': None, 'vendor_tags_json': '{"b":2,"a":1}'}
    equivalent = {**row, 'list_cost': '1.000000000', 'export_partition_date': str(DAY), 'vendor_tags_json': {'a': 1, 'b': 2}}
    assert loaded.snapshot([row], fields) == loaded.snapshot([equivalent], fields)
    assert loaded.snapshot([row], fields) != loaded.snapshot([{**row, 'credit_amount': Decimal(0)}], fields)
    with pytest.raises(p.CurrentConflict, match='duplicate'):
        loaded.snapshot([row, {**row, 'usage_date': BILL}], fields)


@pytest.mark.parametrize('change', ['none', 'approved_focus', 'unapproved_other'])
def test_scheduled_d5_preserves_unchanged_unapproved_protected_windows(prepared, change):
    engine, path, (evidence, _, _, _, _) = prepared
    old_days = [DAY+timedelta(days=n) for n in (18, 19)]
    fixtures, protected = {}, {}
    with engine.begin() as c:
        columns = {r['name'] for r in inspect(c).get_columns(loaded.TABLE)}
        for index, day in enumerate(old_days):
            extra = item(day, 300+index, usage=day)
            fixtures[day] = [item(day, (day-DAY).days+1), extra]
            for row in normalized(day, [extra]):
                keys = sorted(columns & row.keys())
                c.execute(text('INSERT INTO '+loaded.TABLE+' ('+','.join(keys)+') VALUES ('+','.join(':'+k for k in keys)+')'), bind_decimal_rows([row]))
            w = p.window('tencent', ACCOUNT, day)
            state = p.lock(c, w, create_mode='snapshot_only')
            # This negative-space control must never reach admission at all:
            # unchanged protected windows preserve even their exact old metadata.
            state['writer'] = {'epoch': 1, 'phase': 'protected', 'last_seq': 1}
            p.save(c, state)
            protected[day] = deepcopy(state)
        job = state_store.get_job_state(c, NAME)
        mark = dict(job.watermark)
        mark['pending_verification'] = {str(day): source._partition_evidence(c, account_id=ACCOUNT,
            bill_day=day, outer_row_count=2, expected_total=2, completed_at=NOW) for day in old_days}
        state_store.checkpoint_job_watermark(c, NAME, mark)
        history = {day: part['history'] for day, part in evidence['windows'][str(DAY)]['partitions'].items()}
        for day in old_days:
            history[str(day)]['complete_partition_row_count'] = 2
        evidence['windows'][str(DAY)] = loaded.freeze_loaded_window(c, W, history)
    path.write_text(json.dumps(evidence))
    original = raw(engine)
    if change == 'approved_focus':
        fixtures[old_days[0]][0]['Tags'].append({'TagKey': 'revised', 'TagValue': 'focus-only'})
    elif change == 'unapproved_other':
        fixtures[old_days[0]][1]['Tags'].append({'TagKey': 'revised', 'TagValue': 'unapproved-protected'})
    fixtures[BILL] = incoming()
    requests = []
    def fetch(**request):
        requests.append((request['bill_day'], request['offset'], request['limit']))
        if change == 'none' and request['bill_day'] == old_days[0] and path.exists():
            path.unlink()  # Admission is complete; unchanged D+5 W needs no file.
        values = fixtures[request['bill_day']]
        return TencentBillPage(tuple(values[request['offset']:request['offset']+request['limit']]), len(values), None)
    def execute():
        return source.run_sync_tencent_billing_summary(engine,
            settings=TencentBillingSettings(account_id=ACCOUNT, page_size=2, earliest_bill_day=DAY, import_lag_days=4),
            now=datetime(2026, 12, 25, tzinfo=UTC), queue_attribution=True,
            fetch_page=fetch, fetch_month_summary=lambda **_: pytest.fail('month'), sleep=lambda _: None)
    if change == 'unapproved_other':
        with pytest.raises(p.CurrentConflict):
            execute()
    else:
        result = execute()
        assert result.bill_days_verified == tuple(old_days)
        assert result.touched_usage_dates == (DAY, BILL)
        with engine.connect() as c:
            watermark = state_store.get_job_state(c, NAME).watermark
            assert watermark['last_completed_bill_day'] == str(BILL)
            assert watermark['last_verified_bill_day'] == str(old_days[-1])
            assert not watermark.get('inflight_bill_day')
        for day in old_days:
            assert (day, 0, 1) in requests and (day, 0, 2) in requests and (day, 2, 2) in requests
    with engine.connect() as c:
        for day, state in protected.items():
            assert p.load(c, state['W']) == state
            assert p.queue(c, state['W']) is None
        for day in (DAY, BILL):
            w = p.window('tencent', ACCOUNT, day)
            assert p.load(c, w)['queue_gen'] == p.queue(c, w)
            assert state_store.get_job_state(c, p.queue_name(w)).last_status == 'pending'
    if change in ('none', 'unapproved_other'):
        assert [r for r in raw(engine) if str(r['export_partition_date']) != str(BILL)] == original
