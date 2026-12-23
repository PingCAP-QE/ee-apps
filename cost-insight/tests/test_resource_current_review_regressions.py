"""Offline real-entry and controller regressions for the first review's F1–F4.

SQLite is only the unit SQL adapter here; separate bounded TiDB CLI evidence is
required for actual TiDB/driver semantics. No cloud source or network is used.
"""
import logging
import sqlite3
import threading
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, text

from cost_insight.common.config import AwsBillingSettings, load_settings
from cost_insight.common.row_utils import bind_decimal_rows
from cost_insight.jobs import cli
from cost_insight.jobs import resource_current as current
from cost_insight.jobs.materialize_resource_serving import (
    build_resource_serving_rows,
    run_materialize_resource_serving,
)
from cost_insight.jobs.sync_aws_billing_summary import (
    AWS_SPLIT_COST_SCHEMA_VERSION,
    AwsBillingSource,
    _normalize_aws_summary_row,
    run_sync_aws_billing_summary,
)
from cost_insight.jobs.sync_gcp_billing_summary import write_summary_rows
from test_materialize_resource_serving import _SCHEMA, _source
from test_sync_aws_jobs import _sqlite_engine, _summary_row

ACCOUNT='946646677266'
_SCHEMA_BY_TABLE = {statement.split()[2]: statement for statement in _SCHEMA}


@pytest.fixture
def schema(tmp_path):
    # CLI owns/disposes its Engine. A file-backed private fixture must survive
    # that legitimate lifecycle so readback checks durable SQL, not pool state.
    memory=_sqlite_engine()
    raw=memory.raw_connection()
    destination=sqlite3.connect(tmp_path/'review.sqlite')
    raw.driver_connection.backup(destination)
    destination.close();raw.close();memory.dispose()
    engine=create_engine('sqlite:///'+str(tmp_path/'review.sqlite'))
    daily=_SCHEMA_BY_TABLE['cost_resource_serving_daily'].replace('cost_resource_serving_daily',current.DAILY).replace(
        'materialization_version TEXT','row_identity TEXT, materialization_version TEXT').replace(
        'UNIQUE (materialization_version, basis_key, vendor, account_id, usage_date,\n              owner_key, resource_key, target_branch)',
        'UNIQUE (vendor,account_id,usage_date,row_identity)')
    for declaration in ('materialization_version TEXT', 'basis_key TEXT',
                        'resource_identity_kind TEXT', 'metadata_variant_count INTEGER',
                        'source_row_count INTEGER', 'calculated_at TEXT'):
        daily = daily.replace(', ' + declaration, '')
    publication=_SCHEMA_BY_TABLE['cost_resource_serving_publication'].replace('cost_resource_serving_publication',current.PUBLICATION).replace(
        'active_materialization_version TEXT,','refresh_epoch INTEGER, source_revision INTEGER, output_row_count INTEGER, output_digest TEXT,')
    publication = publication.replace('PRIMARY KEY (basis_key, vendor, account_id, usage_date)',
                                      'PRIMARY KEY (vendor, account_id, usage_date)')
    for declaration in ('basis_key TEXT,', 'source_allocation_version TEXT,', 'detail_list_cost REAL,',
                        'published_at TEXT DEFAULT CURRENT_TIMESTAMP,', 'tiflash_ready_at TEXT,'):
        publication = publication.replace(declaration, '')
    with engine.begin() as c:
        c.execute(text(_SCHEMA_BY_TABLE['cost_attribution_daily']))
        c.execute(text(daily))
        c.execute(text(publication))
    yield engine
    engine.dispose()


@pytest.mark.parametrize('kind', ['S', 'A', 'D'])
def test_source_connection_inspection_preserves_public_cutover_and_write_guards(schema, kind):
    from cost_insight.jobs.billing_cutover import assert_legacy_scope
    from cost_insight.jobs.resource_current_sources import TABLES, SourceConnection, SourceEngine
    from cost_insight.sources.pub_ci_qa_billing_export import PROFILE

    cutover = date(2026, 12, 1)
    with schema.begin() as raw:
        connection = SourceConnection(raw, SourceEngine(schema, kind))
        connection.execute(text('ALTER TABLE cost_sources ADD COLUMN billing_cutover_usage_date TEXT'))
        connection.execute(text('''INSERT INTO cost_sources
            (vendor, account_id, display_name, is_active, source_schema_version, billing_cutover_usage_date)
            VALUES ('aws', :account, 'synthetic-public', 1, :profile, :cutover)'''),
            {'account': ACCOUNT, 'profile': PROFILE, 'cutover': str(cutover)})
        # The registry row is uncommitted: the fence must use this transaction.
        assert_legacy_scope(connection, 'aws', ACCOUNT, cutover - timedelta(days=1), cutover - timedelta(days=1))
        with pytest.raises(ValueError, match='Legacy writer cannot cross the public billing cutover'):
            assert_legacy_scope(connection, 'aws', ACCOUNT, cutover, cutover)
        with pytest.raises(current.CurrentConflict, match='before fixed manifest'):
            connection.execute(text('DELETE FROM ' + TABLES[kind] + ' WHERE 1=1'))


def ready(engine,w):
    for kind in ('S','D','A'):
        task=current.begin_input(engine,[w],kind,scope={'prior':w},owner='prior-fixture')
        current.finish_input(engine,task,eof=True,proof={'currency':'USD'})
    with engine.connect() as c: return current.load(c,w)['source_revision']


def seed_attribution(engine,w,names):
    facts=[]
    for name,amount in names:
        fact=_source(usage_date=date.fromisoformat(w['usage_date']),vendor=w['vendor'],account_id=w['account_id'],
            resource_name=name,source_fact_hash=name,source_summary_row_hash=name,currency='USD',
            list_cost=Decimal(amount),effective_cost=Decimal(amount),credit_amount=Decimal(0),net_cost=Decimal(amount))
        stored={**fact,'dimension_hash':fact['source_fact_hash']}
        stored.pop('source_fact_hash')
        with engine.begin() as c:
            columns=tuple(stored)
            c.execute(text('INSERT INTO cost_attribution_daily ('+','.join(columns)+') VALUES ('+','.join(':'+key for key in columns)+')'),bind_decimal_rows([stored]))
            c.execute(text('''INSERT INTO cost_unmatched_resource_daily
                (vendor,account_id,export_partition_date,usage_date,resource_name,resource_id,source_row_hash,source_summary_row_hash,list_cost,currency)
                VALUES(:vendor,:account_id,:usage_date,:usage_date,:resource_name,:resource_name,:dimension_hash,:source_summary_row_hash,:list_cost,'USD')'''),bind_decimal_rows([stored]))
        facts.append(fact)
    return facts


def test_f1_aws_automatic_date_hole_cross_partition_is_guarded_before_delete(schema,monkeypatch):
    # Three business dates are a pre-existing-style offline unit fixture, not an
    # expanded real TiDB probe (the latter stays at two dates).
    d1,d2,d3=date(2026,5,1),date(2026,5,2),date(2026,5,3)
    w=current.window('aws',ACCOUNT,d2)
    source=AwsBillingSource(account_id=ACCOUNT,billing_table='synthetic.aws.split',schema_version=AWS_SPLIT_COST_SCHEMA_VERSION)
    prior={**_summary_row(str(d2)),'export_partition_date':'2026-05-01','currency':'USD',
           'list_cost':'99','effective_cost':'99','credit_amount':'0','net_cost':'99'}
    write_summary_rows(schema,[_normalize_aws_summary_row(prior,source=source)],dry_run=False)
    facts=seed_attribution(schema,w,[('prior-d2',99)])
    revision=ready(schema,w)
    output=build_resource_serving_rows(source_rows=facts,detail_rows=[],basis_key='native',materialization_version='prior',calculated_at=datetime.fromisoformat('2026-05-04T00:00:00'))
    current.materialize(schema,w=w,source_rows=facts,serving_rows=output,captured_revision=revision,currency='USD')
    with schema.connect() as c:
        before=current.load(c,w)
        current.verify_certificate(c,w)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    observed=[]
    locks=[]
    def inspect_before_delete(c,cursor,statement,parameters,context,many):
        sql=' '.join(statement.replace('`','').upper().split())
        if sql.startswith('UPDATE COST_JOB_STATE SET JOB_NAME=JOB_NAME'):
            locks.extend(parameters)
        if sql.startswith('DELETE FROM COST_BQ_EXPORT_SUMMARY_DAILY'):
            state=current.load(c,w)
            certificate=c.execute(text(f'SELECT COUNT(*) FROM {current.PUBLICATION} WHERE '+current.where()),w).scalar_one()
            observed.append({'locked':current.job_name(w) in locks,'revision':state['source_revision'],
                'status':state['inputs']['S']['status'],'A_present':'A' in state['inputs'],'certificate_count':certificate})
    event.listen(schema,'before_cursor_execute',inspect_before_delete)
    incoming=[{**_summary_row(str(day)),'export_partition_date':'2026-06-01','currency':'USD'} for day in (d1,d3)]
    result=run_sync_aws_billing_summary(schema,settings=AwsBillingSettings(account_id=ACCOUNT),account_id=ACCOUNT,
        source=source,export_partition_start=date(2026,6,1),export_partition_end=date(2026,6,1),
        fetch_rows=lambda **_:iter(incoming),queue_attribution=False)
    event.remove(schema,'before_cursor_execute',inspect_before_delete)
    assert result.touched_usage_dates==(d1,d2,d3)
    with schema.connect() as c:
        assert c.execute(text('SELECT usage_date,export_partition_date FROM cost_bq_export_summary_daily ORDER BY usage_date')).all()==[
            (str(d1),'2026-06-01'),(str(d3),'2026-06-01')]
        assert c.execute(text('SELECT list_cost FROM cost_attribution_daily WHERE usage_date=:day'),{'day':str(d2)}).scalar_one()==99
        after=current.load(c,w)
        print('F1 pre-DELETE observations:',observed)
        print('F1 post-DELETE complete:',current.complete(c,after),'revision:',after['source_revision'])
        assert not current.complete(c,after)
    assert observed and all(item['locked'] and item['revision']>revision and item['status']=='running'
                            and not item['A_present'] and item['certificate_count']==0 for item in observed),observed
    assert after['source_revision']>revision
    assert after['inputs']['S']['generation']!=before['inputs']['S']['generation']
    assert after['inputs']['S']['status']=='complete' and 'A' not in after['inputs']


def test_full_partition_delete_is_limited_to_frozen_manifest_dates(schema, monkeypatch):
    from cost_insight.common.config import AlibabaBillingSettings
    from cost_insight.jobs import resource_current_sources as sources
    from cost_insight.jobs.refresh_attribution_daily import (
        CostAttributionSource,
        run_refresh_cost_attribution_from_summary,
    )
    from cost_insight.jobs.sync_gcp_billing_summary import (
        _normalize_summary_row,
        run_sync_billing_summary,
    )
    from test_resource_current_source_variants import payload

    full_attribution_schema(schema)
    partition = old_day = date(2026, 12, 1)
    new_day, removed_day = date(2026, 12, 2), date(2026, 12, 3)
    outside_partition = date(2026, 11, 1)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'old')
    for day, export, name in ((old_day, partition, 'stale-in-scope'),
                              (removed_day, partition, 'empty-incoming-date'),
                              (old_day, outside_partition, 'outside-partition')):
        raw = {**payload('alibaba')[0], 'usage_date': str(day), 'export_partition_date': str(export),
               'resource_name': name, 'summary_resource_name': name, 'resource_id': name}
        write_summary_rows(schema, [_normalize_summary_row(raw)], dry_run=False)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    settings = AlibabaBillingSettings(account_id=ACCOUNT, billing_table='synthetic.alibaba.billing')

    def sync(day):
        rows = [{**item, 'usage_date': str(day), 'export_partition_date': str(partition)}
                for item in payload('alibaba')]
        return run_sync_billing_summary(schema, settings=settings, vendor='alibaba',
            job_name='sync_alibaba_billing_summary', export_partition_start=partition,
            export_partition_end=partition, replace_existing_partitions=True,
            fetch_rows=lambda **_: iter(rows))

    register = sources.SourceEngine.register
    saved = {}
    new_window = current.window('alibaba', ACCOUNT, new_day)

    def interleave(source, windows, scope, **kwargs):
        if not saved:
            saved['manifest'] = windows
            sync(new_day)
            run_refresh_cost_attribution_from_summary(schema, source=CostAttributionSource('alibaba', ACCOUNT),
                start_date=new_day, end_date=new_day)
            with schema.connect() as connection:
                saved['revision'] = current.load(connection, new_window)['source_revision']
                saved['certificate'] = dict(current.verify_certificate(connection, new_window))
        return register(source, windows, scope, **kwargs)

    monkeypatch.setattr(sources.SourceEngine, 'register', interleave)
    sync(old_day)
    assert {w['usage_date'] for w in saved['manifest']} == {str(old_day), str(removed_day)}
    with schema.connect() as connection:
        rows = connection.execute(text('''SELECT usage_date, export_partition_date, resource_name
            FROM cost_bq_export_summary_daily ORDER BY usage_date, export_partition_date, resource_name''')).all()
        assert rows == [(str(old_day), str(outside_partition), 'outside-partition'),
                        (str(old_day), str(partition), 'B'), (str(old_day), str(partition), 'C'),
                        (str(new_day), str(partition), 'B'), (str(new_day), str(partition), 'C')]
        assert current.load(connection, new_window)['source_revision'] == saved['revision']
        assert dict(current.verify_certificate(connection, new_window)) == saved['certificate']


def prepare_current_source(schema,monkeypatch):
    w=current.window('aws',ACCOUNT,date(2026,12,1))
    seed_attribution(schema,w,[('B',25),('C',5)])
    ready(schema,w)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    return w


def test_current_accepts_resource_id_at_512_character_limit(schema, monkeypatch):
    w = prepare_current_source(schema, monkeypatch)
    resource_id = 'x' * 512
    with schema.begin() as connection:
        connection.execute(text("UPDATE cost_unmatched_resource_daily SET resource_id=:resource_id WHERE resource_name='B'"),
                           {'resource_id': resource_id})
    result = run_materialize_resource_serving(schema, start_date=date.fromisoformat(w['usage_date']),
                                             end_date=date.fromisoformat(w['usage_date']), vendor='aws', account_id=ACCOUNT)
    assert result.windows_published == 1
    with schema.connect() as connection:
        assert connection.execute(text(f"SELECT resource_id FROM {current.DAILY} WHERE resource_name='B'")).scalar_one() == resource_id
        current.verify_certificate(connection, w)


def test_f2_public_cli_writes_current_without_either_old_table(schema,monkeypatch,capsys):
    w=prepare_current_source(schema,monkeypatch)
    settings=load_settings({'COST_INSIGHT_DB_URL':'sqlite+pysqlite:///:memory:'})
    monkeypatch.setattr(cli,'get_settings',lambda **_:settings)
    monkeypatch.setattr(cli,'build_engine',lambda _:schema)
    # The real parser, common materializer, builders, SQL replacement and
    # certificate code run; only the unit's DB engine dependency is configured.
    with schema.connect() as connection:
        columns = {row[1] for row in connection.execute(text(f'PRAGMA table_info({current.DAILY})'))}
        assert {'basis_key', 'materialization_version', 'resource_identity_kind',
                'metadata_variant_count', 'source_row_count', 'calculated_at'}.isdisjoint(columns)
    assert cli.main(['materialize-resource-serving','--start-date',w['usage_date'],'--end-date',w['usage_date'],
        '--vendor','aws','--account-id',ACCOUNT])==0
    import json
    result=json.loads(capsys.readouterr().out)
    assert (result['windows_published'],result['rows_written'])==(1,2)
    with schema.connect() as c:
        assert c.execute(text(f'SELECT resource_name,list_cost FROM {current.DAILY} ORDER BY resource_name')).all()==[('B',25),('C',5)]
        cert=current.verify_certificate(c,w)
        assert cert['output_row_count']==2 and cert['total_list_cost']==30


@pytest.mark.parametrize('missing',[current.DAILY,current.PUBLICATION,'cost_job_state','cost_attribution_daily','cost_unmatched_resource_daily'])
def test_f2_missing_required_new_or_source_schema_is_not_success_noop(schema,monkeypatch,missing):
    prepare_current_source(schema,monkeypatch)
    with schema.begin() as c: c.execute(text('DROP TABLE '+missing))
    with pytest.raises(current.CurrentConflict,match='schema'):
        run_materialize_resource_serving(schema,start_date=date(2026,12,1),end_date=date(2026,12,1),vendor='aws',account_id=ACCOUNT)


def test_f2_old_mode_uses_only_old_schema_and_keeps_missing_schema_compatibility(schema,monkeypatch):
    w=current.window('aws',ACCOUNT,date(2026,12,1))
    seed_attribution(schema,w,[('B',25),('C',5)])
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','old')
    skipped=run_materialize_resource_serving(schema,start_date=date(2026,12,1),end_date=date(2026,12,1),vendor='aws',account_id=ACCOUNT)
    assert skipped.windows_published==0
    with schema.begin() as c:
        c.execute(text(_SCHEMA_BY_TABLE['cost_resource_serving_daily']))
        c.execute(text(_SCHEMA_BY_TABLE['cost_resource_serving_publication']))
        c.execute(text('DROP TABLE '+current.DAILY));c.execute(text('DROP TABLE '+current.PUBLICATION))
    result=run_materialize_resource_serving(schema,start_date=date(2026,12,1),end_date=date(2026,12,1),vendor='aws',account_id=ACCOUNT)
    assert (result.windows_published,result.rows_written)==(1,2)


def full_attribution_schema(engine):
    """Existing SQLite MySQL-expression adapter; real attribution SQL is unchanged."""
    from test_refresh_attribution_daily import _register_mysqlish_sqlite_functions
    event.listen(engine,'engine_connect',_register_mysqlish_sqlite_functions)
    with engine.begin() as c:
        columns={row['name'] for row in c.execute(text('PRAGMA table_info(cost_attribution_daily)')).mappings()}
        for name in ('usage_type','cost_driver_key','namespace','workload_name','workload_type','author',
                     'service_exec_id','attribution_key','attribution_source','attribution_status','allocate_method','updated_at'):
            if name not in columns:
                c.execute(text('ALTER TABLE cost_attribution_daily ADD COLUMN '+name+' TEXT'))
        c.execute(text('CREATE TABLE roster_employees(id INTEGER PRIMARY KEY,email TEXT,github_id TEXT,en_name TEXT,group_id INTEGER,manager_id INTEGER)'))
        c.execute(text('CREATE TABLE roster_groups(id INTEGER PRIMARY KEY,is_active INTEGER,manager_id INTEGER)'))
        c.execute(text('''CREATE TABLE resource_allocation(id INTEGER PRIMARY KEY,vendor TEXT,account_id TEXT,vendor_tags_json TEXT,
            icost_owner_email TEXT,icost_service TEXT,icost_project TEXT,icost_service_exec_id TEXT,valid_from TEXT,valid_to TEXT)'''))
        c.execute(text('''CREATE TABLE cost_kubernetes_pvc_pod_mapping(id INTEGER PRIMARY KEY,vendor TEXT,account_id TEXT,
            persistent_volume_name TEXT,pod_uid TEXT,author TEXT,org TEXT,repo TEXT)'''))


def f04_input(schema,monkeypatch,*,empty=False):
    from cost_insight.jobs import sync_warehouse_billing_summary as warehouse
    from cost_insight.sources.warehouse_billing_export import WarehouseWindow
    from test_sync_warehouse_billing_summary import raw
    full_attribution_schema(schema)
    day=date(2026,12,1)
    account=warehouse.F04_ACCOUNT_ID
    project='synthetic-warehouse'
    table=warehouse.source_table('aws',project)
    with schema.begin() as c:
        c.execute(text('''INSERT INTO cost_sources(vendor,account_id,display_name,is_active,source_schema_version,source_table)
            VALUES('aws',:account,'synthetic-f04',1,:profile,:table)'''),
            {'account': account,'profile': warehouse.AWS_TIDB_CLOUD_F04_SCHEMA_VERSION,'table': table})
    before=raw('aws',account,day-timedelta(days=1))
    write_summary_rows(schema,[warehouse.normalize_aws(before)],dry_run=False)
    rows=tuple({**raw('aws',account,day),'resource_name':name,'author':warehouse.F04_USEDBY,
                'vendor_tags_json':'{"usedby":"'+warehouse.F04_USEDBY+'"}',
                'list_cost':Decimal(amount),'effective_cost':Decimal(amount),'credit_amount':Decimal(0),'net_cost':Decimal(amount)}
               for name,amount in [('B',25),('C',5)])
    controls=({'export_partition_date':day.replace(day=1),'usage_date':day,'n':2,'non_usd':0,'invalid_money':0,
               'list_cost':Decimal(30),'effective_cost':Decimal(30),'credit_amount':Decimal(0),'net_cost':Decimal(30)},)
    modified=datetime(2026,12,2,tzinfo=UTC)
    metadata=SimpleNamespace(table_type='TABLE',expires=None,time_partitioning=None,modified=modified,num_rows=2,etag='synthetic-fixed')
    client=SimpleNamespace(get_table=lambda *a,**kw:metadata)
    source=WarehouseWindow(day,day,() if empty else rows,() if empty else controls,{table:(modified.isoformat(),2,'synthetic-fixed')})
    def fetch(client,**kw):
        assert kw['f04'] and kw['account_id']==account
        return source
    monkeypatch.setattr(warehouse,'fetch_warehouse_window',fetch)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    return warehouse,client,account,project,day


def test_f3_public_f04_warehouse_new_window_completes_without_detail_source(schema,monkeypatch):
    warehouse,client,account,project,day=f04_input(schema,monkeypatch)
    result=warehouse.run_sync_warehouse_billing_summary(schema,client=client,vendor='aws',account_ids=[account],
        project=project,tcms_allocation_table='resource_allocation',start_date=day,end_date=day,today=day+timedelta(days=1))
    assert result['phase']=='complete' and result['percent']==100
    w=current.window('aws',account,day)
    with schema.connect() as c:
        state=current.load(c,w)
        assert state['inputs']['D']['status']=='not_applicable'
        assert state['inputs']['D']['profile']['profile']=='aws_tidb_cloud_f04_v1'
        assert state['inputs']['D']['profile']['evidence']['source_table']==warehouse.source_table('aws',project)
        assert current.complete(c,state)
        cert=current.verify_certificate(c,w)
        assert cert['output_row_count']==2 and cert['total_list_cost']==30
        assert c.execute(text(f'SELECT resource_name,list_cost FROM {current.DAILY} ORDER BY resource_name')).all()==[('B',25),('C',5)]
        warehouse._verify_publication(c,'aws',account,day)


def test_f3_f04_warehouse_still_rejects_non_authoritative_empty_input(schema,monkeypatch):
    warehouse,client,account,project,day=f04_input(schema,monkeypatch,empty=True)
    with pytest.raises(ValueError,match='Empty source day'):
        warehouse.run_sync_warehouse_billing_summary(schema,client=client,vendor='aws',account_ids=[account],
            project=project,tcms_allocation_table='resource_allocation',start_date=day,end_date=day,today=day+timedelta(days=1))
    with schema.connect() as c:
        assert c.execute(text(f'SELECT COUNT(*) FROM {current.DAILY}')).scalar_one()==0
        assert c.execute(text('SELECT COUNT(*) FROM cost_bq_export_summary_daily')).scalar_one()==1


def test_f3_unfetched_split_aws_detail_cannot_complete_publication(schema,monkeypatch):
    from cost_insight.jobs import refresh_attribution_daily as attribution
    from cost_insight.jobs.sync_aws_unmatched_resources import run_sync_aws_unmatched_resources
    full_attribution_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    day=date(2026,12,1)
    source=AwsBillingSource(account_id=ACCOUNT,billing_table='synthetic.aws.split',schema_version=AWS_SPLIT_COST_SCHEMA_VERSION)
    row={**_summary_row(str(day)),'export_partition_date':str(day),'currency':'USD','source_schema_version':AWS_SPLIT_COST_SCHEMA_VERSION}
    run_sync_aws_billing_summary(schema,settings=AwsBillingSettings(account_id=ACCOUNT),source=source,account_id=ACCOUNT,
        export_partition_start=day,export_partition_end=day,fetch_rows=lambda **_:iter([row]))
    entered,release=threading.Event(),threading.Event()
    errors=[]
    def fetch(**kw):
        entered.set()
        assert release.wait(10),'test detail barrier timeout'
        return iter([{**row,'resource_name':'synthetic-node'}])
    def detail():
        try:
            run_sync_aws_unmatched_resources(schema,settings=AwsBillingSettings(account_id=ACCOUNT),source=source,account_id=ACCOUNT,
                usage_start_date=day,usage_end_date=day,fetch_rows=fetch)
        except Exception as exc:
            logging.getLogger(__name__).exception('synthetic detail actor failed')
            errors.append(exc)
    worker=threading.Thread(target=detail,name='real-split-detail')
    worker.start()
    try:
        assert entered.wait(10),'detail never reached provider boundary'
        with pytest.raises(current.CurrentConflict):
            attribution.run_refresh_cost_attribution_from_summary(schema,
                source=attribution.CostAttributionSource('aws',ACCOUNT,AWS_SPLIT_COST_SCHEMA_VERSION),
                start_date=day,end_date=day,tcms_allocation_table='resource_allocation')
        with schema.connect() as c:
            state=current.load(c,current.window('aws',ACCOUNT,day))
            # Change admission waits for the frozen fetch. No D EOF exists yet.
            assert 'D' not in state['inputs']
            assert state['inputs']['A']['status']=='complete'
            assert not current.complete(c,state)
            assert c.execute(text(f'SELECT COUNT(*) FROM {current.PUBLICATION}')).scalar_one()==0
    finally:
        release.set();worker.join(15)
    assert not worker.is_alive() and not errors,errors


def test_f4_late_a1_failure_keeps_a2_generic_status_watermark_and_control(schema,monkeypatch):
    from cost_insight.common.config import GcpBillingSettings
    from cost_insight.jobs import refresh_attribution_daily as attribution
    from cost_insight.jobs import state_store
    from cost_insight.jobs.job_keys import source_job_name
    from cost_insight.jobs.sync_gcp_billing_summary import run_sync_billing_summary
    from cost_insight.jobs.sync_gcp_unmatched_resources import run_sync_gcp_unmatched_resources
    full_attribution_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    day=date(2026,12,1);last=day+timedelta(days=1);account='synthetic-gcp'
    settings=GcpBillingSettings(account_id=account,billing_table='synthetic.gcp.billing')
    def raw(d,amount):
        return {'vendor': 'gcp','account_id': account,'export_partition_date': d,'usage_date': d,'currency': 'USD',
            'service_name': 'compute','sku_name': 'synthetic-instance','usage_type': 'Usage','resource_name': 'node',
            'summary_resource_name': 'node','resource_id': 'node','list_cost': str(amount),'effective_cost': str(amount),'credit_amount': '0','net_cost': str(amount)}
    def summary(rows,start,end):
        return run_sync_billing_summary(schema,settings=settings,vendor='gcp',job_name='sync_gcp_billing_summary',
            export_partition_start=start,export_partition_end=end,fetch_rows=lambda **_:iter(rows))
    summary([raw(day,30),raw(last,30)],day,last)
    # D commits EOF and defers publication until the subsequent A/drain.
    run_sync_gcp_unmatched_resources(schema,settings=settings,usage_start_date=day,usage_end_date=last,
        fetch_rows=lambda **_:iter([raw(day,30),raw(last,30)]))
    a1_ready,a2_inserting,release_a1,release_a2=(threading.Event() for _ in range(4))
    failures={};owners={}
    real_materialize=attribution.run_materialize_resource_serving
    real_batch=current.writer_batch
    def paused_materialize(engine,**kw):
        actor=threading.current_thread().name
        owners[actor]=engine.attempt['owner']
        if actor=='A1':
            a1_ready.set()
            assert release_a1.wait(10),'A1 test barrier timeout'
        return real_materialize(engine,**kw)
    def paused_batch(engine,w,request,phase,seq,payload,write,**kw):
        result=real_batch(engine,w,request,phase,seq,payload,write,**kw)
        if threading.current_thread().name=='A2' and phase=='inserting':
            a2_inserting.set()
            assert release_a2.wait(10),'A2 test barrier timeout'
        return result
    monkeypatch.setattr(attribution,'run_materialize_resource_serving',paused_materialize)
    monkeypatch.setattr(current,'writer_batch',paused_batch)
    def run(actor,end):
        try:
            attribution.run_refresh_cost_attribution_from_summary(schema,
                source=attribution.CostAttributionSource('gcp',account),start_date=day,end_date=end)
        except Exception as exc:
            logging.getLogger(__name__).exception('synthetic attribution actor failed')
            failures[actor]=exc
    first=threading.Thread(target=run,args=('A1',last),name='A1')
    second=threading.Thread(target=run,args=('A2',day),name='A2')
    first.start()
    try:
        assert a1_ready.wait(10),'A1 did not commit attribution before materialization'
        summary([raw(day,35)],day,day)
        second.start()
        assert a2_inserting.wait(10),'A2 did not commit actual current INSERT'
        release_a1.set();first.join(10)
        assert not first.is_alive()
        assert isinstance(failures.get('A1'),current.CurrentConflict),failures
        name=source_job_name(attribution.SUMMARY_JOB_NAME,vendor='gcp',account_id=account)
        with schema.connect() as c:
            generic=state_store.get_job_state(c,name)
            state=current.load(c,current.window('gcp',account,day))
            print('F4 generic after stale A1 failure:',generic.last_status,generic.watermark)
            assert generic.last_status=='succeeded'
            assert generic.watermark['end_date']==str(day)
            assert generic.watermark['_resource_current_source_owner']==owners['A2']
            assert state['inputs']['A']['owner']==owners['A2'] and owners['A1']!=owners['A2']
            assert state['inputs']['A']['status']=='complete' and state['writer']['phase']=='inserting'
    finally:
        release_a1.set();release_a2.set()
        first.join(15)
        if second.ident is not None:second.join(15)
    assert not first.is_alive() and not second.is_alive()
    assert 'A2' not in failures,failures
    with schema.connect() as c:
        w=current.window('gcp',account,day)
        cert=current.verify_certificate(c,w)
        assert cert['total_list_cost']==35
        assert state_store.get_job_state(c,name).last_status=='succeeded'


@pytest.mark.parametrize('status',['running','failed','unknown','complete'])
def test_f3_controller_no_detail_profile_never_erases_real_detail_attempt(schema,status):
    from cost_insight.sources.warehouse_billing_export import F04_ACCOUNT_ID
    w=current.window('aws',F04_ACCOUNT_ID,date(2026,12,1))
    task=current.begin_input(schema,[w],'D',scope={'source_profile':'prior-aws-detail'},owner='prior-detail')
    if status=='complete':
        current.finish_input(schema,task,eof=True,proof={'unit_controller_fixture':True})
    elif status!='running':
        current.fail_input(schema,task,unknown=status=='unknown')
    profile={'profile':'aws_tidb_cloud_f04_v1','vendor':'aws','account_id':F04_ACCOUNT_ID,
             'evidence':{'registry':'validated-controller-fixture'}}
    current.begin_input(schema,[w],'S',scope={'profile':'f04'},owner='warehouse',detail_profile=profile)
    with schema.connect() as c:
        detail=current.load(c,w)['inputs']['D']
        assert detail['status']==status and detail['owner']=='prior-detail'
        assert detail['token']==task['tokens'][current.canonical(w)]


def test_f3_controller_profile_change_drops_only_previous_na_exemption(schema):
    from cost_insight.sources.warehouse_billing_export import F04_ACCOUNT_ID
    w=current.window('aws',F04_ACCOUNT_ID,date(2026,12,1))
    profile={'profile':'aws_tidb_cloud_f04_v1','vendor':'aws','account_id':F04_ACCOUNT_ID,
             'evidence':{'registry':'validated-controller-fixture'}}
    first=current.begin_input(schema,[w],'S',scope={'profile':'f04'},owner='first',detail_profile=profile)
    current.finish_input(schema,first,eof=True,proof={'unit_controller_fixture':True})
    current.begin_input(schema,[w],'S',scope={'profile':'split'},owner='second')
    with schema.connect() as c:
        assert 'D' not in current.load(c,w)['inputs']


@pytest.mark.parametrize('vendor',['aws','gcp'])
def test_f3_controller_rejects_blanket_vendor_no_detail_claim(schema,vendor):
    w=current.window(vendor,ACCOUNT,date(2026,12,1))
    with pytest.raises(ValueError,match='source profile'):
        current.begin_input(schema,[w],'S',scope={'profile':'unvalidated'},owner='unknown',
            detail_profile={'profile':vendor+'_no_detail','vendor':vendor,'account_id':ACCOUNT,'evidence':{'vendor_only':True}})
    with schema.connect() as c:
        assert c.execute(text('SELECT COUNT(*) FROM cost_job_state')).scalar_one()==0


def test_f4_real_summary_failure_before_manifest_cannot_overwrite_newer_success(schema,monkeypatch):
    from cost_insight.common.config import GcpBillingSettings
    from cost_insight.jobs import state_store
    from cost_insight.jobs.job_keys import source_job_name
    from cost_insight.jobs.sync_gcp_billing_summary import run_sync_billing_summary
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    day=date(2026,12,1);last=day+timedelta(days=1);account='synthetic-gcp'
    settings=GcpBillingSettings(account_id=account,billing_table='synthetic.gcp.billing')
    entered,release=threading.Event(),threading.Event();failures=[]
    def fetch(**kw):
        entered.set()
        assert release.wait(10),'pre-manifest test barrier timeout'
        raise ValueError('synthetic source failure before manifest')
    def first():
        try:
            run_sync_billing_summary(schema,settings=settings,vendor='gcp',job_name='sync_gcp_billing_summary',
                export_partition_start=day,export_partition_end=last,fetch_rows=fetch)
        except Exception as exc:
            logging.getLogger(__name__).exception('synthetic pre-manifest actor failed')
            failures.append(exc)
    worker=threading.Thread(target=first,name='old-summary-fetch');worker.start()
    try:
        assert entered.wait(10)
        row={**_summary_row(str(day)),'vendor':'gcp','account_id':account,'currency':'USD'}
        run_sync_billing_summary(schema,settings=settings,vendor='gcp',job_name='sync_gcp_billing_summary',
            export_partition_start=day,export_partition_end=day,fetch_rows=lambda **_:iter([row]))
    finally:
        release.set();worker.join(15)
    assert not worker.is_alive() and len(failures)==1 and isinstance(failures[0],ValueError),failures
    with schema.connect() as c:
        name=source_job_name('sync_gcp_billing_summary',vendor='gcp',account_id=account)
        generic=state_store.get_job_state(c,name)
        state=current.load(c,current.window('gcp',account,day))
        assert generic.last_status=='succeeded' and generic.watermark['export_partition_end']==str(day)
        assert generic.watermark[state_store.CURRENT_SOURCE_OWNER]==state['inputs']['S']['owner']


@pytest.mark.parametrize('mode',['new','old'])
def test_f4_generic_checkpoint_and_failure_owner_guard_is_new_only(schema,monkeypatch,mode):
    from cost_insight.jobs import state_store
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE',mode)
    newer={state_store.CURRENT_SOURCE_OWNER:'newer','position':2}
    older={state_store.CURRENT_SOURCE_OWNER:'older','position':1}
    with schema.begin() as c:state_store.mark_job_started(c,'owned-source',newer)
    with schema.begin() as c:state_store.checkpoint_job_watermark(c,'owned-source',older)
    with schema.connect() as c:
        assert state_store.get_job_state(c,'owned-source').watermark==(newer if mode=='new' else older)
    with schema.begin() as c:state_store.mark_job_failed(c,'owned-source',older,'late failure')
    with schema.connect() as c:
        state=state_store.get_job_state(c,'owned-source')
        assert state.last_status==('running' if mode=='new' else 'failed')
        assert state.watermark==(newer if mode=='new' else older)


def test_f1_shared_delete_rejects_incomplete_existing_facade_manifest_before_sql(schema,monkeypatch):
    from cost_insight.jobs.resource_current_sources import SourceEngine
    from cost_insight.jobs.sync_gcp_billing_summary import replace_summary_usage_dates
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    days=[date(2026,5,i) for i in (1,2,3)]
    source=SourceEngine(schema,'S')
    source.register([current.window('aws',ACCOUNT,d) for d in (days[0],days[2])],scope={'unit':'incomplete manifest'})
    statements=[]
    def observe(c,cur,sql,*args):statements.append(sql.replace('`','').upper().strip())
    event.listen(schema,'before_cursor_execute',observe)
    try:
        with pytest.raises(current.CurrentConflict,match='DELETE exceeds'):
            replace_summary_usage_dates(source,[],row_count=1,vendor='aws',account_id=ACCOUNT,
                usage_start_date=days[0],usage_end_date=days[2],dry_run=False,batch_size=1)
    finally:event.remove(schema,'before_cursor_execute',observe)
    assert not any(sql.startswith('DELETE FROM COST_BQ_EXPORT_SUMMARY_DAILY') for sql in statements)


def test_source_rejects_unregistered_business_write_and_false_eof(schema,monkeypatch):
    from cost_insight.jobs import state_store
    from cost_insight.jobs.resource_current_sources import SourceEngine
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    source=SourceEngine(schema,'S')
    with source.begin() as c:state_store.mark_job_started(c,'unit-source',{})
    with pytest.raises(current.CurrentConflict,match='before fixed manifest'), source.begin() as c:
        c.execute(text('DELETE FROM cost_bq_export_summary_daily WHERE 1=1'))
    with pytest.raises(current.CurrentConflict,match='fixed manifest/full frozen input EOF'), source.begin() as c:
        state_store.mark_job_succeeded(c,'unit-source',{})
    w=current.window('aws',ACCOUNT,date(2026,12,1))
    source.register([w],scope={'unit':'fixed manifest'})
    with pytest.raises(current.CurrentConflict,match='only one immutable'):
        source.register([w],scope={'unit':'another scope'})
    with pytest.raises(current.CurrentConflict,match='full frozen input EOF'), source.begin() as c:
        state_store.mark_job_succeeded(c,'unit-source',{})
    with schema.connect() as c:
        assert current.load(c,w)['inputs']['S']['status']=='running'
        assert state_store.get_job_state(c,'unit-source').last_status=='running'


def test_source_secondary_recovery_failure_preserves_original_and_unresolved_fence(schema,monkeypatch):
    from cost_insight.jobs.resource_current_sources import SourceEngine
    source=SourceEngine(schema,'S')
    w=current.window('gcp',ACCOUNT,date(2026,12,1))
    source.register([w],scope={'unit':'fixed synthetic recovery'})
    def secondary(*args,**kwargs):
        raise OSError('synthetic recovery bookkeeping failure')
    monkeypatch.setattr(current,'fail_input',secondary)
    original=ValueError('original synthetic source failure')
    with pytest.raises(current.UnknownCommit) as raised, source.begin():
        raise original
    assert raised.value.__cause__ is original
    with schema.connect() as c:
        slot=current.load(c,w)['inputs']['S']
        assert slot['owner']==source.owner and slot['status']=='running'
        assert current.load(c,w)['writer']['phase']=='idle'


def test_f4_stale_domain_attempt_checkpoint_cannot_overwrite_successor(schema,monkeypatch):
    from cost_insight.jobs import state_store
    from cost_insight.jobs.resource_current_sources import SourceEngine
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    w=current.window('aws',ACCOUNT,date(2026,12,1));ready(schema,w)
    first=SourceEngine(schema,'A');first.register([w],scope={'unit':'first'})
    with first.begin() as c:state_store.mark_job_started(c,'unit-attribution',{'position':1})
    summary=current.begin_input(schema,[w],'S',scope={'unit':'second summary'},owner='S2')
    current.finish_input(schema,summary,eof=True,proof={'unit_controller_fixture':True})
    second=SourceEngine(schema,'A');second.register([w],scope={'unit':'second'})
    watermark={'position':2}
    with second.begin() as c:state_store.mark_job_started(c,'unit-attribution',watermark)
    with first.begin() as c:state_store.checkpoint_job_watermark(c,'unit-attribution',{'position':1})
    with schema.connect() as c:
        assert state_store.get_job_state(c,'unit-attribution').watermark==watermark
        assert current.load(c,w)['inputs']['A']['owner']==second.owner
