"""The existing CLI report sends one error-only Chinese line per cost account."""
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from ci_dashboard.common.config import load_settings
from ci_dashboard.jobs import check_data_freshness as freshness
from ci_dashboard.jobs import cost_source_freshness as sources
from test_cost_latest_integrity import engine as engine, register, seed_day
from test_cost_source_freshness import BigQuery, source_day


@pytest.fixture
def entry(engine, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 28, 1, 10, tzinfo=UTC)
    monkeypatch.setattr(sources, 'datetime', Clock)
    monkeypatch.setattr(freshness, 'build_engine', lambda settings: engine)
    monkeypatch.setattr(freshness, 'CHECKS', [])
    monkeypatch.setenv('FRESHNESS_DRY_RUN', 'false')
    sender = Mock(return_value=True)
    monkeypatch.setattr(freshness, '_send_lark_dm', sender)
    client = BigQuery([source_day(day) for day in ('2026-12-24','2026-12-25','2026-12-26')])
    monkeypatch.setattr('google.cloud.bigquery.Client', lambda **kw: client)
    settings = load_settings({'CI_DASHBOARD_DB_URL':'sqlite://',
        'FRESHNESS_COST_BQ_ENABLED':'true','FRESHNESS_COST_BQ_PROJECT':'warehouse-f80fbbe8e8'})
    return settings, sender, client


def test_account_errors_merged_once_without_successes_or_raw_diagnostics(engine, entry):
    settings, sender, client = entry
    register(engine)
    seed_day(engine)
    client.error = PermissionError('private response/SQL')
    report = freshness.run_check_data_freshness(settings)
    assert len(report.failed) == 1 and len(report.cost_sources) == 3
    message = sender.call_args.args[0]
    assert message.count('aws/946646677266') == 1
    assert all(day in message for day in ('2026-12-24', '2026-12-25', '2026-12-26'))
    assert 'CP1' in message and 'CP2' in message and 'CP3' in message
    assert 'private' not in message and '差额' not in message
    assert len(message.splitlines()) == 2


def test_all_three_days_healthy_stays_silent(engine, entry):
    settings, sender, _ = entry
    register(engine)
    for day in ('2026-12-24', '2026-12-25', '2026-12-26'):
        seed_day(engine, day=day)
    report = freshness.run_check_data_freshness(settings)
    assert report.passed_all and len(report.cost_sources) == 3
    sender.assert_not_called()


def test_dry_run_never_sends_external_message(engine, entry, monkeypatch, capsys):
    settings, sender, _ = entry
    register(engine)
    monkeypatch.setenv('FRESHNESS_DRY_RUN', 'true')
    report = freshness.run_check_data_freshness(settings)
    assert not report.passed_all and 'aws/946646677266' in capsys.readouterr().out
    sender.assert_not_called()


@pytest.mark.parametrize('healthy,expected_exit', [(True, 0), (False, 1)])
def test_cli_exit_reflects_account_checkpoint_failures(engine, entry, monkeypatch, healthy, expected_exit):
    from ci_dashboard.jobs import cli
    settings, _, _ = entry
    register(engine)
    if healthy:
        for day in ('2026-12-24', '2026-12-25', '2026-12-26'):
            seed_day(engine, day=day)
    monkeypatch.setattr(cli, 'get_settings', lambda: settings)
    monkeypatch.setattr(cli, 'configure_logging', lambda level: None)
    monkeypatch.setattr('sys.argv', ['ci-dashboard', 'check-data-freshness'])
    assert cli.main() == expected_exit


def test_removed_internal_cost_checks_leave_non_cost_and_weekly_unmatched():
    # This test intentionally inspects the declared schedule/check contract.
    from ci_dashboard.jobs.check_data_freshness import CHECKS
    names = {c.name for c in CHECKS}
    assert {'ci_l1_builds','roster_employees','cost_unmatched_resource_daily'} <= names
    assert not {'sync_aws_f04_warehouse_daily','cost_bq_export_summary_daily','cost_attribution_daily'} & names
