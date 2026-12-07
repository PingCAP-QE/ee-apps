from datetime import UTC, date, datetime

import pytest
from sqlalchemy import create_engine, event, text

from ci_dashboard.common.config import CostFreshnessSettings
from ci_dashboard.jobs.cost_latest_integrity import run_latest_cost_checks

NOW = datetime(2026, 12, 7, 1, 10, tzinfo=UTC)
SETTINGS = CostFreshnessSettings(enabled=True, project="warehouse-f80fbbe8e8")


@pytest.fixture
def engine():
    db = create_engine("sqlite://")
    with db.begin() as c:
        c.execute(
            text("""CREATE TABLE cost_sources (
            vendor TEXT, account_id TEXT, display_name TEXT, is_active INTEGER,
            source_schema_version TEXT, source_available_from DATE)""")
        )
        for table in ("cost_bq_export_summary_daily", "cost_attribution_daily"):
            c.execute(
                text(f"""CREATE TABLE {table} (
                vendor TEXT, account_id TEXT, usage_date DATE, currency TEXT,
                list_cost NUMERIC, effective_cost NUMERIC, credit_amount NUMERIC,
                net_cost NUMERIC, sku_name TEXT DEFAULT '', source_rows INTEGER DEFAULT 1,
                updated_at DATETIME DEFAULT '2026-12-06 05:00:00')""")
            )
        c.execute(
            text("""CREATE TABLE cost_resource_serving_publication (
            vendor TEXT, account_id TEXT, usage_date DATE, basis_key TEXT,
            active_materialization_version TEXT, currency TEXT, total_list_cost NUMERIC,
            source_row_count INTEGER, published_at DATETIME)""")
        )
        c.execute(
            text("""CREATE TABLE cost_resource_serving_daily (
            vendor TEXT, account_id TEXT, usage_date DATE, basis_key TEXT,
            materialization_version TEXT)""")
        )
    yield db
    db.dispose()


def register(db, vendor="tencent", account="100050658403", available="2026-08-01"):
    with db.begin() as c:
        c.execute(
            text("""INSERT INTO cost_sources VALUES
            (:vendor,:account,'Name',1,NULL,:available)"""),
            {"vendor": vendor, "account": account, "available": available},
        )


def fact(
    db,
    table,
    *,
    vendor="tencent",
    account="100050658403",
    day="2026-12-03",
    currency="CNY",
    amount="100",
    sku="",
    updated="2026-12-06 05:00:00",
):
    with db.begin() as c:
        c.execute(
            text(f"""INSERT INTO {table}
            (vendor,account_id,usage_date,currency,list_cost,effective_cost,credit_amount,
             net_cost,sku_name,updated_at)
            VALUES (:vendor,:account,:day,:currency,:amount,:amount,0,:amount,:sku,:updated)"""),
            dict(
                vendor=vendor,
                account=account,
                day=day,
                currency=currency,
                amount=amount,
                sku=sku,
                updated=updated,
            ),
        )


def publish(
    db,
    *,
    vendor="tencent",
    account="100050658403",
    day="2026-12-03",
    currency="CNY",
    amount="100",
    source_rows=1,
    version="v1",
    published="2026-12-06 05:01:00",
    rows=True,
):
    with db.begin() as c:
        params = dict(
            vendor=vendor,
            account=account,
            day=day,
            currency=currency,
            amount=amount,
            source_rows=source_rows,
            version=version,
            published=published,
        )
        c.execute(
            text("""INSERT INTO cost_resource_serving_publication VALUES
            (:vendor,:account,:day,'native',:version,:currency,:amount,:source_rows,:published)"""),
            params,
        )
        if rows:
            c.execute(
                text("""INSERT INTO cost_resource_serving_daily VALUES
                (:vendor,:account,:day,'native',:version)"""),
                params,
            )


def run(db, **kwargs):
    return run_latest_cost_checks(db, SETTINGS, now=NOW, jobs_reader=lambda: [], **kwargs)


def test_latest_tencent_missing_attribution_and_publication_alerts(engine):
    register(engine)
    # Synthetic native-currency amount; production billing values stay out of fixtures.
    fact(engine, "cost_bq_export_summary_daily", amount="123.456789123")
    # An older healthy attribution date must not be compared with the latest bill.
    fact(engine, "cost_attribution_daily", day="2026-12-01")
    (result,) = run(engine)
    assert result.latest_day == date(2026, 12, 3)
    assert result.passed is False
    assert "归因" in result.brief() and "发布" in result.brief()


def healthy(db, **kwargs):
    fact(db, "cost_bq_export_summary_daily", **kwargs)
    fact(db, "cost_attribution_daily", **kwargs)
    publish(db, **kwargs)


def test_latest_only_does_not_audit_an_older_hole(engine):
    register(engine)
    fact(engine, "cost_bq_export_summary_daily", day="2026-11-29")
    healthy(engine)
    (result,) = run(engine)
    assert result.passed is True and result.latest_day == date(2026, 12, 3)


def test_same_day_amount_difference_cannot_hide_behind_matching_max_dates(engine):
    register(engine)
    fact(engine, "cost_bq_export_summary_daily", amount="100.25")
    fact(engine, "cost_attribution_daily", amount="100")
    publish(engine)
    (result,) = run(engine)
    assert result.passed is False and "net_cost" in result.brief() and "0.25" in result.brief()


@pytest.mark.parametrize("column", ["list_cost", "effective_cost", "credit_amount", "net_cost"])
def test_each_native_money_field_is_compared_independently(engine, column):
    register(engine)
    healthy(engine)
    with engine.begin() as c:
        c.execute(text(f"UPDATE cost_bq_export_summary_daily SET {column}={column}+0.02"))
    (result,) = run(engine)
    assert result.passed is False and column in result.brief()


def test_attribution_timestamp_older_than_the_latest_bill_is_not_current(engine):
    register(engine)
    fact(engine, "cost_bq_export_summary_daily", updated="2026-12-06 06:00:00")
    fact(engine, "cost_attribution_daily", updated="2026-12-06 05:00:00")
    publish(engine, published="2026-12-06 05:01:00")
    (result,) = run(engine)
    assert result.passed is False and "归因落后" in result.brief()


def test_currency_is_not_converted_or_combined(engine):
    register(engine)
    fact(engine, "cost_bq_export_summary_daily", currency="CNY")
    fact(engine, "cost_attribution_daily", currency="USD")
    publish(engine, currency="USD")
    (result,) = run(engine)
    assert result.passed is False and "币种" in result.brief()


def test_zero_cost_is_not_the_same_as_missing_attribution(engine):
    register(engine)
    fact(engine, "cost_bq_export_summary_daily", amount="0")
    (result,) = run(engine)
    assert result.passed is False


def test_gcp_publication_uses_existing_cud_adjusted_list_basis(engine):
    register(engine, vendor="gcp", account="project")
    for table in ("cost_bq_export_summary_daily", "cost_attribution_daily"):
        fact(engine, table, vendor="gcp", account="project", currency="USD", amount="100")
        fact(
            engine,
            table,
            vendor="gcp",
            account="project",
            currency="USD",
            amount="20",
            sku="Compute Flexible Committed Use Discounts for vCPU",
        )
    publish(engine, vendor="gcp", account="project", currency="USD", amount="100", source_rows=2)
    (result,) = run(engine)
    assert result.passed is True


@pytest.mark.parametrize("changed", ["amount", "count", "timestamp", "empty_version"])
def test_invalid_or_stale_native_publication_alerts(engine, changed):
    register(engine)
    fact(engine, "cost_bq_export_summary_daily")
    fact(engine, "cost_attribution_daily")
    publish(
        engine,
        amount="99" if changed == "amount" else "100",
        source_rows=2 if changed == "count" else 1,
        published="2026-12-06 04:00:00" if changed == "timestamp" else "2026-12-06 05:01:00",
        rows=changed != "empty_version",
    )
    (result,) = run(engine)
    assert result.passed is False and "发布" in result.brief()


def test_a_healthy_sibling_account_cannot_hide_a_failed_latest_day(engine):
    register(engine)
    fact(engine, "cost_bq_export_summary_daily")
    register(engine, vendor="gcp", account="project")
    healthy(engine, vendor="gcp", account="project", currency="USD")
    by_vendor = {r.vendor: r for r in run(engine)}
    assert by_vendor["gcp"].passed is True and by_vendor["tencent"].passed is False


def test_checks_are_select_only_and_resource_probe_is_exists_not_full_sum(engine):
    register(engine)
    healthy(engine)
    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def readonly(c, cu, statement, params, context, executemany):
        assert statement.lstrip().upper().startswith("SELECT")
        statements.append(statement)

    (result,) = run(engine)
    assert result.passed is True
    resource = [s for s in statements if "FROM cost_resource_serving_daily" in s]
    assert resource and all("LIMIT 1" in s and "SUM(" not in s for s in resource)


def job(
    *,
    vendor="tencent",
    account="100050658403",
    start="2026-12-07T01:00:00Z",
    deadline=7200,
    terminal=None,
):
    return dict(
        metadata={"name": f"cost-insight-sync-{vendor}-billing-summary-1"},
        spec={
            "activeDeadlineSeconds": deadline,
            "template": {
                "spec": {
                    "containers": [
                        {
                            "command": ["cost-insight"],
                            "args": [f"sync-{vendor}-billing-summary", "--account-id", account],
                        }
                    ]
                }
            },
        },
        status={
            "active": 1,
            "startTime": start,
            "conditions": ([{"type": terminal, "status": "True"}] if terminal else []),
        },
    )


def test_a_real_matching_writer_defers_but_is_not_counted_healthy(engine):
    register(engine)
    fact(engine, "cost_bq_export_summary_daily")
    (result,) = run_latest_cost_checks(engine, SETTINGS, now=NOW, jobs_reader=lambda: [job()])
    assert result.status == "processing" and result.passed is None


@pytest.mark.parametrize(
    "writer",
    [
        job(account="other"),
        job(vendor="aws"),
        job(start="2026-12-06T01:00:00Z"),
        job(deadline=None),
        job(terminal="Failed"),
        job(terminal="FailureTarget"),
    ],
)
def test_unrelated_failed_or_unbounded_writer_does_not_hide_anomaly(engine, writer):
    register(engine)
    fact(engine, "cost_bq_export_summary_daily")
    (result,) = run_latest_cost_checks(engine, SETTINGS, now=NOW, jobs_reader=lambda: [writer])
    assert result.passed is False


def test_writer_deadline_is_evaluated_at_observation_not_checker_start(engine, monkeypatch):
    from ci_dashboard.jobs import cost_latest_integrity as latest

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.current

    Clock.current = Clock(2026, 12, 7, 1, 10, tzinfo=UTC)
    monkeypatch.setattr(latest, "datetime", Clock)
    register(engine)
    fact(engine, "cost_bq_export_summary_daily")

    def observed_jobs():
        Clock.current = Clock(2026, 12, 7, 1, 16, tzinfo=UTC)
        return [job(start="2026-12-07T01:00:00Z", deadline=900)]

    (result,) = latest.run_latest_cost_checks(engine, SETTINGS, jobs_reader=observed_jobs)
    assert result.passed is False


def test_kubernetes_unavailable_does_not_turn_a_failure_into_success(engine):
    register(engine)
    fact(engine, "cost_bq_export_summary_daily")

    def unavailable():
        raise RuntimeError("no Kubernetes access")

    (result,) = run_latest_cost_checks(engine, SETTINGS, now=NOW, jobs_reader=unavailable)
    assert result.passed is False and "无法确认" in result.brief()
    assert result.error == "no Kubernetes access"
    assert "no Kubernetes access" not in result.brief()


def test_finish_during_observation_rechecks_before_alerting(engine):
    register(engine)
    fact(engine, "cost_bq_export_summary_daily")

    def finish():
        fact(engine, "cost_attribution_daily")
        publish(engine)
        return []

    (result,) = run_latest_cost_checks(engine, SETTINGS, now=NOW, jobs_reader=finish)
    assert result.passed is True


def test_explicit_exclusion_and_first_import_grace_are_preserved(engine):
    register(engine)
    settings = CostFreshnessSettings(enabled=True, excluded_sources=("tencent/100050658403",))
    (result,) = run_latest_cost_checks(engine, settings, now=NOW)
    assert result.status == "excluded" and result.passed is None
    with engine.begin() as c:
        c.execute(text("UPDATE cost_sources SET source_available_from='2026-12-07'"))
    (result,) = run(engine)
    assert result.status == "waiting_import_lag" and result.passed is None


def test_disabled_never_touches_database():
    assert run_latest_cost_checks(object(), CostFreshnessSettings(enabled=False)) == []


def test_missing_registry_is_an_explicit_failure(engine):
    with engine.begin() as c:
        c.execute(text("DROP TABLE cost_sources"))
    (result,) = run(engine)
    assert result.vendor == "registry" and result.passed is False


def test_cross_vendor_stale_label_does_not_suppress_a_real_latest_day_failure(engine):
    register(engine, account="100")
    fact(engine, "cost_bq_export_summary_daily", account="100")
    unrelated = job(vendor="gcp", account="100")
    unrelated["metadata"]["labels"] = {"source": "tencent-100"}
    (result,) = run_latest_cost_checks(engine, SETTINGS, now=NOW, jobs_reader=lambda: [unrelated])
    assert result.passed is False and result.status == "inconsistent"


def test_one_accounts_query_error_does_not_prevent_a_healthy_sibling(engine):
    register(engine)
    fact(engine, "cost_bq_export_summary_daily", currency="")
    register(engine, vendor="gcp", account="project")
    healthy(engine, vendor="gcp", account="project", currency="USD")
    by_vendor = {r.vendor: r for r in run(engine)}
    assert by_vendor["tencent"].status == "query_error"
    assert by_vendor["tencent"].passed is False
    assert "currency" in by_vendor["tencent"].error
    assert by_vendor["gcp"].passed is True


@pytest.mark.parametrize("kube_error", [False, True])
@pytest.mark.parametrize("upstream_crash", [False, True])
def test_daily_entrypoint_alerts_tencent_independent_of_upstream_bq(
    engine, monkeypatch, caplog, kube_error, upstream_crash
):
    from unittest.mock import Mock
    from ci_dashboard.common.config import load_settings
    from ci_dashboard.jobs import check_data_freshness as freshness

    register(engine)
    fact(engine, "cost_bq_export_summary_daily", amount="123.456789123")
    monkeypatch.setattr(freshness, "build_engine", lambda settings: engine)
    # CI tables are unrelated to this cost fixture. Both cost phases run real SQL.
    monkeypatch.setattr(freshness, "run_all_checks", lambda c: freshness.Report(timestamp=NOW))
    diagnostic = "private Kubernetes diagnostic 403"

    def jobs_reader():
        if kube_error:
            raise RuntimeError(diagnostic)
        return []

    caplog.set_level("INFO", logger=freshness.__name__)
    monkeypatch.setattr(
        freshness,
        "run_latest_cost_checks",
        lambda c, s: run_latest_cost_checks(c, s, now=NOW, jobs_reader=jobs_reader),
    )
    if upstream_crash:
        monkeypatch.setattr(
            freshness, "run_cost_source_checks", Mock(side_effect=RuntimeError("BQ failure"))
        )
    sender = Mock(return_value=True)
    monkeypatch.setattr(freshness, "_send_lark_dm", sender)
    monkeypatch.setenv("FRESHNESS_DRY_RUN", "false")
    settings = load_settings(
        {
            "CI_DASHBOARD_DB_URL": "sqlite://",
            "FRESHNESS_COST_BQ_ENABLED": "true",
            "FRESHNESS_COST_BQ_PROJECT": "warehouse-f80fbbe8e8",
        }
    )
    report = freshness.run_check_data_freshness(settings)
    if not upstream_crash:
        assert report.cost_sources[0].status == "non_bigquery"
    assert len(report.failed) == (2 if upstream_crash else 1) and not report.passed_all
    sender.assert_called_once()
    message = sender.call_args.args[0]
    assert "tencent/100050658403" in message and "2026-12-03" in message
    assert "归因" in message and "发布" in message
    assert diagnostic not in message
    if kube_error:
        assert diagnostic in caplog.text
        assert report.cost_latest[0].error == diagnostic
