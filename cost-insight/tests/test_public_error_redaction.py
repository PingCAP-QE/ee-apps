"""Real DB failures must retain their causes, not private SQL parameters."""
import hashlib
import json
import sqlite3
import traceback
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import StatementError

from cost_insight.jobs import cli
from cost_insight.jobs import resource_current as current
from cost_insight.jobs.sync_pub_ci_qa_billing import reference_digest
from cost_insight.sources.pub_ci_qa_billing_export import (
    BillingScope,
    canonical_json,
    freeze_billing_day,
)
from test_pub_billing_sync import pub_engine as pub_engine  # noqa: PLC0414
from test_public_billing_current import current_engine as current_engine  # noqa: PLC0414
from test_public_billing_current import explicit
from test_public_billing_daily import DAY, GCP, NOW, BillingClient, raw
from test_resource_current import W, publish, ready, row
from test_resource_current import engine as engine  # noqa: PLC0414

PRIVATE_ID = 'fixture-private-resource-sentinel'
PRIVATE_NAME = 'fixture-private-name-sentinel'


def assert_redacted(error):
    pending, seen, sql_errors, dbapi_errors = [error], set(), [], []
    while pending:
        exc = pending.pop()
        if exc is None or id(exc) in seen:
            continue
        seen.add(id(exc))
        if isinstance(exc, StatementError):
            sql_errors.append(exc)
        if isinstance(exc, sqlite3.IntegrityError):
            dbapi_errors.append(exc)
        pending.extend((exc.__cause__, exc.__context__))
    assert sql_errors and dbapi_errors  # Original SQLAlchemy/DBAPI diagnostics survive.
    assert all(exc.hide_parameters for exc in sql_errors)
    rendered = ''.join(traceback.format_exception(error))
    assert PRIVATE_ID not in rendered and PRIVATE_NAME not in rendered


def install_failure(engine, table, *, operation='INSERT'):
    with engine.begin() as c:
        c.exec_driver_sql(f'CREATE TRIGGER private_failure BEFORE {operation} ON {table} '
                         "BEGIN SELECT RAISE(ABORT, 'fixture SQL failure'); END")


def remove_failure(engine):
    with engine.begin() as c:
        c.exec_driver_sql('DROP TRIGGER private_failure')


@pytest.mark.parametrize('mode', ['old', 'new'])
@pytest.mark.parametrize('phase', ['summary', 'detail', 'attribution', 'serving', 'publication', 'ack'])
def test_public_real_sql_failure_redacts_chain_and_same_binding_recovers(current_engine, monkeypatch, caplog, mode, phase):
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', mode)
    tables = {'summary': 'cost_bq_export_summary_daily', 'detail': 'cost_unmatched_resource_daily',
        'attribution': 'cost_attribution_daily', 'serving': current.DAILY if mode == 'new' else 'cost_resource_serving_daily',
        'publication': current.PUBLICATION if mode == 'new' else 'cost_resource_serving_publication', 'ack': 'cost_job_state'}
    install_failure(current_engine, tables[phase], operation='DELETE' if phase == 'ack' else 'INSERT')
    rows = [raw(resource_id=PRIVATE_ID, resource_name=PRIVATE_NAME)]
    with pytest.raises((StatementError, current.UnknownCommit)) as caught:
        explicit(current_engine, rows=rows)
    assert_redacted(caught.value)
    if mode == 'new' and phase not in ('summary', 'detail'):
        assert isinstance(caught.value, current.UnknownCommit)
    assert PRIVATE_ID not in caplog.text and PRIVATE_NAME not in caplog.text
    remove_failure(current_engine)
    assert explicit(current_engine, rows=rows)['stage'] == 'complete'


@pytest.mark.parametrize('mode', ['old', 'new'])
@pytest.mark.parametrize('command', ['manifest', 'daily'])
def test_real_public_cli_failure_outputs_do_not_expose_parameters(current_engine, monkeypatch, tmp_path, capsys, caplog, mode, command):
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', mode)
    settings = SimpleNamespace(log_level='WARNING', billing_bigquery=SimpleNamespace(
        project='warehouse-f80fbbe8e8', location='us-west1'))
    monkeypatch.setattr(cli, 'get_settings', lambda **kwargs: settings)
    monkeypatch.setattr(cli, 'build_engine', lambda *args: current_engine)
    monkeypatch.setattr(current_engine, 'dispose', lambda: None)
    rows = [raw(resource_id=PRIVATE_ID, resource_name=PRIVATE_NAME)]
    install_failure(current_engine, current.DAILY if mode == 'new' else 'cost_resource_serving_daily')
    if command == 'daily':
        from cost_insight.jobs import sync_public_billing_daily as daily
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return NOW.astimezone(tz)
        monkeypatch.setattr(daily, 'datetime', Clock)
        monkeypatch.setattr(cli, 'build_billing_bigquery_client', lambda *args: BillingClient('gcp', GCP, {DAY: rows}))
        assert cli.main(['sync-public-billing-daily', '--vendor', 'gcp', '--account-id', GCP,
                         '--enable-pub-billing']) == 1
        output = capsys.readouterr()
        assert json.loads(output.out)['error_type'] == ('UnknownCommit' if mode == 'new' else 'IntegrityError')
    else:
        frozen = freeze_billing_day(BillingScope('gcp', GCP, DAY, (DAY,)), rows)
        payload = (canonical_json(rows[0]) + '\n').encode()
        path = tmp_path / 'source.jsonl'
        path.write_bytes(payload)
        with current_engine.connect() as c:
            lookup = reference_digest(c, frozen.scope)
        manifest = {'vendor': 'gcp', 'account_id': GCP, 'usage_date': str(DAY), 'billing_periods': [str(DAY)],
            'input_path': str(path), 'input_sha256': hashlib.sha256(payload).hexdigest(), 'complete_result': True,
            'owner': 'fixture', 'run_id': 'cli', 'lookup_digest': lookup, 'authority': {'input_digest': frozen.input_digest,
                'billing_periods': [str(DAY)], 'revision': 'local-fixture', 'authorization_id': 'fixture',
                'complete_day': True, 'local_test': True}}
        file = tmp_path / 'manifest.json'
        file.write_text(json.dumps(manifest))
        args = ['sync-pub-ci-qa-billing', '--vendor', 'gcp', '--account-id', GCP,
                '--usage-date', str(DAY), '--manifest', str(file), '--enable-pub-billing']
        with pytest.raises((StatementError, current.UnknownCommit)) as caught:
            cli.main(args)
        assert_redacted(caught.value)
        output = capsys.readouterr()
    assert PRIVATE_ID not in output.out + output.err + caplog.text
    assert PRIVATE_NAME not in output.out + output.err + caplog.text


@pytest.mark.parametrize('operation', ['input_batch', 'materialize', 'acknowledge'])
def test_direct_current_wrappers_redact_real_sql_errors_without_losing_unknown_commit(engine, monkeypatch, operation):
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    if operation == 'input_batch':
        attempt = current.begin_input(engine, [W], 'S', scope={'whole': W}, owner='fixture')
        with engine.begin() as c:
            c.exec_driver_sql('CREATE TABLE private_input(value TEXT)')
        install_failure(engine, 'private_input')
        def invoke():
            current.input_batch(engine, attempt, W, 1, 'fixed-input',
                lambda c: c.execute(text('INSERT INTO private_input VALUES(:value)'), {'value': PRIVATE_ID}))
    else:
        if operation == 'acknowledge':
            from cost_insight.jobs.daily_attribution import enqueue_days
            with engine.begin() as c:
                enqueue_days(c, W['vendor'], W['account_id'], [DAY])
        revision = ready(engine)
        rows = [row(PRIVATE_ID, 1)]
        if operation == 'materialize':
            install_failure(engine, current.DAILY)
            def invoke():
                publish(engine, revision, rows)
        else:
            publish(engine, revision, rows)
            with engine.connect() as c:
                request = current.ack_request(current.load(c, W), current.verify_certificate(c, W))
            install_failure(engine, 'cost_job_state', operation='DELETE')
            def invoke():
                current.acknowledge(engine, W, request)
    with pytest.raises(current.UnknownCommit) as caught:
        invoke()
    assert_redacted(caught.value)
