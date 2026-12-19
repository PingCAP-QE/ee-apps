"""Daily public billing through real SQLite attribution/publication and a BQ boundary double."""
import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from cost_insight.jobs import cli
from cost_insight.sources.pub_ci_qa_billing_export import F04, F04_TAG, BillingScope
from test_alibaba_public_daily import Rows
from test_pub_billing_sync import _create_tcms_table, _register_public_source
from test_pub_billing_sync import pub_engine as pub_engine  # noqa: PLC0414 -- fixture re-export
from test_pub_ci_qa_billing import source_row

DAY = date(2026, 12, 1)
NOW = datetime(2026, 12, 4, 4, 50, tzinfo=UTC)
GCP = 'pingcap-testing-account'
APPROVED = [('gcp', account) for account in (
    'pingcap-testing-account', 'qa-infra-dev', 'gcp-qa-system-testing-dev',
    'qa-kernel-test', 'gcp-qa-dbaas-dev',
)] + [('aws', account) for account in (
    '131464424160', '296171618728', '380838443567', '676546228356', '986330900858',
)] + [('azure', 'aaa5414d-7537-4e24-99bd-a7a841221810'), ('alibaba', '5028760335873601')]


class BillingClient:
    def __init__(self, vendor, account, rows):
        self.vendor, self.account, self.rows = vendor, account, rows
        self.reads, self.calls = [], []
        self.closed = False

    def query(self, sql, *, job_config, **kwargs):
        params = {p.name: p.value if hasattr(p, 'value') else p.values
                  for p in job_config.query_parameters}
        assert params['account_id'] == self.account
        assert f'.{self.vendor}_resource_daily_cost`' in sql
        assert kwargs['location'] == 'us-west1'
        if self.account == F04:
            assert 'tag_used_by = @used_by' in sql and params['used_by'] == F04_TAG
        self.calls.append((sql, job_config, params))
        if job_config.dry_run:
            return SimpleNamespace(total_bytes_processed=1)
        day = params['usage_date']
        rows = self.rows.get(day, [])
        if isinstance(rows, Exception):
            raise rows
        if 'GROUP BY billing_period' in sql:
            counts = {}
            for row in rows:
                counts[row['billing_period']] = counts.get(row['billing_period'], 0) + 1
            rows = [{'billing_period': period, 'source_rows': count} for period, count in counts.items()]
        else:
            self.reads.append(day)
            rows = [row for row in rows if row['billing_period'] in params['billing_periods']]
        return SimpleNamespace(total_bytes_processed=1, result=lambda **kw: Rows(rows), cancel=lambda **kw: None)

    def close(self):
        self.closed = True


def raw(vendor='gcp', account=GCP, day=DAY, **changes):
    if account == F04:
        changes = {'tag_used_by': F04_TAG, 'labels_json': json.dumps({'user_usedby': F04_TAG}), **changes}
    changes.setdefault('billing_period', day.replace(day=1))
    return source_row(provider=vendor, account_id=account, usage_date=day, **changes)


def prepare(engine, vendor, account):
    with engine.begin() as c:
        if (vendor, account) != ('gcp', GCP):
            _register_public_source(c, BillingScope(vendor, account, DAY, (DAY,)))
        if vendor in ('aws', 'azure'):
            _create_tcms_table(c)
    return 'resource_allocation' if vendor in ('aws', 'azure') else None


@pytest.mark.parametrize('vendor,account', APPROVED)
def test_public_daily_publishes_a_real_day_and_noop_never_builds_client(pub_engine, vendor, account):
    from cost_insight.jobs.sync_public_billing_daily import run_sync_public_billing_daily

    tcms = prepare(pub_engine, vendor, account)
    client = BillingClient(vendor, account, {DAY: [raw(vendor, account)]})
    result = run_sync_public_billing_daily(pub_engine, vendor=vendor, account_id=account,
        tcms_allocation_table=tcms, enabled=True, now=NOW, client_factory=lambda: client)
    assert result['target_usage_date'] == '2026-12-01'
    assert result['completed_usage_dates'] == ['2026-12-01']
    assert client.reads == [DAY] and client.closed
    with pub_engine.connect() as c:
        for table in ('cost_bq_export_summary_daily', 'cost_attribution_daily', 'cost_resource_serving_daily'):
            row = c.execute(text(f'SELECT currency,list_cost,effective_cost,credit_amount,net_cost FROM {table}')).one()
            assert row[0] == 'USD' and abs(float(row[1]) - 1.000000001) < 1e-10
            assert tuple(row[2:]) == (None, None, None)
        assert c.execute(text("SELECT COUNT(*) FROM cost_job_state WHERE job_name LIKE 'daily_attribution:%'")).scalar() == 0
    def no_client():
        raise AssertionError('no due day must not construct a BQ client')
    assert run_sync_public_billing_daily(pub_engine, vendor=vendor, account_id=account,
        tcms_allocation_table=tcms, enabled=True, now=NOW,
        client_factory=no_client)['completed_usage_dates'] == []


@pytest.mark.parametrize('account', ['676546228356', '296171618728'])
def test_cli_passes_existing_tcms_configuration_to_real_aws_publication(pub_engine, monkeypatch, capsys, account):
    from cost_insight.jobs import sync_public_billing_daily as daily

    with pub_engine.begin() as c:
        _register_public_source(c, BillingScope('aws', account, DAY, (DAY,)))
        _create_tcms_table(c)
        c.execute(text("INSERT INTO resource_allocation VALUES(1,'aws',:account,'{}',"
                       "'fallback@fixture.invalid','service','project','execution',NULL,NULL)"),
                  {'account': account})
    class Clock:
        @staticmethod
        def now(tz):
            return NOW
    monkeypatch.setattr(daily, 'datetime', Clock)
    settings = SimpleNamespace(log_level='WARNING', billing_bigquery=SimpleNamespace(
        project='warehouse-f80fbbe8e8', location='us-west1'),
        tcms_allocation=SimpleNamespace(allocation_table='resource_allocation'))
    monkeypatch.setattr(cli, 'get_settings', lambda **kw: settings)
    monkeypatch.setattr(cli, 'build_engine', lambda *a: pub_engine)
    monkeypatch.setattr(pub_engine, 'dispose', lambda: None)
    client = BillingClient('aws', account, {DAY: [raw('aws', account)]})
    monkeypatch.setattr(cli, 'build_billing_bigquery_client', lambda *a: client)
    assert cli.main(['sync-public-billing-daily', '--vendor', 'aws', '--account-id', account,
                     '--enable-pub-billing']) == 0
    assert '2026-12-01' in capsys.readouterr().out
    with pub_engine.connect() as c:
        assert c.execute(text('SELECT owner,service,project,service_exec_id '
                              'FROM cost_attribution_daily')).one() == (
            'fallback@fixture.invalid', 'service', 'project', 'execution')


def test_legacy_alibaba_alias_uses_t3_and_keeps_existing_policy_identity(pub_engine):
    from cost_insight.jobs.sync_alibaba_public_daily import run_sync_alibaba_public_daily

    account = '5028760335873601'
    with pub_engine.begin() as c:
        _register_public_source(c, BillingScope('alibaba', account, DAY, (DAY,)))
    client = BillingClient('alibaba', account, {DAY: [raw('alibaba', account)]})
    result = run_sync_alibaba_public_daily(pub_engine, account_id=account,
                                         enabled=True, client=client, now=NOW)
    assert result['target_usage_date'] == '2026-12-01'
    assert result['completed_usage_dates'] == ['2026-12-01']
    with pub_engine.connect() as c:
        watermark = c.execute(text("SELECT watermark_json FROM cost_job_state "
            "WHERE job_name='pub_billing:alibaba:5028760335873601:2026-12-01'")).scalar_one()
        assert 'alibaba-public-daily-t2-v1' in watermark
