"""Fair bounded recovery through real W/source/serving and durable queue SQL."""
from datetime import timedelta

import pytest
from sqlalchemy import text

from cost_insight.common.config import load_settings
from cost_insight.jobs import current_refresh, state_store
from cost_insight.jobs import resource_current as p
from cost_insight.jobs.daily_attribution import drain_days
from test_current_refresh import (
    ACCOUNT,
    DAY,
    attribute,
    daily_schema,
    detail,
    rows,
    snapshot,
    summary,
)
from test_resource_current_review_regressions import schema as schema  # noqa: PLC0414


def publish_day(engine, day):
    summary(engine, rows(day))
    detail(engine, rows(day), start=day, end=day)
    assert drain_days(engine, 'aws', ACCOUNT, lambda d: attribute(engine, d)) == []


def break_windows(engine, days):
    blocked = p.window('aws', ACCOUNT, days[0])
    attempt = p.begin_input(engine, [blocked], 'S', scope={'legacy': 'original'}, owner='blocked')
    p.fail_input(engine, attempt, unknown=True)
    healthy = p.window('aws', ACCOUNT, days[1])
    with engine.begin() as c:
        state = p.lock(c, healthy)
        p.revoke(c, state)
        p.save(c, state)
    return blocked, healthy


def settings():
    return load_settings({'COST_INSIGHT_DB_URL': 'sqlite://',
        'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'})


def legacy_queue(connection, account, day=DAY, vendor='aws', public=False):
    w = p.window(vendor, account, day)
    payload = {'generation': 'legacy-pending'}
    if public:
        payload['profile'] = 'pub_ci_qa_usd_v1'
    state_store.mark_job_started(connection, p.queue_name(w), payload)
    connection.execute(text("UPDATE cost_job_state SET last_status='pending' WHERE job_name=:name"),
                       {'name': p.queue_name(w)})
    return w


def test_failed_prefix_does_not_starve_later_writer_after_restart(schema, monkeypatch):
    daily_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    days = sorted([DAY, DAY + timedelta(days=1)], key=lambda d: p.job_name(p.window('aws', ACCOUNT, d)))
    for day in days:
        publish_day(schema, day)
    blocked, healthy = break_windows(schema, days)
    first = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, limit=1, settings=settings())
    assert first['completed'] == 0 and first['failed'] == [{'window': p.job_name(blocked), 'error': 'CurrentConflict'}]
    schema.dispose()
    second = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, limit=1, settings=settings())
    assert second['completed'] == 1 and second['failed'] == []
    assert snapshot(schema, days[1])[1]['total_list_cost'] == 30
    third = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, limit=1, settings=settings())
    assert third['failed'] == first['failed']  # failure was not erased or ACKed
    with schema.connect() as c:
        assert p.load(c, blocked)['inputs']['S']['status'] == 'unknown'
        assert p.queue(c, healthy) is None


@pytest.mark.parametrize('account', ['z-requested', 'z_%=request:ed', 'z-请求'])
@pytest.mark.parametrize('vendor', ['aws', None])
def test_scoped_orphan_is_selected_before_limit(schema, monkeypatch, account, vendor):
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    with schema.begin() as c:
        legacy_queue(c, 'a-unrelated')
        legacy_queue(c, account.upper(), DAY - timedelta(days=1))
        requested = legacy_queue(c, account)
    result = current_refresh.recover(schema, vendor=vendor, account_id=account, limit=1)
    assert result['failed'] == [{'window': p.job_name(requested), 'error': 'MissingCurrentControl'}]
    with schema.connect() as c:
        assert p.queue(c, requested) == 'legacy-pending'
        assert state_store.get_job_state(c, p.job_name(requested)) is None


def test_scoped_orphan_makes_recovery_cli_nonzero(schema, monkeypatch):
    from cost_insight.jobs import cli
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    with schema.begin() as c:
        legacy_queue(c, 'a-unrelated')
        requested = legacy_queue(c, 'z-requested')
    monkeypatch.setattr(cli, 'get_settings', lambda **_: settings())
    monkeypatch.setattr(cli, 'build_engine', lambda _: schema)
    assert cli.main(['recover-current-costs', '--vendor', 'aws', '--account-id', requested['account_id'], '--limit', '1']) == 1
    with schema.connect() as c:
        assert p.queue(c, requested) == 'legacy-pending'


def test_scope_cursors_are_independent_and_wrap_to_new_earlier_work(schema, monkeypatch):
    daily_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    ordered = sorted([DAY + timedelta(days=i) for i in range(3)],
                     key=lambda d: p.job_name(p.window('aws', ACCOUNT, d)))
    earlier, blocked_day, healthy_day = ordered
    for day in (blocked_day, healthy_day):
        publish_day(schema, day)
    blocked, _ = break_windows(schema, [blocked_day, healthy_day])
    first = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, limit=1, settings=settings())
    wider = current_refresh.recover(schema, vendor='aws', limit=1, settings=settings())
    assert first['failed'] == wider['failed'] == [{'window': p.job_name(blocked), 'error': 'CurrentConflict'}]
    publish_day(schema, earlier)  # inserted behind the persisted hash position
    with schema.begin() as c:
        state = p.lock(c, p.window('aws', ACCOUNT, earlier))
        p.revoke(c, state)
        p.save(c, state)
    next_result = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, limit=1, settings=settings())
    assert next_result['completed'] == 1 and next_result['failed'] == []
    schema.dispose()
    wrapped = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, limit=1, settings=settings())
    assert wrapped['completed'] == 1 and wrapped['failed'] == []
    assert snapshot(schema, earlier)[1]['total_list_cost'] == 30
    assert snapshot(schema, healthy_day)[1]['total_list_cost'] == 30
    final = current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, limit=1, settings=settings())
    assert final['completed'] == 0 and final['failed'] == first['failed']


def test_public_and_existing_controls_cannot_pin_orphan_scan(schema, monkeypatch):
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    known = p.window('aws', ACCOUNT, DAY + timedelta(days=1))
    attempt = p.begin_input(schema, [known], 'S', scope={'legacy': 'original'}, owner='known')
    p.fail_input(schema, attempt, unknown=True)
    with schema.begin() as c:
        public = legacy_queue(c, ACCOUNT, DAY, public=True)
        legacy_queue(c, ACCOUNT, DAY + timedelta(days=1))
        orphan = legacy_queue(c, ACCOUNT, DAY + timedelta(days=2))
    observed = [current_refresh.recover(schema, vendor='aws', account_id=ACCOUNT, limit=1) for _ in range(3)]
    target = {'window': p.job_name(orphan), 'error': 'MissingCurrentControl'}
    assert target in observed[-1]['failed']
    assert all(target not in result['failed'] for result in observed[:-1])
    with schema.connect() as c:
        assert all(p.queue(c, w) == 'legacy-pending' for w in (public, known, orphan))
        assert p.load(c, known)['inputs']['S']['status'] == 'unknown'
        assert state_store.get_job_state(c, p.job_name(orphan)) is None
