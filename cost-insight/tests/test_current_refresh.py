"""Change-driven refresh through real source/SQL/publication entry points."""
from copy import deepcopy
from datetime import date
from decimal import Decimal, localcontext

import pytest
from sqlalchemy import event, text

from cost_insight.common.config import AwsBillingSettings
from cost_insight.jobs import resource_current as p
from cost_insight.jobs.daily_attribution import drain_days
from cost_insight.jobs.refresh_attribution_daily import (
    CostAttributionSource,
    run_refresh_cost_attribution_from_summary,
)
from cost_insight.jobs.sync_aws_billing_summary import (
    AWS_SPLIT_COST_SCHEMA_VERSION,
    AwsBillingSource,
    run_sync_aws_billing_summary,
)
from cost_insight.jobs.sync_aws_unmatched_resources import run_sync_aws_unmatched_resources
from test_resource_current_review_regressions import ACCOUNT, full_attribution_schema
from test_resource_current_review_regressions import schema as schema  # noqa: PLC0414
from test_resource_current_source_variants import payload

DAY = date(2026, 10, 1)
SOURCE = AwsBillingSource(ACCOUNT, 'synthetic.aws.split', AWS_SPLIT_COST_SCHEMA_VERSION)
SETTINGS = AwsBillingSettings(account_id=ACCOUNT)


def rows(day=DAY):
    return [{**r, 'usage_date': str(day), 'export_partition_date': str(day.replace(day=1)),
             'source_schema_version': AWS_SPLIT_COST_SCHEMA_VERSION} for r in payload('aws')]


def summary(engine, items, **kwargs):
    return run_sync_aws_billing_summary(engine, settings=SETTINGS, account_id=ACCOUNT, source=SOURCE,
        export_partition_start=DAY, export_partition_end=DAY, fetch_rows=lambda **_: iter(deepcopy(items)),
        queue_attribution=True, **kwargs)


def detail(engine, items, start=DAY, end=DAY, replace=False):
    return run_sync_aws_unmatched_resources(engine, settings=SETTINGS, account_id=ACCOUNT, source=SOURCE,
        usage_start_date=start, usage_end_date=end, fetch_rows=lambda **_: iter(deepcopy(items)),
        replace_existing_usage_dates=replace)


def attribute(engine, day):
    return run_refresh_cost_attribution_from_summary(engine, source=CostAttributionSource('aws', ACCOUNT),
        start_date=day, end_date=day, tcms_allocation_table='resource_allocation')


def snapshot(engine, day=DAY):
    w = p.window('aws', ACCOUNT, day)
    with engine.begin() as c:
        state = p.lock(c, w)
        cert = dict(p.verify_certificate(c, w))
        result = [dict(r) for r in c.execute(text('SELECT * FROM '+p.DAILY+' WHERE '+p.where()), w).mappings()]
        return state, cert, p.business_rows(result), p.queue(c, w)


def publish(engine, items):
    summary(engine, items)
    detail(engine, items)
    assert drain_days(engine, 'aws', ACCOUNT, lambda day: attribute(engine, day)) == []


def test_identical_aws_overlap_retains_authority_and_serving(schema, monkeypatch):
    full_attribution_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    items = rows()
    publish(schema, items)
    before = snapshot(schema)
    writes = []
    def observe(c, cursor, statement, *args):
        clean = ' '.join(statement.upper().split())
        if clean.startswith(('DELETE FROM COST_ATTRIBUTION_DAILY', 'INSERT INTO COST_ATTRIBUTION_DAILY',
                             'DELETE FROM COST_RESOURCE_SERVING_CURRENT', 'INSERT INTO COST_RESOURCE_SERVING_CURRENT')):
            writes.append(clean)
    event.listen(schema, 'before_cursor_execute', observe)
    try:
        noisy = [{**r, 'source_export_time': '2026-12-23T01:00:00'} for r in items]
        result = summary(schema, noisy)
        detail(schema, noisy)
        assert drain_days(schema, 'aws', ACCOUNT, lambda day: attribute(schema, day)) == []
    finally:
        event.remove(schema, 'before_cursor_execute', observe)
    assert result.touched_usage_dates == ()
    assert snapshot(schema) == before
    assert writes == []


def test_d_only_failure_is_recovered_without_attribution_queue_or_ack(schema, monkeypatch):
    from cost_insight.jobs import current_refresh
    full_attribution_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    items = rows()
    publish(schema, items)
    before = snapshot(schema)
    fired = []
    def fail(c, cursor, statement, *args):
        if not fired and statement.startswith('INSERT INTO '+p.DAILY):
            fired.append(True)
            raise RuntimeError('real serving INSERT failed')
    event.listen(schema, 'before_cursor_execute', fail)
    try:
        with pytest.raises(p.CurrentConflict):
            detail(schema, [{**r, 'vendor_tags_json': '{"display":"changed"}'} for r in items])
    finally:
        event.remove(schema, 'before_cursor_execute', fail)
    assert fired
    schema.dispose()
    result = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, limit=10)
    assert result['failed'] == []
    assert result['completed'] == 1
    after = snapshot(schema)
    assert after[0]['inputs']['A'] == before[0]['inputs']['A']
    assert after[0]['ack_receipt'] == before[0]['ack_receipt']
    assert after[3] is None
    assert current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, limit=10)['completed'] == 0


@pytest.mark.parametrize('phase', ['serving', 'ack'])
def test_queue_retry_does_not_repeat_completed_attribution(schema, monkeypatch, phase):
    full_attribution_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    items = rows()
    summary(schema, items)
    detail(schema, items)
    fired = []
    def fail(c, cursor, statement, *args):
        target = 'INSERT INTO '+p.DAILY if phase == 'serving' else 'DELETE FROM cost_job_state'
        if not fired and statement.startswith(target):
            fired.append(True)
            raise RuntimeError('real SQL failure after A')
    event.listen(schema, 'before_cursor_execute', fail)
    try:
        assert drain_days(schema, 'aws', ACCOUNT, lambda day: attribute(schema, day)) == [DAY]
    finally:
        event.remove(schema, 'before_cursor_execute', fail)
    assert fired
    w = p.window('aws', ACCOUNT, DAY)
    with schema.connect() as c:
        before = p.load(c, w)
        assert before['inputs']['A']['status'] == 'complete'
    assert drain_days(schema, 'aws', ACCOUNT, lambda _: pytest.fail('completed A repeated')) == []
    after = snapshot(schema)
    assert after[0]['inputs']['A'] == before['inputs']['A']
    if phase == 'ack':
        assert after[0]['writer'] == before['writer']


def daily_schema(schema):
    from test_sync_aws_kubernetes_workload_allocations import _sqlite_engine
    full_attribution_schema(schema)
    donor = _sqlite_engine()
    with donor.connect() as c:
        ddl = c.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name IN "
            "('cost_aws_parent_residual_allocation_daily','cost_kubernetes_workload_allocation_daily')")).scalars().all()
    donor.dispose()
    with schema.begin() as c:
        for statement in ddl:
            c.exec_driver_sql(statement)
        c.execute(text("INSERT INTO cost_sources(vendor,account_id,display_name,source_table,source_schema_version) "
            "VALUES('aws',:account,'synthetic',:table,:profile)"),
            {'account': ACCOUNT, 'table': SOURCE.billing_table, 'profile': SOURCE.schema_version})


@pytest.fixture
def month_boundary_daily(schema, monkeypatch, capsys):
    import json
    from datetime import datetime

    from cost_insight.common.config import load_settings
    from cost_insight.jobs import cli
    from cost_insight.jobs import sync_aws_billing_summary as aws
    from cost_insight.jobs import sync_aws_parent_residual_allocations as parent
    from cost_insight.jobs import sync_aws_unmatched_resources as resources

    daily_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    settings = load_settings({'COST_INSIGHT_DB_URL': 'sqlite://',
        'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation',
        'COST_INSIGHT_AWS_SYNC_INITIAL_LOOKBACK_MONTHS': '2'})
    monkeypatch.setattr(cli, 'get_settings', lambda **_: settings)
    monkeypatch.setattr(cli, 'build_engine', lambda _: schema)
    feed, requests = [], []
    def fetch(**request):
        requests.append(request)
        return iter(deepcopy([r for r in feed
            if str(request['export_partition_start']) <= r['export_partition_date'] <= str(request['export_partition_end'])
            and r['usage_date'] >= str(request['earliest_usage_date'])]))
    monkeypatch.setattr(aws, 'fetch_aws_split_cost_summary_rows', fetch)
    monkeypatch.setattr(parent, 'fetch_aws_split_cost_parent_residual_allocation_rows', lambda **_: iter(()))
    monkeypatch.setattr(resources, 'fetch_aws_split_cost_unmatched_resource_rows',
        lambda **kw: iter(deepcopy([r for r in feed
            if str(kw['usage_start_date']) <= r['usage_date'] <= str(kw['usage_end_date'])])))
    def run(today):
        class Clock(datetime):
            @classmethod
            def now(cls, tz):
                return cls(today.year, today.month, today.day, tzinfo=tz)
        monkeypatch.setattr(aws, 'datetime', Clock)
        status = cli.main(['sync-aws-billing-summary', '--account-id', ACCOUNT, '--daily-attribution'])
        result = json.loads(capsys.readouterr().out)
        return status, result
    return run, feed, requests


def test_automatic_aws_tail_difference_preserves_completed_day(schema, month_boundary_daily):
    run, feed, requests = month_boundary_daily
    day = date(2026, 12, 1)
    feed[:] = rows(day)
    assert run(date(2026, 12, 10))[0] == 0
    before = snapshot(schema, day)
    with schema.connect() as connection:
        raw_before = [dict(row) for row in connection.execute(text(
            'SELECT * FROM cost_bq_export_summary_daily ORDER BY id')).mappings()]
    feed[0]['net_cost'] = str(Decimal(feed[0]['net_cost']) + Decimal('0.000000004'))
    writes = []
    def observe(c, cursor, statement, *args):
        clean = ' '.join(statement.replace('`', '').upper().split())
        if clean.startswith(('INSERT ', 'UPDATE ', 'DELETE ')) and any(
                table.upper() in clean for table in ('cost_bq_export_summary_daily',
                'cost_unmatched_resource_daily', 'cost_attribution_daily', p.DAILY, p.PUBLICATION)):
            writes.append(clean)
    event.listen(schema, 'before_cursor_execute', observe)
    try:
        status, result = run(date(2026, 12, 11))
    finally:
        event.remove(schema, 'before_cursor_execute', observe)
    assert writes == []
    assert result['summary']['touched_usage_dates'] == []
    assert status == 0
    assert result['summary']['rows_seen'] == 2 and result['summary']['rows_written'] == 0
    assert result['recovery']['completed'] == 0
    assert snapshot(schema, day) == before
    with schema.connect() as connection:
        assert [dict(row) for row in connection.execute(text(
            'SELECT * FROM cost_bq_export_summary_daily ORDER BY id')).mappings()] == raw_before
    assert requests[-1]['export_partition_start'] == date(2026, 12, 1)


@pytest.fixture
def ordinary_daily(schema, month_boundary_daily):
    from cost_insight.jobs import state_store
    from cost_insight.jobs.job_keys import source_job_name

    # Start inside the ordinary month, with the same frozen D scope on every run.
    with schema.begin() as connection:
        state_store.mark_job_succeeded(connection,
            source_job_name('sync_aws_billing_summary', vendor='aws', account_id=ACCOUNT),
            {'export_partition_start': '2026-12-01', 'export_partition_end': '2026-12-01'})
    return month_boundary_daily


def retained_day(engine, day):
    w = p.window('aws', ACCOUNT, day)
    with engine.connect() as connection:
        return (p.load(connection, w), p.queue(connection, w), [
            [dict(row) for row in connection.execute(text('SELECT * FROM '+table+' WHERE '+p.where()), w).mappings()]
            for table in ('cost_bq_export_summary_daily', 'cost_unmatched_resource_daily',
                          'cost_attribution_daily', p.DAILY, p.PUBLICATION)])


@pytest.mark.parametrize('field', ['list_cost', 'effective_cost', 'credit_amount', 'net_cost'])
@pytest.mark.parametrize('delta,unchanged', [
    ('0.000000004', True), ('-0.000000004', True), ('0.0001', True), ('-0.0001', True),
    ('0.0001000000001', False), ('-0.0001000000001', False)])
def test_ordinary_summary_raw_decimal_boundaries(schema, ordinary_daily, field, delta, unchanged):
    run, feed, _ = ordinary_daily
    day = date(2026, 12, 1)
    feed[:] = rows(day)
    assert run(date(2026, 12, 10))[0] == 0
    before = retained_day(schema, day)
    feed[0][field] = str(Decimal(feed[0][field]) + Decimal(delta))
    status, result = run(date(2026, 12, 11))
    assert status == 0
    assert result['summary']['touched_usage_dates'] == ([] if unchanged else [str(day)])
    assert result['summary']['rows_written'] == (0 if unchanged else 2)
    if unchanged:
        assert retained_day(schema, day) == before
    else:
        assert snapshot(schema, day)[0]['inputs']['S']['generation'] != before[0]['inputs']['S']['generation']


@pytest.mark.parametrize('field', ['list_cost', 'effective_cost', 'credit_amount', 'net_cost'])
@pytest.mark.parametrize('sign', [1, -1])
def test_ordinary_summary_does_not_round_arbitrarily_fine_overflow(schema, ordinary_daily, field, sign):
    run, feed, _ = ordinary_daily
    day = date(2026, 12, 1)
    feed[:] = rows(day)
    assert run(date(2026, 12, 10))[0] == 0
    with localcontext() as context:
        context.prec = 200
        delta = Decimal('0.0001' + '0' * 90 + '1') * sign
        feed[0][field] = str(Decimal(feed[0][field]) + delta)
    status, result = run(date(2026, 12, 11))
    assert status == 0 and result['summary']['touched_usage_dates'] == [str(day)]


@pytest.mark.parametrize('field', ['list_cost', 'effective_cost', 'credit_amount', 'net_cost'])
@pytest.mark.parametrize('deltas,unchanged', [
    (('0.00006', '0.00006'), False), (('0.00011', '-0.00011'), False),
    (('0.0001', '-0.0001'), True)])
def test_ordinary_summary_checks_each_row_and_signed_daily_total(schema, ordinary_daily, field, deltas, unchanged):
    run, feed, _ = ordinary_daily
    day = date(2026, 12, 1)
    feed[:] = rows(day)
    assert run(date(2026, 12, 10))[0] == 0
    before = retained_day(schema, day)
    for row, delta in zip(feed, deltas):
        row[field] = str(Decimal(row[field]) + Decimal(delta))
    status, result = run(date(2026, 12, 11))
    assert status == 0
    assert result['summary']['touched_usage_dates'] == ([] if unchanged else [str(day)])
    if unchanged:
        assert retained_day(schema, day) == before


@pytest.mark.parametrize('field', ['list_cost', 'effective_cost', 'credit_amount', 'net_cost'])
@pytest.mark.parametrize('old,new,unchanged', [(None, None, True), (None, '0', False),
    ('0', None, False), ('0', '-0.000000000', True)])
def test_ordinary_summary_preserves_null_mask_and_numeric_zero(schema, ordinary_daily, field, old, new, unchanged):
    run, feed, _ = ordinary_daily
    day = date(2026, 12, 1)
    feed[:] = rows(day)
    feed[0][field] = old
    assert run(date(2026, 12, 10))[0] == 0
    before = retained_day(schema, day)
    feed[0][field] = new
    status, result = run(date(2026, 12, 11))
    assert status == 0
    assert result['summary']['touched_usage_dates'] == ([] if unchanged else [str(day)])
    if unchanged:
        assert retained_day(schema, day) == before


@pytest.mark.parametrize('change', ['dimension', 'tags', 'add', 'remove', 'stored-identity', 'stored-partition'])
def test_ordinary_summary_real_business_changes_remain_strict(schema, ordinary_daily, change):
    run, feed, _ = ordinary_daily
    day = date(2026, 12, 1)
    feed[:] = rows(day)
    assert run(date(2026, 12, 10))[0] == 0
    if change == 'dimension':
        feed[0]['region'] = 'changed'
    elif change == 'tags':
        feed[0]['vendor_tags_json'] = '{"owner":"changed"}'
    elif change == 'add':
        feed.append({**feed[0], 'resource_name': 'new', 'summary_resource_name': 'new'})
    elif change == 'remove':
        feed.pop()
    else:
        with schema.begin() as connection:
            column, value = ('source_row_hash', 'different') if change == 'stored-identity' else ('export_partition_date', '2026-11-01')
            connection.execute(text('UPDATE cost_bq_export_summary_daily SET '+column+'=:value WHERE id=1'), {'value': value})
    status, result = run(date(2026, 12, 11))
    assert status == 0 and result['summary']['touched_usage_dates'] == [str(day)]


def test_ordinary_summary_duplicate_and_currency_fail_before_admission(schema, ordinary_daily):
    run, feed, _ = ordinary_daily
    day = date(2026, 12, 1)
    feed[:] = rows(day)
    assert run(date(2026, 12, 10))[0] == 0
    before = retained_day(schema, day)
    feed.append(deepcopy(feed[0]))
    status, result = run(date(2026, 12, 11))
    assert status == 1 and result['summary'] is None
    assert retained_day(schema, day) == before
    feed.pop()
    feed[0]['currency'] = 'CNY'
    status, result = run(date(2026, 12, 11))
    assert status == 1 and result['summary'] is None
    assert retained_day(schema, day) == before


def test_ordinary_summary_mixed_days_and_tolerance_baseline_do_not_drift(schema, ordinary_daily):
    run, feed, _ = ordinary_daily
    a, b, c = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)
    feed[:] = rows(a) + rows(b)
    assert run(date(2026, 12, 10))[0] == 0
    before = retained_day(schema, a)
    feed[0]['net_cost'] = '25.00006'
    feed[2]['region'] = 'real-change'
    feed.extend(rows(c))
    status, result = run(date(2026, 12, 11))
    assert status == 0 and result['summary']['touched_usage_dates'] == [str(b), str(c)]
    assert retained_day(schema, a) == before
    feed[0]['net_cost'] = '25.00012'
    status, result = run(date(2026, 12, 12))
    assert status == 0 and result['summary']['touched_usage_dates'] == [str(a)]
    assert snapshot(schema, a)[0]['inputs']['S']['generation'] != before[0]['inputs']['S']['generation']


@pytest.mark.parametrize('incomplete', ['S-running', 'S-unknown', 'A', 'D', 'writer', 'certificate', 'queue',
    'followup-parent', 'followup-kubernetes', 'followup-detail', 'D-generation'])
def test_ordinary_tolerance_cannot_hide_unfinished_or_wrong_generation_day(schema, ordinary_daily, incomplete):
    from cost_insight.jobs import state_store

    run, feed, _ = ordinary_daily
    day = date(2026, 12, 1)
    feed[:] = rows(day)
    assert run(date(2026, 12, 10))[0] == 0
    w = p.window('aws', ACCOUNT, day)
    with schema.begin() as connection:
        state = p.lock(connection, w)
        previous_generation = state['inputs']['S']['generation']
        if incomplete.startswith('S-'):
            state['inputs']['S'].update(status=incomplete[2:].lower(), lease_expires=0)
        elif incomplete in ('A', 'D'):
            state['inputs'][incomplete]['status'] = 'unknown'
        elif incomplete == 'writer':
            state['writer']['phase'] = 'unknown'
        elif incomplete == 'certificate':
            connection.execute(text('DELETE FROM '+p.PUBLICATION))
        elif incomplete == 'queue':
            state_store.mark_job_started(connection, p.queue_name(w), {'generation': state['queue_gen']})
            connection.execute(text("UPDATE cost_job_state SET last_status='pending' WHERE job_name=:name"),
                {'name': p.queue_name(w)})
        elif incomplete.startswith('followup-'):
            state['inputs']['S']['followup'][incomplete.removeprefix('followup-')] = 'pending'
        else:
            state['inputs']['D']['summary_generation'] = 'previous-summary'
        p.save(connection, state)
    feed[0]['net_cost'] = '25.000000004'
    _, result = run(date(2026, 12, 11))
    assert result['summary']['touched_usage_dates'] == [str(day)]
    with schema.connect() as connection:
        assert p.load(connection, w)['inputs']['S']['generation'] != previous_generation


def test_ordinary_summary_does_not_bypass_busy_source_token(schema, ordinary_daily):
    run, feed, _ = ordinary_daily
    day = date(2026, 12, 1)
    feed[:] = rows(day)
    assert run(date(2026, 12, 10))[0] == 0
    with schema.begin() as connection:
        state = p.lock(connection, p.window('aws', ACCOUNT, day))
        state['inputs']['S'].update(status='running', lease_expires=p.database_now(connection) + 3600)
        p.save(connection, state)
    before = retained_day(schema, day)
    feed[0]['net_cost'] = '25.000000004'
    status, result = run(date(2026, 12, 11))
    assert status == 1 and result['summary'] is None
    assert retained_day(schema, day) == before


def test_wrong_detail_generation_keeps_original_exact_equality_behavior(schema, ordinary_daily):
    run, feed, _ = ordinary_daily
    day = date(2026, 12, 1)
    feed[:] = rows(day)
    assert run(date(2026, 12, 10))[0] == 0
    with schema.begin() as connection:
        state = p.lock(connection, p.window('aws', ACCOUNT, day))
        state['inputs']['D']['summary_generation'] = 'previous-summary'
        p.save(connection, state)
    before = retained_day(schema, day)
    status, result = run(date(2026, 12, 11))
    assert status == 0 and result['summary']['touched_usage_dates'] == []
    assert retained_day(schema, day) == before


@pytest.mark.parametrize('explicit', ['export-start', 'export-end', 'earliest', 'usage', 'replacement', 'not-daily'])
def test_nonordinary_summary_entries_keep_strict_money_comparison(schema, ordinary_daily, explicit):
    run, feed, _ = ordinary_daily
    day = date(2026, 12, 1)
    feed[:] = rows(day)
    assert run(date(2026, 12, 10))[0] == 0
    options = {'daily_followup': True}
    if explicit == 'export-start':
        options['export_partition_start'] = day
    elif explicit == 'export-end':
        options['export_partition_end'] = day
    elif explicit == 'earliest':
        options['earliest_usage_date'] = day
    elif explicit in ('usage', 'replacement'):
        options.update(usage_start_date=day, usage_end_date=day,
                       replace_existing_usage_dates=explicit == 'replacement')
    else:
        options['daily_followup'] = False
    feed[0]['net_cost'] = '25.000000004'
    result = run_sync_aws_billing_summary(schema, settings=SETTINGS, account_id=ACCOUNT, source=SOURCE,
        fetch_rows=lambda **_: iter(deepcopy(feed)), queue_attribution=True, **options)
    assert result.touched_usage_dates == (day,)


def test_ordinary_summary_row_order_json_and_export_metadata_do_not_write(schema, ordinary_daily):
    run, feed, _ = ordinary_daily
    day = date(2026, 12, 1)
    feed[:] = [{**row, 'vendor_tags_json': '{"a":"1","b":"2"}'} for row in rows(day)]
    assert run(date(2026, 12, 10))[0] == 0
    before = retained_day(schema, day)
    feed.reverse()
    for row in feed:
        row.update(vendor_tags_json='{"b":"2", "a":"1"}', source_export_time='2026-12-11T01:00:00')
    status, result = run(date(2026, 12, 11))
    assert status == 0 and result['summary']['rows_written'] == 0
    assert retained_day(schema, day) == before


@pytest.mark.parametrize('phase', ['protected', 'copying'])
def test_ordinary_summary_tail_does_not_relax_historical_admission(schema, ordinary_daily, phase):
    run, feed, _ = ordinary_daily
    day = date(2026, 12, 1)
    feed[:] = rows(day)
    assert run(date(2026, 12, 10))[0] == 0
    baseline(schema, day=day, phase=phase)
    before = retained_day(schema, day)
    feed[0]['net_cost'] = '25.000000004'
    status, result = run(date(2026, 12, 11))
    if phase == 'copying':
        assert status == 1 and result['summary'] is None
        assert retained_day(schema, day) == before
    else:
        assert status == 0 and result['summary']['touched_usage_dates'] == [str(day)]
        assert snapshot(schema, day)[0]['mode'] == 'live'


def test_old_mode_keeps_raw_summary_replacement(schema, ordinary_daily, monkeypatch):
    run, feed, _ = ordinary_daily
    day = date(2026, 12, 1)
    feed[:] = rows(day)
    assert run(date(2026, 12, 10))[0] == 0
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'old')
    feed[0]['net_cost'] = '25.000000004'
    result = run_sync_aws_billing_summary(schema, settings=SETTINGS, account_id=ACCOUNT, source=SOURCE,
        fetch_rows=lambda **_: iter(deepcopy(feed)), queue_attribution=True, daily_followup=True)
    assert result.rows_written == 2 and result.touched_usage_dates == (day,)
    with schema.connect() as connection:
        assert connection.execute(text("SELECT net_cost FROM cost_bq_export_summary_daily WHERE resource_name='B'")).scalar_one() == 25.000000004


def test_original_broad_replay_stays_strict_for_healthy_overlap(schema, ordinary_daily):
    from cost_insight.common.config import load_settings
    from cost_insight.jobs import current_refresh

    run, feed, requests = ordinary_daily
    a, b = date(2026, 12, 1), date(2026, 12, 2)
    feed[:] = rows(a) + rows(b)
    assert run(date(2026, 12, 10))[0] == 0
    before = retained_day(schema, a)
    feed[2]['net_cost'] = '26'
    def fail(c, cursor, statement, *args):
        if statement.lstrip().startswith('INSERT INTO `cost_bq_export_summary_daily`'):
            raise RuntimeError('source write interrupted before recovery')
    event.listen(schema, 'before_cursor_execute', fail)
    try:
        with pytest.raises(p.CurrentConflict):
            run_sync_aws_billing_summary(schema, settings=SETTINGS, account_id=ACCOUNT, source=SOURCE,
                export_partition_start=a, export_partition_end=a,
                queue_attribution=True, daily_followup=True)
    finally:
        event.remove(schema, 'before_cursor_execute', fail)
    with schema.connect() as connection:
        replay = p.load(connection, p.window('aws', ACCOUNT, b))['inputs']['S']['replay']
        assert replay['arguments']['daily_followup'] is True
    assert retained_day(schema, a) == before
    feed[0]['net_cost'] = '25.000000004'
    settings = load_settings({'COST_INSIGHT_DB_URL': 'sqlite://',
        'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'})
    current_refresh.resume_inputs(schema, p.window('aws', ACCOUNT, b), settings=settings)
    with schema.connect() as connection:
        after = p.load(connection, p.window('aws', ACCOUNT, a))
        assert after['inputs']['S']['generation'] != before[0]['inputs']['S']['generation']
        assert p.queue(connection, after['W']) is not None
        assert after['inputs']['S']['scope'] == before[0]['inputs']['S']['scope']
    assert requests[-1]['export_partition_start'] == a
    assert requests[-1]['export_partition_end'] == a
    assert requests[-1]['earliest_usage_date'] == SETTINGS.earliest_usage_date


def test_automatic_month_boundary_fills_partial_and_missing_days_idempotently(schema, month_boundary_daily):
    run, feed, requests = month_boundary_daily
    a, b, c = date(2026, 11, 29), date(2026, 11, 30), date(2026, 12, 1)
    def sample(day, amount):
        return [{**rows(day)[0], 'list_cost': amount, 'effective_cost': amount, 'net_cost': amount}]
    feed[:] = sample(a, '66.323239263')
    assert run(c)[0] == 0
    feed[:] = sample(a, '191.654179303') + sample(b, '755.342565402') + sample(c, '10')
    status, result = run(date(2026, 12, 2))
    assert status == 0
    with schema.connect() as connection:
        amounts = dict(connection.execute(text('SELECT usage_date,round(sum(list_cost),9) '
            'FROM cost_bq_export_summary_daily GROUP BY usage_date')).all())
    assert amounts == {str(a): 191.654179303, str(b): 755.342565402, str(c): 10}
    assert result['summary']['touched_usage_dates'] == [str(a), str(b), str(c)]
    assert requests[-1]['export_partition_start'] == date(2026, 11, 1)
    assert requests[-1]['earliest_usage_date'] == a
    before = [snapshot(schema, day) for day in (a, b, c)]
    assert [round(item[1]['total_list_cost'], 9) for item in before] == [191.654179303, 755.342565402, 10]
    status, result = run(date(2026, 12, 3))
    assert status == 0 and result['summary']['rows_written'] == 0 and result['recovery']['completed'] == 0
    assert before == [snapshot(schema, day) for day in (a, b, c)]


@pytest.mark.parametrize('last_end', ['2026-11-01', '2026-12-01'])
@pytest.mark.parametrize('protection', ['protected', 'copying'])
def test_automatic_month_boundary_preserves_protected_and_missing_month_end(schema, month_boundary_daily, last_end, protection):
    from cost_insight.jobs import state_store
    from cost_insight.jobs.job_keys import source_job_name

    run, feed, _ = month_boundary_daily
    a, b, c = date(2026, 11, 29), date(2026, 11, 30), date(2026, 12, 1)
    feed[:] = rows(a) + rows(b) + rows(c)
    assert run(c)[0] == 0
    baseline(schema, day=a, phase=protection)
    def retained():
        with schema.connect() as connection:
            return ([p.load(connection, p.window('aws', ACCOUNT, day)) for day in (a, b)],
                [[dict(row) for row in connection.execute(text('SELECT * FROM '+table+
                    " WHERE usage_date IN ('2026-11-29','2026-11-30') ORDER BY usage_date")).mappings()]
                 for table in ('cost_bq_export_summary_daily', 'cost_unmatched_resource_daily',
                    'cost_attribution_daily', p.DAILY, p.PUBLICATION)])
    before = retained()
    with schema.begin() as connection:
        state_store.mark_job_succeeded(connection, source_job_name('sync_aws_billing_summary', vendor='aws', account_id=ACCOUNT),
            {'vendor': 'aws', 'account_id': ACCOUNT, 'export_partition_start': last_end, 'export_partition_end': last_end})
    feed[:] = [{**r, 'net_cost': '9'} for r in rows(a) + rows(c)]
    status, result = run(date(2026, 12, 1 if last_end == '2026-11-01' else 2))
    assert status == 0 and result['summary']['touched_usage_dates'] == [str(c)]
    assert retained() == before


@pytest.mark.parametrize('existing', [False, True])
def test_automatic_month_boundary_preserves_new_frontier_hole_but_not_ordinary_interior_hole(schema, month_boundary_daily, existing):
    from cost_insight.jobs import state_store

    run, feed, _ = month_boundary_daily
    a, b, c, d, e, f = [date.fromisoformat(day) for day in
        ('2026-11-29', '2026-11-30', '2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04')]
    feed[:] = [r for day in ((a, b, c, d, e, f) if existing else (d, e, f)) for r in rows(day)]
    assert run(c)[0] == 0
    before = [snapshot(schema, day) for day in (b, c)] if existing else None
    feed[:] = [{**r, 'net_cost': '9'} for day in (a, d, f) for r in rows(day)]
    status, result = run(date(2026, 12, 2))
    assert status == 0 and result['summary']['touched_usage_dates'] == [str(day) for day in (a, d, e, f)]
    if existing:
        assert [snapshot(schema, day) for day in (b, c)] == before
    else:
        with schema.connect() as connection:
            for day in (b, c):
                w = p.window('aws', ACCOUNT, day)
                assert state_store.get_job_state(connection, p.job_name(w)) is None
                assert p.queue(connection, w) is None
    assert snapshot(schema, e)[1]['total_list_cost'] == 0
    assert snapshot(schema, e)[2] == []


def test_manual_failure_does_not_widen_automatic_month_boundary_scope(schema, month_boundary_daily):
    run, feed, requests = month_boundary_daily
    def unavailable(**request):
        raise RuntimeError('manual provider failure before admission')
    with pytest.raises(RuntimeError, match='manual provider failure before admission'):
        run_sync_aws_billing_summary(schema, settings=SETTINGS, account_id=ACCOUNT, source=SOURCE,
            export_partition_start=date(2026, 9, 1), export_partition_end=date(2026, 12, 1),
            usage_start_date=date(2026, 11, 30), usage_end_date=date(2026, 11, 30), fetch_rows=unavailable)
    feed[:] = rows(date(2026, 12, 1))
    assert run(date(2026, 12, 2))[0] == 0
    assert requests[-1]['export_partition_start'] == date(2026, 12, 1)
    assert 'usage_end_date' not in requests[-1]


@pytest.mark.parametrize('interrupted', [False, True])
def test_automatic_month_boundary_failed_fetch_retries_same_guarded_window(schema, month_boundary_daily, monkeypatch, interrupted):
    from cost_insight.jobs import state_store
    from cost_insight.jobs import sync_aws_billing_summary as aws
    from cost_insight.jobs.job_keys import source_job_name

    run, feed, requests = month_boundary_daily
    a, b, c = date(2026, 11, 29), date(2026, 11, 30), date(2026, 12, 1)
    feed[:] = rows(a) + rows(c)
    assert run(c)[0] == 0
    baseline(schema, day=a)
    with schema.connect() as connection:
        protected = p.load(connection, p.window('aws', ACCOUNT, a))
    feed[:] = [{**r, 'net_cost': '9'} for day in (a, b, c) for r in rows(day)]
    original = aws.fetch_aws_split_cost_summary_rows
    def unavailable(**request):
        requests.append(request)
        raise RuntimeError('provider unavailable before admission')
    monkeypatch.setattr(aws, 'fetch_aws_split_cost_summary_rows', unavailable)
    assert run(date(2026, 12, 3))[0] == 1
    if interrupted:
        with schema.begin() as connection:
            job = source_job_name(aws.JOB_NAME, vendor='aws', account_id=ACCOUNT)
            state = state_store.get_job_state(connection, job)
            state_store.mark_job_started(connection, job, state.watermark)
    schema.dispose()
    monkeypatch.setattr(aws, 'fetch_aws_split_cost_summary_rows', original)
    status, result = run(date(2026, 12, 4))
    assert status == 0 and result['summary']['touched_usage_dates'] == [str(b), str(c)]
    assert requests[-1]['export_partition_start'] == date(2026, 11, 1)
    assert requests[-1]['earliest_usage_date'] == a
    with schema.connect() as connection:
        assert p.load(connection, p.window('aws', ACCOUNT, a)) == protected
    status, result = run(date(2026, 12, 5))
    assert status == 0 and result['summary']['rows_written'] == 0
    assert requests[-1]['export_partition_start'] == c
    assert requests[-1]['earliest_usage_date'] == SETTINGS.earliest_usage_date
    with schema.connect() as connection:
        job = source_job_name(aws.JOB_NAME, vendor='aws', account_id=ACCOUNT)
        assert 'month_boundary_export_start' not in state_store.get_job_state(connection, job).watermark


def test_automatic_month_boundary_sql_failure_replays_guard_outside_month_start(schema, month_boundary_daily, monkeypatch):
    from datetime import datetime

    from cost_insight.common.config import load_settings
    from cost_insight.jobs import current_refresh
    from cost_insight.jobs import sync_aws_billing_summary as aws

    run, feed, requests = month_boundary_daily
    a, b, c, d = date(2026, 11, 29), date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2)
    feed[:] = [r for day in (a, b, c, d) for r in rows(day)]
    assert run(c)[0] == 0
    baseline(schema, day=a)
    before_c = snapshot(schema, c)
    with schema.connect() as connection:
        protected = p.load(connection, p.window('aws', ACCOUNT, a))
    feed[:] = [{**r, 'net_cost': '9'} for day in (a, b, d) for r in rows(day)]
    def fail(c, cursor, statement, *args):
        if statement.lstrip().startswith('INSERT INTO `cost_bq_export_summary_daily`'):
            raise RuntimeError('source write unavailable throughout this invocation')
    event.listen(schema, 'before_cursor_execute', fail)
    try:
        assert run(d)[0] == 1
    finally:
        event.remove(schema, 'before_cursor_execute', fail)
    schema.dispose()
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2027, 1, 10, tzinfo=tz)
    monkeypatch.setattr(aws, 'datetime', Clock)
    settings = load_settings({'COST_INSIGHT_DB_URL': 'sqlite://',
        'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'})
    result = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, settings=settings)
    assert result['failed'] == [] and result['completed'] == 2
    assert requests[-1]['export_partition_start'] == date(2026, 11, 1)
    assert requests[-1]['export_partition_end'] == c
    assert requests[-1]['earliest_usage_date'] == a
    assert snapshot(schema, c) == before_c
    assert snapshot(schema, b)[1]['total_list_cost'] == 30
    with schema.connect() as connection:
        assert p.load(connection, p.window('aws', ACCOUNT, a)) == protected


def test_parent_empty_contradiction_remains_at_parent_stage(schema, monkeypatch):
    from cost_insight.jobs import current_refresh
    from cost_insight.jobs import sync_aws_parent_residual_allocations as parent
    daily_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    summary(schema, [{**r, 'source_allocation_scope': 'eks_parent_residual'} for r in rows()], daily_followup=True)
    monkeypatch.setattr(parent, 'fetch_aws_split_cost_parent_residual_allocation_rows', lambda **_: iter(()))
    with pytest.raises(RuntimeError, match='Empty parent source contradicts'):
        current_refresh.prepare_aws(schema, p.window('aws', ACCOUNT, DAY), settings=SETTINGS, source=SOURCE)
    with schema.connect() as c:
        followup = p.load(c, p.window('aws', ACCOUNT, DAY))['inputs']['S']['followup']
        assert followup['parent'] == 'pending' and followup['kubernetes'] == 'pending'


def test_null_money_and_zero_are_distinct_source_changes(schema, monkeypatch):
    full_attribution_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    publish(schema, rows())
    nullable = [{**r, 'net_cost': None} for r in rows()]
    assert summary(schema, nullable).touched_usage_dates == (DAY,)
    with schema.connect() as c:
        pending = p.load(c, p.window('aws', ACCOUNT, DAY))
        assert c.execute(text('SELECT COUNT(*) FROM cost_bq_export_summary_daily WHERE net_cost IS NULL')).scalar_one() == 2
    assert summary(schema, nullable).touched_usage_dates == ()
    with schema.connect() as c:
        assert p.load(c, p.window('aws', ACCOUNT, DAY)) == pending
    assert summary(schema, [{**r, 'net_cost': '0'} for r in rows()]).touched_usage_dates == (DAY,)


def test_queue_without_control_is_reported_without_inventing_input(schema, monkeypatch):
    from cost_insight.jobs import current_refresh, state_store
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    w = p.window('aws', ACCOUNT, DAY)
    with schema.begin() as c:
        state_store.mark_job_started(c, p.queue_name(w), {'generation': 'legacy-pending'})
        c.execute(text("UPDATE cost_job_state SET last_status='pending' WHERE job_name=:name"), {'name': p.queue_name(w)})
    result = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT)
    assert result['failed'] == [{'window': p.job_name(w), 'error': 'MissingCurrentControl'}]
    with schema.connect() as c:
        assert state_store.get_job_state(c, p.job_name(w)) is None
        assert p.queue(c, w) == 'legacy-pending'


@pytest.fixture
def stale_daily_detail(schema, ordinary_daily):
    run, feed, requests = ordinary_daily
    day, adjacent = date(2026, 12, 16), date(2026, 12, 15)
    feed[:] = rows(day) + rows(adjacent)
    assert run(date(2026, 12, 20))[0] == 0
    neighbor = retained_day(schema, adjacent)
    w = p.window('aws', ACCOUNT, day)
    with schema.connect() as c:
        old = p.load(c, w)
    feed[0]['net_cost'] = '26'
    run_sync_aws_billing_summary(schema, settings=SETTINGS, account_id=ACCOUNT, source=SOURCE,
        export_partition_start=day.replace(day=1), export_partition_end=day.replace(day=1),
        fetch_rows=lambda **_: iter(deepcopy(feed[:2])), queue_attribution=True, daily_followup=True)
    with schema.begin() as c:
        state = p.lock(c, w)
        slot = state['inputs']['D']
        slot.update(status='running', lease_expires=0)
        slot.pop('completion_proof', None)
        p.save(c, state)
        assert slot['summary_generation'] == old['inputs']['S']['generation']
        assert slot['summary_generation'] != state['inputs']['S']['generation']
        assert 'A' not in state['inputs']
        assert all(state['inputs']['S']['followup'][k] == 'pending' for k in ('parent', 'kubernetes', 'detail'))
        assert p.queue(c, w) is not None
    return run, feed, requests, w, adjacent, neighbor


@pytest.mark.parametrize('entry', ['daily', 'recover'])
def test_stale_expired_daily_detail_uses_new_summary_and_exact_ack(schema, stale_daily_detail, entry):
    from cost_insight.common.config import load_settings
    from cost_insight.jobs import current_refresh

    run, _, requests, w, adjacent, neighbor = stale_daily_detail
    summary_fetches = len(requests)
    with schema.connect() as c:
        before = p.load(c, w)
    publications, acknowledgements = [], []
    def observe(c, cursor, statement, *args):
        clean = ' '.join(statement.replace('`', '').split())
        if clean.startswith('INSERT INTO '+p.PUBLICATION):
            publications.append(True)
        if clean.startswith('DELETE FROM cost_job_state') and "last_status='pending'" in clean:
            acknowledgements.append(cursor.rowcount)
    event.listen(schema, 'after_cursor_execute', observe)
    try:
        if entry == 'daily':
            status, result = run(date(2026, 12, 21))
            assert status == 0
            assert result['recovery']['failed'] == [] and result['recovery']['completed'] == 1
        else:
            settings = load_settings({'COST_INSIGHT_DB_URL': 'sqlite://',
                'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'})
            result = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, settings=settings)
            assert result['failed'] == [] and result['completed'] == 1
            assert len(requests) == summary_fetches
        after = snapshot(schema, date.fromisoformat(w['usage_date']))
        state, certificate, _, queue = after
        assert state['inputs']['S'] == {**before['inputs']['S'], 'followup': {
            **before['inputs']['S']['followup'], 'parent': 'complete', 'kubernetes': 'complete', 'detail': 'complete'}}
        assert state['inputs']['D']['summary_generation'] == state['inputs']['S']['generation']
        assert state['inputs']['D']['token'] != before['inputs']['D']['token']
        assert state['inputs']['D']['scope'] == before['inputs']['D']['scope']
        assert state['inputs']['D']['status'] == state['inputs']['A']['status'] == 'complete'
        assert state['ack_receipt'] == p.ack_request(state, certificate) and queue is None
        assert publications == [True] and acknowledgements == [1]
        assert run(date(2026, 12, 22))[0] == 0
        assert snapshot(schema, date.fromisoformat(w['usage_date'])) == after
        assert publications == [True] and acknowledgements == [1]
    finally:
        event.remove(schema, 'after_cursor_execute', observe)
    assert retained_day(schema, adjacent) == neighbor


@pytest.mark.parametrize('drift', ['queue', 'summary', 'registry'])
def test_daily_detail_fetch_cannot_write_for_successor(schema, stale_daily_detail, monkeypatch, drift):
    from cost_insight.common.config import load_settings
    from cost_insight.jobs import current_refresh
    from cost_insight.jobs import sync_aws_unmatched_resources as resources
    from cost_insight.jobs.daily_attribution import enqueue_days

    _, feed, _, w, adjacent, neighbor = stale_daily_detail
    successor = []
    def fetch(**request):
        with schema.begin() as c:
            if drift == 'queue':
                enqueue_days(c, 'aws', ACCOUNT, [date.fromisoformat(w['usage_date'])])
            elif drift == 'summary':
                state = p.lock(c, w)
                state['inputs']['S']['generation'] = 'successor-summary'
                p.revoke(c, state)
                p.save(c, state)
            else:
                c.execute(text("UPDATE cost_sources SET source_table='synthetic.changed' WHERE vendor='aws' AND account_id=:account"),
                    {'account': ACCOUNT})
        successor.append(retained_day(schema, date.fromisoformat(w['usage_date'])))
        return iter(deepcopy(feed[:2]))
    monkeypatch.setattr(resources, 'fetch_aws_split_cost_unmatched_resource_rows', fetch)
    settings = load_settings({'COST_INSIGHT_DB_URL': 'sqlite://',
        'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'})
    result = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, settings=settings)
    assert result['completed'] == 0
    assert result['failed'] == [{'window': p.job_name(w), 'error': 'CurrentConflict'}]
    assert len(successor) == 1
    assert retained_day(schema, date.fromisoformat(w['usage_date'])) == successor[0]
    assert retained_day(schema, adjacent) == neighbor


@pytest.mark.parametrize('phase', ['after_parent', 'after_detail', 'attribution', 'publication', 'ack'])
def test_daily_recovery_queue_change_never_publishes_or_acks_successor(schema, stale_daily_detail, monkeypatch, phase):
    from cost_insight.common.config import load_settings
    from cost_insight.jobs import current_refresh
    from cost_insight.jobs import refresh_attribution_daily as attribution
    from cost_insight.jobs import sync_aws_parent_residual_allocations as parent
    from cost_insight.jobs import sync_aws_unmatched_resources as resources
    from cost_insight.jobs.daily_attribution import enqueue_days

    _, _, _, w, adjacent, neighbor = stale_daily_detail
    successor = []
    def supersede():
        with schema.begin() as c:
            enqueue_days(c, 'aws', ACCOUNT, [date.fromisoformat(w['usage_date'])])
        successor.append(retained_day(schema, date.fromisoformat(w['usage_date'])))
    if phase in ('after_parent', 'after_detail', 'attribution'):
        module, name = {
            'after_parent': (parent, 'run_sync_aws_parent_residual_allocations'),
            'after_detail': (resources, 'run_sync_aws_unmatched_resources'),
            'attribution': (attribution, '_stage_split_day'),
        }[phase]
        original = getattr(module, name)
        def interrupted(*args, **kwargs):
            result = original(*args, **kwargs)
            supersede()
            return result
    else:
        module, name = p, 'materialize' if phase == 'publication' else 'acknowledge'
        original = getattr(module, name)
        def interrupted(*args, **kwargs):
            supersede()
            return original(*args, **kwargs)
    monkeypatch.setattr(module, name, interrupted)
    settings = load_settings({'COST_INSIGHT_DB_URL': 'sqlite://',
        'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'})
    result = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, settings=settings)
    assert result['completed'] == 0
    assert result['failed'] == [{'window': p.job_name(w), 'error': 'CurrentConflict'}]
    assert len(successor) == 1
    assert retained_day(schema, date.fromisoformat(w['usage_date'])) == successor[0]
    assert retained_day(schema, adjacent) == neighbor


def test_completed_daily_followup_without_queue_is_noop(schema, ordinary_daily):
    from cost_insight.common.config import load_settings
    from cost_insight.jobs import current_refresh

    run, feed, _ = ordinary_daily
    day = date(2026, 12, 16)
    feed[:] = rows(day)
    assert run(date(2026, 12, 20))[0] == 0
    before = retained_day(schema, day)
    settings = load_settings({'COST_INSIGHT_DB_URL': 'sqlite://',
        'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'})
    w = p.window('aws', ACCOUNT, day)
    guard = current_refresh.resume_inputs(schema, w, settings=settings)
    current_refresh.resume_window(schema, w, transaction_guard=guard)
    p.acknowledge(schema, w, before[0]['ack_receipt'],
        transaction_guard=lambda _: pytest.fail('historical exact receipt must remain a no-op'))
    assert retained_day(schema, day) == before


@pytest.mark.parametrize('invalid', ['lease', 'scope', 'profile', 'request'])
def test_stale_daily_detail_preserves_lease_and_replay_identity(schema, stale_daily_detail, invalid):
    from cost_insight.common.config import load_settings
    from cost_insight.jobs import current_refresh

    _, _, _, w, adjacent, neighbor = stale_daily_detail
    with schema.begin() as c:
        state = p.lock(c, w)
        slot = state['inputs']['D']
        if invalid == 'lease':
            slot['lease_expires'] = p.database_now(c) + 3600
        elif invalid == 'scope':
            slot['scope']['usage_start'] = '2026-12-01'
        elif invalid == 'profile':
            slot['replay']['profile'] = 'aws_cur_legacy_v1'
        else:
            slot['replay']['request']['usage_start_date'] = '2026-12-01'
        p.save(c, state)
    before = retained_day(schema, date.fromisoformat(w['usage_date']))
    settings = load_settings({'COST_INSIGHT_DB_URL': 'sqlite://',
        'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'})
    result = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, settings=settings)
    assert result['completed'] == 0
    assert result['failed'] == [{'window': p.job_name(w), 'error': 'CurrentConflict'}]
    assert retained_day(schema, date.fromisoformat(w['usage_date'])) == before
    assert retained_day(schema, adjacent) == neighbor


def test_recovery_resumes_aws_after_parent_without_reimporting_summary(schema, monkeypatch):
    from cost_insight.common.config import load_settings
    from cost_insight.jobs import current_refresh
    from cost_insight.jobs import sync_aws_parent_residual_allocations as parent
    from cost_insight.jobs import sync_aws_unmatched_resources as resources
    daily_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    items = rows()
    summary(schema, items, daily_followup=True)
    monkeypatch.setattr(parent, 'fetch_aws_split_cost_parent_residual_allocation_rows', lambda **_: iter(()))
    monkeypatch.setattr(resources, 'fetch_aws_split_cost_unmatched_resource_rows', lambda **_: iter(items))
    fired = []
    # No EKS rows => the real K stage is an evidence-backed no-op. Inject D SQL
    # instead, after both prerequisites have durably completed.
    def fail_detail(c, cursor, statement, *args):
        if not fired and statement.lstrip().startswith('DELETE FROM `cost_unmatched_resource_daily`'):
            fired.append(True)
            raise RuntimeError('D failure')
    event.listen(schema, 'before_cursor_execute', fail_detail)
    try:
        with pytest.raises(p.CurrentConflict):
            current_refresh.prepare_aws(schema, p.window('aws', ACCOUNT, DAY), settings=SETTINGS, source=SOURCE)
    finally:
        event.remove(schema, 'before_cursor_execute', fail_detail)
    assert fired
    with schema.connect() as c:
        before = p.load(c, p.window('aws', ACCOUNT, DAY))
    assert before['inputs']['S']['followup']['parent'] == 'complete'
    assert before['inputs']['S']['followup']['kubernetes'] == 'complete'
    monkeypatch.setattr(parent, 'fetch_aws_split_cost_parent_residual_allocation_rows',
                        lambda **_: pytest.fail('completed parent repeated'))
    settings = load_settings({'COST_INSIGHT_DB_URL': 'sqlite://', 'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'})
    recovered = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, settings=settings)
    assert recovered['failed'] == []
    assert recovered['completed'] == 1
    after = snapshot(schema)
    assert after[0]['inputs']['S']['generation'] == before['inputs']['S']['generation']
    assert all(after[0]['inputs']['S']['followup'][k] == 'complete' for k in ('parent', 'kubernetes', 'detail'))


@pytest.mark.parametrize('width', [1, 3])
def test_failed_summary_replays_its_original_wide_scope_once(schema, monkeypatch, width):
    from datetime import timedelta

    from cost_insight.common.config import load_settings
    from cost_insight.jobs import current_refresh
    from cost_insight.jobs import sync_aws_billing_summary as source_summary
    from cost_insight.jobs import sync_aws_parent_residual_allocations as parent
    from cost_insight.jobs import sync_aws_unmatched_resources as resources
    daily_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    days = [DAY + timedelta(days=i) for i in range(width)]
    items = [r for day in days for r in rows(day)]
    fired = []
    def fail(c, cursor, statement, *args):
        if not fired and statement.lstrip().startswith('INSERT INTO `cost_bq_export_summary_daily`'):
            fired.append(True)
            raise RuntimeError('source SQL failure')
    event.listen(schema, 'before_cursor_execute', fail)
    try:
        with pytest.raises(p.CurrentConflict):
            summary(schema, items, daily_followup=True)
    finally:
        event.remove(schema, 'before_cursor_execute', fail)
    assert fired
    fetches = []
    def fetch_summary(**request):
        fetches.append(request)
        return iter(items)
    monkeypatch.setattr(source_summary, 'fetch_aws_split_cost_summary_rows', fetch_summary)
    monkeypatch.setattr(parent, 'fetch_aws_split_cost_parent_residual_allocation_rows', lambda **_: iter(()))
    monkeypatch.setattr(resources, 'fetch_aws_split_cost_unmatched_resource_rows',
        lambda **kw: iter([r for r in items if str(kw['usage_start_date']) <= r['usage_date'] <= str(kw['usage_end_date'])]))
    settings = load_settings({'COST_INSIGHT_DB_URL': 'sqlite://', 'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'})
    schema.dispose()
    result = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, settings=settings)
    assert result['failed'] == [] and result['completed'] == width
    assert len(fetches) == 1
    assert fetches[0]['export_partition_start'] == DAY
    for day in days:
        assert snapshot(schema, day)[1]['total_list_cost'] == 30


def test_authoritative_aws_interior_empty_day_can_finish_real_s_d_a_zero(schema, monkeypatch):
    from datetime import timedelta

    from cost_insight.common.config import load_settings
    from cost_insight.jobs import current_refresh
    from cost_insight.jobs import sync_aws_parent_residual_allocations as parent
    from cost_insight.jobs import sync_aws_unmatched_resources as resources
    daily_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    middle = DAY + timedelta(days=1)
    end = DAY + timedelta(days=2)
    summary(schema, rows(middle))
    detail(schema, rows(middle), start=middle, end=middle)
    assert drain_days(schema, 'aws', ACCOUNT, lambda day: attribute(schema, day)) == []
    incoming = rows(DAY) + rows(end)
    summary(schema, incoming, daily_followup=True)
    monkeypatch.setattr(parent, 'fetch_aws_split_cost_parent_residual_allocation_rows', lambda **_: iter(()))
    monkeypatch.setattr(resources, 'fetch_aws_split_cost_unmatched_resource_rows',
        lambda **kw: iter([r for r in incoming if str(kw['usage_start_date']) <= r['usage_date'] <= str(kw['usage_end_date'])]))
    settings = load_settings({'COST_INSIGHT_DB_URL': 'sqlite://', 'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'})
    result = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, settings=settings)
    assert result['failed'] == [] and result['completed'] == 3
    state, cert, output, queue = snapshot(schema, middle)
    assert cert['total_list_cost'] == 0 and cert['output_row_count'] == 0 and output == [] and queue is None
    assert state['inputs']['D']['status'] == 'complete'
    assert state['ack_receipt'] == p.ack_request(state, cert)


def test_today_source_failure_does_not_gate_old_d_only_cli_recovery(schema, monkeypatch):
    from cost_insight.common.config import load_settings
    from cost_insight.jobs import cli
    from cost_insight.jobs import sync_aws_billing_summary as source_summary
    daily_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    publish(schema, rows())
    fired = []
    def fail(c, cursor, statement, *args):
        if not fired and statement.startswith('INSERT INTO '+p.DAILY):
            fired.append(True)
            raise RuntimeError('writer interrupted')
    event.listen(schema, 'before_cursor_execute', fail)
    try:
        with pytest.raises(p.CurrentConflict):
            detail(schema, [{**r, 'vendor_tags_json': '{"display":"updated"}'} for r in rows()])
    finally:
        event.remove(schema, 'before_cursor_execute', fail)
    def unavailable(**_):
        raise RuntimeError('provider unavailable today')
    monkeypatch.setattr(source_summary, 'fetch_aws_split_cost_summary_rows', unavailable)
    monkeypatch.setattr(cli, 'get_settings', lambda **_: load_settings({'COST_INSIGHT_DB_URL': 'sqlite://',
        'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'}))
    monkeypatch.setattr(cli, 'build_engine', lambda _: schema)
    assert cli.main(['sync-aws-billing-summary', '--account-id', ACCOUNT, '--daily-attribution']) == 1
    assert snapshot(schema)[1]['total_list_cost'] == 30


def baseline(engine, *, day=DAY, kind='history_snapshot_v1', phase='protected'):
    from sqlalchemy import inspect

    from cost_insight.jobs import resource_essd as e
    from test_resource_current_review_regressions import _SCHEMA_BY_TABLE
    if not inspect(engine).has_table('cost_resource_serving_publication'):
        with engine.begin() as c:
            c.execute(text(_SCHEMA_BY_TABLE['cost_resource_serving_publication']))
    w = p.window('aws', ACCOUNT, day)
    with engine.begin() as c:
        state = p.lock(c, w)
        cert = p.verify_certificate(c, w)
        pointer = {**w, 'active_materialization_version': 'historical-native', 'currency': 'USD',
            'source_row_count': cert['source_row_count'], 'total_list_cost': cert['total_list_cost'],
            'detail_list_cost': 30}
        columns = tuple(pointer)
        c.execute(text('INSERT INTO cost_resource_serving_publication ('+','.join(columns)+') VALUES ('+
            ','.join(':'+k for k in columns)+')'), pointer)
        pointer = dict(c.execute(text('SELECT * FROM cost_resource_serving_publication WHERE '+p.where()), w).mappings().one())
        registry = dict(c.execute(text('SELECT * FROM cost_sources WHERE vendor=:vendor AND account_id=:account_id'), w).mappings().one())
        frozen = {'rows': 2, 'last_id': 2, 'source_digest': 'a'*64,
            'totals': {key: '0' if key in ('fallback_list_cost', 'credit_amount') else '30' for key in e.AMOUNTS},
            'nulls': {key: 0 for key in e.AMOUNTS}}
        if kind == 'history_snapshot_essd_v2':
            counts = {p.DAILY: 2, e.DISKS: 0, e.MEMBERS: 0}
            frozen = {'source': frozen, 'output': {'format': e.FORMAT, 'logical_rows': 2,
                'output_digest': cert['output_digest'], 'physical_batches': 1, 'physical_counts': counts},
                'active_version': 'historical-native', 'runtime': {'source_commit': 'd9af1f21918486df1753ae49dab104d02a7c4d10'}}
            progress = {'counts': counts}
        else:
            progress = frozen
        state.update(mode='snapshot_only', source_revision=0, inputs={}, queue_gen=None,
                     queue_fulfilled=None, ack_receipt=None, writer={'epoch': 1, 'phase': phase, 'last_seq': 1})
        state['baseline_provenance'] = {'kind': kind, 'owner': {'run_id': 'history-fixture',
            'manifest_sha256': 'b'*64, 'window_id': 'w1', 'batch_size': 400}, 'frozen': frozen,
            'registry_digest': p.digest(registry), 'progress': progress, 'active_version': 'historical-native',
            'pointer_digest': p.digest(pointer), 'public_watermark_digest': None, 'output_digest': cert['output_digest']}
        if kind == 'history_snapshot_v1':
            state['baseline_provenance']['last_chunk_digest'] = 'c'*64
        p.save(c, state)
        c.execute(text('UPDATE '+p.PUBLICATION+' SET source_revision=0, refresh_epoch=0 WHERE '+p.where()), w)
    return state


def test_real_summary_can_take_over_only_completed_ordinary_baseline(schema, monkeypatch):
    full_attribution_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    items = rows()
    publish(schema, items)
    original = baseline(schema)
    # A matching source overlap does not need to acquire baseline ownership.
    assert summary(schema, items).touched_usage_dates == ()
    with schema.connect() as c:
        assert p.load(c, p.window('aws', ACCOUNT, DAY)) == original
    changed = [{**r, 'resource_name': r['resource_name']+'-revised'} for r in items]
    summary(schema, changed)
    with schema.connect() as c:
        state = p.load(c, p.window('aws', ACCOUNT, DAY))
        assert state['mode'] == 'live'
        assert state['baseline_provenance'] == original['baseline_provenance']
        assert 'A' not in state['inputs'] and state['ack_receipt'] is None
        assert c.execute(text('SELECT COUNT(*) FROM '+p.PUBLICATION)).scalar_one() == 0
    detail(schema, changed)
    assert drain_days(schema, 'aws', ACCOUNT, lambda day: attribute(schema, day)) == []
    assert sorted(r['resource_name'] for r in snapshot(schema)[2]) == ['B-revised', 'C-revised']


def test_sparse_equal_total_changes_do_not_touch_middle_day(schema, monkeypatch):
    from datetime import timedelta
    full_attribution_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    days = [DAY + timedelta(days=i) for i in range(3)]
    for day in days:
        items = rows(day)
        summary(schema, items)
        detail(schema, items, start=day, end=day)
        assert drain_days(schema, 'aws', ACCOUNT, lambda day: attribute(schema, day)) == []
    middle = snapshot(schema, days[1])
    incoming = [r for day in days for r in rows(day)]
    for r in incoming:
        if r['usage_date'] != str(days[1]):
            r['resource_name'] += '-same-total-change'
    result = summary(schema, incoming)
    assert result.touched_usage_dates == (days[0], days[2])
    assert snapshot(schema, days[1]) == middle
    for day in (days[0], days[2]):
        detail(schema, [r for r in incoming if r['usage_date'] == str(day)], start=day, end=day)
    assert drain_days(schema, 'aws', ACCOUNT, lambda day: attribute(schema, day)) == []
    assert snapshot(schema, days[1]) == middle
    for day in (days[0], days[2]):
        assert sorted(r['resource_name'] for r in snapshot(schema, day)[2]) == ['B-same-total-change', 'C-same-total-change']
        assert snapshot(schema, day)[1]['total_list_cost'] == 30


def test_explicit_force_can_repair_serving_without_recalculating_attribution(schema, monkeypatch):
    from cost_insight.jobs.materialize_resource_serving import run_materialize_resource_serving
    full_attribution_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    publish(schema, rows())
    with schema.begin() as c:
        c.execute(text('UPDATE '+p.DAILY+' SET list_cost=99'))
        before = p.load(c, p.window('aws', ACCOUNT, DAY))
    run_materialize_resource_serving(schema, start_date=DAY, end_date=DAY, vendor='aws', account_id=ACCOUNT, force=True)
    after = snapshot(schema)
    assert after[0]['inputs']['A'] == before['inputs']['A']
    assert after[1]['total_list_cost'] == 30
    assert sorted(r['list_cost'] for r in after[2]) == [5, 25]


def test_incremental_detail_absence_is_not_deletion(schema, monkeypatch):
    full_attribution_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    publish(schema, rows())
    before = snapshot(schema)
    detail(schema, [])
    assert snapshot(schema) == before
    detail(schema, [rows()[0]])
    assert snapshot(schema) == before


@pytest.mark.parametrize('damage', ['copying', 'frozen', 'pointer', 'public', 'actual', 'wrong-v2-identity', 'source-currency', 'source-partition'])
def test_unreleased_or_damaged_baseline_is_never_revoked(schema, monkeypatch, damage):
    from cost_insight.jobs import state_store
    full_attribution_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    items = rows()
    publish(schema, items)
    baseline(schema, kind='history_snapshot_essd_v2' if damage == 'wrong-v2-identity' else 'history_snapshot_v1')
    w = p.window('aws', ACCOUNT, DAY)
    with schema.begin() as c:
        state = p.lock(c, w)
        if damage == 'copying':
            state['writer']['phase'] = 'copying'
        elif damage == 'frozen':
            state['baseline_provenance']['progress']['rows'] = 1
        elif damage == 'pointer':
            c.execute(text('UPDATE cost_resource_serving_publication SET total_list_cost=99'))
        elif damage == 'public':
            state_store.mark_job_succeeded(c, f'pub_billing:aws:{ACCOUNT}:{DAY}', {'stage': 'complete'})
        elif damage == 'actual':
            c.execute(text('UPDATE '+p.DAILY+' SET list_cost=99'))
        p.save(c, state)
        before = p.canonical(state)
        cert = dict(c.execute(text('SELECT * FROM '+p.PUBLICATION)).mappings().one())
    changed = [{**r, 'net_cost': '9'} for r in items]
    if damage == 'source-currency':
        changed = [{**r, 'currency': 'CNY'} for r in changed]
    elif damage == 'source-partition':
        changed = [{**r, 'export_partition_date': '2026-11-01'} for r in changed]
    with pytest.raises(p.CurrentConflict):
        summary(schema, changed)
    with schema.connect() as c:
        assert p.canonical(p.load(c, w)) == before
        assert dict(c.execute(text('SELECT * FROM '+p.PUBLICATION)).mappings().one()) == cert
