"""Read-only account/day checkpoints; no importer state or production services."""
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event, text

from ci_dashboard.common.config import CostFreshnessSettings
from ci_dashboard.jobs.cost_latest_integrity import run_latest_cost_checks

NOW = datetime(2026, 12, 28, 1, 10, tzinfo=UTC)
SETTINGS = CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8')


@pytest.fixture
def engine():
    db = create_engine('sqlite://')
    with db.begin() as c:
        c.exec_driver_sql('''CREATE TABLE cost_sources (vendor TEXT, account_id TEXT,
            is_active INTEGER DEFAULT 1, source_schema_version TEXT, source_table TEXT,
            billing_cutover_usage_date DATE)''')
        for table in ('cost_bq_export_summary_daily', 'cost_attribution_daily',
                      'cost_resource_serving_current_daily'):
            c.exec_driver_sql(f'''CREATE TABLE {table} (vendor TEXT, account_id TEXT,
                usage_date DATE, currency TEXT, list_cost NUMERIC, net_cost NUMERIC,
                sku_name TEXT DEFAULT '', source_row_hash TEXT,
                source_summary_row_hash TEXT, source_schema_version TEXT,
                export_partition_date DATE)''')
        c.exec_driver_sql('''CREATE TABLE cost_resource_serving_current_essd_disk (
            vendor TEXT, account_id TEXT, usage_date DATE, allocation_fingerprint TEXT,
            currency TEXT)''')
        c.exec_driver_sql('''CREATE TABLE cost_resource_serving_current_essd_member (
            vendor TEXT, account_id TEXT, usage_date DATE, allocation_fingerprint TEXT,
            currency TEXT, list_cost NUMERIC, net_cost NUMERIC)''')
    yield db
    db.dispose()


def register(db, vendor='aws', account='946646677266', profile='aws_split_cost_v1', **kwargs):
    values = dict(vendor=vendor, account=account, profile=profile,
                  source_table='pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost',
                  cutover=None)
    values.update(kwargs)
    with db.begin() as c:
        c.execute(text('''INSERT INTO cost_sources (vendor,account_id,source_schema_version,
            source_table,billing_cutover_usage_date) VALUES
            (:vendor,:account,:profile,:source_table,:cutover)'''), values)


def fact(db, table, *, vendor='aws', account='946646677266', day='2026-12-26',
         amount='100', net='50', currency='USD', sku='', export=None):
    with db.begin() as c:
        c.execute(text(f'''INSERT INTO {table}
            (vendor,account_id,usage_date,currency,list_cost,net_cost,sku_name,export_partition_date)
            VALUES (:vendor,:account,:day,:currency,:amount,:net,:sku,:export)'''),
            dict(vendor=vendor, account=account, day=day, currency=currency,
                 amount=amount, net=net, sku=sku, export=export or day))


def seed_day(db, **kwargs):
    for table in ('cost_bq_export_summary_daily', 'cost_attribution_daily',
                  'cost_resource_serving_current_daily'):
        fact(db, table, **kwargs)


def run(db):
    return run_latest_cost_checks(db, SETTINGS, now=NOW)


def test_checks_each_scheduled_day_not_just_latest_imported(engine):
    register(engine)
    seed_day(engine)
    seed_day(engine, day='2026-12-25')
    results = run(engine)
    assert [r.latest_day for r in results] == [date(2026, 12, 26), date(2026, 12, 25), date(2026, 12, 24)]
    assert [r.cp1 for r in results] == ['正常', '正常', '目标日数据缺失']
    assert [r.cp3 for r in results[:2]] == ['正常', '正常']


def test_cp1_uses_displayed_overview_not_summary_watermark(engine):
    register(engine)
    seed_day(engine)
    with engine.begin() as c:
        c.exec_driver_sql('DELETE FROM cost_attribution_daily')
    assert run(engine)[0].cp1 == '目标日数据缺失'


def test_cp3_scans_actual_current_rows_and_uses_cent_tolerance(engine):
    register(engine)
    seed_day(engine)
    with engine.begin() as c:
        c.exec_driver_sql("UPDATE cost_resource_serving_current_daily SET list_cost=99.99")
    assert run(engine)[0].cp3 == '正常'
    with engine.begin() as c:
        c.exec_driver_sql("UPDATE cost_resource_serving_current_daily SET list_cost=99.989")
    assert '差额(总览-明细)=+0.011 USD' in run(engine)[0].cp3


def test_null_money_is_unknown_not_zero_or_difference(engine):
    value = None
    register(engine)
    seed_day(engine, amount='0')
    with engine.begin() as c:
        c.execute(text('UPDATE cost_resource_serving_current_daily SET list_cost=:value'), {'value': value})
    result = run(engine)[0]
    assert result.cp1 == '正常'
    assert '无法确认' in result.cp3
    assert '差额' not in result.cp3


def test_currency_mismatch_is_not_a_monetary_difference(engine):
    register(engine)
    seed_day(engine)
    with engine.begin() as c:
        c.exec_driver_sql("UPDATE cost_resource_serving_current_daily SET currency='CNY'")
    result = run(engine)[0]
    assert '币种' in result.cp3 and '差额' not in result.cp3


def test_public_checks_list_only_and_target_t4_in_shanghai(engine):
    register(engine, vendor='gcp', account='qa-infra-dev', profile='pub_ci_qa_usd_v1',
             source_table='warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.gcp_resource_daily_cost',
             cutover='2026-12-01')
    seed_day(engine, vendor='gcp', account='qa-infra-dev', day='2026-12-24', net=None)
    result = run_latest_cost_checks(engine, SETTINGS,
        now=datetime(2026, 12, 27, 17, 10, tzinfo=UTC))[0]
    assert result.latest_day == date(2026, 12, 24)
    assert result.cp3 == '正常' and result.overview == {'USD': {'list_cost': Decimal('100')}}


def test_tencent_essd_sums_fingerprint_members_before_joining_disks(engine):
    register(engine, vendor='tencent', account='100050658403', profile=None)
    seed_day(engine, vendor='tencent', account='100050658403', day='2026-12-24',
             currency='CNY', amount='5', net='2')
    # Two disks share one vector, two members total 7/3 per disk. Total detail=19/8.
    with engine.begin() as c:
        c.exec_driver_sql("UPDATE cost_attribution_daily SET list_cost=19,net_cost=8")
        for _ in range(2):
            c.exec_driver_sql("INSERT INTO cost_resource_serving_current_essd_disk VALUES ('tencent','100050658403','2026-12-24','fp','CNY')")
        for amount, net in ((3, 1), (4, 2)):
            c.execute(text("INSERT INTO cost_resource_serving_current_essd_member VALUES ('tencent','100050658403','2026-12-24','fp','CNY',:a,:n)"), {'a': amount, 'n': net})
    result = run(engine)[0]
    assert result.cp3 == '正常'
    assert result.overview == {'CNY': {'list_cost': Decimal('19'), 'net_cost': Decimal('8')}}


@pytest.mark.parametrize('other_vendor,other_account,other_day', [
    ('tencent', '100050658403', '2026-12-23'),
    ('tencent', 'other-account', '2026-12-24'),
    ('other-vendor', '100050658403', '2026-12-24'),
])
def test_essd_other_scope_cannot_poison_target_day(engine, other_vendor, other_account, other_day):
    register(engine, vendor='tencent', account='100050658403', profile=None)
    seed_day(engine, vendor='tencent', account='100050658403', day='2026-12-24',
             currency='CNY', amount='5', net='2')
    with engine.begin() as c:
        c.exec_driver_sql('UPDATE cost_attribution_daily SET list_cost=12,net_cost=5')
        c.exec_driver_sql("INSERT INTO cost_resource_serving_current_essd_disk VALUES ('tencent','100050658403','2026-12-24','fp','CNY')")
        c.exec_driver_sql("INSERT INTO cost_resource_serving_current_essd_member VALUES ('tencent','100050658403','2026-12-24','fp','CNY',7,3)")
    assert run(engine)[0].cp3 == '正常'
    with engine.begin() as c:
        params = dict(vendor=other_vendor, account=other_account, day=other_day)
        c.execute(text('''INSERT INTO cost_resource_serving_current_essd_disk
            VALUES (:vendor,:account,:day,'fp','CNY')'''), params)
        c.execute(text('''INSERT INTO cost_resource_serving_current_essd_member
            VALUES (:vendor,:account,:day,'fp','CNY',7,3)'''), params)
    result = run(engine)[0]
    assert result.latest_day == date(2026, 12, 24)
    assert result.cp3 == '正常'


@pytest.mark.parametrize('missing', ['member', 'list_cost', 'net_cost'])
def test_essd_target_day_missing_member_or_amount_still_fails(engine, missing):
    register(engine, vendor='tencent', account='100050658403', profile=None)
    seed_day(engine, vendor='tencent', account='100050658403', day='2026-12-24',
             currency='CNY', amount='5', net='2')
    with engine.begin() as c:
        c.exec_driver_sql('UPDATE cost_attribution_daily SET list_cost=12,net_cost=5')
        c.exec_driver_sql("INSERT INTO cost_resource_serving_current_essd_disk VALUES ('tencent','100050658403','2026-12-24','fp','CNY')")
        # An older complete vector cannot fill a target-day gap with the same fingerprint.
        c.exec_driver_sql("INSERT INTO cost_resource_serving_current_essd_member VALUES ('tencent','100050658403','2026-12-23','fp','CNY',7,3)")
        if missing != 'member':
            c.exec_driver_sql("INSERT INTO cost_resource_serving_current_essd_member VALUES ('tencent','100050658403','2026-12-24','fp','CNY',7,3)")
            c.exec_driver_sql(f'''UPDATE cost_resource_serving_current_essd_member SET {missing}=NULL
                WHERE usage_date='2026-12-24' ''')
    result = run(engine)[0]
    assert result.cp1 == '正常' and result.passed is False
    assert '分配成员缺失(NULL)' in result.cp3 and '差额' not in result.cp3


def test_one_account_query_failure_does_not_hide_siblings_or_days(engine):
    register(engine)
    register(engine, vendor='tencent', account='100050658403', profile=None)
    seed_day(engine, vendor='tencent', account='100050658403', day='2026-12-24', currency='CNY')
    def fail(conn, cursor, statement, params, context, many):
        if 'cost_attribution_daily' in statement and '946646677266' in params:
            raise RuntimeError('private SQL diagnostic')
    event.listen(engine, 'before_cursor_execute', fail)
    results = run(engine)
    assert len(results) == 6
    assert results[3].cp3 == '正常'
    assert all('private' not in r.brief() for r in results)


def test_empty_registry_is_unknown_not_success(engine):
    result = run(engine)[0]
    assert result.vendor == 'registry' and result.passed is False
    assert '无法确认' in result.cp1


def test_local_query_timeout_is_unknown_not_zero_or_amount_difference(engine):
    register(engine)
    seed_day(engine)
    def timeout(conn, cursor, statement, params, context, many):
        if 'cost_attribution_daily' in statement:
            raise TimeoutError('local query timed out')
    event.listen(engine, 'before_cursor_execute', timeout)
    results = run(engine)
    assert all('查询超时' in r.cp3 and '差额' not in r.cp3 for r in results)


def test_disabled_does_not_read_registry():
    assert run_latest_cost_checks(object(), CostFreshnessSettings()) == []
