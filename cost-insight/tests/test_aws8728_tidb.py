"""Synthetic joint tests on a newly spawned TiDB 8.5.3 private Unix socket only."""
import os
from dataclasses import replace
from datetime import date

import pytest
from sqlalchemy import event, text

from cost_insight.jobs import refresh_attribution_daily as attribution
from cost_insight.jobs import sync_pub_ci_qa_billing as product
from cost_insight.sources.pub_ci_qa_billing_export import (
    BillingScope,
    canonical_json,
    freeze_billing_day,
)
from test_pub_ci_qa_billing import source_row
from test_split_refresh_tidb import _create_tables, _private_tidb

pytestmark = pytest.mark.skipif(os.environ.get('COST_TEST_AWS8728_TIDB') != '1', reason='private TiDB opt-in')
ACCOUNT = '296171618728'
DAY = date(2026, 12, 7)
SOURCE = attribution.CostAttributionSource('aws', ACCOUNT, product.PROFILE)


@pytest.fixture
def tidb8728(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    with _private_tidb(tmp_path, txn_mode='pessimistic') as engine:
        with engine.begin() as c:
            _create_tables(c, extra_tables=('cost_sources', 'cost_unmatched_resource_daily',
                'cost_resource_serving_daily', 'cost_resource_serving_current_daily',
                'cost_resource_serving_current_publication'))
            # Externally managed mapping; no repository migration owns it.
            c.exec_driver_sql('CREATE TABLE cost_kubernetes_pvc_pod_mapping(vendor VARCHAR(32),'
                'account_id VARCHAR(128),persistent_volume_name TEXT,pod_uid TEXT,author TEXT,org TEXT,repo TEXT)')
        yield engine


def frozen(day=DAY, count=3, as_of=None):
    scope = BillingScope('aws', ACCOUNT, day, (date(2026, 12, 1),))
    return freeze_billing_day(scope, [source_row(provider='aws', account_id=ACCOUNT,
        billing_account_id='', usage_date=day, resource_daily_cost_key=f'synthetic-{i}',
        resource_id=f'synthetic-{i}', billing_data_as_of=as_of, labels_json='{"shared_pool":"pool-a"}' if i % 2 else '{}',
        list_price_usd=('1.25', '0', '-0.000000001')[i % 3]) for i in range(count)],
        revision='synthetic-revision')


def seed(engine, count=3, day=DAY, as_of=None):
    f = frozen(day=day, count=count, as_of=as_of)
    authority = product.ReplacementAuthority(f.input_digest, f.scope.billing_periods, f.revision,
        'synthetic-original', complete_day=True)
    with engine.begin() as c:
        c.execute(text('INSERT INTO cost_sources(vendor,account_id,is_active,source_table,'
            'source_schema_version,source_available_from,billing_cutover_usage_date) '
            "VALUES('aws',:a,1,:t,:p,'2026-01-01','2026-12-01')"),
            {'a': ACCOUNT, 't': f.scope.table, 'p': product.PROFILE})
        c.exec_driver_sql("INSERT INTO resource_allocation(id,vendor,account_id,vendor_tags_json,"
            "icost_owner_email,icost_service) VALUES(1,'aws','296171618728','{}',"
            "'synthetic@fixture.invalid','old-service'),(2,'aws',NULL,'{\"shared-pool\":\"pool-a\"}',"
            "'pool@fixture.invalid','pool-service')")
        lookup = product.reference_digest(c, f.scope, 'resource_allocation')
        binding = product._binding(f, 'original-owner', 'original-run', lookup, authority, 'resource_allocation')
        product._write_day(c, f, binding)
    return f, binding, authority


def projection(rows):
    return sorted(canonical_json(dict(r)) for r in rows)


def test_candidate_is_select_only_and_matches_real_unoptimized_sql(tidb8728):
    engine = tidb8728
    f, _, _ = seed(engine, 1001)
    params = {'vendor': 'aws', 'account_id': ACCOUNT, 'start_date': DAY, 'end_date': DAY}
    with engine.begin() as c:
        attribution._consistent_reads(c)
        expected = c.execute(attribution._build_tcms_select('resource_allocation'), params).mappings().all()
        sql = []
        def observe(conn, cursor, statement, *unused):
            sql.append(statement)
        event.listen(engine, 'before_cursor_execute', observe)
        try:
            candidate = attribution.calculate_aws8728_day(c, source=SOURCE, usage_date=DAY,
                tcms_allocation_table='resource_allocation')
        finally:
            event.remove(engine, 'before_cursor_execute', observe)
    assert sql and all(s.lstrip().upper().startswith('SELECT') for s in sql)
    assert len(candidate.rows) == len(f.summaries) == 1001
    assert projection(candidate.rows) == projection(expected)
    assert all(r['source_rows'] == 1 and r['currency'] == 'USD' and all(r[k] is None
        for k in ('net_cost', 'effective_cost', 'credit_amount')) for r in candidate.rows)


def test_guarded_refresh_writes_values_and_completes_existing_protocol(tidb8728):
    engine = tidb8728
    f, binding, authority = seed(engine, 1001)
    statements = []
    def observe(conn, cursor, sql, *unused):
        if sql.lstrip().upper().startswith('INSERT INTO COST_ATTRIBUTION_DAILY'):
            statements.append(sql)
    event.listen(engine, 'before_cursor_execute', observe)
    try:
        result = product.sync_billing_day(engine, f, owner=binding['owner'], run_id=binding['run_id'],
            lookup_digest=binding['lookup_digest'], authority=authority, enabled=True,
            tcms_allocation_table='resource_allocation')
    finally:
        event.remove(engine, 'before_cursor_execute', observe)
    assert result['stage'] == 'complete'
    assert statements and all('SELECT' not in s.upper() and 'VALUES' in s.upper() for s in statements)
    with engine.connect() as c:
        assert c.execute(text('SELECT COUNT(*) FROM cost_attribution_daily')).scalar_one() == 1001
        assert product._guard(c, f, binding, allow_complete=True)[0].last_status == 'succeeded'


def prepare_handoff(engine):
    from cost_insight.jobs import aws8728_pending as handoff
    f, old, old_authority = seed(engine)
    with engine.begin() as c:
        c.exec_driver_sql("UPDATE resource_allocation SET icost_service='new-service' WHERE id=1")
        lookup = product.reference_digest(c, f.scope, 'resource_allocation')
        snapshot = handoff.inspect_aws8728_pending(c, f)
    authority = replace(old_authority, authorization_id='synthetic-new-explicit', predecessor=old['binding_digest'])
    new = product._binding(f, old['owner'], old['run_id'], lookup, authority, 'resource_allocation')
    permit = {'handoff_id': handoff.HANDOFF_ID, 'scope': ['aws', ACCOUNT, DAY.isoformat()],
        'old_binding': old['binding_digest'], 'old_owner': old['owner'], 'old_run_id': old['run_id'],
        'input_digest': f.input_digest, 'new_lookup': lookup, 'new_authorization_id': authority.authorization_id,
        'old_snapshot_digest': handoff.digest(snapshot), 'new_binding_digest': new['binding_digest'],
        'preserve_complete_days': ['2026-12-01', '2026-12-06'], 'writers_quiesced': True}
    return f, old, {'old_binding': old, 'authority': authority, 'lookup_digest': lookup,
        'approved_snapshot': snapshot, 'permit': permit}, new


def test_controlled_handoff_retains_original_facts_and_finishes(tidb8728):
    from cost_insight.jobs import aws8728_pending as handoff
    engine = tidb8728
    f, old, args, new = prepare_handoff(engine)
    with engine.connect() as c:
        before = handoff.fact_digests(c, f)
    state = handoff.handoff_aws8728_pending(engine, f, **args)
    assert state['owner'] == old['owner'] and state['run_id'] == old['run_id']
    assert state['binding_digest'] == new['binding_digest']
    with engine.connect() as c:
        assert handoff.fact_digests(c, f) == before
    result = handoff.resume_aws8728_pending(engine, f, **args)
    assert result['stage'] == 'complete'
    assert handoff.resume_aws8728_pending(engine, f, **args) == result
    with engine.connect() as c:
        with pytest.raises(ValueError, match='lookup|superseded'):
            product._guard(c, f, old)
        assert product._guard(c, f, new, allow_complete=True)[0].last_status == 'succeeded'
        assert c.execute(text('SELECT COUNT(*) FROM cost_job_state WHERE job_name=:n'),
            {'n': handoff.AUDIT_NAME}).scalar_one() == 1
