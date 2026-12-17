"""Restart, historical handoff and trust boundaries of the shared daily entrypoint."""
import hashlib
import json
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import event, text

from cost_insight.jobs import cli
from cost_insight.jobs import sync_public_billing_daily as daily
from cost_insight.jobs.sync_pub_ci_qa_billing import (
    ReplacementAuthority,
    reference_digest,
    sync_billing_day,
)
from cost_insight.sources.pub_ci_qa_billing_export import F04, canonical_json, freeze_billing_day
from test_pub_billing_sync import pub_engine as pub_engine  # noqa: PLC0414 -- fixture re-export
from test_public_billing_daily import APPROVED, DAY, GCP, NOW, BillingClient, prepare, raw


def run(engine, vendor, account, tcms, client=None, now=NOW, **kwargs):
    return daily.run_sync_public_billing_daily(engine, vendor=vendor, account_id=account,
        tcms_allocation_table=tcms, enabled=True, client=client, now=now, **kwargs)


def state(engine, vendor, account, day=DAY):
    with engine.connect() as c:
        return json.loads(c.execute(text('SELECT watermark_json FROM cost_job_state WHERE job_name=:n'),
            {'n': f'pub_billing:{vendor}:{account}:{day}'}).scalar_one())


def snapshot(engine):
    with engine.connect() as c:
        return {table: sorted(repr(tuple(row)) for row in c.execute(text('SELECT * FROM ' + table)))
                for table in ('cost_job_state', 'cost_bq_export_summary_daily',
                              'cost_unmatched_resource_daily', 'cost_attribution_daily',
                              'cost_resource_serving_publication', 'cost_resource_serving_daily')}


def publish_history(engine, vendor, account, day, tcms):
    from cost_insight.sources.pub_ci_qa_billing_export import BillingScope

    frozen = freeze_billing_day(BillingScope(vendor, account, day, (day.replace(day=1),)),
                               [raw(vendor, account, day)], revision='reviewed-history')
    with engine.connect() as c:
        lookup = reference_digest(c, frozen.scope, tcms)
    return sync_billing_day(engine, frozen, owner='approved-history', run_id='history:' + str(day),
        lookup_digest=lookup, enabled=True, tcms_allocation_table=tcms,
        authority=ReplacementAuthority(frozen.input_digest, frozen.scope.billing_periods,
            frozen.revision, 'reviewed-historical-authority', complete_day=True))


def no_client():
    pytest.fail('No due work may construct a source client')


@pytest.mark.parametrize('vendor,account', APPROVED)
def test_manual_history_through14_does_not_regress_then_publishes15_only(pub_engine, vendor, account):
    tcms = prepare(pub_engine, vendor, account)
    for n in range(1, 15):
        publish_history(pub_engine, vendor, account, date(2026, 12, n), tcms)
    before = snapshot(pub_engine)
    for n, target in [(16, '2026-12-13'), (17, '2026-12-14')]:
        result = run(pub_engine, vendor, account, tcms,
                     now=datetime(2026, 12, n, 12, 50, tzinfo=daily.SHANGHAI), client_factory=no_client)
        assert result['target_usage_date'] == target and result['completed_usage_dates'] == []
        assert snapshot(pub_engine) == before
    day15 = date(2026, 12, 15)
    client = BillingClient(vendor, account, {day15: [raw(vendor, account, day15)]})
    clock = datetime(2026, 12, 18, 0, tzinfo=daily.SHANGHAI)
    assert run(pub_engine, vendor, account, tcms, client, clock)['completed_usage_dates'] == ['2026-12-15']
    assert client.reads == [day15]
    after = snapshot(pub_engine)
    assert run(pub_engine, vendor, account, tcms, now=clock,
               client_factory=no_client)['completed_usage_dates'] == []
    assert snapshot(pub_engine) == after


@pytest.mark.parametrize('clock,target', [
    (datetime(2026, 12, 3, 15, 59, 59, tzinfo=UTC), '2026-11-30'),
    (datetime(2026, 12, 3, 16, tzinfo=UTC), '2026-12-01'),
    (datetime(2026, 12, 3, 23, 59, 59, tzinfo=daily.SHANGHAI), '2026-11-30'),
    (datetime(2026, 12, 4, 0, tzinfo=daily.SHANGHAI), '2026-12-01'),
])
def test_midnight_uses_shanghai_calendar(pub_engine, clock, target):
    client = BillingClient('gcp', GCP, {DAY: [raw()]})
    result = run(pub_engine, 'gcp', GCP, None, client, clock)
    assert result['target_usage_date'] == target
    assert client.reads == ([DAY] if target == '2026-12-01' else [])
    if target == '2026-11-30':
        assert client.calls == []


@pytest.mark.parametrize('vendor,account', APPROVED)
def test_owned_pending_survives_four_process_restarts_without_replacing_facts(pub_engine, vendor, account):
    tcms = prepare(pub_engine, vendor, account)
    client = BillingClient(vendor, account, {DAY: [raw(vendor, account)]})
    replacements = []
    def fail(c, cur, sql, *unused):
        if sql.startswith('DELETE FROM cost_bq_export_summary_daily'):
            replacements.append(sql)
        if sql.lstrip().startswith('INSERT INTO cost_attribution_daily'):
            raise RuntimeError('fixture-attribution-fault')
    event.listen(pub_engine, 'before_cursor_execute', fail)
    bindings = []
    try:
        for _ in range(4):
            with pytest.raises(RuntimeError, match='fixture-attribution-fault'):
                run(pub_engine, vendor, account, tcms, client)
            pending = state(pub_engine, vendor, account)
            assert pending['stage'] == 'pending'
            bindings.append(pending['binding_digest'])
    finally:
        event.remove(pub_engine, 'before_cursor_execute', fail)
    assert len(set(bindings)) == 1 and len(replacements) == 1
    if vendor == 'alibaba':
        assert pending['owner'] == pending['authorization_id'] == 'alibaba-public-daily-t2-v1'
    assert run(pub_engine, vendor, account, tcms, client)['completed_usage_dates'] == ['2026-12-01']
    completed = state(pub_engine, vendor, account)
    assert completed['stage'] == 'complete' and completed['binding_digest'] == bindings[0]
    assert run(pub_engine, vendor, account, tcms, now=NOW,
               client_factory=no_client)['completed_usage_dates'] == []


@pytest.mark.parametrize('fault', ['empty', 'exception'])
def test_empty_or_exception_stops_at_first_gap_not_latest_completed_day(pub_engine, fault):
    publish_history(pub_engine, 'gcp', GCP, DAY, None)
    publish_history(pub_engine, 'gcp', GCP, date(2026, 12, 4), None)
    second, third = date(2026, 12, 2), date(2026, 12, 3)
    client = BillingClient('gcp', GCP, {second: [] if fault == 'empty' else RuntimeError('private-bill'),
                                     third: [raw(day=third)]})
    before = snapshot(pub_engine)
    clock = datetime(2026, 12, 7, tzinfo=UTC)
    with pytest.raises((ValueError, RuntimeError)):
        run(pub_engine, 'gcp', GCP, None, client, clock)
    assert {p['usage_date'] for _, _, p in client.calls} == {second}
    assert snapshot(pub_engine) == before
    client.rows[second] = [raw(day=second)]
    assert run(pub_engine, 'gcp', GCP, None, client, clock)['completed_usage_dates'] == [str(second), str(third)]
    assert client.reads == [second, third]


@pytest.mark.parametrize('fault', ['input', 'period', 'lookup', 'owner', 'queue', 'pointer', 'tcms'])
@pytest.mark.parametrize('vendor,account', [('gcp', GCP), ('aws', '676546228356'),
                                         ('azure', 'aaa5414d-7537-4e24-99bd-a7a841221810')])
def test_pending_drift_and_foreign_owner_refuse_without_dml(pub_engine, vendor, account, fault):
    tcms = prepare(pub_engine, vendor, account)
    client = BillingClient(vendor, account, {DAY: [raw(vendor, account)]})
    def fail(c, cur, sql, *unused):
        if sql.lstrip().startswith('INSERT INTO cost_attribution_daily'):
            raise RuntimeError('fixture-fault')
    event.listen(pub_engine, 'before_cursor_execute', fail)
    try:
        with pytest.raises(RuntimeError):
            run(pub_engine, vendor, account, tcms, client)
    finally:
        event.remove(pub_engine, 'before_cursor_execute', fail)
    if fault == 'input':
        client.rows[DAY] = [raw(vendor, account, list_price_usd='9')]
    elif fault == 'period':
        client.rows[DAY].append(raw(vendor, account, billing_period=date(2027, 1, 1),
                                   resource_daily_cost_key='next-period'))
    else:
        with pub_engine.begin() as c:
            if fault == 'lookup':
                if tcms:
                    c.execute(text('INSERT INTO resource_allocation(id,vendor,account_id) VALUES(1,:v,:a)'),
                              {'v': vendor, 'a': account})
                else:
                    c.exec_driver_sql("INSERT INTO roster_groups VALUES(99,1,NULL)")
            elif fault == 'queue':
                c.execute(text('DELETE FROM cost_job_state WHERE job_name=:n'),
                          {'n': f'daily_attribution:{vendor}:{account}:{DAY}'})
            elif fault == 'pointer':
                c.execute(text('INSERT INTO cost_resource_serving_publication '
                    '(basis_key,vendor,account_id,usage_date,active_materialization_version) '
                    "VALUES('native',:v,:a,:d,'foreign-version')"), {'v': vendor, 'a': account, 'd': DAY})
            else:
                wm = state(pub_engine, vendor, account)
                wm['owner' if fault == 'owner' else 'tcms_allocation_table'] = 'foreign'
                digest = hashlib.sha256(canonical_json(
                    {key: wm[key] for key in daily._BINDING_KEYS}).encode()).hexdigest()
                wm.update(binding_digest=digest, materialization_version='pub_' + digest[:60])
                c.execute(text('UPDATE cost_job_state SET watermark_json=:wm WHERE job_name=:n'),
                    {'wm': json.dumps(wm), 'n': f'pub_billing:{vendor}:{account}:{DAY}'})
    writes = []
    def observe(c, cur, sql, *unused):
        if sql.lstrip().split()[0].upper() in ('INSERT', 'UPDATE', 'DELETE'):
            writes.append(sql)
    event.listen(pub_engine, 'before_cursor_execute', observe)
    try:
        with pytest.raises(ValueError):
            run(pub_engine, vendor, account, tcms, client)
    finally:
        event.remove(pub_engine, 'before_cursor_execute', observe)
    assert writes == []


@pytest.mark.parametrize('vendor,account', [('aws', '296171618728'), ('aws', '946646677266'),
    ('azure', 'abd27163-b965-4217-8cba-2a4c799579fe'), ('tencent', '100050658403'),
    ('alibaba', GCP), ('gcp', 'unknown')])
def test_daily_cli_rejects_excluded_accounts_before_settings(monkeypatch, vendor, account):
    monkeypatch.setattr(cli, 'get_settings', lambda **kw: pytest.fail('settings must not be read'))
    if vendor == 'tencent':
        with pytest.raises(SystemExit):
            cli.main(['sync-public-billing-daily', '--vendor', vendor, '--account-id', account,
                      '--enable-pub-billing'])
    else:
        with pytest.raises(ValueError, match='Unapproved'):
            cli.main(['sync-public-billing-daily', '--vendor', vendor, '--account-id', account,
                      '--enable-pub-billing'])


def test_requires_opt_in_aware_clock_and_tcms_before_database():
    for kwargs in [{'enabled': False}, {'enabled': True, 'now': NOW.replace(tzinfo=None)}]:
        with pytest.raises(ValueError):
            daily.run_sync_public_billing_daily(None, vendor='gcp', account_id=GCP, **kwargs)
    for vendor, account in [('aws', '676546228356'), ('azure', 'aaa5414d-7537-4e24-99bd-a7a841221810')]:
        for tcms in (None, '', 'bad;sql'):
            with pytest.raises(ValueError):
                run(None, vendor, account, tcms)


def test_new_cli_errors_never_print_private_payload(monkeypatch, capsys):
    def fail(**kwargs):
        raise RuntimeError('private source row, credentials=password')
    monkeypatch.setattr(cli, 'get_settings', fail)
    assert cli.main(['sync-public-billing-daily', '--vendor', 'gcp', '--account-id', GCP,
                     '--enable-pub-billing']) == 1
    output = capsys.readouterr()
    assert json.loads(output.out)['error_type'] == 'RuntimeError'
    assert 'private' not in output.out + output.err and 'password' not in output.out + output.err


def test_f04_normal_scan_headroom_and_run_budget_includes_discovery(pub_engine):
    tcms = prepare(pub_engine, 'aws', F04)
    class CostlyClient(BillingClient):
        def query(self, sql, *, job_config, **kwargs):
            assert job_config.maximum_bytes_billed <= 640 * 1024**2
            job = super().query(sql, job_config=job_config, **kwargs)
            job.total_bytes_processed = 535_328_568
            return job
    days = [date(2026, 12, n) for n in (1, 2, 3)]
    client = CostlyClient('aws', F04, {d: [raw('aws', F04, d)] for d in days})
    clock = datetime(2026, 12, 6, tzinfo=UTC)
    with pytest.raises(ValueError, match='over-budget'):
        run(pub_engine, 'aws', F04, tcms, client, clock)
    assert client.reads == days[:2]
    assert state(pub_engine, 'aws', F04, days[1])['stage'] == 'complete'
    assert run(pub_engine, 'aws', F04, tcms, client, clock)['completed_usage_dates'] == ['2026-12-03']
    assert client.reads == days


@pytest.mark.parametrize('field,value', [('tag_used_by', 'not-f04'),
                                         ('labels_json', '{"usedby":"other"}')])
def test_f04_rejects_conflicting_source_tags_before_writes(pub_engine, field, value):
    tcms = prepare(pub_engine, 'aws', F04)
    client = BillingClient('aws', F04, {DAY: [raw('aws', F04, **{field: value})]})
    before = snapshot(pub_engine)
    with pytest.raises(ValueError, match='F04'):
        run(pub_engine, 'aws', F04, tcms, client)
    assert snapshot(pub_engine) == before


def test_period_discovery_includes_future_invoice_month_and_checks_each_count(pub_engine):
    next_month = date(2027, 1, 1)
    client = BillingClient('gcp', GCP, {DAY: [raw(), raw(billing_period=next_month,
        resource_daily_cost_key='next-invoice', list_price_usd='-0.25')]})
    assert run(pub_engine, 'gcp', GCP, None, client)['completed_usage_dates'] == ['2026-12-01']
    wm = state(pub_engine, 'gcp', GCP)
    assert wm['billing_periods'] == ['2026-12-01', '2027-01-01']


def test_state_scan_is_bounded_and_due_requires_client(pub_engine, monkeypatch):
    with pytest.raises(ValueError, match='client factory'):
        run(pub_engine, 'gcp', GCP, None)
    publish_history(pub_engine, 'gcp', GCP, DAY, None)
    monkeypatch.setattr(daily, 'MAX_STATE_ROWS', 0)
    with pytest.raises(ValueError, match='state read budget'):
        run(pub_engine, 'gcp', GCP, None, client_factory=no_client)
