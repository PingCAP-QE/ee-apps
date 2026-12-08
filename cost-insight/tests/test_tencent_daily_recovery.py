"""Tencent scheduled recovery through public job/CLI and persisted SQL interfaces."""

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text
from tencentcloud.billing.v20180709.billing_client import BillingClient

from cost_insight.common.config import TencentBillingSettings
from cost_insight.jobs import cli, daily_attribution
from cost_insight.jobs import sync_tencent_billing_summary as tencent_job
from cost_insight.jobs.sync_tencent_billing_summary import run_sync_tencent_billing_summary
from cost_insight.sources.tencent_billing import TencentBillPage
from test_allocate_tencent_ci_cost import _SCHEMA as ALLOCATION_SCHEMA
from test_allocate_tencent_ci_cost import _register_mysql_functions
from test_sync_tencent_billing_summary import ACCOUNT_ID, _detail, _engine

DAY = date(2026, 9, 13)
NOW = datetime(2026, 9, 16, 6, tzinfo=UTC)
SETTINGS = TencentBillingSettings(account_id=ACCOUNT_ID, earliest_bill_day=DAY, page_size=2)


@pytest.fixture
def daily_cli(tmp_path, monkeypatch):
    engine = _engine(f"sqlite+pysqlite:///{tmp_path}/tencent.db")

    @event.listens_for(engine, "engine_connect")
    def register(connection):
        _register_mysql_functions(connection)

    with engine.begin() as connection:
        for statement in ALLOCATION_SCHEMA:
            if "CREATE TABLE cost_bq_export_summary_daily" not in statement:
                connection.execute(text(statement))

    state = {
        "details": (_detail(1), _detail(2)), "calls": [], "now": NOW,
        "bill_day": "2026-09-13", "pages": None,
        "month_summary": None, "month_calls": [],
    }

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state["now"] if tz is not None else state["now"].replace(tzinfo=None)

    def detail_page(_client, request):
        assert request.BeginTime.startswith(state["bill_day"])
        state["calls"].append(request.Offset)
        payload = (state["pages"][request.Offset] if state["pages"] is not None else {
            "DetailSet": state["details"] if request.Offset == 0 else (),
            "Total": len(state["details"]),
        })
        return SimpleNamespace(to_json_string=lambda: json.dumps(payload))

    monkeypatch.setenv("TENCENTCLOUD_SECRET_ID", "fixture-id")
    monkeypatch.setenv("TENCENTCLOUD_SECRET_KEY", "fixture-key")
    monkeypatch.setattr(BillingClient, "DescribeBillDetailForOrganization", detail_page)

    def month_summary(_client, request):
        assert state["month_summary"] is not None, "unexpected monthly summary API request"
        state["month_calls"].append(request.Month)
        payload = {"Ready": 1, "SummaryDetail": [{
            "TotalCost": "99", "RealTotalCost": state["month_summary"],
        }]}
        return SimpleNamespace(to_json_string=lambda: json.dumps(payload))

    monkeypatch.setattr(BillingClient, "DescribeBillSummaryForOrganization", month_summary)
    monkeypatch.setattr(tencent_job, "datetime", Clock)
    monkeypatch.setattr(cli, "get_settings", lambda **_: SimpleNamespace(
        tencent_billing=SETTINGS, log_level="INFO",
    ))
    monkeypatch.setattr(cli, "build_engine", lambda _: engine)
    try:
        yield engine, state
    finally:
        engine.dispose()


def test_daily_flag_imports_allocates_and_acknowledges_without_changing_touched_dates(daily_cli, capsys):
    engine, sdk = daily_cli
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["touched_usage_dates"] == ["2026-09-13"]
    assert sdk["calls"] == [0, 2]
    assert _pending(engine) == []
    with engine.connect() as connection:
        publication = connection.execute(text("""
            SELECT active_materialization_version, currency, source_row_count, total_list_cost
            FROM cost_resource_serving_publication
            WHERE vendor='tencent' AND account_id=:account
        """), {"account": ACCOUNT_ID}).one()
        actual = connection.execute(text("""
            SELECT COUNT(*), SUM(list_cost), SUM(effective_cost), SUM(credit_amount), SUM(net_cost)
            FROM cost_resource_serving_daily WHERE materialization_version=:version
        """), {"version": publication.active_materialization_version}).one()
    assert publication[1:] == ("CNY", 2, 4)
    assert actual == (2, 4, 3, None, 3)

    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    retry = json.loads(capsys.readouterr().out)
    assert retry["touched_usage_dates"] == []
    assert sdk["calls"] == [0, 2]
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT active_materialization_version FROM cost_resource_serving_publication
        """)).scalar_one() == publication.active_materialization_version


def test_downstream_failure_keeps_debt_and_retry_drains_it_without_reimport(daily_cli, capsys):
    engine, sdk = daily_cli
    sdk["details"] = (_detail(1) | {"FeeBeginTime": "2026-09-12 23:00:00"}, _detail(2))

    @event.listens_for(engine, "before_cursor_execute")
    def fail_newest(connection, cursor, statement, parameters, context, many):
        if statement.lstrip().startswith("INSERT INTO cost_resource_serving_daily"):
            day = context.compiled_parameters[0]["usage_date"]
            if str(day) == DAY.isoformat():
                raise RuntimeError("injected newest-day storage failure")

    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["failed_usage_dates"] == ["2026-09-13"]
    assert [row.job_name.rsplit(":", 1)[1] for row in _pending(engine)] == ["2026-09-13"]
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT usage_date FROM cost_resource_serving_publication ORDER BY usage_date
        """)).scalars().all() == ["2026-09-12"]
    assert sdk["calls"] == [0, 2]

    event.remove(engine, "before_cursor_execute", fail_newest)
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    retry = json.loads(capsys.readouterr().out)
    assert retry["touched_usage_dates"] == [] and retry["failed_usage_dates"] == []
    assert sdk["calls"] == [0, 2]
    assert _pending(engine) == []
    with engine.connect() as connection:
        actual = connection.execute(text("""
            SELECT usage_date, total_list_cost, currency FROM cost_resource_serving_publication
            ORDER BY usage_date
        """)).all()
    assert actual == [("2026-09-12", 2, "CNY"), ("2026-09-13", 2, "CNY")]


def test_partial_raw_partition_defers_existing_debt_until_resume_completes(daily_cli, capsys):
    engine, sdk = daily_cli
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    capsys.readouterr()
    with engine.begin() as connection:
        old_version = connection.execute(text("""
            SELECT active_materialization_version FROM cost_resource_serving_publication
        """)).scalar_one()
        daily_attribution.enqueue_days(connection, "tencent", ACCOUNT_ID, [DAY])

    sdk["now"] = datetime(2026, 9, 17, 6, tzinfo=UTC)
    sdk["bill_day"] = "2026-09-14"
    overlapping = tuple(
        _detail(i, day="2026-09-14") | {"FeeBeginTime": "2026-09-13 23:00:00"}
        for i in (1, 2, 3)
    )
    sdk["pages"] = {
        0: {"DetailSet": overlapping[:2], "Total": 3},
        2: {"DetailSet": (overlapping[2] | {"OwnerUin": "wrong-account"},), "Total": 3},
    }
    with pytest.raises(ValueError, match="OwnerUin"):
        cli.main(["sync-tencent-billing-summary", "--daily-attribution"])
    assert len(_pending(engine)) == 1
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT active_materialization_version FROM cost_resource_serving_publication
        """)).scalar_one() == old_version
        assert connection.execute(text("SELECT SUM(list_cost) FROM cost_attribution_daily")).scalar_one() == 4
        assert connection.execute(text("SELECT COUNT(*) FROM cost_bq_export_summary_daily")).scalar_one() == 4

    sdk["pages"][2] = {"DetailSet": (overlapping[2],), "Total": 3}
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    assert _pending(engine) == []
    assert sdk["calls"] == [0, 2, 0, 2, 2]
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT total_list_cost, source_row_count, currency FROM cost_resource_serving_publication
        """)).one() == (10, 5, "CNY")


def test_month_mismatch_stays_failed_without_starving_completed_daily_publications(daily_cli, capsys):
    engine, sdk = daily_cli
    sdk.update({
        "now": datetime(2026, 12, 3, 5, tzinfo=UTC), "bill_day": "2026-11-30",
        "details": (_detail(1, day="2026-11-30"), _detail(2, day="2026-11-30")),
        "month_summary": "9",
    })
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO cost_job_state(job_name, watermark_json, last_status, updated_at)
            VALUES (:name, :watermark, 'succeeded', CURRENT_TIMESTAMP)
        """), {"name": f"sync_tencent_billing_summary:tencent:{ACCOUNT_ID}", "watermark": json.dumps({
            "account_id": ACCOUNT_ID, "first_completed_bill_day": "2026-11-01",
            "last_completed_bill_day": "2026-11-29",
        })})

    with pytest.raises(ValueError, match="month-close reconciliation failed"):
        cli.main(["sync-tencent-billing-summary", "--daily-attribution"])
    assert _pending(engine) == []
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT usage_date, total_list_cost, currency FROM cost_resource_serving_publication
        """)).one() == ("2026-11-30", 4, "CNY")

    # The unchanged November mismatch must not stop importing/publishing the next bill day.
    sdk.update({
        "now": datetime(2026, 12, 4, 5, tzinfo=UTC), "bill_day": "2026-12-01",
        "details": (_detail(3, day="2026-12-01"), _detail(4, day="2026-12-01")),
    })
    with pytest.raises(ValueError, match="month-close reconciliation failed"):
        cli.main(["sync-tencent-billing-summary", "--daily-attribution"])
    assert _pending(engine) == [] and sdk["calls"] == [0, 2, 0, 2]
    with engine.connect() as connection:
        publications = connection.execute(text("""
            SELECT usage_date, active_materialization_version, total_list_cost, currency
            FROM cost_resource_serving_publication ORDER BY usage_date
        """)).all()
    assert [(row.usage_date, row.total_list_cost, row.currency) for row in publications] == [
        ("2026-11-30", 4, "CNY"), ("2026-12-01", 4, "CNY"),
    ]

    sdk["month_summary"] = "3"
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["touched_usage_dates"] == [] and result["failed_usage_dates"] == []
    assert sdk["month_calls"] == ["2026-11"] * 3 and sdk["calls"] == [0, 2, 0, 2]
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT usage_date, active_materialization_version, total_list_cost, currency
            FROM cost_resource_serving_publication ORDER BY usage_date
        """)).all() == publications


def test_inactive_source_cannot_drain_old_pending_work_after_import_is_rejected(daily_cli, capsys):
    engine, sdk = daily_cli
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    capsys.readouterr()
    with engine.begin() as connection:
        old = connection.execute(text("""
            SELECT active_materialization_version FROM cost_resource_serving_publication
        """)).scalar_one()
        daily_attribution.enqueue_days(connection, "tencent", ACCOUNT_ID, [DAY])
        connection.execute(text("UPDATE cost_sources SET is_active=0"))

    with pytest.raises(ValueError, match="inactive"):
        cli.main(["sync-tencent-billing-summary", "--daily-attribution"])
    assert len(_pending(engine)) == 1 and sdk["calls"] == [0, 2]
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT active_materialization_version FROM cost_resource_serving_publication
        """)).scalar_one() == old


@pytest.mark.parametrize("range_status", ("running", "failed"))
def test_known_partial_manual_range_blocks_daily_drain_until_that_range_resumes(
    daily_cli, capsys, range_status,
):
    engine, sdk = daily_cli
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    capsys.readouterr()
    with engine.begin() as connection:
        old = connection.execute(text("""
            SELECT active_materialization_version FROM cost_resource_serving_publication
        """)).scalar_one()
        daily_attribution.enqueue_days(connection, "tencent", ACCOUNT_ID, [DAY])

    overlapping = tuple(
        _detail(i, day="2026-09-14") | {"FeeBeginTime": "2026-09-13 23:00:00"}
        for i in (1, 2, 3)
    )
    sdk.update({"bill_day": "2026-09-14", "pages": {
        0: {"DetailSet": overlapping[:2], "Total": 3},
        2: {"DetailSet": (overlapping[2] | {"OwnerUin": "wrong-account"},), "Total": 3},
    }})
    manual = ["sync-tencent-billing-summary", "--bill-day-start", "2026-09-14",
              "--bill-day-end", "2026-09-14"]
    with pytest.raises(ValueError, match="OwnerUin"):
        cli.main(manual)
    with engine.begin() as connection:
        connection.execute(text("""
            UPDATE cost_job_state SET last_status=:status WHERE job_name=:name
        """), {"status": range_status,
               "name": f"sync_tencent_billing_summary:tencent:{ACCOUNT_ID}:range:2026-09-14:2026-09-14"})

    # The scheduled checkpoint itself is complete: only the range marker exposes the partial input.
    with pytest.raises(RuntimeError, match="raw import is incomplete"):
        cli.main(["sync-tencent-billing-summary", "--daily-attribution"])
    assert len(_pending(engine)) == 1 and sdk["calls"] == [0, 2, 0, 2]
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT active_materialization_version FROM cost_resource_serving_publication
        """)).scalar_one() == old
        assert connection.execute(text("SELECT SUM(list_cost) FROM cost_attribution_daily")).scalar_one() == 4

    sdk["pages"][2] = {"DetailSet": (overlapping[2],), "Total": 3}
    assert cli.main(manual) == 0
    capsys.readouterr()
    assert len(_pending(engine)) == 1  # Raw-only manual mode never acknowledges daily work.
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    assert json.loads(capsys.readouterr().out)["touched_usage_dates"] == []
    assert _pending(engine) == [] and sdk["calls"] == [0, 2, 0, 2, 2]
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT total_list_cost, source_row_count, currency FROM cost_resource_serving_publication
        """)).one() == (10, 5, "CNY")


@pytest.mark.parametrize("account,status,inflight", (
    (ACCOUNT_ID + "0", "running", "2026-09-14"),
    (ACCOUNT_ID, "failed", None),
    (ACCOUNT_ID, "succeeded", None),
))
def test_range_fence_is_account_scoped_and_allows_complete_raw_input(
    daily_cli, capsys, account, status, inflight,
):
    engine, sdk = daily_cli
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    capsys.readouterr()
    watermark = {"account_id": account, "last_completed_bill_day": "2026-09-14"}
    if inflight:
        watermark["inflight_bill_day"] = inflight
    with engine.begin() as connection:
        daily_attribution.enqueue_days(connection, "tencent", ACCOUNT_ID, [DAY])
        connection.execute(text("""
            INSERT INTO cost_job_state(job_name, watermark_json, last_status, updated_at)
            VALUES (:name, :watermark, :status, CURRENT_TIMESTAMP)
        """), {"name": f"sync_tencent_billing_summary:tencent:{account}:range:2026-09-14:2026-09-14",
               "watermark": json.dumps(watermark), "status": status})
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    assert _pending(engine) == [] and sdk["calls"] == [0, 2]


def test_rejected_raw_state_ownership_cannot_clear_existing_daily_work(daily_cli, capsys):
    engine, sdk = daily_cli
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    capsys.readouterr()
    name = f"sync_tencent_billing_summary:tencent:{ACCOUNT_ID}"
    with engine.begin() as connection:
        raw = json.loads(connection.execute(text("""
            SELECT watermark_json FROM cost_job_state WHERE job_name=:name
        """), {"name": name}).scalar_one())
        raw["account_id"] = "wrong-account"
        connection.execute(text("UPDATE cost_job_state SET watermark_json=:raw WHERE job_name=:name"),
                           {"raw": json.dumps(raw), "name": name})
        daily_attribution.enqueue_days(connection, "tencent", ACCOUNT_ID, [DAY])
    with pytest.raises(ValueError, match="state belongs to another account"):
        cli.main(["sync-tencent-billing-summary", "--daily-attribution"])
    assert len(_pending(engine)) == 1 and sdk["calls"] == [0, 2]


def test_failed_range_between_bill_days_must_finish_before_pending_drain(daily_cli, capsys):
    engine, sdk = daily_cli
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    capsys.readouterr()
    name = f"sync_tencent_billing_summary:tencent:{ACCOUNT_ID}:range:2026-09-14:2026-09-15"
    armed = False

    def after_checkpoint(connection, cursor, statement, parameters, context, many):
        nonlocal armed
        if not statement.lstrip().upper().startswith("UPDATE COST_JOB_STATE"):
            return
        for row in context.compiled_parameters:
            if row.get("job_name") == name:
                watermark = json.loads(row["watermark_json"])
                if watermark.get("last_completed_bill_day") == "2026-09-14" and not watermark.get("inflight_bill_day"):
                    armed = True

    def fail_next_checkout(connection):
        nonlocal armed
        if armed:
            armed = False
            raise RuntimeError("injected failure between BillDays")

    event.listen(engine, "after_cursor_execute", after_checkpoint)
    event.listen(engine, "begin", fail_next_checkout)
    try:
        with pytest.raises(RuntimeError, match="between BillDays"):
            run_sync_tencent_billing_summary(
                engine, settings=SETTINGS, bill_day_start=date(2026, 9, 14), bill_day_end=date(2026, 9, 15),
                fetch_page=lambda bill_day, **_: TencentBillPage((_detail(10, day=bill_day.isoformat()),), 1, None),
                sleep=lambda _: None,
            )
    finally:
        event.remove(engine, "after_cursor_execute", after_checkpoint)
        event.remove(engine, "begin", fail_next_checkout)
    with engine.begin() as connection:
        row = connection.execute(text("SELECT last_status, watermark_json FROM cost_job_state WHERE job_name=:name"),
                                 {"name": name}).one()
        watermark = json.loads(row.watermark_json)
        assert row.last_status == "failed" and watermark["last_completed_bill_day"] == "2026-09-14"
        assert not watermark.get("inflight_bill_day")
        daily_attribution.enqueue_days(connection, "tencent", ACCOUNT_ID, [DAY])
    with pytest.raises(RuntimeError, match="range raw import is incomplete"):
        cli.main(["sync-tencent-billing-summary", "--daily-attribution"])
    assert len(_pending(engine)) == 1 and sdk["calls"] == [0, 2]
    run_sync_tencent_billing_summary(
        engine, settings=SETTINGS, bill_day_start=date(2026, 9, 14), bill_day_end=date(2026, 9, 15),
        fetch_page=lambda bill_day, **_: TencentBillPage((_detail(10 if bill_day.day == 14 else 11, day=bill_day.isoformat()),), 1, None),
        sleep=lambda _: None,
    )
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    assert _pending(engine) == []


def test_malformed_date_named_range_fails_closed_with_a_controlled_status(daily_cli, capsys):
    engine, sdk = daily_cli
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    capsys.readouterr()
    name = f"sync_tencent_billing_summary:tencent:{ACCOUNT_ID}:range:2026-09-14:2026-09-14"
    with engine.begin() as connection:
        daily_attribution.enqueue_days(connection, "tencent", ACCOUNT_ID, [DAY])
        connection.execute(text("""
            INSERT INTO cost_job_state(job_name, watermark_json, last_status, updated_at)
            VALUES (:name, '[]', 'succeeded', CURRENT_TIMESTAMP)
        """), {"name": name})
    with pytest.raises(RuntimeError, match="range raw import state is malformed"):
        cli.main(["sync-tencent-billing-summary", "--daily-attribution"])
    assert len(_pending(engine)) == 1 and sdk["calls"] == [0, 2]
    with engine.connect() as connection:
        assert connection.execute(text("SELECT watermark_json FROM cost_job_state WHERE job_name=:name"),
                                  {"name": name}).scalar_one() == "[]"


def _pending(engine):
    with engine.connect() as connection:
        return connection.execute(text("""
            SELECT job_name, watermark_json FROM cost_job_state
            WHERE job_name LIKE :prefix AND last_status='pending' ORDER BY job_name
        """), {"prefix": f"daily_attribution:tencent:{ACCOUNT_ID}:%"}).all()


def test_completed_partition_admits_all_usage_dates_and_retry_keeps_the_same_pending_generation():
    engine = _engine()
    calls = []
    details = (
        _detail(1) | {"FeeBeginTime": "2026-09-12 23:00:00"},
        _detail(2),
    )

    def fetch(**kwargs):
        calls.append(kwargs["offset"])
        return TencentBillPage(details if kwargs["offset"] == 0 else (), 2, None)

    try:
        result = run_sync_tencent_billing_summary(
            engine, settings=SETTINGS, now=NOW, fetch_page=fetch,
            queue_attribution=True, sleep=lambda _: None,
        )
        assert calls == [0, 2]
        assert result.touched_usage_dates == (date(2026, 9, 12), DAY)
        pending = _pending(engine)
        assert [row.job_name.rsplit(":", 1)[1] for row in pending] == ["2026-09-12", "2026-09-13"]
        assert all(json.loads(row.watermark_json)["generation"] for row in pending)

        retry = run_sync_tencent_billing_summary(
            engine, settings=SETTINGS, now=NOW, fetch_page=fetch,
            queue_attribution=True, sleep=lambda _: None,
        )
        assert retry.touched_usage_dates == ()
        assert _pending(engine) == pending
        assert calls == [0, 2]
    finally:
        engine.dispose()


def test_queue_failure_rolls_back_final_raw_page_and_resumes_the_same_offset():
    engine = _engine()
    details = tuple(_detail(i) for i in (1, 2, 3))
    calls = []

    def fetch(**kwargs):
        offset = kwargs["offset"]
        calls.append(offset)
        return TencentBillPage(details[offset:offset + 2], 3, None)

    @event.listens_for(engine, "before_cursor_execute")
    def fail_pending_write(connection, cursor, statement, parameters, context, many):
        if statement.lstrip().startswith("INSERT INTO cost_job_state") and any(
            str(row.get("name", "")).startswith("daily_attribution:")
            for row in context.compiled_parameters
        ):
            raise RuntimeError("injected outbox write failure")

    try:
        with pytest.raises(RuntimeError, match="outbox write failure"):
            run_sync_tencent_billing_summary(
                engine, settings=SETTINGS, now=NOW, fetch_page=fetch,
                queue_attribution=True, sleep=lambda _: None,
            )
        assert _pending(engine) == []
        with engine.connect() as connection:
            assert connection.execute(text("SELECT COUNT(*) FROM cost_bq_export_summary_daily")).scalar_one() == 2
            raw = json.loads(connection.execute(text("""
                SELECT watermark_json FROM cost_job_state WHERE job_name=:name
            """), {"name": f"sync_tencent_billing_summary:tencent:{ACCOUNT_ID}"}).scalar_one())
        assert raw["inflight_bill_day"] == "2026-09-13" and raw["next_offset"] == 2
        assert "last_completed_bill_day" not in raw
        event.remove(engine, "before_cursor_execute", fail_pending_write)
        run_sync_tencent_billing_summary(
            engine, settings=SETTINGS, now=NOW, fetch_page=fetch,
            queue_attribution=True, sleep=lambda _: None,
        )
        assert calls == [0, 2, 2]
        assert len(_pending(engine)) == 1
        with engine.connect() as connection:
            assert connection.execute(text("SELECT COUNT(*) FROM cost_bq_export_summary_daily")).scalar_one() == 3
    finally:
        engine.dispose()


def test_raw_only_default_leaves_existing_pending_work_and_manual_json_unchanged(daily_cli, capsys):
    engine, sdk = daily_cli
    with engine.begin() as connection:
        daily_attribution.enqueue_days(connection, "tencent", ACCOUNT_ID, [DAY])
    before = _pending(engine)
    assert cli.main(["sync-tencent-billing-summary"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["touched_usage_dates"] == ["2026-09-13"]
    assert "failed_usage_dates" not in result
    assert _pending(engine) == before
    assert sdk["calls"] == [0, 2]
    with engine.connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM cost_attribution_daily")).scalar_one() == 0
        assert connection.execute(text("SELECT COUNT(*) FROM cost_resource_serving_publication")).scalar_one() == 0


@pytest.mark.parametrize("options", (
    ["--dry-run"],
    ["--bill-day-start", "2026-09-13", "--bill-day-end", "2026-09-13"],
    ["--dry-run", "--bill-day-start", "2026-09-13", "--bill-day-end", "2026-09-13"],
))
def test_daily_flag_rejects_manual_or_partial_modes_before_reading_source(daily_cli, options):
    _engine, sdk = daily_cli
    with pytest.raises(ValueError, match="--daily-attribution requires a complete scheduled"):
        cli.main(["sync-tencent-billing-summary", "--daily-attribution", *options])
    assert sdk["calls"] == []


def test_daily_flag_rejects_an_account_the_fixed_allocator_cannot_process(daily_cli, monkeypatch):
    _engine, sdk = daily_cli
    monkeypatch.setattr(cli, "get_settings", lambda **_: SimpleNamespace(
        tencent_billing=TencentBillingSettings(account_id="other", earliest_bill_day=DAY),
        log_level="INFO",
    ))
    with pytest.raises(ValueError, match="configured Tencent CI account"):
        cli.main(["sync-tencent-billing-summary", "--daily-attribution"])
    assert sdk["calls"] == []


def test_skipped_materialization_cannot_acknowledge_against_an_old_pointer(daily_cli, capsys):
    engine, sdk = daily_cli
    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 0
    capsys.readouterr()
    with engine.begin() as connection:
        old = connection.execute(text("""
            SELECT active_materialization_version FROM cost_resource_serving_publication
        """)).scalar_one()
        daily_attribution.enqueue_days(connection, "tencent", ACCOUNT_ID, [DAY])
        connection.execute(text("DROP TABLE cost_resource_serving_daily"))

    assert cli.main(["sync-tencent-billing-summary", "--daily-attribution"]) == 1
    assert json.loads(capsys.readouterr().out)["failed_usage_dates"] == ["2026-09-13"]
    assert len(_pending(engine)) == 1 and sdk["calls"] == [0, 2]
    with engine.connect() as connection:
        assert connection.execute(text("""
            SELECT active_materialization_version FROM cost_resource_serving_publication
        """)).scalar_one() == old
