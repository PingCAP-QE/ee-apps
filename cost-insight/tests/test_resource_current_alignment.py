"""Missing current schema still refuses atomically; existing old mode remains usable."""
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import StatementError

from cost_insight.jobs.sync_pub_ci_qa_billing import (
    ReplacementAuthority,
    reference_digest,
    sync_billing_day,
)
from cost_insight.sources.pub_ci_qa_billing_export import freeze_billing_day
from test_alibaba_public_daily import BillingClient, raw, run
from test_alibaba_public_daily import daily_engine as daily_engine  # noqa: PLC0414
from test_pub_billing_sync import pub_engine as pub_engine  # noqa: PLC0414
from test_pub_ci_qa_billing import scope, source_row


def snapshot(engine):
    with engine.connect() as connection:
        return {name: [dict(row) for row in connection.execute(text(f'SELECT * FROM {name}')).mappings()]
                for name in inspect(connection).get_table_names()}


def test_explicit_public_new_refuses_atomically_then_same_input_completes_in_old(pub_engine, monkeypatch):
    frozen = freeze_billing_day(scope(), [source_row()])
    with pub_engine.connect() as connection:
        lookup = reference_digest(connection, frozen.scope)
    arguments = {'owner': 'fixture', 'run_id': 'alignment', 'lookup_digest': lookup, 'enabled': True,
                 'authority': ReplacementAuthority.local_fixture(frozen, 'alignment-fixture')}
    before = snapshot(pub_engine)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    with pytest.raises(StatementError):
        sync_billing_day(pub_engine, frozen, **arguments)
    assert snapshot(pub_engine) == before
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'old')
    assert sync_billing_day(pub_engine, frozen, **arguments)['stage'] == 'complete'


def test_alibaba_daily_new_refuses_without_advancing_then_old_catches_up(daily_engine, monkeypatch):
    day = date(2026, 12, 1)
    client = BillingClient({day: [raw(day)]})
    now = datetime(2026, 12, 4, tzinfo=UTC)
    before = snapshot(daily_engine)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    with pytest.raises(StatementError):
        run(daily_engine, client, now)
    assert snapshot(daily_engine) == before
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'old')
    assert run(daily_engine, client, now)['completed_usage_dates'] == [day.isoformat()]
    assert run(daily_engine, client, now)['completed_usage_dates'] == []
