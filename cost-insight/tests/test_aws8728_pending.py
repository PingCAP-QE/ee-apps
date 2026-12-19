"""Default, in-memory protocol regressions; no TiDB binary or external services."""
import json

import pytest
from sqlalchemy import event, text

from cost_insight.jobs import aws8728_pending as handoff
from cost_insight.jobs import sync_pub_ci_qa_billing as product
from cost_insight.sources.pub_ci_qa_billing_export import freeze_billing_day
from test_aws8728_tidb import prepare_handoff
from test_pub_billing_sync import _create_tcms_table

pytest_plugins = ['test_pub_billing_sync']


@pytest.fixture
def prepared(pub_engine):
    with pub_engine.begin() as c:
        _create_tcms_table(c)
    f, old, args, new = prepare_handoff(pub_engine)
    return pub_engine, f, old, args, new


def test_handoff_replay_completes_and_fences_original_binding(prepared):
    engine, f, old, args, new = prepared
    statements = []
    def observe(c, cursor, sql, *unused):
        statements.append(sql)
    event.listen(engine, 'before_cursor_execute', observe)
    try:
        with engine.connect() as c:
            before = handoff.inspect_aws8728_pending(c, f)['facts']
    finally:
        event.remove(engine, 'before_cursor_execute', observe)
    assert statements and all(s.lstrip().upper().startswith('SELECT') and 'FOR UPDATE' not in s.upper()
                              for s in statements)
    for table in (product.SUMMARY, product.DETAIL):
        assert sum(f'SELECT * FROM {table} ' in s for s in statements) == 1
    first = handoff.handoff_aws8728_pending(engine, f, **args)
    assert handoff.handoff_aws8728_pending(engine, f, **args) == first
    assert (first['owner'], first['run_id']) == (old['owner'], old['run_id'])
    with engine.connect() as c:
        assert handoff.fact_digests(c, f) == before
        audit = c.execute(text('SELECT * FROM cost_job_state WHERE job_name=:n'), {'n': handoff.AUDIT_NAME}).one()
    done = handoff.resume_aws8728_pending(engine, f, **args)
    assert done['stage'] == 'complete'
    assert handoff.resume_aws8728_pending(engine, f, **args) == done
    with engine.connect() as c:
        assert c.execute(text('SELECT * FROM cost_job_state WHERE job_name=:n'), {'n': handoff.AUDIT_NAME}).one() == audit
        with pytest.raises(ValueError):
            product._guard(c, f, old)
        assert product._guard(c, f, new, allow_complete=True)[0].last_status == 'succeeded'


@pytest.mark.parametrize('table', [product.SUMMARY, product.DETAIL])
def test_nonprojection_fact_drift_cannot_be_published(prepared, table):
    engine, f, _, args, _ = prepared
    handoff.handoff_aws8728_pending(engine, f, **args)
    with engine.begin() as c:
        c.execute(text(f"UPDATE {table} SET updated_at='nonprojection-drift'"))
    with pytest.raises(ValueError, match='full input facts'):
        handoff.resume_aws8728_pending(engine, f, **args)
    with engine.connect() as c:
        assert c.execute(text(f'SELECT COUNT(*) FROM {product.PUBLICATION}')).scalar_one() == 0


def test_audit_insert_failure_rolls_back_state_and_queue(prepared):
    engine, f, _, args, _ = prepared
    with engine.connect() as c:
        before = handoff.inspect_aws8728_pending(c, f)
    def fail(c, cursor, sql, params, *unused):
        if sql.startswith('INSERT INTO cost_job_state') and handoff.AUDIT_NAME in repr(params):
            raise RuntimeError('synthetic audit insert failure')
    event.listen(engine, 'before_cursor_execute', fail)
    try:
        with pytest.raises(RuntimeError, match='audit insert failure'):
            handoff.handoff_aws8728_pending(engine, f, **args)
    finally:
        event.remove(engine, 'before_cursor_execute', fail)
    with engine.connect() as c:
        assert handoff.inspect_aws8728_pending(c, f) == before
    assert handoff.resume_aws8728_pending(engine, f, **args)['stage'] == 'complete'


def test_completed_handoff_preserves_new_input_correction_contract(prepared):
    engine, f, _, args, _ = prepared
    done = handoff.resume_aws8728_pending(engine, f, **args)
    raw = [json.loads(row)['source'] for row in f._source_rows_json]
    raw[0]['list_price_usd'] = '9.125'
    corrected = freeze_billing_day(f.scope, raw, complete_result=True, revision='synthetic-new-revision')
    assert corrected.input_digest != f.input_digest and corrected.revision != f.revision
    authority = product.ReplacementAuthority(corrected.input_digest, corrected.scope.billing_periods,
        corrected.revision, 'synthetic-correction', predecessor=done['binding_digest'], complete_day=True)
    result = product.sync_billing_day(engine, corrected, owner=done['owner'], run_id='correction-run',
        lookup_digest=args['lookup_digest'], authority=authority, enabled=True,
        tcms_allocation_table='resource_allocation')
    assert result['stage'] == 'complete' and result['predecessor'] == done['binding_digest']
    with pytest.raises(ValueError):
        handoff.resume_aws8728_pending(engine, f, **args)


@pytest.mark.parametrize('damage', ['frozen', 'stored'])
def test_inspection_also_verifies_original_input_projection(prepared, damage):
    engine, f, _, _, _ = prepared
    if damage == 'frozen':
        f.summaries[0]['resource_name'] = 'forged-private-projection'
    else:
        with engine.begin() as c:
            c.exec_driver_sql(f"UPDATE {product.DETAIL} SET resource_name='wrong-written-input'")
    with engine.connect() as c, pytest.raises(ValueError, match='projection changed'):
        handoff.inspect_aws8728_pending(c, f)


def test_explicit_local_tidb_request_fails_clearly_if_binary_missing(monkeypatch, tmp_path):
    import test_split_refresh_tidb as local
    monkeypatch.setenv('COST_TEST_TIDB_BINARY', str(tmp_path / 'not-installed'))
    with pytest.raises(pytest.fail.Exception, match='TiDB v8.5.3 binary'), local._private_tidb(
        tmp_path, txn_mode='pessimistic'
    ):
        pytest.fail('Missing binary cannot start a database')
