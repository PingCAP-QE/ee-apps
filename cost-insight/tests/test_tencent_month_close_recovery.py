"""Month-close outcomes through the public Tencent importer and persisted source state."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text

from cost_insight.common.config import TencentBillingSettings
from cost_insight.jobs.sync_tencent_billing_summary import run_sync_tencent_billing_summary
from cost_insight.sources.tencent_billing import (
    TencentBillMonthSummary,
    TencentBillPage,
    TencentBillSummaryNotReady,
)
from test_sync_tencent_billing_summary import ACCOUNT_ID, _detail, _engine

JOB = f"sync_tencent_billing_summary:tencent:{ACCOUNT_ID}"
MONTH = date(2026, 11, 1)


def _seed(engine, *, first="2026-11-01", last="2026-11-29", raw_day=MONTH):
    run_sync_tencent_billing_summary(
        engine, settings=TencentBillingSettings(account_id=ACCOUNT_ID),
        bill_day_start=raw_day, bill_day_end=raw_day,
        fetch_page=lambda **_: TencentBillPage((_detail(1, day=raw_day.isoformat()),), 1, None),
        sleep=lambda _: None,
    )
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO cost_job_state(job_name, watermark_json, last_status, updated_at)
            VALUES (:name, :watermark, 'succeeded', CURRENT_TIMESTAMP)
        """), {"name": JOB, "watermark": json.dumps({
            "account_id": ACCOUNT_ID, "first_completed_bill_day": first,
            "last_completed_bill_day": last,
        })})


def _saved(engine):
    with engine.connect() as connection:
        return json.loads(connection.execute(text("""
            SELECT watermark_json FROM cost_job_state WHERE job_name=:name
        """), {"name": JOB}).scalar_one())


def test_official_close_does_not_reconcile_before_month_end_bill_day_is_complete():
    engine = _engine()
    calls = []

    def summary(**kwargs):
        calls.append(kwargs["month"])
        return TencentBillMonthSummary("2026-11", Decimal(4), Decimal(3))

    try:
        _seed(engine)
        settings = TencentBillingSettings(account_id=ACCOUNT_ID, earliest_bill_day=MONTH)
        run_sync_tencent_billing_summary(
            engine, settings=settings, now=datetime(2026, 12, 2, 5, tzinfo=UTC),
            fetch_page=lambda **_: pytest.fail("no raw import due"),
            fetch_month_summary=summary, sleep=lambda _: None,
        )
        assert calls == []
        assert _saved(engine).get("reconciled_months", {}).get("2026-11", {}).get("status") != "matched-real-cost-only"

        run_sync_tencent_billing_summary(
            engine, settings=settings, now=datetime(2026, 12, 3, 5, tzinfo=UTC),
            fetch_page=lambda **_: TencentBillPage((_detail(2, day="2026-11-30"),), 1, None),
            fetch_month_summary=summary, sleep=lambda _: None,
        )
        assert calls == ["2026-11"]
        assert _saved(engine)["reconciled_months"]["2026-11"]["status"] == "matched-real-cost-only"
    finally:
        engine.dispose()


@pytest.mark.parametrize("hour,minute,expected_calls", ((2, 0, []), (10, 59, []), (11, 0, ["2026-11"])))
def test_month_close_keeps_the_existing_shanghai_official_time_boundary(hour, minute, expected_calls):
    engine = _engine()
    calls = []

    def summary(**kwargs):
        calls.append(kwargs["month"])
        return TencentBillMonthSummary("2026-11", Decimal(2), Decimal("1.5"))

    try:
        _seed(engine, first="2026-11-01", last="2026-11-30")
        run_sync_tencent_billing_summary(
            engine, settings=TencentBillingSettings(account_id=ACCOUNT_ID, earliest_bill_day=MONTH),
            now=datetime(2026, 12, 1, hour, minute, tzinfo=UTC),
            fetch_page=lambda **_: pytest.fail("no raw import due"),
            fetch_month_summary=summary, sleep=lambda _: None,
        )
        assert calls == expected_calls
        status = _saved(engine).get("reconciled_months", {}).get("2026-11", {}).get("status")
        assert (status == "matched-real-cost-only") is bool(expected_calls)
    finally:
        engine.dispose()


def test_later_scheduled_start_does_not_prove_an_older_month_end_was_imported():
    engine = _engine()
    try:
        _seed(engine, first="2026-12-01", last="2026-12-01")
        run_sync_tencent_billing_summary(
            engine, settings=TencentBillingSettings(account_id=ACCOUNT_ID, earliest_bill_day=MONTH),
            now=datetime(2026, 12, 4, 5, tzinfo=UTC),
            fetch_page=lambda **_: pytest.fail("no raw import due"),
            fetch_month_summary=lambda **_: pytest.fail("month end is not covered"),
            sleep=lambda _: None,
        )
        assert _saved(engine).get("reconciled_months", {}).get("2026-11", {}).get("status") != "matched-real-cost-only"
    finally:
        engine.dispose()


def test_completed_full_month_range_proves_coverage_with_an_empty_month_end():
    engine = _engine()
    try:
        _seed(engine)
        settings = TencentBillingSettings(account_id=ACCOUNT_ID, earliest_bill_day=MONTH)

        def range_page(**kwargs):
            details = (_detail(1, day="2026-11-01"),) if kwargs["bill_day"] == MONTH else ()
            return TencentBillPage(details, len(details), None)

        run_sync_tencent_billing_summary(
            engine, settings=settings, bill_day_start=MONTH, bill_day_end=date(2026, 11, 30),
            fetch_page=range_page, sleep=lambda _: None,
        )
        run_sync_tencent_billing_summary(
            engine, settings=settings, now=datetime(2026, 12, 2, 5, tzinfo=UTC),
            fetch_page=lambda **_: pytest.fail("no raw import due"),
            fetch_month_summary=lambda **_: TencentBillMonthSummary("2026-11", Decimal(2), Decimal("1.5")),
            sleep=lambda _: None,
        )
        assert _saved(engine)["reconciled_months"]["2026-11"]["status"] == "matched-real-cost-only"
    finally:
        engine.dispose()


def test_known_partial_manual_range_cannot_be_certified_as_a_matched_month():
    engine = _engine()
    calls = []

    def summary(**kwargs):
        calls.append(kwargs["month"])
        return TencentBillMonthSummary("2026-11", Decimal(2), Decimal("1.5"))

    try:
        _seed(engine, last="2026-12-01")
        with engine.begin() as connection:
            connection.execute(text("""
                INSERT INTO cost_job_state(job_name, watermark_json, last_status, updated_at)
                VALUES (:name, :watermark, 'failed', CURRENT_TIMESTAMP)
            """), {"name": JOB + ":range:2026-11-15:2026-11-15", "watermark": json.dumps({
                "account_id": ACCOUNT_ID, "inflight_bill_day": "2026-11-15", "next_offset": 100,
            })})
        with pytest.raises(RuntimeError, match="range raw import is incomplete"):
            run_sync_tencent_billing_summary(
                engine, settings=TencentBillingSettings(account_id=ACCOUNT_ID, earliest_bill_day=MONTH),
                now=datetime(2026, 12, 4, 5, tzinfo=UTC),
                fetch_page=lambda **_: pytest.fail("no scheduled raw import due"),
                fetch_month_summary=summary, sleep=lambda _: None,
            )
        assert calls == []
        assert _saved(engine).get("reconciled_months", {}).get("2026-11", {}).get("status") != "matched-real-cost-only"
    finally:
        engine.dispose()


def _seed_neighboring_months(engine):
    _seed(engine, first="2026-07-01", last="2026-09-30", raw_day=date(2026, 7, 15))
    for index, day in ((2, date(2026, 8, 15)), (3, date(2026, 9, 15))):
        run_sync_tencent_billing_summary(
            engine, settings=TencentBillingSettings(account_id=ACCOUNT_ID),
            bill_day_start=day, bill_day_end=day,
            fetch_page=lambda index=index, day=day, **_: TencentBillPage(
                (_detail(index, day=day.isoformat()),), 1, None,
            ), sleep=lambda _: None,
        )


def test_missing_one_month_with_neighboring_raw_cannot_clear_its_recorded_mismatch():
    engine = _engine()
    totals = {"2026-07": Decimal("1.5"), "2026-08": Decimal(3), "2026-09": Decimal("1.5")}

    def run():
        return run_sync_tencent_billing_summary(
            engine, settings=TencentBillingSettings(account_id=ACCOUNT_ID, earliest_bill_day=date(2026, 7, 1)),
            now=datetime(2026, 10, 3, 5, tzinfo=UTC),
            fetch_page=lambda **_: pytest.fail("no scheduled raw import due"),
            fetch_month_summary=lambda month: TencentBillMonthSummary(month, Decimal(9), totals[month]),
            sleep=lambda _: None,
        )

    try:
        _seed_neighboring_months(engine)
        with pytest.raises(ValueError, match="month-close reconciliation failed"):
            run()
        assert _saved(engine)["reconciled_months"]["2026-08"]["status"] == "mismatch"
        with engine.begin() as connection:
            connection.execute(text("""
                DELETE FROM cost_bq_export_summary_daily
                WHERE usage_date BETWEEN '2026-08-01' AND '2026-08-31'
            """))
        totals["2026-08"] = Decimal(0)
        with pytest.raises(ValueError, match="month-close reconciliation failed"):
            run()
        assert _saved(engine)["reconciled_months"]["2026-08"]["status"] == "mismatch"

        # A present zero-net fact is not missing data and can genuinely reconcile to zero.
        run_sync_tencent_billing_summary(
            engine, settings=TencentBillingSettings(account_id=ACCOUNT_ID),
            bill_day_start=date(2026, 8, 15), bill_day_end=date(2026, 8, 15),
            fetch_page=lambda **_: TencentBillPage((_detail(2, day="2026-08-15", cost="0"),), 1, None),
            sleep=lambda _: None,
        )
        run()
        assert _saved(engine)["reconciled_months"]["2026-08"]["status"] == "matched-real-cost-only"
    finally:
        engine.dispose()


@pytest.mark.parametrize("later_total,expected_status", (
    (Decimal("1.5"), "matched-real-cost-only"), (Decimal(3), "mismatch"),
))
def test_persistent_old_month_mismatch_does_not_starve_later_closed_months(later_total, expected_status):
    engine = _engine()
    calls = []

    def summary(*, month):
        calls.append(month)
        total = {"2026-07": Decimal("1.5"), "2026-08": Decimal(3), "2026-09": later_total}[month]
        return TencentBillMonthSummary(month, Decimal(9), total)

    def run():
        return run_sync_tencent_billing_summary(
            engine, settings=TencentBillingSettings(account_id=ACCOUNT_ID, earliest_bill_day=date(2026, 7, 1)),
            now=datetime(2026, 10, 3, 5, tzinfo=UTC),
            fetch_page=lambda **_: pytest.fail("no scheduled raw import due"),
            fetch_month_summary=summary, sleep=lambda _: None,
        )

    try:
        _seed_neighboring_months(engine)
        with pytest.raises(ValueError, match="month-close reconciliation failed"):
            run()
        records = _saved(engine)["reconciled_months"]
        assert calls == ["2026-07", "2026-08", "2026-09"]
        assert records["2026-08"]["status"] == "mismatch"
        assert records["2026-09"]["status"] == expected_status
        with pytest.raises(ValueError, match="month-close reconciliation failed"):
            run()
        expected_retry = ["2026-08"] + (["2026-09"] if expected_status == "mismatch" else [])
        assert calls[3:] == expected_retry
    finally:
        engine.dispose()


@pytest.mark.parametrize("final_correction", ("local", "official"))
def test_unresolved_mismatch_is_rechecked_and_only_a_real_match_clears_failure(final_correction):
    engine = _engine()
    calls = []
    ready = True
    official = Decimal(3)

    def summary(**kwargs):
        calls.append(kwargs["month"])
        if not ready:
            raise TencentBillSummaryNotReady("synthetic not-ready response")
        return TencentBillMonthSummary("2026-11", Decimal(50), official)

    def run():
        return run_sync_tencent_billing_summary(
            engine, settings=TencentBillingSettings(account_id=ACCOUNT_ID, earliest_bill_day=MONTH),
            now=datetime(2026, 12, 4, 5, tzinfo=UTC),
            fetch_page=lambda **_: pytest.fail("no raw import due"),
            fetch_month_summary=summary, sleep=lambda _: None,
        )

    try:
        _seed(engine, last="2026-12-01")
        with pytest.raises(ValueError, match="month-close reconciliation failed"):
            run()
        assert _saved(engine)["reconciled_months"]["2026-11"]["status"] == "mismatch"
        with pytest.raises(ValueError, match="month-close reconciliation failed"):
            run()
        assert calls == ["2026-11", "2026-11"]

        # Component cost is observational: changing only list cost cannot clear a net mismatch.
        with engine.begin() as connection:
            connection.execute(text("UPDATE cost_bq_export_summary_daily SET list_cost=9"))
        with pytest.raises(ValueError, match="month-close reconciliation failed"):
            run()
        assert calls == ["2026-11"] * 3
        with engine.begin() as connection:
            connection.execute(text("UPDATE cost_bq_export_summary_daily SET net_cost=2, effective_cost=2"))
        with pytest.raises(ValueError, match="month-close reconciliation failed"):
            run()

        ready = False
        with pytest.raises(ValueError, match="month-close reconciliation failed"):
            run()
        record = _saved(engine)["reconciled_months"]["2026-11"]
        assert record["status"] == "mismatch" and record["summary_ready"] is False
        assert record["source_real_total_cost"] == "3" and record["source_total_cost"] == "50"

        # Becoming ready is not itself a monetary correction.
        ready = True
        with pytest.raises(ValueError, match="month-close reconciliation failed"):
            run()
        assert _saved(engine)["reconciled_months"]["2026-11"]["status"] == "mismatch"
        assert calls == ["2026-11"] * 6

        if final_correction == "local":
            with engine.begin() as connection:
                connection.execute(text("UPDATE cost_bq_export_summary_daily SET net_cost=3, effective_cost=3"))
        else:
            official = Decimal(2)  # Upstream correction, with no further local money change.
        run()
        record = _saved(engine)["reconciled_months"]["2026-11"]
        assert record["status"] == "matched-real-cost-only"
        assert record["imported_net_cost"] == record["source_real_total_cost"] == str(official)
        assert record["source_total_cost"] == "50" and record["imported_list_cost"] == "9"
        assert len(calls) == 7
        run()
        assert len(calls) == 7  # Already matched months retain their existing cache semantics.
    finally:
        engine.dispose()


@pytest.mark.parametrize("prerequisite", ("month_end", "missing_raw", "partial_start"))
def test_incomplete_coverage_or_missing_raw_cannot_hide_an_existing_mismatch(prerequisite):
    engine = _engine()
    try:
        first = "2026-11-15" if prerequisite == "partial_start" else "2026-11-01"
        last = "2026-11-29" if prerequisite == "month_end" else "2026-12-01"
        _seed(engine, first=first, last=last)
        watermark = _saved(engine)
        watermark["reconciled_months"] = {"2026-11": {"status": "mismatch"}}
        with engine.begin() as connection:
            connection.execute(text("UPDATE cost_job_state SET watermark_json=:watermark WHERE job_name=:name"),
                               {"watermark": json.dumps(watermark), "name": JOB})
            if prerequisite == "missing_raw":
                connection.execute(text("DELETE FROM cost_bq_export_summary_daily"))
            elif prerequisite == "partial_start":
                connection.execute(text("""
                    UPDATE cost_bq_export_summary_daily
                    SET usage_date='2026-11-15', export_partition_date='2026-11-15'
                """))
        now = datetime(2026, 12, 2 if prerequisite == "month_end" else 4, 5, tzinfo=UTC)
        with pytest.raises(ValueError, match="month-close reconciliation failed"):
            run_sync_tencent_billing_summary(
                engine, settings=TencentBillingSettings(account_id=ACCOUNT_ID, earliest_bill_day=MONTH),
                now=now, fetch_page=lambda **_: pytest.fail("no raw import due"),
                fetch_month_summary=lambda **_: pytest.fail("incomplete coverage must not compare money"),
                sleep=lambda _: None,
            )
        assert _saved(engine)["reconciled_months"]["2026-11"]["status"] == "mismatch"
        with engine.connect() as connection:
            assert connection.execute(text("SELECT last_status FROM cost_job_state WHERE job_name=:name"),
                                      {"name": JOB}).scalar_one() == "failed"
    finally:
        engine.dispose()
