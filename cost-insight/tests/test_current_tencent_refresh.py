"""Tencent complete bill partitions are not interchangeable with usage-day EOF."""
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import text

from cost_insight.common.config import TENCENT_CI_SOURCE, TencentBillingSettings
from cost_insight.jobs import resource_current as p
from cost_insight.jobs.allocate_tencent_ci_cost import run_allocate_tencent_ci_cost
from cost_insight.jobs.daily_attribution import enqueue_days
from cost_insight.jobs.sync_tencent_billing_summary import run_sync_tencent_billing_summary
from cost_insight.sources.tencent_billing import TencentBillPage
from test_resource_current_review_regressions import full_attribution_schema
from test_resource_current_review_regressions import schema as schema  # noqa: PLC0414
from test_sync_tencent_billing_summary import _detail

DAY = date(2026, 12, 1)
ACCOUNT = TENCENT_CI_SOURCE[1]
SETTINGS = TencentBillingSettings(account_id=ACCOUNT, page_size=2)


def setup(engine):
    full_attribution_schema(engine)
    with engine.begin() as c:
        c.execute(text('ALTER TABLE roster_employees ADD COLUMN is_active INTEGER DEFAULT 1'))
        c.execute(text('CREATE TABLE ci_l1_builds(start_time TEXT,completion_time TEXT,cloud_phase TEXT,author TEXT,org TEXT,repo TEXT,run_seconds NUMERIC,total_seconds NUMERIC)'))


def import_day(engine, item, bill_day=DAY):
    return run_sync_tencent_billing_summary(engine, settings=SETTINGS,
        bill_day_start=bill_day, bill_day_end=bill_day, now=datetime(2026, 12, 3, tzinfo=UTC),
        fetch_page=lambda **_: TencentBillPage((item,), 1, None),
        fetch_month_summary=lambda **_: pytest.fail('unexpected month fetch'), sleep=lambda _: None)


def test_tencent_repeated_complete_partition_preserves_pending_generation_and_a(schema, monkeypatch):
    setup(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    item = _detail(1, day=str(DAY))
    import_day(schema, item)
    run_allocate_tencent_ci_cost(schema, start_date=DAY, end_date=DAY)
    w = p.window('tencent', ACCOUNT, DAY)
    with schema.begin() as c:
        enqueue_days(c, 'tencent', ACCOUNT, [DAY])
        before = p.lock(c, w)
        generation = p.queue(c, w)
    result = import_day(schema, item)
    assert result.touched_usage_dates == ()
    with schema.connect() as c:
        assert p.load(c, w) == before
        assert p.queue(c, w) == generation
    # Same amount, different resource is a real change, not a sum/count no-op.
    revised = {**item, 'ResourceId': 'eks-revised'}
    assert import_day(schema, revised).touched_usage_dates == (DAY,)
    run_allocate_tencent_ci_cost(schema, start_date=DAY, end_date=DAY)
    with schema.connect() as c:
        certificate = p.verify_certificate(c, w)
        assert certificate['total_list_cost'] == 2
        assert c.execute(text('SELECT COUNT(*) FROM cost_bq_export_summary_daily')).scalar_one() == 1
        assert p.load(c, w)['inputs']['S']['generation'] != before['inputs']['S']['generation']


def test_incomplete_tencent_partition_total_never_revokes_or_replaces(schema, monkeypatch):
    setup(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    item = _detail(1, day=str(DAY))
    import_day(schema, item)
    run_allocate_tencent_ci_cost(schema, start_date=DAY, end_date=DAY)
    w = p.window('tencent', ACCOUNT, DAY)
    with schema.connect() as c:
        before = p.load(c, w)
        certificate = dict(p.verify_certificate(c, w))
    with pytest.raises(p.CurrentConflict):
        run_sync_tencent_billing_summary(schema, settings=SETTINGS, bill_day_start=DAY, bill_day_end=DAY,
            fetch_page=lambda **_: TencentBillPage(({**item, 'ResourceId': 'partial-revision'},), 2, None),
            fetch_month_summary=lambda **_: pytest.fail('unexpected month fetch'), sleep=lambda _: None)
    with schema.connect() as c:
        assert p.load(c, w) == before
        assert dict(p.verify_certificate(c, w)) == certificate
        assert c.execute(text('SELECT COUNT(*) FROM cost_bq_export_summary_daily')).scalar_one() == 1


def test_failed_tencent_source_resumes_original_bill_day_not_today_schedule(schema, monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy import event

    from cost_insight.jobs import current_refresh
    from cost_insight.jobs import sync_tencent_billing_summary as source
    setup(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    item = _detail(1, day=str(DAY))
    settings = TencentBillingSettings(account_id=ACCOUNT, page_size=2, earliest_bill_day=DAY, import_lag_days=1)
    fired = []
    def fail(c, cursor, statement, *args):
        if not fired and statement.lstrip().startswith('INSERT INTO `cost_bq_export_summary_daily`'):
            fired.append(True)
            raise RuntimeError('source SQL failure')
    event.listen(schema, 'before_cursor_execute', fail)
    try:
        with pytest.raises(p.CurrentConflict):
            run_sync_tencent_billing_summary(schema, settings=settings, now=datetime(2026, 12, 2, tzinfo=UTC),
                queue_attribution=True, fetch_page=lambda **_: TencentBillPage((item,), 1, None),
                fetch_month_summary=lambda **_: pytest.fail('unexpected month fetch'), sleep=lambda _: None)
    finally:
        event.remove(schema, 'before_cursor_execute', fail)
    assert fired
    fetched = []
    def fetch(**request):
        fetched.append(request['bill_day'])
        return TencentBillPage((item,), 1, None)
    monkeypatch.setattr(source, 'fetch_tencent_bill_detail_page', fetch)
    schema.dispose()
    result = current_refresh.recover(schema, vendor='tencent', account_id=ACCOUNT,
        settings=SimpleNamespace(tencent_billing=settings))
    assert result['failed'] == [] and result['completed'] == 1
    assert fetched == [DAY]
    with schema.connect() as c:
        state = p.load(c, p.window('tencent', ACCOUNT, DAY))
        cert = p.verify_certificate(c, state['W'])
        assert cert['total_list_cost'] == 2
        assert state['ack_receipt'] == p.ack_request(state, cert)


def test_new_bill_day_can_change_an_older_usage_day_without_deleting_other_bill_partition(schema, monkeypatch):
    setup(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    import_day(schema, _detail(1, day=str(DAY)))
    second = DAY + timedelta(days=1)
    late = _detail(2, day=str(second))
    late['FeeBeginTime'] = f'{DAY} 01:00:00'
    late['FeeEndTime'] = f'{DAY} 02:00:00'
    assert import_day(schema, late, second).touched_usage_dates == (DAY,)
    run_allocate_tencent_ci_cost(schema, start_date=DAY, end_date=DAY)
    with schema.connect() as c:
        certificate = p.verify_certificate(c, p.window('tencent', ACCOUNT, DAY))
        assert certificate['total_list_cost'] == 4
        assert c.execute(text('SELECT COUNT(DISTINCT export_partition_date) FROM cost_bq_export_summary_daily')).scalar_one() == 2
