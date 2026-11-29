from datetime import date
from unittest.mock import Mock

import pytest
from sqlalchemy import text

from cost_insight.common import db_retry
from cost_insight.common.config import AwsBillingSettings
from cost_insight.jobs import state_store
from cost_insight.jobs import sync_aws_unmatched_resources as aws
from cost_insight.jobs import sync_gcp_unmatched_resources as resources
from test_db_resilience import CommitFaultEngine, disconnect
from test_sync_aws_jobs import _resource_row, _sqlite_engine


def test_final_detail_ack_checks_same_success_before_materializing(monkeypatch):
    db = _sqlite_engine()
    engine = CommitFaultEngine(db, ack_at=3)  # start, single day, final checkpoint
    account, day = "946646677266", date(2026, 5, 2)
    materialize = Mock()
    monkeypatch.setattr(aws, "run_materialize_resource_serving", materialize)
    monkeypatch.setattr(db_retry.time, "sleep", Mock())
    result = aws.run_sync_aws_unmatched_resources(
        engine,
        settings=AwsBillingSettings(account_id=account),
        account_id=account,
        source=aws.AwsBillingSource(account, "billing", aws.AWS_SPLIT_COST_SCHEMA_VERSION),
        usage_start_date=day,
        usage_end_date=day,
        replace_existing_usage_dates=True,
        split_replacement_by_day=True,
        fetch_rows=lambda **_: [{**_resource_row(), "usage_date": day}],
    )
    assert result.rows_written == 1 and engine.calls == 4
    materialize.assert_called_once()
    with db.connect() as c:
        assert (
            state_store.get_job_state(
                c, aws.source_job_name(aws.JOB_NAME, vendor="aws", account_id=account)
            ).last_status
            == "succeeded"
        )


@pytest.mark.parametrize("fault", ["rolled_back", "committed", "superseded", "exhausted"])
def test_split_daily_frozen_spool_and_commit_fence(monkeypatch, fault):
    db = _sqlite_engine()
    account = "946646677266"
    day = date(2026, 5, 2)
    real = aws._replace_split_detail_window
    attempts = []

    def invoke(engine, spool, **kwargs):
        faulty = CommitFaultEngine(engine, ack_at=1 if fault in ("committed", "superseded") else -1)
        try:
            return real(faulty, spool, **kwargs)
        finally:
            attempts.append(faulty.calls)

    monkeypatch.setattr(aws, "_replace_split_detail_window", invoke)

    def wait(_):
        if fault == "superseded":
            with db.begin() as c:
                state_store.mark_job_started(
                    c,
                    aws.source_job_name(aws.JOB_NAME, vendor="aws", account_id=account),
                    {"run_id": "newer"},
                )
                c.execute(text("UPDATE cost_unmatched_resource_daily SET repo='newer'"))

    monkeypatch.setattr(db_retry.time, "sleep", wait)
    writes = []
    old_write = resources._write_unmatched_resource_rows

    def write(c, rows, **kwargs):
        writes.append([row["resource_name"] for row in rows])
        old_write(c, rows, **kwargs)
        if (fault == "rolled_back" and len(writes) == 2) or (
            fault == "exhausted" and len(writes) % 2 == 0
        ):
            raise disconnect()

    monkeypatch.setattr(resources, "_write_unmatched_resource_rows", write)
    monkeypatch.setattr(aws, "run_materialize_resource_serving", Mock())
    rows = [{**_resource_row(), "usage_date": day, "resource_name": f"i-{i}"} for i in range(3)]
    fetch = Mock(return_value=iter(rows))

    def run():
        return aws.run_sync_aws_unmatched_resources(
            db,
            settings=AwsBillingSettings(account_id=account, page_size=2),
            account_id=account,
            source=aws.AwsBillingSource(account, "billing", aws.AWS_SPLIT_COST_SCHEMA_VERSION),
            usage_start_date=day,
            usage_end_date=day,
            replace_existing_usage_dates=True,
            split_replacement_by_day=True,
            fetch_rows=fetch,
        )

    if fault == "exhausted":
        with pytest.raises(type(disconnect())):
            run()
    elif fault == "superseded":
        with pytest.raises(RuntimeError, match="superseded"):
            run()
    else:
        assert run().rows_written == 3
    assert attempts == ([3] if fault == "exhausted" else [2])
    assert writes == [["i-0", "i-1"], ["i-2"]] * (
        3 if fault == "exhausted" else 2 if fault == "rolled_back" else 1
    )
    fetch.assert_called_once()
    with db.connect() as c:
        names = (
            c.execute(
                text(
                    "SELECT resource_name FROM cost_unmatched_resource_daily ORDER BY resource_name"
                )
            )
            .scalars()
            .all()
        )
        assert names == ([] if fault == "exhausted" else ["i-0", "i-1", "i-2"])
        if fault == "superseded":
            assert (
                c.execute(
                    text("SELECT DISTINCT repo FROM cost_unmatched_resource_daily")
                ).scalar_one()
                == "newer"
            )
            state = state_store.get_job_state(
                c, aws.source_job_name(aws.JOB_NAME, vendor="aws", account_id=account)
            )
            assert state.watermark == {"run_id": "newer"}
    assert aws.run_materialize_resource_serving.call_count == int(
        fault in ("rolled_back", "committed")
    )
