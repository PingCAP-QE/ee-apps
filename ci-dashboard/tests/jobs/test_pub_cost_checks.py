"""Public billing's approved account/table/USD scope, never alternate raw sources."""
from datetime import date

import pytest
from sqlalchemy import text

from ci_dashboard.jobs.cost_source_freshness import _PUB_ACCOUNTS, run_cost_source_checks
from test_cost_latest_integrity import SETTINGS, engine as engine, register, seed_day
from test_cost_source_freshness import BigQuery, source_day

ACCOUNTS = [
    ('gcp','pingcap-testing-account'), ('gcp','qa-infra-dev'),
    ('gcp','gcp-qa-system-testing-dev'), ('gcp','qa-kernel-test'), ('gcp','gcp-qa-dbaas-dev'),
    ('aws','131464424160'), ('aws','296171618728'), ('aws','380838443567'),
    ('aws','676546228356'), ('aws','986330900858'), ('alibaba','5028760335873601'),
    ('azure','aaa5414d-7537-4e24-99bd-a7a841221810'),
    ('azure','abd27163-b965-4217-8cba-2a4c799579fe'),
]


@pytest.mark.parametrize('vendor,account', ACCOUNTS)
def test_public_three_days_exact_table_and_row_rounded_usd_list(engine, vendor, account):
    register(engine, vendor=vendor, account=account, profile='pub_ci_qa_usd_v1',
        source_table=f'warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.{vendor}_resource_daily_cost',
        cutover='2026-12-01')
    for day in ('2026-12-22','2026-12-23','2026-12-24'):
        seed_day(engine, vendor=vendor, account=account, day=day, net=None)
    client = BigQuery([source_day(day) for day in ('2026-12-22','2026-12-23','2026-12-24')])
    results = run_cost_source_checks(engine, SETTINGS, today=date(2026,12,28), client=client)
    assert all(r.passed for r in results)
    sql, config, kwargs = client.calls[-1]
    assert f'pub_ci_qa_cloud_cost.{vendor}_resource_daily_cost' in sql
    assert 'SUM(ROUND(CAST(list_price_usd AS BIGNUMERIC),9))' in sql
    assert 'raw_' not in sql and kwargs['location'] == 'us-west1'
    params = {p.name: p.values if hasattr(p, 'values') else p.value for p in config.query_parameters}
    assert params['account'] == account and params['usage_start'] == date(2026,12,22)
    assert params['usage_end'] == date(2026,12,24)
    if account == '380838443567':
        assert "tag_used_by='prod-us-west-2-f04'" in sql


def test_masked_public_source_errors_without_raw_fallback_or_false_difference(engine):
    register(engine, vendor='gcp', account='qa-infra-dev', profile='pub_ci_qa_usd_v1',
        source_table='warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.gcp_resource_daily_cost',
        cutover='2026-12-01')
    seed_day(engine, vendor='gcp', account='qa-infra-dev', day='2026-12-24', net=None)
    client = BigQuery(error=PermissionError('masked column policy'))
    result = run_cost_source_checks(engine, SETTINGS, today=date(2026,12,28), client=client)[0]
    assert len(client.calls) == 1
    assert result.cp3 == '正常' and '无法确认' in result.cp2 and '差额' not in result.cp2


@pytest.mark.parametrize('field,value', [
    ('source_table','attacker.project.table'), ('billing_cutover_usage_date','2026-12-02'),
    ('account_id','unapproved'),
])
def test_invalid_public_registry_does_not_query_cloud(engine, field, value):
    register(engine, vendor='gcp', account='qa-infra-dev', profile='pub_ci_qa_usd_v1',
        source_table='warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.gcp_resource_daily_cost',
        cutover='2026-12-01')
    with engine.begin() as c:
        c.execute(text(f'UPDATE cost_sources SET {field}=:value'), {'value':value})
    client = BigQuery()
    results = run_cost_source_checks(engine, SETTINGS, today=date(2026,12,28), client=client)
    assert not client.calls and all('无法确认' in r.cp2 for r in results)


def test_public_discovers_cross_month_billing_periods_by_usage_day(engine):
    register(engine, vendor='gcp', account='qa-infra-dev', profile='pub_ci_qa_usd_v1',
        source_table='warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.gcp_resource_daily_cost', cutover='2026-12-01')
    seed_day(engine, vendor='gcp', account='qa-infra-dev', day='2026-12-24', net=None)
    client = BigQuery([source_day('2026-12-24')], periods=(date(2026,11,1), date(2027,1,1)))
    result = run_cost_source_checks(engine, SETTINGS, today=date(2026,12,28), client=client)[0]
    assert result.cp2 == '正常' and len(client.calls) == 4
    discovery = client.calls[1][0]
    assert 'GROUP BY billing_period' in discovery and 'billing_period BETWEEN' not in discovery
    params = {p.name: p for p in client.calls[3][1].query_parameters}
    assert params['billing_periods'].values == [date(2026,11,1), date(2027,1,1)]
    assert sum(call[1].maximum_bytes_billed for call in (client.calls[1], client.calls[3])) <= SETTINGS.maximum_bytes_billed


def test_all_public_identities_remain_explicit():
    assert {(vendor, account) for vendor, accounts in _PUB_ACCOUNTS.items() for account in accounts} == set(ACCOUNTS)
