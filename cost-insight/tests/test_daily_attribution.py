"""Scheduled imports retain historical corrections without widening manual commands."""

import os
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import text

from cost_insight.common import db_retry
from cost_insight.common.config import (
    AwsBillingSettings,
    GcpBillingSettings,
    TcmsAllocationSettings,
)
from cost_insight.jobs import cli, state_store
from cost_insight.jobs import daily_attribution as daily
from cost_insight.jobs import sync_gcp_kubernetes_workload_allocations as gke
from cost_insight.jobs.sync_aws_billing_summary import (
    AWS_SPLIT_COST_SCHEMA_VERSION,
    AwsBillingSource,
)
from cost_insight.jobs.sync_gcp_billing_summary import (
    _normalize_summary_row,
    replace_summary_usage_dates,
)
from cost_insight.jobs.sync_tencent_billing_summary import require_complete_tencent_raw_input
from test_db_resilience import CommitFaultEngine, disconnect
from test_gcp_kubernetes_workload_allocations import _rows
from test_gcp_kubernetes_workload_allocations import _sqlite_engine as gke_engine
from test_split_refresh_tidb import _create_tables
from test_sync_gcp_billing_summary import _sqlite_engine, _summary_row

pytest_plugins = ["test_split_refresh_tidb"]

DAY = date(2026, 11, 27)
OLD = DAY - timedelta(days=31)
ACCOUNT = "946646677266"


def _native(engine, vendor, account, *days):
    with engine.begin() as c:
        c.execute(
            text("""CREATE TABLE IF NOT EXISTS cost_resource_serving_publication (
            basis_key TEXT, vendor TEXT, account_id TEXT, usage_date DATE, active_materialization_version TEXT)""")
        )
        for day in days:
            c.execute(
                text(
                    "INSERT INTO cost_resource_serving_publication VALUES ('native', :v, :a, :d, 'v1')"
                ),
                {"v": vendor, "a": account, "d": day},
            )


def test_no_ack_for_skipped_or_wrong_scope_native_publication():
    engine = _sqlite_engine()
    with engine.begin() as c:
        daily.enqueue_days(c, "aws", ACCOUNT, [DAY])
    skipped = Mock()  # Missing migrations: materializer returned without raising.
    assert daily.drain_days(engine, "aws", ACCOUNT, skipped) == [DAY]
    _native(engine, "gcp", ACCOUNT, DAY)
    _native(engine, "aws", "other", DAY)
    _native(engine, "aws", ACCOUNT, OLD)
    assert daily.drain_days(engine, "aws", ACCOUNT, skipped) == [DAY]
    _native(engine, "aws", ACCOUNT, DAY)
    assert daily.drain_days(engine, "aws", ACCOUNT, skipped) == []


@pytest.mark.parametrize("payload,bad_date", (("[]", False), ("{}", False), ('{"generation":""}', False), ('{"generation":"g"}', True)))
def test_malformed_pending_marker_does_not_starve_valid_siblings(payload, bad_date):
    engine = _sqlite_engine()
    _native(engine, "aws", ACCOUNT, DAY)
    bad_day = DAY + timedelta(days=1)
    suffix = "2026-13-01" if bad_date else bad_day.isoformat()
    name = f"daily_attribution:aws:{ACCOUNT}:{suffix}"
    seen = []
    try:
        with engine.begin() as connection:
            daily.enqueue_days(connection, "aws", ACCOUNT, [DAY])
            connection.execute(text("""
                INSERT INTO cost_job_state(job_name, watermark_json, last_status, last_started_at)
                VALUES (:name, :payload, 'pending', CURRENT_TIMESTAMP)
            """), {"name": name, "payload": payload})
        if bad_date:
            with pytest.raises(RuntimeError, match="malformed date markers"):
                daily.drain_days(engine, "aws", ACCOUNT, lambda day: seen.append(day))
        else:
            assert daily.drain_days(engine, "aws", ACCOUNT, lambda day: seen.append(day)) == [bad_day]
        assert seen == [DAY]
        with engine.connect() as connection:
            assert connection.execute(text("SELECT job_name FROM cost_job_state WHERE last_status='pending'")).scalars().all() == [name]
    finally:
        engine.dispose()


def test_returned_publication_version_must_match_before_pending_work_is_acknowledged():
    engine = _sqlite_engine()
    _native(engine, "tencent", ACCOUNT, DAY)
    with engine.begin() as connection:
        daily.enqueue_days(connection, "tencent", ACCOUNT, [DAY])

    assert daily.drain_days(engine, "tencent", ACCOUNT, lambda day: "current") == [DAY]
    with engine.begin() as connection:
        connection.execute(text("""
            UPDATE cost_resource_serving_publication SET active_materialization_version='current'
            WHERE vendor='tencent' AND account_id=:account
        """), {"account": ACCOUNT})
    assert daily.drain_days(engine, "tencent", ACCOUNT, lambda day: "current") == []


def test_exact_publication_version_does_not_acknowledge_a_newer_generation():
    engine = _sqlite_engine()
    _native(engine, "tencent", ACCOUNT, DAY)
    with engine.begin() as connection:
        daily.enqueue_days(connection, "tencent", ACCOUNT, [DAY])

    def publish(day):
        with engine.begin() as connection:
            daily.enqueue_days(connection, "tencent", ACCOUNT, [day])
        return "v1"

    assert daily.drain_days(engine, "tencent", ACCOUNT, publish) == [DAY]
    assert daily.drain_days(engine, "tencent", ACCOUNT, lambda day: "v1") == []


@pytest.mark.skipif(os.environ.get("COST_TEST_LOCAL_TIDB") != "1", reason="local TiDB opt-in")
def test_tidb_tencent_readiness_includes_failed_ranges_but_not_other_accounts(tidb):
    account = "100050658403"
    name = f"sync_tencent_billing_summary:tencent:{account}"
    range_name = name + ":range:2026-11-01:2026-11-30"
    with tidb.begin() as connection:
        _create_tables(connection)
        state_store.mark_job_succeeded(connection, name, {"account_id": account})
        state_store.mark_job_failed(connection, range_name, {
            "account_id": account, "inflight_bill_day": "2026-11-12", "next_offset": 100,
        }, "synthetic failure")
    with (
        tidb.connect() as connection,
        pytest.raises(RuntimeError, match="range raw import is incomplete"),
    ):
        require_complete_tencent_raw_input(connection, account_id=account)
    with tidb.begin() as connection:
        state_store.mark_job_failed(connection, range_name, {
            "account_id": account, "last_completed_bill_day": "2026-11-30",
        }, "synthetic post-raw failure")
        state_store.mark_job_started(connection, name.replace(account, account + "0") +
                                     ":range:2026-11-01:2026-11-30", {
            "account_id": account + "0", "inflight_bill_day": "2026-11-12",
        })
    with tidb.connect() as connection:
        require_complete_tencent_raw_input(connection, account_id=account)


@pytest.mark.skipif(os.environ.get("COST_TEST_LOCAL_TIDB") != "1", reason="local TiDB opt-in")
def test_tidb_native_ack_requires_generation_and_account_day_pointer(tidb):
    with tidb.begin() as c:
        _create_tables(c)
        daily.enqueue_days(c, "aws", ACCOUNT, [OLD, DAY])
    called = []

    def publish(day):
        called.append(day)
        with tidb.begin() as c:
            c.execute(
                text("""INSERT INTO cost_resource_serving_publication
                      (basis_key, vendor, account_id, usage_date, active_materialization_version)
                      VALUES ('native','aws',:account,:day,'v1')"""),
                {"account": ACCOUNT if day == OLD else "other", "day": day},
            )
            if day == OLD:
                daily.enqueue_days(c, "aws", ACCOUNT, [OLD])

    assert daily.drain_days(tidb, "aws", ACCOUNT, publish) == [DAY, OLD]
    assert called == [DAY, OLD]
    assert daily.drain_days(tidb, "aws", ACCOUNT, lambda day: None) == [DAY]
    with tidb.connect() as c:
        assert (
            c.execute(text("SELECT job_name FROM cost_job_state WHERE last_status='pending'"))
            .scalar_one()
            .endswith(str(DAY))
        )


def test_aws_replacement_atomically_admits_interior_empty_days(monkeypatch):
    engine = _sqlite_engine()
    first = DAY - timedelta(days=2)
    rows = [
        _normalize_summary_row(
            {**_summary_row(d.isoformat()), "vendor": "aws", "account_id": ACCOUNT}
        )
        for d in (first, DAY)
    ]
    kwargs = {
        "row_count": 2,
        "vendor": "aws",
        "account_id": ACCOUNT,
        "usage_start_date": first,
        "usage_end_date": DAY,
        "dry_run": False,
        "batch_size": 1,
        "queue_attribution": True,
    }
    with monkeypatch.context() as m:
        m.setattr(
            "cost_insight.jobs.sync_gcp_billing_summary.enqueue_days",
            Mock(side_effect=ValueError("queue")),
        )
        with pytest.raises(ValueError, match="queue"):
            replace_summary_usage_dates(engine, rows, **kwargs)
    with engine.connect() as c:
        assert (
            c.execute(text("SELECT COUNT(*) FROM cost_bq_export_summary_daily")).scalar_one() == 0
        )
    replace_summary_usage_dates(engine, rows, **kwargs)
    _native(engine, "aws", ACCOUNT, first, first + timedelta(days=1), DAY)
    called = []
    assert daily.drain_days(engine, "aws", ACCOUNT, called.append) == []
    assert called == [DAY, DAY - timedelta(days=1), first]


def test_drain_preserves_failures_interruptions_and_newer_generations():
    engine = _sqlite_engine()
    middle = DAY - timedelta(days=1)
    _native(engine, "aws", ACCOUNT, OLD, middle, DAY)
    _native(engine, "aws", "2222", OLD)
    with engine.begin() as c:
        daily.enqueue_days(c, "aws", ACCOUNT, [OLD, middle, DAY])
        daily.enqueue_days(c, "aws", "2222", [OLD])
    calls = []

    def refresh(day):
        calls.append(day)
        if day == middle:
            raise ValueError("verification failed")
        if day == OLD:
            with engine.begin() as c:
                daily.enqueue_days(c, "aws", ACCOUNT, [OLD])  # late correction during publish

    assert daily.drain_days(engine, "aws", ACCOUNT, refresh) == [middle, OLD]
    assert calls == [DAY, middle, OLD]
    with pytest.raises(KeyboardInterrupt):
        daily.drain_days(engine, "aws", ACCOUNT, Mock(side_effect=KeyboardInterrupt()))
    calls.clear()
    assert daily.drain_days(engine, "aws", ACCOUNT, calls.append) == []
    assert calls == [middle, OLD]
    assert daily.drain_days(engine, "aws", "2222", calls.append) == []
    assert calls[-1] == OLD


def test_daily_gcp_runs_healthy_sibling_and_keeps_only_failed_day(tmp_path, monkeypatch, capsys):
    engine = _sqlite_engine(f"sqlite:///{tmp_path}/db")
    settings = SimpleNamespace(
        gcp_billing=GcpBillingSettings(), tcms_allocation=TcmsAllocationSettings(), log_level="INFO"
    )
    monkeypatch.setattr(cli, "get_settings", lambda **kw: settings)
    monkeypatch.setattr(cli, "build_engine", lambda _: engine)
    monkeypatch.setattr(
        cli,
        "_resolve_gcp_sources",
        lambda *a, **k: [GcpBillingSettings(account_id=i) for i in ("bad", "good")],
    )
    real_sync = cli.run_sync_gcp_billing_summary

    def sync(engine, *, settings, queue_attribution):
        assert queue_attribution
        return real_sync(
            engine,
            settings=settings,
            export_partition_start=DAY,
            export_partition_end=DAY,
            queue_attribution=True,
            fetch_rows=lambda **_: [
                {**_summary_row(DAY.isoformat()), "account_id": settings.account_id}
            ],
        )

    monkeypatch.setattr(cli, "run_sync_gcp_billing_summary", sync)

    def allocation(_, *, settings, **kwargs):
        if settings.account_id == "bad":
            raise RuntimeError("DB disconnected")

    monkeypatch.setattr(cli, "run_sync_gcp_kubernetes_workload_allocations", allocation)
    refresh = Mock(
        side_effect=lambda db, **kw: _native(db, "gcp", kw["source"].account_id, kw["start_date"])
    )
    monkeypatch.setattr(cli, "run_refresh_cost_attribution_from_summary", refresh)
    assert cli.main(["sync-gcp-daily"]) == 1
    assert '"failed_accounts": ["bad"]' in capsys.readouterr().out
    assert refresh.call_count == 1 and refresh.call_args.kwargs["source"].account_id == "good"
    seen = []
    _native(engine, "gcp", "bad", DAY)
    for account in ("bad", "good"):
        assert (
            daily.drain_days(engine, "gcp", account, lambda day, a=account: seen.append((a, day)))
            == []
        )
    assert seen == [("bad", DAY)]


@pytest.mark.parametrize(
    "options", [{"limit": 3}, {"replace_existing_partitions": True}, {"dry_run": True}]
)
def test_daily_gcp_rejects_partial_or_manual_replacement(options):
    with pytest.raises(ValueError, match="complete scheduled"):
        cli.run_sync_gcp_billing_summary(
            _sqlite_engine(), settings=GcpBillingSettings(), queue_attribution=True, **options
        )


def test_failed_gcp_overlap_keeps_first_partition_and_validates_project():
    db = _sqlite_engine()
    account = "pingcap-testing-account"
    settings = GcpBillingSettings(account_id=account, export_overlap_days=2, page_size=1)
    common = {"settings": settings, "queue_attribution": True}

    def interrupted(**kw):
        yield _summary_row(OLD.isoformat())
        yield {**_summary_row(OLD.isoformat()), "account_id": "other"}

    with pytest.raises(ValueError, match="outside the scheduled"):
        cli.run_sync_gcp_billing_summary(
            db,
            **common,
            export_partition_start=OLD,
            export_partition_end=DAY,
            fetch_rows=interrupted,
        )

    def reread(**kw):
        assert kw["export_partition_start"] == OLD
        yield _summary_row(OLD.isoformat())
        yield _summary_row(DAY.isoformat())

    result = cli.run_sync_gcp_billing_summary(
        db, **common, export_partition_end=DAY, fetch_rows=reread
    )
    assert set(result.touched_usage_dates) == {OLD, DAY}
    _native(db, "gcp", account, OLD, DAY)
    calls = []
    assert daily.drain_days(db, "gcp", account, calls.append) == []
    assert calls == [DAY, OLD]


@pytest.mark.parametrize("ack_loss", [False, True])
def test_gke_replays_one_day_with_source_lineage_and_fences_superseded_owner(monkeypatch, ack_loss):
    engine = gke_engine()
    scope = date(2026, 8, 10)
    rows, sources = gke.build_gke_workload_allocation_rows(
        account_id="project-1", summary_rows=_rows()
    )
    job = gke.source_job_name(gke.JOB_NAME, vendor="gcp", account_id="project-1")

    def own(run_id):
        with engine.begin() as c:
            state_store.mark_job_started(c, job, {"run_id": run_id})

    own("owner")
    real = gke._write_source_rows
    calls = []

    def write(c, batch):
        calls.append(len(batch))
        if not ack_loss and len(calls) == 1:
            raise disconnect()
        real(c, batch)

    monkeypatch.setattr(gke, "_write_source_rows", write)
    monkeypatch.setattr(db_retry.time, "sleep", Mock())
    kwargs = {
        "account_id": "project-1",
        "source_rows": sources,
        "billing_row_count": 4,
        "usage_start_date": scope,
        "usage_end_date": scope,
        "dry_run": False,
        "batch_size": 1,
        "run_id": "owner",
    }
    faulty = CommitFaultEngine(engine, ack_at=1 if ack_loss else -1)
    assert gke.replace_gke_workload_allocations(faulty, rows, **kwargs) == len(rows)
    assert faulty.calls == 2 and len(calls) == 2
    with engine.connect() as c:
        assert c.execute(
            text(f"SELECT COUNT(*), SUM(list_cost) FROM {gke.ALLOCATION_TABLE}")
        ).one() == (5, 220)
        assert (
            c.execute(text(f"SELECT COUNT(*) FROM {gke.ALLOCATION_SOURCE_TABLE}")).scalar_one() == 1
        )
    # Lost ACK followed by a different run acquiring ownership: no stale replay.
    monkeypatch.setattr(db_retry.time, "sleep", lambda _: own("new"))
    with pytest.raises(RuntimeError, match="superseded"):
        gke.replace_gke_workload_allocations(CommitFaultEngine(engine), rows, **kwargs)
    assert len(calls) == 3
    with pytest.raises(ValueError, match="previous allocations"):
        gke.run_sync_gcp_kubernetes_workload_allocations(
            engine,
            settings=GcpBillingSettings(account_id="project-1"),
            usage_start_date=scope,
            usage_end_date=scope,
            verify_empty=True,
        )


def test_aws_daily_drains_old_day_even_if_detail_failed(tmp_path, monkeypatch):
    engine = _sqlite_engine(f"sqlite:///{tmp_path}/db")
    settings = SimpleNamespace(
        aws_billing=AwsBillingSettings(), tcms_allocation=TcmsAllocationSettings(), log_level="INFO"
    )
    source = AwsBillingSource(ACCOUNT, "billing", AWS_SPLIT_COST_SCHEMA_VERSION)
    monkeypatch.setattr(cli, "get_settings", lambda **kw: settings)
    monkeypatch.setattr(cli, "build_engine", lambda _: engine)
    monkeypatch.setattr(cli, "_resolve_aws_sources", lambda *a, **kw: [source])
    with engine.begin() as c:
        daily.enqueue_days(c, "aws", ACCOUNT, [OLD])

    def summary(db, **kwargs):
        assert kwargs["queue_attribution"] is True
        with db.begin() as c:
            daily.enqueue_days(c, "aws", ACCOUNT, [DAY])
        return SimpleNamespace(
            touched_usage_dates=[DAY],
            export_partition_start=DAY.replace(day=1),
            export_partition_end=DAY.replace(day=1),
        )

    monkeypatch.setattr(cli, "run_sync_aws_billing_summary", summary)
    monkeypatch.setattr(
        cli, "run_sync_aws_parent_residual_allocations", lambda *a, **kw: SimpleNamespace()
    )
    monkeypatch.setattr(
        cli, "run_sync_aws_kubernetes_workload_allocations", lambda *a, **kw: SimpleNamespace()
    )
    monkeypatch.setattr(
        cli, "run_sync_aws_unmatched_resources", Mock(side_effect=RuntimeError("detail failed"))
    )
    seen = []
    _native(engine, "aws", ACCOUNT, DAY, OLD)
    monkeypatch.setattr(
        cli,
        "run_refresh_cost_attribution_from_summary",
        lambda *a, **kw: seen.append(kw["start_date"]),
    )
    assert (
        cli.main(["sync-aws-billing-summary", "--daily-attribution", "--account-id", ACCOUNT]) == 1
    )
    assert seen == [DAY, OLD]
    with pytest.raises(ValueError, match="full scheduled"):
        cli.main(
            [
                "sync-aws-billing-summary",
                "--daily-attribution",
                "--account-id",
                ACCOUNT,
                "--limit",
                "2",
            ]
        )
