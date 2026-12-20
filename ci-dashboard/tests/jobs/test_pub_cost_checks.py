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


DAILY_ACCOUNTS = [key for key in APPROVED_ACCOUNTS if key not in {
    ('azure', 'abd27163-b965-4217-8cba-2a4c799579fe'),
}]


def public_client(*, source_dates=None):
    """BQ boundary with the approved December 17 observed watermarks."""
    def query(sql, *, job_config, **kwargs):
        if job_config.dry_run:
            return SimpleNamespace(total_bytes_processed=100)
        accounts = next(p.values for p in job_config.query_parameters if p.name == 'accounts')
        vendor = next(v for v in ('aws', 'gcp', 'azure', 'alibaba')
                      if f'{v}_resource_daily_cost' in sql)
        day = (source_dates or {}).get(vendor, date(2026, 12, 15 if vendor in ('aws', 'gcp') else 16))
        bounds = {p.name: p.value for p in job_config.query_parameters if p.name != 'accounts'}
        return SimpleNamespace(result=lambda **kw: [
            {'account_id': a, 'source_latest': day, 'eligible_latest': day} for a in accounts
            if day is not None and bounds['usage_start'] <= day <= bounds['usage_end']])
    return SimpleNamespace(query=query)


@pytest.mark.parametrize('vendor,account', DAILY_ACCOUNTS)
@pytest.mark.parametrize('local,status', [('2026-12-13', 'ok'), ('2026-12-12', 'ingestion_delay')])
def test_public_previous_night_t3_target_has_no_extra_day_grace(cost_check_db, vendor, account, local, status):
    with cost_check_db.begin() as c:
        _add_account(c, vendor, account)
        for table in ('cost_bq_export_summary_daily', 'cost_attribution_daily'):
            c.execute(text(f'UPDATE {table} SET usage_date=:local'), {'local': local})
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=public_client(), today=date(2026, 12, 17))
    assert result.status == status
    assert result.passed is (status == 'ok')
    assert result.source_latest == date(2026, 12, 15 if vendor in ('aws', 'gcp') else 16)
    assert result.eligible_latest == result.source_latest  # Never clamp the real source.
    assert result.expected_latest == date(2026, 12, 13)
    assert result.threshold_description == (
        'Shanghai previous-night T-3 target 2026-12-13; import gap 0 days; attribution gap 0 days')
    if status == 'ingestion_delay':
        assert result.brief() == '计划目标 2026-12-13，本地汇总 2026-12-12；导入落后 1 天（允许 0 天，超出 1 天）'


def test_aws_public_recent_max_uses_only_three_days_and_reserved_budget(cost_check_db):
    accounts = ['131464424160', '296171618728', '380838443567', '676546228356', '986330900858']
    with cost_check_db.begin() as c:
        for account in accounts:
            _add_account(c, 'aws', account)
        for table in ('cost_bq_export_summary_daily', 'cost_attribution_daily'):
            c.exec_driver_sql(f"UPDATE {table} SET usage_date='2026-12-16'")
    calls = []
    def query(sql, *, job_config, **kwargs):
        calls.append((sql, job_config, kwargs))
        if job_config.dry_run:
            return SimpleNamespace(total_bytes_processed=383140663)
        return SimpleNamespace(result=lambda **kw: [
            {'account_id': a, 'source_latest': date(2026, 12, 19),
             'eligible_latest': date(2026, 12, 19)} for a in accounts])
    results = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=SimpleNamespace(query=query), today=date(2026, 12, 20))
    assert len(results) == 5 and all(r.status == 'ok' for r in results)
    assert all(r.source_latest == r.eligible_latest == date(2026, 12, 19) for r in results)
    assert all(r.expected_latest == date(2026, 12, 16) for r in results)
    assert len(calls) == 2  # One dry/real pair, no older query for accounts with a recent MAX.
    for sql, config, kwargs in calls:
        p = {p.name: p.values if hasattr(p, 'values') else p.value for p in config.query_parameters}
        assert p == {'accounts': accounts, 'usage_start': date(2026, 12, 18),
                     'usage_end': date(2026, 12, 20), 'month_start': date(2026, 12, 1),
                     'month_end': date(2026, 12, 1)}
        assert 'MAX(usage_date)' in sql and 'tag_used_by' in sql
        assert "account_id != '380838443567' OR tag_used_by = 'prod-us-west-2-f04'" in sql
        assert kwargs == {'location': 'us-west1', 'timeout': 30, 'retry': None, 'job_retry': None}
    assert calls[1][1].maximum_bytes_billed == 383778816
    assert calls[1][1].maximum_bytes_billed <= 2147483648


def _aws_window_client(recent, older=(), *, estimates=(100, 100)):
    """Canned SDK responses; expected account/date windows are asserted by callers."""
    responses = []
    for estimate, rows in zip(estimates, (recent, older), strict=False):
        responses.extend([SimpleNamespace(total_bytes_processed=estimate),
                          SimpleNamespace(result=Mock(return_value=rows))])
    return SimpleNamespace(query=Mock(side_effect=responses))


def _aws_watermark(account, day):
    return {'account_id': account, 'source_latest': day, 'eligible_latest': day}


def test_aws_public_missing_account_reads_only_remaining_window_and_budget(cost_check_db):
    with cost_check_db.begin() as c:
        for account in ('131464424160', '380838443567'):
            _add_account(c, 'aws', account)
        for table in ('cost_bq_export_summary_daily', 'cost_attribution_daily'):
            c.exec_driver_sql(f"UPDATE {table} SET usage_date='2026-12-16' WHERE account_id='131464424160'")
            c.exec_driver_sql(f"UPDATE {table} SET usage_date='2026-12-15' WHERE account_id='380838443567'")
    client = _aws_window_client([_aws_watermark('131464424160', date(2026, 12, 19))],
        [_aws_watermark('380838443567', date(2026, 12, 17))], estimates=(383140663, 104857600))
    indexed = {r.account_id: r for r in run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=client, today=date(2026, 12, 20))}
    assert indexed['131464424160'].status == 'ok'
    delayed = indexed['380838443567']
    assert delayed.source_latest == delayed.eligible_latest == date(2026, 12, 17)
    assert delayed.expected_latest == date(2026, 12, 16)
    assert delayed.status == 'ingestion_delay' and delayed.passed is False
    assert '允许 0 天，超出 1 天' in delayed.brief()
    calls = client.query.call_args_list
    assert len(calls) == 4
    windows = []
    for call in calls:
        config = call.kwargs['job_config']
        p = {p.name: p.values if hasattr(p, 'values') else p.value for p in config.query_parameters}
        windows.append((p['accounts'], p['usage_start'], p['usage_end'], p['month_start'], p['month_end']))
        assert "account_id != '380838443567' OR tag_used_by = 'prod-us-west-2-f04'" in call.args[0]
    assert windows[:2] == [(['131464424160', '380838443567'], date(2026, 12, 18), date(2026, 12, 20),
                            date(2026, 12, 1), date(2026, 12, 1))] * 2
    assert windows[2:] == [(['380838443567'], date(2026, 12, 7), date(2026, 12, 17),
                            date(2026, 12, 1), date(2026, 12, 1))] * 2
    assert calls[1].kwargs['job_config'].maximum_bytes_billed == 383778816
    assert calls[2].kwargs['job_config'].maximum_bytes_billed == 1763704832
    assert calls[3].kwargs['job_config'].maximum_bytes_billed == 104857600
    assert sum(c.kwargs['job_config'].maximum_bytes_billed for c in calls
               if not c.kwargs['job_config'].dry_run) == 488636416


@pytest.mark.parametrize('stage', ['recent', 'older'])
@pytest.mark.parametrize('bad', ['unexpected', 'duplicate', 'before', 'after', 'null',
    'string', 'invalid_date', 'datetime', 'eligible_mismatch', 'eligible_missing', 'missing_field'])
def test_aws_public_malformed_watermark_fails_closed(cost_check_db, stage, bad):
    account = '380838443567'
    with cost_check_db.begin() as c:
        _add_account(c, 'aws', account)
    day = date(2026, 12, 19 if stage == 'recent' else 16)
    row = _aws_watermark(account, day)
    rows = [row]
    if bad == 'unexpected':
        row['account_id'] = '131464424160'  # Approved, but not requested in this group/window.
    elif bad == 'duplicate':
        rows.append(dict(row))
    elif bad == 'before':
        rows = [_aws_watermark(account, date(2026, 12, 17 if stage == 'recent' else 6))]
    elif bad == 'after':
        rows = [_aws_watermark(account, date(2026, 12, 21 if stage == 'recent' else 18))]
    elif bad == 'null':
        rows = [_aws_watermark(account, None)]
    elif bad == 'string':
        rows = [_aws_watermark(account, day.isoformat())]
    elif bad == 'invalid_date':
        rows = [_aws_watermark(account, 'not-a-date')]
    elif bad == 'datetime':
        rows = [_aws_watermark(account, datetime(2026, 12, day.day, tzinfo=UTC))]
    elif bad == 'eligible_mismatch':
        row['eligible_latest'] = date(2026, 12, 15)
    elif bad == 'eligible_missing':
        row['eligible_latest'] = None
    else:
        del row['source_latest']
    client = _aws_window_client(rows if stage == 'recent' else [], rows)
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=client, today=date(2026, 12, 20))
    assert result.status == 'query_error' and result.passed is False
    assert result.source_latest is result.eligible_latest is None
    assert len(client.query.call_args_list) == (2 if stage == 'recent' else 4)


def test_aws_public_reservation_exhaustion_stops_before_another_sdk_query(cost_check_db):
    with cost_check_db.begin() as c:
        _add_account(c, 'aws', '380838443567')
    client = _aws_window_client([], [])
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8',
                              maximum_bytes_billed=10485760),
        client=client, today=date(2026, 12, 20))
    assert result.status == 'query_error' and result.passed is False
    assert len(client.query.call_args_list) == 2
    assert client.query.call_args_list[1].kwargs['job_config'].maximum_bytes_billed == 10485760


@pytest.mark.parametrize('stage', [0, 1])
@pytest.mark.parametrize('estimate', [None, -1, False, 1.5, '100', 2147483649])
def test_aws_public_invalid_or_excess_estimate_never_executes_stage(cost_check_db, stage, estimate):
    with cost_check_db.begin() as c:
        _add_account(c, 'aws', '380838443567')
    client = _aws_window_client([], [], estimates=(estimate, 100) if stage == 0 else (100, estimate))
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=client, today=date(2026, 12, 20))
    assert result.status == 'query_error' and result.passed is False
    assert len(client.query.call_args_list) == (1 if stage == 0 else 3)
    assert client.query.call_args_list[-1].kwargs['job_config'].dry_run


@pytest.mark.parametrize('cap,estimates,status,caps,calls', [
    (20971520, (0, 0), 'no_data_unknown', [10485760, 10485760], 4),
    (22020096, (10485761, 0), 'no_data_unknown', [11534336, 10485760], 4),
    (22020095, (10485761, 0), 'query_error', [11534336], 2),
    (20971520, (100, 10485761), 'query_error', [10485760], 3),
    (10485759, (0, 0), 'query_error', [], 0),
])
def test_aws_public_rounding_and_full_reservations_bound_cumulative_cost(
    cost_check_db, cap, estimates, status, caps, calls,
):
    with cost_check_db.begin() as c:
        _add_account(c, 'aws', '380838443567')
    client = _aws_window_client([], [], estimates=estimates)
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8', maximum_bytes_billed=cap),
        client=client, today=date(2026, 12, 20))
    assert result.status == status and result.passed is False
    assert len(client.query.call_args_list) == calls
    real_caps = [c.kwargs['job_config'].maximum_bytes_billed for c in client.query.call_args_list
                 if not c.kwargs['job_config'].dry_run]
    assert real_caps == caps and sum(real_caps) <= cap
    # Jobs carry no actual-cost/cache metadata: even free/cached execution cannot replenish a reservation.


@pytest.mark.parametrize('stage', [0, 1])
@pytest.mark.parametrize('phase', ['dry', 'query', 'result', 'iteration'])
def test_aws_public_required_stage_failure_never_reports_partial_health(cost_check_db, stage, phase):
    with cost_check_db.begin() as c:
        for account in ('131464424160', '380838443567'):
            _add_account(c, 'aws', account)
    recent = [_aws_watermark('131464424160', date(2026, 12, 19))]
    older = [_aws_watermark('380838443567', date(2026, 12, 17))]
    client = _aws_window_client(recent, older)
    responses = list(client.query.side_effect)
    if phase in ('dry', 'query'):
        responses[stage * 2 + (phase == 'query')] = TimeoutError('bounded SDK failure')
    elif phase == 'result':
        responses[stage * 2 + 1] = SimpleNamespace(result=Mock(side_effect=PermissionError('SDK denied')))
    else:
        def interrupted_rows():
            yield (recent if stage == 0 else older)[0]
            raise TimeoutError('bounded row iteration failure')
        responses[stage * 2 + 1] = SimpleNamespace(result=Mock(return_value=interrupted_rows()))
    client.query.side_effect = responses
    results = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=client, today=date(2026, 12, 20))
    assert len(results) == 2 and all(r.status == 'query_error' and r.passed is False for r in results)
    assert all(r.source_latest is r.eligible_latest is None for r in results)
    assert len(client.query.call_args_list) == stage * 2 + (1 if phase == 'dry' else 2)


@pytest.mark.parametrize('day,local,attr,status', [
    (date(2026, 12, 17), '2026-12-15', '2026-12-15', 'ingestion_delay'),
    (date(2026, 12, 15), '2026-12-14', '2026-12-14', 'source_not_ready'),
    (date(2026, 12, 9), '2026-12-09', '2026-12-09', 'source_stale_or_no_recent_usage'),
    (date(2026, 12, 9), '2026-12-08', '2026-12-08', 'source_stale_with_import_gap'),
    (None, '2026-12-16', '2026-12-16', 'no_data_unknown'),
    (date(2026, 12, 16), '2026-12-16', '2026-12-15', 'attribution_delay'),
    (date(2026, 12, 16), '2026-12-17', '2026-12-17', 'local_ahead'),
    (date(2026, 12, 16), '2026-12-15', '2026-12-16', 'attribution_ahead'),
    (date(2026, 12, 16), None, None, 'missing_summary'),
    (date(2026, 12, 16), '2026-12-16', None, 'missing_attribution'),
])
def test_aws_public_all_missing_recent_preserves_older_source_failure_guards(
    cost_check_db, day, local, attr, status,
):
    with cost_check_db.begin() as c:
        _add_account(c, 'aws', '380838443567')
        for table, value in (('cost_bq_export_summary_daily', local), ('cost_attribution_daily', attr)):
            c.exec_driver_sql(f'DELETE FROM {table}')
            if value:
                c.execute(text(f'INSERT INTO {table}(vendor,account_id,usage_date) VALUES '
                    "('aws','380838443567',:day)"), {'day': value})
    client = _aws_window_client([], [_aws_watermark('380838443567', day)] if day else [])
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=client, today=date(2026, 12, 20))
    assert result.status == status and result.passed is False
    assert result.source_latest == result.eligible_latest == day
    assert result.expected_latest == date(2026, 12, 16)
    assert len(client.query.call_args_list) == 4
    if day is None:
        assert 'not proof of zero spend' in result.detail


@pytest.mark.parametrize('today,recent_start,older_start,older_end,month_start,month_end', [
    (date(2027, 1, 1), date(2026, 12, 30), date(2026, 12, 19), date(2026, 12, 29),
     date(2026, 12, 1), date(2027, 1, 1)),
    (date(2027, 1, 2), date(2026, 12, 31), date(2026, 12, 20), date(2026, 12, 30),
     date(2026, 12, 1), date(2027, 1, 1)),
    (date(2027, 1, 5), date(2027, 1, 3), date(2026, 12, 23), date(2027, 1, 2),
     date(2026, 12, 1), date(2027, 1, 1)),
    (date(2028, 3, 1), date(2028, 2, 28), date(2028, 2, 17), date(2028, 2, 27),
     date(2028, 2, 1), date(2028, 3, 1)),
])
def test_aws_public_both_usage_windows_keep_original_billing_month_bounds(
    cost_check_db, today, recent_start, older_start, older_end, month_start, month_end,
):
    with cost_check_db.begin() as c:
        _add_account(c, 'aws', '380838443567')
    client = _aws_window_client([], [_aws_watermark('380838443567', older_end)])
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'), client=client, today=today)
    assert result.source_latest == older_end and result.status != 'query_error'
    assert len(client.query.call_args_list) == 4
    for index, call in enumerate(client.query.call_args_list):
        p = {p.name: p.value for p in call.kwargs['job_config'].query_parameters if p.name != 'accounts'}
        assert 'billing_period BETWEEN @month_start AND @month_end' in call.args[0]
        assert p == {'usage_start': recent_start if index < 2 else older_start,
                     'usage_end': today if index < 2 else older_end,
                     'month_start': month_start, 'month_end': month_end}


@pytest.mark.parametrize('clock,target', [('2026-12-16T15:59:59+00:00', date(2026, 12, 12)),
                                        ('2026-12-16T16:00:00+00:00', date(2026, 12, 13))])
def test_aws_public_shanghai_target_does_not_shift_utc_recent_window(cost_check_db, monkeypatch, clock, target):
    from ci_dashboard.jobs import cost_source_freshness as checks

    instant = datetime.fromisoformat(clock)
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)
    monkeypatch.setattr(checks, 'datetime', FrozenDatetime)
    with cost_check_db.begin() as c:
        _add_account(c, 'aws', '380838443567')
    client = _aws_window_client([_aws_watermark('380838443567', date(2026, 12, 16))])
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'), client=client)
    assert result.expected_latest == target
    assert result.source_latest == result.eligible_latest == date(2026, 12, 16)
    assert len(client.query.call_args_list) == 2
    for call in client.query.call_args_list:
        p = {p.name: p.value for p in call.kwargs['job_config'].query_parameters if p.name != 'accounts'}
        assert p['usage_start'] == date(2026, 12, 14) and p['usage_end'] == date(2026, 12, 16)


@pytest.mark.parametrize('lookback,start', [(1, date(2026, 12, 20)), (2, date(2026, 12, 19)),
                                           (3, date(2026, 12, 18))])
def test_aws_public_never_widens_a_short_configured_window(cost_check_db, lookback, start):
    with cost_check_db.begin() as c:
        _add_account(c, 'aws', '380838443567')
    client = _aws_window_client([], [])
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8', lookback_days=lookback),
        client=client, today=date(2026, 12, 20))
    assert result.status == 'no_data_unknown' and len(client.query.call_args_list) == 2
    p = {p.name: p.value for p in client.query.call_args_list[0].kwargs['job_config'].query_parameters
         if p.name != 'accounts'}
    assert p['usage_start'] == start and p['usage_end'] == date(2026, 12, 20)


def test_public_source_below_target_fails_as_source_not_ready_not_import_delay(cost_check_db):
    with cost_check_db.begin() as c:
        _add_account(c, 'aws', '380838443567')
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=public_client(source_dates={'aws': date(2026, 12, 12)}), today=date(2026, 12, 17))
    assert result.status == 'source_not_ready' and result.passed is False
    assert result.source_latest == result.eligible_latest == date(2026, 12, 12)
    assert result.brief() == '源数据最新 2026-12-12，尚未达到计划目标 2026-12-13；本地汇总 2026-12-11，不能确认导入延迟'


def test_daily_scope_is_exactly_twelve_approved_accounts():
    from ci_dashboard.jobs.cost_source_freshness import _PUB_DAILY_ACCOUNTS

    assert {(v, a) for v, accounts in _PUB_DAILY_ACCOUNTS.items() for a in accounts} == set(DAILY_ACCOUNTS)
    assert len(DAILY_ACCOUNTS) == 12


@pytest.mark.parametrize('clock,target', [
    ('2026-12-16T15:59:59+00:00', date(2026, 12, 12)),
    ('2026-12-16T16:00:00+00:00', date(2026, 12, 13)),
    ('2026-12-17T01:10:00+00:00', date(2026, 12, 13)),
    ('2027-01-01T01:10:00+00:00', date(2026, 12, 28)),
    ('2028-03-01T01:10:00+00:00', date(2028, 2, 26)),
    ('2026-12-04T01:10:00+00:00', None),
    ('2026-12-05T01:10:00+00:00', date(2026, 12, 1)),
])
def test_shanghai_target_clock_does_not_shift_legacy_utc_query_window(cost_check_db, monkeypatch, clock, target):
    from ci_dashboard.jobs import cost_source_freshness as checks

    instant = datetime.fromisoformat(clock)
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)
    monkeypatch.setattr(checks, 'datetime', FrozenDatetime)
    with cost_check_db.begin() as c:
        _add_account(c, 'gcp', 'pingcap-testing-account')
        _add_account(c, 'aws', '946646677266')
    client = Mock()
    client.query.side_effect = lambda sql, job_config, **kwargs: (
        SimpleNamespace(total_bytes_processed=100) if job_config.dry_run else
        SimpleNamespace(result=lambda **kw: []))
    indexed = {r.account_id: r for r in run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'), client=client)}
    assert indexed['pingcap-testing-account'].expected_latest == target
    assert indexed['946646677266'].expected_latest is None
    for call in client.query.call_args_list:
        parameters = {p.name: p.value for p in call.kwargs['job_config'].query_parameters
                      if p.name != 'accounts'}
        assert parameters['usage_end'] == instant.date()


@pytest.mark.parametrize('vendor,account,profile,status', [
    ('azure', 'abd27163-b965-4217-8cba-2a4c799579fe', 'pub_ci_qa_usd_v1', 'ingestion_delay'),
    ('aws', '131464424160', 'aws_cur_legacy_v1', 'ingestion_delay'),
    ('aws', '946646677266', 'aws_split_cost_v1', 'scope_unverified'),
    ('tencent', '100050658403', None, 'non_bigquery'),
])
def test_non_daily_profiles_keep_existing_watermark_policy(cost_check_db, vendor, account, profile, status):
    with cost_check_db.begin() as c:
        _add_account(c, vendor, account)
        c.execute(text('UPDATE cost_sources SET source_schema_version=:profile'), {'profile': profile})
        for table in ('cost_bq_export_summary_daily', 'cost_attribution_daily'):
            c.exec_driver_sql(f"UPDATE {table} SET usage_date='2026-12-13'")
    client = Mock()
    client.query.side_effect = lambda sql, job_config, **kwargs: (
        SimpleNamespace(total_bytes_processed=100) if job_config.dry_run else
        SimpleNamespace(result=lambda **kw: [{'account_id': account,
            'source_latest': date(2026, 12, 16), 'eligible_latest': date(2026, 12, 16)}]))
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=client, today=date(2026, 12, 17))
    assert result.expected_latest is None and result.status == status
    if status == 'ingestion_delay':
        assert result.brief() == '导入落后 3 天（允许 1 天，超出 2 天）'
        assert result.threshold_description == 'eligible source gap ≤1 day; attribution gap 0 days'


@pytest.mark.parametrize('summary,attr,source,status', [
    (None, None, date(2026, 12, 15), 'missing_summary'),
    ('2026-12-13', None, date(2026, 12, 15), 'missing_attribution'),
    ('2026-12-13', '2026-12-12', date(2026, 12, 15), 'attribution_delay'),
    ('2026-12-12', '2026-12-13', date(2026, 12, 15), 'attribution_ahead'),
    ('2026-12-16', '2026-12-16', date(2026, 12, 15), 'local_ahead'),
    ('2026-12-09', '2026-12-09', date(2026, 12, 9), 'source_stale_or_no_recent_usage'),
    ('2026-12-08', '2026-12-08', date(2026, 12, 9), 'source_stale_with_import_gap'),
    ('2026-12-13', '2026-12-13', None, 'no_data_unknown'),
    ('2026-12-12', '2026-12-11', date(2026, 12, 15), 'ingestion_delay'),
    ('2026-12-14', '2026-12-14', date(2026, 12, 15), 'ok'),
])
def test_public_daily_target_preserves_existing_failure_guards(cost_check_db, summary, attr, source, status):
    with cost_check_db.begin() as c:
        _add_account(c, 'gcp', 'pingcap-testing-account')
        for table, day in (('cost_bq_export_summary_daily', summary), ('cost_attribution_daily', attr)):
            c.exec_driver_sql(f'DELETE FROM {table}')
            if day:
                c.execute(text(f'INSERT INTO {table}(vendor,account_id,usage_date) VALUES '
                    "('gcp','pingcap-testing-account',:day)"), {'day': day})
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=public_client(source_dates={'gcp': source}), today=date(2026, 12, 17))
    assert result.status == status and result.passed is (status == 'ok')
    if attr == '2026-12-11':
        assert result.brief().endswith('；归因落后 1 天（允许 0 天）')


@pytest.mark.parametrize('mutation,status', [
    ("UPDATE cost_sources SET source_table='wrong.view'", 'invalid_registry'),
    ("UPDATE cost_sources SET billing_cutover_usage_date='2026-12-02'", 'invalid_registry'),
    ("DROP TABLE cost_attribution_daily", 'local_query_error'),
])
def test_public_daily_contract_and_local_query_failures_remain_visible(cost_check_db, mutation, status):
    with cost_check_db.begin() as c:
        _add_account(c, 'aws', '380838443567')
        c.exec_driver_sql(mutation)
    client = Mock(side_effect=AssertionError('No cloud reads expected'))
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=client, today=date(2026, 12, 17))
    assert result.status == status and result.passed is False
    client.query.assert_not_called()


def test_public_daily_query_error_is_not_hidden_by_target(cost_check_db):
    with cost_check_db.begin() as c:
        _add_account(c, 'aws', '380838443567')
    client = Mock()
    client.query.side_effect = RuntimeError('offline BQ failure')
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=client, today=date(2026, 12, 17))
    assert result.status == 'query_error' and result.passed is False
    assert result.brief() == 'BigQuery 水位检查失败，详见任务日志'


def test_public_daily_exclusion_stays_explicit_not_healthy(cost_check_db):
    with cost_check_db.begin() as c:
        _add_account(c, 'aws', '380838443567')
    (result,) = run_cost_source_checks(cost_check_db,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8',
                              excluded_sources=('aws/380838443567',)),
        client=Mock(), today=date(2026, 12, 17))
    assert result.status == 'excluded' and result.passed is None and result.expected_latest is None


@pytest.mark.parametrize('vendor,account', [('gcp', 'pingcap-testing-account'), ('aws', '380838443567')])
@pytest.mark.parametrize('local,source,passed,message', [
    ('2026-12-13', date(2026, 12, 15), True, '数据新鲜度正常'),
    ('2026-12-12', date(2026, 12, 15), False, '导入落后 1 天（允许 0 天，超出 1 天）'),
    ('2026-12-11', date(2026, 12, 12), False, '尚未达到计划目标 2026-12-13'),
])
def test_public_daily_target_reaches_report_alert_and_cli_exit(cost_check_db, monkeypatch, capsys,
                                                               vendor, account, local, source, passed, message):
    from ci_dashboard.common.config import load_settings
    from ci_dashboard.jobs import check_data_freshness as freshness, cli, cost_source_freshness as checks

    instant = datetime(2026, 12, 17, 1, 10, tzinfo=UTC)
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)
    monkeypatch.setattr(checks, 'datetime', FrozenDatetime)
    with cost_check_db.begin() as c:
        _add_account(c, vendor, account)
        for table in ('cost_bq_export_summary_daily', 'cost_attribution_daily'):
            c.execute(text(f'UPDATE {table} SET usage_date=:local'), {'local': local})
    monkeypatch.setattr(freshness, 'build_engine', lambda settings: cost_check_db)
    monkeypatch.setattr(freshness, 'run_all_checks', lambda engine: freshness.Report(timestamp=instant))
    # Independent monetary/publication checks retain their existing SQLite-backed tests.
    monkeypatch.setattr(freshness, 'run_latest_cost_checks', lambda *args: [])
    monkeypatch.setattr('google.cloud.bigquery.Client', lambda **kw: public_client(source_dates={vendor: source}))
    sender = Mock()
    monkeypatch.setattr(freshness, '_send_lark_dm', sender)
    monkeypatch.setenv('FRESHNESS_DRY_RUN', 'true')
    settings = load_settings({'CI_DASHBOARD_DB_URL': 'sqlite://', 'FRESHNESS_COST_BQ_ENABLED': 'true',
                             'FRESHNESS_COST_BQ_PROJECT': 'warehouse-f80fbbe8e8'})
    report = freshness.run_check_data_freshness(settings)
    assert report.passed_all is passed
    assert report.results[0].value['expected_latest'] == date(2026, 12, 13)
    assert 'import gap 0 days' in report.results[0].check.threshold_description
    output = capsys.readouterr().out
    assert message in output and '允许 1 天' not in output
    if not passed:
        assert f'{vendor}/{account}' in output and '09:10 CST' in output
    sender.assert_not_called()
    monkeypatch.setattr(cli, 'get_settings', lambda: settings)
    monkeypatch.setattr(cli, 'configure_logging', Mock())
    monkeypatch.setattr(cli, 'run_check_data_freshness', lambda settings: report)
    monkeypatch.setattr('sys.argv', ['ci-dashboard', 'check-data-freshness'])
    assert cli.main() == (0 if passed else 1)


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
    def query(sql, *, job_config, **kwargs):
        if job_config.dry_run:
            return SimpleNamespace(total_bytes_processed=100)
        bounds = {p.name: p.value for p in job_config.query_parameters if p.name != 'accounts'}
        rows = ([{'account_id': account, 'source_latest': date(2026, 12, 11),
                  'eligible_latest': date(2026, 12, 11)}]
                if bounds['usage_start'] <= date(2026, 12, 11) <= bounds['usage_end'] else [])
        return SimpleNamespace(result=Mock(return_value=rows))
    client.query.side_effect = query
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
def test_public_integrity_checks_nulls_lineage_and_exact_run_pointer(pollution, cost_check_db):
    db = cost_check_db
    with db.begin() as c:
        _add_account(c, 'gcp', 'pingcap-testing-account')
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
def cost_check_db():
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
    yield db
    db.dispose()


def _add_account(c, vendor, account):
    import json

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


@pytest.fixture
def mixed_registry(cost_check_db):
    with cost_check_db.begin() as c:
        for vendor, account in [*APPROVED_ACCOUNTS, ('aws', '946646677266'), ('tencent', '100050658403')]:
            _add_account(c, vendor, account)
        c.exec_driver_sql("INSERT INTO cost_job_state VALUES('sync_aws_billing_summary:aws:946646677266',"
            "'{\"export_partition_date\":\"2026-12-12\"}','succeeded')")
    return cost_check_db


def test_aws_public_failure_keeps_other_clouds_and_split_original_behavior(mixed_registry):
    calls = []
    def query(sql, *, job_config, **kwargs):
        calls.append((sql, job_config))
        if job_config.dry_run:
            return SimpleNamespace(total_bytes_processed=None if 'pub_ci_qa_cloud_cost.aws_' in sql else 100)
        accounts = next(p.values for p in job_config.query_parameters if p.name == 'accounts')
        return SimpleNamespace(result=lambda **kw: [_aws_watermark(a, date(2026, 12, 14)) for a in accounts])
    indexed = {(r.vendor, r.account_id): r for r in run_cost_source_checks(mixed_registry,
        CostFreshnessSettings(enabled=True, project='warehouse-f80fbbe8e8'),
        client=SimpleNamespace(query=query), today=date(2026, 12, 15))}
    for key in APPROVED_ACCOUNTS:
        expected = ('query_error' if key[0] == 'aws' else 'ingestion_delay'
                    if key == ('azure', 'abd27163-b965-4217-8cba-2a4c799579fe') else 'ok')
        assert indexed[key].status == expected
    split = indexed['aws', '946646677266']
    assert split.source_latest == date(2026, 12, 14) and split.status == 'scope_unverified'
    assert split.passed is None and split.expected_latest is None
    assert indexed['tencent', '100050658403'].status == 'non_bigquery'
    for sql, config in calls:
        if 'pub_ci_qa_cloud_cost.aws_' not in sql:
            assert config.maximum_bytes_billed == 2147483648
            p = {p.name: p.value for p in config.query_parameters if p.name != 'accounts'}
            assert p['usage_start'] == date(2026, 12, 2) and p['usage_end'] == date(2026, 12, 15)


def test_mixed_registry_routes_thirteen_public_and_7266_legacy_without_split_reader(mixed_registry):
    calls = []
    def query(sql, *, job_config, **kwargs):
        accounts = next(p.values for p in job_config.query_parameters if p.name == 'accounts')
        calls.append((sql, accounts, job_config.dry_run))
        if job_config.dry_run:
            return SimpleNamespace(total_bytes_processed=100)
        bounds = {p.name: p.value for p in job_config.query_parameters if p.name != 'accounts'}
        return SimpleNamespace(result=lambda **kw: [
            {'account_id': a, 'source_latest': date(2026, 12, 11), 'eligible_latest': date(2026, 12, 11)}
            for a in accounts if bounds['usage_start'] <= date(2026, 12, 11) <= bounds['usage_end']])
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
    assert len(calls) == 12  # Only AWS public needs a second dry/real pair for this older MAX.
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
    client.query.side_effect = lambda sql, job_config, **kwargs: (
        SimpleNamespace(total_bytes_processed=100) if job_config.dry_run else
        SimpleNamespace(result=lambda **kw: []))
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
