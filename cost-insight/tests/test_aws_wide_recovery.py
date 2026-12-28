"""Original wide replay is not a guarded single-day follow-up proof."""
from copy import deepcopy
from datetime import timedelta

import pytest
from sqlalchemy import event, text

from cost_insight.common.config import load_settings
from cost_insight.jobs import current_refresh as cr
from cost_insight.jobs import resource_current as p
from cost_insight.jobs import sync_aws_parent_residual_allocations as parent
from cost_insight.jobs import sync_aws_unmatched_resources as dm
from cost_insight.jobs.daily_attribution import enqueue_days
from test_current_refresh import (
    ACCOUNT,
    DAY,
    SETTINGS,
    SOURCE,
    daily_schema,
    retained_day,
    rows,
    summary,
)
from test_resource_current_review_regressions import schema as schema  # noqa: PLC0414

NEXT = DAY + timedelta(days=1)


def settings():
    return load_settings({'COST_INSIGHT_DB_URL': 'sqlite://',
        'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'})


@pytest.fixture
def wide_detail(schema, monkeypatch):
    daily_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    feed = rows() + rows(NEXT)
    requests = []
    def fetch(**request):
        requests.append(request)
        return iter(deepcopy(feed))
    monkeypatch.setattr(dm, 'fetch_aws_split_cost_unmatched_resource_rows', fetch)

    def seed(*, followup, status):
        summary(schema, feed, daily_followup=followup)
        def fail(c, cursor, statement, *args):
            if statement.replace('`', '').lstrip().startswith('DELETE FROM cost_unmatched_resource_daily'):
                raise RuntimeError('original wide D interrupted')
        event.listen(schema, 'before_cursor_execute', fail)
        try:
            with pytest.raises(p.CurrentConflict):
                dm.run_sync_aws_unmatched_resources(schema, settings=SETTINGS, account_id=ACCOUNT,
                    source=SOURCE, usage_start_date=DAY, usage_end_date=NEXT,
                    replace_existing_usage_dates=True, split_replacement_by_day=True)
        finally:
            event.remove(schema, 'before_cursor_execute', fail)
        with schema.begin() as c:
            for day in (DAY, NEXT):
                state = p.lock(c, p.window('aws', ACCOUNT, day))
                slot = state['inputs']['D']
                slot.update(status=status, lease_expires=0)
                p.save(c, state)
                assert slot['scope']['usage_start'] == str(DAY)
                assert slot['scope']['usage_end'] == str(NEXT)
                assert slot['replay']['arguments']['allow_empty_replacement'] is False
        requests.clear()
        return feed, requests
    return seed


@pytest.mark.parametrize('status', ['failed', 'unknown', 'running'])
def test_original_wide_detail_replays_without_single_day_followup(schema, wide_detail, status):
    _, requests = wide_detail(followup=False, status=status)
    w = p.window('aws', ACCOUNT, DAY)
    scopes = [retained_day(schema, day)[0]['inputs']['D']['scope'] for day in (DAY, NEXT)]
    assert cr.resume_inputs(schema, w, settings=settings()) is None
    cr.resume_window(schema, w)
    assert len(requests) == 1
    assert requests[0]['usage_start_date'] == DAY and requests[0]['usage_end_date'] == NEXT
    for day, scope in zip((DAY, NEXT), scopes, strict=True):
        state = retained_day(schema, day)[0]
        assert state['inputs']['D']['scope'] == scope
        assert state['inputs']['D']['status'] == 'complete'
        assert 'summary_generation' not in state['inputs']['D']
    with schema.connect() as c:
        state = p.load(c, w)
        assert p.queue(c, w) is None
        assert state['ack_receipt'] == p.ack_request(state, p.verify_certificate(c, w))


@pytest.mark.parametrize('status', ['failed', 'unknown', 'running'])
@pytest.mark.parametrize('successor', ['none', 'target', 'other'])
def test_single_day_followup_refuses_unproven_wide_detail_without_writes(schema, wide_detail, status, successor):
    _, requests = wide_detail(followup=True, status=status)
    if successor != 'none':
        day = DAY if successor == 'target' else NEXT
        summary(schema, [{**r, 'net_cost': '26'} for r in rows(day)], daily_followup=True)
    before = [retained_day(schema, day) for day in (DAY, NEXT)]
    with pytest.raises(p.CurrentConflict, match='exact single-day scope'):
        cr.resume_inputs(schema, p.window('aws', ACCOUNT, DAY), settings=settings())
    assert requests == []
    assert [retained_day(schema, day) for day in (DAY, NEXT)] == before


@pytest.mark.parametrize('changed_day', [DAY, NEXT], ids=['target', 'other'])
def test_wide_producer_guard_is_not_a_manifest_summary_proof(schema, wide_detail, monkeypatch, changed_day):
    feed, _ = wide_detail(followup=True, status='failed')
    w = p.window('aws', ACCOUNT, DAY)
    with schema.begin() as c:
        guard = cr._aws_followup_guard(c, w, SOURCE)
        old_other_s = p.load(c, p.window('aws', ACCOUNT, NEXT))['inputs']['S']['generation']
    successor = []
    def fetch(**request):
        summary(schema, [{**r, 'net_cost': '26'} for r in rows(changed_day)], daily_followup=True)
        successor.append([retained_day(schema, day) for day in (DAY, NEXT)])
        return iter(deepcopy(feed))
    monkeypatch.setattr(dm, 'fetch_aws_split_cost_unmatched_resource_rows', fetch)
    def replay():
        return dm.run_sync_aws_unmatched_resources(schema, settings=SETTINGS, account_id=ACCOUNT,
            source=SOURCE, usage_start_date=DAY, usage_end_date=NEXT,
            replace_existing_usage_dates=True, split_replacement_by_day=True, transaction_guard=guard)
    if changed_day == DAY:
        with pytest.raises(p.CurrentConflict, match='superseded'):
            replay()
        assert len(successor) == 1
        assert [retained_day(schema, day) for day in (DAY, NEXT)] == successor[0]
        return
    replay()
    for day in (DAY, NEXT):
        state = retained_day(schema, day)[0]
        assert state['inputs']['D']['status'] == 'complete'
        assert 'summary_generation' not in state['inputs']['D']
        assert state['inputs']['S']['followup']['detail'] == 'pending'
        assert 'A' not in state['inputs'] and state['ack_receipt'] is None
        if day == NEXT:
            assert state['inputs']['S']['generation'] != old_other_s


@pytest.mark.parametrize('guarded', [False, True])
def test_legacy_detail_does_not_gain_split_summary_proof(schema, monkeypatch, guarded):
    from cost_insight.jobs.sync_aws_billing_summary import (
        AWS_CUR_LEGACY_SCHEMA_VERSION,
        AwsBillingSource,
        run_sync_aws_billing_summary,
    )

    daily_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    source = AwsBillingSource(ACCOUNT, SOURCE.billing_table, AWS_CUR_LEGACY_SCHEMA_VERSION)
    feed = [{**r, 'source_schema_version': source.schema_version} for r in rows() + rows(NEXT)]
    with schema.begin() as c:
        c.execute(text('UPDATE cost_sources SET source_schema_version=:profile WHERE account_id=:account'),
            {'profile': source.schema_version, 'account': ACCOUNT})
    run_sync_aws_billing_summary(schema, settings=SETTINGS, account_id=ACCOUNT, source=source,
        export_partition_start=DAY, export_partition_end=DAY, fetch_rows=lambda **_: iter(deepcopy(feed)))
    w = p.window('aws', ACCOUNT, DAY)
    dm.run_sync_aws_unmatched_resources(schema, settings=SETTINGS, account_id=ACCOUNT, source=source,
        usage_start_date=DAY, usage_end_date=NEXT, fetch_rows=lambda **_: iter(deepcopy(feed)),
        transaction_guard=(lambda c: p.lock(c, w)) if guarded else None)
    for day in (DAY, NEXT):
        state = retained_day(schema, day)[0]
        assert state['inputs']['D']['status'] == 'complete'
        assert state['inputs']['D']['replay']['profile'] == source.schema_version
        assert 'summary_generation' not in state['inputs']['D']


@pytest.mark.parametrize('drift', ['queue', 'summary'])
def test_wide_attribution_checks_each_windows_dependencies(schema, monkeypatch, drift):
    from cost_insight.jobs import refresh_attribution_daily as attribution

    daily_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    feed = rows() + rows(NEXT)
    summary(schema, feed, daily_followup=True)
    monkeypatch.setattr(parent, 'fetch_aws_split_cost_parent_residual_allocation_rows', lambda **_: iter(()))
    monkeypatch.setattr(dm, 'fetch_aws_split_cost_unmatched_resource_rows',
        lambda **request: iter(deepcopy([r for r in feed if r['usage_date'] == str(request['usage_start_date'])])))
    windows = [p.window('aws', ACCOUNT, day) for day in (DAY, NEXT)]
    for w in windows:
        cr.prepare_aws(schema, w, settings=SETTINGS, source=SOURCE)
    attempt = p.begin_input(schema, windows, 'A', owner='original-wide-attribution',
        scope={'job': 'run_refresh_cost_attribution_from_summary', 'start': str(DAY), 'end': str(NEXT)})
    p.fail_input(schema, attempt)
    successor = []
    original = attribution._validate_tcms_allocation_table
    def validate(*args, **kwargs):
        original(*args, **kwargs)
        with schema.begin() as c:
            if drift == 'summary':
                state = p.lock(c, windows[1])
                state['inputs']['S']['generation'] = 'successor-summary'
                p.revoke(c, state)
                p.save(c, state)
            enqueue_days(c, 'aws', ACCOUNT, [NEXT])
        successor.append(retained_day(schema, NEXT))
    monkeypatch.setattr(attribution, '_validate_tcms_allocation_table', validate)
    with pytest.raises(p.CurrentConflict):
        cr.resume_inputs(schema, windows[0], settings=settings())
    assert len(successor) == 1 and retained_day(schema, NEXT) == successor[0]
    with schema.connect() as c:
        assert c.execute(text('SELECT COUNT(*) FROM cost_attribution_daily')).scalar_one() == 0
        assert c.execute(text('SELECT COUNT(*) FROM '+p.PUBLICATION)).scalar_one() == 0
