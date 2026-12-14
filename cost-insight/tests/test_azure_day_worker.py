"""One-pass Azure day processing through real planning/claims/persistence and a source seam."""
import io
import json
from datetime import timedelta
from urllib.error import HTTPError

import pytest

from cost_insight.jobs import cli
from cost_insight.jobs.azure_utilization_day import AzureDayIncomplete, process_day
from cost_insight.utilization import azure, policy, store
from test_azure_machine_jobs import DAY, NOW, A, B, configure, native_reader, plan

pytest_plugins = ['test_azure_machine_jobs']
VALUES={'cpu_avg_percent':2.,'cpu_peak_percent':6.,'memory_avg_percent':12.,'memory_peak_percent':14.}
EMPTY={key:None for key in VALUES}


class Reader:
    def __init__(self,values=None,error=None):self.values=values or {};self.error=error;self.calls=[]
    def daily(self,day,region,kind,ids):
        self.calls.append((day,region,kind,ids))
        if self.error:raise self.error
        return {i:self.values.get(i,dict(VALUES)) for i in ids}


def seed(setup,*ids):
    engine,clock,profile,_path=setup
    profile={**profile,'credential':'workload_identity'}
    store.configure_azure(engine,profile,start_date=DAY,enabled=True,now=NOW)
    plan(engine,*ids,now=NOW)
    return engine,clock


def test_compatible_native_group_needs_only_one_claim_and_one_settlement_commit(setup):
    from sqlalchemy import event
    engine, _ = seed(setup, A, B, A + '3')
    commits = []
    def on_commit(connection):
        commits.append(1)
    event.listen(engine, 'commit', on_commit)
    try:
        result = process_day(engine, DAY, now=NOW, reader=Reader({
            A: {key: 0. for key in VALUES}, B: EMPTY, A + '3': {**EMPTY, 'cpu_avg_percent': 5., 'cpu_peak_percent': 8.},
        }))
    finally:
        event.remove(engine, 'commit', on_commit)
    # Create, fixed-population resume, close are lifecycle transactions;
    # the one hot source group still uses exactly claim + settlement.
    assert len(commits) == 5
    assert result['checkpoint_counts'] == {'done': 1, 'retry': 2}
    assert (result['cpu_measured'], result['memory_measured'], result['missing_tasks']) == (2, 1, 2)


def test_day_processing_distinct_from_measurement_coverage(setup):
    engine,_=seed(setup,A,B)
    reader=Reader({A:dict(VALUES),B:dict(EMPTY)})
    result=process_day(engine,DAY,reader=reader,now=NOW)
    assert result['processing_complete'] is True and result['candidates']==2
    assert result['missing_tasks']==1 and result['checkpoint_counts']=={'done':1,'retry':1}
    assert result['cpu_measured']==1 and result['memory_measured']==1
    assert sum(len(call[3]) for call in reader.calls)==2


@pytest.mark.parametrize('availability_status', [404, 200])
def test_native_resource_not_found_is_missing_and_other_machine_is_committed(setup, availability_status):
    from test_azure_utilization import VMSS, Credential, Response, native_response

    engine, _ = seed(setup, A, B)

    def mixed(request, *, timeout):
        members = json.loads(request.data)['resourceids']
        if B in members and availability_status == 404:
            payload = {'error': {'code': 'NotFound', 'message': (
                'The request includes a resource that could not be resolved, so no metrics could be returned. '
                f'Resource: {B}. TraceId: {{offline-trace}}.')}}
            raise HTTPError(request.full_url, 404, 'Not Found', {}, io.BytesIO(json.dumps(payload).encode()))
        resources = []
        for member in members:
            resource = json.loads(json.dumps(native_response()).replace(VMSS, member))['values'][0]
            resource['namespace'] = 'Microsoft.Compute/virtualMachines'
            if member == B:
                for metric in resource['value']:
                    metric.update(errorCode='NotFound', errorMessage='currently unavailable',
                                  unit='Unspecified', timeseries=[])
            resources.append(resource)
        return Response(json.dumps({'values': resources}).encode())

    reader = azure.AzureReader(credential=Credential(), opener=mixed)
    result = process_day(engine, DAY, reader=reader, now=NOW)
    assert result['processing_complete'] is True and result['measurement_complete'] is False
    assert result['cpu_measured'] == result['memory_measured'] == 1 and result['missing_tasks'] == 1
    progress = store.azure_day_progress(engine, DAY, now=NOW)
    assert progress['checkpoint_counts'] == {'done': 1, 'retry': 1}
    details = {row['machine_id']: row for row in progress['task_details'].values()}
    assert details[A]['cpu_avg_percent'] == 2.2132847222222223
    assert details[A]['memory_peak_percent'] == 14
    assert all(details[B][key] is None for key in VALUES)
    assert details[B]['memory_supported'] is True


def test_full_day_packs_compatible_native_groups_without_chunk_boundary_singletons(setup):
    ids = [A + str(i) for i in range(18)]
    engine, _ = seed(setup, *ids)
    reader = Reader()
    assert process_day(engine, DAY, reader=reader, now=NOW)['processing_complete']
    assert [len(call[3]) for call in reader.calls] == [3] * 6


def test_missing_retries_cannot_starve_later_refs_during_a_long_pass(setup):
    ids=[A+str(i) for i in range(120)]
    engine,clock=seed(setup,*ids)
    class SlowMissingReader(Reader):
        def daily(self,day,region,kind,machine_ids):
            self.calls.append((day,region,kind,machine_ids))
            clock[0]+=timedelta(minutes=2)
            return {machine:dict(EMPTY) for machine in machine_ids}
    reader=SlowMissingReader()
    result=process_day(engine,DAY,reader=reader)
    requested=[machine for call in reader.calls for machine in call[3]]
    assert len(requested)==len(set(requested))==120
    assert result['processing_complete'] is True and result['missing_tasks']==120
    assert result['checkpoint_counts']=={'retry':120} and result['measurement_complete'] is False


def test_real_zero_is_measured_not_missing(setup):
    engine,_=seed(setup,A)
    result=process_day(engine,DAY,reader=Reader({A:{key:0 for key in VALUES}}),now=NOW)
    assert result['missing_tasks']==0 and result['cpu_measured']==result['memory_measured']==1


def test_source_failure_stops_day_not_legitimate_missing(setup):
    engine,_=seed(setup,A)
    reader=Reader(error=HTTPError('https://fixture',403,'DO_NOT_LOG_TOKEN',{},None))
    with pytest.raises(AzureDayIncomplete,match='source'):
        process_day(engine,DAY,reader=reader,now=NOW)
    assert len(reader.calls)==1


@pytest.mark.parametrize(('statuses', 'outcome'), [
    ((429, 503, 200), 'done'),
    ((503, 429, 503), 'retry'),
    ((429, 200), 'fenced'),
])
def test_day_native_retry_settlement(setup, monkeypatch, statuses, outcome):
    engine, db_clock = seed(setup, A)
    reader = native_reader(setup[2], [A], cpu=6, available=86)
    success = reader.opener
    attempts, waits = [], []

    def open_native(request, *, timeout):
        assert engine.pool.checkedout() == 0, 'native read held a database connection'
        status = statuses[len(attempts)]
        attempts.append(status)
        if status != 200:
            raise HTTPError(request.full_url, status, 'fixture', {'Retry-After': '1'}, io.BytesIO(b''))
        if outcome == 'fenced':
            # A slow worker can outlive the DB lease even if its source call returns valid data.
            db_clock[0] += timedelta(minutes=6)
        return success(request, timeout)

    def delay(seconds):
        assert engine.pool.checkedout() == 0, 'retry delay held a database connection'
        waits.append(seconds)

    reader.opener = open_native
    monkeypatch.setattr(azure, 'monotonic', lambda: sum(waits), raising=False)
    monkeypatch.setattr(azure, 'sleep', delay, raising=False)
    if outcome == 'done':
        result = process_day(engine, DAY, reader=reader)
        assert result['processing_complete'] and result['measurement_complete']
        assert result['missing_tasks'] == 0
    else:
        with pytest.raises(AzureDayIncomplete, match='source.*fenced' if outcome == 'fenced' else 'source'):
            process_day(engine, DAY, reader=reader)

    assert attempts == list(statuses)
    assert len(waits) == len(attempts) - 1 and all(seconds >= 1 for seconds in waits)
    progress = store.azure_day_progress(engine, DAY)
    assert progress['checkpoint_counts'] == {('running' if outcome == 'fenced' else outcome): 1}
    detail, = progress['task_details'].values()
    expected = [6, 6, 14, 14] if outcome == 'done' else [None] * 4
    assert [detail[key] for key in VALUES] == expected
    if outcome == 'retry':
        assert not store.due_tasks(engine, account_id=azure.ACCOUNT_ID)
        db_clock[0] += policy.RETRY_INTERVAL
        assert len(store.due_tasks(engine, account_id=azure.ACCOUNT_ID)) == 1


def test_canary_is_not_a_full_population_completion(setup):
    engine,_=seed(setup,A,B)
    progress=store.azure_day_progress(engine,DAY,now=NOW)
    result=process_day(engine,DAY,reader=Reader(),canary_task_ids=progress['task_ids'][:1],now=NOW)
    assert result['mode']=='canary' and result['processing_complete'] is False
    assert result['canary_complete'] is True and result['candidates']==2 and len(result['stored_samples'])==1
    assert result['checkpoint_counts']=={'done':1,'pending':1}


@pytest.mark.parametrize('case',['failed','missing','changed'])
def test_done_canary_requires_fresh_source_agreement_without_new_writes(setup,case):
    second=(Reader(error=HTTPError('https://fixture',403,'REDACT',{},None)) if case=='failed'
            else Reader({A:dict(EMPTY) if case=='missing' else {**VALUES,'cpu_avg_percent':3.}}))
    engine,_=seed(setup,A)
    ref=store.azure_day_progress(engine,DAY,now=NOW)['task_ids'][0]
    assert process_day(engine,DAY,reader=Reader(),canary_task_ids=[ref],now=NOW)['canary_complete']
    with pytest.raises(AzureDayIncomplete):
        process_day(engine,DAY,reader=second,canary_task_ids=[ref],now=NOW)
    assert len(second.calls)==1
    assert store.azure_day_progress(engine,DAY,now=NOW)['checkpoint_counts']=={'done':1}


def test_already_done_canary_still_reads_live_source_when_values_match(setup):
    engine,_=seed(setup,A)
    ref=store.azure_day_progress(engine,DAY,now=NOW)['task_ids'][0]
    process_day(engine,DAY,reader=Reader(),canary_task_ids=[ref],now=NOW)
    reader=Reader()
    result=process_day(engine,DAY,reader=reader,canary_task_ids=[ref],now=NOW)
    assert result['canary_complete'] is True and len(reader.calls)==1
    assert store.azure_day_progress(engine,DAY,now=NOW)['checkpoint_counts']=={'done':1}


def test_new_stage_with_stale_run_epoch_stops_before_any_source_or_claim(setup):
    engine,_=seed(setup,A)
    state=store.load_azure_state(engine);epoch=state['lease_epoch']
    store.configure_azure(engine,state['profile'],start_date=DAY,enabled=False,now=NOW)
    resumed=store.configure_azure(engine,state['profile'],start_date=DAY,enabled=True,now=NOW)
    reader=Reader()
    with pytest.raises(store.AzureCollectionDisabled):
        process_day(engine,DAY,reader=reader,expected_epoch=epoch,now=NOW)
    assert not reader.calls
    current=store.azure_day_progress(engine,DAY,now=NOW)
    assert current['lease_epoch']==resumed['lease_epoch'] and current['checkpoint_counts']=={'pending':1}


def test_old_day_worker_cannot_claim_new_epoch_siblings_after_freeze_resume(setup):
    engine,_=seed(setup,*[A+str(i) for i in range(8)])
    class ResumingReader(Reader):
        def daily(self,*args):
            state=store.load_azure_state(engine)
            if not self.calls:
                store.configure_azure(engine,state['profile'],start_date=DAY,enabled=False,now=NOW)
                store.configure_azure(engine,state['profile'],start_date=DAY,enabled=True,now=NOW)
            return super().daily(*args)
    reader=ResumingReader()
    with pytest.raises(AzureDayIncomplete):process_day(engine,DAY,reader=reader,now=NOW)
    result=store.azure_day_progress(engine,DAY,now=NOW)
    assert result['cpu_measured']==result['memory_measured']==0
    assert result['checkpoint_counts']=={'running':3,'pending':5} and len(reader.calls)==1


def test_unknown_canary_id_refused_before_source_access(setup):
    engine,_=seed(setup,A)
    reader=Reader()
    with pytest.raises(ValueError):process_day(engine,DAY,reader=reader,canary_task_ids=['f'*64],now=NOW)
    assert not reader.calls


def test_freeze_during_source_read_never_reports_completion(setup):
    engine,_=seed(setup,A)
    class FreezingReader(Reader):
        def daily(self,*args):
            state=store.load_azure_state(engine)
            store.configure_azure(engine,state['profile'],start_date=DAY,enabled=False,now=NOW)
            return super().daily(*args)
    with pytest.raises((AzureDayIncomplete,store.AzureCollectionDisabled)):
        process_day(engine,DAY,reader=FreezingReader(),now=NOW)


def test_configure_persists_a_bounded_receipt_without_full_registry(setup,monkeypatch,tmp_path,capsys):
    target=tmp_path/'termination.json';monkeypatch.setenv('COST_INSIGHT_TERMINATION_LOG',str(target))
    assert configure(setup)==0
    receipt=json.loads(target.read_text())
    assert receipt['account_id']==azure.ACCOUNT_ID and receipt['enabled'] is True and receipt['lease_epoch']
    assert 'days' not in receipt and len(target.read_bytes())<4000
    assert json.loads(capsys.readouterr().out)['enabled'] is True


def test_cli_day_worker_requires_explicit_dev_scope_and_day():
    args=cli.build_parser().parse_args(['drain-azure-utilization-day','--account-id',azure.ACCOUNT_ID,'--usage-day','2026-12-07'])
    assert args.account_id==azure.ACCOUNT_ID and args.usage_day==DAY
    with pytest.raises(SystemExit):cli.build_parser().parse_args(['drain-azure-utilization-day','--usage-day','2026-12-07'])
    parent=cli.build_parser().parse_args(['rebuild-azure-utilization','--run-config','/run/config/run.json'])
    assert parent.require_database is False
