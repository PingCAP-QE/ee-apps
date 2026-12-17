"""SQLite protocol and CLI regression checks; not real TiDB runtime evidence."""
import json
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text

from cost_insight.jobs import resource_current as current


@pytest.fixture
def engine(tmp_path):
    engine = create_engine('sqlite:///'+str(tmp_path/'current.db'))
    with engine.begin() as c:
        c.exec_driver_sql('CREATE TABLE cost_job_state(job_name TEXT PRIMARY KEY,watermark_json TEXT NOT NULL,last_status TEXT,last_started_at TEXT,last_succeeded_at TEXT,last_error TEXT,updated_at TEXT)')
        c.exec_driver_sql('''CREATE TABLE cost_resource_serving_current_daily(
            id INTEGER PRIMARY KEY,vendor TEXT,account_id TEXT,usage_date TEXT,
            row_identity TEXT,owner_key TEXT,resource_key TEXT,target_branch TEXT,currency TEXT,
            list_cost NUMERIC,detail_list_cost NUMERIC,fallback_list_cost NUMERIC,
            UNIQUE(vendor,account_id,usage_date,row_identity))''')
        c.exec_driver_sql('''CREATE TABLE cost_resource_serving_current_publication(
            vendor TEXT,account_id TEXT,usage_date TEXT,
            refresh_epoch INTEGER,source_revision INTEGER,output_row_count INTEGER,output_digest TEXT,
            currency TEXT,source_row_count INTEGER,total_list_cost NUMERIC,
            UNIQUE(vendor,account_id,usage_date))''')
    yield engine
    engine.dispose()


W = current.window('aws','synthetic-a',date(2026,12,1))


def ready(engine, w=W):
    for kind in ('S','D','A'):
        attempt=current.begin_input(engine,[w],kind,scope={'whole':w},owner='test')
        current.finish_input(engine,attempt,eof=True,proof={'currency':'USD'})
    with engine.connect() as c:
        return current.load(c,w)['source_revision']


def row(name,amount,branch=None):
    return {**W,'materialization_version':'unused','owner_key':'owner','resource_key':name,
            'target_branch':branch,'currency':'USD','list_cost':Decimal(amount),
            'detail_list_cost':Decimal(amount),'fallback_list_cost':Decimal(0),
            'calculated_at':datetime.fromisoformat('2026-12-01T00:00:00')}


def publish(engine,r,rows):
    return current.materialize(engine,w=W,source_rows=[{'source_rows':len(rows),'currency':'USD',
                               'list_cost':sum((r['list_cost'] for r in rows),Decimal())}] if rows else [],
                               serving_rows=rows,captured_revision=r,currency='USD',batch_size=1)


def test_replace_and_repeat_exact_set_not_total(engine):
    revision=ready(engine)
    publish(engine,revision,[row('A',10),row('B',20)])
    publish(engine,revision,[row('B',25),row('C',5)])
    publish(engine,revision,[row('B',25),row('C',5)])
    with engine.connect() as c:
        assert c.execute(text('SELECT resource_key,list_cost FROM cost_resource_serving_current_daily ORDER BY resource_key')).all()==[('B',25),('C',5)]
        assert c.execute(text('SELECT COUNT(*) FROM cost_resource_serving_current_publication')).scalar()==1


def test_current_projection_omits_unused_legacy_fields(engine):
    legacy_row = {**row('B', 30), 'resource_identity_kind': 'resource_detail',
                  'metadata_variant_count': 2, 'source_row_count': 99}
    certificate = publish(engine, ready(engine), [legacy_row])
    with engine.connect() as connection:
        actual = connection.execute(text(f'SELECT * FROM {current.DAILY}')).mappings().one()
        assert {'basis_key', 'materialization_version', 'resource_identity_kind',
                'metadata_variant_count', 'source_row_count', 'calculated_at'}.isdisjoint(actual)
        assert actual['resource_key'] == 'B' and actual['list_cost'] == 30
        assert certificate['source_row_count'] == 1
        current.verify_certificate(connection, W)


def test_overlong_resource_id_is_rejected_before_replacing_current_rows(engine):
    revision = ready(engine)
    publish(engine, revision, [row('B', 30)])
    with pytest.raises(ValueError, match='resource_id'):
        publish(engine, revision, [{**row('C', 30), 'resource_id': 'x' * 1025}])
    with engine.connect() as connection:
        assert connection.execute(text(f'SELECT resource_key,list_cost FROM {current.DAILY}')).all() == [('B', 30)]
        current.verify_certificate(connection, W)


def test_zero_and_missing_eof(engine):
    attempt=current.begin_input(engine,[W],'S',scope={'whole':W},owner='a')
    with pytest.raises(current.CurrentConflict,match='EOF'):
        current.finish_input(engine,attempt,eof=False,proof={'currency':'USD'})
    with pytest.raises(current.CurrentConflict,match='incomplete'):
        publish(engine,1,[])
    current.finish_input(engine,attempt,eof=True,proof={'currency':'USD'})
    for kind in ('D','A'):
        task=current.begin_input(engine,[W],kind,scope={'whole':W},owner='a')
        current.finish_input(engine,task,eof=True,proof={'currency':'USD'})
    with engine.connect() as c:
        revision=current.load(c,W)['source_revision']
    cert=publish(engine,revision,[])
    assert cert['output_row_count']==0 and cert['total_list_cost']==0


@pytest.mark.parametrize('empty', [False, True])
def test_completion_record_omits_unused_metadata(engine, empty):
    rows = [] if empty else [row('B', 30)]
    proof = publish(engine, ready(engine), rows)
    with engine.connect() as connection:
        certificate = current.verify_certificate(connection, W)
        columns = {field[1] for field in connection.execute(text(f'PRAGMA table_info({current.PUBLICATION})'))}
        assert {'basis_key', 'active_materialization_version', 'detail_list_cost', 'published_at'}.isdisjoint(columns)
        assert set(proof) == columns
        assert certificate['output_row_count'] == len(rows)
        assert certificate['source_row_count'] == len(rows)
        assert certificate['total_list_cost'] == (0 if empty else 30)
        assert certificate['currency'] == 'USD'


@pytest.mark.parametrize('kind', ['S', 'A'])
def test_only_detail_can_use_not_applicable_completion(engine, kind):
    revision=ready(engine)
    publish(engine,revision,[row('B',30)])
    with engine.begin() as c:
        state=current.lock(c,W)
        state['inputs'][kind]['status']='not_applicable'
        current.save(c,state)
    with engine.connect() as c:
        assert not current.complete(c,current.load(c,W))
        with pytest.raises(current.CurrentConflict):
            current.verify_certificate(c,W)
    with pytest.raises(current.CurrentConflict,match='incomplete'):
        publish(engine,revision,[row('C',30)])
    with engine.connect() as c:
        assert c.execute(text(f'SELECT resource_key,list_cost FROM {current.DAILY}')).all()==[('B',30)]


def test_input_scope_recovery_and_stale_token(engine):
    old=current.begin_input(engine,[W],'S',scope={'whole':W},owner='a')
    current.fail_input(engine,old)
    with pytest.raises(current.CurrentConflict):
        current.begin_input(engine,[W],'S',scope={'narrow':W},owner='b',recover=True)
    new=current.begin_input(engine,[W],'S',scope={'whole':W},owner='b',recover=True)
    with pytest.raises(current.CurrentConflict):
        current.finish_input(engine,old,eof=True,proof={'currency':'USD'})
    current.fail_input(engine,old)
    current.finish_input(engine,new,eof=True,proof={'currency':'USD'})


def test_null_empty_identity_and_input_revision(engine):
    revision=ready(engine)
    publish(engine,revision,[row('B',25),row('B',5,'')])
    with engine.connect() as c:
        assert c.execute(text('SELECT COUNT(DISTINCT row_identity) FROM cost_resource_serving_current_daily')).scalar()==2
    task=current.begin_input(engine,[W],'D',scope={'whole':W},owner='d')
    with pytest.raises(current.CurrentConflict):
        publish(engine,revision,[row('C',30)])
    current.fail_input(engine,task,unknown=True)


def test_window_modes_and_generic_state_protection(engine):
    from cost_insight.jobs import state_store
    with engine.begin() as c:
        state=current.lock(c,W,create_mode='snapshot_only')
        assert state['mode']=='snapshot_only'
        with pytest.raises(ValueError):
            state_store.mark_job_succeeded(c,current.job_name(W),{})
    with pytest.raises(current.CurrentConflict,match='Protected'):
        current.begin_input(engine,[W],'S',scope={'whole':W},owner='s')


def certificate_request(engine,proof):
    with engine.connect() as c:
        state=current.load(c,W)
    return {'W': W,'q': state['queue_gen'],'s': state['inputs']['S']['generation'],
        'run': state['writer']['run'],'epoch': proof['refresh_epoch'],
        'r': proof['source_revision'],'output_digest': proof['output_digest']}


def test_ack_receipt_post_ack_D_A_and_new_queue(engine,monkeypatch):
    from cost_insight.jobs.daily_attribution import enqueue_days
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    ready(engine)
    def enqueue():
        with engine.begin() as c: enqueue_days(c,'aws','synthetic-a',[date(2026,12,1)])
    def attribution():
        task=current.begin_input(engine,[W],'A',scope={'whole':W},owner='a')
        current.finish_input(engine,task,eof=True,proof={'currency':'USD'})
    def refresh():
        with engine.connect() as c: revision=current.load(c,W)['source_revision']
        return publish(engine,revision,[row('B',25),row('C',5)])
    enqueue()
    attribution()
    first=certificate_request(engine,refresh())
    current.acknowledge(engine,W,first)
    for kind in ('D','A'):
        task=current.begin_input(engine,[W],kind,scope={'whole':W},owner=kind)
        with pytest.raises(current.CurrentConflict): current.acknowledge(engine,W,{**first,'output_digest':'wrong'})
        current.finish_input(engine,task,eof=True,proof={'currency':'USD'})
        refresh()
        current.acknowledge(engine,W,first)  # historical proof, not current success
        with engine.connect() as c:
            assert current.queue(c,W) is None
            assert current.load(c,W)['ack_receipt']==first
            current.verify_certificate(c,W)
    enqueue()
    with engine.connect() as c: q2=current.queue(c,W)
    current.acknowledge(engine,W,first)
    with engine.connect() as c: assert current.queue(c,W)==q2
    attribution()
    second=certificate_request(engine,refresh())
    with pytest.raises(current.CurrentConflict): current.acknowledge(engine,W,{**second,'r':-1})
    current.acknowledge(engine,W,second)
    with engine.begin() as c:
        state=current.lock(c,W)
        state['ack_receipt']=None
        current.save(c,state)
    with pytest.raises(current.CurrentConflict): current.acknowledge(engine,W,second)


@pytest.mark.parametrize('field', ['refresh_epoch', 'source_revision'])
def test_ack_rejects_stale_completion_identity_without_row_versions(engine, monkeypatch, field):
    from cost_insight.jobs.daily_attribution import enqueue_days

    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    ready(engine)
    with engine.begin() as connection:
        enqueue_days(connection, 'aws', 'synthetic-a', [date(2026, 12, 1)])
    attempt = current.begin_input(engine, [W], 'A', scope={'whole': W}, owner='a')
    current.finish_input(engine, attempt, eof=True, proof={'currency': 'USD'})
    with engine.connect() as connection:
        revision = current.load(connection, W)['source_revision']
        generation = current.queue(connection, W)
    proof = publish(engine, revision, [row('B', 30)])
    request = certificate_request(engine, proof)
    stale = proof[field] - 1
    request['epoch' if field == 'refresh_epoch' else 'r'] = stale
    with engine.begin() as connection:
        connection.execute(text(f'UPDATE {current.PUBLICATION} SET {field}=:stale'), {'stale': stale})
    with engine.connect() as connection, pytest.raises(current.CurrentConflict):
        current.verify_certificate(connection, W)
    with pytest.raises(current.CurrentConflict):
        current.acknowledge(engine, W, request)
    with engine.connect() as connection:
        assert current.queue(connection, W) == generation
        assert current.load(connection, W)['ack_receipt'] is None


def test_drain_days_confirms_versionless_output_using_task_identity(engine, monkeypatch):
    from cost_insight.jobs.daily_attribution import drain_days, enqueue_days

    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    ready(engine)
    with engine.begin() as connection:
        enqueue_days(connection, 'aws', 'synthetic-a', [date(2026, 12, 1)])

    def refresh(_day):
        attempt = current.begin_input(engine, [W], 'A', scope={'whole': W}, owner='a')
        current.finish_input(engine, attempt, eof=True, proof={'currency': 'USD'})
        with engine.connect() as connection:
            revision = current.load(connection, W)['source_revision']
        return publish(engine, revision, [row('B', 25), row('C', 5)])

    assert drain_days(engine, 'aws', 'synthetic-a', refresh) == []
    with engine.connect() as connection:
        state = current.load(connection, W)
        assert current.queue(connection, W) is None
        assert state['ack_receipt']['run'] == state['writer']['run']
        assert state['ack_receipt']['epoch'] == state['writer']['epoch']
        current.verify_certificate(connection, W)


class LostCommit:
    def __init__(self,engine):
        self.engine=engine
        self.lost=False
    def connect(self): return self.engine.connect()
    def begin(self):
        from contextlib import contextmanager
        @contextmanager
        def transaction():
            with self.engine.begin() as c: yield c
            if not self.lost:
                self.lost=True
                raise OSError('simulated lost COMMIT acknowledgement (unit only)')
        return transaction()


def test_ack_unknown_commit_positive_exact_receipt(engine,monkeypatch):
    from cost_insight.jobs.daily_attribution import enqueue_days
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    ready(engine)
    with engine.begin() as c: enqueue_days(c,'aws','synthetic-a',[date(2026,12,1)])
    task=current.begin_input(engine,[W],'A',scope={'whole':W},owner='a')
    current.finish_input(engine,task,eof=True,proof={'currency':'USD'})
    with engine.connect() as c: revision=current.load(c,W)['source_revision']
    request=certificate_request(engine,publish(engine,revision,[row('B',30)]))
    fault=LostCommit(engine)
    current.acknowledge(fault,W,request)
    assert fault.lost


def test_input_validation_and_explicit_recovery(engine):
    task=current.begin_input(engine,[W],'S',scope={'whole':W},owner='s')
    with pytest.raises(ValueError): current.begin_input(engine,[],'S',scope={'s':1},owner='s')
    with pytest.raises(ValueError): current.begin_input(engine,[W,W],'S',scope={'s':1},owner='s')
    with pytest.raises(ValueError): current.begin_input(engine,[W],'bad',scope={'s':1},owner='s')
    with pytest.raises(current.CurrentConflict): current.begin_input(engine,[W],'A',scope={'s':1},owner='s')
    current.recover_input(engine,W,'S',task['tokens'][current.canonical(W)])
    with pytest.raises(current.CurrentConflict): current.recover_input(engine,W,'S','wrong')


def test_writer_batch_phase_and_positive_unknown_commit(engine):
    revision=ready(engine)
    request={'run':'owned','epoch':1,'r':revision}
    with engine.begin() as c:
        state=current.lock(c,W)
        state['writer']={**request,'phase':'inserting','last_seq':0,'last_digest':None}
        current.save(c,state)
    fault=LostCommit(engine)
    current.writer_batch(fault,W,request,'inserting',1,['fixed'],lambda c:None)
    assert fault.lost
    with engine.begin() as c:
        state=current.lock(c,W)
        state['writer']['phase']='validating'
        current.save(c,state)
    current.writer_batch(engine,W,request,'inserting',1,['fixed'],lambda c:pytest.fail('must not replay'))
    with pytest.raises(current.CurrentConflict):
        current.writer_batch(engine,W,request,'inserting',2,['late'],lambda c:None)
    with pytest.raises(current.CurrentConflict): current.recover_writer(engine,W,'wrong')
    current.recover_writer(engine,W,'owned',request['epoch'])
    with engine.connect() as c: assert current.load(c,W)['writer']['epoch']==2
    with engine.begin() as c, pytest.raises(current.CurrentConflict):
        current.writer_guard(c,W,request,'inserting')


def test_stale_failure_cannot_mark_same_run_successor_epoch_unknown(engine, monkeypatch):
    import threading

    revision = ready(engine)
    publish(engine, revision, [row('seed', 30)])
    paused = {name: threading.Event() for name in ('old', 'new')}
    release = {name: threading.Event() for name in ('old', 'new')}
    errors, epochs = {}, {}
    real_batch = current.writer_batch

    def intercept(*args, **kwargs):
        actor = threading.current_thread().name
        if actor in paused and not paused[actor].is_set():
            epochs[actor] = args[2]['epoch']
            paused[actor].set()
            assert release[actor].wait(10), actor + ' writer barrier timeout'
        return real_batch(*args, **kwargs)

    monkeypatch.setattr(current, 'writer_batch', intercept)

    def run(actor):
        try:
            current.materialize(engine, w=W, source_rows=[{'source_rows': 1, 'currency': 'USD', 'list_cost': 30}],
                serving_rows=[row(actor, 30)], captured_revision=revision, currency='USD', run_id='same-supported-run')
        except Exception as exc:  # noqa: BLE001 -- relay thread failures to assertions in the caller
            errors[actor] = exc

    old = threading.Thread(target=run, args=('old',), name='old')
    new = threading.Thread(target=run, args=('new',), name='new')
    old.start()
    try:
        assert paused['old'].wait(10), 'old writer did not claim its epoch'
        current.recover_writer(engine, W, 'same-supported-run', epochs['old'])
        new.start()
        assert paused['new'].wait(10), 'new writer did not claim its epoch'
        with engine.connect() as connection:
            before = current.load(connection, W)['writer']
        with pytest.raises(current.CurrentConflict, match='exact unresolved writer epoch'):
            current.recover_writer(engine, W, 'same-supported-run', epochs['old'])
        release['old'].set()
        old.join(10)
        assert not old.is_alive()
        assert isinstance(errors.get('old'), current.CurrentConflict), errors
        assert epochs['new'] > epochs['old']
        with engine.connect() as connection:
            assert current.load(connection, W)['writer'] == before
            assert before['phase'] == 'deleting' and before['epoch'] == epochs['new']
    finally:
        for barrier in release.values():
            barrier.set()
        old.join(15)
        if new.ident is not None:
            new.join(15)
    assert not old.is_alive() and not new.is_alive()
    assert 'new' not in errors, errors
    with engine.connect() as connection:
        assert connection.execute(text(f'SELECT resource_key,list_cost FROM {current.DAILY}')).all() == [('new', 30)]
        certificate = current.verify_certificate(connection, W)
        assert certificate['refresh_epoch'] == epochs['new']


def test_certificate_detects_actual_set_and_control_changes(engine):
    revision=ready(engine)
    publish(engine,revision,[row('B',30)])
    with engine.connect() as c: current.verify_certificate(c,W)
    with engine.begin() as c:
        c.execute(text('UPDATE cost_resource_serving_current_daily SET list_cost=29'))
    with engine.connect() as c, pytest.raises(current.CurrentConflict):
        current.verify_certificate(c,W)
    with pytest.raises(ValueError): current.materialize(engine,w=W,source_rows=[],serving_rows=[],captured_revision=revision,currency='USD',batch_size=0)
    with pytest.raises(current.CurrentConflict): publish(engine,revision,[row('B',30),row('B',30)])


@pytest.mark.parametrize('action', [
    'manifest-old', 'manifest-new', 'copy-active', 'seal', 'reverse', 'authorize-source-recovery',
])
def test_recovery_cli_rejects_migration_actions(action):
    from cost_insight.jobs import cli

    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args(['resource-current', '--action', action, '--windows', 'unused.json'])
    assert error.value.code == 2


@pytest.mark.parametrize('option', ['--proof', '--batch-size'])
def test_recovery_cli_rejects_migration_options(option):
    from cost_insight.jobs import cli

    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args([
            'resource-current', '--action', 'recover-writer', '--windows', 'unused.json', option, '1',
        ])
    assert error.value.code == 2


def recovery_cli(engine, monkeypatch, tmp_path, w, kind, target, epoch=None):
    from cost_insight.common.config import load_settings
    from cost_insight.jobs import cli

    file = tmp_path / 'windows.json'
    file.write_text(json.dumps([w]))
    monkeypatch.setattr(cli, 'get_settings', lambda **_: load_settings({'COST_INSIGHT_DB_URL': 'sqlite+pysqlite:///:memory:'}))
    monkeypatch.setattr(cli, 'build_engine', lambda _: engine)
    # Retain the fixture for readback across CLI calls; monkeypatch restores disposal at teardown.
    monkeypatch.setattr(engine, 'dispose', lambda: None)
    args = ['resource-current', '--windows', str(file), '--action']
    if kind == 'writer':
        args += ['recover-writer', '--expected-run', target]
        if epoch is not None:
            args += ['--expected-epoch', str(epoch)]
    else:
        args += ['recover-input', '--input-kind', kind, '--expected-token', target]
    return cli.main(args)


@pytest.mark.parametrize('kind', ['writer', 'S'])
def test_recovery_cli_keeps_normal_refresh_recovery(engine, tmp_path, monkeypatch, capsys, kind):
    if kind == 'writer':
        certificate = publish(engine, ready(engine), [row('B', 30)])
        target = certificate_request(engine, certificate)['run']
    else:
        attempt = current.begin_input(engine, [W], 'S', scope={'whole': W}, owner='test')
        target = attempt['tokens'][current.canonical(W)]
    assert recovery_cli(engine, monkeypatch, tmp_path, W, kind, target) == 0
    assert json.loads(capsys.readouterr().out) == [None]
    with engine.connect() as connection:
        state = current.load(connection, W)
        if kind == 'writer':
            assert state['writer']['phase'] == 'succeeded'
            assert state['writer']['epoch'] == certificate['refresh_epoch']
            current.verify_certificate(connection, W)
        else:
            assert state['inputs']['S']['status'] == 'failed'


def test_recovery_cli_requires_exact_unresolved_epoch_and_allows_real_retry(engine, tmp_path, monkeypatch):
    revision = ready(engine)
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE TRIGGER fail_writer BEFORE INSERT ON {current.DAILY} BEGIN SELECT RAISE(ABORT,'interrupted writer'); END")
    with pytest.raises(current.UnknownCommit):
        publish(engine, revision, [row('B', 30)])
    with engine.connect() as c:
        before = current.load(c, W)['writer']
        assert before['phase'] == 'unknown'
    for epoch in (None, before['epoch'] + 1):
        with pytest.raises(current.CurrentConflict, match='exact unresolved writer epoch'):
            recovery_cli(engine, monkeypatch, tmp_path, W, 'writer', before['run'], epoch)
        with engine.connect() as c:
            assert current.load(c, W)['writer'] == before
    assert recovery_cli(engine, monkeypatch, tmp_path, W, 'writer', before['run'], before['epoch']) == 0
    with engine.begin() as c:
        state = current.load(c, W)
        assert state['writer'] == {'epoch': before['epoch'] + 1, 'phase': 'idle'}
        c.exec_driver_sql('DROP TRIGGER fail_writer')
    publish(engine, revision, [row('B', 30)])
    with engine.connect() as c:
        assert current.verify_certificate(c, W)['total_list_cost'] == 30


def test_mode_and_validation(monkeypatch):
    monkeypatch.delenv('COST_RESOURCE_SERVING_MODE',raising=False)
    assert not current.enabled()
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    assert current.enabled()
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','bad')
    with pytest.raises(ValueError): current.enabled()
    with pytest.raises(ValueError): current.window('AWS','a','2026-12-01')
    assert current.digest({'x':Decimal('0.000000001')}) != current.digest({'x':None})
    assert json.loads(current.canonical({'x':date(2026,12,1)}))=={'x':'2026-12-01'}
