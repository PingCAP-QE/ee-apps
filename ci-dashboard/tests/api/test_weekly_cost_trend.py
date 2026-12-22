"""Shared QA trend facts retain the separate history and budget windows."""
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text

from ci_dashboard.api.queries import cost
from test_routes import (
    _insert_ci_overview_facts, _insert_cost_attribution, _insert_cost_budget, _insert_cost_source,
)
from test_routes import api_client as _api_client

api_client = _api_client


@pytest.mark.parametrize("today", [date(2026, 12, 21), date(2027, 1, 3), date(2026, 8, 2)])
@pytest.mark.parametrize("budget_vendor", ["aws", "gcp"])
def test_trend_reads_shared_history_and_budget_once(
    sqlite_engine, api_client, monkeypatch, today, budget_vendor,
):
    monkeypatch.setattr(cost, "_today", lambda: today)
    end = today - timedelta(days=(today.weekday() + 1) % 7 + 1)
    start = end - timedelta(days=55)
    budget_start = start - timedelta(days=14)
    other_vendor = "gcp" if budget_vendor == "aws" else "aws"
    for vendor, account in [(budget_vendor, "planned"), (other_vendor, "history-only"), ("aws", "empty")]:
        _insert_cost_source(sqlite_engine, vendor=vendor, account_id=account, purpose="QA")
    _insert_cost_budget(
        sqlite_engine, vendor=budget_vendor, account_id="planned", budget_name="product",
        period_start_date=budget_start.isoformat(), period_end_date=(today + timedelta(days=30)).isoformat(),
        budget_amount=500, label_filters={"project": "Alpha"},
    )
    days = [budget_start - timedelta(days=1), budget_start, start - timedelta(days=1), start,
            end, today, today + timedelta(days=1)]
    for vendor, account in [(budget_vendor, "planned"), (other_vendor, "history-only")]:
        for index, (day, amount) in enumerate(zip(days, [1000, 1, 2, 4, 8, 16, 1000], strict=True)):
            _insert_cost_attribution(
                sqlite_engine, usage_date=day.isoformat(), vendor=vendor, account_id=account,
                project="Alpha", repo="tidb", group_id=None, list_cost=amount, net_cost=amount,
                dimension_hash=f"{vendor}-{account}-{index}",
            )
    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        if "FROM cost_attribution_daily c" in statement:
            statements.append(statement)

    event.listen(sqlite_engine, "before_cursor_execute", capture)
    try:
        response = api_client.get("/api/v1/pages/weekly-cost/trend")
    finally:
        event.remove(sqlite_engine, "before_cursor_execute", capture)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["budget_period_cost"]["period"] == {
        "start_date": budget_start.isoformat(), "end_date": today.isoformat(),
    }
    assert body["budget_period_cost"]["points"][-1]["cumulative_list_cost"] == 31
    assert body["budget_period_cost"]["total_budget"] == 500
    assert [row["total_list_cost"] for row in body["list_cost_history"]["series"]] == [12, 12, 0]
    assert len(body["list_cost_history"]["weeks"]) == 8
    assert body["list_cost_history"]["start_date"] == start.isoformat()
    assert body["list_cost_history"]["end_date"] == end.isoformat()
    assert len(statements) == 1
    assert statements[0].count("FROM cost_bq_export_summary_daily") == 1


@pytest.mark.parametrize(("budget_start", "planned_days"), [
    (date(2026, 9, 1), {"2026-09-01", "2026-10-24", "2026-10-25", "2026-12-19", "2026-12-20", "2026-12-21"}),
    (date(2026, 11, 1), {"2026-10-25", "2026-12-19", "2026-12-20", "2026-12-21"}),
    (date(2026, 12, 20), {"2026-10-25", "2026-12-19", "2026-12-20", "2026-12-21"}),
])
def test_shared_rows_use_exact_union_for_both_billing_branches(sqlite_engine, budget_start, planned_days):
    sources = {("aws", f"dynamic-{index}") for index in range(19)} | {("gcp", "history-gcp")}
    planned = ("aws", "dynamic-0")
    days = ["2026-08-31", "2026-09-01", "2026-10-24", "2026-10-25", "2026-12-19",
            "2026-12-20", "2026-12-21", "2026-12-22"]
    for source in [planned, ("gcp", "history-gcp"), ("aws", "not-QA")]:
        for index, day in enumerate(days):
            _insert_cost_attribution(
                sqlite_engine, vendor=source[0], account_id=source[1], usage_date=day,
                project="Alpha", repo="tidb", group_id=None, net_cost=1, list_cost=1,
                sku_name="Compute Flexible Committed Use Discounts fixture" if source[0] == "gcp" else "runner",
                source_summary_row_hash="public", dimension_hash=f"{source}-{index}",
            )
            if source[0] == "gcp":
                with sqlite_engine.begin() as connection:
                    connection.execute(text("""
                        UPDATE cost_bq_export_summary_daily SET source_schema_version = 'pub_ci_qa_usd_v1'
                        WHERE vendor = 'gcp' AND account_id = 'history-gcp' AND usage_date = :day
                    """), {"day": day})
    plans = [(({planned}, {"Alpha"}, budget_start, date(2026, 12, 21)), Decimal(100))]
    with sqlite_engine.connect() as connection:
        rows = cost._weekly_cost_trend_rows(
            connection, sources, plans, date(2026, 10, 25), date(2026, 12, 19), date(2026, 12, 21),
        )
    assert {(row["account_id"], str(row["usage_date"])) for row in rows} == {
        *(("dynamic-0", day) for day in planned_days),
        ("history-gcp", "2026-10-25"), ("history-gcp", "2026-12-19"),
    }
    assert all(Decimal(str(row["list_cost"])) == 1 for row in rows)
    assert all(row["project"] == ("Alpha" if row["account_id"] == "dynamic-0" else None) for row in rows)


@pytest.mark.parametrize(("fact", "public", "expected"), [
    ({}, [{}], "13"),
    ({}, [{}, {"export_partition_date": "2026-12-12"}], "13"),
    ({}, [], "0"),
    ({}, [{"vendor": "aws"}], "0"),
    ({}, [{"account_id": "other"}], "0"),
    ({}, [{"usage_date": "2026-12-09"}], "0"),
    ({}, [{"source_row_hash": "other"}], "0"),
    ({}, [{"source_schema_version": "legacy"}], "0"),
    ({"source_summary_row_hash": None}, [{}], "0"),
    ({"sku_name": None}, [], "13"),
    ({"list_cost": None}, [{}], "0"),
    ({"list_cost": 0}, [{}], "0"),
    ({"list_cost": -13}, [{}], "-13"),
    ({"currency": "CNY", "list_cost": 1}, [{}], "0.1538461538462"),
    ({"currency": "CNY", "list_cost": -1}, [{}], "-0.1538461538462"),
    ({"currency": "CNY", "list_cost": 1, "sku_name": "ordinary"}, [], "0.1538461538462"),
])
def test_shared_rows_preserve_billing_precision_and_lineage(sqlite_engine, fact, public, expected):
    _insert_ci_overview_facts(sqlite_engine, [fact], public)
    source = ("gcp", "pingcap-testing-account")
    plans = [(({source}, {"Alpha"}, date(2026, 9, 1), date(2026, 12, 21)), Decimal(100))]
    with sqlite_engine.connect() as connection:
        rows = cost._weekly_cost_trend_rows(
            connection, {source}, plans, date(2026, 10, 25), date(2026, 12, 19), date(2026, 12, 21),
        )
    assert len(rows) == 1
    assert Decimal(str(rows[0]["list_cost"])) == Decimal(expected)


class ProjectDatabase:
    """Known DB response fixture, not a Python implementation of unicode_ci."""
    dialect = SimpleNamespace(name="mysql")

    def __init__(self):
        self.queries = []

    def execute(self, statement, params):
        self.queries.append((str(statement), params))
        known = {"Alpha": 1, "alpha": 1, "ALPHA": 1, "Cafe": 2, "Café": 2, "CAFE": 2,
                 "(no project)": 3}
        rows = [{"ord": int(key.removeprefix("project_")), "class_id": known.get(value, 100 + index)}
                for index, (key, value) in enumerate(params.items())]
        return SimpleNamespace(mappings=lambda: rows)


@pytest.mark.parametrize("include_missing", [False, True])
def test_budget_projects_share_database_identity_and_deduplicate_scopes(include_missing):
    connection = ProjectDatabase()
    source = ("aws", "planned")
    projects = {"ALPHA", "CAFE"} | ({"(no project)"} if include_missing else set())
    plans = [(({source}, projects, date(2026, 9, 1), date(2026, 12, 21)), Decimal(100)),
             (({source}, {"ALPHA"}, date(2026, 12, 1), date(2026, 12, 21)), Decimal(200))]
    rows = [dict(vendor="aws", account_id="planned", usage_date="2026-12-10", project=project, list_cost=amount)
            for project, amount in [("Alpha", 10), ("alpha", 20), ("Cafe", 30), ("Café", 40),
                                    (None, 5), (" \t", 6), ("(no project)", 7), ("not an alias", 99)]]
    rows += [{**rows[0], "usage_date": "2026-08-31", "list_cost": 1000},
             {**rows[0], "account_id": "history-only", "list_cost": 1000}]
    result = cost._weekly_cost_budget_period_cost(connection, date(2026, 12, 21), plans, rows)
    assert result["points"][-1]["cumulative_list_cost"] == (118 if include_missing else 100)
    assert result["total_budget"] == 300
    assert len(connection.queries) == 1
    sql, bindings = connection.queries[0]
    assert "DENSE_RANK() OVER" in sql and "COLLATE utf8mb4_unicode_ci" in sql
    assert "AS CHAR CHARACTER SET utf8mb4" in sql
    assert "Alpha" not in sql and "Café" not in sql
    assert {"Alpha", "alpha", "Cafe", "Café", "ALPHA", "CAFE"} <= set(bindings.values())


def test_project_identity_has_no_probe_name_limit_and_sqlite_is_native_binary(sqlite_engine):
    names = {f"project-{index}" for index in range(601)} | {"Cafe", "Café"}
    assert len(cost._weekly_cost_project_classes(ProjectDatabase(), names)) == 603
    with sqlite_engine.connect() as connection:
        classes = cost._weekly_cost_project_classes(connection, names)
        assert classes["Cafe"] != classes["Café"]
        assert cost._weekly_cost_project_classes(connection, set()) == {}


@pytest.mark.parametrize("plans", [False, True])
def test_trend_empty_costs_and_plans_do_not_create_extra_fact_reads(
    sqlite_engine, api_client, monkeypatch, plans,
):
    monkeypatch.setattr(cost, "_today", lambda: date(2026, 12, 21))
    _insert_cost_source(sqlite_engine, vendor="aws", account_id="zero", purpose="QA")
    if plans:
        _insert_cost_budget(
            sqlite_engine, vendor="aws", account_id="zero", budget_name="zero",
            period_start_date="2026-09-01", period_end_date="2026-12-31", budget_amount=100,
            label_filters={"project": "Alpha"},
        )
    reads = []

    def capture(_connection, _cursor, statement, _params, _context, _many):
        if "FROM cost_attribution_daily c" in statement:
            reads.append(statement)

    event.listen(sqlite_engine, "before_cursor_execute", capture)
    try:
        response = api_client.get("/api/v1/pages/weekly-cost/trend")
    finally:
        event.remove(sqlite_engine, "before_cursor_execute", capture)
    assert response.status_code == 200
    body = response.json()
    assert len(reads) == 1
    assert body["list_cost_history"]["series"][0]["total_list_cost"] == 0
    if plans:
        assert body["budget_period_cost"]["points"][-1]["cumulative_list_cost"] == 0
    else:
        assert "budget_period_cost" not in body
