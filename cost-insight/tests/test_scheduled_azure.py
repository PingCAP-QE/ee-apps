from datetime import timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from cost_insight.common import db_retry
from cost_insight.common.config import load_settings
from cost_insight.jobs import cli
from cost_insight.jobs import sync_warehouse_billing_summary as job
from test_db_resilience import disconnect
from test_sync_warehouse_billing_summary import (
    ACCOUNT,
    END,
    PROJECT,
    RULES,
    START,
    fail_mid_window,
    publish,
    run,
    state,
    window,
)

pytest_plugins = ["test_sync_warehouse_billing_summary"]


@pytest.fixture
def vendor():
    return "azure"


def scheduled(engine):
    return job.run_scheduled_azure(
        engine,
        client=Mock(),
        project=PROJECT,
        tcms_allocation_table=RULES,
        account_ids=[ACCOUNT],
        today=END + timedelta(days=4),
    )


@pytest.mark.parametrize("fault_at", ["summary", "pointer"])
def test_post_write_disconnect_rereads_without_replacing_summary(
    engine, vendor, monkeypatch, fault_at
):
    monkeypatch.setattr(db_retry.time, "sleep", Mock())
    commits = []
    original = job.replace_summary_partition_usage_dates

    def replace(*args, **kwargs):
        result = original(*args, **kwargs)
        commits.append(kwargs["usage_start_date"])
        return result

    monkeypatch.setattr(job, "replace_summary_partition_usage_dates", replace)
    failures = []

    def fault(c, cur, sql, params, ctx, many):
        target = (
            "SELECT currency,COUNT(*) AS n"
            if fault_at == "summary"
            else "SELECT * FROM cost_resource_serving_publication"
        )
        if len(commits) == 1 and not failures and sql.strip().startswith(target):
            failures.append(1)
            raise disconnect()

    event.listen(engine, "before_cursor_execute", fault)
    assert run(engine, vendor)["percent"] == 100
    assert failures == [1] and commits == list(job._dates(START, END))
    db_retry.time.sleep.assert_called_once()


@pytest.mark.parametrize(
    "advance,expected", [(0, "no_newer_eligible_day"), (2, None), (8, "pending_fresh_window")]
)
def test_one_guarded_azure_followup(engine, vendor, monkeypatch, advance, expected):
    failed = fail_mid_window(engine, vendor, monkeypatch)
    monkeypatch.setattr(job, "run_refresh_cost_attribution_from_summary", publish)
    fetches = []

    def fetch(client, **kwargs):
        fetches.append(kwargs.get("recovery_window"))
        begin, end = kwargs.get("recovery_window") or (
            START + timedelta(days=advance),
            END + timedelta(days=advance),
        )
        return window(vendor, start=begin, end=end)

    monkeypatch.setattr(job, "fetch_warehouse_window", fetch)
    result = job.run_scheduled_azure(
        engine,
        client=Mock(),
        project=PROJECT,
        tcms_allocation_table=RULES,
        account_ids=[ACCOUNT],
        today=END + timedelta(days=10),
    )
    assert fetches == [(START, END), None]
    assert result.get("freshness") == expected
    if expected:
        assert result["recovered_from_run_id"] == failed.watermark["run_id"]
        assert state(engine, vendor).watermark["windows"][0]["end"] == str(END)
    else:
        assert result["follows_recovered_run"] != result["run_id"]
        assert state(engine, vendor).watermark["windows"][0]["end"] == str(END + timedelta(days=2))
        for day in (END + timedelta(days=1), END + timedelta(days=2)):
            with engine.connect() as c:
                job._verify_publication(c, vendor, ACCOUNT, day)


def test_followup_rejects_state_replaced_during_discovery(engine, vendor, monkeypatch):
    fail_mid_window(engine, vendor, monkeypatch)
    monkeypatch.setattr(job, "run_refresh_cost_attribution_from_summary", publish)

    def fetch(client, **kwargs):
        if kwargs.get("recovery_window"):
            return window(vendor)
        with engine.begin() as c:
            job.state_store.mark_job_started(
                c, "sync_azure_warehouse_daily", {"run_id": "competitor"}
            )
        return window(vendor, start=START + timedelta(days=2), end=END + timedelta(days=2))

    monkeypatch.setattr(job, "fetch_warehouse_window", fetch)
    with pytest.raises(ValueError, match="owner changed"):
        scheduled(engine)
    assert state(engine, vendor).watermark == {"run_id": "competitor"}


def test_budget_yields_pending_without_widening_or_second_fetch(
    engine, vendor, monkeypatch, capsys
):
    old = {"recovered_from_run_id": "old", "windows": [{"end": str(END)}]}
    call = Mock(return_value=old)
    monkeypatch.setattr(job, "run_sync_warehouse_billing_summary", call)
    monkeypatch.setattr(job, "time", Mock(monotonic=Mock(side_effect=[0, 2700])))
    fetch = Mock(side_effect=AssertionError("out of budget"))
    monkeypatch.setattr(job, "fetch_warehouse_window", fetch)
    settings = load_settings(
        {
            "COST_INSIGHT_DB_URL": "sqlite://",
            "COST_INSIGHT_BILLING_BQ_PROJECT": PROJECT,
            "COST_INSIGHT_BILLING_BQ_LOCATION": "us-west1",
        }
    )
    monkeypatch.setattr(cli, "get_settings", lambda **kwargs: settings)
    monkeypatch.setattr(cli, "build_engine", lambda _: engine)
    monkeypatch.setattr(cli, "build_billing_bigquery_client", lambda _: Mock())
    assert (
        cli.main(["sync-warehouse-billing-summary", "--vendor", "azure", "--account-id", ACCOUNT])
        == 1
    )
    assert "pending_fresh_discovery" in capsys.readouterr().out
    call.assert_called_once()
    fetch.assert_not_called()
