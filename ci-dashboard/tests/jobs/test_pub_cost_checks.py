from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, text

from ci_dashboard.common.config import CostFreshnessSettings
from ci_dashboard.jobs.cost_source_freshness import run_cost_source_checks
from ci_dashboard.jobs.cost_latest_integrity import run_latest_cost_checks


APPROVED_ACCOUNTS = [
    ('gcp', 'pingcap-testing-account'), ('gcp', 'qa-infra-dev'),
    ('gcp', 'gcp-qa-system-testing-dev'), ('gcp', 'qa-kernel-test'),
    ('gcp', 'gcp-qa-dbaas-dev'), ('aws', '131464424160'), ('aws', '296171618728'),
    ('aws', '380838443567'), ('aws', '676546228356'), ('aws', '986330900858'),
    ('azure', 'aaa5414d-7537-4e24-99bd-a7a841221810'),
    ('azure', 'abd27163-b965-4217-8cba-2a4c799579fe'), ('alibaba', '5028760335873601'),
]


def test_dashboard_public_allowlist_is_exactly_thirteen_approved_accounts():
    from ci_dashboard.jobs.cost_source_freshness import _PUB_ACCOUNTS

    assert {(v, a) for v, accounts in _PUB_ACCOUNTS.items() for a in accounts} == set(APPROVED_ACCOUNTS)


@pytest.mark.parametrize('vendor,account', APPROVED_ACCOUNTS)
def test_actual_freshness_dispatches_only_exact_public_view(vendor, account):
    db=create_engine('sqlite://')
    with db.begin() as c:
        c.exec_driver_sql('CREATE TABLE cost_sources(vendor TEXT,account_id TEXT,display_name TEXT,'
            'is_active INTEGER,source_schema_version TEXT,source_available_from DATE,'
            'source_table TEXT,billing_cutover_usage_date DATE)')
        c.execute(text("INSERT INTO cost_sources VALUES(:v,:a,'fixture',1,'pub_ci_qa_usd_v1',"
            "'2026-01-01',:table,'2026-12-01')"),
            {'v':vendor,'a':account,'table':f'warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.{vendor}_resource_daily_cost'})
        for table in ('cost_bq_export_summary_daily','cost_attribution_daily'):
            c.exec_driver_sql(f'CREATE TABLE {table}(vendor TEXT,account_id TEXT,usage_date DATE)')
            c.execute(text(f"INSERT INTO {table} VALUES(:v,:a,'2026-12-11')"),{'v':vendor,'a':account})
    client=Mock()
    client.query.side_effect=[SimpleNamespace(total_bytes_processed=100),
        SimpleNamespace(result=Mock(return_value=[{'account_id':account,
            'source_latest':date(2026,12,11),'eligible_latest':date(2026,12,11)}]))]
    results=run_cost_source_checks(db,CostFreshnessSettings(enabled=True,project='warehouse-f80fbbe8e8'),
                                   client=client,today=date(2026,12,15))
    assert results[0].status=='ok'
    for call in client.query.call_args_list:
        sql=call.args[0]
        assert f'pub_ci_qa_cloud_cost.{vendor}_resource_daily_cost' in sql
        assert 'raw_' not in sql and '.mart_' not in sql
        assert "usage_date >= DATE '2026-12-01'" in sql
        if vendor=='aws':
            assert 'tag_used_by' in sql and 'prod-us-west-2-f04' in sql
        assert call.kwargs['location']=='us-west1'


@pytest.mark.parametrize('pollution', [None, 'net_zero', 'old_pointer', 'pending', 'mixed_profile'])
def test_public_integrity_checks_nulls_lineage_and_exact_run_pointer(pollution):
    import json
    db=create_engine('sqlite://')
    with db.begin() as c:
        c.exec_driver_sql('CREATE TABLE cost_sources(vendor TEXT,account_id TEXT,is_active INTEGER,'
            'source_schema_version TEXT,source_available_from DATE,source_table TEXT,billing_cutover_usage_date DATE)')
        c.exec_driver_sql("INSERT INTO cost_sources VALUES('gcp','pingcap-testing-account',1,'pub_ci_qa_usd_v1',"
            "'2026-01-01','warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.gcp_resource_daily_cost','2026-12-01')")
        for table in ('cost_bq_export_summary_daily','cost_attribution_daily','cost_resource_serving_daily'):
            c.exec_driver_sql(f'CREATE TABLE {table}(vendor TEXT,account_id TEXT,usage_date DATE,currency TEXT,'
                'source_row_hash TEXT,source_summary_row_hash TEXT,source_schema_version TEXT,'
                'list_cost NUMERIC,effective_cost NUMERIC,credit_amount NUMERIC,net_cost NUMERIC,'
                'source_rows INTEGER,updated_at DATETIME,basis_key TEXT,materialization_version TEXT)')
            c.exec_driver_sql(f"INSERT INTO {table} VALUES('gcp','pingcap-testing-account','2026-12-11','USD',"
                "'hash','hash','pub_ci_qa_usd_v1',1.125,NULL,NULL,NULL,1,'2026-12-12','native','v1')")
        c.exec_driver_sql('CREATE TABLE cost_resource_serving_publication(vendor TEXT,account_id TEXT,'
            'usage_date DATE,basis_key TEXT,active_materialization_version TEXT,currency TEXT,'
            'source_row_count INTEGER,total_list_cost NUMERIC,published_at DATETIME)')
        c.exec_driver_sql("INSERT INTO cost_resource_serving_publication VALUES('gcp','pingcap-testing-account',"
            "'2026-12-11','native','v1','USD',1,1.125,'2026-12-12')")
        c.exec_driver_sql('CREATE TABLE cost_job_state(job_name TEXT,watermark_json TEXT,last_status TEXT)')
        c.execute(text('INSERT INTO cost_job_state VALUES(:name,:wm,\'succeeded\')'),
            {'name':'pub_billing:gcp:pingcap-testing-account:2026-12-11',
             'wm':json.dumps({'profile':'pub_ci_qa_usd_v1','stage':'complete','input_digest':'input',
                              'binding_digest':'binding','materialization_version':'v1'})})
        if pollution=='net_zero':
            c.exec_driver_sql('UPDATE cost_attribution_daily SET net_cost=0')
        elif pollution=='old_pointer':
            c.exec_driver_sql("UPDATE cost_resource_serving_publication SET active_materialization_version='old'")
        elif pollution=='pending':
            c.exec_driver_sql("INSERT INTO cost_job_state VALUES('daily_attribution:gcp:pingcap-testing-account:2026-12-11','{}','pending')")
        elif pollution=='mixed_profile':
            c.exec_driver_sql('UPDATE cost_bq_export_summary_daily SET source_schema_version=NULL')
    result=run_latest_cost_checks(db,CostFreshnessSettings(enabled=True,project='warehouse-f80fbbe8e8'),
        now=datetime(2026,12,15,tzinfo=UTC),jobs_reader=lambda:[])[0]
    assert result.status==('ok' if pollution is None else 'inconsistent'), result


@pytest.fixture
def mixed_registry():
    import json

    db = create_engine('sqlite://')
    with db.begin() as c:
        c.exec_driver_sql('CREATE TABLE cost_sources(vendor TEXT,account_id TEXT,is_active INTEGER,'
            'source_schema_version TEXT,source_available_from DATE,source_table TEXT,billing_cutover_usage_date DATE)')
        for table in ('cost_bq_export_summary_daily', 'cost_attribution_daily', 'cost_resource_serving_daily'):
            c.exec_driver_sql(f'CREATE TABLE {table}(vendor TEXT,account_id TEXT,usage_date DATE,currency TEXT,'
                'source_row_hash TEXT,source_summary_row_hash TEXT,source_schema_version TEXT,'
                'list_cost NUMERIC,effective_cost NUMERIC,credit_amount NUMERIC,net_cost NUMERIC,'
                'source_rows INTEGER,updated_at DATETIME,basis_key TEXT,materialization_version TEXT,'
                'vendor_tags_json TEXT,sku_name TEXT)')
        c.exec_driver_sql('CREATE TABLE cost_resource_serving_publication(vendor TEXT,account_id TEXT,'
            'usage_date DATE,basis_key TEXT,active_materialization_version TEXT,currency TEXT,'
            'source_row_count INTEGER,total_list_cost NUMERIC,published_at DATETIME)')
        c.exec_driver_sql('CREATE TABLE cost_job_state(job_name TEXT,watermark_json TEXT,last_status TEXT)')
        for vendor, account in [*APPROVED_ACCOUNTS, ('aws', '946646677266'), ('tencent', '100050658403')]:
            public = (vendor, account) in APPROVED_ACCOUNTS
            profile = 'pub_ci_qa_usd_v1' if public else 'aws_split_cost_v1' if vendor == 'aws' else None
            table = (f'warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.{vendor}_resource_daily_cost' if public else
                'pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost' if vendor == 'aws' else 'api')
            c.execute(text("INSERT INTO cost_sources VALUES(:v,:a,1,:profile,'2026-01-01',:table,:cutover)"),
                {'v': vendor, 'a': account, 'profile': profile, 'table': table,
                 'cutover': '2026-12-01' if public else None})
            params = {'v': vendor, 'a': account, 'profile': profile, 'list': 1.125 if public else 12.5,
                'effective': None if public else 10, 'credit': None if public else -2.5,
                'net': None if public else 7.5, 'currency': 'CNY' if vendor == 'tencent' else 'USD',
                'tags': '{"usedby":"prod-us-west-2-f04"}' if account == '380838443567' else '{}'}
            for facts in ('cost_bq_export_summary_daily', 'cost_attribution_daily', 'cost_resource_serving_daily'):
                c.execute(text(f"INSERT INTO {facts} VALUES(:v,:a,'2026-12-11',:currency,'hash','hash',"
                    ":profile,:list,:effective,:credit,:net,1,'2026-12-12','native','v1',:tags,'CPU')"), params)
            c.execute(text("INSERT INTO cost_resource_serving_publication VALUES(:v,:a,'2026-12-11',"
                "'native','v1',:currency,1,:list,'2026-12-12')"), params)
            if public:
                c.execute(text("INSERT INTO cost_job_state VALUES(:name,:wm,'succeeded')"),
                    {'name': f'pub_billing:{vendor}:{account}:2026-12-11',
                     'wm': json.dumps({'profile': profile, 'stage': 'complete', 'input_digest': 'input',
                         'binding_digest': 'binding', 'materialization_version': 'v1'})})
        c.exec_driver_sql("INSERT INTO cost_job_state VALUES('sync_aws_billing_summary:aws:946646677266',"
            "'{\"export_partition_date\":\"2026-12-12\"}','succeeded')")
    yield db
    db.dispose()


def test_mixed_registry_routes_thirteen_public_and_7266_legacy_without_split_reader(mixed_registry):
    calls = []
    def query(sql, *, job_config, **kwargs):
        accounts = next(p.values for p in job_config.query_parameters if p.name == 'accounts')
        calls.append((sql, accounts, job_config.dry_run))
        if job_config.dry_run:
            return SimpleNamespace(total_bytes_processed=100)
        return SimpleNamespace(result=lambda **kw: [
            {'account_id': a, 'source_latest': date(2026, 12, 11), 'eligible_latest': date(2026, 12, 11)}
            for a in accounts])
    results = run_cost_source_checks(mixed_registry,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=SimpleNamespace(query=query), today=date(2026, 12, 15))
    indexed = {(r.vendor, r.account_id): r for r in results}
    assert len(results) == 15
    assert all(indexed[key].status == 'ok' for key in APPROVED_ACCOUNTS)
    split = indexed['aws', '946646677266']
    assert split.status == 'scope_unverified' and split.scope == 'accountwide_diagnostic_only'
    assert split.passed is None
    assert indexed['tencent', '100050658403'].status == 'non_bigquery'
    assert len(calls) == 10
    for sql, accounts, _ in calls:
        if '946646677266' in accounts:
            assert accounts == ['946646677266']
            assert '.mart_cloud_cost.aws_member_daily_cost' in sql
            assert 'pub_ci_qa' not in sql and 'split_cost' not in sql
        else:
            assert 'pub_ci_qa_cloud_cost.' in sql
            assert '946646677266' not in accounts
    latest = run_latest_cost_checks(mixed_registry,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        now=datetime(2026, 12, 15, tzinfo=UTC), jobs_reader=lambda: [])
    assert len(latest) == 15 and all(r.status == 'ok' for r in latest), latest
    with mixed_registry.connect() as c:
        amounts = c.execute(text("SELECT effective_cost,credit_amount,net_cost FROM cost_bq_export_summary_daily "
            "WHERE account_id='946646677266'")).one()
        assert tuple(amounts) == (10, -2.5, 7.5)


@pytest.mark.parametrize('operation,expected', [
    ('sync-warehouse-billing-summary', 'inconsistent'),
    ('sync-pub-ci-qa-billing', 'inconsistent'),
    ('sync-aws-billing-summary', 'processing'),
])
def test_legacy_7266_amount_anomaly_is_only_deferred_by_its_real_writer(mixed_registry, operation, expected):
    from test_cost_job_activity import writer

    with mixed_registry.begin() as c:
        c.exec_driver_sql("UPDATE cost_attribution_daily SET net_cost=7.25 WHERE account_id='946646677266'")
    args = [operation, '--account-id', '946646677266']
    if operation != 'sync-aws-billing-summary':
        args += ['--vendor', 'aws']
    else:
        args += ['--daily-attribution']
    if operation == 'sync-pub-ci-qa-billing':
        args += ['--usage-date', '2026-12-11', '--manifest', 'frozen.json', '--enable-pub-billing']
    job = writer(name='cost-insight-sync-aws', args=args)
    job['status']['startTime'] = '2026-12-15T00:00:00Z'
    result = next(r for r in run_latest_cost_checks(mixed_registry,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        now=datetime(2026, 12, 15, 0, 10, tzinfo=UTC), jobs_reader=lambda: [job])
        if r.account_id == '946646677266')
    assert result.status == expected and 'net_cost' in result.detail
    assert result.passed is (None if expected == 'processing' else False)


@pytest.mark.parametrize('gap,expected', [('attribution', 'missing_attribution'), ('stale', 'local_data_stale')])
def test_legacy_split_freshness_monitoring_still_alerts_on_local_gaps(mixed_registry, gap, expected):
    with mixed_registry.begin() as c:
        if gap == 'attribution':
            c.exec_driver_sql("DELETE FROM cost_attribution_daily WHERE account_id='946646677266'")
        else:
            for table in ('cost_bq_export_summary_daily', 'cost_attribution_daily'):
                c.exec_driver_sql(f"UPDATE {table} SET usage_date='2026-12-07' WHERE account_id='946646677266'")
    client = Mock()
    client.query.side_effect = [value for _ in range(5) for value in (
        SimpleNamespace(total_bytes_processed=100), SimpleNamespace(result=lambda **kw: []))]
    result = next(r for r in run_cost_source_checks(mixed_registry,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=client, today=date(2026, 12, 15)) if r.account_id == '946646677266')
    assert result.status == expected and result.passed is False
    assert result.scope == 'accountwide_diagnostic_only'


@pytest.mark.parametrize('checker', ['source', 'latest'])
def test_invalid_public_cutover_is_local_failure_without_hiding_legacy_monitoring(mixed_registry, checker):
    with mixed_registry.begin() as c:
        c.exec_driver_sql("UPDATE cost_sources SET billing_cutover_usage_date='0000-00-00' "
                         "WHERE account_id='131464424160'")
        c.exec_driver_sql("DELETE FROM cost_attribution_daily WHERE account_id='946646677266'")
    settings = CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8')
    if checker == 'source':
        def query(sql, *, job_config, **kwargs):
            return (SimpleNamespace(total_bytes_processed=100) if job_config.dry_run else
                    SimpleNamespace(result=lambda **kw: []))
        results = run_cost_source_checks(mixed_registry, settings,
            client=SimpleNamespace(query=query), today=date(2026, 12, 15))
    else:
        results = run_latest_cost_checks(mixed_registry, settings,
            now=datetime(2026, 12, 15, tzinfo=UTC), jobs_reader=lambda: [])
    indexed = {(r.vendor, r.account_id): r for r in results}
    assert len(results) == 15
    invalid = indexed['aws', '131464424160']
    assert invalid.status == 'invalid_registry' and invalid.passed is False
    assert '7266' not in invalid.brief()
    split = indexed['aws', '946646677266']
    assert split.status == ('missing_attribution' if checker == 'source' else 'inconsistent')
    assert split.passed is False


@pytest.mark.parametrize('excluded', [False, True])
def test_misconfigured_public_7266_is_failure_not_exclusion_or_processing(mixed_registry, excluded):
    from test_cost_job_activity import writer

    with mixed_registry.begin() as c:
        c.exec_driver_sql("UPDATE cost_sources SET source_schema_version='pub_ci_qa_usd_v1',"
            "source_table='warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.aws_resource_daily_cost',"
            "billing_cutover_usage_date='2026-12-01' WHERE account_id='946646677266'")
    settings = CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8',
        excluded_sources=['aws/946646677266'] if excluded else [])
    client = Mock()
    client.query.side_effect = RuntimeError('other source reads intentionally unavailable')
    result = next(r for r in run_cost_source_checks(mixed_registry, settings, client=client,
        today=date(2026, 12, 15)) if r.account_id == '946646677266')
    assert result.status == 'invalid_registry' and result.passed is False
    for call in client.query.call_args_list:
        assert '946646677266' not in next(p.values for p in call.kwargs['job_config'].query_parameters
                                         if p.name == 'accounts')
    job = writer(name='cost-insight-sync-pub-ci-qa-billing', args=['sync-pub-ci-qa-billing',
        '--vendor', 'aws', '--account-id', '946646677266', '--usage-date', '2026-12-11', '--enable-pub-billing'])
    job['status']['startTime'] = '2026-12-15T00:00:00Z'
    latest = next(r for r in run_latest_cost_checks(mixed_registry, settings,
        now=datetime(2026, 12, 15, 0, 10, tzinfo=UTC), jobs_reader=lambda: [job])
        if r.account_id == '946646677266')
    assert latest.status == 'invalid_registry' and latest.passed is False
