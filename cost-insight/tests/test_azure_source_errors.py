"""Azure source failures are not interchangeable with legitimate empty native metrics."""
from urllib.error import HTTPError

import pytest
from sqlalchemy.exc import OperationalError

from cost_insight.utilization import azure, runner, store
from cost_insight.utilization.schema import tasks
from test_azure_machine_jobs import DAY, NOW, A, B, configure, plan

pytest_plugins = ['test_azure_machine_jobs']


class BrokenReader:
    def __init__(self,error):self.error=error;self.calls=0
    def daily(self,*args):self.calls+=1;raise self.error


@pytest.mark.parametrize('code',[400,401,403,404,409])
def test_permanent_http_errors_stop_after_releasing_claims(setup,capsys,caplog,code):
    engine,_,_,_=setup;configure(setup);capsys.readouterr();plan(engine,A,B)
    refs,_=store.machine_backfill_tasks(engine,[DAY],now=NOW,account_id=azure.ACCOUNT_ID)
    reader=BrokenReader(HTTPError('https://fixture',code,'SECRET_SOURCE_BODY',{},None))
    with pytest.raises(runner.AzureSourceFailure):
        runner.work_batch(engine,None,refs,now=NOW,azure_reader=reader)
    assert reader.calls==1
    assert store.azure_day_progress(engine,DAY,now=NOW)['checkpoint_counts']=={'retry':2}
    assert f'HTTPError status={code}' in caplog.text
    assert 'SECRET_SOURCE_BODY' not in caplog.text+capsys.readouterr().out


@pytest.mark.parametrize('code',[408,429,500,502,503,504])
def test_known_transient_http_failures_use_existing_durable_due_timer(setup,capsys,code):
    engine,_,_,_=setup;configure(setup);capsys.readouterr();plan(engine,A)
    refs,_=store.machine_backfill_tasks(engine,[DAY],now=NOW,account_id=azure.ACCOUNT_ID)
    reader=BrokenReader(HTTPError('https://fixture',code,'REDACT',{},None))
    assert runner.work_batch(engine,None,refs,now=NOW,azure_reader=reader)==['retry']
    assert reader.calls==1


@pytest.mark.parametrize('error',[ValueError('schema mismatch SECRET'),RuntimeError('unknown SECRET')])
def test_contract_and_unknown_errors_are_not_transient(setup,capsys,error):
    engine,_,_,_=setup;configure(setup);capsys.readouterr();plan(engine,A)
    refs,_=store.machine_backfill_tasks(engine,[DAY],now=NOW,account_id=azure.ACCOUNT_ID)
    with pytest.raises(runner.AzureSourceFailure):
        runner.work_batch(engine,None,refs,now=NOW,azure_reader=BrokenReader(error))


def test_known_bad_contract_does_not_claim_unaffected_siblings(setup,capsys):
    engine,_,_,_=setup;configure(setup);capsys.readouterr();plan(engine,A,B)
    refs,_=store.machine_backfill_tasks(engine,[DAY],now=NOW,account_id=azure.ACCOUNT_ID)
    with engine.begin() as connection:
        payload=dict(connection.execute(tasks.select().where(tasks.c.id==refs[1])).mappings().one()['payload_json'])
        payload['contract_version']='unexpected'
        connection.execute(tasks.update().where(tasks.c.id==refs[1]).values(payload_json=payload))
    reader=BrokenReader(RuntimeError('source must not run'))
    with pytest.raises(runner.AzureSourceFailure):runner.work_batch(engine,None,refs,now=NOW,azure_reader=reader)
    with engine.connect() as connection:
        rows=connection.execute(tasks.select()).mappings().all()
    assert reader.calls==0 and {row['status'] for row in rows}=={'pending'}
    assert all(row['lease_token'] is None for row in rows)


def test_db_error_from_a_provider_boundary_is_never_source_retry_or_kafka_ack(setup,capsys):
    engine,_,_,_=setup;configure(setup);capsys.readouterr();plan(engine,A)
    refs,_=store.machine_backfill_tasks(engine,[DAY],now=NOW,account_id=azure.ACCOUNT_ID)
    error=OperationalError('SECRET_SQL',{},RuntimeError('SECRET_DSN'))
    with pytest.raises(OperationalError) as caught:
        runner.work_batch(engine,None,refs,now=NOW,azure_reader=BrokenReader(error))
    assert caught.value is error
