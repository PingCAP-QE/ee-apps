"""Latest protocol/storage compatibility regressions, all isolated synthetic TiDB."""
import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError

from cost_insight.jobs import aws8728_pending as handoff
from cost_insight.jobs import resource_current as current
from cost_insight.jobs import sync_pub_ci_qa_billing as product
from cost_insight.sources.pub_ci_qa_billing_export import freeze_billing_day
from test_aws8728_tidb import prepare_handoff, seed

pytest_plugins = ['test_aws8728_tidb']
pytestmark = pytest.mark.skipif(os.environ.get('COST_TEST_AWS8728_TIDB') != '1', reason='private TiDB opt-in')


def test_pending_inspection_is_nonlocking_and_serving_reads_use_native_index(tidb8728):
    engine = tidb8728
    f, _, _ = seed(engine)
    sql = []
    def observe(c, cursor, statement, *unused):
        sql.append(statement)
    event.listen(engine, 'before_cursor_execute', observe)
    try:
        with engine.begin() as c:
            handoff.inspect_aws8728_pending(c, f)
    finally:
        event.remove(engine, 'before_cursor_execute', observe)
    assert sql and all(s.lstrip().upper().startswith('SELECT') and 'FOR UPDATE' not in s.upper() for s in sql)
    serving = [s for s in sql if 'FROM cost_resource_serving_daily' in s]
    assert serving and all('FORCE INDEX(idx_resource_serving_owner_date)' in s for s in serving)
    assert all('basis_key' in s for s in serving)
    assert all('information_schema' not in s.lower() for s in sql)


@pytest.mark.parametrize('table', [current.DAILY, current.PUBLICATION])
def test_inspect_preserves_asof_timestamp_and_hides_concurrent_changes(tidb8728, tmp_path, table):
    engine = tidb8728
    f, _, args, _ = prepare_handoff(engine)
    baseline = args['approved_snapshot']
    # Match the separately approved production AS OF -5s session, including autocommit.
    time.sleep(6)
    observations = {}
    with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as reader:
        reader.exec_driver_sql('START TRANSACTION READ ONLY AS OF TIMESTAMP TIMESTAMPADD(SECOND,-5,NOW(3))')
        ts = int(reader.exec_driver_sql('SELECT @@tidb_current_ts').scalar_one())
        assert ts > 0
        observations['before_ts'] = ts
        with engine.begin() as writer:
            writer.exec_driver_sql(f"UPDATE {product.SUMMARY} SET resource_name='synthetic-after-asof'")
            if table == current.DAILY:
                writer.execute(text(f'INSERT INTO {table}(vendor,account_id,usage_date,row_identity,owner_key,'
                    "resource_group_key,resource_key,resource_name,list_cost,currency) VALUES('aws',:a,:d,'x','x','x','x','x',0,'USD')"),
                    {'a': handoff.ACCOUNT, 'd': handoff.DAY})
            else:
                writer.execute(text(f'INSERT INTO {table}(vendor,account_id,usage_date,refresh_epoch,'
                    'source_revision,output_row_count,output_digest,currency,source_row_count,total_list_cost) '
                    "VALUES('aws',:a,:d,1,1,1,'x','USD',1,0)"), {'a': handoff.ACCOUNT, 'd': handoff.DAY})
        assert reader.exec_driver_sql(f'SELECT COUNT(*) FROM {table}').scalar_one() == 0
        try:
            observed = handoff.inspect_aws8728_pending(reader, f)
            assert observed == baseline
            observations['snapshot_unchanged'] = True
        finally:
            observations['after_ts'] = int(reader.exec_driver_sql('SELECT @@tidb_current_ts').scalar_one())
            (tmp_path / 'asof-observations.json').write_text(json.dumps(observations, indent=2) + '\n')
        assert observations['after_ts'] == ts
        assert reader.connection.driver_connection.server_status & 1
        reader.rollback()
    # A genuinely newer AS OF snapshot must see, and reject, the committed conflict.
    with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as fresh:
        fresh.exec_driver_sql('START TRANSACTION READ ONLY AS OF TIMESTAMP NOW(3)')
        fresh_ts = int(fresh.exec_driver_sql('SELECT @@tidb_current_ts').scalar_one())
        assert fresh_ts > ts
        assert fresh.exec_driver_sql(f'SELECT COUNT(*) FROM {table}').scalar_one() == 1
        with pytest.raises(ValueError, match='current candidate/publication'):
            handoff.inspect_aws8728_pending(fresh, f)
        assert int(fresh.exec_driver_sql('SELECT @@tidb_current_ts').scalar_one()) == fresh_ts
        fresh.rollback()
    observations.update(fresh_ts=fresh_ts, fresh_conflict_rejected=True)
    (tmp_path / 'asof-observations.json').write_text(json.dumps(observations, indent=2) + '\n')


@pytest.mark.parametrize('table', [current.DAILY, current.PUBLICATION])
def test_inspection_requires_both_current_tables_without_metadata_fallback(tidb8728, table):
    engine = tidb8728
    f, _, _ = seed(engine)
    with engine.begin() as c:
        c.exec_driver_sql(f'DROP TABLE {table}')
    with engine.connect() as c, pytest.raises(DBAPIError) as failure:
        handoff.inspect_aws8728_pending(c, f)
    assert failure.value.orig.args[0] == 1146


@pytest.mark.parametrize('micros', [123456, 499999, 500000, 999999])
def test_projection_accepts_real_datetime_second_precision_and_json(tidb8728, micros):
    engine = tidb8728
    f, _, _ = seed(engine, as_of=datetime(2026, 12, 18, 1, 2, 3, micros, tzinfo=UTC))
    with engine.begin() as c:
        # JSON is formatted by TiDB and DATETIME (not DATETIME(6)) drops micros.
        actual = c.execute(text(f'SELECT source_export_time FROM {product.SUMMARY} LIMIT 1')).scalar_one()
        assert actual.microsecond == 0
        snapshot = handoff.inspect_aws8728_pending(c, f)
        assert snapshot['facts'][product.SUMMARY]['count'] == len(f.summaries)
        assert snapshot['facts'][product.DETAIL]['count'] == len(f.details)


def test_completed_handoff_allows_original_complete_correction_contract(tidb8728):
    engine = tidb8728
    f, _, args, _ = prepare_handoff(engine)
    done = handoff.resume_aws8728_pending(engine, f, **args)
    with engine.connect() as c:
        old_audit = c.execute(text('SELECT * FROM cost_job_state WHERE job_name=:name'),
                             {'name': handoff.AUDIT_NAME}).one()
    raw = [json.loads(row)['source'] for row in f._source_rows_json]
    raw[0]['list_price_usd'] = '9.125'
    changed = freeze_billing_day(f.scope, raw, complete_result=True, revision='synthetic-revision-2')
    assert changed.input_digest != f.input_digest and changed.revision != f.revision
    authority = product.ReplacementAuthority(changed.input_digest, changed.scope.billing_periods,
        changed.revision, 'synthetic-correction', predecessor=done['binding_digest'], complete_day=True)
    result = product.sync_billing_day(engine, changed, owner=done['owner'], run_id='correction-run',
        lookup_digest=args['lookup_digest'], authority=authority, enabled=True,
        tcms_allocation_table='resource_allocation')
    assert result['stage'] == 'complete' and result['predecessor'] == done['binding_digest']
    assert 'handoff_id' not in result
    assert product.sync_billing_day(engine, changed, owner=done['owner'], run_id='correction-run',
        lookup_digest=args['lookup_digest'], authority=authority, enabled=True,
        tcms_allocation_table='resource_allocation') == result
    with engine.connect() as c:
        assert c.execute(text('SELECT * FROM cost_job_state WHERE job_name=:name'),
                         {'name': handoff.AUDIT_NAME}).one() == old_audit
    with pytest.raises(ValueError):
        handoff.resume_aws8728_pending(engine, f, **args)
    # The next ordinary correction still uses the unchanged complete predecessor contract.
    next_authority = replace(authority, authorization_id='synthetic-correction-next', predecessor=result['binding_digest'])
    next_result = product.sync_billing_day(engine, changed, owner=done['owner'], run_id='next-correction',
        lookup_digest=args['lookup_digest'], authority=next_authority, enabled=True,
        tcms_allocation_table='resource_allocation')
    assert next_result['stage'] == 'complete'
