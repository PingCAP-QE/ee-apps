"""External SDK seams are canned; local SQL runs against SQLite."""
import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from ci_dashboard.jobs.cost_source_freshness import run_cost_source_checks
from test_cost_latest_integrity import SETTINGS, engine as engine, register, seed_day

TODAY = date(2026, 12, 28)


@pytest.fixture(autouse=True)
def no_throttle_wait(monkeypatch):
    monkeypatch.setattr('ci_dashboard.jobs.cost_source_freshness.time.sleep', lambda seconds: None)


class BigQuery:
    def __init__(self, rows=(), error=None, estimate=100, periods=(date(2026, 12, 1),)):
        self.rows, self.error, self.estimate, self.periods = rows, error, estimate, periods
        self.calls = []

    def query(self, sql, *, job_config, **kwargs):
        self.calls.append((sql, job_config, kwargs))
        if self.error:
            raise self.error
        if job_config.dry_run:
            return SimpleNamespace(total_bytes_processed=self.estimate)
        rows = [dict(billing_period=period) for period in self.periods] if 'GROUP BY billing_period' in sql else self.rows
        return SimpleNamespace(result=lambda **kw: iter(rows))


def source_day(day='2026-12-26', amount='100'):
    return dict(usage_date=date.fromisoformat(day), currency='USD', n=1,
                list_cost=Decimal(amount) if amount is not None else None, list_cost_n=1 if amount else 0,
                net_cost=Decimal('50'), net_cost_n=1)


def test_aws7266_registered_split_cur_us_scope_and_three_day_amounts(engine):
    register(engine)
    for day in ('2026-12-24', '2026-12-25', '2026-12-26'):
        seed_day(engine, day=day)
    client = BigQuery([source_day(day) for day in ('2026-12-24', '2026-12-25', '2026-12-26')])
    results = run_cost_source_checks(engine, SETTINGS, today=TODAY, client=client)
    assert len(results) == 3 and all(r.passed for r in results)
    assert len(client.calls) == 2
    sql, config, kwargs = client.calls[1]
    assert 'ods_aws_946646677266_split_cost' in sql
    assert 'Usage' in sql and 'SavingsPlanCoveredUsage' in sql
    assert 'line_item_unblended_cost' in sql and 'split_line_item_split_cost' not in sql
    assert kwargs['location'] == 'US'
    assert kwargs['retry'] is None and kwargs['job_retry'] is None
    assert config.maximum_bytes_billed == SETTINGS.maximum_bytes_billed
    params = {p.name: p.value for p in config.query_parameters}
    assert params['usage_start'] == date(2026, 12, 24)
    assert params['usage_end'] == date(2026, 12, 26)


@pytest.mark.parametrize('estimate', [None, -1, 2147483649])
def test_bad_bq_estimate_is_error_without_real_query_or_false_difference(engine, estimate):
    register(engine)
    seed_day(engine)
    client = BigQuery(estimate=estimate)
    results = run_cost_source_checks(engine, SETTINGS, today=TODAY, client=client)
    assert len(client.calls) == 1
    assert all('无法确认' in r.cp2 and '差额' not in r.cp2 for r in results)


@pytest.mark.parametrize('value', [None, 'NaN'])
def test_null_or_nonfinite_source_is_not_zero(engine, value):
    register(engine)
    seed_day(engine, amount='0')
    client = BigQuery([source_day(amount=value)])
    result = run_cost_source_checks(engine, SETTINGS, today=TODAY, client=client)[0]
    assert '无法确认' in result.cp2 and '差额' not in result.cp2


class Tencent:
    def __init__(self, pages):
        self.pages, self.requests = pages, []

    def DescribeBillDetailForOrganization(self, request):
        self.requests.append(request)
        payload = self.pages[(request.BeginTime[:10], request.Offset)]
        if isinstance(payload, Exception):
            raise payload
        return SimpleNamespace(to_json_string=lambda: json.dumps(payload))


def fee(bill_day, usage_day, cost='10', net='3', owner='100050658403'):
    return dict(BillDay=bill_day, FeeBeginTime=usage_day + ' 00:00:00', OwnerUin=owner,
                ComponentSet=[dict(Cost=cost, RealCost=net)])


def pages(extra=()):
    return {(day, 0): dict(Total=1 + (len(extra) if day == '2026-12-24' else 0),
            DetailSet=[fee(day, day)] + (list(extra) if day == '2026-12-24' else []))
            for day in ('2026-12-22', '2026-12-23', '2026-12-24')}


def seed_tencent(engine):
    register(engine, vendor='tencent', account='100050658403', profile=None)
    for day in ('2026-12-22', '2026-12-23', '2026-12-24'):
        seed_day(engine, vendor='tencent', account='100050658403', day=day,
                 currency='CNY', amount='10', net='3')


def test_tencent_all_pages_regroup_by_usage_day_ignore_monthly_outside_window(engine):
    seed_tencent(engine)
    data = pages([fee('2026-12-24', '2026-12-01', '999', '111')])
    # A short page is not EOF: Total requires offset=1, carrying a cross-day fee.
    data[('2026-12-24', 0)] = dict(Total=2, DetailSet=[fee('2026-12-24', '2026-12-01')], Context='ctx')
    data[('2026-12-24', 1)] = dict(Total=2, DetailSet=[fee('2026-12-24', '2026-12-23')])
    with engine.begin() as c:
        for table in ('cost_attribution_daily', 'cost_resource_serving_current_daily'):
            c.exec_driver_sql(f"UPDATE {table} SET list_cost=20,net_cost=6 WHERE usage_date='2026-12-23'")
    client = Tencent(data)
    results = run_cost_source_checks(engine, SETTINGS, today=TODAY, tencent_client=client)
    by_day = {r.latest_day: r for r in results}
    assert by_day[date(2026, 12, 23)].cp2 == '正常'
    assert '无数据' in by_day[date(2026, 12, 24)].cp2
    assert len(client.requests) == 4 and client.requests[-1].Context == 'ctx'
    assert all(r.BeginTime[:10] in {'2026-12-22','2026-12-23','2026-12-24'} for r in client.requests)


def test_tencent_other_local_billday_contribution_is_unknown_not_difference(engine):
    seed_tencent(engine)
    with engine.begin() as c:
        c.exec_driver_sql("UPDATE cost_bq_export_summary_daily SET export_partition_date='2026-12-25' WHERE usage_date='2026-12-24'")
    result = run_cost_source_checks(engine, SETTINGS, today=TODAY, tencent_client=Tencent(pages()))[0]
    assert '来源范围不可确认' in result.cp2 and '差额' not in result.cp2
    assert result.cp3 == '正常'


def test_tencent_page_error_keeps_cp3_and_does_not_suppress_other_accounts(engine):
    seed_tencent(engine)
    register(engine)
    seed_day(engine)
    data = pages()
    data[('2026-12-23', 0)] = TimeoutError('secret diagnostic')
    results = run_cost_source_checks(engine, SETTINGS, today=TODAY,
        client=BigQuery([source_day()]), tencent_client=Tencent(data))
    assert results[0].cp2 == '正常'
    tencent = [r for r in results if r.vendor == 'tencent']
    assert all('无法确认' in r.cp2 and '差额' not in r.cp2 for r in tencent)
    assert all(r.cp3 == '正常' and 'secret' not in r.brief() for r in tencent)


def test_aws_net_cost_is_comparable_and_alert_has_both_values_and_direction(engine):
    register(engine)
    seed_day(engine)
    row = source_day()
    row['net_cost'] = Decimal('49.98')
    result = run_cost_source_checks(engine, SETTINGS, today=TODAY, client=BigQuery([row]))[0]
    assert result.cp1 == result.cp3 == '正常'
    assert 'net_cost 源值=49.98，Dashboard=50' in result.cp2
    assert '差额(源值-Dashboard)=-0.02 USD' in result.cp2


def test_null_source_money_does_not_hide_another_healthy_day(engine):
    register(engine)
    seed_day(engine)
    seed_day(engine, day='2026-12-25')
    results = run_cost_source_checks(engine, SETTINGS, today=TODAY,
        client=BigQuery([source_day(), source_day('2026-12-25', None)]))
    assert results[0].cp2 == '正常'
    assert '金额缺失(NULL)' in results[1].cp2 and '差额' not in results[1].cp2


@pytest.mark.parametrize('bad', [
    dict(Total=None, DetailSet=[]), dict(Total=2, DetailSet=[]),
    dict(Total=0, DetailSet=[fee('2026-12-22','2026-12-22')]),
])
def test_tencent_unknown_or_incomplete_page_count_never_compares_partial_amounts(engine, bad):
    seed_tencent(engine)
    data = pages()
    data[('2026-12-22', 0)] = bad
    results = run_cost_source_checks(engine, SETTINGS, today=TODAY, tencent_client=Tencent(data))
    assert all('无法确认' in r.cp2 and '差额' not in r.cp2 for r in results)


def test_tencent_repeated_page_cannot_certify_complete_amounts(engine):
    seed_tencent(engine)
    data = pages()
    duplicate = fee('2026-12-22','2026-12-22')
    data[('2026-12-22', 0)] = dict(Total=2, DetailSet=[duplicate])
    data[('2026-12-22', 1)] = dict(Total=2, DetailSet=[duplicate])
    results = run_cost_source_checks(engine, SETTINGS, today=TODAY, tencent_client=Tencent(data))
    assert all('无法确认' in r.cp2 and '差额' not in r.cp2 for r in results)


def test_tencent_component_null_is_day_specific_unknown_not_zero(engine):
    seed_tencent(engine)
    data = pages()
    data[('2026-12-23', 0)]['DetailSet'][0]['ComponentSet'][0]['Cost'] = None
    results = run_cost_source_checks(engine, SETTINGS, today=TODAY, tencent_client=Tencent(data))
    by_day = {r.latest_day: r.cp2 for r in results}
    assert by_day[date(2026,12,24)] == '正常'
    assert '金额缺失(NULL)' in by_day[date(2026,12,23)]
    assert by_day[date(2026,12,22)] == '正常'


def test_sdk_return_after_deadline_cannot_resume_paging_or_claim_success(engine, monkeypatch):
    seed_tencent(engine)
    clock = [0]
    monkeypatch.setattr('ci_dashboard.jobs.cost_source_freshness.time.monotonic', lambda: clock[0])
    class LateTencent(Tencent):
        def DescribeBillDetailForOrganization(self, request):
            result = super().DescribeBillDetailForOrganization(request)
            clock[0] = 2000  # Simulate a library returning after swallowing a timeout.
            return result
    client = LateTencent(pages())
    results = run_cost_source_checks(engine, SETTINGS, today=TODAY, tencent_client=client, deadline=3300)
    assert len(client.requests) == 1
    assert all('查询超时' in r.cp2 for r in results)


def test_bq_late_page_failure_discards_partial_source_and_attempts_cancel(engine):
    from unittest.mock import Mock
    register(engine)
    seed_day(engine)
    canceled = Mock()
    def result(**kwargs):
        yield source_day()
        raise TimeoutError('late result page timeout')
    class LateBQ(BigQuery):
        def query(self, sql, *, job_config, **kwargs):
            if job_config.dry_run:
                return SimpleNamespace(total_bytes_processed=100)
            return SimpleNamespace(result=result, cancel=canceled)
    results = run_cost_source_checks(engine, SETTINGS, today=TODAY, client=LateBQ())
    assert all('查询超时' in r.cp2 for r in results)
    canceled.assert_called_once()


def test_tencent_default_identity_and_sdk_timeout_use_existing_environment_secret(engine, monkeypatch):
    seed_tencent(engine)
    monkeypatch.setenv('TENCENTCLOUD_SECRET_ID', 'offline-dummy-id')
    monkeypatch.setenv('TENCENTCLOUD_SECRET_KEY', 'offline-dummy-key')
    client = Tencent(pages())
    profiles = []
    def construct(credential, region, profile):
        profiles.append(profile)
        return client
    monkeypatch.setattr('tencentcloud.billing.v20180709.billing_client.BillingClient', construct)
    results = run_cost_source_checks(engine, SETTINGS, today=TODAY)
    assert all(r.passed for r in results)
    assert profiles[0].httpProfile.reqTimeout == 30 and profiles[0].retryer is None


def test_tencent_missing_credentials_is_query_error_not_zero(engine, monkeypatch):
    seed_tencent(engine)
    monkeypatch.delenv('TENCENTCLOUD_SECRET_ID', raising=False)
    monkeypatch.delenv('TENCENTCLOUD_SECRET_KEY', raising=False)
    results = run_cost_source_checks(engine, SETTINGS, today=TODAY)
    assert all('查询失败' in r.cp2 and '差额' not in r.cp2 for r in results)


def test_unknown_source_profile_never_uses_accountwide_fallback(engine):
    register(engine, vendor='other', account='unknown', profile='unverified')
    client = BigQuery()
    results = run_cost_source_checks(engine, SETTINGS, today=TODAY, client=client)
    assert all(r.passed is False and '范围未验证' in r.cp2 for r in results)
    assert not client.calls


def test_exclusion_prevents_all_source_and_local_queries_for_account(engine):
    from dataclasses import replace
    register(engine, vendor='azure', account='abd27163-b965-4217-8cba-2a4c799579fe', profile=None)
    settings = replace(SETTINGS, excluded_sources=('azure/abd27163-b965-4217-8cba-2a4c799579fe',))
    client = BigQuery(error=AssertionError('should not query'))
    results = run_cost_source_checks(engine, settings, today=TODAY, client=client)
    assert len(results) == 1 and results[0].passed is None and not client.calls
