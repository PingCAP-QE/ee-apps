"""Public CLI calls use real Azure planning/configuration, only BigQuery is replaced."""
import json

from cost_insight.jobs import cli
from cost_insight.utilization import azure, store
from cost_insight.utilization.schema import tasks
from test_azure_machine_jobs import DAY, NOW
from test_azure_utilization import Billing, billing_row

pytest_plugins=['test_azure_machine_jobs']


def configured(setup):
    engine,_,profile,path=setup
    profile={**profile,'billing_timezone':'UTC','credential':'workload_identity','replay_days':45}
    path.write_text(json.dumps(profile))
    state=store.configure_azure(engine,profile,start_date=DAY,enabled=True,now=NOW)
    return engine,profile,path,state['lease_epoch']


def test_historical_plan_cli_requires_actual_source_date_presence(setup,monkeypatch,capsys):
    engine,_,path,epoch=configured(setup)
    client=Billing([billing_row(date=DAY)])
    monkeypatch.setattr(azure,'build_billing_bigquery_client',lambda:client)
    assert cli.main(['plan-azure-utilization','--profile',str(path),'--usage-day',str(DAY),
                     '--expected-epoch',epoch,'--require-source-dates'])==1
    with engine.connect() as connection:assert connection.execute(tasks.select()).all()==[]
    assert str(DAY) not in store.load_azure_state(engine)['days']
    assert len(client.queries)==2 and not capsys.readouterr().out


def test_stale_planner_cli_cannot_acquire_or_call_source_in_new_epoch(setup,monkeypatch,capsys):
    engine,profile,path,epoch=configured(setup)
    store.configure_azure(engine,profile,start_date=DAY,enabled=False,now=NOW)
    resumed=store.configure_azure(engine,profile,start_date=DAY,enabled=True,now=NOW)
    def forbidden():raise AssertionError('stale planner cannot access source')
    monkeypatch.setattr(azure,'build_billing_bigquery_client',forbidden)
    assert cli.main(['plan-azure-utilization','--profile',str(path),'--usage-day',str(DAY),
                     '--expected-epoch',epoch,'--require-source-dates'])==1
    state=store.load_azure_state(engine)
    assert state['lease_epoch']==resumed['lease_epoch'] and state['enabled'] is True and state['planning']=={}
    assert not capsys.readouterr().out


def test_stale_final_freeze_cli_cannot_disable_resumed_epoch(setup,capsys):
    engine,profile,path,epoch=configured(setup)
    store.configure_azure(engine,profile,start_date=DAY,enabled=False,now=NOW)
    resumed=store.configure_azure(engine,profile,start_date=DAY,enabled=True,now=NOW)
    assert cli.main(['utilization-configure','--account-id',azure.ACCOUNT_ID,'--profile',str(path),
                     '--start-date',str(DAY),'--expected-epoch',epoch])==1
    assert store.load_azure_state(engine)['enabled'] is True
    assert store.load_azure_state(engine)['lease_epoch']==resumed['lease_epoch']
    assert not capsys.readouterr().out
