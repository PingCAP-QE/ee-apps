"""Public CLI entrypoints preserve the failed-only scope through the real worker."""
import json
from datetime import datetime
from unittest.mock import Mock

import pytest

from cost_insight.common.config import load_settings
from cost_insight.jobs import cli
from cost_insight.jobs import retry_failed_warehouse_jobs as retry
from cost_insight.jobs import sync_warehouse_billing_summary as worker
from test_retry_failed_warehouse_jobs import IMAGE, NOW, NamespaceAPI
from test_retry_failed_warehouse_jobs import (
    database as database,  # noqa: PLC0414 -- register the shared pytest fixture locally.
)
from test_sync_warehouse_billing_summary import (
    ACCOUNT,
    PROJECT,
    fail_mid_window,
    publish,
)

pytest_plugins = ["test_sync_warehouse_billing_summary"]


def settings():
    return load_settings({"COST_INSIGHT_DB_URL": "sqlite://",
        "COST_INSIGHT_BILLING_BQ_PROJECT": PROJECT, "COST_INSIGHT_BILLING_BQ_LOCATION": "us-west1"})


@pytest.fixture
def vendor():
    return "aws"


def test_recovery_flag_reaches_real_worker_and_prints_original_run(engine, vendor, monkeypatch, capsys):
    failed = fail_mid_window(engine, vendor, monkeypatch)
    monkeypatch.setattr(worker, "run_refresh_cost_attribution_from_summary", publish)
    monkeypatch.setattr(cli, "get_settings", lambda **kwargs: settings())
    monkeypatch.setattr(cli, "build_engine", lambda _: engine)
    monkeypatch.setattr(cli, "build_billing_bigquery_client", lambda _: Mock())
    result = cli.main(["sync-warehouse-billing-summary", "--vendor", "aws", "--account-id", ACCOUNT,
        "--recover-run-id", ACCOUNT + "=" + failed.watermark["run_id"]])
    payload = json.loads(capsys.readouterr().out)
    assert result == 0
    assert payload["recovered_from_run_id"] == failed.watermark["run_id"]
    assert payload["percent"] == 100


@pytest.mark.parametrize("values", [[], ["bad"], [ACCOUNT + "="], ["different=run"],
    [ACCOUNT + "=old "], [ACCOUNT + "= old"], [ACCOUNT + "=one", ACCOUNT + "=two"]])
def test_bad_recovery_scope_is_rejected_before_database_work(monkeypatch, values):
    monkeypatch.setattr(cli, "get_settings", lambda **kwargs: settings())
    build = Mock(side_effect=AssertionError("must not open database"))
    monkeypatch.setattr(cli, "build_engine", build)
    args = ["sync-warehouse-billing-summary", "--vendor", "aws", "--account-id", ACCOUNT]
    if not values:
        args.append("--recover-run-id")
        with pytest.raises(SystemExit):
            cli.main(args)
    else:
        for value in values:
            args += ["--recover-run-id", value]
        with pytest.raises(ValueError, match="ACCOUNT=RUN_ID"):
            cli.main(args)
    build.assert_not_called()


@pytest.mark.parametrize("extra", [["--dry-run"], ["--start-date", "2026-12-01", "--end-date", "2026-12-05"]])
def test_recovery_cannot_be_combined_with_fresh_or_manual_range_modes(monkeypatch, extra):
    monkeypatch.setattr(cli, "get_settings", lambda **kwargs: settings())
    with pytest.raises(ValueError, match="ACCOUNT=RUN_ID"):
        cli.main(["sync-warehouse-billing-summary", "--vendor", "aws", "--account-id", ACCOUNT,
            "--recover-run-id", ACCOUNT + "=old", *extra])


def test_hourly_inspector_cli_uses_namespace_api_and_no_bigquery(database, monkeypatch, capsys):
    api = NamespaceAPI()
    monkeypatch.setattr(cli, "get_settings", lambda **kwargs: settings())
    monkeypatch.setattr(cli, "build_engine", lambda _: database)
    monkeypatch.setattr(retry, "KubernetesAPI", lambda: api)
    monkeypatch.setattr(retry, "datetime", Mock(wraps=datetime, now=Mock(return_value=NOW)))
    monkeypatch.setattr(cli, "build_billing_bigquery_client", Mock(side_effect=AssertionError("no BigQuery")))
    assert cli.main(["retry-failed-warehouse-jobs", "--image", IMAGE]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "created"
    assert len(api.created) == 1
