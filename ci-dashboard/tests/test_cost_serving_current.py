"""Current completion inputs: only D can be legitimately not applicable."""
import hashlib
import json

import pytest
from sqlalchemy import create_engine, text

from ci_dashboard.common.cost_serving import verify_completion


@pytest.fixture
def completed_zero():
    db = create_engine('sqlite://')
    w = dict(basis_key='native', vendor='aws', account_id='synthetic', usage_date='2026-12-01')
    state = dict(W=w, mode='live', source_revision=7, queue_gen=None, queue_fulfilled=None,
                 writer=dict(phase='succeeded', epoch=2, run='unit-run'),
                 inputs=dict(S=dict(status='complete', generation='summary'),
                             A=dict(status='complete', dependencies=['summary', None]),
                             D=dict(status='not_applicable', profile='unit-no-detail')))
    name = 'resource_current:' + hashlib.sha256(json.dumps(
        w, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    with db.begin() as c:
        c.execute(text('CREATE TABLE cost_job_state(job_name TEXT PRIMARY KEY,watermark_json TEXT)'))
        c.execute(text('''CREATE TABLE cost_resource_serving_current_publication(
            vendor TEXT,account_id TEXT,usage_date TEXT,
            refresh_epoch INTEGER,source_revision INTEGER,
            output_row_count INTEGER,output_digest TEXT)'''))
        c.execute(text('''CREATE TABLE cost_resource_serving_current_daily(
            vendor TEXT,account_id TEXT,usage_date TEXT)'''))
        c.execute(text('INSERT INTO cost_job_state VALUES(:name,:state)'),
                  dict(name=name, state=json.dumps(state)))
        # Independent literal SHA256 of the empty canonical business set "[]".
        c.execute(text('''INSERT INTO cost_resource_serving_current_publication
            VALUES('aws','synthetic','2026-12-01',2,7,0,
            '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945')'''))
    yield db, w, name, state
    db.dispose()


def test_valid_explicit_zero_with_no_detail_profile_is_complete(completed_zero):
    db, w, _, _ = completed_zero
    with db.connect() as c:
        certificate = verify_completion(c, w['vendor'], w['account_id'], w['usage_date'])
        assert certificate['output_row_count'] == 0


@pytest.mark.parametrize('field', ['refresh_epoch', 'source_revision'])
def test_completion_rejects_stale_identity_without_data_versions(completed_zero, field):
    db, w, _, _ = completed_zero
    with db.begin() as connection:
        connection.execute(text(f'UPDATE cost_resource_serving_current_publication SET {field}={field}+1'))
    with db.connect() as connection, pytest.raises(ValueError, match='live inputs/control'):
        verify_completion(connection, w['vendor'], w['account_id'], w['usage_date'])


@pytest.mark.parametrize('kind', ['S', 'A'])
def test_summary_and_attribution_cannot_borrow_detail_na_exemption(completed_zero, kind):
    db, w, name, state = completed_zero
    state['inputs'][kind]['status'] = 'not_applicable'
    with db.begin() as c:
        c.execute(text('UPDATE cost_job_state SET watermark_json=:state WHERE job_name=:name'),
                  dict(name=name, state=json.dumps(state)))
    with db.connect() as c, pytest.raises(ValueError, match='live inputs/control'):
        verify_completion(c, w['vendor'], w['account_id'], w['usage_date'])


@pytest.mark.parametrize('status', ['running', 'failed', 'unknown'])
def test_real_detail_obligation_must_complete(completed_zero, status):
    db, w, name, state = completed_zero
    state['inputs']['D'] = dict(status=status)
    with db.begin() as c:
        c.execute(text('UPDATE cost_job_state SET watermark_json=:state WHERE job_name=:name'),
                  dict(name=name, state=json.dumps(state)))
    with db.connect() as c, pytest.raises(ValueError, match='live inputs/control'):
        verify_completion(c, w['vendor'], w['account_id'], w['usage_date'])
