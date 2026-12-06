"""Recovery-only workers must never admit fresh work after a stale inspection."""
from unittest.mock import Mock

import pytest

from cost_insight.jobs import sync_warehouse_billing_summary as job
from test_sync_warehouse_billing_summary import (
    ACCOUNT,
    END,
    PROJECT,
    RULES,
    START,
    fail_mid_window,
    publish,
    run_accounts,
    state,
    window,
)

pytest_plugins = ["test_sync_warehouse_billing_summary"]


@pytest.fixture
def vendor():
    return "aws"


def test_recovery_refuses_a_checkpoint_that_already_succeeded(ordinary_aws_engine, monkeypatch):
    run_accounts(ordinary_aws_engine)
    before = state(ordinary_aws_engine, "aws", ACCOUNT)
    source = Mock(side_effect=AssertionError("must not discover a fresh window"))
    monkeypatch.setattr(job, "fetch_warehouse_window", source)

    with pytest.raises(ValueError, match="superseded"):
        job.run_sync_warehouse_billing_summary(
            ordinary_aws_engine, client=Mock(), vendor="aws", account_ids=[ACCOUNT],
            project=PROJECT, tcms_allocation_table=RULES,
            recover_run_ids={ACCOUNT: before.watermark["run_id"]},
        )

    assert state(ordinary_aws_engine, "aws", ACCOUNT) == before
    source.assert_not_called()


def test_recovery_uses_the_original_window_and_predecessor(engine, vendor, monkeypatch):
    failed = fail_mid_window(engine, vendor, monkeypatch)
    monkeypatch.setattr(job, "run_refresh_cost_attribution_from_summary", publish)
    fetched = []

    def source(client, **kwargs):
        fetched.append(kwargs.get("recovery_window"))
        return window(vendor)

    monkeypatch.setattr(job, "fetch_warehouse_window", source)
    result = job.run_sync_warehouse_billing_summary(
        engine, client=Mock(), vendor="aws", account_ids=[ACCOUNT], project=PROJECT,
        tcms_allocation_table=RULES, recover_run_ids={ACCOUNT: failed.watermark["run_id"]},
    )
    assert fetched == [(START, END)]
    assert result["recovered_from_run_id"] == failed.watermark["run_id"]
    assert result["windows"] == failed.watermark["windows"]
    assert result["percent"] == 100 and len(result["completed_account_days"]) == 5
    assert state(engine, "aws", ACCOUNT).last_status == "succeeded"


@pytest.mark.parametrize("change", ["new_run", "running", "missing_window"])
def test_recovery_refuses_changed_checkpoints_before_source_reads(engine, vendor, monkeypatch, change):
    from cost_insight.jobs import state_store
    failed = fail_mid_window(engine, vendor, monkeypatch)
    before = failed.watermark.copy()
    if change == "new_run":
        before["run_id"] = "a-new-owner"
    elif change == "missing_window":
        before["windows"] = []
    with engine.begin() as c:
        if change == "running":
            state_store.mark_job_started(c, failed.job_name, before)
        else:
            state_store.mark_job_failed(c, failed.job_name, before, "new failure")
    snapshot = state(engine, "aws", ACCOUNT)
    source = Mock(side_effect=AssertionError("must not discover a fresh window"))
    monkeypatch.setattr(job, "fetch_warehouse_window", source)
    with pytest.raises(ValueError, match="superseded"):
        job.run_sync_warehouse_billing_summary(
            engine, client=Mock(), vendor="aws", account_ids=[ACCOUNT], project=PROJECT,
            tcms_allocation_table=RULES, recover_run_ids={ACCOUNT: failed.watermark["run_id"]},
        )
    source.assert_not_called()
    assert state(engine, "aws", ACCOUNT) == snapshot


def test_recovery_does_not_bypass_or_migrate_an_unfenced_legacy_worker(engine, vendor, monkeypatch):
    from sqlalchemy import text
    failed = fail_mid_window(engine, vendor, monkeypatch)
    with engine.begin() as c:
        c.execute(text("UPDATE cost_job_state SET last_status='running' WHERE job_name='sync_aws_warehouse_daily'"))
    source = Mock(side_effect=AssertionError("must not read source around a legacy writer"))
    monkeypatch.setattr(job, "fetch_warehouse_window", source)
    with pytest.raises(ValueError, match="legacy"):
        job.run_sync_warehouse_billing_summary(
            engine, client=Mock(), vendor="aws", account_ids=[ACCOUNT], project=PROJECT,
            tcms_allocation_table=RULES, recover_run_ids={ACCOUNT: failed.watermark["run_id"]},
        )
    assert state(engine, "aws", ACCOUNT) == failed
    source.assert_not_called()


@pytest.mark.parametrize("second_account_fails", [False, True])
def test_multi_account_recovery_reports_partial_failure_without_replaying_success(
    ordinary_aws_engine, monkeypatch, second_account_fails,
):
    engine = ordinary_aws_engine
    monkeypatch.setattr(job, "run_refresh_cost_attribution_from_summary",
        Mock(side_effect=RuntimeError("original transport failure")))
    with pytest.raises(job.WarehouseAccountFailures):
        run_accounts(engine)
    old = {a: state(engine, "aws", a) for a in (ACCOUNT, "account-b")}

    def publisher(engine, **kwargs):
        if second_account_fails and kwargs["source"].account_id == "account-b":
            raise RuntimeError("second account still unavailable")
        publish(engine, **kwargs)

    monkeypatch.setattr(job, "run_refresh_cost_attribution_from_summary", publisher)
    mapping = {a: s.watermark["run_id"] for a, s in old.items()}
    if second_account_fails:
        with pytest.raises(job.WarehouseAccountFailures) as failure:
            run_accounts(engine, recover_run_ids=mapping)
        results = failure.value.summary["account_results"]
    else:
        results = run_accounts(engine, recover_run_ids=mapping)["account_results"]
    assert results[ACCOUNT]["status"] == "succeeded"
    assert results["account-b"]["status"] == ("failed" if second_account_fails else "succeeded")
    for account in mapping:
        current = state(engine, "aws", account)
        assert current.watermark["recovered_from_run_id"] == old[account].watermark["run_id"]
        assert current.watermark["windows"] == old[account].watermark["windows"]
    completed = state(engine, "aws", ACCOUNT)
    with pytest.raises(ValueError, match="superseded"):
        job.run_sync_warehouse_billing_summary(engine, client=Mock(), vendor="aws",
            account_ids=[ACCOUNT], project=PROJECT, tcms_allocation_table=RULES,
            recover_run_ids={ACCOUNT: mapping[ACCOUNT]})
    assert state(engine, "aws", ACCOUNT) == completed


@pytest.mark.parametrize("mapping", [{}, {ACCOUNT: ""}, {"different-account": "run"}])
def test_recovery_requires_an_exact_account_to_run_mapping(engine, mapping):
    with pytest.raises(ValueError, match="exact failed run IDs"):
        job.run_sync_warehouse_billing_summary(
            engine, client=Mock(), vendor="aws", account_ids=[ACCOUNT], project=PROJECT,
            tcms_allocation_table=RULES, recover_run_ids=mapping,
        )
