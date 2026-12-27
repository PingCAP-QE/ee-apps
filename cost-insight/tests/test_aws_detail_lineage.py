"""Real SQLite producer regression: identical D must reprove a new guarded S."""
from copy import deepcopy
from datetime import date

import pytest
from sqlalchemy import event, text

from cost_insight.common.config import load_settings
from cost_insight.jobs import current_refresh as cr
from cost_insight.jobs import resource_current as p
from cost_insight.jobs import sync_aws_parent_residual_allocations as parent
from cost_insight.jobs import sync_aws_unmatched_resources as dm
from cost_insight.jobs.sync_aws_billing_summary import run_sync_aws_billing_summary
from test_current_refresh import ACCOUNT, DAY, SETTINGS, SOURCE, daily_schema, rows
from test_resource_current_review_regressions import schema as schema  # noqa: PLC0414

W = p.window('aws', ACCOUNT, DAY)


def read(engine):
    with engine.connect() as c:
        return deepcopy(p.load(c, W)), p.queue(c, W), [dict(r) for r in c.execute(
            text('SELECT * FROM cost_unmatched_resource_daily ORDER BY id')).mappings()]


@pytest.fixture
def stale(schema, monkeypatch):
    daily_schema(schema)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    feed = {'fetches': 0, 'eof': 0}

    def fetch(**request):
        feed['fetches'] += 1
        yield from rows()
        feed['eof'] += 1

    monkeypatch.setattr(dm, 'fetch_aws_split_cost_unmatched_resource_rows', fetch)
    monkeypatch.setattr(parent, 'fetch_aws_split_cost_parent_residual_allocation_rows',
                        lambda **_: iter(()))

    def summary(items, export_start=DAY):
        run_sync_aws_billing_summary(schema, settings=SETTINGS, account_id=ACCOUNT,
            source=SOURCE, export_partition_start=export_start, export_partition_end=DAY,
            usage_start_date=DAY, usage_end_date=DAY,
            fetch_rows=lambda **_: iter(deepcopy(items)), queue_attribution=True,
            daily_followup=True)

    def prepare():
        cr.prepare_aws(schema, W, settings=SETTINGS, source=SOURCE)

    def seed(export_start=DAY):
        summary(rows(), export_start)
        prepare()
        settings = load_settings({'COST_INSIGHT_DB_URL': 'sqlite://',
            'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'})
        cr.resume_inputs(schema, W, settings=settings)
        cr.resume_window(schema, W, expected_generation=read(schema)[1])
        old = read(schema)
        assert old[0]['inputs']['D']['summary_generation'] == old[0]['inputs']['S']['generation']
        # Change only S; the authoritative full D fetch intentionally stays identical.
        summary([{**r, 'list_cost': str(int(r['list_cost']) * 2),
                  'effective_cost': str(int(r['effective_cost']) * 2),
                  'net_cost': str(int(r['net_cost']) * 2)} for r in rows()])
        pending = read(schema)
        assert pending[0]['inputs']['D'] == old[0]['inputs']['D']
        assert pending[0]['inputs']['S']['generation'] != old[0]['inputs']['S']['generation']
        assert pending[1] is not None
        return old, pending, settings

    return feed, seed, prepare


def test_guarded_same_detail_reproves_current_summary_before_ack(schema, stale):
    feed, seed, prepare = stale
    old, before, settings = seed()
    writing = []

    def observe(c, cursor, statement, *args):
        if statement.replace('`', '').lstrip().startswith('DELETE FROM cost_unmatched_resource_daily'):
            state = p.load(c, W)
            writing.append(deepcopy(state))
            assert feed['eof'] == 2  # provider really exhausted before registration/DELETE
            assert state['inputs']['D']['status'] == 'running'
            assert state['inputs']['D']['token'] != old[0]['inputs']['D']['token']
            assert state['inputs']['D']['summary_generation'] == before[0]['inputs']['S']['generation']
            assert state['inputs']['S']['followup']['detail'] == 'pending'
            assert state['ack_receipt'] == old[0]['ack_receipt']
            assert p.queue(c, W) == before[1]

    event.listen(schema, 'before_cursor_execute', observe)
    try:
        prepare()
    finally:
        event.remove(schema, 'before_cursor_execute', observe)
    after, q, canonical = read(schema)
    d = after['inputs']['D']
    assert d['token'] != old[0]['inputs']['D']['token']
    assert d['generation'] == old[0]['inputs']['D']['generation']
    assert d['summary_generation'] == before[0]['inputs']['S']['generation']
    assert d['status'] == 'complete'
    assert d['completion_proof'] == {'scope': d['scope'], 'owner': d['owner'], 'EOF': True, 'currency': 'USD'}
    assert writing and feed['fetches'] == feed['eof'] == 2
    assert after['inputs']['S'] == {**before[0]['inputs']['S'],
        'followup': {**before[0]['inputs']['S']['followup'], 'parent': 'complete',
                     'kubernetes': 'complete', 'detail': 'complete'}}
    assert q == before[1] and after['ack_receipt'] == old[0]['ack_receipt']
    def business(items):
        return [{k: v for k, v in r.items() if k not in ('id', 'created_at', 'updated_at')}
                for r in items]
    assert business(canonical) == business(before[2])
    cr.resume_inputs(schema, W, settings=settings)
    cr.resume_window(schema, W, expected_generation=q)
    final, q, _ = read(schema)
    with schema.begin() as c:
        cert = p.verify_certificate(c, W)
        assert cert['total_list_cost'] == 60
        assert final['ack_receipt'] == p.ack_request(final, cert)
    assert q is None and final['ack_receipt'] != old[0]['ack_receipt']
    # Already-proven same-S daily follow-up is a true no-op, including no refetch.
    frozen = read(schema)
    prepare()
    assert read(schema) == frozen and feed['fetches'] == 2


@pytest.mark.parametrize('entry', ['unguarded', 'upsert', 'unsplit'])
def test_other_entry_cannot_acquire_current_summary_proof(schema, stale, entry):
    _, seed, _ = stale
    _, before, _ = seed()

    def guard(c):
        state = p.lock(c, W)
        assert state['inputs']['S']['generation'] == before[0]['inputs']['S']['generation']
        assert state['inputs']['S']['status'] == 'complete'

    dm.run_sync_aws_unmatched_resources(schema, settings=SETTINGS, account_id=ACCOUNT,
        source=SOURCE, usage_start_date=DAY,
        usage_end_date=DAY, fetch_rows=lambda **_: iter(deepcopy(rows())),
        replace_existing_usage_dates=entry != 'upsert',
        split_replacement_by_day=entry == 'unguarded',
        transaction_guard=None if entry == 'unguarded' else guard)
    after, q, canonical = read(schema)
    assert after['inputs']['D'] == before[0]['inputs']['D']
    assert after['inputs']['S']['followup']['detail'] == 'pending'
    assert after['ack_receipt'] == before[0]['ack_receipt']
    assert q == before[1] and canonical == before[2]


def test_same_generation_full_fetch_stays_noop(schema, stale):
    feed, seed, prepare = stale
    seed()
    prepare()
    before = read(schema)

    def guard(c):
        current = p.lock(c, W)
        assert current['inputs']['S']['generation'] == before[0]['inputs']['S']['generation']

    result = dm.run_sync_aws_unmatched_resources(schema, settings=SETTINGS,
        account_id=ACCOUNT, source=SOURCE, usage_start_date=DAY, usage_end_date=DAY,
        replace_existing_usage_dates=True, split_replacement_by_day=True,
        transaction_guard=guard, fetch_rows=lambda **_: iter(deepcopy(rows())))
    assert result.rows_seen == 2 and result.rows_written == 0
    assert read(schema) == before and feed['fetches'] == 2


def test_superseded_guard_cannot_register_current_proof(schema, stale):
    _, seed, _ = stale
    _, before, _ = seed()

    def rejected(c):
        raise p.CurrentConflict('AWS daily source follow-up superseded')

    with pytest.raises(p.CurrentConflict, match='superseded'):
        dm.run_sync_aws_unmatched_resources(schema, settings=SETTINGS,
            account_id=ACCOUNT, source=SOURCE, usage_start_date=DAY, usage_end_date=DAY,
            replace_existing_usage_dates=True, split_replacement_by_day=True,
            transaction_guard=rejected, fetch_rows=lambda **_: iter(deepcopy(rows())))
    assert read(schema) == before


def test_partial_fetch_cannot_register_or_complete_followup(schema, stale, monkeypatch):
    _, seed, prepare = stale
    _, before, _ = seed()

    def partial(**request):
        yield rows()[0]
        raise RuntimeError('synthetic provider failed before EOF')

    monkeypatch.setattr(dm, 'fetch_aws_split_cost_unmatched_resource_rows', partial)
    with pytest.raises(RuntimeError, match='before EOF'):
        prepare()
    after, q, canonical = read(schema)
    assert after['inputs']['D'] == before[0]['inputs']['D']
    assert after['inputs']['S']['followup']['detail'] == 'pending'
    assert after['ack_receipt'] == before[0]['ack_receipt']
    assert q == before[1] and canonical == before[2]


def test_failed_real_replacement_does_not_complete_or_ack(schema, stale):
    _, seed, prepare = stale
    _, before, _ = seed()

    def fail(c, cursor, statement, *args):
        if statement.replace('`', '').lstrip().startswith('DELETE FROM cost_unmatched_resource_daily'):
            raise RuntimeError('synthetic real DELETE failure')

    event.listen(schema, 'before_cursor_execute', fail)
    try:
        with pytest.raises(p.CurrentConflict):
            prepare()
    finally:
        event.remove(schema, 'before_cursor_execute', fail)
    after, q, canonical = read(schema)
    assert after['inputs']['D']['token'] != before[0]['inputs']['D']['token']
    assert after['inputs']['D']['status'] != 'complete'
    assert after['inputs']['S']['followup']['detail'] == 'pending'
    assert after['ack_receipt'] == before[0]['ack_receipt']
    assert q == before[1] and canonical == before[2]


def test_narrower_export_scope_cannot_reprove_old_complete_detail(schema, stale):
    _, seed, prepare = stale
    _, before, _ = seed(export_start=date(2026, 9, 1))
    with pytest.raises(p.CurrentConflict, match='scope'):
        prepare()
    after, q, canonical = read(schema)
    assert after['inputs']['D'] == before[0]['inputs']['D']
    assert after['inputs']['S']['followup']['detail'] == 'pending'
    assert after['ack_receipt'] == before[0]['ack_receipt']
    assert q == before[1] and canonical == before[2]
