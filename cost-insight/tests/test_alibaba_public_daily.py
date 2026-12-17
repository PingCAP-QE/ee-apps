"""Scheduled policy through the CLI/runner with real local publication SQL."""
import hashlib
import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text

from cost_insight.jobs import cli
from test_pub_billing_sync import _register_public_source, pub_engine  # noqa: F401
from test_pub_ci_qa_billing import source_row

ACCOUNT = '5028760335873601'


class Rows(list):
    @property
    def total_rows(self):
        return len(self)


class BillingClient:
    def __init__(self, rows):
        self.rows = rows
        self.reads = []
        self.configs = []

    def query(self, sql, *, job_config, **kwargs):
        params = {p.name: p.value if hasattr(p, 'value') else p.values
                  for p in job_config.query_parameters}
        assert params['account_id'] == ACCOUNT
        assert kwargs['location'] == 'us-west1'
        assert job_config.maximum_bytes_billed > 0
        self.configs.append(job_config)
        if job_config.dry_run:
            return SimpleNamespace(total_bytes_processed=1)
        day = params['usage_date']
        rows = self.rows.get(day, [])
        if isinstance(rows, Exception):
            raise rows
        if 'GROUP BY billing_period' in sql:
            counts = {}
            for row in rows:
                period = row['billing_period']
                counts[period] = counts.get(period, 0) + 1
            rows = [{'billing_period': p, 'source_rows': n} for p, n in counts.items()]
        else:
            self.reads.append(day)
        # Emulate the SQL period predicate: an incorrect current-month filter loses rows.
        if 'billing_period IN UNNEST' in sql:
            rows = [r for r in rows if r['billing_period'] in params['billing_periods']]
        return SimpleNamespace(total_bytes_processed=1, result=lambda **kw: Rows(rows),
                               cancel=lambda **kw: None)


def raw(day, **changes):
    return source_row(provider='alibaba', account_id=ACCOUNT, usage_date=day,
                      billing_period=day.replace(day=1), **changes)


@pytest.fixture
def daily_engine(request):
    from cost_insight.sources.pub_ci_qa_billing_export import BillingScope

    engine = request.getfixturevalue('pub_engine')
    with engine.begin() as c:
        _register_public_source(c, BillingScope('alibaba', ACCOUNT, date(2026, 12, 1),
                                              (date(2026, 12, 1),)))
    return engine


def run(engine, client, now=datetime(2026, 12, 5, 4, 50, tzinfo=UTC), **kwargs):
    from cost_insight.jobs.sync_alibaba_public_daily import run_sync_alibaba_public_daily

    return run_sync_alibaba_public_daily(engine, client=client, account_id=ACCOUNT,
                                        enabled=True, now=now, **kwargs)


def test_daily_publishes_contiguous_days_and_never_rereads_completed_days(daily_engine):
    days = [date(2026, 12, 1), date(2026, 12, 2)]
    client = BillingClient({day: [raw(day)] for day in days})
    result = run(daily_engine, client)
    assert result['completed_usage_dates'] == ['2026-12-01', '2026-12-02']
    assert client.reads == days
    assert run(daily_engine, client)['completed_usage_dates'] == []
    assert client.reads == days
    with daily_engine.connect() as c:
        assert c.execute(text('SELECT COUNT(*) FROM cost_resource_serving_publication '
                              "WHERE vendor='alibaba' AND account_id=:a"), {'a': ACCOUNT}).scalar() == 2
        amounts = c.execute(text('SELECT list_cost,effective_cost,credit_amount,net_cost '
                                 "FROM cost_bq_export_summary_daily WHERE vendor='alibaba'" )).all()
        assert len(amounts) == 2
        assert all(float(row[0]) == pytest.approx(1.000000001) and tuple(row[1:]) == (None,)*3
                   for row in amounts)


@pytest.mark.parametrize('enabled,account', [(False, ACCOUNT), (True, 'other')])
def test_cli_rejects_without_settings_or_clients(monkeypatch, enabled, account):
    monkeypatch.setattr(cli, 'get_settings', lambda **kw: pytest.fail('settings must not be read'))
    argv = ['sync-alibaba-public-daily', '--account-id', account]
    if enabled:
        argv.append('--enable-pub-billing')
    with pytest.raises(ValueError):
        cli.main(argv)


def test_empty_or_failed_day_stops_and_next_run_catches_up_without_skipping(daily_engine):
    first, second, third = (date(2026, 12, n) for n in (1, 2, 3))
    client = BillingClient({first: [raw(first)], third: [raw(third)]})
    now = datetime(2026, 12, 6, 4, 50, tzinfo=UTC)
    with pytest.raises(ValueError, match='empty'):
        run(daily_engine, client, now)
    assert client.reads == [first]
    client.rows[second] = RuntimeError('private-parameters')
    with pytest.raises(RuntimeError):
        run(daily_engine, client, now)
    assert client.reads == [first]
    client.rows[second] = [raw(second)]
    assert run(daily_engine, client, now)['completed_usage_dates'] == ['2026-12-02', '2026-12-03']
    assert client.reads == [first, second, third]


def _pending(engine, client, now):
    def fail(c, cur, sql, *unused):
        if sql.lstrip().startswith('INSERT INTO cost_attribution_daily'):
            raise RuntimeError('private attribution fault')
    event.listen(engine, 'before_cursor_execute', fail)
    try:
        with pytest.raises(RuntimeError, match='attribution fault'):
            run(engine, client, now)
    finally:
        event.remove(engine, 'before_cursor_execute', fail)


def _state(engine, day):
    with engine.connect() as c:
        return json.loads(c.execute(text('SELECT watermark_json FROM cost_job_state WHERE job_name=:n'),
            {'n': f'pub_billing:alibaba:{ACCOUNT}:{day}'}).scalar_one())


def test_pending_retains_original_binding_across_month_boundary(daily_engine):
    from cost_insight.jobs.sync_pub_ci_qa_billing import (
        ReplacementAuthority,
        reference_digest,
        sync_billing_day,
    )
    from cost_insight.sources.pub_ci_qa_billing_export import BillingScope, freeze_billing_day

    # Previously approved manual publications must advance the continuous prefix too.
    for n in range(1, 31):
        day = date(2026, 12, n)
        scope = BillingScope('alibaba', ACCOUNT, day, (date(2026, 12, 1),))
        frozen = freeze_billing_day(scope, [raw(day)], revision='manual-approved-v1')
        with daily_engine.connect() as c:
            lookup = reference_digest(c, scope)
        sync_billing_day(daily_engine, frozen, owner='manual-approved', run_id=str(day),
            lookup_digest=lookup, enabled=True,
            authority=ReplacementAuthority(frozen.input_digest, scope.billing_periods,
                                           frozen.revision, 'approved-manual-import', complete_day=True))
    day, next_day = date(2026, 12, 31), date(2027, 1, 1)
    client = BillingClient({day: [raw(day), source_row(provider='alibaba', account_id=ACCOUNT,
        usage_date=day, billing_period=date(2027, 1, 1), resource_daily_cost_key='next-month',
        list_price_usd='-0.25')], next_day: [raw(next_day)]})
    _pending(daily_engine, client, datetime(2027, 1, 3, tzinfo=UTC))
    before = _state(daily_engine, day)
    assert before['stage'] == 'pending'
    assert before['billing_periods'] == ['2026-12-01', '2027-01-01']
    client.rows[day].reverse()
    result = run(daily_engine, client, datetime(2027, 1, 4, tzinfo=UTC))
    assert result['completed_usage_dates'] == ['2026-12-31', '2027-01-01']
    after = _state(daily_engine, day)
    assert after['stage'] == 'complete'
    assert after['binding_digest'] == before['binding_digest']
    assert client.reads == [day, day, next_day]


@pytest.mark.parametrize('change', ['input', 'period', 'lookup', 'owner', 'queue', 'damaged', 'status'])
def test_pending_change_never_takes_over_or_writes_again(daily_engine, change):
    day = date(2026, 12, 1)
    now = datetime(2026, 12, 4, 4, 50, tzinfo=UTC)
    client = BillingClient({day: [raw(day)]})
    _pending(daily_engine, client, now)
    before = _state(daily_engine, day)
    if change == 'input':
        client.rows[day] = [raw(day, list_price_usd='9')]
    elif change == 'period':
        client.rows[day] += [source_row(provider='alibaba', account_id=ACCOUNT, usage_date=day,
            billing_period=date(2027, 1, 1), resource_daily_cost_key='new-period')]
    else:
        with daily_engine.begin() as c:
            if change == 'lookup':
                c.exec_driver_sql("INSERT INTO roster_employees VALUES(1,'new@fixture.invalid','new','new',NULL,NULL)")
            elif change == 'queue':
                c.execute(text('DELETE FROM cost_job_state WHERE job_name=:n'),
                          {'n': f'daily_attribution:alibaba:{ACCOUNT}:{day}'})
            elif change == 'status':
                c.execute(text("UPDATE cost_job_state SET last_status='succeeded' WHERE job_name=:n"),
                          {'n': f'pub_billing:alibaba:{ACCOUNT}:{day}'})
            else:
                wm = dict(before, owner='another-owner')
                if change == 'owner':
                    from cost_insight.jobs.sync_public_billing_daily import _BINDING_KEYS
                    from cost_insight.sources.pub_ci_qa_billing_export import canonical_json
                    digest = hashlib.sha256(canonical_json({k: wm[k] for k in _BINDING_KEYS}).encode()).hexdigest()
                    wm.update(binding_digest=digest, materialization_version='pub_' + digest[:60])
                c.execute(text('UPDATE cost_job_state SET watermark_json=:w WHERE job_name=:n'),
                          {'w': json.dumps(wm), 'n': f'pub_billing:alibaba:{ACCOUNT}:{day}'})
    writes = []
    def observe(c, cur, sql, *unused):
        if sql.lstrip().split()[0] in ('INSERT', 'UPDATE', 'DELETE'):
            writes.append(sql)
    event.listen(daily_engine, 'before_cursor_execute', observe)
    try:
        with pytest.raises(ValueError):
            run(daily_engine, client, now)
    finally:
        event.remove(daily_engine, 'before_cursor_execute', observe)
    assert writes == []


@pytest.mark.parametrize('fault', ['status', 'pointer', 'queue', 'binding', 'hole'])
def test_invalid_completed_state_or_hole_cannot_advance_progress(daily_engine, fault):
    days = [date(2026, 12, n) for n in (1, 2)]
    client = BillingClient({day: [raw(day)] for day in days})
    run(daily_engine, client)
    with daily_engine.begin() as c:
        name = f'pub_billing:alibaba:{ACCOUNT}:2026-12-01'
        if fault == 'status':
            c.execute(text("UPDATE cost_job_state SET last_status='failed' WHERE job_name=:n"), {'n': name})
        elif fault == 'pointer':
            c.exec_driver_sql("DELETE FROM cost_resource_serving_publication WHERE usage_date='2026-12-01'")
        elif fault == 'queue':
            c.execute(text("INSERT INTO cost_job_state(job_name,watermark_json,last_status) VALUES(:n,'{}','pending')"),
                      {'n': name.replace('pub_billing:', 'daily_attribution:')})
        elif fault == 'binding':
            c.execute(text("UPDATE cost_job_state SET watermark_json='{}' WHERE job_name=:n"), {'n': name})
        else:
            c.execute(text('DELETE FROM cost_job_state WHERE job_name=:n'), {'n': name})
    with pytest.raises(ValueError):
        run(daily_engine, client)
    # The missing first state does not permit using MAX(second) or covering existing L4 facts.
    assert client.reads == days + ([days[0]] if fault == 'hole' else [])
    assert _state(daily_engine, days[1])['stage'] == 'complete'


def test_shanghai_midnight_controls_t_minus_three_without_os_zoneinfo(daily_engine):
    day = date(2026, 12, 1)
    client = BillingClient({day: [raw(day)]})
    assert run(daily_engine, client, datetime(2026, 12, 3, 15, 59, tzinfo=UTC))[
        'target_usage_date'] == '2026-11-30'
    assert client.configs == []
    assert run(daily_engine, client, datetime(2026, 12, 3, 16, tzinfo=UTC))[
        'completed_usage_dates'] == ['2026-12-01']


def test_cli_error_output_does_not_expose_sdk_or_configuration_payload(monkeypatch, capsys):
    def fail(**kwargs):
        raise RuntimeError('secret-resource raw-bill password=my-password')
    monkeypatch.setattr(cli, 'get_settings', fail)
    assert cli.main(['sync-alibaba-public-daily', '--account-id', ACCOUNT, '--enable-pub-billing']) == 1
    output = capsys.readouterr()
    assert json.loads(output.out)['error_type'] == 'RuntimeError'
    assert 'secret' not in output.out + output.err and 'password' not in output.out + output.err


def test_attribution_failure_never_logs_or_persists_error_parameters(daily_engine, caplog):
    day = date(2026, 12, 1)
    _pending(daily_engine, BillingClient({day: [raw(day)]}),
             datetime(2026, 12, 4, tzinfo=UTC))
    with daily_engine.connect() as c:
        errors = c.execute(text('SELECT last_error FROM cost_job_state')).scalars().all()
    assert 'private attribution fault' not in caplog.text + repr(errors)


@pytest.mark.parametrize('fault', ['over_estimate', 'unknown_estimate', 'over_actual',
                                   'unknown_rows', 'truncated', 'period_count', 'invalid_amount'])
def test_incomplete_or_over_budget_source_never_writes_or_advances(daily_engine, fault):
    class FaultyClient(BillingClient):
        def query(self, sql, *, job_config, **kwargs):
            job = super().query(sql, job_config=job_config, **kwargs)
            if fault == 'over_estimate' and job_config.dry_run:
                job.total_bytes_processed = job_config.maximum_bytes_billed + 1
            if fault == 'unknown_estimate' and job_config.dry_run:
                job.total_bytes_processed = None
            if not job_config.dry_run and 'IN UNNEST' in sql:
                rows = job.result()
                if fault == 'over_actual':
                    job.total_bytes_processed = job_config.maximum_bytes_billed + 1
                elif fault == 'unknown_rows':
                    rows = SimpleNamespace(total_rows=None)
                elif fault == 'truncated':
                    class Truncated(Rows):
                        total_rows = 2
                    rows = Truncated(rows)
                elif fault == 'period_count':
                    rows = Rows([])
                job.result = lambda **kw: rows
            return job
    day = date(2026, 12, 1)
    client = FaultyClient({day: [raw(day, list_price_usd='NaN')] if fault == 'invalid_amount' else [raw(day)]})
    with pytest.raises((ValueError, TypeError)):
        run(daily_engine, client, datetime(2026, 12, 4, tzinfo=UTC))
    with daily_engine.connect() as c:
        assert c.execute(text('SELECT COUNT(*) FROM cost_job_state')).scalar_one() == 0
        assert c.execute(text('SELECT COUNT(*) FROM cost_bq_export_summary_daily')).scalar_one() == 0


def test_shared_query_budget_stops_serial_catchup_then_next_run_resumes(daily_engine):
    class CostlyClient(BillingClient):
        def query(self, sql, *, job_config, **kwargs):
            job = super().query(sql, job_config=job_config, **kwargs)
            job.total_bytes_processed = 512 * 1024**2
            return job
    days = [date(2026, 12, n) for n in (1, 2, 3)]
    client = CostlyClient({day: [raw(day)] for day in days})
    now = datetime(2026, 12, 6, tzinfo=UTC)
    with pytest.raises(ValueError, match='budget exhausted'):
        run(daily_engine, client, now)
    assert client.reads == days[:2]
    assert run(daily_engine, client, now)['completed_usage_dates'] == ['2026-12-03']
    assert client.reads == days


def test_completed_noop_does_not_even_construct_bigquery_client(daily_engine):
    from cost_insight.jobs.sync_alibaba_public_daily import run_sync_alibaba_public_daily
    day = date(2026, 12, 1)
    now = datetime(2026, 12, 4, tzinfo=UTC)
    run(daily_engine, BillingClient({day: [raw(day)]}), now)
    result = run_sync_alibaba_public_daily(daily_engine, account_id=ACCOUNT, enabled=True, now=now,
        client_factory=lambda: pytest.fail('no-op must not construct a BQ client'))
    assert result['completed_usage_dates'] == []


def test_orphan_queue_is_not_overwritten_by_first_daily_import(daily_engine):
    day = date(2026, 12, 1)
    queue = f'daily_attribution:alibaba:{ACCOUNT}:{day}'
    with daily_engine.begin() as c:
        c.execute(text("INSERT INTO cost_job_state(job_name,watermark_json,last_status) "
                       "VALUES(:n,:w,'pending')"), {'n': queue, 'w': '{"generation":"foreign"}'})
    writes = []
    def observe(c, cur, sql, *unused):
        if sql.lstrip().startswith(('DELETE FROM cost_', 'UPDATE cost_job_state',
                                    'INSERT INTO cost_bq_export', 'INSERT INTO cost_unmatched')):
            writes.append(sql)
    event.listen(daily_engine, 'before_cursor_execute', observe)
    try:
        with pytest.raises(ValueError, match='queue'):
            run(daily_engine, BillingClient({day: [raw(day)]}),
                datetime(2026, 12, 4, tzinfo=UTC))
    finally:
        event.remove(daily_engine, 'before_cursor_execute', observe)
    assert writes == []
    with daily_engine.connect() as c:
        assert c.execute(text('SELECT watermark_json FROM cost_job_state WHERE job_name=:n'),
                         {'n': queue}).scalar_one() == '{"generation":"foreign"}'
        assert c.execute(text('SELECT COUNT(*) FROM cost_job_state')).scalar_one() == 1


@pytest.mark.parametrize('project,location', [('other-project', 'us-west1'),
                                             ('warehouse-f80fbbe8e8', 'us-central1'),
                                             (None, 'us-west1')])
def test_cli_requires_the_approved_query_project_and_location(monkeypatch, capsys, project, location):
    settings = SimpleNamespace(log_level='WARNING', billing_bigquery=SimpleNamespace(
        project=project, location=location))
    monkeypatch.setattr(cli, 'get_settings', lambda **kw: settings)
    monkeypatch.setattr(cli, 'build_engine', lambda *a: pytest.fail('wrong project must fail before engine'))
    assert cli.main(['sync-alibaba-public-daily', '--account-id', ACCOUNT, '--enable-pub-billing']) == 1
    assert json.loads(capsys.readouterr().out)['error_type'] == 'ValueError'


def test_cli_publishes_and_closes_lazy_client_then_noop_never_builds_one(daily_engine, monkeypatch, capsys):
    from cost_insight.jobs import sync_alibaba_public_daily as daily

    class Clock:
        @staticmethod
        def now(tz):
            return datetime(2026, 12, 4, 4, 50, tzinfo=UTC)
    monkeypatch.setattr(daily, 'datetime', Clock)
    settings = SimpleNamespace(log_level='WARNING', billing_bigquery=SimpleNamespace(
        project='warehouse-f80fbbe8e8', location='us-west1'))
    monkeypatch.setattr(cli, 'get_settings', lambda **kw: settings)
    monkeypatch.setattr(cli, 'build_engine', lambda *a: daily_engine)
    monkeypatch.setattr(daily_engine, 'dispose', lambda: None)
    client = BillingClient({date(2026, 12, 1): [raw(date(2026, 12, 1))]})
    closed = []
    client.close = lambda: closed.append(True)
    monkeypatch.setattr(cli, 'build_billing_bigquery_client', lambda *a: client)
    argv = ['sync-alibaba-public-daily', '--account-id', ACCOUNT, '--enable-pub-billing']
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out)['completed_usage_dates'] == ['2026-12-01']
    assert closed == [True]
    monkeypatch.setattr(cli, 'build_billing_bigquery_client', lambda *a: pytest.fail('no-op client'))
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out)['completed_usage_dates'] == []


@pytest.mark.parametrize('fault', ['empty', 'invalid_amount', 'period_count'])
def test_failed_source_validation_stops_the_shared_query_budget(fault):
    from cost_insight.sources.pub_ci_qa_billing_export import QueryBudget, fetch_alibaba_billing_day

    day = date(2026, 12, 1)
    class ChangedClient(BillingClient):
        def query(self, sql, *, job_config, **kwargs):
            job = super().query(sql, job_config=job_config, **kwargs)
            if fault == 'period_count' and not job_config.dry_run and 'GROUP BY' in sql:
                job.result = lambda **kw: Rows([{'billing_period': day, 'source_rows': 2}])
            return job
    rows = [] if fault == 'empty' else [raw(day, list_price_usd='NaN')] if fault == 'invalid_amount' else [raw(day)]
    client, budget = ChangedClient({day: rows}), QueryBudget()
    with pytest.raises(ValueError):
        fetch_alibaba_billing_day(client, day, budget=budget)
    assert budget.failed is True
    calls = len(client.configs)
    with pytest.raises(ValueError, match='stopped'):
        fetch_alibaba_billing_day(client, day, budget=budget)
    assert len(client.configs) == calls
