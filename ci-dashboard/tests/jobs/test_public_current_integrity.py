"""Public integrity checks must consume current evidence, never an old pointer."""
import hashlib
import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from ci_dashboard.common.config import CostFreshnessSettings
from ci_dashboard.jobs.cost_latest_integrity import run_latest_cost_checks
from test_pub_cost_checks import _add_account
from test_pub_cost_checks import cost_check_db as cost_check_db  # noqa: PLC0414


@pytest.fixture
def public_current(cost_check_db, monkeypatch):
    db = cost_check_db
    w = dict(basis_key='native', vendor='gcp', account_id='pingcap-testing-account', usage_date='2026-12-11')
    binding = dict(profile='pub_ci_qa_usd_v1', vendor=w['vendor'], account_id=w['account_id'],
        usage_date=w['usage_date'], billing_periods=['2026-12-01'], input_digest='input', owner='fixture',
        run_id='test', lookup_digest='lookup', tcms_allocation_table=None, revision='known',
        authorization_id='explicit-new-day', predecessor=None, legacy_snapshot=None)
    digest = hashlib.sha256(json.dumps(binding, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    version = 'pub_' + digest[:60]
    receipt = dict(W=w, q='queue-stamp', s='summary-generation', run=version, epoch=2, r=7)
    payload = dict(vendor=w['vendor'], account_id=w['account_id'], usage_date=w['usage_date'],
        row_identity='row', currency='USD', list_cost='1.125000000', effective_cost=None,
        credit_amount=None, net_cost=None)
    receipt['output_digest'] = hashlib.sha256(json.dumps([payload], sort_keys=True,
        ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    wm = dict(binding, stage='complete', binding_digest=digest, materialization_version=version,
        queue_stamp='queue-stamp', serving_protocol='current_v1', current_receipt=receipt)
    state = dict(W=w, mode='live', source_revision=7, queue_gen='queue-stamp',
        queue_fulfilled=['queue-stamp', 'summary-generation'], ack_receipt=receipt,
        writer=dict(phase='succeeded', epoch=2, run=version),
        inputs=dict(S=dict(status='complete', generation='summary-generation', completion_proof=dict(binding_digest=digest)),
            D=dict(status='complete', completion_proof=dict(binding_digest=digest)),
            A=dict(status='complete', dependencies=['summary-generation', 'queue-stamp'])))
    name = 'resource_current:' + hashlib.sha256(json.dumps(w, sort_keys=True,
        ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    with db.begin() as c:
        _add_account(c, 'gcp', w['account_id'])
        c.execute(text('UPDATE cost_resource_serving_publication SET active_materialization_version=:v'), {'v': version})
        c.execute(text('UPDATE cost_resource_serving_daily SET materialization_version=:v'), {'v': version})
        c.execute(text("UPDATE cost_job_state SET watermark_json=:wm WHERE job_name LIKE 'pub_billing:%'"),
                  {'wm': json.dumps(wm)})
        c.execute(text('INSERT INTO cost_job_state VALUES(:name,:state,\'succeeded\')'),
                  {'name': name, 'state': json.dumps(state)})
        c.exec_driver_sql('CREATE TABLE cost_resource_serving_current_daily(vendor TEXT,account_id TEXT,usage_date TEXT,'
            'row_identity TEXT,currency TEXT,list_cost NUMERIC,effective_cost NUMERIC,credit_amount NUMERIC,net_cost NUMERIC)')
        c.exec_driver_sql("INSERT INTO cost_resource_serving_current_daily VALUES('gcp','pingcap-testing-account',"
            "'2026-12-11','row','USD',1.125,NULL,NULL,NULL)")
        c.exec_driver_sql('CREATE TABLE cost_resource_serving_current_publication(vendor TEXT,account_id TEXT,usage_date TEXT,'
            'refresh_epoch INTEGER,source_revision INTEGER,output_row_count INTEGER,output_digest TEXT,'
            'currency TEXT,source_row_count INTEGER,total_list_cost NUMERIC)')
        c.execute(text("INSERT INTO cost_resource_serving_current_publication VALUES('gcp','pingcap-testing-account',"
            "'2026-12-11',2,7,1,:digest,'USD',1,1.125)"), {'digest': receipt['output_digest']})
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    return db, wm, state, name


def check(db):
    return run_latest_cost_checks(db, CostFreshnessSettings(enabled=True, project='fixture'),
        now=datetime(2026, 12, 15, tzinfo=UTC), jobs_reader=lambda: [])[0]


def test_public_current_integrity_accepts_real_set_and_exact_receipt_without_old_tables(public_current):
    db, _, _, _ = public_current
    with db.begin() as c:
        c.exec_driver_sql('DROP TABLE cost_resource_serving_daily')
        c.exec_driver_sql('DROP TABLE cost_resource_serving_publication')
    result = check(db)
    assert result.status == 'ok', result


@pytest.mark.parametrize('fault', ['set', 'receipt', 'ack', 'queue', 'D_na', 'null', 'certificate', 'input_binding'])
def test_public_current_integrity_never_falls_back_to_valid_old_outputs(public_current, fault):
    db, wm, state, name = public_current
    with db.begin() as c:
        if fault == 'set':
            c.exec_driver_sql("UPDATE cost_resource_serving_current_daily SET row_identity='changed'")
        elif fault == 'receipt':
            wm['current_receipt']['epoch'] = 1
        elif fault == 'ack':
            state['ack_receipt'] = None
        elif fault == 'queue':
            c.exec_driver_sql("INSERT INTO cost_job_state VALUES('daily_attribution:gcp:pingcap-testing-account:2026-12-11',"
                "'{\"generation\":\"new-queue\"}','pending')")
        elif fault == 'D_na':
            state['inputs']['D']['status'] = 'not_applicable'
        elif fault == 'null':
            c.exec_driver_sql('UPDATE cost_resource_serving_current_daily SET net_cost=0')
        elif fault == 'certificate':
            c.exec_driver_sql('DELETE FROM cost_resource_serving_current_publication')
        elif fault == 'input_binding':
            wm['input_digest'] = 'changed-input'
        c.execute(text("UPDATE cost_job_state SET watermark_json=:wm WHERE job_name LIKE 'pub_billing:%'"), {'wm': json.dumps(wm)})
        c.execute(text('UPDATE cost_job_state SET watermark_json=:wm WHERE job_name=:name'), {'wm': json.dumps(state), 'name': name})
    assert check(db).passed is False
