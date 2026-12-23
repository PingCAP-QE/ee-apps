"""Offline public source/attribution paths with synthetic provider boundaries.

No provider client, cloud/shared DB, browser or internal successful return mock.
"""
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import text

from cost_insight.common.config import (
    TENCENT_CI_SOURCE,
    AlibabaBillingSettings,
    AwsBillingSettings,
    AzureBillingSettings,
    GcpBillingSettings,
    TencentBillingSettings,
)
from cost_insight.jobs import resource_current as p
from cost_insight.jobs.refresh_attribution_daily import (
    CostAttributionSource,
    run_refresh_cost_attribution_from_summary,
)
from cost_insight.jobs.sync_aws_billing_summary import (
    AWS_CUR_LEGACY_SCHEMA_VERSION,
    AWS_SPLIT_COST_SCHEMA_VERSION,
    AwsBillingSource,
    run_sync_aws_billing_summary,
)
from cost_insight.jobs.sync_aws_unmatched_resources import run_sync_aws_unmatched_resources
from cost_insight.jobs.sync_azure_billing_summary import run_sync_azure_billing_summary
from cost_insight.jobs.sync_gcp_billing_summary import run_sync_billing_summary
from cost_insight.jobs.sync_gcp_unmatched_resources import run_sync_gcp_unmatched_resources
from test_resource_current_review_regressions import ACCOUNT, full_attribution_schema
from test_resource_current_review_regressions import schema as source_schema

schema=source_schema
DAY=date(2026,12,1)


def payload(vendor):
    return [{'vendor': vendor,'account_id': ACCOUNT,'billing_account_id': 'synthetic-billing',
        'export_partition_date': str(DAY),'usage_date': str(DAY),'currency': 'USD','service_name': 'compute','sku_name': 'instance',
        'usage_type': 'Usage','resource_name': name,'summary_resource_name': name,'resource_id': name,
        'list_cost': str(amount),'effective_cost': str(amount),'credit_amount': '0','net_cost': str(amount)}
        for name,amount in [('B',25),('C',5)]]


@pytest.mark.parametrize('variant,failure',
    [(v, None) for v in ('gcp', 'alibaba', 'azure', 'aws-legacy', 'aws-split')]
    + [(v, f) for v in ('gcp', 'aws-split') for f in ('source', 'attribution', 'protected', 'publication')])
def test_actual_source_a_native_repeat_and_profile_obligations(schema,monkeypatch,variant,failure):
    full_attribution_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    vendor='aws' if variant.startswith('aws') else variant
    rows=payload(vendor)
    source=None
    if vendor=='aws':
        profile=AWS_SPLIT_COST_SCHEMA_VERSION if variant=='aws-split' else AWS_CUR_LEGACY_SCHEMA_VERSION
        source=AwsBillingSource(account_id=ACCOUNT,billing_table='synthetic.aws.billing',schema_version=profile)
        rows=[{**row,'source_schema_version':profile} for row in rows]
    def summary():
        options={'export_partition_start': DAY,'export_partition_end': DAY,'fetch_rows': lambda **_:iter(rows)}
        if vendor=='aws':
            return run_sync_aws_billing_summary(schema,settings=AwsBillingSettings(account_id=ACCOUNT),account_id=ACCOUNT,source=source,**options)
        if vendor=='azure':
            return run_sync_azure_billing_summary(schema,settings=AzureBillingSettings(billing_table='synthetic.azure.billing'),account_id=ACCOUNT,**options)
        cls=GcpBillingSettings if vendor=='gcp' else AlibabaBillingSettings
        return run_sync_billing_summary(schema,settings=cls(account_id=ACCOUNT,billing_table='synthetic.common.billing'),vendor=vendor,
            job_name='sync_'+vendor+'_billing_summary',**options)
    def attribute():
        return run_refresh_cost_attribution_from_summary(schema,source=CostAttributionSource(vendor,ACCOUNT,
            source.schema_version if source else None),start_date=DAY,end_date=DAY,
            tcms_allocation_table='resource_allocation' if vendor in ('aws','azure') else None)
    def detail():
        job=run_sync_aws_unmatched_resources if vendor=='aws' else run_sync_gcp_unmatched_resources
        settings=AwsBillingSettings(account_id=ACCOUNT) if vendor=='aws' else GcpBillingSettings(account_id=ACCOUNT)
        return job(schema,settings=settings,usage_start_date=DAY,usage_end_date=DAY,
            fetch_rows=lambda **_:iter(rows),**({'source':source,'account_id':ACCOUNT} if vendor=='aws' else {}))
    w=p.window(vendor,ACCOUNT,DAY)
    summary()
    if failure:
        if failure=='attribution':
            attempt=p.begin_input(schema,[w],'A',scope={'whole':w},owner='failed-a')
            p.fail_input(schema,attempt)
        elif failure=='protected':
            with schema.begin() as c:
                state=p.lock(c,w)
                state['writer']['phase']='rolled_back'
                p.save(c,state)
        elif failure=='publication':
            detail()
            attribute()
        if failure == 'publication' and vendor == 'aws':
            rows = [{**row, 'resource_name': row['resource_name']+'-changed'} for row in rows]
        if failure in ('source','publication'):
            table='cost_unmatched_resource_daily' if failure=='source' else p.DAILY
            with schema.begin() as c:
                c.exec_driver_sql(f"CREATE TRIGGER fail_detail BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT,'real SQL failure'); END")
        with pytest.raises(p.CurrentConflict):
            detail()
        with schema.connect() as c:
            assert c.execute(text('SELECT COUNT(*) FROM '+p.PUBLICATION)).scalar_one()==0
            with pytest.raises(p.CurrentConflict):
                p.verify_certificate(c,w)
        return
    if vendor in ('aws','gcp'):
        detail()
        with schema.connect() as c:
            assert p.load(c,w)['inputs']['D']['status']=='complete'
            assert c.execute(text('SELECT COUNT(*) FROM '+p.PUBLICATION)).scalar_one()==0
    else:
        with schema.connect() as c:
            assert p.load(c,w)['inputs']['D']['status']=='not_applicable'
            assert p.load(c,w)['inputs']['D']['profile']['evidence']['entrypoint']
    for _ in range(2):
        attribute()
    with schema.connect() as c:
        certificate=p.verify_certificate(c,w)
        assert certificate['output_row_count']==2 and certificate['total_list_cost']==30
        assert c.execute(text(f'SELECT resource_name,list_cost FROM {p.DAILY} ORDER BY resource_name')).all()==[('B',25),('C',5)]
    if vendor in ('aws','gcp'):
        detail()
        with schema.connect() as c:
            refreshed=p.verify_certificate(c,w)
            assert (refreshed['refresh_epoch'] == certificate['refresh_epoch'] if vendor == 'aws'
                    else refreshed['refresh_epoch'] > certificate['refresh_epoch'])
            assert refreshed['output_row_count']==2 and refreshed['total_list_cost']==30


def test_real_gcp_authoritative_empty_summary_yields_zero_without_raw_detail_gc(schema,monkeypatch):
    full_attribution_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    settings=GcpBillingSettings(account_id=ACCOUNT,billing_table='synthetic.gcp.billing')
    w=p.window('gcp',ACCOUNT,DAY)
    for rows in (payload('gcp'),[]):
        run_sync_billing_summary(schema,settings=settings,vendor='gcp',job_name='sync_gcp_billing_summary',
            export_partition_start=DAY,export_partition_end=DAY,replace_existing_partitions=True,
            replacement_usage_start_date=DAY,replacement_usage_end_date=DAY,fetch_rows=lambda rows=rows,**_:iter(rows))
        run_sync_gcp_unmatched_resources(schema,settings=settings,usage_start_date=DAY,usage_end_date=DAY,
            export_partition_start=DAY,export_partition_end=DAY,fetch_rows=lambda rows=rows,**_:iter(rows))
        run_refresh_cost_attribution_from_summary(schema,source=CostAttributionSource('gcp',ACCOUNT),start_date=DAY,end_date=DAY)
    with schema.connect() as c:
        cert=p.verify_certificate(c,w)
        assert cert['output_row_count']==0 and cert['source_row_count']==0 and cert['total_list_cost']==0
        assert c.execute(text(f'SELECT COUNT(*) FROM {p.DAILY}')).scalar_one()==0
        assert c.execute(text('SELECT COUNT(*) FROM cost_bq_export_summary_daily')).scalar_one()==0
        # Existing D ingestion is upsert/retention, not raw-source GC. Old raw
        # detail is harmless without matching current attribution; do not change
        # source retention merely to make the current zero test pass.
        assert c.execute(text('SELECT COUNT(*) FROM cost_unmatched_resource_daily')).scalar_one()==2


def test_low_level_native_bypass_rejected_but_shadow_write_does_not_touch_formal_control(schema,monkeypatch):
    from cost_insight.jobs.sync_gcp_billing_summary import (
        _normalize_summary_row,
        write_summary_rows,
    )
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    normalized=[_normalize_summary_row(row) for row in payload('gcp')]
    with pytest.raises(p.CurrentConflict,match='fixed current input scope'):
        write_summary_rows(schema,normalized,dry_run=False)
    with schema.begin() as c:
        c.execute(text('CREATE TABLE cost_summary_shadow AS SELECT * FROM cost_bq_export_summary_daily WHERE 0'))
        c.execute(text('CREATE UNIQUE INDEX shadow_source ON cost_summary_shadow(vendor,account_id,export_partition_date,source_row_hash)'))
    write_summary_rows(schema,normalized,dry_run=False,target_table='cost_summary_shadow')
    with schema.connect() as c:
        assert c.execute(text('SELECT COUNT(*) FROM cost_summary_shadow')).scalar_one()==2
        assert c.execute(text('SELECT COUNT(*) FROM cost_bq_export_summary_daily')).scalar_one()==0
        assert c.execute(text('SELECT COUNT(*) FROM cost_job_state')).scalar_one()==0


def test_actual_tencent_billday_and_ci_allocator_complete_no_detail_profile(schema,monkeypatch):
    from cost_insight.jobs.allocate_tencent_ci_cost import run_allocate_tencent_ci_cost
    from cost_insight.jobs.sync_tencent_billing_summary import run_sync_tencent_billing_summary
    from cost_insight.sources.tencent_billing import TencentBillPage
    from test_sync_tencent_billing_summary import _detail
    full_attribution_schema(schema)
    with schema.begin() as c:
        c.execute(text('ALTER TABLE roster_employees ADD COLUMN is_active INTEGER DEFAULT 1'))
        c.execute(text('CREATE TABLE ci_l1_builds(start_time TEXT,completion_time TEXT,cloud_phase TEXT,author TEXT,org TEXT,repo TEXT,run_seconds NUMERIC,total_seconds NUMERIC)'))
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE','new')
    account=TENCENT_CI_SOURCE[1]
    item=_detail(1,day=str(DAY),cost='1.5')
    result=run_sync_tencent_billing_summary(schema,settings=TencentBillingSettings(account_id=account,page_size=2),
        bill_day_start=DAY,bill_day_end=DAY,now=datetime(2026,12,2,tzinfo=UTC),
        fetch_page=lambda **_:TencentBillPage((item,),1,None),
        fetch_month_summary=lambda **_:pytest.fail('unexpected month source call'),sleep=lambda _:None)
    assert result.bill_days_completed==(DAY,)
    run_allocate_tencent_ci_cost(schema,start_date=DAY,end_date=DAY)
    run_allocate_tencent_ci_cost(schema,start_date=DAY,end_date=DAY)
    with schema.connect() as c:
        w=p.window('tencent',account,DAY)
        cert=p.verify_certificate(c,w)
        assert cert['currency']=='CNY'
        assert cert['total_list_cost']==2
        assert p.load(c,w)['inputs']['D']['status']=='not_applicable'
        assert c.execute(text(f'SELECT SUM(list_cost),SUM(net_cost) FROM {p.DAILY}')).one()==(2,1.5)
