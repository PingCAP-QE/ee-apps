from __future__ import annotations

import json
from concurrent.futures import Future
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from ci_dashboard.api.dependencies import get_engine
from ci_dashboard.api.main import app, create_app
from ci_dashboard.api.queries import cost as cost_queries
from ci_dashboard.api.queries import flaky as flaky_queries
from ci_dashboard.api.queries import pages as page_queries
from ci_dashboard.api.queries.base import CommonFilters
from ci_dashboard.api.routes import common as common_routes
from ci_dashboard.jobs.build_url_matcher import normalize_build_url


def test_weekly_cost_share_items_limit_legends_to_eight_non_zero_displayed_shares() -> None:
    values = {
        f"owner:{index}": {"key": f"owner:{index}", "name": f"owner-{index}", "value": Decimal(100 - index)}
        for index in range(9)
    }
    values["owner:tiny"] = {"key": "owner:tiny", "name": "tiny", "value": Decimal("0.001")}

    items, _ = cost_queries._weekly_cost_share_items(values)

    assert len(items) == 8
    assert all(item["share_pct"] >= 0.05 for item in items)


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/pages/cost-trend",
        "/api/v1/pages/cost-share",
        "/api/v1/pages/cost-repo-group-stack",
        "/api/v1/pages/cost-engineering-group-share",
        "/api/v1/pages/cost-unmatched-resources",
    ],
)
@pytest.mark.parametrize("basis", ["residual_allocated", "eq_allocated"])
def test_cost_routes_reject_non_native_allocation_basis(
    path: str, basis: str, api_client: TestClient
) -> None:
    response = api_client.get(path, params={"allocation_basis": basis})

    assert response.status_code == 422


def test_cost_resource_cursor_rejects_bad_request(api_client: TestClient) -> None:
    response = api_client.get("/api/v1/pages/cost-unmatched-resources", params={"cursor": "W10"})

    assert response.status_code == 400
    assert response.json()["detail"] == "invalid resource cursor"


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/pages/cost",
        "/api/v1/pages/cost-filter-values",
        "/api/v1/pages/cost-trend",
        "/api/v1/pages/cost-share",
        "/api/v1/pages/cost-budget-pace",
        "/api/v1/pages/cost-weekly-account-summaries",
        "/api/v1/pages/cost-repo-group-stack",
        "/api/v1/pages/cost-engineering-group-share",
        "/api/v1/pages/cost-unmatched-resources",
    ],
)
def test_cost_route_date_policy_rejects_invalid_ranges_before_db_reads(
    path: str,
    sqlite_engine,
    api_client: TestClient,
) -> None:
    reads: list[str] = []

    def record_read(_conn, _cursor, statement, _parameters, _context, _executemany):
        reads.append(statement)

    event.listen(sqlite_engine, "before_cursor_execute", record_read)
    try:
        invalid_requests = [
            {"granularity": "day"},
            {"granularity": "day", "start_date": "2026-07-01", "end_date": "2026-07-15"},
            {"granularity": "week", "start_date": "2026-07-01", "end_date": "2026-09-01"},
            {"granularity": "week", "start_date": "2026-01-31", "end_date": "2026-03-31"},
            {"granularity": "week", "start_date": "2023-12-31", "end_date": "2024-02-29"},
            {"granularity": "week", "start_date": "2026-07-02"},
            {"granularity": "week", "start_date": "not-a-date", "end_date": "2026-07-02"},
            {"granularity": "month", "start_date": "2026-07-01"},
            {"granularity": "month", "end_date": "2026-07-01"},
            {"granularity": "month", "start_date": "2026-07-02", "end_date": "2026-07-01"},
            {"granularity": "month", "start_date": "2025-07-01", "end_date": "2026-07-01"},
            {"granularity": "month", "start_date": "2024-02-29", "end_date": "2025-02-28"},
            {"granularity": "month", "start_date": "2000-01-01", "end_date": "2026-07-01"},
            {"granularity": "month", "start_date": "not-a-date", "end_date": "2026-07-01"},
            {"granularity": "month", "start_date": "0001-01-01", "end_date": "9999-12-31"},
        ]
        for params in invalid_requests:
            response = api_client.get(path, params=params)
            assert response.status_code == 422, (path, params, response.text)
    finally:
        event.remove(sqlite_engine, "before_cursor_execute", record_read)

    assert reads == []


def test_cost_route_date_policy_allows_daily_weekly_and_default_ranges(
    api_client: TestClient,
) -> None:
    for params in [
        {"granularity": "day", "start_date": "2026-07-01", "end_date": "2026-07-14"},
        {"granularity": "week", "start_date": "2026-07-01", "end_date": "2026-08-31"},
        {"granularity": "week", "start_date": "2026-12-01", "end_date": "2027-01-31"},
        {"granularity": "week", "start_date": "2026-01-31", "end_date": "2026-03-30"},
        {"granularity": "week", "start_date": "2023-12-31", "end_date": "2024-02-28"},
        {"granularity": "month", "start_date": "2025-07-01", "end_date": "2026-06-30"},
        {"granularity": "month", "start_date": "2024-02-29", "end_date": "2025-02-27"},
        {"granularity": "month", "start_date": "2025-02-28", "end_date": "2026-02-27"},
        {"granularity": "month"},
    ]:
        response = api_client.get("/api/v1/pages/cost-trend", params=params)
        assert response.status_code == 200

    default_response = api_client.get("/api/v1/pages/cost-trend")
    assert default_response.status_code == 200
    assert default_response.json()["meta"]["granularity"] == "week"
    assert default_response.json()["meta"]["start_date"] is not None
    assert default_response.json()["meta"]["end_date"] is not None

    monthly_response = api_client.get("/api/v1/pages/cost-trend", params={"granularity": "month"})
    assert monthly_response.status_code == 200
    assert monthly_response.json()["meta"]["start_date"] is not None
    assert monthly_response.json()["meta"]["end_date"] is not None


@pytest.mark.parametrize(
    ("today", "expected_start", "expected_end"),
    [
        (date(2026, 10, 29), date(2025, 10, 1), date(2026, 9, 30)),
        (date(2026, 1, 1), date(2025, 1, 1), date(2025, 12, 31)),
        (date(2024, 3, 1), date(2023, 3, 1), date(2024, 2, 29)),
    ],
)
def test_cost_month_default_is_twelve_complete_months(
    today: date,
    expected_start: date,
    expected_end: date,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FixedDate(date):
        @classmethod
        def today(cls):
            return today

    monkeypatch.setattr(common_routes, "date", FixedDate)
    assert common_routes.normalize_cost_date_range(None, None, "month") == (
        expected_start, expected_end, "month",
    )


@pytest.mark.parametrize("granularity", ["week", "month"])
def test_cost_date_window_near_max_year_does_not_overflow(granularity: str) -> None:
    start = date(9999, 12, 1)
    end = date.max

    assert common_routes.normalize_cost_date_range(start, end, granularity) == (
        start, end, granularity,
    )


def test_get_engine_dependency_caches_underlying_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    from ci_dashboard.api import dependencies as dependencies_module

    sentinel = object()
    calls = {"count": 0}

    dependencies_module._cached_engine.cache_clear()

    def fake_build_engine(*, retry_connect_timeout):
        assert retry_connect_timeout is True
        calls["count"] += 1
        return sentinel

    monkeypatch.setattr("ci_dashboard.api.dependencies.build_engine", fake_build_engine)

    assert get_engine() is sentinel
    assert get_engine() is sentinel
    assert calls["count"] == 1

    dependencies_module._cached_engine.cache_clear()


def test_cost_null_safe_eq_uses_dialect_specific_operator() -> None:
    sqlite_connection = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
    mysql_connection = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))

    assert cost_queries._null_safe_eq(sqlite_connection, "m.org", "r.org") == "m.org IS r.org"
    assert cost_queries._null_safe_eq(mysql_connection, "m.org", "r.org") == "m.org <=> r.org"




def test_cost_unmatched_source_date_index_hints_only_apply_to_scoped_windows() -> None:
    mysql_connection = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))
    sqlite_connection = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
    scoped = CommonFilters(
        start_date=date(2026, 6, 1),
        end_date=date(2026, 7, 19),
        cost_vendor="aws",
        cost_account_id="946646677266",
    )
    multi_sources = CommonFilters(
        start_date=date(2026, 6, 1),
        end_date=date(2026, 7, 19),
        cost_sources=(
            ("gcp", "pingcap-testing-account"),
            ("aws", "946646677266"),
        ),
    )
    all_sources = CommonFilters(start_date=date(2026, 6, 1), end_date=date(2026, 7, 19))
    unbounded_source = CommonFilters(
        cost_vendor="aws",
        cost_account_id="946646677266",
    )

    assert cost_queries._cost_attribution_index_hint(mysql_connection, scoped) == (
        "/*+ USE_INDEX(c, idx_cost_attribution_source_date_employee) */"
    )
    assert cost_queries._cost_unmatched_resource_index_hint(mysql_connection, scoped) == (
        "/*+ USE_INDEX(r, idx_cost_unmatched_source_date_namespace) */"
    )
    assert cost_queries._cost_attribution_index_hint(mysql_connection, multi_sources) == (
        "/*+ USE_INDEX(c, idx_cost_attribution_source_date_employee) */"
    )
    assert cost_queries._cost_attribution_index_hint(mysql_connection, all_sources) == ""
    assert cost_queries._cost_attribution_index_hint(mysql_connection, unbounded_source) == ""
    assert cost_queries._cost_attribution_index_hint(sqlite_connection, scoped) == ""


def test_flaky_tencent_build_key_expression_preserves_current_and_legacy_hosts() -> None:
    sqlite_connection = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
    mysql_connection = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))

    assert flaky_queries._normalize_case_build_key_expr(sqlite_connection, "pcr.build_url") == (
        "normalize_build_url(pcr.build_url)"
    )
    mysql_key_expression = flaky_queries._normalize_case_build_key_expr(
        mysql_connection, "pcr.build_url"
    )
    assert "LIKE 'https://do.pingcap.net/%' THEN 'https://do.pingcap.net'" in mysql_key_expression
    assert flaky_queries._legacy_tencent_build_key_expr("pcr.build_key") == (
        "REPLACE(pcr.build_key, 'https://do.pingcap.net/', 'https://prow.tidb.net/')"
    )


def test_cost_aggregate_sources_read_from_tiflash() -> None:
    mysql_connection = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))
    sqlite_connection = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
    filters = CommonFilters(
        start_date=date(2026, 7, 1),
        end_date=date(2026, 8, 15),
        cost_vendor="gcp",
        cost_account_id="pingcap-testing-account",
    )

    assert cost_queries._cost_aggregate_read_hint(mysql_connection, filters) == (
        "/*+ READ_FROM_STORAGE(TIFLASH[c]) */"
    )
    assert cost_queries._cost_aggregate_read_hint(
        mysql_connection,
        CommonFilters(
            start_date=date(2026, 7, 1),
            end_date=date(2026, 8, 15),
            cost_vendor="aws",
            cost_account_id="946646677266",
        ),
    ) == "/*+ READ_FROM_STORAGE(TIFLASH[c]) */"
    assert cost_queries._cost_aggregate_read_hint(
        mysql_connection,
        CommonFilters(
            start_date=date(2026, 7, 1),
            end_date=date(2026, 8, 15),
            cost_sources=(
                ("gcp", "pingcap-testing-account"),
                ("aws", "946646677266"),
            ),
        ),
    ) == "/*+ READ_FROM_STORAGE(TIFLASH[c]) */"
    assert cost_queries._cost_aggregate_read_hint(
        mysql_connection,
        CommonFilters(
            start_date=date(2026, 7, 1),
            end_date=date(2026, 8, 15),
            cost_vendor="gcp",
            cost_account_id="some-other-account",
        ),
    ) == "/*+ USE_INDEX(c, idx_cost_attribution_source_date_employee) */"
    assert cost_queries._cost_aggregate_read_hint(sqlite_connection, filters) == ""



def test_parse_cost_sources_accepts_lists_and_rejects_malformed_values() -> None:
    assert common_routes.parse_cost_sources("gcp:qa, aws:ci, gcp:qa") == (
        ("gcp", "qa"),
        ("aws", "ci"),
    )
    assert common_routes.parse_cost_sources(" all ") == ()
    for value in ("gcp", "gcp:qa,all", "gcp:qa,,aws:ci"):
        with pytest.raises(HTTPException) as error:
            common_routes.parse_cost_sources(value)
        assert error.value.status_code == 400


def test_case_build_scope_uses_cross_repo_time_index() -> None:
    connection = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))
    scope = flaky_queries._case_build_scope_ctes(
        connection,
        CommonFilters(
            repo="pingcap/tidb",
            branch="master",
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 31),
        ),
    )
    assert "FORCE INDEX(idx_ci_l1_builds_start_time_id)" in scope
    assert "idx_ci_l1_builds_repo_time" not in scope
    assert "b.repo_full_name = :repo" not in scope
    assert "= :branch" not in scope


def test_cost_team_filter_uses_a_preaggregated_join() -> None:
    connection = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
    filters = CommonFilters(team_include=("TiDB",), team_exclude=("TiKV",))

    where_clause, params = cost_queries._build_cost_where(filters, table_alias="c")
    from_clause, join_params = cost_queries._cost_filter_from_clause(
        connection, filters, "cost_attribution_daily c"
    )

    assert "SELECT filter_team.name" not in where_clause
    assert "cost_filter_team.name" in where_clause
    assert "LEFT JOIN (" in from_clause
    assert "cost_filter_group.id = c.group_id" in from_clause
    assert {**params, **join_params}["cost_filter_team_root_group_name"] == "Engineering Group"


def _insert_build(
    sqlite_engine,
    *,
    source_prow_row_id: int,
    source_prow_job_id: str,
    repo_full_name: str,
    target_branch: str | None,
    base_ref: str | None,
    job_name: str,
    state: str,
    cloud_phase: str,
    is_flaky: int,
    is_retry_loop: int,
    failure_category: str | None,
    start_time: str,
    queue_wait_seconds: int = 0,
    run_seconds: int = 0,
    total_seconds: int = 0,
    pr_number: int | None = 100,
    normalized_build_url: str | None = None,
    build_id: str = "1",
    author: str = "alice",
    error_l1_category: str | None = None,
    error_l2_subcategory: str | None = None,
    build_system: str = "UNKNOWN",
) -> None:
    org, repo = repo_full_name.split("/", 1)
    build_url = normalize_build_url(normalized_build_url or f"/jenkins/job/{source_prow_job_id}")
    assert build_url is not None
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO ci_l1_builds (
                  source_prow_row_id, source_prow_job_id, namespace, job_name, job_type, state,
                  optional, report, org, repo, repo_full_name, base_ref, pr_number, is_pr_build,
                  context, url, normalized_build_url, author, retest, event_guid, build_id,
                  pod_name, pending_time, start_time, completion_time, queue_wait_seconds,
                  run_seconds, total_seconds, head_sha, target_branch, cloud_phase, is_flaky,
                  is_retry_loop, has_flaky_case_match, failure_category, failure_subcategory,
                  error_l1_category, error_l2_subcategory, build_system
                ) VALUES (
                  :source_prow_row_id, :source_prow_job_id, 'prow', :job_name, 'presubmit', :state,
                  0, 1, :org, :repo, :repo_full_name, :base_ref, :pr_number, 1,
                  'unit-test', :url,
                  :normalized_build_url, :author, 0, 'guid', :build_id, NULL, NULL, :start_time,
                  :start_time, :queue_wait_seconds, :run_seconds, :total_seconds, 'sha', :target_branch, :cloud_phase, :is_flaky,
                  :is_retry_loop, 0, :failure_category, NULL, :error_l1_category, :error_l2_subcategory, :build_system
                )
                """
            ),
            {
                "source_prow_row_id": source_prow_row_id,
                "source_prow_job_id": source_prow_job_id,
                "job_name": job_name,
                "state": state,
                "org": org,
                "repo": repo,
                "repo_full_name": repo_full_name,
                "base_ref": base_ref,
                "pr_number": pr_number,
                "url": f"{build_url}display/redirect",
                "normalized_build_url": build_url,
                "build_id": build_id,
                "author": author,
                "start_time": start_time,
                "queue_wait_seconds": queue_wait_seconds,
                "run_seconds": run_seconds,
                "total_seconds": total_seconds,
                "target_branch": target_branch,
                "cloud_phase": cloud_phase,
                "is_flaky": is_flaky,
                "is_retry_loop": is_retry_loop,
                "failure_category": failure_category,
                "error_l1_category": error_l1_category,
                "error_l2_subcategory": error_l2_subcategory,
                "build_system": build_system,
            },
        )


def _insert_success_run_series(
    sqlite_engine,
    *,
    start_source_prow_row_id: int,
    source_prefix: str,
    repo_full_name: str,
    target_branch: str,
    job_name: str,
    cloud_phase: str,
    normalized_job_path: str,
    start_times: list[str],
    run_seconds_list: list[int],
) -> None:
    for index, (start_time, run_seconds) in enumerate(zip(start_times, run_seconds_list), start=0):
        _insert_build(
            sqlite_engine,
            source_prow_row_id=start_source_prow_row_id + index,
            source_prow_job_id=f"{source_prefix}-{index + 1}",
            repo_full_name=repo_full_name,
            target_branch=target_branch,
            base_ref=target_branch,
            job_name=job_name,
            state="success",
            cloud_phase=cloud_phase,
            is_flaky=0,
            is_retry_loop=0,
            failure_category=None,
            start_time=start_time,
            queue_wait_seconds=max(run_seconds // 10, 1),
            run_seconds=run_seconds,
            total_seconds=run_seconds + max(run_seconds // 10, 1),
            pr_number=300 + start_source_prow_row_id + index,
            normalized_build_url=f"{normalized_job_path.rstrip('/')}/{start_source_prow_row_id + index}/",
            build_id=f"prow-{start_source_prow_row_id + index}",
            build_system="JENKINS",
        )


def _insert_pr_event(
    sqlite_engine,
    *,
    repo: str,
    pr_number: int,
    target_branch: str,
    event_key: str,
    event_time: str,
    event_type: str = "pr_snapshot",
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO ci_l1_pr_events (
                  repo, pr_number, event_key, event_time, event_type, actor_login, comment_id,
                  comment_body, retest_event, commit_sha, target_branch, head_ref, head_sha,
                  created_at, updated_at
                ) VALUES (
                  :repo, :pr_number, :event_key, :event_time, :event_type, NULL, NULL,
                  NULL, 0, NULL, :target_branch, 'feature-x', 'sha', :event_time, :event_time
                )
                """
            ),
            {
                "repo": repo,
                "pr_number": pr_number,
                "event_key": event_key,
                "event_time": event_time,
                "event_type": event_type,
                "target_branch": target_branch,
            },
        )


def _insert_problem_case_run(
    sqlite_engine,
    *,
    repo: str,
    branch: str,
    case_name: str,
    build_url: str,
    flaky: int,
    report_time: str,
    normalized_build_key: str | None = None,
    cloud_phase: str | None = None,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO problem_case_runs (
                  repo, branch, suite_name, case_name, flaky, timecost_ms, report_time, build_url,
                  normalized_build_key, cloud_phase, reason
                ) VALUES (
                  :repo, :branch, 'unit', :case_name, :flaky, 10, :report_time, :build_url,
                  :normalized_build_key, :cloud_phase, 'flake'
                )
                """
            ),
            {
                "repo": repo,
                "branch": branch,
                "case_name": case_name,
                "build_url": build_url,
                "normalized_build_key": normalized_build_key,
                "cloud_phase": cloud_phase,
                "flaky": flaky,
                "report_time": report_time,
            },
        )


def _insert_flaky_issue(
    sqlite_engine,
    *,
    repo: str,
    issue_number: int,
    case_name: str,
    issue_branch: str,
    issue_status: str,
    issue_created_at: str,
    issue_closed_at: str | None = None,
    last_reopened_at: str | None = None,
    reopen_count: int = 0,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO ci_l1_flaky_issues (
                  repo, issue_number, issue_url, issue_title, case_name, issue_status, issue_branch,
                  branch_source, issue_created_at, issue_updated_at, issue_closed_at, last_reopened_at,
                  reopen_count, source_ticket_id, source_ticket_updated_at
                ) VALUES (
                  :repo, :issue_number, :issue_url, :issue_title, :case_name, :issue_status, :issue_branch,
                  'issue_html', :issue_created_at, :issue_updated_at, :issue_closed_at, :last_reopened_at,
                  :reopen_count, :source_ticket_id, :source_ticket_updated_at
                )
                """
            ),
            {
                "repo": repo,
                "issue_number": issue_number,
                "issue_url": f"https://github.com/{repo}/issues/{issue_number}",
                "issue_title": f"Flaky test: {case_name} in nightly",
                "case_name": case_name,
                "issue_status": issue_status,
                "issue_branch": issue_branch,
                "issue_created_at": issue_created_at,
                "issue_updated_at": issue_created_at,
                "issue_closed_at": issue_closed_at,
                "last_reopened_at": last_reopened_at,
                "reopen_count": reopen_count,
                "source_ticket_id": issue_number,
                "source_ticket_updated_at": issue_created_at,
            },
        )


def _insert_flaky_issue_pr_link(
    sqlite_engine,
    *,
    issue_repo: str,
    issue_number: int,
    pr_repo: str,
    pr_number: int,
    linked_at: str,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO ci_l1_flaky_issue_pr_links (
                  issue_repo, issue_number, pr_repo, pr_number, pr_url, pr_title,
                  link_type, source_event_type, source_event_id, linked_at, source_ticket_updated_at
                ) VALUES (
                  :issue_repo, :issue_number, :pr_repo, :pr_number, :pr_url, :pr_title,
                  'linked_pull_request', 'cross-referenced', NULL, :linked_at, :linked_at
                )
                """
            ),
            {
                "issue_repo": issue_repo,
                "issue_number": issue_number,
                "pr_repo": pr_repo,
                "pr_number": pr_number,
                "pr_url": f"https://github.com/{pr_repo}/pull/{pr_number}",
                "pr_title": f"Fix flaky issue #{issue_number}",
                "linked_at": linked_at,
            },
        )


def _insert_pull_ticket(
    sqlite_engine,
    *,
    repo: str,
    number: int,
    state: str,
    created_at: str,
    closed_at: str | None = None,
    merged: int = 0,
    merged_at: str | None = None,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO ci_l1_flaky_linked_prs (
                  pr_repo, pr_number, pr_url, pr_title, pr_state, pr_created_at,
                  pr_closed_at, pr_merged_at
                ) VALUES (
                  :repo, :number, :pr_url, :title, :state, :created_at,
                  :closed_at, :merged_at
                )
                """
            ),
            {
                "repo": repo,
                "number": number,
                "pr_url": f"https://github.com/{repo}/pull/{number}",
                "title": f"PR {number}",
                "state": state,
                "created_at": created_at,
                "closed_at": closed_at,
                "merged_at": merged_at if merged else None,
            },
        )


def _insert_job_state(
    sqlite_engine,
    *,
    job_name: str,
    last_status: str,
    last_succeeded_at: str | None,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO ci_job_state (
                  job_name, watermark_json, last_started_at, last_succeeded_at, last_status, last_error, updated_at
                ) VALUES (
                  :job_name, '{}', :last_succeeded_at, :last_succeeded_at, :last_status, NULL, CURRENT_TIMESTAMP
                )
                """
            ),
            {
                "job_name": job_name,
                "last_status": last_status,
                "last_succeeded_at": last_succeeded_at,
            },
        )


def _insert_roster_group(
    sqlite_engine,
    *,
    group_id: int,
    lark_group_id: str,
    name: str,
    path: str,
    parent_id: int | None = None,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO roster_groups (
                  id, lark_group_id, parent_id, name, path, is_active
                ) VALUES (
                  :id, :lark_group_id, :parent_id, :name, :path, 1
                )
                """
            ),
            {
                "id": group_id,
                "lark_group_id": lark_group_id,
                "parent_id": parent_id,
                "name": name,
                "path": path,
            },
        )


def _insert_roster_employee(
    sqlite_engine,
    *,
    employee_id: int,
    name: str,
    email: str | None = None,
    github_id: str | None = None,
    group_id: int | None = None,
    manager_id: int | None = None,
    is_active: int = 1,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO roster_employees (
                  id, lark_id, name, en_name, employee_no, email, github_id,
                  manager_id, group_id, is_active
                ) VALUES (
                  :id, :lark_id, :name, :name, :employee_no, :email, :github_id,
                  :manager_id, :group_id, :is_active
                )
                """
            ),
            {
                "id": employee_id,
                "lark_id": f"employee-{employee_id}",
                "name": name,
                "employee_no": f"E{employee_id}",
                "email": email,
                "github_id": github_id,
                "manager_id": manager_id,
                "group_id": group_id,
                "is_active": is_active,
            },
        )


def _insert_cost_source(
    sqlite_engine,
    *,
    vendor: str,
    account_id: str,
    display_name: str | None = None,
    billing_account_id: str | None = None,
    purpose: str | None = None,
    is_active: int = 1,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO cost_sources (
                  vendor, account_id, billing_account_id, display_name, purpose, is_active
                ) VALUES (
                  :vendor, :account_id, :billing_account_id, :display_name, :purpose, :is_active
                )
                """
            ),
            {
                "vendor": vendor,
                "account_id": account_id,
                "billing_account_id": billing_account_id,
                "display_name": display_name,
                "purpose": purpose,
                "is_active": is_active,
            },
        )


def _insert_cost_budget(
    sqlite_engine,
    *,
    vendor: str,
    account_id: str,
    period_start_date: str,
    period_end_date: str,
    budget_amount: float,
    budget_name: str | None = None,
    label_filters: dict | list | str | None = None,
    group_id: int | None = None,
    manager_id: int | None = None,
    repo: str | None = None,
    filter_hash: str | None = None,
    source_type: str = "manual",
    source_ref: str | None = None,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO cost_budgets (
                  vendor, accounts, projects, platform, period_start_date, period_end_date, budget_name,
                  label_filters, filter_hash, group_id, manager_id, repo, budget_amount,
                  source_type, source_ref
                ) VALUES (
                  :vendor, :accounts, :projects, 'QA', :period_start_date, :period_end_date, :budget_name,
                  :label_filters, :filter_hash, :group_id, :manager_id, :repo, :budget_amount,
                  :source_type, :source_ref
                )
                """
            ),
            {
                "vendor": vendor,
                "account_id": account_id,
                "period_start_date": period_start_date,
                "period_end_date": period_end_date,
                "budget_name": budget_name,
                "label_filters": (
                    json.dumps(label_filters, sort_keys=True)
                    if isinstance(label_filters, (dict, list))
                    else label_filters
                ),
                "accounts": json.dumps([account_id]),
                "projects": None,
                "filter_hash": filter_hash
                or f"{vendor}:{account_id}:{period_start_date}:{period_end_date}:{budget_name or 'scope'}",
                "group_id": group_id,
                "manager_id": manager_id,
                "repo": repo,
                "budget_amount": budget_amount,
                "source_type": source_type,
                "source_ref": source_ref,
            },
        )


def _insert_cost_attribution(
    sqlite_engine,
    *,
    usage_date: str,
    repo: str,
    group_id: int,
    net_cost: float,
    vendor: str = "gcp",
    account_id: str = "pingcap-testing-account",
    effective_cost: float | None = None,
    list_cost: float | None = None,
    dimension_hash: str | None = None,
    resource_name: str | None = None,
    author: str | None = "alice",
    owner: str | None = "alice",
    service: str | None = None,
    project: str | None = None,
    service_exec_id: str | None = None,
    region: str | None = None,
    attribution_key: str | None = "employee:1",
    attribution_source: str = "author_github",
    attribution_status: str = "matched",
    allocate_method: str | None = None,
    employee_id: int | None = 1,
    usage_seconds: float = 3600,
    service_name: str = "Compute Engine",
    sku_name: str = "runner",
    usage_type: str | None = None,
    cost_driver_key: str | None = None,
    target_branch: str | None = None,
    vendor_tags_json: str | None = None,
    source_allocation_scope: str = "direct",
    namespace: str | None = None,
    source_summary_row_hash: str | None = None,
    source_export_partition_date: str | None = None,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO cost_attribution_daily (
                  usage_date, vendor, account_id, service_name, sku_name, org, repo,
                  usage_type, cost_driver_key, region, target_branch, resource_name, author,
                  vendor_tags_json, source_allocation_scope, namespace,
                  owner, service, project, service_exec_id,
                  attribution_key, attribution_source, attribution_status, allocate_method,
                  employee_id, group_id, manager_id, usage_seconds,
                  list_cost, effective_cost, credit_amount, net_cost, source_rows, dimension_hash,
                  source_summary_row_hash
                ) VALUES (
                  :usage_date, :vendor, :account_id, :service_name, :sku_name,
                  'pingcap', :repo, :usage_type, :cost_driver_key, :region, :target_branch,
                  :resource_name, :author, :vendor_tags_json, :source_allocation_scope,
                  :namespace,
                  :owner, :service, :project, :service_exec_id, :attribution_key, :attribution_source,
                  :attribution_status, :allocate_method, :employee_id, :group_id, NULL,
                  :usage_seconds, :list_cost, :effective_cost,
                  0, :net_cost, 1, :dimension_hash, :source_summary_row_hash
                )
                """
            ),
            {
                "usage_date": usage_date,
                "vendor": vendor,
                "account_id": account_id,
                "repo": repo,
                "region": region,
                "target_branch": target_branch,
                "vendor_tags_json": vendor_tags_json,
                "source_allocation_scope": source_allocation_scope,
                "namespace": namespace,
                "group_id": group_id,
                "resource_name": resource_name,
                "author": author,
                "owner": owner,
                "service": service,
                "project": project,
                "service_exec_id": service_exec_id,
                "attribution_key": attribution_key,
                "attribution_source": attribution_source,
                "attribution_status": attribution_status,
                "allocate_method": allocate_method,
                "employee_id": employee_id,
                "usage_seconds": usage_seconds,
                "service_name": service_name,
                "sku_name": sku_name,
                "usage_type": usage_type,
                "cost_driver_key": cost_driver_key,
                "list_cost": list_cost if list_cost is not None else net_cost,
                "effective_cost": effective_cost if effective_cost is not None else net_cost,
                "net_cost": net_cost,
                "dimension_hash": dimension_hash or f"{usage_date}-{repo}-{group_id}-{net_cost}",
                "source_summary_row_hash": source_summary_row_hash,
            },
        )
        if source_summary_row_hash:
            connection.execute(
                text(
                    """
                    INSERT INTO cost_bq_export_summary_daily (
                      vendor, account_id, export_partition_date, usage_date, source_row_hash
                    ) VALUES (
                      :vendor, :account_id, :export_partition_date, :usage_date,
                      :source_summary_row_hash
                    )
                    """
                ),
                {
                    "vendor": vendor,
                    "account_id": account_id,
                    "export_partition_date": source_export_partition_date or usage_date,
                    "usage_date": usage_date,
                    "source_summary_row_hash": source_summary_row_hash,
                },
            )


def _insert_cost_unmatched_resource(
    sqlite_engine,
    *,
    usage_date: str,
    repo: str,
    resource_name: str,
    namespace: str | None,
    list_cost: float,
    vendor: str = "gcp",
    account_id: str = "pingcap-testing-account",
    billing_account_id: str = "billing-account-1",
    effective_cost: float | None = None,
    net_cost: float | None = None,
    author: str | None = "alice",
    usage_seconds: float = 3600,
    service_name: str = "Compute Engine",
    sku_name: str = "runner",
    source_row_hash: str | None = None,
    export_partition_date: str | None = None,
    target_branch: str | None = None,
    vendor_tags_json: dict | list | str | None = None,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO cost_unmatched_resource_daily (
                  vendor, account_id, billing_account_id, export_partition_date, usage_date,
                  service_name, sku_name, namespace, author, org, repo, target_branch,
                  vendor_tags_json, resource_name,
                  usage_seconds, list_cost, effective_cost, credit_amount, net_cost,
                  source_export_time, source_row_hash
                ) VALUES (
                  :vendor, :account_id, :billing_account_id, :export_partition_date, :usage_date,
                  :service_name, :sku_name, :namespace, :author, 'pingcap', :repo, :target_branch,
                  :vendor_tags_json, :resource_name,
                  :usage_seconds, :list_cost, :effective_cost, 0, :net_cost,
                  '2026-05-19 00:00:00', :source_row_hash
                )
                """
            ),
            {
                "usage_date": usage_date,
                "export_partition_date": export_partition_date or usage_date,
                "vendor": vendor,
                "account_id": account_id,
                "billing_account_id": billing_account_id,
                "service_name": service_name,
                "sku_name": sku_name,
                "namespace": namespace,
                "author": author,
                "repo": repo,
                "target_branch": target_branch,
                "vendor_tags_json": (
                    json.dumps(vendor_tags_json, sort_keys=True)
                    if isinstance(vendor_tags_json, (dict, list))
                    else vendor_tags_json
                ),
                "resource_name": resource_name,
                "usage_seconds": usage_seconds,
                "list_cost": list_cost,
                "effective_cost": effective_cost if effective_cost is not None else list_cost,
                "net_cost": net_cost if net_cost is not None else list_cost,
                "source_row_hash": source_row_hash
                or f"{usage_date}-{resource_name}-{namespace}-{list_cost}",
            },
        )


@pytest.fixture()
def api_client(sqlite_engine, monkeypatch):
    _insert_build(
        sqlite_engine,
        source_prow_row_id=1,
        source_prow_job_id="job-1",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="job-a",
        state="failure",
        cloud_phase="GCP",
        is_flaky=1,
        is_retry_loop=0,
        failure_category="FLAKY_TEST",
        start_time="2026-04-10 10:00:00",
        queue_wait_seconds=30,
        run_seconds=300,
        total_seconds=330,
        pr_number=100,
        error_l1_category="INFRA",
        error_l2_subcategory="DISK_FULL",
    )
    _insert_build(
        sqlite_engine,
        source_prow_row_id=2,
        source_prow_job_id="job-2",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="job-a",
        state="failure",
        cloud_phase="TENCENT",
        is_flaky=0,
        is_retry_loop=1,
        failure_category="FLAKY_TEST",
        start_time="2026-04-10 10:05:00",
        queue_wait_seconds=45,
        run_seconds=180,
        total_seconds=225,
        pr_number=100,
        error_l1_category="BUILD",
        error_l2_subcategory="COMPILE",
    )
    _insert_build(
        sqlite_engine,
        source_prow_row_id=3,
        source_prow_job_id="job-3",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="job-b",
        state="success",
        cloud_phase="GCP",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-04-10 10:10:00",
        queue_wait_seconds=120,
        run_seconds=600,
        total_seconds=720,
        pr_number=101,
    )
    _insert_build(
        sqlite_engine,
        source_prow_row_id=4,
        source_prow_job_id="job-4",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="job-b",
        state="failure",
        cloud_phase="GCP",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-04-11 10:00:00",
        queue_wait_seconds=15,
        run_seconds=90,
        total_seconds=105,
        pr_number=102,
        error_l1_category="INFRA",
        error_l2_subcategory="JENKINS",
    )
    _insert_build(
        sqlite_engine,
        source_prow_row_id=5,
        source_prow_job_id="job-5",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="job-c",
        state="timeout",
        cloud_phase="GCP",
        is_flaky=1,
        is_retry_loop=0,
        failure_category="FLAKY_TEST",
        start_time="2026-04-11 10:10:00",
        queue_wait_seconds=20,
        run_seconds=150,
        total_seconds=170,
        pr_number=102,
        error_l1_category="BUILD",
        error_l2_subcategory="COMPILE",
    )
    _insert_build(
        sqlite_engine,
        source_prow_row_id=6,
        source_prow_job_id="job-6",
        repo_full_name="pingcap/tiflash",
        target_branch="release-8.5",
        base_ref="release-8.5",
        job_name="job-d",
        state="failure",
        cloud_phase="TENCENT",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-04-11 11:00:00",
        queue_wait_seconds=25,
        run_seconds=200,
        total_seconds=225,
        pr_number=200,
        author="bob",
        error_l1_category="OTHERS",
        error_l2_subcategory="UNCLASSIFIED",
    )
    _insert_build(
        sqlite_engine,
        source_prow_row_id=7,
        source_prow_job_id="job-7",
        repo_full_name="pingcap/tidb",
        target_branch="main",
        base_ref="main",
        job_name="job-e",
        state="success",
        cloud_phase="TENCENT",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-04-11 11:30:00",
        queue_wait_seconds=90,
        run_seconds=450,
        total_seconds=540,
        pr_number=103,
        author="carol",
    )
    _insert_success_run_series(
        sqlite_engine,
        start_source_prow_row_id=100,
        source_prefix="job-fast-gcp",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        job_name="job-fast",
        cloud_phase="GCP",
        normalized_job_path="/jenkins/job/pingcap/job/tidb/job/job-fast",
        start_times=[
            "2026-02-20 09:00:00",
            "2026-02-21 09:00:00",
            "2026-02-22 09:00:00",
            "2026-02-23 09:00:00",
            "2026-02-24 09:00:00",
        ],
        run_seconds_list=[600, 620, 580, 610, 590],
    )
    _insert_success_run_series(
        sqlite_engine,
        start_source_prow_row_id=110,
        source_prefix="job-fast-tencent",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        job_name="job-fast",
        cloud_phase="TENCENT",
        normalized_job_path="/jenkins/job/pingcap/job/tidb/job/job-fast",
        start_times=[
            "2026-03-01 09:00:00",
            "2026-04-02 09:00:00",
            "2026-04-03 09:00:00",
            "2026-04-04 09:00:00",
            "2026-04-05 09:00:00",
            "2026-04-06 09:00:00",
        ],
        run_seconds_list=[500, 300, 320, 280, 290, 310],
    )
    _insert_success_run_series(
        sqlite_engine,
        start_source_prow_row_id=120,
        source_prefix="job-slow-gcp",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        job_name="job-slow",
        cloud_phase="GCP",
        normalized_job_path="/jenkins/job/pingcap/job/tidb/job/job-slow",
        start_times=[
            "2026-02-20 10:00:00",
            "2026-02-21 10:00:00",
            "2026-02-22 10:00:00",
            "2026-02-23 10:00:00",
            "2026-02-24 10:00:00",
        ],
        run_seconds_list=[180, 200, 220, 210, 190],
    )
    _insert_success_run_series(
        sqlite_engine,
        start_source_prow_row_id=130,
        source_prefix="job-slow-tencent",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        job_name="job-slow",
        cloud_phase="TENCENT",
        normalized_job_path="/jenkins/job/pingcap/job/tidb/job/job-slow",
        start_times=[
            "2026-03-01 10:00:00",
            "2026-04-02 10:00:00",
            "2026-04-03 10:00:00",
            "2026-04-04 10:00:00",
            "2026-04-05 10:00:00",
            "2026-04-06 10:00:00",
        ],
        run_seconds_list=[210, 480, 500, 520, 510, 490],
    )
    _insert_pr_event(
        sqlite_engine,
        repo="pingcap/tidb",
        pr_number=100,
        target_branch="master",
        event_key="pr-100-master",
        event_time="2026-04-10 09:30:00",
    )
    _insert_pr_event(
        sqlite_engine,
        repo="pingcap/tidb",
        pr_number=101,
        target_branch="master",
        event_key="pr-101-master",
        event_time="2026-04-10 09:35:00",
    )
    _insert_pr_event(
        sqlite_engine,
        repo="pingcap/tidb",
        pr_number=102,
        target_branch="master",
        event_key="pr-102-master",
        event_time="2026-04-11 09:35:00",
    )
    _insert_pr_event(
        sqlite_engine,
        repo="pingcap/tiflash",
        pr_number=200,
        target_branch="release-8.5",
        event_key="pr-200-release85",
        event_time="2026-04-11 10:30:00",
    )
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="master",
        case_name="TestCaseAlpha",
        build_url="https://prow.tidb.net/jenkins/job/job-1/display/redirect",
        flaky=1,
        report_time="2026-04-10 10:20:00",
    )
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="master",
        case_name="TestCaseBeta",
        build_url="https://prow.tidb.net/jenkins/job/job-5/display/redirect",
        flaky=1,
        report_time="2026-04-11 10:20:00",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=66726,
        case_name="TestCaseAlpha",
        issue_branch="master",
        issue_status="open",
        issue_created_at="2026-04-09 08:00:00",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=66982,
        case_name="TestCaseBeta",
        issue_branch="master",
        issue_status="closed",
        issue_created_at="2026-04-09 08:10:00",
        issue_closed_at="2026-04-12 09:00:00",
    )
    _insert_job_state(
        sqlite_engine,
        job_name="ci-sync-builds",
        last_status="succeeded",
        last_succeeded_at="2026-04-12T09:45:00Z",
    )
    _insert_job_state(
        sqlite_engine,
        job_name="ci-refresh-build-derived",
        last_status="running",
        last_succeeded_at="2026-04-12T09:30:00Z",
    )

    monkeypatch.setattr(
        "ci_dashboard.api.queries.status.utcnow",
        lambda: datetime(2026, 4, 12, 10, 0, 0, tzinfo=UTC),
    )
    # Keep undated CI requests on the same deterministic clock as the fixture data.
    monkeypatch.setattr(
        common_routes, "utcnow", lambda: datetime(2026, 4, 12, 10, 0, 0, tzinfo=UTC),
    )

    app.dependency_overrides[get_engine] = lambda: sqlite_engine
    with TestClient(app) as client:
        yield client


def test_frontend_serves_static_file_within_dist(tmp_path: Path, monkeypatch) -> None:
    repo_root = tmp_path / "repo"
    app_root = repo_root / "ci-dashboard"
    dist_dir = app_root / "web" / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>spa</html>", encoding="utf-8")
    (dist_dir / "dashboard.txt").write_text("dashboard-ok", encoding="utf-8")

    fake_main = app_root / "src" / "ci_dashboard" / "api" / "main.py"
    fake_main.parent.mkdir(parents=True)
    fake_main.write_text("# test\n", encoding="utf-8")
    monkeypatch.setattr("ci_dashboard.api.main.__file__", str(fake_main))

    test_app = create_app()
    with TestClient(test_app) as client:
        response = client.get("/dashboard.txt")

    assert response.status_code == 200
    assert response.text == "dashboard-ok"


def test_frontend_blocks_path_traversal_outside_dist(tmp_path: Path, monkeypatch) -> None:
    repo_root = tmp_path / "repo"
    app_root = repo_root / "ci-dashboard"
    dist_dir = app_root / "web" / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>spa-shell</html>", encoding="utf-8")
    (app_root / "secret.txt").write_text("top-secret", encoding="utf-8")

    fake_main = app_root / "src" / "ci_dashboard" / "api" / "main.py"
    fake_main.parent.mkdir(parents=True)
    fake_main.write_text("# test\n", encoding="utf-8")
    monkeypatch.setattr("ci_dashboard.api.main.__file__", str(fake_main))

    test_app = create_app()
    with TestClient(test_app) as client:
        response = client.get("/..%2Fsecret.txt")

    assert response.status_code == 200
    assert response.text == "<html>spa-shell</html>"
    assert response.text != "top-secret"
    app.dependency_overrides.clear()


def test_frontend_uses_configured_static_dir(tmp_path: Path, monkeypatch) -> None:
    dist_dir = tmp_path / "custom-dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>configured-spa</html>", encoding="utf-8")
    (dist_dir / "configured.txt").write_text("configured-ok", encoding="utf-8")

    monkeypatch.setenv("CI_DASHBOARD_STATIC_DIR", str(dist_dir))

    test_app = create_app()
    with TestClient(test_app) as client:
        response = client.get("/configured.txt")

    assert response.status_code == 200
    assert response.text == "configured-ok"


def test_frontend_injects_ops_controlled_version(tmp_path: Path, monkeypatch) -> None:
    dist_dir = tmp_path / "custom-dist"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text(
        '<meta name="ci-dashboard-version" content="__CI_DASHBOARD_VERSION__">',
        encoding="utf-8",
    )
    monkeypatch.setenv("CI_DASHBOARD_STATIC_DIR", str(dist_dir))
    monkeypatch.setenv("CI_DASHBOARD_VERSION", "1.8.2")

    test_app = create_app()
    with TestClient(test_app) as client:
        response = client.get("/")
        cached_response = client.get("/", headers={"If-None-Match": response.headers["etag"]})
        multi_validator_response = client.get(
            "/",
            headers={"If-None-Match": f'"other", {response.headers["etag"]}'},
        )

    assert response.status_code == 200
    assert response.text == '<meta name="ci-dashboard-version" content="1.8.2">'
    assert response.headers["cache-control"] == "no-cache"
    assert cached_response.status_code == 304
    assert multi_validator_response.status_code == 304


def test_status_and_filter_endpoints(api_client: TestClient, sqlite_engine) -> None:
    freshness = api_client.get("/api/v1/status/freshness")
    assert freshness.status_code == 200
    freshness_body = freshness.json()
    assert freshness_body["generated_at"] == "2026-04-12T10:00:00Z"
    assert [job["job_name"] for job in freshness_body["jobs"]] == [
        "ci-refresh-build-derived",
        "ci-sync-builds",
    ]
    assert freshness_body["jobs"][0]["lag_minutes"] == 30
    assert freshness_body["jobs"][1]["lag_minutes"] == 15

    repos = api_client.get("/api/v1/filters/repos")
    assert repos.status_code == 200
    assert repos.json()["items"] == [
        {"value": "pingcap/tidb", "label": "pingcap/tidb"},
        {"value": "pingcap/tiflash", "label": "pingcap/tiflash"},
    ]

    branches = api_client.get("/api/v1/filters/branches", params={"repo": "pingcap/tidb"})
    assert branches.status_code == 200
    assert branches.json()["items"] == [
        {"value": "main", "label": "main"},
        {"value": "master", "label": "master"},
    ]

    _insert_build(
        sqlite_engine,
        source_prow_row_id=900,
        source_prow_job_id="job-900",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="pingcap-integration-test",
        state="success",
        cloud_phase="GCP",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-04-12 09:00:00",
        queue_wait_seconds=20,
        run_seconds=120,
        total_seconds=140,
        pr_number=120,
    )
    _insert_build(
        sqlite_engine,
        source_prow_row_id=901,
        source_prow_job_id="job-901",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="tikv-copr-unit",
        state="success",
        cloud_phase="TENCENT",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-04-12 09:10:00",
        queue_wait_seconds=25,
        run_seconds=180,
        total_seconds=205,
        pr_number=121,
    )
    _insert_build(
        sqlite_engine,
        source_prow_row_id=902,
        source_prow_job_id="job-902",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="tidbcloud-smoke-suite",
        state="success",
        cloud_phase="GCP",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-04-12 09:20:00",
        queue_wait_seconds=15,
        run_seconds=240,
        total_seconds=255,
        pr_number=122,
    )
    _insert_build(
        sqlite_engine,
        source_prow_row_id=903,
        source_prow_job_id="job-903",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="misc-nightly-job",
        state="success",
        cloud_phase="GCP",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-04-12 09:30:00",
        queue_wait_seconds=10,
        run_seconds=60,
        total_seconds=70,
        pr_number=123,
    )

    jobs = api_client.get(
        "/api/v1/filters/jobs",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-12",
            "end_date": "2026-04-12",
        },
    )
    assert jobs.status_code == 200
    assert jobs.json()["items"] == [
        {"value": "pingcap-integration-test", "label": "pingcap-integration-test"},
        {"value": "tidbcloud-smoke-suite", "label": "tidbcloud-smoke-suite"},
        {"value": "tikv-copr-unit", "label": "tikv-copr-unit"},
    ]

    cloud_phases = api_client.get("/api/v1/filters/cloud-phases")
    assert cloud_phases.status_code == 200
    assert cloud_phases.json()["items"] == [
        {"value": "GCP", "label": "GCP"},
        {"value": "TENCENT", "label": "TENCENT"},
    ]


def test_flaky_trend_and_composition(api_client: TestClient) -> None:
    trend = api_client.get(
        "/api/v1/flaky/trend",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert trend.status_code == 200
    trend_body = trend.json()
    series = {item["key"]: item for item in trend_body["series"]}
    assert series["flaky_rate_pct"]["points"] == [["2026-04-10", 0.0], ["2026-04-11", 50.0]]
    assert series["flaky_rate_pct"]["axis"] == "right"
    assert series["total_failure_like_count"]["points"] == [["2026-04-10", 2], ["2026-04-11", 2]]
    assert series["total_failure_like_count"]["axis"] == "left"
    assert trend_body["meta"]["repo"] == "pingcap/tidb"
    assert trend_body["meta"]["branch"] == "master"

    composition = api_client.get(
        "/api/v1/flaky/composition",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert composition.status_code == 200
    composition_body = composition.json()
    composition_series = {item["key"]: item for item in composition_body["series"]}
    assert composition_series["flaky_rate_pct"]["points"] == [["2026-04-10", 0.0], ["2026-04-11", 50.0]]
    assert composition_series["flaky_rate_pct"]["axis"] == "right"
    assert composition_series["retry_loop_rate_pct"]["points"] == [["2026-04-10", 50.0], ["2026-04-11", 0.0]]
    assert composition_series["retry_loop_rate_pct"]["axis"] == "right"
    assert composition_series["noisy_rate_pct"]["points"] == [["2026-04-10", 50.0], ["2026-04-11", 50.0]]
    assert composition_series["noisy_rate_pct"]["axis"] == "right"
    assert composition_series["total_failure_like_count"]["axis"] == "left"

    distinct_counts = api_client.get(
        "/api/v1/flaky/distinct-case-counts",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert distinct_counts.status_code == 200
    distinct_counts_body = distinct_counts.json()
    assert distinct_counts_body["weeks"] == ["2026-04-06"]
    assert distinct_counts_body["rows"] == [{"branch": "master", "values": [2]}]

    issue_weekly_rates = api_client.get(
        "/api/v1/flaky/issue-weekly-rates",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert issue_weekly_rates.status_code == 200
    issue_weekly_rates_body = issue_weekly_rates.json()
    assert issue_weekly_rates_body["weeks"] == ["2026-04-06"]
    assert [row["case_name"] for row in issue_weekly_rates_body["rows"]] == [
        "TestCaseAlpha",
        "TestCaseBeta",
    ]
    assert issue_weekly_rates_body["rows"][0]["cells"] == ["50.00% (1/2)"]
    assert issue_weekly_rates_body["rows"][1]["cells"] == ["100.00% (1/1)"]
    assert issue_weekly_rates_body["trend"]["series"] == [
        {
            "key": "issue_filtered_flaky_rate_pct",
            "type": "line",
            "points": [["2026-04-06", 66.67]],
        }
    ]

    issue_weekly_rates_open = api_client.get(
        "/api/v1/flaky/issue-weekly-rates",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "issue_status": "open",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert issue_weekly_rates_open.status_code == 200
    assert [row["case_name"] for row in issue_weekly_rates_open.json()["rows"]] == [
        "TestCaseAlpha",
    ]


def test_flaky_top_jobs_and_period_comparison(api_client: TestClient) -> None:
    top_jobs = api_client.get(
        "/api/v1/flaky/top-jobs",
        params={"repo": "pingcap/tidb", "branch": "master", "limit": 2},
    )
    assert top_jobs.status_code == 200
    top_jobs_body = top_jobs.json()
    assert [item["name"] for item in top_jobs_body["items"]] == ["job-c", "job-a"]
    assert top_jobs_body["items"][0]["value"] == 100.0
    assert top_jobs_body["items"][0]["noisy_build_count"] == 1
    assert top_jobs_body["items"][0]["noisy_rate_pct"] == 100.0
    assert top_jobs_body["items"][1]["noisy_build_count"] == 1
    assert top_jobs_body["items"][1]["noisy_rate_pct"] == 50.0
    assert top_jobs_body["meta"]["limit"] == 2
    assert top_jobs_body["meta"]["value_key"] == "noisy_rate_pct"

    period_comparison = api_client.get(
        "/api/v1/flaky/period-comparison",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "period_a_start": "2026-04-10",
            "period_a_end": "2026-04-10",
            "period_b_start": "2026-04-11",
            "period_b_end": "2026-04-11",
        },
    )
    assert period_comparison.status_code == 200
    groups = {
        group["name"]: group["values"]
        for group in period_comparison.json()["groups"]
    }
    assert groups["period_a"] == {
        "total_build_count": 3,
        "failure_like_build_count": 2,
        "flaky_build_count": 0,
        "retry_loop_build_count": 1,
        "noisy_build_count": 1,
        "total_pr_count": 2,
        "affected_pr_count": 1,
        "flaky_rate_pct": 0.0,
        "retry_loop_rate_pct": 50.0,
        "noisy_rate_pct": 50.0,
        "affected_pr_rate_pct": 50.0,
    }
    assert groups["period_b"] == {
        "total_build_count": 2,
        "failure_like_build_count": 2,
        "flaky_build_count": 1,
        "retry_loop_build_count": 0,
        "noisy_build_count": 1,
        "total_pr_count": 1,
        "affected_pr_count": 1,
        "flaky_rate_pct": 50.0,
        "retry_loop_rate_pct": 0.0,
        "noisy_rate_pct": 50.0,
        "affected_pr_rate_pct": 100.0,
    }


@pytest.mark.parametrize(
    ("machine_category", "reviewed_category", "is_flaky", "is_retry_loop", "expected_flaky"),
    [
        ("INFRA", None, 1, 0, 0),
        ("UT", "INFRA", 1, 0, 0),
        ("INFRA", "UT", 1, 0, 1),
        ("UT", None, 1, 0, 1),
        (None, None, 1, 0, 1),
        (None, "INFRA", 1, 0, 0),
        ("UT", None, 0, 0, 0),
        ("INFRA", None, 1, 1, 0),
        ("INFRA", None, 0, 1, 0),
    ],
)
def test_flaky_metrics_exclude_effective_infra_without_changing_denominators(
    sqlite_engine,
    api_client: TestClient,
    machine_category: str | None,
    reviewed_category: str | None,
    is_flaky: int,
    is_retry_loop: int,
    expected_flaky: int,
) -> None:
    for index, state in enumerate(("failure", "failure", "success"), start=1000):
        is_subject = index == 1000
        _insert_build(
            sqlite_engine,
            source_prow_row_id=index,
            source_prow_job_id=f"infra-exclusion-{index}",
            repo_full_name="pingcap/tidb",
            target_branch="master",
            base_ref="master",
            job_name="infra-exclusion",
            state=state,
            cloud_phase="GCP",
            is_flaky=is_flaky if is_subject else 0,
            is_retry_loop=is_retry_loop if is_subject else 0,
            failure_category="FLAKY_TEST" if is_subject else None,
            error_l1_category=machine_category if is_subject else "UT",
            start_time="2026-04-20 10:00:00",
            pr_number=index,
        )
    with sqlite_engine.begin() as connection:
        connection.execute(
            text("""
                UPDATE ci_l1_builds
                SET revise_error_l1_category = :reviewed_category
                WHERE source_prow_job_id = 'infra-exclusion-1000'
            """),
            {"reviewed_category": reviewed_category},
        )

    params = {
        "repo": "pingcap/tidb",
        "branch": "master",
        "start_date": "2026-04-20",
        "end_date": "2026-04-26",
    }
    expected_noisy = int(bool(expected_flaky or is_retry_loop))
    for path in ("trend", "composition"):
        response = api_client.get(f"/api/v1/flaky/{path}", params=params)
        assert response.status_code == 200
        series = {item["key"]: item["points"] for item in response.json()["series"]}
        assert series["flaky_rate_pct"] == [["2026-04-20", expected_flaky * 50.0]]
        assert series["total_failure_like_count"] == [["2026-04-20", 2]]
        if path == "composition":
            assert series["retry_loop_rate_pct"] == [["2026-04-20", is_retry_loop * 50.0]]
            assert series["noisy_rate_pct"] == [["2026-04-20", expected_noisy * 50.0]]

    top_jobs = api_client.get("/api/v1/flaky/top-jobs", params=params)
    assert top_jobs.status_code == 200
    assert top_jobs.json()["items"][0] == {
        "name": "infra-exclusion",
        "value": expected_noisy * 50.0,
        "failure_like_build_count": 2,
        "flaky_build_count": expected_flaky,
        "retry_loop_build_count": is_retry_loop,
        "noisy_build_count": expected_noisy,
        "noisy_rate_pct": expected_noisy * 50.0,
    }

    comparison = api_client.get(
        "/api/v1/flaky/period-comparison",
        params={
            "repo": params["repo"],
            "branch": params["branch"],
            "period_a_start": params["start_date"],
            "period_a_end": params["end_date"],
            "period_b_start": params["start_date"],
            "period_b_end": params["end_date"],
        },
    )
    assert comparison.status_code == 200
    for group in comparison.json()["groups"]:
        values = group["values"]
        assert values["total_build_count"] == 3
        assert values["failure_like_build_count"] == 2
        assert values["flaky_build_count"] == expected_flaky
        assert values["retry_loop_build_count"] == is_retry_loop
        assert values["noisy_build_count"] == expected_noisy
        assert values["total_pr_count"] == 3
        assert values["affected_pr_count"] == expected_noisy
        assert values["flaky_rate_pct"] == expected_flaky * 50.0

    page = api_client.get("/api/v1/pages/flaky", params=params)
    assert page.status_code == 200
    page_groups = page.json()["period_comparison"]["groups"]
    assert page_groups[0] == comparison.json()["groups"][0]
    assert page_groups[1]["values"]["failure_like_build_count"] == 0
    assert page_groups[1]["values"]["flaky_build_count"] == 0
    assert page_groups[1]["values"]["flaky_rate_pct"] == 0.0
    assert page.json()["bucketed_flaky_rate"]["rows"][0]["flaky_rate_pct"] == expected_flaky * 50.0
    with sqlite_engine.connect() as connection:
        assert connection.execute(
            text("SELECT is_flaky FROM ci_l1_builds WHERE source_prow_job_id = 'infra-exclusion-1000'")
        ).scalar_one() == is_flaky


def test_flaky_case_flow_v2_two_week_confirmation(sqlite_engine, api_client: TestClient) -> None:
    weeks = [
        "2026-03-02",
        "2026-03-09",
        "2026-03-16",
        "2026-03-23",
        "2026-03-30",
    ]
    build_keys = [
        "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/job-v2-flow/1001/",
        "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/job-v2-flow/1002/",
        "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/job-v2-flow/1003/",
        "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/job-v2-flow/1004/",
        "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/job-v2-flow/1005/",
    ]

    for index, week in enumerate(weeks, start=1):
        _insert_build(
            sqlite_engine,
            source_prow_row_id=2000 + index,
            source_prow_job_id=f"v2-flow-{index}",
            repo_full_name="pingcap/tidb",
            target_branch="release-v2-test",
            base_ref="release-v2-test",
            job_name="job-v2-flow",
            state="failure",
            cloud_phase="GCP",
            is_flaky=0,
            is_retry_loop=0,
            failure_category=None,
            start_time=f"{week} 08:00:00",
            pr_number=8800 + index,
            normalized_build_url=build_keys[index - 1],
            build_id=f"build-v2-{index}",
        )
        _insert_pr_event(
            sqlite_engine,
            repo="pingcap/tidb",
            pr_number=8800 + index,
            target_branch="release-v2-test",
            event_key=f"v2-pr-{index}",
            event_time=f"{week} 07:55:00",
        )

    # Case A: present in week1 + week2 -> "new" confirmed at week2.
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="release-v2-test",
        case_name="CaseA",
        build_url=build_keys[0],
        flaky=1,
        report_time="2026-03-02 08:10:00",
    )
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="release-v2-test",
        case_name="CaseA",
        build_url=build_keys[1],
        flaky=1,
        report_time="2026-03-09 08:10:00",
    )

    # Case C: present in week2 + week3 then absent in week4 + week5 -> "resolved" at week5.
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="release-v2-test",
        case_name="CaseC",
        build_url=build_keys[1],
        flaky=1,
        report_time="2026-03-09 08:11:00",
    )
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="release-v2-test",
        case_name="CaseC",
        build_url=build_keys[2],
        flaky=1,
        report_time="2026-03-16 08:11:00",
    )

    response = api_client.get(
        "/api/v1/flaky/case-flow-v2",
        params={
            "repo": "pingcap/tidb",
            "branch": "release-v2-test",
            "start_date": "2026-03-02",
            "end_date": "2026-03-30",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["weeks"] == weeks

    series = {item["key"]: item for item in body["series"]}
    assert series["new_case_count"]["points"] == [
        ["2026-03-02", 0],
        ["2026-03-09", 1],
        ["2026-03-16", 1],
        ["2026-03-23", 0],
        ["2026-03-30", 0],
    ]
    assert series["resolved_case_count"]["points"] == [
        ["2026-03-02", 0],
        ["2026-03-09", 0],
        ["2026-03-16", 0],
        ["2026-03-23", 1],
        ["2026-03-30", 1],
    ]

    summary_by_week = {row["week_start"]: row for row in body["summary"]}
    assert summary_by_week["2026-03-09"]["net_case_count"] == 1
    assert summary_by_week["2026-03-30"]["net_case_count"] == -1


@pytest.mark.parametrize("pr_number", [None, 9800])
@pytest.mark.parametrize("target_branch", [None, "master"])
def test_flaky_case_queries_include_postsubmit_and_snapshotless_builds(
    sqlite_engine, api_client: TestClient, pr_number: int | None, target_branch: str | None
) -> None:
    build_url = "https://prow.tidb.net/jenkins/job/merged_unit_test/9800/"
    _insert_build(
        sqlite_engine,
        source_prow_row_id=9800,
        source_prow_job_id="without-pr-snapshot",
        repo_full_name="pingcap/tidb",
        target_branch=target_branch,
        base_ref="master",
        job_name="merged_unit_test",
        state="success",
        cloud_phase="GCP",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-09-15 09:00:00",
        pr_number=pr_number,
        normalized_build_url=build_url,
    )
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE ci_l1_builds SET is_pr_build = :is_pr_build WHERE source_prow_row_id = 9800"
            ),
            {"is_pr_build": int(pr_number is not None)},
        )
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="master",
        case_name="TestSnapshotless",
        build_url=build_url,
        flaky=1,
        report_time="2026-09-15 09:10:00",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=70000,
        case_name="TestSnapshotless",
        issue_branch="master",
        issue_status="open",
        issue_created_at="2026-09-01 08:00:00",
    )
    params = {
        "repo": "pingcap/tidb",
        "branch": "master",
        "start_date": "2026-09-14",
        "end_date": "2026-09-20",
    }
    rates = api_client.get("/api/v1/flaky/issue-weekly-rates", params=params)
    assert rates.status_code == 200
    rows = {row["case_name"]: row for row in rates.json()["rows"]}
    assert rows["TestSnapshotless"]["cells"] == ["100.00% (1/1)"]
    counts = api_client.get("/api/v1/flaky/distinct-case-counts", params=params)
    assert counts.status_code == 200
    assert counts.json()["rows"] == [{"branch": "master", "values": [1]}]
    flow = api_client.get("/api/v1/flaky/case-flow-v2", params=params)
    assert flow.status_code == 200
    assert flow.json()["meta"]["case_count_in_scope"] == 1


@pytest.mark.parametrize("timeline_event_type", ["committed", "retest_comment", "pr_snapshot"])
@pytest.mark.parametrize(
    ("target_branch", "base_ref", "snapshot_branch"),
    [("master", "master", "release-8.5"), (None, None, None)],
)
def test_flaky_case_queries_use_test_branch_independently_of_trigger_branch(
    sqlite_engine,
    api_client: TestClient,
    target_branch: str | None,
    base_ref: str | None,
    snapshot_branch: str | None,
    timeline_event_type: str,
) -> None:
    build_url = "https://prow.tidb.net/jenkins/job/merged_unit_test/9800/"
    _insert_build(
        sqlite_engine,
        source_prow_row_id=9800,
        source_prow_job_id="branch-guard",
        repo_full_name="pingcap/tidb",
        target_branch=target_branch,
        base_ref=base_ref,
        job_name="merged_unit_test",
        state="success",
        cloud_phase="GCP",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-09-15 09:00:00",
        pr_number=9800,
        normalized_build_url=build_url,
    )
    if snapshot_branch:
        _insert_pr_event(
            sqlite_engine,
            repo="pingcap/tidb",
            pr_number=9800,
            target_branch=snapshot_branch,
            event_key="pr_snapshot",
            event_time="2026-09-15 09:00:00",
        )
    # Stale timeline or noncanonical snapshot rows must not fan out the join or replace
    # the authoritative snapshot (or the unknown build-ref fallback).
    _insert_pr_event(
        sqlite_engine,
        repo="pingcap/tidb",
        pr_number=9800,
        target_branch="master",
        event_key="stale-timeline",
        event_time="2026-09-14 08:00:00",
        event_type=timeline_event_type,
    )
    # Denominator-only builds separate PR-authoritative, stored-ref, and unknown
    # trigger scopes; a missing trigger branch must not become tested master.
    for build_id, stored_branch, stored_base_ref in [
        (9801, "master", "master"),
        (9802, "release-8.5", "master"),
        (9803, None, None),
        (9804, None, "release-8.5"),
        (9805, "master", "master"),
    ]:
        _insert_build(
            sqlite_engine,
            source_prow_row_id=build_id,
            source_prow_job_id=f"branch-scope-{build_id}",
            repo_full_name="pingcap/tidb",
            target_branch=stored_branch,
            base_ref=stored_base_ref,
            job_name="merged_unit_test",
            state="success",
            cloud_phase="GCP",
            is_flaky=0,
            is_retry_loop=0,
            failure_category=None,
            start_time="2026-09-15 10:00:00",
            pr_number=build_id,
            normalized_build_url=f"https://prow.tidb.net/jenkins/job/merged_unit_test/{build_id}/",
        )
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="master",
        case_name="TestBranchGuard",
        build_url=build_url,
        flaky=1,
        report_time="2026-09-15 09:10:00",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=70000,
        case_name="TestBranchGuard",
        issue_branch="master",
        issue_status="open",
        issue_created_at="2026-09-01 08:00:00",
    )
    params = {
        "repo": "pingcap/tidb",
        "branch": "master",
        "start_date": "2026-09-14",
        "end_date": "2026-09-20",
    }
    rates = api_client.get("/api/v1/flaky/issue-weekly-rates", params=params)
    assert rates.status_code == 200
    row = next(row for row in rates.json()["rows"] if row["case_name"] == "TestBranchGuard")
    assert row["cells"] == ["33.33% (1/3)" if snapshot_branch else "50.00% (1/2)"]
    counts = api_client.get("/api/v1/flaky/distinct-case-counts", params=params)
    assert counts.status_code == 200
    assert counts.json()["rows"] == [{"branch": "master", "values": [1]}]
    flow = api_client.get("/api/v1/flaky/case-flow-v2", params=params)
    assert flow.status_code == 200
    assert flow.json()["meta"]["case_count_in_scope"] == 1


@pytest.mark.parametrize(
    ("trigger_repo", "trigger_branch"),
    [("tikv/pd", "master"), ("tidbcloud/cloud-storage-engine", "cloud-engine")],
)
def test_flaky_case_queries_include_cross_repo_jobs_and_scope_the_denominator(
    sqlite_engine, api_client: TestClient, trigger_repo: str, trigger_branch: str
) -> None:
    job_name = "pull_integration_realcluster_test_next_gen"
    builds = [
        (9900, trigger_repo, trigger_branch, "2026-06-30"),
        (9901, trigger_repo, trigger_branch, "2026-07-21"),
        (9902, trigger_repo, trigger_branch, "2026-07-22"),
        # Neither a same-named job in another repo nor another trigger branch
        # establishes that it runs this testcase's master branch.
        (9903, "pingcap/tiflash", trigger_branch, "2026-07-21"),
        (9904, trigger_repo, "unrelated-trigger-branch", "2026-07-21"),
    ]
    urls = {}
    for build_id, repo, branch, day in builds:
        urls[build_id] = f"https://prow.tidb.net/jenkins/job/{repo}/{job_name}/{build_id}/"
        _insert_build(
            sqlite_engine,
            source_prow_row_id=build_id,
            source_prow_job_id=f"cross-repo-{build_id}",
            repo_full_name=repo,
            target_branch=branch,
            base_ref=branch,
            job_name=job_name,
            state="failure",
            cloud_phase="GCP",
            is_flaky=1,
            is_retry_loop=0,
            failure_category="FLAKY_TEST",
            start_time=f"{day} 09:00:00",
            pr_number=build_id,
            normalized_build_url=urls[build_id],
        )
        _insert_pr_event(
            sqlite_engine,
            repo=repo,
            pr_number=build_id,
            target_branch=branch,
            event_key="pr_snapshot",
            event_time=f"{day} 08:00:00",
        )
    for build_id, day in [(9900, "2026-06-30"), (9901, "2026-07-21")]:
        _insert_problem_case_run(
            sqlite_engine,
            repo="pingcap/tidb",
            branch="master",
            case_name="TestCrossRepo",
            build_url=urls[build_id],
            flaky=1,
            report_time=f"{day} 09:10:00",
        )
    # A repeated report is not an extra flaky run.
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="master",
        case_name="TestCrossRepo",
        build_url=urls[9901],
        flaky=1,
        report_time="2026-07-21 09:10:00",
    )
    for repo, branch, case_name in [
        ("tikv/tikv", "master", "TestOtherRepo"),
        ("pingcap/tidb", "release-8.5", "TestOtherBranch"),
    ]:
        _insert_problem_case_run(
            sqlite_engine,
            repo=repo,
            branch=branch,
            case_name=case_name,
            build_url=urls[9901],
            flaky=1,
            report_time="2026-07-21 09:10:00",
        )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=68192,
        case_name="TestCrossRepo",
        issue_branch="master",
        issue_status="open",
        issue_created_at="2026-06-01 08:00:00",
    )
    params = {
        "repo": "pingcap/tidb",
        "branch": "master",
        "start_date": "2026-07-20",
        "end_date": "2026-07-26",
    }
    for overrides, expected_cell in [
        ({}, "50.00% (1/2)"),
        ({"job_name": job_name, "cloud_phase": "GCP"}, "50.00% (1/2)"),
        ({"job_name": "unrelated-job"}, "N/A (0/0)"),
        ({"cloud_phase": "TENCENT"}, "N/A (0/0)"),
    ]:
        response = api_client.get(
            "/api/v1/flaky/issue-weekly-rates", params={**params, **overrides}
        )
        assert response.status_code == 200
        row = next(row for row in response.json()["rows"] if row["case_name"] == "TestCrossRepo")
        assert row["cells"] == [expected_cell]
        counts = api_client.get(
            "/api/v1/flaky/distinct-case-counts", params={**params, **overrides}
        )
        assert counts.status_code == 200
        expected_count = int(expected_cell != "N/A (0/0)")
        assert counts.json()["rows"] == [{"branch": "master", "values": [expected_count]}]
        flow = api_client.get(
            "/api/v1/flaky/case-flow-v2", params={**params, **overrides}
        )
        assert flow.status_code == 200
        assert flow.json()["meta"]["case_count_in_scope"] == expected_count
    broad = api_client.get(
        "/api/v1/flaky/issue-weekly-rates", params={**params, "start_date": "2026-06-29"}
    )
    assert broad.status_code == 200
    metrics = next(
        row["metrics"] for row in broad.json()["rows"] if row["case_name"] == "TestCrossRepo"
    )
    assert sum(metric["flaky_runs"] for metric in metrics) == 2
    assert metrics[-1]["cell"] == "50.00% (1/2)"
    # Build-level analytics remain scoped to the triggering repository.
    build_trend = api_client.get("/api/v1/flaky/trend", params=params)
    assert build_trend.status_code == 200
    assert all(point[1] == 0 for series in build_trend.json()["series"] for point in series["points"])


@pytest.mark.parametrize("historical_flaky", [0, 1])
def test_issue_weekly_job_discovery_is_independent_of_window_start(
    sqlite_engine, api_client: TestClient, historical_flaky: int
) -> None:
    for build_id, start_time, cloud_phase in [
        (9800, "2026-09-03 09:00:00", "GCP"),
        (9801, "2026-09-15 09:00:00", "GCP"),
        (9802, "2026-09-23 09:00:00", "TENCENT"),
    ]:
        host = "prow.tidb.net" if cloud_phase == "GCP" else "do.pingcap.net"
        _insert_build(
            sqlite_engine,
            source_prow_row_id=build_id,
            source_prow_job_id=f"historical-job-{build_id}",
            repo_full_name="pingcap/tidb",
            target_branch="master",
            base_ref="master",
            job_name="merged_unit_test",
            state="success",
            cloud_phase=cloud_phase,
            is_flaky=0,
            is_retry_loop=0,
            failure_category=None,
            start_time=start_time,
            normalized_build_url=f"https://{host}/jenkins/job/merged_unit_test/{build_id}/",
        )
        _insert_pr_event(
            sqlite_engine,
            repo="pingcap/tidb",
            pr_number=100,
            target_branch="master",
            event_key=f"historical-{build_id}",
            event_time=start_time,
        )
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="master",
        case_name="TestHistorical",
        build_url="https://prow.tidb.net/jenkins/job/merged_unit_test/9800/",
        flaky=historical_flaky,
        report_time="2026-09-03 09:10:00",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=70000,
        case_name="TestHistorical",
        issue_branch="master",
        issue_status="open",
        issue_created_at="2026-09-01 08:00:00",
    )
    params = {"repo": "pingcap/tidb", "start_date": "2026-09-14", "end_date": "2026-09-27"}
    narrow = api_client.get("/api/v1/flaky/issue-weekly-rates", params=params)
    assert narrow.status_code == 200
    narrow_row = next(row for row in narrow.json()["rows"] if row["case_name"] == "TestHistorical")
    assert narrow_row["cells"] == ["0.00% (0/1)", "0.00% (0/1)"]
    broad = api_client.get(
        "/api/v1/flaky/issue-weekly-rates", params={**params, "start_date": "2026-09-01"}
    )
    assert broad.status_code == 200
    broad_row = next(row for row in broad.json()["rows"] if row["case_name"] == "TestHistorical")
    assert broad_row["metrics"][-2:] == narrow_row["metrics"]
    # Without a historical case run in Tencent, the Tencent denominator is unknown.
    unknown = api_client.get(
        "/api/v1/flaky/issue-weekly-rates", params={**params, "cloud_phase": "TENCENT"}
    )
    assert unknown.status_code == 200
    unknown_row = next(
        row for row in unknown.json()["rows"] if row["case_name"] == "TestHistorical"
    )
    assert unknown_row["cells"] == ["N/A (0/0)", "N/A (0/0)"]
    assert unknown.json()["trend"]["series"][0]["points"] == [
        ["2026-09-14", None],
        ["2026-09-21", None],
    ]


@pytest.mark.parametrize("mismatch", ["repo", "branch", "cloud", "time", "job", "future"])
def test_historical_job_discovery_preserves_attribution_guards(
    sqlite_engine, api_client: TestClient, mismatch: str
) -> None:
    for build_id, start_time in [(9800, "2026-09-03 09:00:00"), (9801, "2026-09-15 09:00:00")]:
        historical = build_id == 9800
        if historical and mismatch == "future":
            start_time = "2026-09-21 09:00:00"
        branch = "release-8.5" if historical and mismatch == "branch" else "master"
        _insert_build(
            sqlite_engine,
            source_prow_row_id=build_id,
            source_prow_job_id=f"guarded-job-{build_id}",
            repo_full_name="pingcap/tiflash"
            if historical and mismatch == "repo"
            else "pingcap/tidb",
            target_branch=branch,
            base_ref=branch,
            job_name="other_job" if historical and mismatch == "job" else "merged_unit_test",
            state="success",
            cloud_phase="TENCENT" if historical and mismatch == "cloud" else "GCP",
            is_flaky=0,
            is_retry_loop=0,
            failure_category=None,
            start_time=start_time,
            pr_number=build_id,
            normalized_build_url=f"https://prow.tidb.net/jenkins/job/merged_unit_test/{build_id}/",
        )
        _insert_pr_event(
            sqlite_engine,
            repo="pingcap/tidb",
            pr_number=build_id,
            target_branch=branch,
            event_key=f"guarded-{build_id}",
            event_time=start_time,
        )
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="master",
        case_name="TestGuarded",
        build_url="https://prow.tidb.net/jenkins/job/merged_unit_test/9800/",
        flaky=1,
        report_time={
            "time": "2025-09-03 09:10:00",
            "future": "2026-09-21 09:10:00",
        }.get(mismatch, "2026-09-03 09:10:00"),
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=70000,
        case_name="TestGuarded",
        issue_branch="master",
        issue_status="open",
        issue_created_at="2026-09-01 08:00:00",
    )
    response = api_client.get(
        "/api/v1/flaky/issue-weekly-rates",
        params={
            "repo": "pingcap/tidb",
            "job_name": "merged_unit_test",
            "start_date": "2026-09-14",
            "end_date": "2026-09-20",
        },
    )
    assert response.status_code == 200
    row = next(row for row in response.json()["rows"] if row["case_name"] == "TestGuarded")
    metric = row["metrics"][0]
    assert metric["total_runs_est"] == 0
    assert metric["flaky_rate_pct"] is None
    assert metric["cell"] == "N/A (0/0)"


@pytest.mark.parametrize("tencent_flaky_run", [False, True])
def test_issue_weekly_rates_follow_job_across_cloud_migration(
    sqlite_engine, tencent_flaky_run: bool
) -> None:
    job_name = "pingcap/tidb/pull_unit_test_ddlv1"
    builds = [
        (
            9801,
            "GCP",
            "2026-09-07 09:00:00",
            "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/pull_unit_test_ddlv1/9801/",
        ),
        (
            9802,
            "TENCENT",
            "2026-09-07 12:00:00",
            "https://do.pingcap.net/jenkins/job/pingcap/job/tidb/job/pull_unit_test_ddlv1/9802/",
        ),
        (
            9803,
            "TENCENT",
            "2026-09-14 09:00:00",
            "https://do.pingcap.net/jenkins/job/pingcap/job/tidb/job/pull_unit_test_ddlv1/9803/",
        ),
    ]
    for build_id, cloud_phase, start_time, normalized_build_url in builds:
        _insert_build(
            sqlite_engine,
            source_prow_row_id=build_id,
            source_prow_job_id=f"cloud-migration-{build_id}",
            repo_full_name="pingcap/tidb",
            target_branch="master",
            base_ref="master",
            job_name=job_name,
            state="success",
            cloud_phase=cloud_phase,
            is_flaky=0,
            is_retry_loop=0,
            failure_category=None,
            start_time=start_time,
            pr_number=build_id,
            normalized_build_url=normalized_build_url,
        )
        _insert_pr_event(
            sqlite_engine,
            repo="pingcap/tidb",
            pr_number=build_id,
            target_branch="master",
            event_key=f"cloud-migration-pr-{build_id}",
            event_time=start_time,
        )

    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="master",
        case_name="TestCloudMigration",
        build_url=builds[0][3],
        flaky=1,
        report_time="2026-09-07 09:10:00",
    )
    if tencent_flaky_run:
        _insert_problem_case_run(
            sqlite_engine,
            repo="pingcap/tidb",
            branch="master",
            case_name="TestCloudMigration",
            build_url=builds[2][3],
            normalized_build_key=builds[2][3],
            cloud_phase="TENCENT",
            flaky=1,
            report_time="2026-09-14 09:10:00",
        )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=70000,
        case_name="TestCloudMigration",
        issue_branch="master",
        issue_status="open",
        issue_created_at="2026-09-01 08:00:00",
    )

    app.dependency_overrides[get_engine] = lambda: sqlite_engine
    try:
        with TestClient(app) as client:
            response = client.get(
                "/api/v1/flaky/issue-weekly-rates",
                params={
                    "repo": "pingcap/tidb",
                    "branch": "master",
                    "start_date": "2026-09-07",
                    "end_date": "2026-09-20",
                },
            )
            assert response.status_code == 200
            row = response.json()["rows"][0]
            assert row["cells"] == [
                "50.00% (1/2)",
                "100.00% (1/1)" if tencent_flaky_run else "0.00% (0/1)",
            ]

            gcp_response = client.get(
                "/api/v1/flaky/issue-weekly-rates",
                params={
                    "repo": "pingcap/tidb",
                    "branch": "master",
                    "cloud_phase": "GCP",
                    "start_date": "2026-09-07",
                    "end_date": "2026-09-20",
                },
            )
            assert gcp_response.status_code == 200
            assert gcp_response.json()["rows"][0]["cells"] == [
                "100.00% (1/1)",
                "N/A (0/0)",
            ]

            tencent_response = client.get(
                "/api/v1/flaky/issue-weekly-rates",
                params={
                    "repo": "pingcap/tidb",
                    "branch": "master",
                    "cloud_phase": "TENCENT",
                    "start_date": "2026-09-07",
                    "end_date": "2026-09-20",
                },
            )
            assert tencent_response.status_code == 200
            # Job discovery requires an attributable case run in the filtered cloud.
            assert tencent_response.json()["rows"][0]["cells"] == (
                ["0.00% (0/1)", "100.00% (1/1)"]
                if tencent_flaky_run
                else ["N/A (0/0)", "N/A (0/0)"]
            )
    finally:
        app.dependency_overrides.clear()


def test_case_tables_exclude_cross_cloud_and_stale_case_run_attribution(sqlite_engine) -> None:
    _insert_build(
        sqlite_engine,
        source_prow_row_id=900,
        source_prow_job_id="live-build",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="collision-job",
        state="success",
        cloud_phase="GCP",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-04-10 12:00:00",
        pr_number=900,
        normalized_build_url="https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/pull_unit_test_next_gen/944/",
        build_id="prow-live",
    )
    _insert_pr_event(
        sqlite_engine,
        repo="pingcap/tidb",
        pr_number=900,
        target_branch="master",
        event_key="pr-900-master",
        event_time="2026-04-10 11:55:00",
    )
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="master",
        case_name="TestLive",
        build_url="https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/pull_unit_test_next_gen/944/",
        flaky=1,
        report_time="2026-04-10 12:10:00",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=70001,
        case_name="TestLive",
        issue_branch="master",
        issue_status="closed",
        issue_created_at="2026-04-09 08:00:00",
        issue_closed_at="2026-04-10 20:00:00",
    )

    _insert_build(
        sqlite_engine,
        source_prow_row_id=901,
        source_prow_job_id="ghost-cloud-build",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="collision-job",
        state="success",
        cloud_phase="GCP",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-04-10 13:00:00",
        pr_number=901,
        normalized_build_url="https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/pull_unit_test_next_gen/943/",
        build_id="prow-ghost-cloud",
    )
    _insert_pr_event(
        sqlite_engine,
        repo="pingcap/tidb",
        pr_number=901,
        target_branch="master",
        event_key="pr-901-master",
        event_time="2026-04-10 12:55:00",
    )
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="master",
        case_name="TestGhostCloud",
        build_url="https://do.pingcap.net/jenkins/job/pingcap/job/tidb/job/pull_unit_test_next_gen/943/",
        flaky=1,
        report_time="2025-07-25 04:01:13",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=70002,
        case_name="TestGhostCloud",
        issue_branch="master",
        issue_status="closed",
        issue_created_at="2026-04-09 08:10:00",
        issue_closed_at="2026-04-10 20:10:00",
    )

    _insert_build(
        sqlite_engine,
        source_prow_row_id=902,
        source_prow_job_id="ghost-time-build",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="collision-job",
        state="success",
        cloud_phase="TENCENT",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-04-10 14:00:00",
        pr_number=902,
        normalized_build_url="https://do.pingcap.net/jenkins/job/pingcap/job/tidb/job/pull_unit_test_next_gen/945/",
        build_id="prow-ghost-time",
    )
    _insert_pr_event(
        sqlite_engine,
        repo="pingcap/tidb",
        pr_number=902,
        target_branch="master",
        event_key="pr-902-master",
        event_time="2026-04-10 13:55:00",
    )
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="master",
        case_name="TestGhostTime",
        build_url="https://do.pingcap.net/jenkins/job/pingcap/job/tidb/job/pull_unit_test_next_gen/945/",
        flaky=1,
        report_time="2025-07-24 04:01:13",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=70003,
        case_name="TestGhostTime",
        issue_branch="master",
        issue_status="closed",
        issue_created_at="2026-04-09 08:20:00",
        issue_closed_at="2026-04-10 20:20:00",
    )

    app.dependency_overrides[get_engine] = lambda: sqlite_engine
    try:
        with TestClient(app) as client:
            distinct_counts = client.get(
                "/api/v1/flaky/distinct-case-counts",
                params={
                    "repo": "pingcap/tidb",
                    "branch": "master",
                    "start_date": "2026-04-10",
                    "end_date": "2026-04-11",
                },
            )
            assert distinct_counts.status_code == 200
            assert distinct_counts.json()["rows"] == [{"branch": "master", "values": [1]}]

            issue_weekly_rates = client.get(
                "/api/v1/flaky/issue-weekly-rates",
                params={
                    "repo": "pingcap/tidb",
                    "branch": "master",
                    "issue_status": "closed",
                    "start_date": "2026-04-10",
                    "end_date": "2026-04-11",
                },
            )
            assert issue_weekly_rates.status_code == 200
            rows = {
                row["case_name"]: row
                for row in issue_weekly_rates.json()["rows"]
            }
            # Attribution excludes ghost runs; the denominator spans all three job builds/clouds.
            assert rows["TestLive"]["cells"] == ["33.33% (1/3)"]
            assert rows["TestGhostCloud"]["cells"] == ["N/A (0/0)"]
            assert rows["TestGhostTime"]["cells"] == ["N/A (0/0)"]
            assert issue_weekly_rates.json()["trend"]["series"] == [
                {
                    "key": "issue_filtered_flaky_rate_pct",
                    "type": "line",
                    "points": [["2026-04-06", 33.33]],
                }
            ]
    finally:
        app.dependency_overrides.clear()


def test_distinct_case_counts_match_legacy_do_host_case_runs(sqlite_engine) -> None:
    _insert_build(
        sqlite_engine,
        source_prow_row_id=910,
        source_prow_job_id="legacy-tencent-build",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="legacy-job",
        state="success",
        cloud_phase="TENCENT",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-03-23 15:08:10",
        pr_number=910,
        normalized_build_url="https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/54603/",
        build_id="prow-legacy-tencent",
    )
    _insert_pr_event(
        sqlite_engine,
        repo="pingcap/tidb",
        pr_number=910,
        target_branch="master",
        event_key="pr-910-master",
        event_time="2026-03-23 15:05:00",
    )
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="master",
        case_name="TestLegacyDoHost",
        build_url="https://do.pingcap.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/54603/",
        flaky=1,
        report_time="2026-03-23 15:20:00",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=70010,
        case_name="TestLegacyDoHost",
        issue_branch="master",
        issue_status="open",
        issue_created_at="2026-03-23 16:00:00",
    )

    app.dependency_overrides[get_engine] = lambda: sqlite_engine
    try:
        with TestClient(app) as client:
            distinct_counts = client.get(
                "/api/v1/flaky/distinct-case-counts",
                params={
                    "repo": "pingcap/tidb",
                    "branch": "master",
                    "start_date": "2026-03-23",
                    "end_date": "2026-03-23",
                },
            )
            assert distinct_counts.status_code == 200
            assert distinct_counts.json()["rows"] == [{"branch": "master", "values": [1]}]

            issue_weekly_rates = client.get(
                "/api/v1/flaky/issue-weekly-rates",
                params={
                    "repo": "pingcap/tidb",
                    "branch": "master",
                    "start_date": "2026-03-23",
                    "end_date": "2026-03-23",
                },
            )
            assert issue_weekly_rates.status_code == 200
            rows = {row["case_name"]: row for row in issue_weekly_rates.json()["rows"]}
            assert rows["TestLegacyDoHost"]["cells"] == ["100.00% (1/1)"]
    finally:
        app.dependency_overrides.clear()


def test_flaky_case_counts_match_current_tencent_host_with_legacy_case_key(sqlite_engine) -> None:
    current_tencent_url = "https://do.pingcap.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/1201/"
    _insert_build(
        sqlite_engine,
        source_prow_row_id=1201,
        source_prow_job_id="current-tencent-build",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="ghpr_unit_test",
        state="success",
        cloud_phase="TENCENT",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-10-01 10:00:00",
        pr_number=1201,
        normalized_build_url=current_tencent_url,
        build_id="1201",
        build_system="JENKINS",
    )
    _insert_pr_event(
        sqlite_engine,
        repo="pingcap/tidb",
        pr_number=1201,
        target_branch="master",
        event_key="pr-1201-master",
        event_time="2026-10-01 09:50:00",
    )
    _insert_problem_case_run(
        sqlite_engine,
        repo="pingcap/tidb",
        branch="master",
        case_name="TestTencentCurrentUrl",
        build_url=current_tencent_url,
        flaky=1,
        report_time="2026-10-01 10:10:00",
    )
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                UPDATE problem_case_runs
                SET normalized_build_key = 'https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/1201/'
                WHERE case_name = 'TestTencentCurrentUrl'
                """
            )
        )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=1201,
        case_name="TestTencentCurrentUrl",
        issue_branch="master",
        issue_status="open",
        issue_created_at="2026-10-01 10:20:00",
    )

    app.dependency_overrides[get_engine] = lambda: sqlite_engine
    try:
        with TestClient(app) as client:
            params = {
                "repo": "pingcap/tidb",
                "branch": "master",
                "start_date": "2026-10-01",
                "end_date": "2026-10-01",
            }
            distinct_counts = client.get("/api/v1/flaky/distinct-case-counts", params=params)
            assert distinct_counts.status_code == 200
            assert distinct_counts.json()["rows"] == [{"branch": "master", "values": [1]}]

            case_flow = client.get("/api/v1/flaky/case-flow-v2", params=params)
            assert case_flow.status_code == 200
            assert case_flow.json()["meta"]["case_count_in_scope"] == 1

            issue_weekly_rates = client.get("/api/v1/flaky/issue-weekly-rates", params=params)
            assert issue_weekly_rates.status_code == 200
            rows = {row["case_name"]: row for row in issue_weekly_rates.json()["rows"]}
            assert rows["TestTencentCurrentUrl"]["cells"] == ["100.00% (1/1)"]
    finally:
        app.dependency_overrides.clear()


def test_flaky_sections_match_aggregate_without_repeating_sql(api_client, sqlite_engine):
    from collections import Counter

    path = "/api/v1/pages/flaky"
    statements = []

    def record(_connection, _cursor, statement, parameters, _context, _many):
        statements.append((statement, tuple(parameters)))

    event.listen(sqlite_engine, "before_cursor_execute", record)
    try:
        aggregate = api_client.get(path)
        assert aggregate.status_code == 200
        expected_sql = Counter(statements)
        statements.clear()
        combined = {}
        for section in (
            "period_comparison", "distinct_flaky_case_counts", "issue_sections", "issue_case_rates",
            "chart_sections", "top_jobs", "failure_category_share", "failure_category_trend",
        ):
            response = api_client.get(f"{path}/{section}")
            assert response.status_code == 200
            data = response.json()
            assert (combined.keys() & data.keys()) <= {"scope"}
            combined.update(data)
        assert combined == aggregate.json()
        assert Counter(statements) == expected_sql
        statements.clear()
        assert api_client.get(f"{path}/invalid").status_code == 422
        assert not statements
    finally:
        event.remove(sqlite_engine, "before_cursor_execute", record)


def test_flaky_section_failure_is_isolated_and_not_replayed(api_client, monkeypatch):
    from sqlalchemy.exc import OperationalError

    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        raise OperationalError("private SQL", {}, OSError("lost connection"))

    monkeypatch.setattr(page_queries, "get_flaky_top_jobs", fail)
    with TestClient(app, raise_server_exceptions=False) as client:
        path = "/api/v1/pages/flaky"
        response = client.get(f"{path}/top_jobs")
        assert response.status_code == 500
        assert "private SQL" not in response.text
        period = client.get(f"{path}/period_comparison")
        assert period.status_code == 200 and period.json()["period_comparison"]["groups"]
        assert len(calls) == 1
        assert client.get(path).status_code == 500  # legacy consumer: no fake partial success
        assert len(calls) == 2


def test_flaky_validation_errors(api_client: TestClient) -> None:
    invalid_granularity = api_client.get(
        "/api/v1/flaky/trend",
        params={"granularity": "quarter"},
    )
    assert invalid_granularity.status_code == 400
    assert invalid_granularity.json()["detail"] == "granularity must be one of: day, week, month"

    invalid_range = api_client.get(
        "/api/v1/flaky/composition",
        params={"start_date": "2026-04-12", "end_date": "2026-04-11"},
    )
    assert invalid_range.status_code == 400
    assert invalid_range.json()["detail"] == "start_date must be on or before end_date"

    invalid_limit = api_client.get(
        "/api/v1/flaky/top-jobs",
        params={"limit": 0},
    )
    assert invalid_limit.status_code == 400
    assert invalid_limit.json()["detail"] == "limit must be positive"

    invalid_issue_status = api_client.get(
        "/api/v1/flaky/issue-weekly-rates",
        params={"issue_status": "reopened"},
    )
    assert invalid_issue_status.status_code == 400
    assert invalid_issue_status.json()["detail"] == "issue_status must be one of: open, closed"


def test_build_routes(api_client: TestClient) -> None:
    outcome_trend = api_client.get(
        "/api/v1/builds/outcome-trend",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert outcome_trend.status_code == 200
    outcome_body = outcome_trend.json()
    outcome_series = {item["key"]: item for item in outcome_body["series"]}
    assert outcome_series["total_count"]["points"] == [["2026-04-10", 3], ["2026-04-11", 2]]
    assert outcome_series["success_rate_pct"]["axis"] == "right"
    assert outcome_series["success_rate_pct"]["points"] == [["2026-04-10", 33.33], ["2026-04-11", 0.0]]
    assert outcome_body["meta"]["summary"] == {
        "total_count": 5,
        "success_count": 1,
        "failure_count": 4,
        "success_rate_pct": 20.0,
    }

    outcome_multi_job = api_client.get(
        "/api/v1/builds/outcome-trend",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "job_name": "job-a,job-b",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert outcome_multi_job.status_code == 200
    outcome_multi_job_summary = outcome_multi_job.json()["meta"]["summary"]
    assert outcome_multi_job_summary == {
        "total_count": 4,
        "success_count": 1,
        "failure_count": 3,
        "success_rate_pct": 25.0,
    }

    duration_trend = api_client.get(
        "/api/v1/builds/duration-trend",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert duration_trend.status_code == 200
    duration_body = duration_trend.json()
    duration_series = {item["key"]: item for item in duration_body["series"]}
    assert duration_series["queue_avg_s"]["points"] == [["2026-04-10", 120], ["2026-04-11", 0]]
    assert duration_series["run_avg_s"]["points"] == [["2026-04-10", 600], ["2026-04-11", 0]]
    assert duration_series["total_avg_s"]["points"] == [["2026-04-10", 720], ["2026-04-11", 0]]
    assert duration_body["meta"]["summary"] == {
        "queue_avg_s": 120,
        "run_avg_s": 600,
        "total_avg_s": 720,
    }

    cloud_comparison = api_client.get(
        "/api/v1/builds/cloud-comparison",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert cloud_comparison.status_code == 200
    cloud_groups = {item["name"]: item["metrics"] for item in cloud_comparison.json()["groups"]}
    assert cloud_groups["GCP"]["total_builds"] == 4
    assert cloud_groups["TENCENT"]["total_builds"] == 1
    assert cloud_groups["TENCENT"]["success_rate_pct"] == 0.0
    assert cloud_groups["GCP"]["queue_avg_s"] == 120
    assert cloud_groups["GCP"]["run_avg_s"] == 600
    assert cloud_groups["GCP"]["total_avg_s"] == 720
    assert cloud_groups["TENCENT"]["queue_avg_s"] == 0

    migration_runtime = api_client.get(
        "/api/v1/builds/migration-runtime-comparison",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-10",
            "end_date": "2026-04-15",
        },
    )
    assert migration_runtime.status_code == 200
    migration_body = migration_runtime.json()
    assert migration_body["meta"]["anchor_end_date"] == "2026-04-15"
    assert migration_body["meta"]["window_days"] == 14
    assert migration_body["meta"]["min_success_runs_each_side"] == 5
    assert migration_body["meta"]["improved_limit"] == 10
    assert migration_body["improved"] == [
        {
            "job_name": "job-fast",
            "normalized_job_path": "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/job-fast/",
            "gcp_baseline_avg_run_s": 600,
            "tencent_recent_avg_run_s": 300,
            "delta_run_s": -300,
            "delta_pct": -50.0,
            "gcp_success_count": 5,
            "tencent_success_count": 5,
            "first_tencent_success_at": "2026-03-01T09:00:00Z",
        }
    ]
    assert migration_body["regressed"] == [
        {
            "job_name": "job-slow",
            "normalized_job_path": "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/job-slow/",
            "gcp_baseline_avg_run_s": 200,
            "tencent_recent_avg_run_s": 500,
            "delta_run_s": 300,
            "delta_pct": 150.0,
            "gcp_success_count": 5,
            "tencent_success_count": 5,
            "first_tencent_success_at": "2026-03-01T10:00:00Z"
        }
    ]


def test_failure_routes(api_client: TestClient) -> None:
    category_trend = api_client.get(
        "/api/v1/failures/category-trend",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert category_trend.status_code == 200
    category_series = {item["key"]: item for item in category_trend.json()["series"]}
    assert category_series["FLAKY_TEST"]["points"] == [["2026-04-10", 2], ["2026-04-11", 1]]
    assert category_series["UNCLASSIFIED"]["points"] == [["2026-04-10", 0], ["2026-04-11", 1]]

    category_share = api_client.get(
        "/api/v1/failures/category-share",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert category_share.status_code == 200
    category_share_body = category_share.json()
    assert category_share_body["categories"] == ["FLAKY_TEST", "UNCLASSIFIED"]
    share_groups = {item["name"]: item["values"] for item in category_share_body["groups"]}
    assert share_groups["GCP"] == [2, 1]
    assert share_groups["TENCENT"] == [1, 0]


def test_page_routes(api_client: TestClient) -> None:
    overview = api_client.get(
        "/api/v1/pages/overview",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert overview.status_code == 200
    overview_body = overview.json()
    assert overview_body["scope"]["repo"] == "pingcap/tidb"
    assert len(overview_body["repos"]["items"]) == 2
    assert overview_body["top_noisy_jobs"]["meta"]["limit"] == 5
    overview_groups = {
        group["name"]: group["values"]
        for group in overview_body["period_comparison"]["groups"]
    }
    assert overview_groups["period_a"]["total_build_count"] == 5
    assert overview_groups["period_a"]["noisy_build_count"] == 2
    assert overview_groups["period_b"]["total_build_count"] == 0

    ci_status = api_client.get(
        "/api/v1/pages/ci-status",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-10",
            "end_date": "2026-04-15",
        },
    )
    assert ci_status.status_code == 200
    build_trend_body = ci_status.json()
    assert build_trend_body["scope"]["branch"] == "master"
    error_catalog_counts = {
        item["name"]: item["value"] for item in build_trend_body["error_catalog_share"]["items"]
    }
    assert error_catalog_counts == {"BUILD": 2, "INFRA": 2}
    error_details = build_trend_body["error_catalog_share"]["l2_details"]
    assert {item["name"]: item["value"] for item in error_details["BUILD"]} == {
        "COMPILE": 2,
    }
    assert {item["name"]: item["value"] for item in error_details["INFRA"]} == {
        "DISK_FULL": 1,
        "JENKINS": 1,
    }
    assert build_trend_body["cloud_posture_trend"]["meta"]["bucket_granularity"] == "day"
    cloud_posture_series = {
        item["key"]: item for item in build_trend_body["cloud_posture_trend"]["series"]
    }
    assert cloud_posture_series["gcp_build_count"]["points"] == [
        ["2026-04-10", 2],
        ["2026-04-11", 2],
    ]
    assert cloud_posture_series["tencent_build_count"]["points"] == [
        ["2026-04-10", 1],
        ["2026-04-11", 0],
    ]
    assert build_trend_body["repo_performance_rankings"]["avg_success_duration"]["items"] == [
        {
            "name": "pingcap/tidb",
            "total_build_count": 5,
            "success_build_count": 1,
            "success_rate_pct": 20.0,
            "success_avg_run_s": 600,
            "value": 600,
        }
    ]
    assert build_trend_body["repo_performance_rankings"]["success_rate"]["items"] == [
        {
            "name": "pingcap/tidb",
            "total_build_count": 5,
            "success_build_count": 1,
            "success_rate_pct": 20.0,
            "success_avg_run_s": 600,
            "value": 20.0,
        }
    ]
    assert build_trend_body["longest_avg_success_jobs"]["items"] == [
        {
            "name": "job-b",
            "value": 600,
            "total_build_count": 2,
            "success_build_count": 1,
            "success_rate_pct": 50.0,
            "job_url": "https://prow.pingcap.net/jenkins/job/job-4/",
        }
    ]
    assert build_trend_body["lowest_success_rate_jobs"]["items"] == [
        {
            "name": "job-a",
            "value": 0.0,
            "total_build_count": 2,
            "success_build_count": 0,
            "success_avg_run_s": 0,
            "job_url": "https://prow.pingcap.net/jenkins/job/job-2/",
        },
        {
            "name": "job-c",
            "value": 0.0,
            "total_build_count": 1,
            "success_build_count": 0,
            "success_avg_run_s": 0,
            "job_url": "https://prow.pingcap.net/jenkins/job/job-5/",
        },
        {
            "name": "job-b",
            "value": 50.0,
            "total_build_count": 2,
            "success_build_count": 1,
            "success_avg_run_s": 600,
            "job_url": "https://prow.pingcap.net/jenkins/job/job-4/",
        },
    ]
    assert build_trend_body["migration_runtime_comparison"]["improved"][0]["job_name"] == "job-fast"
    assert build_trend_body["migration_runtime_comparison"]["regressed"][0]["job_name"] == "job-slow"
    assert build_trend_body["migration_runtime_comparison"]["meta"]["improved_limit"] == 10

    build_trend_all = api_client.get(
        "/api/v1/pages/ci-status",
        params={"start_date": "2026-04-10", "end_date": "2026-04-11"},
    )
    assert build_trend_all.status_code == 200
    build_trend_all_body = build_trend_all.json()
    assert build_trend_all_body["repo_performance_rankings"] == {
        "avg_success_duration": {
            "items": [
                {
                    "name": "pingcap/tidb",
                    "total_build_count": 6,
                    "success_build_count": 2,
                    "success_rate_pct": 33.33,
                    "success_avg_run_s": 525,
                    "value": 525,
                }
            ],
            "meta": {
                "repo": None,
                "branch": None,
                "job_name": None,
                "job_names": [],
                "cloud_phase": None,
                "issue_status": None,
                "start_date": "2026-04-10",
                "end_date": "2026-04-11",
                "granularity": "day",
                "cost_vendor": None,
                "cost_account_id": None,
                "cost_source": None,
                "repo_count": 1,
                "metric": "success_avg_run_s",
                "success_only": True,
            },
        },
        "success_rate": {
            "items": [
                {
                    "name": "pingcap/tiflash",
                    "total_build_count": 1,
                    "success_build_count": 0,
                    "success_rate_pct": 0.0,
                    "success_avg_run_s": None,
                    "value": 0.0,
                },
                {
                    "name": "pingcap/tidb",
                    "total_build_count": 6,
                    "success_build_count": 2,
                    "success_rate_pct": 33.33,
                    "success_avg_run_s": 525,
                    "value": 33.33,
                },
            ],
            "meta": {
                "repo": None,
                "branch": None,
                "job_name": None,
                "job_names": [],
                "cloud_phase": None,
                "issue_status": None,
                "start_date": "2026-04-10",
                "end_date": "2026-04-11",
                "granularity": "day",
                "cost_vendor": None,
                "cost_account_id": None,
                "cost_source": None,
                "repo_count": 2,
                "metric": "success_rate_pct",
            },
        },
    }
    build_count_breakdown = build_trend_all_body["build_count_breakdown_trend"]
    assert build_count_breakdown["repo"]["items"] == [
        {"name": "pingcap/tidb", "value": 6, "share_pct": 85.71},
        {"name": "pingcap/tiflash", "value": 1, "share_pct": 14.29},
    ]
    repo_series = {
        item["label"]: item["points"]
        for item in build_count_breakdown["repo"]["series"]
    }
    assert repo_series["pingcap/tidb"] == [["2026-04-10", 3], ["2026-04-11", 3]]
    assert repo_series["pingcap/tiflash"] == [["2026-04-10", 0], ["2026-04-11", 1]]
    assert build_count_breakdown["branch"]["items"] == [
        {"name": "master", "value": 5, "share_pct": 71.43},
        {"name": "main", "value": 1, "share_pct": 14.29},
        {"name": "release-8.5", "value": 1, "share_pct": 14.29},
    ]
    branch_series = {
        item["label"]: item["points"]
        for item in build_count_breakdown["branch"]["series"]
    }
    assert branch_series["master"] == [["2026-04-10", 3], ["2026-04-11", 2]]
    assert branch_series["main"] == [["2026-04-10", 0], ["2026-04-11", 1]]
    assert branch_series["release-8.5"] == [["2026-04-10", 0], ["2026-04-11", 1]]
    assert build_count_breakdown["author"]["items"] == [
        {"name": "alice", "value": 5, "share_pct": 71.43},
        {"name": "bob", "value": 1, "share_pct": 14.29},
        {"name": "carol", "value": 1, "share_pct": 14.29},
    ]
    author_series = {
        item["label"]: item["points"]
        for item in build_count_breakdown["author"]["series"]
    }
    assert author_series["alice"] == [["2026-04-10", 3], ["2026-04-11", 2]]
    assert author_series["bob"] == [["2026-04-10", 0], ["2026-04-11", 1]]
    assert author_series["carol"] == [["2026-04-10", 0], ["2026-04-11", 1]]
    cloud_repo_share = {
        item["cloud_phase"]: item for item in build_trend_all_body["cloud_repo_share"]["clouds"]
    }
    assert cloud_repo_share["GCP"]["total_builds"] == 4
    assert cloud_repo_share["GCP"]["items"] == [
        {
            "name": "pingcap/tidb",
            "value": 4,
            "share_pct": 100.0,
            "branches": [{"name": "master", "value": 4, "share_pct": 100.0}],
        }
    ]
    assert cloud_repo_share["TENCENT"]["total_builds"] == 3
    assert cloud_repo_share["TENCENT"]["items"] == [
        {
            "name": "pingcap/tidb",
            "value": 2,
            "share_pct": 66.67,
            "branches": [
                {"name": "main", "value": 1, "share_pct": 50.0},
                {"name": "master", "value": 1, "share_pct": 50.0},
            ],
        },
        {
            "name": "pingcap/tiflash",
            "value": 1,
            "share_pct": 33.33,
            "branches": [{"name": "release-8.5", "value": 1, "share_pct": 100.0}],
        },
    ]

    build_trend_repo_filtered = api_client.get(
        "/api/v1/pages/ci-status",
        params={
            "repo": "pingcap/tidb",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert build_trend_repo_filtered.status_code == 200
    build_trend_repo_filtered_body = build_trend_repo_filtered.json()
    cloud_repo_share_with_repo_filter = {
        item["cloud_phase"]: item
        for item in build_trend_repo_filtered_body["cloud_repo_share"]["clouds"]
    }
    assert cloud_repo_share_with_repo_filter["GCP"]["total_builds"] == 4
    assert cloud_repo_share_with_repo_filter["TENCENT"]["total_builds"] == 3
    assert [item["name"] for item in cloud_repo_share_with_repo_filter["TENCENT"]["items"]] == [
        "pingcap/tidb",
        "pingcap/tiflash",
    ]

    build_trend_cloud_filtered = api_client.get(
        "/api/v1/pages/ci-status",
        params={
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
            "cloud_phase": "GCP",
        },
    )
    assert build_trend_cloud_filtered.status_code == 200
    build_trend_cloud_filtered_body = build_trend_cloud_filtered.json()
    cloud_repo_share_with_cloud_filter = {
        item["cloud_phase"]: item
        for item in build_trend_cloud_filtered_body["cloud_repo_share"]["clouds"]
    }
    cloud_posture = {
        item["key"]
        for item in build_trend_cloud_filtered_body["cloud_posture_trend"]["series"]
        if any(value for _, value in item["points"])
    }
    assert cloud_posture == {"gcp_build_count"}

    assert cloud_repo_share_with_cloud_filter["GCP"]["total_builds"] == 4
    assert cloud_repo_share_with_cloud_filter["TENCENT"]["total_builds"] == 3

    flaky = api_client.get(
        "/api/v1/pages/flaky",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert flaky.status_code == 200
    flaky_body = flaky.json()
    assert flaky_body["top_jobs"]["meta"]["limit"] == 8
    assert flaky_body["distinct_flaky_case_counts"]["weeks"] == ["2026-04-06"]
    assert flaky_body["distinct_flaky_case_counts"]["rows"] == [
        {"branch": "master", "values": [2]}
    ]
    assert flaky_body["issue_filtered_weekly_trend"]["series"] == [
        {
            "key": "issue_filtered_flaky_rate_pct",
            "type": "line",
            "points": [["2026-04-06", 66.67]],
        }
    ]
    assert flaky_body["bucketed_flaky_rate"]["series"] == [
        {
            "key": "flaky_rate_pct",
            "label": "Flaky rate",
            "type": "line",
            "points": [["2026-04-06", 25.0]],
        }
    ]
    assert flaky_body["bucketed_flaky_rate"]["rows"] == [
        {
            "time": "2026-04-06",
            "flaky_rate_pct": 25.0,
            "time_to_time_pct": None,
        }
    ]
    assert flaky_body["bucketed_flaky_rate"]["meta"]["requested_granularity"] == "day"
    assert flaky_body["bucketed_flaky_rate"]["meta"]["effective_granularity"] == "week"
    assert flaky_body["issue_case_weekly_rates"]["rows"][0]["display_name"] == "[master] TestCaseAlpha"
    assert flaky_body["issue_case_weekly_rates"]["rows"][0]["cells"] == ["50.00% (1/2)"]
    assert flaky_body["issue_case_weekly_rates"]["rows"][1]["cells"] == ["100.00% (1/1)"]
    failure_series = {
        item["key"]: item
        for item in flaky_body["failure_category_trend"]["series"]
    }
    assert failure_series["FLAKY_TEST"]["points"] == [["2026-04-10", 2], ["2026-04-11", 1]]
    period_groups = {
        group["name"]: group["values"]
        for group in flaky_body["period_comparison"]["groups"]
    }
    assert period_groups["period_a"]["total_pr_count"] == 3
    assert period_groups["period_a"]["affected_pr_count"] == 2
    assert period_groups["period_a"]["affected_pr_rate_pct"] == 66.67

    flaky_with_open_issues = api_client.get(
        "/api/v1/pages/flaky",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "issue_status": "open",
            "start_date": "2026-04-10",
            "end_date": "2026-04-11",
        },
    )
    assert flaky_with_open_issues.status_code == 200
    flaky_with_open_issues_body = flaky_with_open_issues.json()
    assert [row["case_name"] for row in flaky_with_open_issues_body["issue_case_weekly_rates"]["rows"]] == [
        "TestCaseAlpha"
    ]
    assert flaky_with_open_issues_body["bucketed_flaky_rate"] == flaky_body["bucketed_flaky_rate"]
    assert flaky_with_open_issues_body["trend"] == flaky_body["trend"]
    assert flaky_with_open_issues_body["composition"] == flaky_body["composition"]
    assert flaky_with_open_issues_body["top_jobs"] == flaky_body["top_jobs"]
    assert flaky_with_open_issues_body["failure_category_share"] == flaky_body["failure_category_share"]
    assert flaky_with_open_issues_body["failure_category_trend"] == flaky_body["failure_category_trend"]
    assert flaky_with_open_issues_body["period_comparison"] == flaky_body["period_comparison"]


def test_repo_performance_rankings_only_include_configured_repos(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_build(
        sqlite_engine,
        source_prow_row_id=9_999,
        source_prow_job_id="unlisted-repo-job",
        repo_full_name="pingcap/other",
        target_branch="master",
        base_ref="master",
        job_name="unlisted-job",
        state="success",
        cloud_phase="GCP",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-04-11 12:00:00",
        run_seconds=99_999,
        total_seconds=99_999,
    )
    for index, repo in enumerate(("pingcap/ticse", "tidbcloud/cloud-storage-engine")):
        _insert_build(
            sqlite_engine,
            source_prow_row_id=10_000 + index,
            source_prow_job_id=f"cse-repo-job-{index}",
            repo_full_name=repo,
            target_branch="cloud-engine",
            base_ref="cloud-engine",
            job_name=f"{repo}/unit-test",
            state="success",
            cloud_phase="GCP",
            is_flaky=0,
            is_retry_loop=0,
            failure_category=None,
            start_time="2026-04-11 12:00:00",
            run_seconds=100,
            total_seconds=100,
        )

    response = api_client.get(
        "/api/v1/pages/ci-status",
        params={"start_date": "2026-04-10", "end_date": "2026-04-11"},
    )
    assert response.status_code == 200
    rankings = response.json()["repo_performance_rankings"]
    ranking_repos = {
        item["name"]
        for ranking in rankings.values()
        for item in ranking["items"]
    }

    assert "pingcap/other" not in ranking_repos
    assert "tidbcloud/cloud-storage-engine" not in ranking_repos
    assert "pingcap/ticse" in ranking_repos
    for ranking in rankings.values():
        cse = next(item for item in ranking["items"] if item["name"] == "pingcap/ticse")
        assert cse["total_build_count"] == 1
    assert ranking_repos <= {
        "pingcap/docs",
        "pingcap/ticdc",
        "pingcap/tidb",
        "pingcap/tiflash",
        "pingcap/tiflow",
        "pingcap/ticse",
        "tikv/pd",
        "tikv/tikv",
    }


def test_cost_page_route(sqlite_engine, api_client: TestClient) -> None:
    _insert_roster_group(
        sqlite_engine,
        group_id=100,
        lark_group_id="eng",
        name="Engineering Group",
        path="/100/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=110,
        lark_group_id="database",
        name="Database",
        parent_id=100,
        path="/100/110/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=111,
        lark_group_id="tidb",
        name="TiDB",
        parent_id=110,
        path="/100/110/111/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=120,
        lark_group_id="infra",
        name="Infra",
        parent_id=100,
        path="/100/120/",
    )

    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=111,
        net_cost=10,
        effective_cost=12,
        list_cost=15,
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-07",
        repo="tidb",
        group_id=110,
        net_cost=20,
        effective_cost=22,
        list_cost=25,
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-13",
        repo="tiflash",
        group_id=120,
        net_cost=30,
        effective_cost=32,
        list_cost=35,
    )

    response = api_client.get(
        "/api/v1/pages/cost",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "granularity": "week",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["scope"]["granularity"] == "week"
    assert body["cost_trend"]["meta"]["summary"]["net_cost"] == 60.0
    assert body["cost_trend"]["meta"]["summary"]["matched_resource_pct"] == 100.0
    assert body["cost_trend"]["meta"]["summary"]["matched_resource_cost"] == 75.0
    assert body["cost_trend"]["meta"]["summary"]["total_resource_cost"] == 75.0
    trend_series = {series["key"]: series["points"] for series in body["cost_trend"]["series"]}
    assert trend_series["net_cost"] == [
        ["2026-03-30", 0.0],
        ["2026-04-06", 30.0],
        ["2026-04-13", 30.0],
        ["2026-04-20", 0.0],
        ["2026-04-27", 0.0],
    ]

    stack = body["repo_group_stack"]
    assert [item["name"] for item in stack["items"]] == [
        "tidb",
        "tiflash",
    ]
    stack_series = {series["label"]: series["points"] for series in stack["series"]}
    assert stack_series["tidb"] == [
        ["2026-03-30", 0.0],
        ["2026-04-06", 40.0],
        ["2026-04-13", 0.0],
        ["2026-04-20", 0.0],
        ["2026-04-27", 0.0],
    ]
    assert stack_series["tiflash"] == [
        ["2026-03-30", 0.0],
        ["2026-04-06", 0.0],
        ["2026-04-13", 35.0],
        ["2026-04-20", 0.0],
        ["2026-04-27", 0.0],
    ]

    engineering_share = body["engineering_group_share"]
    level1 = {item["name"]: item for item in engineering_share["level1"]["items"]}
    assert level1["Database"]["value"] == 40.0
    assert level1["Infra"]["value"] == 35.0
    assert level1["Database"]["share_pct"] == 53.33
    level2 = {item["name"]: item for item in engineering_share["level2"]["items"]}
    assert level2["TiDB"]["value"] == 15.0


def test_cost_trend_summary_uses_matched_status_for_owner_email(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=30,
        effective_cost=35,
        list_cost=40,
        owner="alice@example.com",
        attribution_key="owner_email:alice@example.com",
        attribution_source="owner_email",
        attribution_status="matched",
        employee_id=None,
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-07",
        repo="tidb",
        group_id=110,
        net_cost=20,
        effective_cost=25,
        list_cost=60,
        owner="unmatched-author",
        attribution_key="author:unmatched-author",
        attribution_source="author_label",
        attribution_status="unmatched",
        employee_id=1,
    )

    response = api_client.get(
        "/api/v1/pages/cost-trend",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "granularity": "week",
        },
    )

    assert response.status_code == 200
    summary = response.json()["meta"]["summary"]
    assert summary["matched_resource_pct"] == 40.0
    assert summary["matched_resource_cost"] == 40.0
    assert summary["total_resource_cost"] == 100.0


def test_cost_share_route_limits_dimension_values_with_others(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    for index in range(9):
        _insert_cost_attribution(
            sqlite_engine,
            usage_date="2026-04-06",
            repo=f"repo-{index}",
            group_id=110,
            net_cost=index + 1,
            list_cost=index + 1,
            owner=f"owner-{index}",
            project=f"project-{index % 2}",
            service_exec_id=f"exec-{index % 3}",
            dimension_hash=f"owner-share-{index}",
        )

    response = api_client.get(
        "/api/v1/pages/cost-share",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "dimension": "owner",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["meta"]["dimension"] == "owner"
    assert body["meta"]["limit"] == 8
    assert body["meta"]["total_list_cost"] == 45.0
    assert len(body["items"]) == 8
    assert [item["name"] for item in body["items"][:2]] == ["owner-8", "owner-7"]
    assert body["items"][-1] == {
        "name": "Others",
        "value": 3.0,
        "share_pct": 6.67,
        "interactive": False,
    }

    project_response = api_client.get(
        "/api/v1/pages/cost-share",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "dimension": "project",
        },
    )
    assert project_response.status_code == 200
    assert [item["name"] for item in project_response.json()["items"]] == [
        "project-0",
        "project-1",
    ]

    exec_response = api_client.get(
        "/api/v1/pages/cost-share",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "dimension": "service_exec_id",
        },
    )
    assert exec_response.status_code == 200
    assert [item["name"] for item in exec_response.json()["items"]] == [
        "exec-2",
        "exec-1",
        "exec-0",
    ]

    stack_response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "group_by": "project",
        },
    )
    assert stack_response.status_code == 200
    assert [item["name"] for item in stack_response.json()["items"]] == [
        "project-0",
        "project-1",
    ]

    team_response = api_client.get(
        "/api/v1/pages/cost-share",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "dimension": "team",
        },
    )
    assert team_response.status_code == 200
    assert team_response.json()["items"] == [
        {"name": "(no team)", "value": 45.0, "share_pct": 100.0, "interactive": False}
    ]


def test_cost_owner_dimensions_do_not_fallback_to_author(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        author="fake-author",
        owner=None,
        list_cost=10,
        net_cost=10,
        dimension_hash="owner-no-author-fallback",
    )

    share_response = api_client.get(
        "/api/v1/pages/cost-share",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "dimension": "owner",
        },
    )

    assert share_response.status_code == 200
    assert share_response.json()["items"] == [
        {"name": "(no owner)", "value": 10.0, "share_pct": 100.0, "interactive": False}
    ]

    stack_response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "granularity": "week",
            "group_by": "owner",
        },
    )

    assert stack_response.status_code == 200
    body = stack_response.json()
    assert body["items"] == [{"name": "(no owner)", "value": 10.0}]
    assert body["series"][0]["key"] == "owner__no_owner"
    assert body["series"][0]["label"] == "(no owner)"


@pytest.mark.parametrize("granularity", ["day", "month"])
@pytest.mark.parametrize("second_date", ["2026-11-30", "2026-12-01"])
def test_cost_region_routes_merge_azure_aliases_before_aggregation(
    sqlite_engine, api_client: TestClient, granularity: str, second_date: str,
) -> None:
    for index, (usage_date, region, amount) in enumerate([
        ("2026-11-30", "US West 3", 100), (second_date, "westus3", 200),
        ("2026-11-30", "US East 2", 50), (second_date, "eastus2", 80),
    ]):
        _insert_cost_attribution(
            sqlite_engine, usage_date=usage_date, vendor="azure",
            account_id=f"subscription-{index % 2}", repo="tidb", group_id=110,
            region=region, list_cost=amount, net_cost=1, dimension_hash=f"azure-region-{index}",
        )
    params = {
        "start_date": "2026-11-30", "end_date": second_date, "granularity": granularity,
    }
    stack = api_client.get("/api/v1/pages/cost-repo-group-stack", params={
        **params, "group_by": "region",
    })
    assert stack.status_code == 200
    assert stack.json()["items"] == [
        {"name": "westus3", "value": 300.0}, {"name": "eastus2", "value": 130.0},
    ]
    first_bucket = "2026-11-30" if granularity == "day" else "2026-11-01"
    points = (
        [[[first_bucket, 300.0]], [[first_bucket, 130.0]]]
        if second_date == "2026-11-30" else
        [[[first_bucket, 100.0], ["2026-12-01", 200.0]],
         [[first_bucket, 50.0], ["2026-12-01", 80.0]]]
    )
    assert stack.json()["series"] == [
        {"key": "region__0", "label": "westus3", "type": "bar", "points": points[0]},
        {"key": "region__1", "label": "eastus2", "type": "bar", "points": points[1]},
    ]
    share = api_client.get("/api/v1/pages/cost-share", params={**params, "dimension": "region"})
    assert share.status_code == 200
    assert share.json()["items"] == [
        {"name": "westus3", "value": 300.0, "share_pct": 69.77, "interactive": False},
        {"name": "eastus2", "value": 130.0, "share_pct": 30.23, "interactive": False},
    ]
    assert share.json()["meta"]["total_list_cost"] == 430.0


@pytest.mark.parametrize("vendor,region,expected", [
    ("azure", "JA East", "japaneast"), ("azure", "US West 2", "westus2"),
    ("aws", "US West 3", "US West 3"), ("gcp", "US East 2", "US East 2"),
    ("tencent", "JA East", "JA East"), ("aws", "US West 2", "US West 2"),
] + [("azure", region, region or "(no region)") for region in (
    "westus3", "eastus2", "japaneast", "westus2", "global", "unknown", "US West 4",
    "us west 3", "ÚS West 3", "US West 3 ", " US West 3", None, "",
)] + [(vendor, "US West 3", "US West 3") for vendor in ("AZURE", "ázure", "azure ")])
def test_cost_region_routes_only_map_known_azure_aliases(
    sqlite_engine, api_client: TestClient, vendor: str, region: str | None, expected: str,
) -> None:
    _insert_cost_attribution(
        sqlite_engine, usage_date="2026-11-30", vendor=vendor,
        account_id="arbitrary-subscription", repo="tidb", group_id=110,
        region=region, list_cost=10, net_cost=1,
    )
    for endpoint, dimension_param in (
        ("cost-share", "dimension"), ("cost-repo-group-stack", "group_by"),
    ):
        response = api_client.get(f"/api/v1/pages/{endpoint}", params={
            "start_date": "2026-11-30", "end_date": "2026-11-30",
            "granularity": "day", dimension_param: "region",
        })
        assert response.status_code == 200
        assert [(item["name"], item["value"]) for item in response.json()["items"]] == [
            (expected, 10.0)
        ]


def test_cost_region_routes_merge_before_rounding_and_keep_negative_costs(
    sqlite_engine, api_client: TestClient,
) -> None:
    for index, (region, amount) in enumerate([
        ("US West 3", 0.004), ("westus3", 0.004),
        ("JA East", 10.004), ("japaneast", -2), ("refund-only", -3),
    ]):
        _insert_cost_attribution(
            sqlite_engine, usage_date="2026-11-30", vendor="azure", repo="tidb", group_id=110,
            region=region, list_cost=amount, net_cost=1, dimension_hash=f"precision-region-{index}",
        )
    params = {"start_date": "2026-11-30", "end_date": "2026-11-30", "granularity": "day"}
    stack = api_client.get("/api/v1/pages/cost-repo-group-stack", params={
        **params, "group_by": "region",
    })
    assert stack.status_code == 200
    assert stack.json()["items"] == [
        {"name": "japaneast", "value": 8.0}, {"name": "westus3", "value": 0.01},
        {"name": "refund-only", "value": -3.0},
    ]
    share = api_client.get("/api/v1/pages/cost-share", params={**params, "dimension": "region"})
    assert share.status_code == 200
    assert share.json()["items"] == [
        {"name": "japaneast", "value": 8.0, "share_pct": 99.88, "interactive": False},
        {"name": "westus3", "value": 0.01, "share_pct": 0.12, "interactive": False},
    ]
    assert share.json()["meta"]["total_list_cost"] == 8.01


def test_cost_share_route_keeps_nonzero_low_share_regions_unhighlighted(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=100,
        list_cost=100,
        region="us-east-1",
        dimension_hash="region-us-east-1",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=0.5,
        list_cost=0.5,
        region="ap-south-1",
        dimension_hash="region-ap-south-1",
    )

    response = api_client.get(
        "/api/v1/pages/cost-share",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "dimension": "region",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["meta"]["dimension"] == "region"
    assert body["items"] == [
        {"name": "us-east-1", "value": 100.0, "share_pct": 99.5, "interactive": False},
        {"name": "ap-south-1", "value": 0.5, "share_pct": 0.5, "interactive": False},
    ]

    stack_response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "granularity": "week",
            "group_by": "region",
        },
    )

    assert stack_response.status_code == 200
    stack_body = stack_response.json()
    assert stack_body["meta"]["group_by"] == "region"
    assert stack_body["items"] == [
        {"name": "us-east-1", "value": 100.0},
        {"name": "ap-south-1", "value": 0.5},
    ]


def test_cost_share_route_omits_regions_displayed_as_zero_pct(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=100,
        list_cost=100,
        region="us-east-1",
        dimension_hash="region-us-east-1",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=0.01,
        list_cost=0.01,
        region="ap-south-1",
        dimension_hash="region-ap-south-1",
    )

    response = api_client.get(
        "/api/v1/pages/cost-share",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "dimension": "region",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["items"] == [
        {"name": "us-east-1", "value": 100.0, "share_pct": 99.99, "interactive": False}
    ]
    assert body["meta"]["total_list_cost"] == 100.01


def test_cost_share_route_normalizes_aws_service_names(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=70,
        list_cost=70,
        vendor="aws",
        account_id="296171618728",
        service_name="AmazonEC2",
        sku_name="EBS:VolumeUsage.gp3",
        dimension_hash="aws-ebs",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=30,
        list_cost=30,
        vendor="aws",
        account_id="296171618728",
        service_name="AmazonEC2",
        sku_name="BoxUsage:m6i.large",
        dimension_hash="aws-ec2",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=10,
        list_cost=10,
        vendor="aws",
        account_id="296171618728",
        service_name="AmazonS3",
        sku_name="TimedStorage-ByteHrs",
        dimension_hash="aws-s3",
    )

    response = api_client.get(
        "/api/v1/pages/cost-share",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "cost_source": "aws:296171618728",
            "dimension": "service",
        },
    )

    assert response.status_code == 200
    assert response.json()["items"] == [
        {"name": "EBS", "value": 70.0, "share_pct": 63.64, "interactive": False},
        {"name": "EC2", "value": 30.0, "share_pct": 27.27, "interactive": False},
        {"name": "S3", "value": 10.0, "share_pct": 9.09, "interactive": False},
    ]


def test_cost_share_route_groups_by_cost_driver(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=70,
        list_cost=70,
        cost_driver_key="compute",
        dimension_hash="driver-compute",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=20,
        list_cost=20,
        cost_driver_key="nat",
        dimension_hash="driver-nat",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=10,
        list_cost=10,
        cost_driver_key=None,
        dimension_hash="driver-other",
    )

    share_response = api_client.get(
        "/api/v1/pages/cost-share",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "dimension": "cost_driver",
        },
    )

    assert share_response.status_code == 200
    assert share_response.json()["items"] == [
        {"name": "Compute", "value": 70.0, "share_pct": 70.0, "interactive": False},
        {"name": "NAT", "value": 20.0, "share_pct": 20.0, "interactive": False},
        {"name": "Other", "value": 10.0, "share_pct": 10.0, "interactive": False},
    ]

    stack_response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "group_by": "cost_driver",
        },
    )

    assert stack_response.status_code == 200
    stack_body = stack_response.json()
    assert stack_body["meta"]["group_by"] == "cost_driver"
    assert [item["name"] for item in stack_body["items"]] == ["Compute", "NAT", "Other"]
    assert stack_body["series"][2]["key"] == "cost_driver__other"


def test_tencent_sku_breakdown_uses_console_product_name(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="ee-apps",
        group_id=110,
        net_cost=70,
        list_cost=70,
        vendor="tencent",
        account_id="100050658403",
        service_name="容器服务 TKE",
        sku_name="原生节点 SA9 / CPU",
        usage_type="按量计费小时结",
        dimension_hash="tencent-tke",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="ee-apps",
        group_id=110,
        net_cost=30,
        list_cost=30,
        vendor="tencent",
        account_id="100050658403",
        service_name="云硬盘CBS",
        sku_name="增强型 SSD 云硬盘 / 存储空间",
        usage_type="按量计费小时结",
        dimension_hash="tencent-cbs",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="ee-apps",
        group_id=110,
        net_cost=10,
        list_cost=10,
        vendor="tencent",
        account_id="100050658403",
        service_name="",
        sku_name="原生节点 S9 / CPU",
        usage_type="按量计费小时结",
        dimension_hash="tencent-no-product",
    )
    params = {
        "start_date": "2026-04-01",
        "end_date": "2026-04-30",
        "cost_source": "tencent:100050658403",
    }

    share_response = api_client.get(
        "/api/v1/pages/cost-share",
        params={**params, "dimension": "sku"},
    )

    assert share_response.status_code == 200
    assert share_response.json()["items"] == [
        {"name": "容器服务 TKE", "value": 70.0, "share_pct": 63.64, "interactive": False},
        {"name": "云硬盘CBS", "value": 30.0, "share_pct": 27.27, "interactive": False},
        {"name": "原生节点 S9 / CPU", "value": 10.0, "share_pct": 9.09, "interactive": False},
    ]

    stack_response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={**params, "group_by": "sku"},
    )

    assert stack_response.status_code == 200
    assert [item["name"] for item in stack_response.json()["items"]] == [
        "容器服务 TKE",
        "云硬盘CBS",
        "原生节点 S9 / CPU",
    ]


def test_cost_breakdown_drilldown_filters_sku_class_to_skus(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=70,
        list_cost=70,
        vendor="aws",
        service_name="Compute Engine",
        sku_name="BB8UJWJ4XPFJB95G",
        usage_type="USW2-EBS:VolumeUsage.gp3",
        cost_driver_key="block_storage",
        dimension_hash="drilldown-balanced-pd",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=30,
        list_cost=30,
        vendor="aws",
        service_name="Compute Engine",
        sku_name="F7C7QF7Y2XAMPLE",
        usage_type="USW2-EBS:VolumeP-IOPS.gp3",
        cost_driver_key="block_storage",
        dimension_hash="drilldown-ssd-pd",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=50,
        list_cost=50,
        vendor="aws",
        service_name="Compute Engine",
        sku_name="SWX7SS3HHS4X3MPP",
        usage_type="USW2-BoxUsage:c8g.2xlarge",
        cost_driver_key="compute",
        dimension_hash="drilldown-n2-core",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=110,
        net_cost=20,
        list_cost=20,
        vendor="aws",
        service_name="Compute Engine",
        sku_name="5H983DFRNE5969S5",
        usage_type="USW2-BoxUsage:m8g.2xlarge",
        cost_driver_key="compute",
        dimension_hash="drilldown-m8g-core",
    )
    params = {
        "start_date": "2026-04-01",
        "end_date": "2026-04-30",
        "drilldown_group": "cost_driver",
        "drilldown_value": "Block storage",
    }

    share_response = api_client.get(
        "/api/v1/pages/cost-share",
        params={**params, "dimension": "sku"},
    )

    assert share_response.status_code == 200
    share_body = share_response.json()
    assert share_body["meta"]["dimension"] == "sku"
    assert share_body["meta"]["drilldown_group"] == "cost_driver"
    assert share_body["meta"]["drilldown_value"] == "Block storage"
    assert share_body["meta"]["total_list_cost"] == 100.0
    assert share_body["items"] == [
        {"name": "USW2-EBS:VolumeUsage.gp3", "value": 70.0, "share_pct": 70.0, "interactive": False},
        {"name": "USW2-EBS:VolumeP-IOPS.gp3", "value": 30.0, "share_pct": 30.0, "interactive": False},
    ]

    stack_response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={**params, "group_by": "sku"},
    )

    assert stack_response.status_code == 200
    stack_body = stack_response.json()
    assert stack_body["meta"]["group_by"] == "sku"
    assert stack_body["meta"]["drilldown_group"] == "cost_driver"
    assert stack_body["meta"]["drilldown_value"] == "Block storage"
    assert [item["name"] for item in stack_body["items"]] == [
        "USW2-EBS:VolumeUsage.gp3",
        "USW2-EBS:VolumeP-IOPS.gp3",
    ]
    assert [series["label"] for series in stack_body["series"]] == [
        "USW2-EBS:VolumeUsage.gp3",
        "USW2-EBS:VolumeP-IOPS.gp3",
    ]

    compute_share_response = api_client.get(
        "/api/v1/pages/cost-share",
        params={
            **params,
            "dimension": "sku",
            "drilldown_value": "Compute",
        },
    )
    assert compute_share_response.status_code == 200
    assert compute_share_response.json()["items"] == [
        {"name": "c8g.2xlarge", "value": 50.0, "share_pct": 71.43, "interactive": False},
        {"name": "m8g.2xlarge", "value": 20.0, "share_pct": 28.57, "interactive": False},
    ]


def test_cost_breakdown_drilldown_filters_team_to_owners(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_roster_group(
        sqlite_engine,
        group_id=100,
        lark_group_id="eng",
        name="Engineering Group",
        path="/100/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=110,
        lark_group_id="database",
        name="Database",
        parent_id=100,
        path="/100/110/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=111,
        lark_group_id="tidb",
        name="TiDB",
        parent_id=110,
        path="/100/110/111/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=112,
        lark_group_id="tikv",
        name="TiKV",
        parent_id=110,
        path="/100/110/112/",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=111,
        net_cost=60,
        list_cost=60,
        owner="alice",
        dimension_hash="drilldown-tidb-alice",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tidb",
        group_id=111,
        net_cost=20,
        list_cost=20,
        owner="carol",
        dimension_hash="drilldown-tidb-carol",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-06",
        repo="tikv",
        group_id=112,
        net_cost=40,
        list_cost=40,
        owner="bob",
        dimension_hash="drilldown-tikv-bob",
    )
    params = {
        "start_date": "2026-04-01",
        "end_date": "2026-04-30",
        "drilldown_group": "team",
        "drilldown_value": "TiDB",
    }

    share_response = api_client.get(
        "/api/v1/pages/cost-share",
        params={**params, "dimension": "owner"},
    )

    assert share_response.status_code == 200
    share_body = share_response.json()
    assert share_body["meta"]["dimension"] == "owner"
    assert share_body["meta"]["drilldown_group"] == "team"
    assert share_body["meta"]["drilldown_value"] == "TiDB"
    assert share_body["meta"]["total_list_cost"] == 80.0
    assert share_body["items"] == [
        {"name": "alice", "value": 60.0, "share_pct": 75.0, "interactive": False},
        {"name": "carol", "value": 20.0, "share_pct": 25.0, "interactive": False},
    ]

    stack_response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={**params, "group_by": "owner"},
    )

    assert stack_response.status_code == 200
    stack_body = stack_response.json()
    assert stack_body["meta"]["group_by"] == "owner"
    assert stack_body["meta"]["drilldown_group"] == "team"
    assert stack_body["meta"]["drilldown_value"] == "TiDB"
    assert [item["name"] for item in stack_body["items"]] == ["alice", "carol"]
    assert [series["label"] for series in stack_body["series"]] == ["alice", "carol"]

    trend_response = api_client.get(
        "/api/v1/pages/cost-trend",
        params=params,
    )
    assert trend_response.status_code == 200
    trend_body = trend_response.json()
    assert trend_body["meta"]["drilldown_group"] == "team"
    assert trend_body["meta"]["drilldown_value"] == "TiDB"
    assert trend_body["meta"]["summary"]["net_cost"] == 80.0
    assert ["2026-04-06", 80.0] in trend_body["series"][1]["points"]

    invalid_drilldown_response = api_client.get(
        "/api/v1/pages/cost-share",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "dimension": "team",
            "drilldown_group": "team",
            "drilldown_value": "TiDB",
        },
    )
    assert invalid_drilldown_response.status_code == 400


def test_cost_page_supporting_routes(sqlite_engine, api_client: TestClient) -> None:
    _insert_roster_group(
        sqlite_engine,
        group_id=100,
        lark_group_id="eng",
        name="Engineering Group",
        path="/100/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=110,
        lark_group_id="database",
        name="Database",
        parent_id=100,
        path="/100/110/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=111,
        lark_group_id="tidb",
        name="TiDB",
        parent_id=110,
        path="/100/110/111/",
    )

    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        repo="",
        group_id=111,
        net_cost=8,
        effective_cost=9,
        list_cost=10,
    )

    params = {
        "start_date": "2026-05-01",
        "end_date": "2026-05-31",
        "granularity": "week",
    }

    trend_response = api_client.get("/api/v1/pages/cost-trend", params=params)
    assert trend_response.status_code == 200
    trend_body = trend_response.json()
    assert trend_body["meta"]["granularity"] == "week"
    assert trend_body["meta"]["summary"]["list_cost"] == 10.0
    assert trend_body["meta"]["summary"]["net_cost"] == 8.0
    trend_series = {series["key"]: series["points"] for series in trend_body["series"]}
    assert trend_series["list_cost"] == [
        ["2026-04-27", 10.0],
        ["2026-05-04", 0.0],
        ["2026-05-11", 0.0],
        ["2026-05-18", 0.0],
        ["2026-05-25", 0.0],
    ]

    stack_response = api_client.get("/api/v1/pages/cost-repo-group-stack", params=params)
    assert stack_response.status_code == 200
    stack_body = stack_response.json()
    assert stack_body["meta"]["granularity"] == "week"
    assert stack_body["meta"]["group_by"] == "repo"
    assert stack_body["items"] == [{"name": "(no repo)", "value": 10.0}]
    assert stack_body["series"] == [
        {
            "key": "repo__no_repo",
            "label": "(no repo)",
            "type": "bar",
            "points": [
                ["2026-04-27", 10.0],
                ["2026-05-04", 0.0],
                ["2026-05-11", 0.0],
                ["2026-05-18", 0.0],
                ["2026-05-25", 0.0],
            ],
        }
    ]

    author_stack_response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={**params, "group_by": "author"},
    )
    assert author_stack_response.status_code == 200
    author_stack_body = author_stack_response.json()
    assert author_stack_body["meta"]["group_by"] == "author"
    assert author_stack_body["items"] == [{"name": "alice", "value": 10.0}]
    assert author_stack_body["series"][0]["key"] == "author__0"
    assert author_stack_body["series"][0]["label"] == "alice"
    assert author_stack_body["series"][0]["points"] == [
        ["2026-04-27", 10.0],
        ["2026-05-04", 0.0],
        ["2026-05-11", 0.0],
        ["2026-05-18", 0.0],
        ["2026-05-25", 0.0],
    ]

    team_stack_response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={**params, "group_by": "team"},
    )
    assert team_stack_response.status_code == 200
    team_stack_body = team_stack_response.json()
    assert team_stack_body["meta"]["group_by"] == "team"
    assert team_stack_body["items"] == [{"name": "TiDB", "value": 10.0}]
    assert team_stack_body["series"][0]["key"] == "team__0"
    assert team_stack_body["series"][0]["label"] == "TiDB"
    assert team_stack_body["series"][0]["points"] == [
        ["2026-04-27", 10.0],
        ["2026-05-04", 0.0],
        ["2026-05-11", 0.0],
        ["2026-05-18", 0.0],
        ["2026-05-25", 0.0],
    ]

    branch_stack_response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={**params, "group_by": "target_branch"},
    )
    assert branch_stack_response.status_code == 200
    branch_stack_body = branch_stack_response.json()
    assert branch_stack_body["meta"]["group_by"] == "target_branch"
    assert branch_stack_body["items"] == [{"name": "(no target branch)", "value": 10.0}]
    assert branch_stack_body["series"][0]["key"] == "target_branch__no_target_branch"

    service_stack_response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={**params, "group_by": "service"},
    )
    assert service_stack_response.status_code == 200
    service_stack_body = service_stack_response.json()
    assert service_stack_body["meta"]["group_by"] == "service"
    assert service_stack_body["items"] == [{"name": "Compute Engine", "value": 10.0}]
    assert service_stack_body["series"][0]["key"] == "service__0"
    assert service_stack_body["series"][0]["label"] == "Compute Engine"
    assert service_stack_body["series"][0]["points"] == [
        ["2026-04-27", 10.0],
        ["2026-05-04", 0.0],
        ["2026-05-11", 0.0],
        ["2026-05-18", 0.0],
        ["2026-05-25", 0.0],
    ]

    share_response = api_client.get("/api/v1/pages/cost-engineering-group-share", params=params)
    assert share_response.status_code == 200
    share_body = share_response.json()
    assert share_body["level1"]["meta"]["granularity"] == "week"
    assert share_body["level1"]["items"] == [
        {
            "name": "Database",
            "value": 10.0,
            "share_pct": 100.0,
            "interactive": False,
        }
    ]
    assert share_body["level2"]["items"] == [
        {
            "name": "TiDB",
            "value": 10.0,
            "share_pct": 100.0,
            "interactive": False,
        }
    ]


def test_cost_page_routes_support_daily_buckets_with_zero_gaps(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        repo="tidb",
        group_id=111,
        net_cost=8,
        list_cost=10,
        dimension_hash="daily-tidb",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-04",
        repo="tiflash",
        group_id=120,
        net_cost=16,
        list_cost=20,
        dimension_hash="daily-tiflash",
    )
    params = {
        "start_date": "2026-05-01",
        "end_date": "2026-05-05",
        "granularity": "day",
    }

    trend_response = api_client.get("/api/v1/pages/cost-trend", params=params)
    stack_response = api_client.get("/api/v1/pages/cost-repo-group-stack", params=params)

    assert trend_response.status_code == 200
    assert stack_response.status_code == 200
    trend_body = trend_response.json()
    assert trend_body["meta"]["granularity"] == "day"
    trend_series = {series["key"]: series["points"] for series in trend_body["series"]}
    assert trend_series["list_cost"] == [
        ["2026-05-01", 0.0],
        ["2026-05-02", 10.0],
        ["2026-05-03", 0.0],
        ["2026-05-04", 20.0],
        ["2026-05-05", 0.0],
    ]
    stack_body = stack_response.json()
    assert stack_body["meta"]["granularity"] == "day"
    stack_series = {series["label"]: series["points"] for series in stack_body["series"]}
    assert stack_series["tidb"] == [
        ["2026-05-01", 0.0],
        ["2026-05-02", 10.0],
        ["2026-05-03", 0.0],
        ["2026-05-04", 0.0],
        ["2026-05-05", 0.0],
    ]
    assert stack_series["tiflash"] == [
        ["2026-05-01", 0.0],
        ["2026-05-02", 0.0],
        ["2026-05-03", 0.0],
        ["2026-05-04", 20.0],
        ["2026-05-05", 0.0],
    ]


def test_cost_engineering_group_share_uses_one_attribution_scan_and_keeps_direct_l1_cost(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_roster_group(
        sqlite_engine,
        group_id=100,
        lark_group_id="eng",
        name="Engineering Group",
        path="/100/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=110,
        lark_group_id="database",
        name="Database",
        parent_id=100,
        path="/100/110/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=111,
        lark_group_id="tidb",
        name="TiDB",
        parent_id=110,
        path="/100/110/111/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=112,
        lark_group_id="tikv",
        name="TiKV",
        parent_id=110,
        path="/100/110/112/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=120,
        lark_group_id="infra",
        name="Infra",
        parent_id=100,
        path="/100/120/",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        repo="database-direct",
        group_id=110,
        net_cost=20,
        list_cost=20,
        dimension_hash="engineering-direct-l1",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        repo="tidb",
        group_id=111,
        net_cost=10,
        list_cost=10,
        dimension_hash="engineering-tidb",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        repo="tikv",
        group_id=112,
        net_cost=5,
        list_cost=5,
        dimension_hash="engineering-tikv",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        repo="infra",
        group_id=120,
        net_cost=7,
        list_cost=7,
        dimension_hash="engineering-infra",
    )

    attribution_reads: list[str] = []

    def record_attribution_read(_conn, _cursor, statement, _parameters, _context, _executemany):
        if "cost_attribution_daily" in statement.lower():
            attribution_reads.append(statement)

    event.listen(sqlite_engine, "before_cursor_execute", record_attribution_read)
    try:
        response = api_client.get(
            "/api/v1/pages/cost-engineering-group-share",
            params={"start_date": "2026-05-01", "end_date": "2026-05-31"},
        )
    finally:
        event.remove(sqlite_engine, "before_cursor_execute", record_attribution_read)

    assert response.status_code == 200
    body = response.json()
    assert len(attribution_reads) == 1
    assert body["level1"]["items"] == [
        {"name": "Database", "value": 35.0, "share_pct": 83.33, "interactive": False},
        {"name": "Infra", "value": 7.0, "share_pct": 16.67, "interactive": False},
    ]
    assert body["level2"]["items"] == [
        {"name": "TiDB", "value": 10.0, "share_pct": 66.67, "interactive": False},
        {"name": "TiKV", "value": 5.0, "share_pct": 33.33, "interactive": False},
    ]


def test_cost_routes_filter_by_target_branch(sqlite_engine, api_client: TestClient) -> None:
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        repo="tidb",
        group_id=111,
        target_branch="master",
        net_cost=8,
        list_cost=10,
        dimension_hash="master-cost",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        repo="tidb",
        group_id=111,
        target_branch="release-8.5",
        net_cost=80,
        list_cost=100,
        dimension_hash="release-cost",
    )

    params = {
        "start_date": "2026-05-01",
        "end_date": "2026-05-31",
        "branch": "master",
    }
    trend_response = api_client.get("/api/v1/pages/cost-trend", params=params)
    assert trend_response.status_code == 200
    trend_body = trend_response.json()
    assert trend_body["meta"]["branch"] == "master"
    assert trend_body["meta"]["summary"]["list_cost"] == 10.0
    assert trend_body["meta"]["summary"]["net_cost"] == 8.0

    stack_response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={**params, "group_by": "target_branch"},
    )
    assert stack_response.status_code == 200
    stack_body = stack_response.json()
    assert stack_body["items"] == [{"name": "master", "value": 10.0}]


def test_cost_routes_use_billing_report_list_cost(sqlite_engine, api_client: TestClient) -> None:
    _insert_roster_group(
        sqlite_engine,
        group_id=100,
        lark_group_id="eng",
        name="Engineering Group",
        path="/100/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=110,
        lark_group_id="database",
        name="Database",
        parent_id=100,
        path="/100/110/",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        repo="tidb",
        group_id=110,
        net_cost=8,
        list_cost=10,
        dimension_hash="normal-compute",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        repo="tidb",
        group_id=110,
        net_cost=0,
        list_cost=100,
        sku_name="Compute Flexible Committed Use Discounts - 3 Year",
        dimension_hash="cud-compute",
    )

    params = {
        "start_date": "2026-05-01",
        "end_date": "2026-05-31",
        "cost_source": "gcp:pingcap-testing-account",
    }
    trend_body = api_client.get("/api/v1/pages/cost-trend", params=params).json()
    trend_series = {series["key"]: series["points"] for series in trend_body["series"]}
    assert trend_body["meta"]["summary"]["list_cost"] == 10.0
    assert trend_body["meta"]["summary"]["net_cost"] == 8.0
    assert trend_series["list_cost"] == [
        ["2026-04-27", 10.0],
        ["2026-05-04", 0.0],
        ["2026-05-11", 0.0],
        ["2026-05-18", 0.0],
        ["2026-05-25", 0.0],
    ]

    stack_body = api_client.get("/api/v1/pages/cost-repo-group-stack", params=params).json()
    assert stack_body["items"] == [{"name": "tidb", "value": 10.0}]

    share_body = api_client.get("/api/v1/pages/cost-engineering-group-share", params=params).json()
    assert share_body["level1"]["items"] == [
        {
            "name": "Database",
            "value": 10.0,
            "share_pct": 100.0,
            "interactive": False,
        }
    ]


def test_cost_source_filter_and_sources_route(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_if_budget_is_read(*_args: object, **_kwargs: object) -> None:
        pytest.fail("cost trend must not read the unfinished budget schema")

    monkeypatch.setattr(cost_queries, "_budget_targets_for_filters", fail_if_budget_is_read)
    _insert_cost_source(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        display_name="pingcap-testing-account",
        billing_account_id="01D088-8F9CF2-8AF1C6",
    )
    _insert_cost_source(
        sqlite_engine,
        vendor="gcp",
        account_id="qa-infra-dev",
        display_name="qa-infra-dev",
        billing_account_id="01D088-8F9CF2-8AF1C6",
    )
    _insert_cost_source(
        sqlite_engine,
        vendor="aws",
        account_id="946646677266",
        display_name="qa-infra-dev",
        billing_account_id="317766989874",
    )
    _insert_cost_source(
        sqlite_engine,
        vendor="gcp",
        account_id="disabled-project",
        display_name="disabled-project",
        is_active=0,
    )
    _insert_cost_budget(
        sqlite_engine,
        vendor="aws",
        account_id="946646677266",
        period_start_date="2026-01-01",
        period_end_date="2026-12-31",
        budget_amount=36000.0,
        budget_name="qa-infra-dev 2026",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=100,
        lark_group_id="eng",
        name="Engineering Group",
        path="/100/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=110,
        lark_group_id="database",
        name="Database",
        parent_id=100,
        path="/100/110/",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        vendor="gcp",
        account_id="pingcap-testing-account",
        repo="tidb",
        group_id=110,
        net_cost=8,
        effective_cost=9,
        list_cost=10,
        dimension_hash="gcp-main",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        vendor="gcp",
        account_id="qa-infra-dev",
        repo="tidb",
        group_id=110,
        net_cost=18,
        effective_cost=19,
        list_cost=20,
        dimension_hash="gcp-qa",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        vendor="aws",
        account_id="946646677266",
        repo="tidb",
        group_id=110,
        net_cost=28,
        effective_cost=29,
        list_cost=30,
        dimension_hash="aws-qa",
    )

    sources_response = api_client.get("/api/v1/pages/cost-sources")

    assert sources_response.status_code == 200
    assert sources_response.json()["items"] == [
        {
            "value": "aws:946646677266",
            "label": "aws / 946646677266",
            "vendor": "aws",
            "account_id": "946646677266",
            "display_name": "qa-infra-dev",
            "category": None,
        },
        {
            "value": "gcp:pingcap-testing-account",
            "label": "gcp / pingcap-testing-account",
            "vendor": "gcp",
            "account_id": "pingcap-testing-account",
            "display_name": "pingcap-testing-account",
            "category": None,
        },
        {
            "value": "gcp:qa-infra-dev",
            "label": "gcp / qa-infra-dev",
            "vendor": "gcp",
            "account_id": "qa-infra-dev",
            "display_name": "qa-infra-dev",
            "category": None,
        },
    ]

    trend_response = api_client.get(
        "/api/v1/pages/cost-trend",
        params={
            "start_date": "2026-05-01",
            "end_date": "2026-05-31",
            "granularity": "week",
            "cost_source": "aws:946646677266",
        },
    )

    assert trend_response.status_code == 200
    trend_body = trend_response.json()
    assert trend_body["meta"]["cost_vendor"] == "aws"
    assert trend_body["meta"]["cost_account_id"] == "946646677266"
    assert trend_body["meta"]["cost_source"] == "aws:946646677266"
    assert "budget_targets" not in trend_body["meta"]
    assert trend_body["meta"]["summary"]["list_cost"] == 30.0
    assert trend_body["meta"]["summary"]["net_cost"] == 28.0
    assert {series["key"]: series["points"] for series in trend_body["series"]}["list_cost"] == [
        ["2026-04-27", 30.0],
        ["2026-05-04", 0.0],
        ["2026-05-11", 0.0],
        ["2026-05-18", 0.0],
        ["2026-05-25", 0.0],
    ]


def test_cost_controls_filter_multi_accounts_and_all_cost_panels(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_roster_group(
        sqlite_engine,
        group_id=100,
        lark_group_id="eng",
        name="Engineering Group",
        path="/100/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=110,
        lark_group_id="database",
        name="Database",
        parent_id=100,
        path="/100/110/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=111,
        lark_group_id="tidb",
        name="TiDB",
        parent_id=110,
        path="/100/110/111/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=120,
        lark_group_id="infra",
        name="Infra",
        parent_id=100,
        path="/100/120/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=121,
        lark_group_id="tikv",
        name="TiKV",
        parent_id=120,
        path="/100/120/121/",
    )
    for vendor, account_id in (("aws", "qa"), ("gcp", "ci"), ("gcp", "other")):
        _insert_cost_source(sqlite_engine, vendor=vendor, account_id=account_id)
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        vendor="aws",
        account_id="qa",
        repo="tidb",
        group_id=111,
        owner="alice",
        project="alpha",
        list_cost=10,
        net_cost=10,
        dimension_hash="controls-qa-alice",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        vendor="gcp",
        account_id="ci",
        repo="tikv",
        group_id=121,
        owner="bob",
        project="beta",
        list_cost=20,
        net_cost=20,
        dimension_hash="controls-ci-bob",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-02",
        vendor="gcp",
        account_id="other",
        repo="other",
        group_id=121,
        owner="carol",
        project="gamma",
        list_cost=30,
        net_cost=30,
        dimension_hash="controls-other-carol",
    )

    params = {
        "start_date": "2026-05-01",
        "end_date": "2026-05-31",
        "cost_source": "aws:qa,gcp:ci",
        "owner_include": "alice,bob",
        "owner_exclude": "bob",
        "team_include": "TiDB",
        "project_include": "alpha,beta",
        "project_exclude": "beta",
    }
    trend = api_client.get("/api/v1/pages/cost-trend", params=params)
    share = api_client.get("/api/v1/pages/cost-share", params={**params, "dimension": "account"})
    stack = api_client.get("/api/v1/pages/cost-repo-group-stack", params={**params, "group_by": "account"})
    engineering = api_client.get("/api/v1/pages/cost-engineering-group-share", params=params)
    filter_values = api_client.get(
        "/api/v1/pages/cost-filter-values",
        params={key: value for key, value in params.items() if key not in {
            "owner_include", "owner_exclude", "team_include", "project_include", "project_exclude",
        }},
    )

    assert trend.status_code == share.status_code == stack.status_code == engineering.status_code == 200
    assert trend.json()["meta"]["cost_source"] == "aws:qa,gcp:ci"
    assert trend.json()["meta"]["summary"]["list_cost"] == 10.0
    assert share.json()["items"] == [
        {"name": "aws / qa", "value": 10.0, "share_pct": 100.0, "interactive": False}
    ]
    assert stack.json()["items"] == [{"name": "aws / qa", "value": 10.0}]
    assert engineering.json()["level1"]["items"] == [
        {"name": "Database", "value": 10.0, "share_pct": 100.0, "interactive": False}
    ]
    assert filter_values.status_code == 200
    assert filter_values.json()["items"] == {
        "owner": [
            {"value": "alice", "label": "alice"},
            {"value": "bob", "label": "bob"},
        ],
        "team": [
            {"value": "TiDB", "label": "TiDB"},
            {"value": "TiKV", "label": "TiKV"},
        ],
        "project": [
            {"value": "alpha", "label": "alpha"},
            {"value": "beta", "label": "beta"},
        ],
    }


def test_cost_sources_and_qa_weekly_prefer_category(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 7, 20))
    with sqlite_engine.begin() as connection:
        connection.execute(text("ALTER TABLE cost_sources ADD COLUMN category TEXT"))
    for account_id, purpose, category, is_active in [
        ("qa-category", "", "QA", 1),
        ("ci-purpose", "legacy QA description", "CI", 1),
        ("inactive-qa", "legacy QA description", "QA", 0),
    ]:
        _insert_cost_source(
            sqlite_engine,
            vendor="gcp",
            account_id=account_id,
            display_name=account_id,
            purpose=purpose,
            is_active=is_active,
        )
        with sqlite_engine.begin() as connection:
            connection.execute(
                text("UPDATE cost_sources SET category = :category WHERE account_id = :account_id"),
                {"category": category, "account_id": account_id},
            )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-07-13",
        vendor="gcp",
        account_id="qa-category",
        repo="tidb",
        group_id=None,
        list_cost=10,
        net_cost=10,
        dimension_hash="weekly-category-qa",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-07-13",
        vendor="gcp",
        account_id="ci-purpose",
        repo="tidb",
        group_id=None,
        list_cost=20,
        net_cost=20,
        dimension_hash="weekly-category-ci",
    )

    sources = api_client.get("/api/v1/pages/cost-sources")
    report = api_client.get("/api/v1/pages/weekly-cost")

    assert sources.status_code == report.status_code == 200
    assert {item["value"]: item["category"] for item in sources.json()["items"]} == {
        "gcp:ci-purpose": "CI",
        "gcp:qa-category": "QA",
    }
    assert report.json()["items"] == [
        {
            "cost_source": "gcp:qa-category",
            "vendor": "gcp",
            "account_id": "qa-category",
            "display_name": "qa-category",
            "purpose": "",
            "last_week_cost": 10.0,
            "previous_week_cost": 0.0,
            "previous_month_cost": 0.0,
            "current_month_cost": 10.0,
            "week_wow_pct": None,
            "last_week_share_pct": 100.0,
        }
    ]


def test_weekly_cost_report_uses_fixed_periods_list_cost_and_qa_share(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 7, 20))
    for vendor, account_id, purpose, is_active in [
        ("aws", "946646677266", "机器统一资源池及重点项目测试", 1),
        ("gcp", "qa-infra-dev", " 机器统一资源池 ", 1),
        ("gcp", "future-qa", "新配置测试环境", 1),
        ("gcp", "no-purpose", None, 1),
        ("gcp", "blank-purpose", "", 1),
        ("gcp", "whitespace-purpose", "   ", 1),
        ("gcp", "inactive-qa", "已停用测试环境", 0),
    ]:
        _insert_cost_source(
            sqlite_engine,
            vendor=vendor,
            account_id=account_id,
            display_name=account_id,
            purpose=purpose,
            is_active=is_active,
        )
    for usage_date, vendor, account_id, net_cost, list_cost, effective_cost in [
        ("2026-06-15", "aws", "946646677266", 400, 1400, 900),
        ("2026-06-20", "gcp", "qa-infra-dev", 100, 1100, 800),
        ("2026-07-07", "aws", "946646677266", 80, 1080, 880),
        ("2026-07-07", "gcp", "qa-infra-dev", 60, 1060, 860),
        ("2026-07-13", "aws", "946646677266", 120, 1120, 920),
        ("2026-07-14", "gcp", "qa-infra-dev", 80, 1080, 880),
        ("2026-07-15", "gcp", "qa-infra-dev", -20, 980, 780),
        ("2026-07-14", "gcp", "no-purpose", 500, 1500, 1000),
        ("2026-07-14", "gcp", "inactive-qa", 600, 1600, 1100),
        ("2026-07-20", "aws", "946646677266", 700, 1700, 1200),
    ]:
        _insert_cost_attribution(
            sqlite_engine,
            usage_date=usage_date,
            vendor=vendor,
            account_id=account_id,
            repo="tidb",
            group_id=None,
            net_cost=net_cost,
            list_cost=list_cost,
            effective_cost=effective_cost,
            dimension_hash=f"{usage_date}-{vendor}-{account_id}",
        )

    response = api_client.get(
        "/api/v1/pages/weekly-cost",
        params={"start_date": "2020-01-01", "cost_source": "gcp:no-purpose"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["meta"] == {
        "calendar_timezone": "UTC",
        "cost_metric": "list_cost",
        "purpose_schema_available": True,
    }
    assert body["last_week"] == {"start_date": "2026-07-12", "end_date": "2026-07-18"}
    assert body["previous_week"] == {"start_date": "2026-07-05", "end_date": "2026-07-11"}
    assert body["previous_month"] == {"start_date": "2026-06-01", "end_date": "2026-06-30"}
    assert body["current_month"] == {"start_date": "2026-07-01", "end_date": "2026-07-20"}
    assert body["summary"] == {
        "last_week_cost": 3180.0,
        "previous_week_cost": 2140.0,
        "week_wow_pct": 48.6,
        "previous_month_cost": 2500.0,
        "current_month_cost": 7020.0,
    }
    assert body["items"] == [
        {
            "cost_source": "aws:946646677266",
            "vendor": "aws",
            "account_id": "946646677266",
            "display_name": "946646677266",
            "purpose": "机器统一资源池及重点项目测试",
            "last_week_cost": 1120.0,
            "previous_week_cost": 1080.0,
            "previous_month_cost": 1400.0,
            "current_month_cost": 3900.0,
            "week_wow_pct": 3.7,
            "last_week_share_pct": 35.22,
        },
        {
            "cost_source": "gcp:future-qa",
            "vendor": "gcp",
            "account_id": "future-qa",
            "display_name": "future-qa",
            "purpose": "新配置测试环境",
            "last_week_cost": 0.0,
            "previous_week_cost": 0.0,
            "previous_month_cost": 0.0,
            "current_month_cost": 0.0,
            "week_wow_pct": None,
            "last_week_share_pct": 0.0,
        },
        {
            "cost_source": "gcp:qa-infra-dev",
            "vendor": "gcp",
            "account_id": "qa-infra-dev",
            "display_name": "qa-infra-dev",
            "purpose": "机器统一资源池",
            "last_week_cost": 2060.0,
            "previous_week_cost": 1060.0,
            "previous_month_cost": 1100.0,
            "current_month_cost": 3120.0,
            "week_wow_pct": 94.34,
            "last_week_share_pct": 64.78,
        },
    ]
    assert body["list_cost_history"] == {
        "metric": "list_cost",
        "start_date": "2026-05-24",
        "end_date": "2026-07-18",
        "weeks": [
            {"start_date": "2026-05-24", "end_date": "2026-05-30"},
            {"start_date": "2026-05-31", "end_date": "2026-06-06"},
            {"start_date": "2026-06-07", "end_date": "2026-06-13"},
            {"start_date": "2026-06-14", "end_date": "2026-06-20"},
            {"start_date": "2026-06-21", "end_date": "2026-06-27"},
            {"start_date": "2026-06-28", "end_date": "2026-07-04"},
            {"start_date": "2026-07-05", "end_date": "2026-07-11"},
            {"start_date": "2026-07-12", "end_date": "2026-07-18"},
        ],
        "series": [
            {
                "cost_source": "gcp:qa-infra-dev",
                "vendor": "gcp",
                "account_id": "qa-infra-dev",
                "display_name": "qa-infra-dev",
                "purpose": "机器统一资源池",
                "total_list_cost": 4220.0,
                "points": [
                    {"week_start": "2026-05-24", "list_cost": 0.0},
                    {"week_start": "2026-05-31", "list_cost": 0.0},
                    {"week_start": "2026-06-07", "list_cost": 0.0},
                    {"week_start": "2026-06-14", "list_cost": 1100.0},
                    {"week_start": "2026-06-21", "list_cost": 0.0},
                    {"week_start": "2026-06-28", "list_cost": 0.0},
                    {"week_start": "2026-07-05", "list_cost": 1060.0},
                    {"week_start": "2026-07-12", "list_cost": 2060.0},
                ],
            },
            {
                "cost_source": "aws:946646677266",
                "vendor": "aws",
                "account_id": "946646677266",
                "display_name": "946646677266",
                "purpose": "机器统一资源池及重点项目测试",
                "total_list_cost": 3600.0,
                "points": [
                    {"week_start": "2026-05-24", "list_cost": 0.0},
                    {"week_start": "2026-05-31", "list_cost": 0.0},
                    {"week_start": "2026-06-07", "list_cost": 0.0},
                    {"week_start": "2026-06-14", "list_cost": 1400.0},
                    {"week_start": "2026-06-21", "list_cost": 0.0},
                    {"week_start": "2026-06-28", "list_cost": 0.0},
                    {"week_start": "2026-07-05", "list_cost": 1080.0},
                    {"week_start": "2026-07-12", "list_cost": 1120.0},
                ],
            },
            {
                "cost_source": "gcp:future-qa",
                "vendor": "gcp",
                "account_id": "future-qa",
                "display_name": "future-qa",
                "purpose": "新配置测试环境",
                "total_list_cost": 0.0,
                "points": [
                    {"week_start": "2026-05-24", "list_cost": 0.0},
                    {"week_start": "2026-05-31", "list_cost": 0.0},
                    {"week_start": "2026-06-07", "list_cost": 0.0},
                    {"week_start": "2026-06-14", "list_cost": 0.0},
                    {"week_start": "2026-06-21", "list_cost": 0.0},
                    {"week_start": "2026-06-28", "list_cost": 0.0},
                    {"week_start": "2026-07-05", "list_cost": 0.0},
                    {"week_start": "2026-07-12", "list_cost": 0.0},
                ],
            },
        ],
    }


@pytest.mark.parametrize("today", [date(2026, 7, 20), date(2026, 1, 1), date(2028, 2, 29)])
@pytest.mark.parametrize("include_trend", [True, False])
def test_weekly_cost_report_month_to_date_uses_inclusive_utc_dates_and_list_cost(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    today: date,
    include_trend: bool,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: today)
    month_start = today.replace(day=1)
    for vendor, account_id in [("aws", "qa"), ("gcp", "qa"), ("azure", "no-facts")]:
        _insert_cost_source(
            sqlite_engine, vendor=vendor, account_id=account_id,
            display_name=account_id, purpose="QA",
        )
    for index, (usage_date, vendor, list_cost, sku_name) in enumerate([
        (month_start - timedelta(days=1), "aws", 1000, "runner"),
        (month_start, "aws", 100, "runner"),
        (today, "aws", 20, "runner"),
        (today + timedelta(days=1), "aws", 4000, "runner"),
        (today, "aws", -5, "credit"),
        (today, "aws", 7, "Compute Flexible Committed Use Discounts v1"),
        (today, "gcp", 500, "Compute Flexible Committed Use Discounts v1"),
        (today, "gcp", 10, "runner"),
        (today, "gcp", 3, "Compute Flexible Committed Use Discount v1"),
        (today, "gcp", 900, "null-list-cost"),
    ]):
        _insert_cost_attribution(
            sqlite_engine, usage_date=usage_date.isoformat(), vendor=vendor, account_id="qa",
            repo="tidb", group_id=None, net_cost=900, list_cost=list_cost,
            sku_name=sku_name, dimension_hash=f"mtd-{index}",
        )
    with sqlite_engine.begin() as connection:
        connection.execute(text(
            "UPDATE cost_attribution_daily SET list_cost = NULL WHERE sku_name = 'null-list-cost'"
        ))

    response = api_client.get(
        "/api/v1/pages/weekly-cost", params={"include_trend": str(include_trend).lower()},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["current_month"] == {
        "start_date": month_start.isoformat(), "end_date": today.isoformat(),
    }
    assert body["summary"]["current_month_cost"] == 135.0
    assert {item["cost_source"]: item["current_month_cost"] for item in body["items"]} == {
        "aws:qa": 122.0, "gcp:qa": 13.0, "azure:no-facts": 0.0,
    }


def test_weekly_cost_report_month_to_date_rounds_summary_after_aggregation(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 7, 20))
    for account_id in ["qa-a", "qa-b"]:
        _insert_cost_source(
            sqlite_engine, vendor="aws", account_id=account_id,
            display_name=account_id, purpose="QA",
        )
        _insert_cost_attribution(
            sqlite_engine, usage_date="2026-07-20", vendor="aws", account_id=account_id,
            repo="tidb", group_id=None, net_cost=900, list_cost=0.004,
            dimension_hash=account_id,
        )

    response = api_client.get("/api/v1/pages/weekly-cost", params={"include_trend": "false"})

    assert response.status_code == 200
    assert response.json()["summary"]["current_month_cost"] == 0.01
    assert [item["current_month_cost"] for item in response.json()["items"]] == [0.0, 0.0]


def test_weekly_cost_report_adds_list_cost_budget_pace_and_team_share(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 7, 20))
    for vendor, account_id in [("aws", "qa-aws"), ("gcp", "qa-gcp")]:
        _insert_cost_source(
            sqlite_engine,
            vendor=vendor,
            account_id=account_id,
            display_name=account_id,
            purpose="QA",
        )
    for group_id, name, path, parent_id in [
        (1, "Engineering Group", "/1/", None),
        (2, "Database", "/1/2/", 1),
        (3, "TiDB", "/1/2/3/", 2),
        (4, "Cloud", "/1/4/", 1),
        (9, "Outside Engineering", "/9/", None),
    ]:
        _insert_roster_group(
            sqlite_engine,
            group_id=group_id,
            lark_group_id=f"group-{group_id}",
            name=name,
            path=path,
            parent_id=parent_id,
        )
    for index, (vendor, account_id, group_id, project, list_cost, sku_name, owner) in enumerate(
        [
            ("aws", "qa-aws", 3, "Alpha", 100, "runner", "alice"),
            ("gcp", "qa-gcp", 2, "Alpha", 50, "runner", "bob"),
            ("aws", "qa-aws", 4, "Beta", 50, "runner", "alice"),
            ("gcp", "qa-gcp", None, None, 20, "runner", None),
            ("gcp", "qa-gcp", 3, "Alpha", 100, "Compute Flexible Committed Use Discounts", "alice"),
        ]
    ):
        _insert_cost_attribution(
            sqlite_engine,
            usage_date="2026-07-13",
            vendor=vendor,
            account_id=account_id,
            repo="tidb",
            group_id=group_id,
            project=project,
            list_cost=list_cost,
            net_cost=list_cost,
            sku_name=sku_name,
            owner=owner,
            dimension_hash=f"weekly-budget-share-{index}",
        )
    for vendor, account_id, amount, label_filters, group_id in [
        ("aws", "qa-aws", 36500, None, None),
        ("gcp", "qa-gcp", 18250, None, None),
        ("aws", "qa-aws", 5200, {"project": "Alpha"}, None),
        ("gcp", "qa-gcp", 2600, {"project": "Alpha"}, None),
        ("aws", "qa-aws", 7300, None, 3),
        ("gcp", "qa-gcp", 3650, None, 2),
        ("aws", "qa-aws", 3650, None, 4),
    ]:
        _insert_cost_budget(
            sqlite_engine,
            vendor=vendor,
            account_id=account_id,
            period_start_date="2026-01-01",
            period_end_date="2026-12-31",
            budget_amount=amount,
            label_filters=label_filters,
            group_id=group_id,
            budget_name=f"{vendor}-{account_id}-{amount}-{group_id or label_filters or 'overall'}",
        )

    response = api_client.get("/api/v1/pages/weekly-cost")

    assert response.status_code == 200
    body = response.json()
    pace = dict(body["budget_pace"])
    # Membership budgets retain each plan's identity rather than collapsing the
    # same project across independent accounts into a synthetic project budget.
    plans = pace.pop("projects")
    assert {item["key"]: (item["actual_list_cost"], item["period_budget"]) for item in plans} == {
        "budget-plan:1": (150.0, 700.0),
        "budget-plan:2": (70.0, 350.0),
        "budget-plan:3": (100.0, 99.73),
        "budget-plan:4": (50.0, 49.86),
        "project:Beta": (50.0, None),
        "project:(no project)": (20.0, None),
    }
    assert pace == {
        "metric": "list_cost",
        "period": {"start_date": "2026-07-12", "end_date": "2026-07-18"},
        "overall": {
            "actual_list_cost": 220.0,
            "period_budget": 1199.59,
            "utilization_pct": 18.34,
        },
        "team_cost": {
            "metric": "list_cost",
            "total_list_cost": 220.0,
            "items": [
                {
                    "key": "team:none",
                    "name": "(no team)",
                    "actual_list_cost": 120.0,
                    "share_pct": 54.55,
                    "interactive": False,
                },
                {
                    "key": "team:3",
                    "name": "TiDB",
                    "actual_list_cost": 100.0,
                    "share_pct": 45.45,
                    "interactive": False,
                },
            ],
        },
    }
    assert body["team_share"] == {
        "metric": "list_cost",
        "total_list_cost": 220.0,
        "root_group_name": "Engineering Group",
        "root_group_available": True,
        "level1": {
            "items": [
                {"key": "team:2", "name": "Database", "value": 150.0, "interactive": False, "share_pct": 68.18},
                {"key": "team:4", "name": "Cloud", "value": 50.0, "interactive": False, "share_pct": 22.73},
                {"key": "team:unattributed", "name": "Unattributed", "value": 20.0, "interactive": False, "share_pct": 9.09},
            ]
        },
        "level2": {
            "items": [
                {"key": "team:3", "name": "TiDB", "value": 100.0, "interactive": False, "share_pct": 45.45},
                {"key": "team:4:unassigned", "name": "(not in a level 2 team)", "value": 50.0, "interactive": False, "share_pct": 22.73},
                {"key": "team:2:unassigned", "name": "(not in a level 2 team)", "value": 50.0, "interactive": False, "share_pct": 22.73},
                {"key": "team:unattributed", "name": "Unattributed", "value": 20.0, "interactive": False, "share_pct": 9.09},
            ]
        },
        "projects": {
            "items": [
                {"key": "project:Alpha", "name": "Alpha", "value": 150.0, "interactive": False, "share_pct": 68.18},
                {"key": "project:Beta", "name": "Beta", "value": 50.0, "interactive": False, "share_pct": 22.73},
                {"key": "project:(no project)", "name": "(no project)", "value": 20.0, "interactive": False, "share_pct": 9.09},
            ]
        },
        "owners": {
            "items": [
                {"key": "owner:alice", "name": "alice", "value": 150.0, "interactive": False, "share_pct": 68.18},
                {"key": "owner:bob", "name": "bob", "value": 50.0, "interactive": False, "share_pct": 22.73},
                {"key": "owner:(no owner)", "name": "(no owner)", "value": 20.0, "interactive": False, "share_pct": 9.09},
            ]
        },
    }


def test_weekly_cost_report_can_defer_list_cost_history_to_the_trend_endpoint(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 7, 20))
    _insert_cost_source(
        sqlite_engine,
        vendor="gcp",
        account_id="qa-gcp",
        display_name="qa-gcp",
        purpose="QA",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-07-13",
        vendor="gcp",
        account_id="qa-gcp",
        repo="tidb",
        group_id=None,
        project=None,
        list_cost=100,
        net_cost=100,
        dimension_hash="weekly-deferred-trend",
    )

    summary_response = api_client.get("/api/v1/pages/weekly-cost", params={"include_trend": "false"})
    trend_response = api_client.get("/api/v1/pages/weekly-cost/trend")

    assert summary_response.status_code == 200
    assert "list_cost_history" not in summary_response.json()
    assert trend_response.status_code == 200
    assert trend_response.json() == {
        "meta": {"purpose_schema_available": True},
        "list_cost_history": {
            "metric": "list_cost",
            "start_date": "2026-05-24",
            "end_date": "2026-07-18",
            "weeks": [
                {"start_date": "2026-05-24", "end_date": "2026-05-30"},
                {"start_date": "2026-05-31", "end_date": "2026-06-06"},
                {"start_date": "2026-06-07", "end_date": "2026-06-13"},
                {"start_date": "2026-06-14", "end_date": "2026-06-20"},
                {"start_date": "2026-06-21", "end_date": "2026-06-27"},
                {"start_date": "2026-06-28", "end_date": "2026-07-04"},
                {"start_date": "2026-07-05", "end_date": "2026-07-11"},
                {"start_date": "2026-07-12", "end_date": "2026-07-18"},
            ],
            "series": [
                {
                    "cost_source": "gcp:qa-gcp",
                    "vendor": "gcp",
                    "account_id": "qa-gcp",
                    "display_name": "qa-gcp",
                    "purpose": "QA",
                    "total_list_cost": 100.0,
                    "points": [
                        {"week_start": "2026-05-24", "list_cost": 0.0},
                        {"week_start": "2026-05-31", "list_cost": 0.0},
                        {"week_start": "2026-06-07", "list_cost": 0.0},
                        {"week_start": "2026-06-14", "list_cost": 0.0},
                        {"week_start": "2026-06-21", "list_cost": 0.0},
                        {"week_start": "2026-06-28", "list_cost": 0.0},
                        {"week_start": "2026-07-05", "list_cost": 0.0},
                        {"week_start": "2026-07-12", "list_cost": 100.0},
                    ],
                }
            ],
        },
    }


def test_weekly_cost_allocation_page_supports_last_natural_month(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 7, 20))
    _insert_cost_source(
        sqlite_engine,
        vendor="aws",
        account_id="qa-aws",
        display_name="qa-aws",
        purpose="QA",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-06-15",
        vendor="aws",
        account_id="qa-aws",
        repo="tidb",
        group_id=None,
        project="Monthly QA",
        list_cost=100,
        net_cost=100,
        dimension_hash="weekly-allocation-month",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-07-13",
        vendor="aws",
        account_id="qa-aws",
        repo="tidb",
        group_id=None,
        project="Weekly QA",
        list_cost=50,
        net_cost=50,
        dimension_hash="weekly-allocation-week",
    )

    response = api_client.get("/api/v1/pages/weekly-cost/allocation", params={"period": "month"})
    week_response = api_client.get("/api/v1/pages/weekly-cost/allocation", params={"period": "week"})
    current_month_response = api_client.get(
        "/api/v1/pages/weekly-cost/allocation",
        params={"period": "current_month"},
    )

    assert response.status_code == 200
    assert week_response.status_code == 200
    assert current_month_response.status_code == 200
    assert week_response.json()["period"] == {"start_date": "2026-07-12", "end_date": "2026-07-18"}
    assert week_response.json()["budget_pace"]["overall"]["actual_list_cost"] == 50.0
    assert current_month_response.json()["period"] == {
        "start_date": "2026-07-01",
        "end_date": "2026-07-31",
    }
    assert current_month_response.json()["budget_pace"]["overall"]["actual_list_cost"] == 50.0
    monthly_response = response.json()
    daily_list_cost = monthly_response["budget_pace"]["overall"].pop("daily_list_cost")
    assert len(daily_list_cost) == 30
    assert daily_list_cost[0] == {
        "date": "2026-06-01",
        "list_cost": 0.0,
        "cumulative_list_cost": 0.0,
    }
    assert daily_list_cost[14] == {
        "date": "2026-06-15",
        "list_cost": 100.0,
        "cumulative_list_cost": 100.0,
    }
    assert daily_list_cost[-1] == {
        "date": "2026-06-30",
        "list_cost": 0.0,
        "cumulative_list_cost": 100.0,
    }
    assert monthly_response == {
        "period": {"start_date": "2026-06-01", "end_date": "2026-06-30"},
        "meta": {"purpose_schema_available": True},
        "budget_pace": {
            "metric": "list_cost",
            "period": {"start_date": "2026-06-01", "end_date": "2026-06-30"},
            "overall": {
                "actual_list_cost": 100.0,
                "period_budget": None,
                "utilization_pct": None,
            },
            "projects": [
                {
                    "key": "project:Monthly QA",
                    "name": "Monthly QA",
                    "actual_list_cost": 100.0,
                    "period_budget": None,
                    "utilization_pct": None,
                }
            ],
            "team_cost": {
                "metric": "list_cost",
                "total_list_cost": 100.0,
                "items": [
                    {
                        "key": "team:none",
                        "name": "(no team)",
                        "actual_list_cost": 100.0,
                        "share_pct": 100.0,
                        "interactive": False,
                    }
                ],
            },
        },
        "team_share": {
            "metric": "list_cost",
            "total_list_cost": 100.0,
            "root_group_name": "Engineering Group",
            "root_group_available": False,
            "level1": {
                "items": [
                    {
                        "key": "team:unattributed",
                        "name": "Unattributed",
                        "value": 100.0,
                        "share_pct": 100.0,
                        "interactive": False,
                    }
                ]
            },
            "level2": {
                "items": [
                    {
                        "key": "team:unattributed",
                        "name": "Unattributed",
                        "value": 100.0,
                        "share_pct": 100.0,
                        "interactive": False,
                    }
                ]
            },
            "projects": {
                "items": [
                    {
                        "key": "project:Monthly QA",
                        "name": "Monthly QA",
                        "value": 100.0,
                        "share_pct": 100.0,
                        "interactive": False,
                    }
                ]
            },
            "owners": {
                "items": [
                    {
                        "key": "owner:alice",
                        "name": "alice",
                        "value": 100.0,
                        "share_pct": 100.0,
                        "interactive": False,
                    }
                ]
            },
        },
    }


def test_weekly_cost_allocation_rejects_unsupported_period(sqlite_engine) -> None:
    with pytest.raises(ValueError, match="unsupported allocation period: quarter"):
        cost_queries.get_weekly_cost_allocation(sqlite_engine, "quarter")


def test_weekly_cost_budget_pace_excludes_unsupported_filters(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 7, 20))
    _insert_cost_source(
        sqlite_engine,
        vendor="aws",
        account_id="qa-aws",
        display_name="qa-aws",
        purpose="QA",
    )
    for kwargs in [
        {},
        {"group_id": 1},
        {"manager_id": 2},
        {"repo": "tidb"},
    ]:
        _insert_cost_budget(
            sqlite_engine,
            vendor="aws",
            account_id="qa-aws",
            period_start_date="2026-01-01",
            period_end_date="2026-12-31",
            budget_amount=100,
            budget_name=f"legacy-{kwargs or 'overall'}",
            **kwargs,
        )

    response = api_client.get("/api/v1/pages/weekly-cost")

    assert response.status_code == 200
    assert response.json()["budget_pace"]["overall"]["period_budget"] == 1.92


def test_weekly_cost_budget_scope_uses_budget_overlap_dates() -> None:
    pace, scopes = cost_queries._weekly_cost_budget_pace(
        {
            "source_project_values": {
                ("aws", "qa-aws", date(2026, 7, 15), "Alpha"): Decimal("100"),
                ("aws", "qa-aws", date(2026, 7, 16), "Alpha"): Decimal("100"),
            },
            "projects": {},
        },
        [
            {
                "vendor": "aws",
                "id": 1,
                "accounts": '["qa-aws"]',
                "projects": None,
                "budget_name": "QA account plan",
                "period_start_date": "2026-07-01",
                "period_end_date": "2026-07-15",
                "label_filters": None,
                "group_id": None,
                "manager_id": None,
                "repo": None,
                "budget_amount": 1500,
            }
        ],
        date(2026, 7, 13),
        date(2026, 7, 19),
        200.0,
        {("aws", "qa-aws")},
    )

    assert scopes == [
        ({("aws", "qa-aws")}, None, date(2026, 7, 13), date(2026, 7, 15))
    ]
    assert pace["overall"]["actual_list_cost"] == 100.0


def test_weekly_cost_team_dimensions_use_path_boundaries() -> None:
    dimensions = cost_queries._weekly_cost_team_dimensions(
        [
                {
                    "vendor": "aws",
                    "account_id": "qa-aws",
                    "group_id": 20,
                    "usage_date": "2026-07-13",
                    "owner": "alice",
                "project": "project",
                "list_cost": 10,
            }
        ],
        [
            {"id": 1, "parent_id": None, "name": "Engineering Group", "path": "/1/"},
            {"id": 2, "parent_id": 1, "name": "Team 2", "path": "/1/2/"},
            {"id": 20, "parent_id": 1, "name": "Team 20", "path": "/1/20/"},
        ],
    )

    assert dimensions["level1"]["team:20"]["value"] == 10


def _insert_ci_weekly_cost_budget(
    sqlite_engine,
    *,
    vendor: str,
    account_id: str,
    budget_name: str,
    cost_basis: str = "list_cost",
    period_start_date: str = "2026-09-01",
    period_end_date: str = "2027-03-31",
    budget_amount: float = 21200,
    label_filters: dict | list | str | None = None,
) -> None:
    _insert_cost_budget(
        sqlite_engine,
        vendor=vendor,
        account_id=account_id,
        period_start_date=period_start_date,
        period_end_date=period_end_date,
        budget_amount=budget_amount,
        budget_name=budget_name,
        label_filters=label_filters,
    )
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                UPDATE cost_budgets
                SET accounts = :accounts, platform = 'CICD', cost_basis = :cost_basis
                WHERE budget_name = :budget_name
                """
            ),
            {
                "accounts": json.dumps([account_id]),
                "cost_basis": cost_basis,
                "budget_name": budget_name,
            },
        )


@pytest.mark.parametrize(
    ("today", "week_start", "month_start", "month_end"),
    [
        ("2026-07-18", "2026-07-05", "2026-06-01", "2026-06-30"),  # Saturday is not complete.
        ("2026-07-19", "2026-07-12", "2026-06-01", "2026-06-30"),  # Sunday rollover.
        ("2026-07-20", "2026-07-12", "2026-06-01", "2026-06-30"),
        ("2026-07-21", "2026-07-12", "2026-06-01", "2026-06-30"),
        ("2026-08-01", "2026-07-19", "2026-07-01", "2026-07-31"),
        ("2026-08-02", "2026-07-26", "2026-07-01", "2026-07-31"),
        ("2027-01-01", "2026-12-20", "2026-12-01", "2026-12-31"),
        ("2027-01-03", "2026-12-27", "2026-12-01", "2026-12-31"),
    ],
)
def test_weekly_cost_calendar_metadata_aligns_across_endpoints(
    sqlite_engine, api_client, monkeypatch, today, week_start, month_start, month_end
):
    monkeypatch.setattr(cost_queries, "_today", lambda: date.fromisoformat(today))

    qa_response = api_client.get("/api/v1/pages/weekly-cost")
    ci_response = api_client.get("/api/v1/pages/ci-weekly-cost")
    trend_response = api_client.get("/api/v1/pages/weekly-cost/trend")
    allocation_response = api_client.get(
        "/api/v1/pages/weekly-cost/allocation", params={"period": "week"}
    )
    month_response = api_client.get(
        "/api/v1/pages/weekly-cost/allocation", params={"period": "month"}
    )
    assert all(response.status_code == 200 for response in (
        qa_response, ci_response, trend_response, allocation_response, month_response
    ))
    qa, ci, trend = qa_response.json(), ci_response.json(), trend_response.json()
    start = date.fromisoformat(week_start)
    expected_week = {"start_date": week_start, "end_date": (start + timedelta(days=6)).isoformat()}
    expected_previous = {
        "start_date": (start - timedelta(days=7)).isoformat(),
        "end_date": (start - timedelta(days=1)).isoformat(),
    }
    assert qa["meta"]["calendar_timezone"] == ci["meta"]["calendar_timezone"] == "UTC"
    assert qa["last_week"] == ci["last_complete_week"] == expected_week
    assert allocation_response.json()["period"] == expected_week
    assert qa["previous_week"] == ci["previous_complete_week"] == expected_previous
    for section in ("overview", "share", "categories"):
        response = api_client.get("/api/v1/pages/ci-weekly-cost", params={"section": section})
        assert response.status_code == 200
        for key in ("meta", "last_complete_week", "previous_complete_week", "last_complete_month"):
            assert response.json()[key] == ci[key]
    assert qa["budget_pace"]["period"] == ci["last_week_category_share"]["period"] == expected_week
    assert allocation_response.json()["budget_pace"]["period"] == expected_week
    assert qa["previous_month"] == ci["last_complete_month"] == month_response.json()["period"] == {
        "start_date": month_start, "end_date": month_end,
    }
    history = trend["list_cost_history"]
    assert qa["list_cost_history"] == history
    assert history["weeks"][-1] == expected_week
    assert history["start_date"] == (start - timedelta(days=49)).isoformat()
    assert history["end_date"] == expected_week["end_date"]
    assert len(history["weeks"]) == 8
    assert ci["weekly_cost_history"]["period"] == {
        "start_date": history["start_date"], "end_date": history["end_date"],
    }
    assert [point["week_start"] for point in ci["weekly_cost_history"]["budget_points"]] == [
        week["start_date"] for week in history["weeks"]
    ]


@pytest.mark.parametrize(
    ("today", "week_start", "month_cost", "current_month_cost"),
    [
        ("2026-07-19", "2026-07-12", 0.0, 3060.0),
        ("2026-08-02", "2026-07-26", 1030.0, 2030.0),
        ("2027-01-03", "2026-12-27", 1030.0, 2030.0),
    ],
)
def test_weekly_cost_sunday_and_saturday_facts_reconcile_without_next_sunday(
    sqlite_engine, api_client, monkeypatch, today, week_start, month_cost, current_month_cost
):
    today_date = date.fromisoformat(today)
    start = date.fromisoformat(week_start)
    monkeypatch.setattr(cost_queries, "_today", lambda: today_date)
    sources = [
        ("aws", "qa", 1),
        ("gcp", "pingcap-testing-account", 2),
        ("tencent", "100050658403", 3),
    ]
    for vendor, account_id, multiplier in sources:
        _insert_cost_source(
            sqlite_engine, vendor=vendor, account_id=account_id,
            purpose="QA" if vendor == "aws" else None,
        )
        if vendor == "aws":
            _insert_cost_budget(
                sqlite_engine, vendor=vendor, account_id=account_id, budget_name="QA boundary plan",
                period_start_date=(start - timedelta(days=3)).isoformat(),
                period_end_date=(today_date + timedelta(days=30)).isoformat(), budget_amount=3400,
            )
            with sqlite_engine.begin() as connection:
                connection.execute(text(
                    "UPDATE cost_budgets SET accounts = '[\"qa\"]', projects = '[\"QA\"]', "
                    "platform = 'QA' WHERE budget_name = 'QA boundary plan'"
                ))
        else:
            _insert_ci_weekly_cost_budget(
                sqlite_engine, vendor=vendor, account_id=account_id,
                budget_name=f"CI {vendor} boundary plan",
                cost_basis="net_cost" if vendor == "tencent" else "list_cost",
                period_start_date=(start - timedelta(days=3)).isoformat(),
                period_end_date=(today_date + timedelta(days=30)).isoformat(), budget_amount=3400,
            )
        # The two Sundays have different amounts, so shifting a fact cannot hide an off-by-one.
        for offset, amount in [(-1, 1000), (0, 10), (1, 20), (6, 30), (7, 2000)]:
            _insert_cost_attribution(
                sqlite_engine, usage_date=(start + timedelta(days=offset)).isoformat(),
                vendor=vendor, account_id=account_id, repo="tidb", group_id=None, project="QA",
                list_cost=amount * multiplier, net_cost=amount * multiplier * 10,
                dimension_hash=f"boundary-{vendor}-{offset}",
            )

    responses = [
        api_client.get(path, params=params)
        for path, params in [
            ("/api/v1/pages/weekly-cost", {}),
            ("/api/v1/pages/ci-weekly-cost", {}),
            ("/api/v1/pages/weekly-cost/trend", {}),
            ("/api/v1/pages/weekly-cost/allocation", {"period": "week"}),
            ("/api/v1/pages/weekly-cost/allocation", {"period": "month"}),
            ("/api/v1/pages/weekly-cost/allocation", {"period": "current_month"}),
        ]
    ]
    assert all(response.status_code == 200 for response in responses)
    qa, ci, trend, allocation, monthly, current_month = [response.json() for response in responses]
    assert qa["summary"]["last_week_cost"] == qa["items"][0]["last_week_cost"] == 60.0
    assert qa["summary"]["previous_week_cost"] == 1000.0
    assert qa["items"][0]["last_week_share_pct"] == 100.0
    assert qa["team_share"]["total_list_cost"] == allocation["team_share"]["total_list_cost"] == 60.0
    assert allocation["budget_pace"]["overall"]["actual_list_cost"] == 60.0
    assert trend["list_cost_history"] == qa["list_cost_history"]
    assert trend["list_cost_history"]["series"][0]["points"][-1] == {
        "week_start": week_start, "list_cost": 60.0,
    }
    assert trend["budget_period_cost"]["points"][-2:] == [
        {"week_start": week_start, "list_cost": 60.0, "cumulative_list_cost": 1060.0},
        {"week_start": today, "list_cost": 2000.0, "cumulative_list_cost": 3060.0},
    ]
    assert qa["summary"]["previous_month_cost"] == month_cost
    assert monthly["budget_pace"]["overall"]["actual_list_cost"] == month_cost
    assert current_month["budget_pace"]["overall"]["actual_list_cost"] == current_month_cost
    for account, categories, cumulative in zip(
        ci["accounts"], ci["last_week_category_share"]["accounts"],
        ci["budget_period_cost"]["accounts"], strict=True
    ):
        multiplier = 2 if account["vendor"] == "gcp" else 30
        expected = 60.0 * multiplier
        assert account["last_complete_week"]["actual_cost"] == categories["total_cost"] == expected
        assert sum(item["value"] for item in categories["items"]) == expected
        assert categories["observed_dates"] == [
            (start + timedelta(days=offset)).isoformat() for offset in (0, 1, 6)
        ]
        assert account["last_complete_month"]["actual_cost"] == month_cost * multiplier
        history = next(
            series for series in ci["weekly_cost_history"]["series"]
            if series["cost_source"] == account["cost_source"]
            and series["cost_metric"] == account["cost_basis"]
        )
        assert history["points"][-1] == {"week_start": week_start, "cost": expected}
        assert [point["week_start"] for point in cumulative["points"][-2:]] == [week_start, today]
        assert [point["budget_basis_cost"] for point in cumulative["points"][-2:]] == [
            expected, 2000.0 * multiplier,
        ]
    assert ci["last_week_cost_share"]["total_list_cost"] == sum(
        series["points"][-1]["cost"] for series in ci["weekly_cost_history"]["series"]
        if series["cost_metric"] == "list_cost"
    ) == 300.0
    assert sum(item["value"] for item in ci["last_week_cost_share"]["repos"]["items"]) == 300.0


def test_ci_weekly_cost_rejects_overlapping_plans(sqlite_engine) -> None:
    for budget_name in ("CI plan one", "CI plan two"):
        _insert_ci_weekly_cost_budget(
            sqlite_engine,
            vendor="gcp",
            account_id="pingcap-testing-account",
            budget_name=budget_name,
            period_start_date="2026-09-01",
            period_end_date="2026-09-30",
        )

    with sqlite_engine.connect() as connection, pytest.raises(
        ValueError,
        match="overlapping CI budget plans for gcp:pingcap-testing-account",
    ):
        cost_queries._ci_weekly_cost_budget_rows(connection)


def test_ci_weekly_cost_budget_points_prorate_and_require_both_accounts() -> None:
    gcp, tencent = cost_queries.CI_WEEKLY_COST_SOURCES
    budget_rows = {
        gcp: (
            {
                "period_start_date": date(2026, 1, 1),
                "period_end_date": date(2026, 1, 3),
                "budget_amount": Decimal("30"),
            },
            {
                "period_start_date": date(2026, 1, 4),
                "period_end_date": date(2026, 1, 10),
                "budget_amount": Decimal("70"),
            },
            {
                "period_start_date": date(2026, 1, 12),
                "period_end_date": date(2026, 1, 18),
                "budget_amount": Decimal("0"),
            },
        ),
        tencent: (
            {
                "period_start_date": date(2026, 1, 1),
                "period_end_date": date(2026, 1, 10),
                "budget_amount": Decimal("100"),
            },
            {
                "period_start_date": date(2026, 1, 12),
                "period_end_date": date(2026, 1, 18),
                "budget_amount": Decimal("70"),
            },
        ),
    }

    assert cost_queries._ci_weekly_cost_budget_points(
        budget_rows,
        [date(2025, 12, 28), date(2026, 1, 4), date(2026, 1, 11), date(2026, 1, 25)],
    ) == [
        {"week_start": "2025-12-28", "period_budget": 60.0},
        {"week_start": "2026-01-04", "period_budget": 140.0},
        {"week_start": "2026-01-11", "period_budget": 60.0},
        {"week_start": "2026-01-25", "period_budget": None},
    ]
    assert cost_queries._ci_weekly_cost_total_weekly_budget(
        {gcp: budget_rows[gcp]}, date(2026, 1, 4), date(2026, 1, 10)
    ) is None
    fractional_plans = {
        source: ({
            "period_start_date": date(2026, 1, 1),
            "period_end_date": date(2026, 1, 31),
            "budget_amount": Decimal("0.02"),
        },)
        for source in (gcp, tencent)
    }
    assert cost_queries._ci_weekly_cost_total_weekly_budget(
        fractional_plans, date(2026, 1, 11), date(2026, 1, 17)
    ) == 0.01


def test_ci_weekly_cost_share_aggregates_without_owner_project_subdivisions(
    sqlite_engine, monkeypatch
):
    for group_id, name, path, parent_id in [
        (1, "Engineering Group", "/1/", None),
        (2, "Product", "/1/2/", 1),
        (3, "TiDB", "/1/2/3/", 2),
        (99, "Outside engineering", "/99/", None),
    ]:
        _insert_roster_group(
            sqlite_engine, group_id=group_id, lark_group_id=str(group_id),
            name=name, path=path, parent_id=parent_id,
        )
    for index, (vendor, repo, group_id, amount, sku_name) in enumerate([
        ("gcp", "tidb", 3, 100, "runner"),
        ("gcp", "tidb", 3, 30, "runner"),
        ("gcp", "tidb", 3, -10, "runner"),
        ("gcp", "tidb", 3, 200, "Compute Flexible Committed Use Discounts v1"),
        ("gcp", "tidb", 3, None, "runner"),
        ("tencent", "tidb", 3, 65, "runner"),
        ("tencent", "tidb", 3, -6.5, "runner"),
        ("gcp", "", None, 5, "runner"),
        ("gcp", None, None, -1, "runner"),
        ("gcp", "tidb", 99, 3, "runner"),
        ("gcp", "zero", 3, 1, "runner"),
        ("gcp", "zero", 3, -1, "runner"),
    ]):
        _insert_cost_attribution(
            sqlite_engine, usage_date="2026-10-12", vendor=vendor,
            account_id="pingcap-testing-account" if vendor == "gcp" else "100050658403",
            repo=repo, group_id=group_id, net_cost=amount or 0,
            owner=f"owner-{index}", project=f"project-{index}", sku_name=sku_name,
            dimension_hash=f"share-{index}",
        )
    # These facts must not contribute to the fixed account/week report.
    for usage_date, account_id in [
        ("2026-10-19", "pingcap-testing-account"), ("2026-10-12", "other-account")
    ]:
        _insert_cost_attribution(
            sqlite_engine, usage_date=usage_date, account_id=account_id,
            repo="excluded", group_id=3, net_cost=999,
        )
    with sqlite_engine.begin() as connection:
        connection.execute(text(
            "UPDATE cost_attribution_daily SET currency = 'CNY' WHERE vendor = 'tencent'"
        ))
        connection.execute(text(
            "UPDATE cost_attribution_daily SET list_cost = NULL WHERE dimension_hash = 'share-4'"
        ))

    dimension_rows = []
    original_dimensions = cost_queries._weekly_cost_team_dimensions

    def capture_dimensions(rows, groups):
        dimension_rows.extend(rows)
        return original_dimensions(rows, groups)

    monkeypatch.setattr(cost_queries, "_weekly_cost_team_dimensions", capture_dimensions)
    with sqlite_engine.connect() as connection:
        report = cost_queries._ci_weekly_cost_last_week_cost_share(
            connection, date(2026, 10, 12), date(2026, 10, 18)
        )

    assert len(dimension_rows) == 6
    assert report == {
        "metric": "list_cost",
        "total_list_cost": 136.0,
        "teams": {"items": [
            {"key": "team:3", "name": "TiDB", "value": 129.0,
             "interactive": False, "share_pct": 94.85},
            {"key": "team:none", "name": "(no team)", "value": 7.0,
             "interactive": False, "share_pct": 5.15},
        ]},
        "repos": {"items": [
            {"key": "repo:tidb", "name": "tidb", "value": 132.0,
             "interactive": False, "share_pct": 97.06},
            {"key": "repo:(no repo)", "name": "(no repo)", "value": 4.0,
             "interactive": False, "share_pct": 2.94},
        ]},
    }


@pytest.mark.parametrize(
    ("section", "expected_reads", "expected_fields"),
    [
        ("overview", ["budgets", "values"], {"accounts", "budget_period_cost", "weekly_cost_history"}),
        ("share", ["share"], {"last_week_cost_share"}),
        ("categories", ["categories"], {"last_week_category_share"}),
        (
            "all",
            ["budgets", "values", "share", "categories"],
            {
                "accounts", "budget_period_cost", "weekly_cost_history", "last_week_cost_share",
                "last_week_category_share",
            },
        ),
        ("invalid", [], set()),
    ],
)
def test_ci_weekly_cost_sections_only_query_requested_panels(
    api_client, monkeypatch, section, expected_reads, expected_fields
):
    reads = []
    for name, label in [
        ("_ci_weekly_cost_budget_rows", "budgets"),
        ("_ci_weekly_cost_values", "values"),
        ("_ci_weekly_cost_last_week_cost_share", "share"),
        ("get_ci_weekly_cost_category_share", "categories"),
    ]:
        def record_read(*args, _label=label, **kwargs):
            reads.append(_label)
            return {}

        monkeypatch.setattr(cost_queries, name, record_read)

    response = api_client.get("/api/v1/pages/ci-weekly-cost", params={"section": section})

    assert reads == expected_reads
    assert response.status_code == (422 if section == "invalid" else 200)
    if response.status_code == 200:
        assert set(response.json()) == expected_fields | {
            "meta", "last_complete_week", "previous_complete_week", "last_complete_month"
        }


@pytest.mark.parametrize(("path", "params", "query_count"), [
    ("/api/v1/pages/weekly-cost", {"include_trend": "false"}, 2),
    ("/api/v1/pages/weekly-cost", {}, 3),
    ("/api/v1/pages/weekly-cost/trend", {}, 1),
    ("/api/v1/pages/weekly-cost/allocation", {"period": "week"}, 1),
])
def test_qa_weekly_cost_aggregates_before_one_public_lineage_probe(
    sqlite_engine, api_client, monkeypatch, path, params, query_count
):
    monkeypatch.setenv("CI_DASHBOARD_DB_URL", "sqlite+pysqlite:///:memory:")
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 12, 21))
    _insert_cost_source(
        sqlite_engine, vendor="gcp", account_id="dynamic-qa", purpose="QA",
    )
    reads = []

    def capture(_connection, _cursor, statement, _parameters, context, _executemany):
        if "cost_attribution_daily c" in statement:
            reads.append(str(context.compiled.statement))

    event.listen(sqlite_engine, "before_cursor_execute", capture)
    try:
        response = api_client.get(path, params=params)
    finally:
        event.remove(sqlite_engine, "before_cursor_execute", capture)

    assert response.status_code == 200
    assert len(reads) == query_count
    for statement in reads:
        assert statement.count("FROM cost_bq_export_summary_daily") == 1
        base, correction = statement.split("UNION ALL")
        assert "cost_bq_export_summary_daily" not in base
        assert "cost_sources" not in statement  # Metadata is resolved before the fact scan.
        assert "SUM(" in base and "GROUP BY c.vendor, c.account_id, c.usage_date" in base
        assert statement.count("c.usage_date BETWEEN :start_date AND :end_date") == 2
        assert "ROUND(c.list_cost / 6.5, 13)" in base
        assert "/*+ INL_JOIN(pub_source@pub) */" in correction
        assert "SELECT /*+ QB_NAME(pub) */ 1 FROM" in correction
        assert "AND c.list_cost <> 0" in correction
        assert "CASE WHEN (c.sku_name LIKE" in correction
        for column in ("vendor", "account_id", "usage_date"):
            assert f"pub_source.{column} = c.{column}" in correction
        assert "pub_source.source_row_hash = c.source_summary_row_hash" in correction
        assert "pub_source.source_schema_version = 'pub_ci_qa_usd_v1'" in correction


@pytest.mark.parametrize("dimensions", [False, True])
@pytest.mark.parametrize(("fact", "sources", "expected"), [
    ({}, [{}], "13"),
    ({}, [{}, {"export_partition_date": "2026-12-12"}], "13"),
    ({}, [], "0"),
    ({}, [{"vendor": "aws"}], "0"),
    ({}, [{"account_id": "other"}], "0"),
    ({}, [{"usage_date": "2026-12-09"}], "0"),
    ({}, [{"source_row_hash": "other"}], "0"),
    ({}, [{"source_schema_version": "legacy"}], "0"),
    ({"source_summary_row_hash": None}, [{}], "0"),
    ({"list_cost": None}, [{}], "0"),
    ({"list_cost": 0}, [{}], "0"),
    ({"list_cost": -13}, [{}], "-13"),
    ({"sku_name": None}, [], "13"),
    ({"currency": "CNY", "list_cost": 1}, [{}], "0.1538461538462"),
    ({"currency": "CNY", "list_cost": -1}, [{}], "-0.1538461538462"),
    ({"currency": "CNY", "sku_name": "ordinary", "list_cost": 1}, [],
     "0.1538461538462"),
    ({"vendor": "tencent", "currency": "CNY"}, [], "2"),
])
def test_qa_weekly_cost_daily_and_dimensions_preserve_lineage_and_row_scale(
    sqlite_engine, fact, sources, expected, dimensions
):
    vendor = fact.get("vendor", "gcp")
    _insert_cost_source(
        sqlite_engine, vendor=vendor, account_id="pingcap-testing-account", purpose="QA",
    )
    _insert_ci_overview_facts(sqlite_engine, [fact, fact], sources)
    with sqlite_engine.begin() as connection:
        connection.execute(text("""
            UPDATE cost_attribution_daily
            SET group_id = id, owner = 'owner-' || id, project = 'project-' || id,
                repo = 'repo-' || id
        """))
        clause = cost_queries._weekly_cost_qa_source_clause(connection)
        if dimensions:
            rows = cost_queries._weekly_cost_allocation_dimension_rows(
                connection, date(2026, 12, 10), date(2026, 12, 10), qa_source_clause=clause,
            )
            assert {(r["group_id"], r["owner"], r["project"], r["repo"]) for r in rows} == {
                (1, "owner-1", "project-1", "repo-1"),
                (2, "owner-2", "project-2", "repo-2"),
            }
            assert [Decimal(str(r["list_cost"])) for r in rows] == [Decimal(expected)] * 2
        else:
            items = cost_queries._weekly_cost_active_source_items(connection, qa_source_clause=clause)
            rows = cost_queries._weekly_cost_list_cost_rows(
                connection, [(item["vendor"], item["account_id"]) for item in items],
                date(2026, 12, 10), date(2026, 12, 10),
            )
            assert len(rows) == 1
            assert Decimal(str(rows[0]["list_cost"])) == Decimal(expected) * 2


def test_ci_weekly_cost_overview_checks_public_lineage_once(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 12, 19))
    _insert_ci_weekly_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        budget_name="CI overview active plan",
    )
    reads = []

    def capture(_connection, _cursor, statement, _parameters, context, _executemany):
        if "FROM cost_attribution_daily c" in statement:
            reads.append((statement, context.compiled_parameters))

    event.listen(sqlite_engine, "before_cursor_execute", capture)
    try:
        response = api_client.get("/api/v1/pages/ci-weekly-cost", params={"section": "overview"})
    finally:
        event.remove(sqlite_engine, "before_cursor_execute", capture)

    assert response.status_code == 200
    assert len(reads) == 1  # Both overview panels still share one daily-cost query.
    statement, parameters = reads[0]
    assert statement.count("FROM cost_bq_export_summary_daily") == 1
    assert statement.count("c.usage_date BETWEEN") == 2
    base, correction = statement.split("UNION ALL")
    assert "cost_bq_export_summary_daily" not in base
    assert "INL_JOIN" not in base and "QB_NAME" not in base
    correction_sql = " ".join(correction.split())
    assert correction_sql.startswith("SELECT /*+ INL_JOIN(pub_source@pub) */ c.vendor,")
    assert statement.count("/*+ INL_JOIN(") == statement.count("/*+ QB_NAME(") == 1
    exists_sql = correction_sql.split("AND EXISTS (", 1)[1].lstrip()
    assert exists_sql.startswith(
        "SELECT /*+ QB_NAME(pub) */ 1 FROM cost_bq_export_summary_daily pub_source "
    )
    assert "WHERE c.vendor = 'gcp' AND c.account_id = 'pingcap-testing-account'" in correction
    assert (
        "AND CASE WHEN (c.sku_name LIKE 'Compute Flexible Committed Use Discounts%') "
        "THEN 1 ELSE 0 END = 1"
    ) in correction_sql
    assert "AND c.list_cost <> 0" in correction_sql
    assert parameters == [{"start_date": date(2026, 9, 1), "end_date": date(2026, 12, 19)}]
    payload = response.json()
    assert payload["meta"]["calendar_timezone"] == "UTC"
    assert payload["last_complete_week"] == {
        "start_date": "2026-12-06", "end_date": "2026-12-12",
    }
    assert payload["last_complete_month"] == {
        "start_date": "2026-11-01", "end_date": "2026-11-30",
    }
    assert payload["budget_period_cost"]["accounts"][0]["period"] == {
        "start_date": "2026-09-01", "end_date": "2026-12-19",
    }


def _insert_ci_overview_facts(sqlite_engine, facts, sources=()) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO cost_attribution_daily (
                usage_date, vendor, account_id, sku_name, list_cost, net_cost, currency,
                source_summary_row_hash, dimension_hash, attribution_source, attribution_status
            ) VALUES (
                :usage_date, :vendor, :account_id, :sku_name, :list_cost, :net_cost, :currency,
                :source_summary_row_hash, :dimension_hash, 'fixture', 'matched'
            )
        """), [
            {
                "usage_date": "2026-12-10", "vendor": "gcp",
                "account_id": "pingcap-testing-account",
                "sku_name": "Compute Flexible Committed Use Discounts test",
                "list_cost": 13, "net_cost": 6.5, "currency": "USD",
                "source_summary_row_hash": "lineage", "dimension_hash": f"overview-{index}",
                **fact,
            }
            for index, fact in enumerate(facts)
        ])
        if sources:
            connection.execute(text("""
                INSERT INTO cost_bq_export_summary_daily (
                    vendor, account_id, usage_date, export_partition_date,
                    source_row_hash, source_schema_version
                ) VALUES (
                    :vendor, :account_id, :usage_date, :export_partition_date,
                    :source_row_hash, :source_schema_version
                )
            """), [
                {
                    "vendor": "gcp", "account_id": "pingcap-testing-account",
                    "usage_date": "2026-12-10", "export_partition_date": "2026-12-11",
                    "source_row_hash": "lineage", "source_schema_version": "pub_ci_qa_usd_v1",
                    **source,
                }
                for source in sources
            ])


@pytest.mark.parametrize(
    ("fact", "sources", "expected_list", "expected_net"),
    [
        pytest.param({}, [], 0, 6.5, id="legacy-cud-keeps-net"),
        pytest.param({}, [{}], 13, 6.5, id="public-cud"),
        pytest.param({}, [{}, {"export_partition_date": "2026-12-12"}], 13, 6.5,
                     id="duplicate-export-does-not-multiply"),
        pytest.param({}, [{"usage_date": "2026-12-09"}], 0, 6.5, id="same-hash-wrong-day"),
        pytest.param({}, [{"account_id": "other"}], 0, 6.5, id="same-hash-wrong-account"),
        pytest.param({}, [{"vendor": "aws"}], 0, 6.5, id="same-hash-wrong-vendor"),
        pytest.param({}, [{"source_schema_version": "legacy"}], 0, 6.5, id="wrong-profile"),
        pytest.param({}, [{"source_row_hash": "unrelated"}], 0, 6.5, id="wrong-hash"),
        pytest.param({"source_summary_row_hash": None}, [{"source_row_hash": ""}], 0, 6.5,
                     id="null-lineage-does-not-match-empty"),
        pytest.param({"sku_name": None}, [], 13, 6.5, id="null-sku-is-not-cud"),
        pytest.param({"sku_name": "Compute Flexible Committed Use Discount"}, [], 13, 6.5,
                     id="similar-sku-is-not-cud"),
        pytest.param({"currency": "CNY"}, [{}], 2, 1, id="public-cud-cny"),
        pytest.param({"currency": "CNY"}, [], 0, 1, id="legacy-cud-cny"),
        pytest.param({"list_cost": None, "net_cost": None}, [{}], 0, 0, id="null-amounts"),
        pytest.param({"list_cost": None}, [{}], 0, 6.5, id="null-list-keeps-net"),
        pytest.param({"net_cost": None}, [{}], 13, 0, id="null-net-keeps-list"),
        pytest.param({"list_cost": -13, "net_cost": -6.5, "currency": "CNY"}, [{}], -2, -1,
                     id="negative-public-cud-cny"),
        pytest.param({"list_cost": -13, "net_cost": -6.5, "sku_name": "adjustment"}, [],
                     -13, -6.5, id="negative-ordinary-adjustment"),
        pytest.param({"vendor": "tencent", "account_id": "100050658403", "currency": "CNY"},
                     [], 2, 1, id="tencent-does-not-exclude-cud-names"),
        pytest.param({"account_id": "other"}, [{"account_id": "other"}], 0, 0,
                     id="foreign-gcp-account"),
        pytest.param({"account_id": "100050658403"}, [], 0, 0, id="wrong-vendor-account-pair"),
        pytest.param({"vendor": "tencent"}, [], 0, 0, id="wrong-tencent-account"),
        pytest.param({"vendor": "aws"}, [], 0, 0, id="foreign-vendor"),
    ],
)
def test_ci_weekly_overview_lineage_amounts_match_shared_reports(
    sqlite_engine, api_client, monkeypatch, fact, sources, expected_list, expected_net
):
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 12, 19))
    for vendor, account_id, basis in [
        ("gcp", "pingcap-testing-account", "list_cost"),
        ("tencent", "100050658403", "net_cost"),
    ]:
        _insert_cost_source(sqlite_engine, vendor=vendor, account_id=account_id, purpose="QA")
        _insert_ci_weekly_cost_budget(
            sqlite_engine, vendor=vendor, account_id=account_id,
            budget_name=f"CI {vendor} lineage plan", cost_basis=basis,
        )
    _insert_ci_overview_facts(sqlite_engine, [fact], sources)

    response = api_client.get("/api/v1/pages/ci-weekly-cost", params={"section": "overview"})

    assert response.status_code == 200
    payload = response.json()
    history = {
        (series["cost_source"], series["cost_metric"]): series["points"][-1]["cost"]
        for series in payload["weekly_cost_history"]["series"]
    }
    is_tencent = fact.get("vendor") == "tencent"
    assert history == {
        ("gcp:pingcap-testing-account", "list_cost"): 0 if is_tencent else expected_list,
        ("gcp:pingcap-testing-account", "net_cost"): 0 if is_tencent else expected_net,
        ("tencent:100050658403", "list_cost"): expected_list if is_tencent else 0,
        ("tencent:100050658403", "net_cost"): expected_net if is_tencent else 0,
    }
    expected_basis = [0 if is_tencent else expected_list, expected_net if is_tencent else 0]
    assert [a["last_complete_week"]["actual_cost"] for a in payload["accounts"]] == expected_basis
    assert [a["points"][-1]["cumulative_budget_basis_cost"]
            for a in payload["budget_period_cost"]["accounts"]] == expected_basis

    full = api_client.get("/api/v1/pages/ci-weekly-cost")
    qa = api_client.get("/api/v1/pages/weekly-cost")
    cost = api_client.get("/api/v1/pages/cost-trend", params={
        "start_date": "2026-12-06", "end_date": "2026-12-12", "granularity": "day",
        "cost_source": "gcp:pingcap-testing-account,tencent:100050658403",
    })
    assert full.status_code == qa.status_code == cost.status_code == 200
    for key, value in payload.items():
        assert full.json()[key] == value
    assert [a["total_cost"] for a in full.json()["last_week_category_share"]["accounts"]] == (
        expected_basis
    )
    assert qa.json()["summary"]["last_week_cost"] == expected_list
    assert cost.json()["meta"]["summary"]["list_cost"] == expected_list
    assert cost.json()["meta"]["summary"]["net_cost"] == expected_net


@pytest.mark.parametrize(
    ("fact", "sources", "row_count", "expected_list", "expected_net"),
    [
        pytest.param(
            {"vendor": "tencent", "account_id": "100050658403", "currency": "CNY",
             "list_cost": 1, "net_cost": -1}, [], 2,
            "0.3076923076924", "-0.3076923076924", id="tencent-row-scale-before-sum",
        ),
        pytest.param(
            {"vendor": "tencent", "account_id": "100050658403", "currency": "CNY",
             "list_cost": 0.000000001, "net_cost": -0.000000001}, [], 2,
            "0.0000000003076", "-0.0000000003076", id="tiny-native-nine-place-input",
        ),
        pytest.param(
            {"currency": "CNY", "list_cost": 1, "net_cost": -1}, [{}], 2,
            "0.3076923076924", "-0.3076923076924", id="public-cud-correction-row-scale",
        ),
        pytest.param(
            {"currency": "CNY", "list_cost": 0, "net_cost": 1}, [{}], 2,
            "0", "0.3076923076924", id="zero-only-public-day-keeps-all-net",
        ),
        pytest.param(
            {"currency": "CNY", "list_cost": 1, "net_cost": -1}, [], 2,
            "0", "-0.3076923076924", id="legacy-cud-keeps-row-scale-net",
        ),
        pytest.param(
            {"currency": "CNY", "sku_name": None, "list_cost": 1, "net_cost": -1}, [], 2,
            "0.3076923076924", "-0.3076923076924", id="null-sku-base-row-scale",
        ),
        pytest.param(
            {"currency": "CNY", "list_cost": None, "net_cost": None}, [{}], 2,
            "0", "0", id="null-cny-values-stay-zero",
        ),
        pytest.param(
            {"currency": "USD", "sku_name": None,
             "list_cost": 1.234567891, "net_cost": -1.000000001}, [], 1,
            "1.234567891", "-1.000000001", id="non-cny-native-amount-unchanged",
        ),
    ],
)
def test_ci_weekly_overview_materializes_native_cny_row_scale_before_sum(
    sqlite_engine, api_client, monkeypatch, fact, sources, row_count, expected_list, expected_net
):
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 12, 19))
    _insert_ci_overview_facts(sqlite_engine, [fact] * row_count, sources)
    observed_rows = []

    def observe_daily_rows(_connection, cursor, _statement, _parameters, _context, _executemany):
        columns = [column[0] for column in cursor.description or ()]
        if columns != ["vendor", "account_id", "usage_date", "list_cost", "net_cost"]:
            return

        def record_row(_cursor, row):
            observed_rows.append((Decimal(str(row[3])), Decimal(str(row[4]))))
            return row  # Observe the exact rows consumed by the API, without changing them.

        cursor.row_factory = record_row

    event.listen(sqlite_engine, "after_cursor_execute", observe_daily_rows)
    try:
        response = api_client.get("/api/v1/pages/ci-weekly-cost", params={"section": "overview"})
    finally:
        event.remove(sqlite_engine, "after_cursor_execute", observe_daily_rows)

    assert response.status_code == 200
    # JSON hides this bug at cents. Two native13 quotients sum to .3076923076924,
    # whereas rounding only their aggregate quotient gives .3076923076923.
    assert observed_rows == [(Decimal(expected_list), Decimal(expected_net))]


def test_ci_weekly_overview_converts_each_row_before_adding_public_cud(
    sqlite_engine, api_client, monkeypatch
):
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 12, 19))
    for vendor, account_id, basis in [
        ("gcp", "pingcap-testing-account", "list_cost"),
        ("tencent", "100050658403", "net_cost"),
    ]:
        _insert_ci_weekly_cost_budget(
            sqlite_engine, vendor=vendor, account_id=account_id,
            budget_name=f"CI {vendor} mixed currency plan", cost_basis=basis,
        )
    _insert_ci_overview_facts(sqlite_engine, [
        {"sku_name": "ordinary", "list_cost": 10, "net_cost": 8},
        {"currency": "CNY", "list_cost": 65, "net_cost": -13},
        {"sku_name": None, "currency": "CNY", "list_cost": 13, "net_cost": 6.5},
        {"list_cost": 100, "net_cost": -5, "source_summary_row_hash": "legacy"},
        {"list_cost": -1, "net_cost": -1},  # A second allocation of the same public lineage.
        {"sku_name": None, "list_cost": None, "net_cost": None},
        {"vendor": "tencent", "account_id": "100050658403", "list_cost": 5, "net_cost": 4},
        {"vendor": "tencent", "account_id": "100050658403", "currency": "CNY",
         "list_cost": 65, "net_cost": 32.5},
    ], [{}, {"export_partition_date": "2026-12-12"}])

    response = api_client.get("/api/v1/pages/ci-weekly-cost", params={"section": "overview"})

    assert response.status_code == 200
    payload = response.json()
    # GCP list=10+65/6.5+13/6.5-1; net=8-13/6.5+6.5/6.5-5-1.
    # Tencent list=5+65/6.5; net=4+32.5/6.5. Duplicate exports never duplicate allocations.
    assert {
        (s["cost_source"], s["cost_metric"]): s["points"][-1]["cost"]
        for s in payload["weekly_cost_history"]["series"]
    } == {
        ("gcp:pingcap-testing-account", "list_cost"): 21,
        ("gcp:pingcap-testing-account", "net_cost"): 1,
        ("tencent:100050658403", "list_cost"): 15,
        ("tencent:100050658403", "net_cost"): 9,
    }
    assert [a["last_complete_week"]["actual_cost"] for a in payload["accounts"]] == [21, 9]
    assert [a["points"][-1]["cumulative_budget_basis_cost"]
            for a in payload["budget_period_cost"]["accounts"]] == [21, 9]


def test_ci_weekly_overview_public_cud_keeps_calendar_and_plan_boundaries(
    sqlite_engine, api_client, monkeypatch
):
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 12, 19))
    dates_and_amounts = [
        ("2026-08-31", 1000), ("2026-09-01", 10), ("2026-10-31", 20),
        ("2026-11-01", 30), ("2026-11-30", 40), ("2026-12-05", 50),
        ("2026-12-06", 60), ("2026-12-12", 70), ("2026-12-13", 80),
        ("2026-12-19", 90), ("2026-12-20", 2000),
    ]
    facts, sources = [], []
    for vendor, account_id, basis in [
        ("gcp", "pingcap-testing-account", "list_cost"),
        ("tencent", "100050658403", "net_cost"),
    ]:
        _insert_ci_weekly_cost_budget(
            sqlite_engine, vendor=vendor, account_id=account_id,
            budget_name=f"CI {vendor} boundary plan", cost_basis=basis,
        )
        for usage_date, amount in dates_and_amounts:
            facts.append({
                "vendor": vendor, "account_id": account_id, "usage_date": usage_date,
                "list_cost": amount if vendor == "gcp" else amount * 13,
                "net_cost": amount * 2 if vendor == "gcp" else amount * 6.5,
                "currency": "USD" if vendor == "gcp" else "CNY",
            })
            if vendor == "gcp":
                sources.append({"usage_date": usage_date, "export_partition_date": usage_date})
    _insert_ci_overview_facts(sqlite_engine, facts, sources)

    response = api_client.get("/api/v1/pages/ci-weekly-cost", params={"section": "overview"})

    assert response.status_code == 200
    payload = response.json()
    # Independent dollar totals: last week=60+70, November=30+40, plan-to-today=10+...+90.
    for account in payload["accounts"]:
        assert account["last_complete_week"] == {
            "actual_cost": 130, "period_budget": 700, "utilization_pct": 18.57,
        }
        assert account["week_wow_pct"] == 44.44
        assert account["last_complete_month"] == {
            "actual_cost": 70, "period_budget": 3000, "utilization_pct": 2.33,
        }
    for account in payload["budget_period_cost"]["accounts"]:
        assert account["period"] == {"start_date": "2026-09-01", "end_date": "2026-12-19"}
        assert account["points"][0]["budget_basis_cost"] == 10
        assert account["points"][-1] == {
            "week_start": "2026-12-13", "budget_basis_cost": 170,
            "cumulative_budget_basis_cost": 450,
        }
    for series in payload["weekly_cost_history"]["series"]:
        multiplier = 1 if (
            (series["cost_source"], series["cost_metric"]) in {
                ("gcp:pingcap-testing-account", "list_cost"),
                ("tencent:100050658403", "net_cost"),
            }
        ) else 2
        assert [p["cost"] for p in series["points"]] == [
            value * multiplier for value in [0, 20, 30, 0, 0, 0, 90, 130]
        ]


def test_ci_weekly_cost_report_uses_each_plan_budget_basis(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 9, 23))
    for vendor, account_id in [
        ("gcp", "pingcap-testing-account"),
        ("tencent", "100050658403"),
    ]:
        _insert_cost_source(
            sqlite_engine,
            vendor=vendor,
            account_id=account_id,
            display_name=f"{vendor}-{account_id}",
            purpose="CI",
        )
    _insert_ci_weekly_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        budget_name="PingCAP CICD H1 GCP 2026",
        period_start_date="2026-08-01",
        period_end_date="2026-08-31",
        budget_amount=3100,
    )
    _insert_ci_weekly_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        budget_name="PingCAP CICD H2 GCP 2026",
        label_filters={},
    )
    _insert_ci_weekly_cost_budget(
        sqlite_engine,
        vendor="tencent",
        account_id="100050658403",
        budget_name="PingCAP CICD H2 Tencent 2026",
        cost_basis="net_cost",
        budget_amount=84000,
    )
    for index, (usage_date, vendor, account_id, list_cost, net_cost, sku_name) in enumerate(
        [
            ("2026-08-10", "gcp", "pingcap-testing-account", 310, 300, "runner"),
            ("2026-08-10", "tencent", "100050658403", 650, 3250, "runner"),
            ("2026-09-02", "gcp", "pingcap-testing-account", 100, 80, "runner"),
            ("2026-09-02", "tencent", "100050658403", 650, 3250, "runner"),
            ("2026-09-16", "gcp", "pingcap-testing-account", 100, 80, "runner"),
            (
                "2026-09-16",
                "gcp",
                "pingcap-testing-account",
                500,
                50,
                "Compute Flexible Committed Use Discounts v1",
            ),
            ("2026-09-16", "tencent", "100050658403", 650, 3250, "runner"),
        ]
    ):
        _insert_cost_attribution(
            sqlite_engine,
            usage_date=usage_date,
            vendor=vendor,
            account_id=account_id,
            repo="tidb",
            group_id=None,
            project="ci",
            list_cost=list_cost,
            net_cost=net_cost,
            sku_name=sku_name,
            dimension_hash=f"ci-weekly-{index}",
        )
    with sqlite_engine.begin() as connection:
        connection.execute(
            text("UPDATE cost_attribution_daily SET currency = 'CNY' WHERE vendor = 'tencent'")
        )

    response = api_client.get("/api/v1/pages/ci-weekly-cost")

    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"] == {
        "calendar_timezone": "UTC",
        "cost_metric": "budget_basis_spend",
    }
    assert [item["cost_source"] for item in payload["accounts"]] == [
        "gcp:pingcap-testing-account",
        "tencent:100050658403",
    ]
    assert [item["cost_basis"] for item in payload["accounts"]] == ["list_cost", "net_cost"]
    assert "display_name" not in payload["accounts"][0]
    assert payload["last_complete_week"] == {
        "start_date": "2026-09-13",
        "end_date": "2026-09-19",
    }
    assert payload["previous_complete_week"] == {
        "start_date": "2026-09-06",
        "end_date": "2026-09-12",
    }
    assert payload["accounts"][0]["week_wow_pct"] is None
    assert payload["accounts"][1]["week_wow_pct"] is None
    assert payload["accounts"][0]["last_complete_week"] == {
        "actual_cost": 100.0,
        "period_budget": 700.0,
        "utilization_pct": 14.29,
    }
    assert payload["accounts"][1]["last_complete_week"] == {
        "actual_cost": 500.0,
        "period_budget": 2773.58,
        "utilization_pct": 18.03,
    }
    assert payload["accounts"][0]["last_complete_month"] == {
        "actual_cost": 310.0,
        "period_budget": 3100.0,
        "utilization_pct": 10.0,
    }
    assert payload["accounts"][1]["last_complete_month"] == {
        "actual_cost": 500.0,
        "period_budget": None,
        "utilization_pct": None,
    }
    assert "actual_list_cost" not in payload["accounts"][0]["last_complete_week"]
    assert payload["last_week_cost_share"] == {
        "metric": "list_cost",
        "total_list_cost": 200.0,
        "teams": {
            "items": [
                {
                    "key": "team:none",
                    "name": "(no team)",
                    "value": 200.0,
                    "interactive": False,
                    "share_pct": 100.0,
                }
            ]
        },
        "repos": {
            "items": [
                {
                    "key": "repo:tidb",
                    "name": "tidb",
                    "value": 200.0,
                    "interactive": False,
                    "share_pct": 100.0,
                }
            ]
        },
    }
    categories = payload["last_week_category_share"]
    assert categories["period"] == payload["last_complete_week"]
    category_accounts = {item["vendor"]: item for item in categories["accounts"]}
    assert category_accounts["gcp"]["cost_basis"] == "list_cost"
    assert category_accounts["gcp"]["total_cost"] == 100.0
    assert category_accounts["tencent"]["cost_basis"] == "net_cost"
    assert category_accounts["tencent"]["total_cost"] == 500.0
    for account in category_accounts.values():
        assert sum(item["value"] for item in account["items"]) == account["total_cost"]
        assert account["observed_dates"] == ["2026-09-16"]
        assert len(account["missing_dates"]) == 6

    history = payload["weekly_cost_history"]
    assert history["period"] == {"start_date": "2026-07-26", "end_date": "2026-09-19"}
    assert history["budget_points"] == [
        {"week_start": "2026-07-26", "period_budget": None},
        {"week_start": "2026-08-02", "period_budget": None},
        {"week_start": "2026-08-09", "period_budget": None},
        {"week_start": "2026-08-16", "period_budget": None},
        {"week_start": "2026-08-23", "period_budget": None},
        {"week_start": "2026-08-30", "period_budget": 2681.13},
        {"week_start": "2026-09-06", "period_budget": 3473.58},
        {"week_start": "2026-09-13", "period_budget": 3473.58},
    ]
    assert [(item["cost_source"], item["cost_metric"]) for item in history["series"]] == [
        ("gcp:pingcap-testing-account", "list_cost"),
        ("tencent:100050658403", "list_cost"),
        ("gcp:pingcap-testing-account", "net_cost"),
        ("tencent:100050658403", "net_cost"),
    ]
    assert [point["cost"] for point in history["series"][0]["points"]] == [
        0.0,
        0.0,
        310.0,
        0.0,
        0.0,
        100.0,
        0.0,
        100.0,
    ]
    assert [point["cost"] for point in history["series"][2]["points"]][-1] == 130.0
    assert [point["cost"] for point in history["series"][3]["points"]][-1] == 500.0
    assert payload["budget_period_cost"] == {
        "metric": "budget_basis_spend",
        "accounts": [
            {
                "cost_source": "gcp:pingcap-testing-account",
                "cost_basis": "list_cost",
                "period": {"start_date": "2026-09-01", "end_date": "2026-09-23"},
                "total_budget": 21200.0,
                "points": [
                    {
                        "week_start": "2026-08-30",
                        "budget_basis_cost": 100.0,
                        "cumulative_budget_basis_cost": 100.0,
                    },
                    {
                        "week_start": "2026-09-06",
                        "budget_basis_cost": 0.0,
                        "cumulative_budget_basis_cost": 100.0,
                    },
                    {
                        "week_start": "2026-09-13",
                        "budget_basis_cost": 100.0,
                        "cumulative_budget_basis_cost": 200.0,
                    },
                    {
                        "week_start": "2026-09-20",
                        "budget_basis_cost": 0.0,
                        "cumulative_budget_basis_cost": 200.0,
                    },
                ],
            },
            {
                "cost_source": "tencent:100050658403",
                "cost_basis": "net_cost",
                "period": {"start_date": "2026-09-01", "end_date": "2026-09-23"},
                "total_budget": 84000.0,
                "points": [
                    {
                        "week_start": "2026-08-30",
                        "budget_basis_cost": 500.0,
                        "cumulative_budget_basis_cost": 500.0,
                    },
                    {
                        "week_start": "2026-09-06",
                        "budget_basis_cost": 0.0,
                        "cumulative_budget_basis_cost": 500.0,
                    },
                    {
                        "week_start": "2026-09-13",
                        "budget_basis_cost": 500.0,
                        "cumulative_budget_basis_cost": 1000.0,
                    },
                    {
                        "week_start": "2026-09-20",
                        "budget_basis_cost": 0.0,
                        "cumulative_budget_basis_cost": 1000.0,
                    },
                ],
            },
        ],
    }
    assert "list_cost" not in payload["budget_period_cost"]["accounts"][0]["points"][0]
    for section, fields in [
        ("overview", ["accounts", "budget_period_cost", "weekly_cost_history"]),
        ("share", ["last_week_cost_share"]),
        ("categories", ["last_week_category_share"]),
    ]:
        partial = api_client.get("/api/v1/pages/ci-weekly-cost", params={"section": section})
        assert partial.status_code == 200
        for field in ["meta", "last_complete_week", *fields]:
            assert partial.json()[field] == payload[field]


def test_weekly_cost_report_uses_current_budget_plan_membership_schema(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 7, 20))
    _insert_cost_source(
        sqlite_engine,
        vendor="aws",
        account_id="qa-aws",
        display_name="qa-aws",
        purpose="QA",
    )
    for index, (project, list_cost) in enumerate(
        [("Alpha", 100), ("Beta", 50), ("Unplanned", 30)]
    ):
        _insert_cost_attribution(
            sqlite_engine,
            usage_date="2026-07-13",
            vendor="aws",
            account_id="qa-aws",
            repo="tidb",
            group_id=None,
            project=project,
            list_cost=list_cost,
            net_cost=list_cost,
            dimension_hash=f"weekly-current-budget-{index}",
        )
    for budget_name, amount, projects, group_id in [
        ("QA Alpha and Beta plan", 7300, '["Alpha", "Beta"]', None),
        ("Unsupported filtered plan", 3650, None, 1),
    ]:
        _insert_cost_budget(
            sqlite_engine,
            vendor="aws",
            account_id="qa-aws",
            period_start_date="2026-01-01",
            period_end_date="2026-12-31",
            budget_amount=amount,
            budget_name=budget_name,
        )
        with sqlite_engine.begin() as connection:
            connection.execute(
                text(
                    """
                    UPDATE cost_budgets
                    SET accounts = :accounts,
                        projects = :projects,
                        team = :team,
                        platform = :platform,
                        group_id = :group_id
                    WHERE budget_name IS :budget_name
                    """
                ),
                {
                    "accounts": '["qa-aws"]',
                    "projects": projects,
                    "team": "Efficiency & Quality",
                    "platform": "QA",
                    "group_id": group_id,
                    "budget_name": budget_name,
                },
            )
    _insert_cost_budget(
        sqlite_engine,
        vendor="aws",
        account_id="qa-aws",
        period_start_date="2026-07-20",
        period_end_date="2026-12-31",
        budget_amount=3650,
        budget_name="Other source-wide QA budget",
    )
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                UPDATE cost_budgets
                SET accounts = :accounts,
                    team = :team,
                    platform = :platform
                WHERE budget_name = :budget_name
                """
            ),
            {
                "accounts": '["qa-aws"]',
                "team": "Efficiency & Quality",
                "platform": "QA",
                "budget_name": "Other source-wide QA budget",
            },
        )

    response = api_client.get("/api/v1/pages/weekly-cost")
    trend_response = api_client.get("/api/v1/pages/weekly-cost/trend")
    current_month_response = api_client.get(
        "/api/v1/pages/weekly-cost/allocation",
        params={"period": "current_month"},
    )

    assert response.status_code == 200
    assert trend_response.status_code == 200
    assert current_month_response.status_code == 200
    assert response.json()["summary"]["last_week_cost"] == 180.0
    assert trend_response.json()["budget_period_cost"]["total_budget"] == 7300.0
    assert trend_response.json()["budget_period_cost"]["period"] == {
        "start_date": "2026-01-01",
        "end_date": "2026-07-20",
    }
    assert trend_response.json()["budget_period_cost"]["points"][-2:] == [
        {"week_start": "2026-07-12", "list_cost": 150.0, "cumulative_list_cost": 150.0},
        {"week_start": "2026-07-19", "list_cost": 0.0, "cumulative_list_cost": 150.0},
    ]
    assert current_month_response.json()["budget_pace"]["overall"]["actual_list_cost"] == 150.0
    budget_pace = response.json()["budget_pace"]
    assert budget_pace["overall"] == {
        "actual_list_cost": 150.0,
        "period_budget": 140.0,
        "utilization_pct": 107.14,
    }
    for plan in budget_pace["projects"]:
        for allocation in plan.get("project_account_usage", []):
            daily_list_cost = allocation.pop("daily_list_cost")
            assert [point["date"] for point in daily_list_cost] == [
                "2026-07-12",
                "2026-07-13",
                "2026-07-14",
                "2026-07-15",
                "2026-07-16",
                "2026-07-17",
                "2026-07-18",
            ]
            assert [point["list_cost"] for point in daily_list_cost] == [
                0.0,
                allocation["actual_list_cost"],
                0.0,
                0.0,
                0.0,
                0.0,
                0.0,
            ]
            assert [point["cumulative_list_cost"] for point in daily_list_cost] == [
                0.0, *[allocation["actual_list_cost"]] * 6
            ]
    assert budget_pace["projects"] == [
        {
            "key": "budget-plan:1",
            "name": "QA Alpha and Beta plan",
            "actual_list_cost": 150.0,
            "period_budget": 140.0,
            "utilization_pct": 107.14,
            "project_account_usage": [
                {
                    "key": "project-account:Alpha:aws:qa-aws",
                    "project": "Alpha",
                    "vendor": "aws",
                    "account_id": "qa-aws",
                    "actual_list_cost": 100.0,
                    "utilization_pct": 71.43,
                },
                {
                    "key": "project-account:Beta:aws:qa-aws",
                    "project": "Beta",
                    "vendor": "aws",
                    "account_id": "qa-aws",
                    "actual_list_cost": 50.0,
                    "utilization_pct": 35.71,
                },
            ],
        },
        {
            "key": "project:Unplanned",
            "name": "Unplanned",
            "actual_list_cost": 30.0,
            "period_budget": None,
            "utilization_pct": None,
        },
    ]
    assert budget_pace["team_cost"] == {
        "metric": "list_cost",
        "total_list_cost": 180.0,
        "items": [
            {
                "key": "team:none",
                "name": "(no team)",
                "actual_list_cost": 180.0,
                "share_pct": 100.0,
                "interactive": False,
            }
        ],
    }


def test_weekly_cost_budget_plan_actual_uses_only_its_date_overlap() -> None:
    dimensions = {
        "source_project_values": {
            ("aws", "qa-aws", date(2026, 7, 13), "Alpha"): 100,
            ("aws", "qa-aws", date(2026, 7, 14), "Alpha"): 50,
        }
    }

    actual = cost_queries._weekly_cost_scoped_actual(
        dimensions,
        {("aws", "qa-aws")},
        {"Alpha"},
        date(2026, 7, 14),
        date(2026, 7, 19),
    )

    assert actual == 50


def test_weekly_cost_product_budget_plans_only_include_project_budgets() -> None:
    plans = cost_queries._weekly_cost_product_budget_plans(
        [
            {
                "vendor": "aws",
                "accounts": '["qa-aws"]',
                "projects": '["Alpha"]',
                "period_start_date": "2026-01-01",
                "period_end_date": "2026-12-31",
                "label_filters": {"project": "Alpha"},
                "group_id": None,
                "manager_id": None,
                "repo": None,
                "budget_amount": 100,
            },
            {
                "vendor": "aws",
                "accounts": '["qa-aws"]',
                "projects": None,
                "period_start_date": "2026-01-01",
                "period_end_date": "2026-12-31",
                "label_filters": None,
                "group_id": None,
                "manager_id": None,
                "repo": None,
                "budget_amount": 999,
            },
        ],
        {("aws", "qa-aws")},
        date(2026, 7, 20),
    )

    assert plans == [
        (
            ({("aws", "qa-aws")}, {"Alpha"}, date(2026, 1, 1), date(2026, 7, 20)),
            Decimal("100"),
        )
    ]


def test_weekly_cost_budget_scoped_actual_deduplicates_overlapping_plans() -> None:
    dimensions = {
        "source_project_values": {
            ("aws", "qa-aws", date(2026, 7, 13), "Alpha"): Decimal("100"),
            ("aws", "qa-aws", date(2026, 7, 13), "Beta"): Decimal("50"),
        }
    }

    actual = cost_queries._weekly_cost_budget_scoped_actual(
        dimensions,
        [
            ({("aws", "qa-aws")}, {"Alpha"}, date(2026, 7, 13), date(2026, 7, 19)),
            ({("aws", "qa-aws")}, {"Alpha", "Beta"}, date(2026, 7, 13), date(2026, 7, 19)),
        ],
    )

    assert actual == 150


def test_weekly_cost_history_uses_list_cost_and_sorts_unrounded_totals(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 7, 20))
    for vendor, account_id in [
        ("aws", "largest"),
        ("aws", "tie"),
        ("aws", "equal"),
        ("gcp", "alpha"),
        ("gcp", "able"),
        ("gcp", "zulu"),
        ("gcp", "zero"),
    ]:
        _insert_cost_source(
            sqlite_engine,
            vendor=vendor,
            account_id=account_id,
            display_name=account_id,
            purpose="QA",
        )
    for kwargs in [
        {"vendor": "aws", "account_id": "largest", "net_cost": 800, "list_cost": 200},
        {
            "vendor": "aws",
            "account_id": "largest",
            "net_cost": 900,
            "list_cost": 90,
            "sku_name": "Compute Flexible Committed Use Discounts",
        },
        {"vendor": "aws", "account_id": "tie", "net_cost": 700, "list_cost": 140.001},
        {"vendor": "aws", "account_id": "equal", "net_cost": 700, "list_cost": 140},
        {"vendor": "gcp", "account_id": "alpha", "net_cost": 1000, "list_cost": 100.004},
        {
            "vendor": "gcp",
            "account_id": "alpha",
            "net_cost": 500,
            "list_cost": 90,
            "sku_name": "Compute Flexible Committed Use Discounts v1",
        },
        {
            "vendor": "gcp",
            "account_id": "alpha",
            "net_cost": 300,
            "list_cost": 40,
            "sku_name": "Compute Flexible Committed Use Discount v1",
        },
        {"vendor": "gcp", "account_id": "able", "net_cost": 700, "list_cost": 140},
        {"vendor": "gcp", "account_id": "zulu", "net_cost": 700, "list_cost": 140},
    ]:
        _insert_cost_attribution(
            sqlite_engine,
            usage_date="2026-07-13",
            repo="tidb",
            group_id=None,
            dimension_hash=f"{kwargs['vendor']}-{kwargs['account_id']}-{kwargs['net_cost']}",
            **kwargs,
        )

    response = api_client.get("/api/v1/pages/weekly-cost")
    assert response.status_code == 200
    body = response.json()
    history = body["list_cost_history"]

    assert body["meta"]["cost_metric"] == "list_cost"
    assert {item["cost_source"]: item for item in body["items"]}["gcp:alpha"][
        "last_week_cost"
    ] == 140.0
    assert [week["start_date"] for week in history["weeks"]] == [
        "2026-05-24",
        "2026-05-31",
        "2026-06-07",
        "2026-06-14",
        "2026-06-21",
        "2026-06-28",
        "2026-07-05",
        "2026-07-12",
    ]
    assert [
        (series["cost_source"], series["total_list_cost"])
        for series in history["series"]
    ] == [
        ("aws:largest", 290.0),
        ("gcp:alpha", 140.0),
        ("aws:tie", 140.0),
        ("aws:equal", 140.0),
        ("gcp:able", 140.0),
        ("gcp:zulu", 140.0),
        ("gcp:zero", 0.0),
    ]
    assert history["series"][1]["points"][-1] == {
        "week_start": "2026-07-12",
        "list_cost": 140.0,
    }
    assert history["series"][-1]["points"] == [
        {"week_start": week["start_date"], "list_cost": 0.0}
        for week in history["weeks"]
    ]


def test_weekly_cost_report_returns_null_rates_for_zero_denominators(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 1, 5))
    _insert_cost_source(
        sqlite_engine,
        vendor="gcp",
        account_id="configured-zero-cost",
        display_name="configured-zero-cost",
        purpose="已配置但没有成本",
    )

    response = api_client.get("/api/v1/pages/weekly-cost")

    assert response.status_code == 200
    assert response.json() == {
        "meta": {
            "calendar_timezone": "UTC",
            "cost_metric": "list_cost",
            "purpose_schema_available": True,
        },
        "last_week": {"start_date": "2025-12-28", "end_date": "2026-01-03"},
        "previous_week": {"start_date": "2025-12-21", "end_date": "2025-12-27"},
        "previous_month": {"start_date": "2025-12-01", "end_date": "2025-12-31"},
        "current_month": {"start_date": "2026-01-01", "end_date": "2026-01-05"},
        "summary": {
            "last_week_cost": 0.0,
            "previous_week_cost": 0.0,
            "week_wow_pct": None,
            "previous_month_cost": 0.0,
            "current_month_cost": 0.0,
        },
        "items": [
            {
                "cost_source": "gcp:configured-zero-cost",
                "vendor": "gcp",
                "account_id": "configured-zero-cost",
                "display_name": "configured-zero-cost",
                "purpose": "已配置但没有成本",
                "last_week_cost": 0.0,
                "previous_week_cost": 0.0,
                "previous_month_cost": 0.0,
                "current_month_cost": 0.0,
                "week_wow_pct": None,
                "last_week_share_pct": None,
            }
        ],
        "list_cost_history": {
            "metric": "list_cost",
            "start_date": "2025-11-09",
            "end_date": "2026-01-03",
            "weeks": [
                {"start_date": "2025-11-09", "end_date": "2025-11-15"},
                {"start_date": "2025-11-16", "end_date": "2025-11-22"},
                {"start_date": "2025-11-23", "end_date": "2025-11-29"},
                {"start_date": "2025-11-30", "end_date": "2025-12-06"},
                {"start_date": "2025-12-07", "end_date": "2025-12-13"},
                {"start_date": "2025-12-14", "end_date": "2025-12-20"},
                {"start_date": "2025-12-21", "end_date": "2025-12-27"},
                {"start_date": "2025-12-28", "end_date": "2026-01-03"},
            ],
            "series": [
                {
                    "cost_source": "gcp:configured-zero-cost",
                    "vendor": "gcp",
                    "account_id": "configured-zero-cost",
                    "display_name": "configured-zero-cost",
                    "purpose": "已配置但没有成本",
                    "total_list_cost": 0.0,
                    "points": [
                        {"week_start": "2025-11-09", "list_cost": 0.0},
                        {"week_start": "2025-11-16", "list_cost": 0.0},
                        {"week_start": "2025-11-23", "list_cost": 0.0},
                        {"week_start": "2025-11-30", "list_cost": 0.0},
                        {"week_start": "2025-12-07", "list_cost": 0.0},
                        {"week_start": "2025-12-14", "list_cost": 0.0},
                        {"week_start": "2025-12-21", "list_cost": 0.0},
                        {"week_start": "2025-12-28", "list_cost": 0.0},
                    ],
                }
            ],
        },
        "budget_pace": {
            "metric": "list_cost",
            "period": {"start_date": "2025-12-28", "end_date": "2026-01-03"},
            "overall": {
                "actual_list_cost": 0.0,
                "period_budget": None,
                "utilization_pct": None,
            },
            "projects": [],
            "team_cost": {
                "metric": "list_cost",
                "total_list_cost": 0.0,
                "items": [],
            },
        },
        "team_share": {
            "metric": "list_cost",
            "total_list_cost": 0.0,
            "root_group_name": "Engineering Group",
            "root_group_available": False,
            "level1": {"items": []},
            "level2": {"items": []},
            "projects": {"items": []},
            "owners": {"items": []},
        },
    }


def test_weekly_cost_report_returns_empty_when_no_qa_sources_are_configured(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 7, 20))
    _insert_cost_source(
        sqlite_engine,
        vendor="gcp",
        account_id="not-qa",
        display_name="not-qa",
        purpose="   ",
    )

    response = api_client.get("/api/v1/pages/weekly-cost")

    assert response.status_code == 200
    assert response.json()["summary"] == {
        "last_week_cost": 0.0,
        "previous_week_cost": 0.0,
        "week_wow_pct": None,
        "previous_month_cost": 0.0,
        "current_month_cost": 0.0,
    }
    assert response.json()["current_month"] == {
        "start_date": "2026-07-01", "end_date": "2026-07-20",
    }
    assert response.json()["items"] == []
    assert response.json()["list_cost_history"]["series"] == []
    assert response.json()["meta"]["purpose_schema_available"] is True


def test_weekly_cost_report_handles_old_purpose_schema(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 1, 5))
    with sqlite_engine.begin() as connection:
        connection.execute(text("ALTER TABLE cost_sources DROP COLUMN purpose"))

    response = api_client.get("/api/v1/pages/weekly-cost")

    assert response.status_code == 200
    assert response.json() == {
        "meta": {
            "calendar_timezone": "UTC",
            "cost_metric": "list_cost",
            "purpose_schema_available": False,
        },
        "last_week": {"start_date": "2025-12-28", "end_date": "2026-01-03"},
        "previous_week": {"start_date": "2025-12-21", "end_date": "2025-12-27"},
        "previous_month": {"start_date": "2025-12-01", "end_date": "2025-12-31"},
        "current_month": {"start_date": "2026-01-01", "end_date": "2026-01-05"},
        "summary": {
            "last_week_cost": 0.0,
            "previous_week_cost": 0.0,
            "week_wow_pct": None,
            "previous_month_cost": 0.0,
            "current_month_cost": 0.0,
        },
        "items": [],
        "list_cost_history": {
            "metric": "list_cost",
            "start_date": "2025-11-09",
            "end_date": "2026-01-03",
            "weeks": [
                {"start_date": "2025-11-09", "end_date": "2025-11-15"},
                {"start_date": "2025-11-16", "end_date": "2025-11-22"},
                {"start_date": "2025-11-23", "end_date": "2025-11-29"},
                {"start_date": "2025-11-30", "end_date": "2025-12-06"},
                {"start_date": "2025-12-07", "end_date": "2025-12-13"},
                {"start_date": "2025-12-14", "end_date": "2025-12-20"},
                {"start_date": "2025-12-21", "end_date": "2025-12-27"},
                {"start_date": "2025-12-28", "end_date": "2026-01-03"},
            ],
            "series": [],
        },
    }


def test_cost_weekly_account_summaries_route(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    for vendor, account_id, display_name, annual_budget in [
        ("aws", "946646677266", "qa-infra-dev", 5200.0),
        ("gcp", "pingcap-testing-account", "pingcap-testing-account", 10400.0),
        ("gcp", "qa-infra-dev", "qa-infra-dev", 2600.0),
    ]:
        _insert_cost_source(
            sqlite_engine,
            vendor=vendor,
            account_id=account_id,
            display_name=display_name,
        )
        _insert_cost_budget(
            sqlite_engine,
            vendor=vendor,
            account_id=account_id,
            period_start_date="2026-01-01",
            period_end_date="2026-12-31",
            budget_amount=annual_budget,
        )

    for usage_date, vendor, account_id, net_cost in [
        ("2026-05-28", "aws", "946646677266", 80),
        ("2026-06-04", "aws", "946646677266", 120),
        ("2026-05-28", "gcp", "pingcap-testing-account", 160),
        ("2026-06-04", "gcp", "pingcap-testing-account", 240),
        ("2026-05-28", "gcp", "qa-infra-dev", 50),
        ("2026-06-04", "gcp", "qa-infra-dev", 40),
    ]:
        _insert_cost_attribution(
            sqlite_engine,
            usage_date=usage_date,
            vendor=vendor,
            account_id=account_id,
            repo="tidb",
            group_id=None,
            net_cost=net_cost,
            list_cost=net_cost,
            dimension_hash=f"{usage_date}-{vendor}-{account_id}",
        )

    response = api_client.get(
        "/api/v1/pages/cost-weekly-account-summaries",
        params={
            "start_date": "2026-06-01",
            "end_date": "2026-06-07",
            "granularity": "week",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["previous_scope"]["start_date"] == "2026-05-25"
    assert body["previous_scope"]["end_date"] == "2026-05-31"
    assert body["items"] == [
        {
            "cost_source": "aws:946646677266",
            "vendor": "aws",
            "account_id": "946646677266",
            "display_name": "qa-infra-dev",
            "net_cost": 120.0,
            "previous_net_cost": 80.0,
            "net_cost_wow_pct": 50.0,
            "annual_budget": 5200.0,
            "period_budget": 5200.0,
            "weekly_budget": 99.73,
            "over_budget": True,
        },
        {
            "cost_source": "gcp:pingcap-testing-account",
            "vendor": "gcp",
            "account_id": "pingcap-testing-account",
            "display_name": "pingcap-testing-account",
            "net_cost": 240.0,
            "previous_net_cost": 160.0,
            "net_cost_wow_pct": 50.0,
            "annual_budget": 10400.0,
            "period_budget": 10400.0,
            "weekly_budget": 199.45,
            "over_budget": True,
        },
        {
            "cost_source": "gcp:qa-infra-dev",
            "vendor": "gcp",
            "account_id": "qa-infra-dev",
            "display_name": "qa-infra-dev",
            "net_cost": 40.0,
            "previous_net_cost": 50.0,
            "net_cost_wow_pct": -20.0,
            "annual_budget": 2600.0,
            "period_budget": 2600.0,
            "weekly_budget": 49.86,
            "over_budget": False,
        },
    ]


def test_cost_weekly_account_summaries_splits_budget_across_fiscal_boundary(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_cost_source(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        display_name="pingcap-testing-account",
    )
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        period_start_date="2026-01-01",
        period_end_date="2026-03-31",
        budget_amount=9000.0,
    )
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        period_start_date="2026-04-01",
        period_end_date="2027-03-31",
        budget_amount=36500.0,
    )

    response = api_client.get(
        "/api/v1/pages/cost-weekly-account-summaries",
        params={
            "start_date": "2026-03-30",
            "end_date": "2026-04-05",
            "granularity": "week",
        },
    )

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["annual_budget"] == 36500.0
    assert item["period_budget"] == 36500.0
    assert item["weekly_budget"] == 700.0


def test_cost_weekly_account_summaries_falls_back_to_recent_finished_budget(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_cost_source(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        display_name="pingcap-testing-account",
    )
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        period_start_date="2026-01-01",
        period_end_date="2026-03-31",
        budget_amount=9000.0,
    )

    response = api_client.get(
        "/api/v1/pages/cost-weekly-account-summaries",
        params={
            "start_date": "2026-04-01",
            "end_date": "2026-04-07",
            "granularity": "week",
        },
    )

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["annual_budget"] == 9000.0
    assert item["period_budget"] == 9000.0
    assert item["weekly_budget"] == 700.0


def test_cost_weekly_account_summaries_batches_budget_queries(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    for index in range(5):
        account_id = f"account-{index}"
        _insert_cost_source(
            sqlite_engine,
            vendor="gcp",
            account_id=account_id,
            display_name=account_id,
        )
        _insert_cost_budget(
            sqlite_engine,
            vendor="gcp",
            account_id=account_id,
            period_start_date="2026-01-01",
            period_end_date="2026-12-31",
            budget_amount=36500.0,
        )

    budget_query_count = 0

    def count_budget_query(_conn, _cursor, statement, _parameters, _context, _executemany):
        nonlocal budget_query_count
        if "FROM cost_budgets" in statement:
            budget_query_count += 1

    event.listen(sqlite_engine, "before_cursor_execute", count_budget_query)
    try:
        response = api_client.get(
            "/api/v1/pages/cost-weekly-account-summaries",
            params={
                "start_date": "2026-04-01",
                "end_date": "2026-04-07",
                "granularity": "week",
            },
        )
    finally:
        event.remove(sqlite_engine, "before_cursor_execute", count_budget_query)

    assert response.status_code == 200
    assert len(response.json()["items"]) == 5
    assert budget_query_count == 2


def test_cost_weekly_account_summaries_filter_by_target_branch(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_cost_source(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        display_name="pingcap-testing-account",
    )
    for usage_date, target_branch, net_cost in [
        ("2026-05-28", "master", 80),
        ("2026-06-04", "master", 120),
        ("2026-05-28", "release-8.5", 800),
        ("2026-06-04", "release-8.5", 1200),
    ]:
        _insert_cost_attribution(
            sqlite_engine,
            usage_date=usage_date,
            vendor="gcp",
            account_id="pingcap-testing-account",
            repo="tidb",
            group_id=None,
            target_branch=target_branch,
            net_cost=net_cost,
            list_cost=net_cost,
            dimension_hash=f"{usage_date}-{target_branch}",
        )

    response = api_client.get(
        "/api/v1/pages/cost-weekly-account-summaries",
        params={
            "start_date": "2026-06-01",
            "end_date": "2026-06-07",
            "branch": "master",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["scope"]["branch"] == "master"
    assert body["items"][0]["net_cost"] == 120.0
    assert body["items"][0]["previous_net_cost"] == 80.0
    assert body["items"][0]["net_cost_wow_pct"] == 50.0


def test_cost_budget_pace_route(
    sqlite_engine,
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 5, 20))
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        period_start_date="2026-01-01",
        period_end_date="2026-12-31",
        budget_amount=207600.0,
        budget_name="PingCAP Testing 2026",
    )

    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-12",
        repo="tidb",
        group_id=111,
        list_cost=500,
        net_cost=350,
        service_name="Compute Engine",
        dimension_hash="previous-compute",
    )

    response = api_client.get(
        "/api/v1/pages/cost-budget-pace",
        params={
            "start_date": "2026-05-16",
            "end_date": "2026-05-22",
            "granularity": "day",
            "cost_source": "gcp:pingcap-testing-account",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["scope"]["start_date"] == "2026-05-16"
    assert body["scope"]["end_date"] == "2026-05-22"
    assert body["scope"]["granularity"] == "day"
    assert body["scope"]["cost_source"] == "gcp:pingcap-testing-account"
    assert body["budget_health"] == {
        "metric_key": "net_cost",
        "annual_budget": 207600.0,
        "period_budget": 207600.0,
        "budget_start_date": "2026-01-01",
        "budget_end_date": "2026-12-31",
        "weekly_budget": 3981.37,
        "budget_to_date": 77352.33,
        "current_cost": 350.0,
        "through_date": "2026-05-16",
        "days_elapsed": 136,
        "period_days": 365,
        "days_remaining": 229,
        "annual_budget_pct": 0.17,
        "budget_to_date_pct": 0.45,
        "variance": -77002.33,
        "variance_pct": -99.55,
        "recent_window_days": 14,
        "recent_window_cost": 350.0,
        "recent_daily_cost": 25.0,
        "forecast_remaining_cost": 5725.0,
        "forecast_total_cost": 6075.0,
        "forecast_budget_pct": 2.93,
        "forecast_variance": -201525.0,
        "forecast_variance_pct": -97.07,
        "status": "healthy",
        "status_label": "Healthy",
    }


def test_cost_query_page_helpers_cover_parallel_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    assert page_queries._get_previous_date_range(CommonFilters()) == (None, None)
    assert page_queries._get_previous_date_range(
        CommonFilters(
            start_date=date(2026, 5, 1),
            end_date=date(2026, 5, 7),
        )
    ) == (date(2026, 4, 24), date(2026, 4, 30))

    class _ImmediateFuture(Future):
        def __init__(self, value):
            super().__init__()
            self.set_result(value)

    class _InlineExecutor:
        def __init__(self, *, max_workers: int):
            self.max_workers = max_workers

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def submit(self, task):
            return _ImmediateFuture(task())

    monkeypatch.setattr(page_queries, "ThreadPoolExecutor", _InlineExecutor)

    engine = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))
    resolved = page_queries._resolve_page_sections(
        engine,
        {
            "alpha": lambda: 1,
            "beta": lambda: 2,
        },
    )
    assert resolved == {
        "alpha": 1,
        "beta": 2,
    }
    assert page_queries._normalize_cost_filters(
        CommonFilters(
            start_date=date(2026, 5, 1),
            end_date=date(2026, 5, 31),
            granularity="day",
            branch="master",
            cost_vendor="aws",
            cost_account_id="946646677266",
        )
    ) == CommonFilters(
        start_date=date(2026, 5, 1),
        end_date=date(2026, 5, 31),
        branch="master",
        granularity="day",
        cost_vendor="aws",
        cost_account_id="946646677266",
    )


def test_get_cost_page_parallelizes_for_non_sqlite(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_granularities: list[str | None] = []

    def _capture(name: str):
        def _inner(_engine, filters: CommonFilters):
            captured_granularities.append(filters.granularity)
            return {"name": name, "granularity": filters.granularity}

        return _inner

    class _ImmediateFuture(Future):
        def __init__(self, value):
            super().__init__()
            self.set_result(value)

    class _InlineExecutor:
        def __init__(self, *, max_workers: int):
            self.max_workers = max_workers

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def submit(self, task, *args):
            return _ImmediateFuture(task(*args))

    monkeypatch.setattr(cost_queries, "ThreadPoolExecutor", _InlineExecutor)
    monkeypatch.setattr(cost_queries, "get_cost_trend", _capture("trend"))
    monkeypatch.setattr(cost_queries, "get_repo_group_cost_stack", _capture("stack"))
    monkeypatch.setattr(cost_queries, "get_engineering_group_share", _capture("share"))

    result = cost_queries.get_cost_page(
        SimpleNamespace(dialect=SimpleNamespace(name="mysql")),
        CommonFilters(
            start_date=date(2026, 5, 1),
            end_date=date(2026, 5, 31),
            granularity="day",
            cost_vendor="aws",
            cost_account_id="946646677266",
        ),
    )

    assert result["scope"]["start_date"] == "2026-05-01"
    assert result["scope"]["end_date"] == "2026-05-31"
    assert result["scope"]["granularity"] == "day"
    assert result["scope"]["cost_vendor"] == "aws"
    assert result["scope"]["cost_account_id"] == "946646677266"
    assert result["scope"]["job_names"] == []
    assert result["cost_trend"] == {"name": "trend", "granularity": "day"}
    assert result["repo_group_stack"] == {"name": "stack", "granularity": "day"}
    assert result["engineering_group_share"] == {"name": "share", "granularity": "day"}
    assert captured_granularities == ["day", "day", "day"]


def test_get_budget_pace_for_non_sqlite(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Begin:
        def __enter__(self):
            return object()

        def __exit__(self, exc_type, exc, tb):
            return False

    class _Engine:
        dialect = SimpleNamespace(name="mysql")

        def begin(self):
            return _Begin()

    monkeypatch.setattr(
        cost_queries,
        "_budget_health_snapshot",
        lambda _connection, _filters: {
            "status": "healthy",
            "current_cost": 90.0,
            "budget_to_date": 120.0,
            "annual_budget": 240.0,
        },
    )
    result = cost_queries.get_budget_pace(
        _Engine(),
        CommonFilters(
            start_date=date(2026, 5, 16),
            end_date=date(2026, 5, 22),
            granularity="day",
        ),
    )

    assert result["scope"]["granularity"] == "day"
    assert result["budget_health"]["status"] == "healthy"


def test_cost_query_helpers_cover_edge_cases(sqlite_engine) -> None:
    empty_share = cost_queries.get_engineering_group_share(
        sqlite_engine,
        CommonFilters(
            start_date=date(2026, 5, 1),
            end_date=date(2026, 5, 31),
            granularity="month",
        ),
    )
    assert empty_share["level1"]["items"] == []
    assert empty_share["level2"]["items"] == []
    assert empty_share["level1"]["meta"]["group_name"] == "Engineering Group"
    assert empty_share["level2"]["meta"]["group_name"] == "Engineering Group"
    assert empty_share["level1"]["meta"]["job_names"] == []
    assert empty_share["level2"]["meta"]["job_names"] == []
    assert empty_share["level1"]["meta"]["granularity"] == "month"
    assert empty_share["level2"]["meta"]["granularity"] == "month"
    assert (
        cost_queries._like_prefix_expr(
            SimpleNamespace(dialect=SimpleNamespace(name="mysql")),
            "child.path",
            "parent.path",
        )
        == "child.path LIKE CONCAT(parent.path, '%')"
    )
    assert cost_queries._observed_days("bad-date", "2026-05-03") is None
    assert (
        cost_queries._observed_days(
            "2026-05-01",
            "2026-05-03",
            window_start=date(2026, 5, 1),
            window_end=date(2026, 5, 31),
        )
        is None
    )
    assert (
        cost_queries._observed_days(
            "2026-05-02",
            "2026-05-03",
            window_start=date(2026, 5, 1),
            window_end=date(2026, 5, 31),
        )
        == 2
    )
    assert cost_queries._parse_date("not-a-date") is None
    assert cost_queries._bucket_starts(
        CommonFilters(
            start_date=date(2026, 5, 1),
            end_date=date(2026, 5, 31),
            granularity="week",
        ),
        [],
    ) == [
        "2026-04-27",
        "2026-05-04",
        "2026-05-11",
        "2026-05-18",
        "2026-05-25",
    ]
    assert cost_queries._bucket_starts(
        CommonFilters(
            start_date=date(2026, 5, 1),
            end_date=date(2026, 7, 2),
            granularity="month",
        ),
        [],
    ) == [
        "2026-05-01",
        "2026-06-01",
        "2026-07-01",
    ]
    assert cost_queries._cost_stack_key("repo", "(no repo)", 0) == "repo__no_repo"
    assert cost_queries._cost_stack_key("repo", "repo-1", 0) != cost_queries._cost_stack_key(
        "repo",
        "repo.1",
        1,
    )
    assert cost_queries._cost_stack_key("author", "(unknown author)", 0) == "author__unknown_author"
    assert cost_queries._cost_stack_key("team", "(no team)", 0) == "team__no_team"
    assert cost_queries._cost_stack_key("service", "(no service)", 0) == "service__no_service"
    assert cost_queries._previous_window(CommonFilters()) == (None, None)
    assert cost_queries._share_items_limited_with_others(
        [{"value": 5}, {"value": 4}, {"value": 3}],
        limit=2,
        total=5,
    ) == [{"value": 5}]


def test_budget_health_snapshot_marks_warning_when_over_pace(
    sqlite_engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 1, 10))
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        period_start_date="2026-01-01",
        period_end_date="2026-12-31",
        budget_amount=100.0,
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=100,
        lark_group_id="eng",
        name="Engineering Group",
        path="/100/",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-01-05",
        vendor="gcp",
        account_id="pingcap-testing-account",
        repo="tidb",
        group_id=100,
        net_cost=10,
        effective_cost=10,
        list_cost=10,
        dimension_hash="budget-health-warning",
    )

    with sqlite_engine.begin() as connection:
        snapshot = cost_queries._budget_health_snapshot(
            connection,
            CommonFilters(
                cost_vendor="gcp",
                cost_account_id="pingcap-testing-account",
                granularity="week",
            ),
        )

    assert snapshot == {
        "metric_key": "net_cost",
        "annual_budget": 100.0,
        "period_budget": 100.0,
        "budget_start_date": "2026-01-01",
        "budget_end_date": "2026-12-31",
        "weekly_budget": 1.92,
        "budget_to_date": 1.64,
        "current_cost": 10.0,
        "through_date": "2026-01-06",
        "days_elapsed": 6,
        "period_days": 365,
        "days_remaining": 359,
        "annual_budget_pct": 10.0,
        "budget_to_date_pct": 609.76,
        "variance": 8.36,
        "variance_pct": 509.76,
        "recent_window_days": 6,
        "recent_window_cost": 10.0,
        "recent_daily_cost": 1.67,
        "forecast_remaining_cost": 599.53,
        "forecast_total_cost": 609.53,
        "forecast_budget_pct": 609.53,
        "forecast_variance": 509.53,
        "forecast_variance_pct": 509.53,
        "status": "warning",
        "status_label": "Warning",
    }


def test_budget_health_snapshot_marks_warning_when_forecast_exceeds_budget_even_if_current_is_under_pace(
    sqlite_engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 6, 30))
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        period_start_date="2026-01-01",
        period_end_date="2026-12-31",
        budget_amount=100.0,
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=100,
        lark_group_id="eng",
        name="Engineering Group",
        path="/100/",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-01-05",
        vendor="gcp",
        account_id="pingcap-testing-account",
        repo="tidb",
        group_id=100,
        net_cost=15,
        effective_cost=15,
        list_cost=15,
        dimension_hash="budget-health-forecast-early",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-06-20",
        vendor="gcp",
        account_id="pingcap-testing-account",
        repo="tidb",
        group_id=100,
        net_cost=30,
        effective_cost=30,
        list_cost=30,
        dimension_hash="budget-health-forecast-recent",
    )

    with sqlite_engine.begin() as connection:
        snapshot = cost_queries._budget_health_snapshot(
            connection,
            CommonFilters(
                cost_vendor="gcp",
                cost_account_id="pingcap-testing-account",
                granularity="week",
            ),
        )

    assert snapshot["current_cost"] == 45.0
    assert snapshot["through_date"] == "2026-06-26"
    assert snapshot["budget_to_date"] == 48.49
    assert snapshot["variance"] == -3.49
    assert snapshot["recent_window_days"] == 14
    assert snapshot["recent_daily_cost"] == 2.14
    assert snapshot["forecast_total_cost"] == 447.32
    assert snapshot["forecast_variance"] == 347.32
    assert snapshot["status"] == "warning"


def test_budget_health_snapshot_uses_fiscal_budget_period(
    sqlite_engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2026, 7, 3))
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        period_start_date="2026-04-01",
        period_end_date="2027-03-31",
        budget_amount=36500.0,
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-04-01",
        vendor="gcp",
        account_id="pingcap-testing-account",
        repo="tidb",
        group_id=None,
        net_cost=100,
        list_cost=100,
        dimension_hash="fiscal-start",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-06-29",
        vendor="gcp",
        account_id="pingcap-testing-account",
        repo="tidb",
        group_id=None,
        net_cost=200,
        list_cost=200,
        dimension_hash="fiscal-recent",
    )

    with sqlite_engine.begin() as connection:
        snapshot = cost_queries._budget_health_snapshot(
            connection,
            CommonFilters(
                cost_vendor="gcp",
                cost_account_id="pingcap-testing-account",
                granularity="week",
            ),
        )

    assert snapshot["budget_start_date"] == "2026-04-01"
    assert snapshot["budget_end_date"] == "2027-03-31"
    assert snapshot["through_date"] == "2026-06-29"
    assert snapshot["days_elapsed"] == 90
    assert snapshot["period_days"] == 365
    assert snapshot["days_remaining"] == 275
    assert snapshot["weekly_budget"] == 700.0
    assert snapshot["budget_to_date"] == 9000.0
    assert snapshot["forecast_remaining_cost"] == 3929.75
    assert snapshot["forecast_total_cost"] == 4229.75


def test_budget_targets_split_week_across_fiscal_period_start(
    sqlite_engine,
) -> None:
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        period_start_date="2026-04-01",
        period_end_date="2027-03-31",
        budget_amount=36500.0,
    )

    with sqlite_engine.begin() as connection:
        targets = cost_queries._budget_targets_for_filters(
            connection,
            CommonFilters(
                start_date=date(2026, 3, 30),
                end_date=date(2026, 4, 5),
                cost_vendor="gcp",
                cost_account_id="pingcap-testing-account",
                granularity="week",
            ),
            buckets=["2026-03-30"],
        )

    assert targets == {"2026-03-30": 500.0}


def test_budget_targets_include_period_fully_inside_bucket(
    sqlite_engine,
) -> None:
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        period_start_date="2026-04-02",
        period_end_date="2026-04-03",
        budget_amount=200.0,
    )

    with sqlite_engine.begin() as connection:
        targets = cost_queries._budget_targets_for_filters(
            connection,
            CommonFilters(
                cost_vendor="gcp",
                cost_account_id="pingcap-testing-account",
                granularity="week",
            ),
            buckets=["2026-03-30"],
        )

    assert targets == {"2026-03-30": 200.0}


def test_budget_health_snapshot_falls_back_to_latest_finished_period(
    sqlite_engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2027, 4, 10))
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        period_start_date="2026-04-01",
        period_end_date="2027-03-31",
        budget_amount=36500.0,
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2027-03-31",
        vendor="gcp",
        account_id="pingcap-testing-account",
        repo="tidb",
        group_id=None,
        net_cost=100,
        list_cost=100,
        dimension_hash="finished-fiscal-period",
    )

    with sqlite_engine.begin() as connection:
        snapshot = cost_queries._budget_health_snapshot(
            connection,
            CommonFilters(
                cost_vendor="gcp",
                cost_account_id="pingcap-testing-account",
                granularity="week",
            ),
        )

    assert snapshot["budget_start_date"] == "2026-04-01"
    assert snapshot["budget_end_date"] == "2027-03-31"
    assert snapshot["through_date"] == "2027-03-31"
    assert snapshot["days_remaining"] == 0


def test_budget_health_snapshot_ignores_stale_finished_period(
    sqlite_engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost_queries, "_today", lambda: date(2027, 6, 1))
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="pingcap-testing-account",
        period_start_date="2026-04-01",
        period_end_date="2027-03-31",
        budget_amount=36500.0,
    )

    with sqlite_engine.begin() as connection:
        snapshot = cost_queries._budget_health_snapshot(
            connection,
            CommonFilters(
                cost_vendor="gcp",
                cost_account_id="pingcap-testing-account",
                granularity="week",
            ),
        )

    assert snapshot is None


def test_budget_period_for_filters_does_not_infer_account_budget_from_repo_plans(
    sqlite_engine,
) -> None:
    _insert_cost_budget(
        sqlite_engine,
        vendor="aws",
        account_id="946646677266",
        period_start_date="2026-01-01",
        period_end_date="2026-12-31",
        budget_amount=120.0,
        budget_name="Apps",
        label_filters={"repo": "apps"},
        repo="apps",
    )
    _insert_cost_budget(
        sqlite_engine,
        vendor="aws",
        account_id="946646677266",
        period_start_date="2026-01-01",
        period_end_date="2026-12-31",
        budget_amount=80.0,
        budget_name="Infra",
        label_filters={"repo": "infra"},
        repo="infra",
    )

    with sqlite_engine.begin() as connection:
        budget = cost_queries._budget_period_for_filters(
            connection,
            CommonFilters(
                cost_vendor="aws",
                cost_account_id="946646677266",
            ),
            target_date=date(2026, 6, 1),
        )

    assert budget is None


def test_budget_period_for_filters_prefers_source_wide_budget_rows(
    sqlite_engine,
) -> None:
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="qa-infra-dev",
        period_start_date="2026-01-01",
        period_end_date="2026-12-31",
        budget_amount=300.0,
        budget_name="Whole source",
    )
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="qa-infra-dev",
        period_start_date="2026-01-01",
        period_end_date="2026-12-31",
        budget_amount=120.0,
        budget_name="Apps",
        label_filters={"repo": "apps"},
        repo="apps",
    )

    with sqlite_engine.begin() as connection:
        budget = cost_queries._budget_period_for_filters(
            connection,
            CommonFilters(
                cost_vendor="gcp",
                cost_account_id="qa-infra-dev",
            ),
            target_date=date(2026, 6, 1),
        )

    assert budget == cost_queries.BudgetPeriod(300.0, date(2026, 1, 1), date(2026, 12, 31))


def test_budget_period_for_filters_keeps_zero_budget_rows(
    sqlite_engine,
) -> None:
    _insert_cost_budget(
        sqlite_engine,
        vendor="gcp",
        account_id="zero-budget",
        period_start_date="2026-01-01",
        period_end_date="2026-12-31",
        budget_amount=0.0,
        budget_name="Explicit zero",
    )

    with sqlite_engine.begin() as connection:
        budget = cost_queries._budget_period_for_filters(
            connection,
            CommonFilters(
                cost_vendor="gcp",
                cost_account_id="zero-budget",
            ),
            target_date=date(2026, 6, 1),
        )

    assert budget == cost_queries.BudgetPeriod(0.0, date(2026, 1, 1), date(2026, 12, 31))


def test_cost_repo_group_stack_keeps_distinct_repo_keys_on_slug_collisions(sqlite_engine, api_client: TestClient) -> None:
    _insert_roster_group(
        sqlite_engine,
        group_id=100,
        lark_group_id="eng",
        name="Engineering Group",
        path="/100/",
    )
    _insert_roster_group(
        sqlite_engine,
        group_id=110,
        lark_group_id="database",
        name="Database",
        parent_id=100,
        path="/100/110/",
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-05",
        repo="repo-1",
        group_id=110,
        net_cost=5,
        effective_cost=5,
        list_cost=10,
    )
    _insert_cost_attribution(
        sqlite_engine,
        usage_date="2026-05-05",
        repo="repo.1",
        group_id=110,
        net_cost=7,
        effective_cost=7,
        list_cost=20,
    )

    response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={
            "start_date": "2026-05-01",
            "end_date": "2026-05-31",
            "granularity": "week",
        },
    )

    assert response.status_code == 200
    series = response.json()["series"]
    assert [item["label"] for item in series] == ["repo.1", "repo-1"]
    assert [item["key"] for item in series] == ["repo__0", "repo__1"]
    assert series[0]["points"] == [
        ["2026-04-27", 0.0],
        ["2026-05-04", 20.0],
        ["2026-05-11", 0.0],
        ["2026-05-18", 0.0],
        ["2026-05-25", 0.0],
    ]
    assert series[1]["points"] == [
        ["2026-04-27", 0.0],
        ["2026-05-04", 10.0],
        ["2026-05-11", 0.0],
        ["2026-05-18", 0.0],
        ["2026-05-25", 0.0],
    ]


def test_cost_repo_group_stack_aggregates_hidden_skus_into_others_by_bucket(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    for index in range(9):
        first_week_cost = index + 1
        second_week_cost = first_week_cost * 10
        for usage_date, list_cost in (
            ("2026-05-04", first_week_cost),
            ("2026-05-11", second_week_cost),
        ):
            _insert_cost_attribution(
                sqlite_engine,
                usage_date=usage_date,
                repo=f"repo-{index}",
                group_id=110,
                net_cost=list_cost,
                list_cost=list_cost,
                sku_name=f"sku-{index}",
                dimension_hash=f"others-sku-{index}-{usage_date}",
            )

    response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={
            "start_date": "2026-05-04",
            "end_date": "2026-05-17",
            "granularity": "week",
            "group_by": "sku",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert [item["name"] for item in body["items"]] == [
        "sku-8",
        "sku-7",
        "sku-6",
        "sku-5",
        "sku-4",
        "sku-3",
        "sku-2",
        "Others",
    ]
    assert body["items"][-1] == {
        "name": "Others",
        "value": 33.0,
        "interactive": False,
    }

    series_by_label = {series["label"]: series["points"] for series in body["series"]}
    assert series_by_label["Others"] == [
        ["2026-05-04", 3.0],
        ["2026-05-11", 30.0],
    ]
    assert [
        sum(points[index][1] for points in series_by_label.values())
        for index in range(2)
    ] == [45.0, 450.0]


def test_cost_repo_group_stack_combines_case_insensitive_authors_across_buckets(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    for index in range(6):
        _insert_cost_attribution(
            sqlite_engine,
            usage_date="2026-05-04",
            repo=f"higher-repo-{index}",
            group_id=110,
            net_cost=40 + index,
            list_cost=40 + index,
            author=f"higher-author-{index}",
            dimension_hash=f"higher-author-{index}",
        )
    for author, usage_date in (
        ("3AceShowHand", "2026-05-04"),
        ("3aceshowhand", "2026-05-11"),
    ):
        _insert_cost_attribution(
            sqlite_engine,
            usage_date=usage_date,
            repo="case-variant-author",
            group_id=110,
            net_cost=15,
            list_cost=15,
            author=author,
            dimension_hash=f"{author}-{usage_date}",
        )
    for index in range(2):
        _insert_cost_attribution(
            sqlite_engine,
            usage_date="2026-05-04",
            repo=f"lower-repo-{index}",
            group_id=110,
            net_cost=5 - index,
            list_cost=5 - index,
            author=f"lower-author-{index}",
            dimension_hash=f"lower-author-{index}",
        )

    response = api_client.get(
        "/api/v1/pages/cost-repo-group-stack",
        params={
            "start_date": "2026-05-04",
            "end_date": "2026-05-17",
            "granularity": "week",
            "group_by": "author",
        },
    )

    assert response.status_code == 200
    body = response.json()
    case_variant_items = [
        item for item in body["items"] if item["name"].lower() == "3aceshowhand"
    ]
    assert case_variant_items == [{"name": "3AceShowHand", "value": 30.0}]
    case_variant_series = next(
        series for series in body["series"] if series["label"] == "3AceShowHand"
    )
    assert case_variant_series["points"] == [
        ["2026-05-04", 15.0],
        ["2026-05-11", 15.0],
    ]
    assert body["items"][-1] == {"name": "Others", "value": 9.0, "interactive": False}


def test_cost_repo_group_stack_reads_attribution_once_and_keeps_hidden_subcent_costs(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    for index in range(7):
        _insert_cost_attribution(
            sqlite_engine,
            usage_date="2026-05-04",
            repo=f"repo-{index}",
            group_id=110,
            net_cost=index + 1,
            list_cost=index + 1,
            sku_name=f"visible-{index}",
            dimension_hash=f"visible-{index}",
        )
    for index in range(2):
        _insert_cost_attribution(
            sqlite_engine,
            usage_date="2026-05-04",
            repo=f"hidden-repo-{index}",
            group_id=110,
            net_cost=0.004,
            list_cost=0.004,
            sku_name=f"hidden-{index}",
            dimension_hash=f"hidden-{index}",
        )

    attribution_reads: list[str] = []

    def record_attribution_read(_conn, _cursor, statement, _parameters, _context, _executemany):
        if "cost_attribution_daily" in statement.lower():
            attribution_reads.append(statement)

    event.listen(sqlite_engine, "before_cursor_execute", record_attribution_read)
    try:
        response = api_client.get(
            "/api/v1/pages/cost-repo-group-stack",
            params={
                "start_date": "2026-05-04",
                "end_date": "2026-05-04",
                "granularity": "week",
                "group_by": "sku",
            },
        )
    finally:
        event.remove(sqlite_engine, "before_cursor_execute", record_attribution_read)

    assert response.status_code == 200
    body = response.json()
    assert len(attribution_reads) == 1
    assert body["items"][-1] == {"name": "Others", "value": 0.01, "interactive": False}
    series_by_label = {series["label"]: series["points"] for series in body["series"]}
    assert series_by_label["Others"] == [["2026-05-04", 0.01]]


def test_migration_fixed_window_comparison_rows(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    fixtures = [
        (2000, "baseline-tidb-success-1", "pingcap/tidb", "success", "GCP", "2026-08-10 01:00:00", 300),
        (2001, "baseline-tidb-success-2", "pingcap/tidb", "success", "GCP", "2026-08-20 01:00:00", 420),
        (2002, "baseline-tidb-failure", "pingcap/tidb", "failure", "GCP", "2026-08-22 01:00:00", 0),
        (2003, "baseline-ticdc-success", "pingcap/ticdc", "success", "GCP", "2026-08-14 02:00:00", 240),
        (2004, "baseline-ticdc-failure", "pingcap/ticdc", "failure", "GCP", "2026-08-19 02:00:00", 0),
        (2010, "recent-tidb-success-1", "pingcap/tidb", "success", "TENCENT", "2026-09-10 01:00:00", 220),
        (2011, "recent-tidb-success-2", "pingcap/tidb", "success", "TENCENT", "2026-09-11 01:00:00", 260),
        (2012, "recent-tidb-failure", "pingcap/tidb", "failure", "TENCENT", "2026-09-12 01:00:00", 0),
        (2013, "recent-ticdc-success", "pingcap/ticdc", "success", "TENCENT", "2026-09-13 02:00:00", 180),
        (2014, "recent-ticdc-failure", "pingcap/ticdc", "failure", "TENCENT", "2026-09-14 02:00:00", 0),
    ]
    for source_prow_row_id, source_prow_job_id, repo_full_name, state, cloud_phase, start_time, total_seconds in fixtures:
        _insert_build(
            sqlite_engine,
            source_prow_row_id=source_prow_row_id,
            source_prow_job_id=source_prow_job_id,
            repo_full_name=repo_full_name,
            target_branch="master",
            base_ref="master",
            job_name=f"{repo_full_name.split('/')[-1]}-migration-job",
            state=state,
            cloud_phase=cloud_phase,
            is_flaky=0,
            is_retry_loop=0,
            failure_category=None,
            start_time=start_time,
            run_seconds=max(total_seconds - 20, 0),
            total_seconds=total_seconds,
            pr_number=80000 + source_prow_row_id,
            build_system="JENKINS",
        )

    _insert_build(
        sqlite_engine,
        source_prow_row_id=2005,
        source_prow_job_id="baseline-tidb-prow-native",
        repo_full_name="pingcap/tidb",
        target_branch="master",
        base_ref="master",
        job_name="tidb-prow-native-job",
        state="success",
        cloud_phase="GCP",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-08-12 01:00:00",
        total_seconds=900,
        build_system="PROW_NATIVE",
    )

    for source_prow_row_id, cloud_phase, start_time, total_seconds in [
        (2006, "GCP", "2026-08-23 01:00:00", 1200),
        (2015, "TENCENT", "2026-09-10 03:00:00", 1000),
        (2016, "TENCENT", "2026-09-11 03:00:00", 1000),
        (2017, "TENCENT", "2026-09-12 03:00:00", 1000),
    ]:
        _insert_build(
            sqlite_engine,
            source_prow_row_id=source_prow_row_id,
            source_prow_job_id=f"weighted-tidb-job-{source_prow_row_id}",
            repo_full_name="pingcap/tidb",
            target_branch="master",
            base_ref="master",
            job_name="tidb-weighted-job",
            state="success",
            cloud_phase=cloud_phase,
            is_flaky=0,
            is_retry_loop=0,
            failure_category=None,
            start_time=start_time,
            total_seconds=total_seconds,
            build_system="JENKINS",
        )

    response = api_client.get(
        "/api/v1/pages/ci-status",
        params={
            "repo": "pingcap/tidb",
            "start_date": "2026-08-10",
            "end_date": "2026-09-14",
        },
    )
    assert response.status_code == 200
    comparison = response.json()["migration_fixed_window_comparison"]
    assert comparison["meta"]["baseline_start_date"] == "2026-08-10"
    assert comparison["meta"]["baseline_end_date"] == "2026-08-24"
    assert comparison["meta"]["recent_start_date"] == "2026-09-10"
    assert comparison["meta"]["recent_end_date"] == "2026-09-14"
    assert comparison["meta"]["build_system"] == "JENKINS"
    assert comparison["meta"]["ignores_repo_filter"] is True

    rows = {row["scope_key"]: row for row in comparison["rows"]}
    assert rows["all_repos"]["matched_job_count"] == 3
    assert rows["all_repos"]["baseline"] == {
        "start_date": "2026-08-10",
        "end_date": "2026-08-24",
        "total_build_count": 6,
        "success_count": 4,
        "success_rate_pct": 66.67,
        "success_avg_total_s": 760,
    }
    assert rows["all_repos"]["recent_tencent"] == {
        "start_date": "2026-09-10",
        "end_date": "2026-09-14",
        "total_build_count": 8,
        "success_count": 6,
        "success_rate_pct": 75.0,
        "success_avg_total_s": 610,
    }
    assert rows["tidb"]["matched_job_count"] == 2
    assert rows["tidb"]["baseline"] == {
        "start_date": "2026-08-10",
        "end_date": "2026-08-24",
        "total_build_count": 4,
        "success_count": 3,
        "success_rate_pct": 75.0,
        "success_avg_total_s": 864,
    }
    assert rows["tidb"]["recent_tencent"] == {
        "start_date": "2026-09-10",
        "end_date": "2026-09-14",
        "total_build_count": 6,
        "success_count": 5,
        "success_rate_pct": 83.33,
        "success_avg_total_s": 696,
    }
    assert rows["ticdc"]["matched_job_count"] == 1
    assert rows["ticdc"]["baseline"] == {
        "start_date": "2026-08-10",
        "end_date": "2026-08-24",
        "total_build_count": 2,
        "success_count": 1,
        "success_rate_pct": 50.0,
        "success_avg_total_s": 240,
    }
    assert rows["ticdc"]["recent_tencent"] == {
        "start_date": "2026-09-10",
        "end_date": "2026-09-14",
        "total_build_count": 2,
        "success_count": 1,
        "success_rate_pct": 50.0,
        "success_avg_total_s": 180,
    }


def test_ci_status_cloud_migration_summary(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    fixtures = [
        (2200, "migration-share-gcp-1", "GCP", 300),
        (2201, "migration-share-gcp-2", "GCP", 100),
        (2202, "migration-share-tencent-1", "TENCENT", 400),
    ]
    for source_prow_row_id, source_prow_job_id, cloud_phase, total_seconds in fixtures:
        _insert_build(
            sqlite_engine,
            source_prow_row_id=source_prow_row_id,
            source_prow_job_id=source_prow_job_id,
            repo_full_name="pingcap/migration-share",
            target_branch="master",
            base_ref="master",
            job_name="migration-share-job",
            state="success",
            cloud_phase=cloud_phase,
            is_flaky=0,
            is_retry_loop=0,
            failure_category=None,
            start_time="2026-06-03 01:00:00",
            run_seconds=max(total_seconds - 20, 0),
            total_seconds=total_seconds,
            pr_number=82000 + source_prow_row_id,
        )

    response = api_client.get(
        "/api/v1/pages/ci-status",
        params={
            "repo": "pingcap/migration-share",
            "start_date": "2026-06-01",
            "end_date": "2026-06-07",
            "granularity": "week",
        },
    )

    assert response.status_code == 200
    assert response.json()["cloud_migration_summary"] == {
        "gcp_build_count": 2,
        "tencent_build_count": 1,
        "total_build_count": 3,
        "tencent_build_share_pct": 33.33,
        "gcp_total_duration_s": 400,
        "tencent_total_duration_s": 400,
        "total_duration_s": 800,
        "tencent_duration_share_pct": 50.0,
        "meta": {
            "repo": "pingcap/migration-share",
            "branch": None,
            "job_name": None,
            "job_names": [],
            "cloud_phase": None,
            "issue_status": None,
            "start_date": "2026-06-01",
            "end_date": "2026-06-07",
            "granularity": "week",
            "cost_vendor": None,
            "cost_account_id": None,
            "cost_source": None,
        },
    }

    _insert_build(
        sqlite_engine,
        source_prow_row_id=2203,
        source_prow_job_id="migration-share-tencent-2",
        repo_full_name="pingcap/migration-share",
        target_branch="master",
        base_ref="master",
        job_name="migration-share-job",
        state="success",
        cloud_phase="TENCENT",
        is_flaky=0,
        is_retry_loop=0,
        failure_category=None,
        start_time="2026-06-03 01:00:00",
        run_seconds=280,
        total_seconds=300,
        pr_number=84203,
    )

    day_response = api_client.get(
        "/api/v1/pages/ci-status",
        params={
            "repo": "pingcap/migration-share",
            "start_date": "2026-06-01",
            "end_date": "2026-06-07",
            "granularity": "day",
        },
    )

    assert day_response.status_code == 200
    cloud_posture = {
        item["key"]: item for item in day_response.json()["cloud_posture_trend"]["series"]
    }
    assert day_response.json()["cloud_posture_trend"]["meta"]["bucket_granularity"] == "day"
    assert cloud_posture["gcp_build_count"]["points"] == [["2026-06-03", 2]]
    assert cloud_posture["tencent_build_count"]["points"] == [["2026-06-03", 2]]


def test_weekly_series_skip_partial_boundary_weeks(api_client: TestClient) -> None:
    outcome_day = api_client.get(
        "/api/v1/builds/outcome-trend",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "granularity": "day",
            "start_date": "2026-03-01",
            "end_date": "2026-04-15",
        },
    )
    assert outcome_day.status_code == 200

    outcome = api_client.get(
        "/api/v1/builds/outcome-trend",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "granularity": "week",
            "start_date": "2026-03-01",
            "end_date": "2026-04-15",
        },
    )
    assert outcome.status_code == 200
    outcome_series = {item["key"]: item for item in outcome.json()["series"]}
    assert outcome_series["total_count"]["points"] == [["2026-03-30", 8], ["2026-04-06", 7]]
    assert outcome_series["success_count"]["points"] == [["2026-03-30", 8], ["2026-04-06", 3]]
    assert outcome_series["failure_count"]["points"] == [["2026-03-30", 0], ["2026-04-06", 4]]
    assert outcome_series["success_rate_pct"]["points"] == [
        ["2026-03-30", 100.0],
        ["2026-04-06", 42.86],
    ]
    assert outcome.json()["meta"]["summary"] == outcome_day.json()["meta"]["summary"]

    ci_status = api_client.get(
        "/api/v1/pages/ci-status",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "granularity": "week",
            "start_date": "2026-03-01",
            "end_date": "2026-04-15",
        },
    )
    assert ci_status.status_code == 200
    cloud_posture_series = {
        item["key"]: item for item in ci_status.json()["cloud_posture_trend"]["series"]
    }
    assert cloud_posture_series["gcp_build_count"]["points"] == [
        ["2026-03-30", 0],
        ["2026-04-06", 4],
    ]
    assert cloud_posture_series["tencent_build_count"]["points"] == [
        ["2026-03-30", 8],
        ["2026-04-06", 3],
    ]


def test_flaky_page_bucketed_rate_supports_month_granularity(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    monthly_repo = "pingcap/flaky-monthly"
    for build in [
        (91001, "monthly-1", "2026-03-03T10:00:00Z", 1),
        (91002, "monthly-2", "2026-03-18T10:00:00Z", 0),
        (91003, "monthly-3", "2026-04-02T10:00:00Z", 1),
        (91004, "monthly-4", "2026-04-09T10:00:00Z", 0),
        (91005, "monthly-5", "2026-04-16T10:00:00Z", 0),
        (91006, "monthly-6", "2026-04-24T10:00:00Z", 0),
    ]:
        _insert_build(
            sqlite_engine,
            source_prow_row_id=build[0],
            source_prow_job_id=build[1],
            repo_full_name=monthly_repo,
            target_branch="master",
            base_ref="master",
            job_name="monthly-flaky-job",
            state="failure",
            cloud_phase="GCP",
            is_flaky=build[3],
            is_retry_loop=0,
            failure_category="FLAKY_TEST" if build[3] else "UNCLASSIFIED",
            start_time=build[2],
        )

    response = api_client.get(
        "/api/v1/pages/flaky",
        params={
            "repo": monthly_repo,
            "branch": "master",
            "granularity": "month",
            "start_date": "2026-03-01",
            "end_date": "2026-04-30",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["bucketed_flaky_rate"]["meta"]["requested_granularity"] == "month"
    assert body["bucketed_flaky_rate"]["meta"]["effective_granularity"] == "month"
    assert body["bucketed_flaky_rate"]["series"] == [
        {
            "key": "flaky_rate_pct",
            "label": "Flaky rate",
            "type": "line",
            "points": [["2026-03-01", 50.0], ["2026-04-01", 25.0]],
        }
    ]
    assert body["bucketed_flaky_rate"]["rows"] == [
        {
            "time": "2026-03-01",
            "flaky_rate_pct": 50.0,
            "time_to_time_pct": None,
        },
        {
            "time": "2026-04-01",
            "flaky_rate_pct": 25.0,
            "time_to_time_pct": -25,
        },
    ]


def test_flaky_page_issue_lifecycle_snapshot_ignores_issue_status_filter(
    sqlite_engine,
    api_client: TestClient,
) -> None:
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=70001,
        case_name="LifecycleCaseOne",
        issue_branch="master",
        issue_status="open",
        issue_created_at="2026-04-13 10:00:00",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=70002,
        case_name="LifecycleCaseTwo",
        issue_branch="master",
        issue_status="closed",
        issue_created_at="2026-04-14 10:00:00",
        issue_closed_at="2026-04-16 11:00:00",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=70003,
        case_name="LifecycleCaseThree",
        issue_branch="master",
        issue_status="open",
        issue_created_at="2026-04-01 10:00:00",
        last_reopened_at="2026-04-17 09:00:00",
        reopen_count=1,
    )

    response = api_client.get(
        "/api/v1/pages/flaky",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "issue_status": "open",
            "start_date": "2026-04-01",
            "end_date": "2026-04-20",
        },
    )
    assert response.status_code == 200
    body = response.json()
    lifecycle = body["issue_lifecycle"]
    assert lifecycle["meta"]["latest_full_week_start"] == "2026-04-13"
    assert lifecycle["meta"]["latest_full_week_end"] == "2026-04-19"
    assert lifecycle["meta"]["ignores_issue_status"] is True
    assert lifecycle["meta"]["ignores_branch"] is True
    assert lifecycle["latest_week_created_count"] == 2
    assert lifecycle["latest_week_created_open_count"] == 1
    assert lifecycle["latest_week_created_closed_count"] == 1
    assert lifecycle["latest_week_closed_count"] == 1
    assert lifecycle["latest_week_reopened_count"] == 1

    weekly_series = {item["key"]: item["points"] for item in body["issue_lifecycle_weekly"]["series"]}
    created_by_week = {week: count for week, count in weekly_series["issue_created_count"]}
    closed_by_week = {week: count for week, count in weekly_series["issue_closed_count"]}
    reopened_by_week = {week: count for week, count in weekly_series["issue_reopened_count"]}
    open_by_week = {week: count for week, count in weekly_series["issue_open_count"]}

    assert created_by_week["2026-03-30"] >= 1
    assert created_by_week["2026-04-13"] >= 2
    assert closed_by_week["2026-04-13"] >= 1
    assert reopened_by_week["2026-04-13"] >= 1
    assert open_by_week["2026-03-30"] >= 1
    assert open_by_week["2026-04-13"] == 3


@pytest.mark.parametrize(
    "pr_closed_at",
    ["2026-04-24 13:00:00", "2026-04-24 13:00:01", "2026-04-25 00:00:00"],
)
def test_flaky_page_issue_fix_progress_snapshot(
    sqlite_engine,
    api_client: TestClient,
    pr_closed_at: str,
) -> None:
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=71001,
        case_name="SnapshotCaseOne",
        issue_branch="master",
        issue_status="open",
        issue_created_at="2026-04-05 10:00:00",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=71002,
        case_name="SnapshotCaseTwo",
        issue_branch="master",
        issue_status="closed",
        issue_created_at="2026-04-14 09:00:00",
        issue_closed_at="2026-04-24 11:00:00",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=71003,
        case_name="SnapshotCaseThree",
        issue_branch="master",
        issue_status="open",
        issue_created_at="2026-04-23 12:00:00",
    )

    _insert_flaky_issue_pr_link(
        sqlite_engine,
        issue_repo="pingcap/tidb",
        issue_number=71001,
        pr_repo="pingcap/tidb",
        pr_number=72001,
        linked_at="2026-04-06 10:00:00",
    )
    _insert_flaky_issue_pr_link(
        sqlite_engine,
        issue_repo="pingcap/tidb",
        issue_number=71002,
        pr_repo="pingcap/tidb",
        pr_number=72002,
        linked_at="2026-04-18 10:00:00",
    )
    _insert_flaky_issue_pr_link(
        sqlite_engine,
        issue_repo="pingcap/tidb",
        issue_number=71003,
        pr_repo="pingcap/tidb",
        pr_number=72003,
        linked_at="2026-04-24 10:00:00",
    )

    _insert_pull_ticket(
        sqlite_engine,
        repo="pingcap/tidb",
        number=72001,
        state="open",
        created_at="2026-04-06 10:30:00",
    )
    _insert_pull_ticket(
        sqlite_engine,
        repo="pingcap/tidb",
        number=72002,
        state="closed",
        created_at="2026-04-18 10:30:00",
        closed_at=pr_closed_at,
        merged=1,
        merged_at="2026-04-24 13:00:00",
    )
    _insert_pull_ticket(
        sqlite_engine,
        repo="pingcap/tidb",
        number=72003,
        state="open",
        created_at="2026-04-24 10:30:00",
    )

    response = api_client.get(
        "/api/v1/pages/flaky",
        params={
            "repo": "pingcap/tidb",
            "branch": "master",
            "start_date": "2026-04-01",
            "end_date": "2026-04-29",
        },
    )

    assert response.status_code == 200
    progress = response.json()["issue_fix_progress"]
    assert progress["meta"]["as_of_date"] == "2026-04-29"
    assert progress["meta"]["comparison_as_of_date"] == "2026-04-22"
    assert progress["meta"]["ignores_start_date"] is True
    assert progress["meta"]["ignores_job_name"] is True
    assert progress["meta"]["ignores_cloud_phase"] is True
    assert progress["meta"]["ignores_issue_status"] is True
    assert progress["meta"]["ignores_branch_for_issues"] is True
    assert progress["meta"]["applies_branch_to_prs"] is False
    assert progress["filed_issue_count"] == 5
    assert progress["filed_issue_delta"] == 1
    assert progress["fixed_issue_count"] == 2
    assert progress["fixed_issue_delta"] == 1
    assert progress["open_issue_count"] == 3
    assert progress["in_review_pr_count"] == 2
    assert progress["in_review_pr_delta"] == 0
    assert progress["merged_pr_count"] == 1
    assert progress["merged_pr_delta"] == 1


def test_flaky_issue_queries_ignore_branch_filter(sqlite_engine) -> None:
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=72001,
        case_name="ReleaseScopedCase",
        issue_branch="release-8.5",
        issue_status="open",
        issue_created_at="2026-04-10 10:00:00",
    )
    _insert_flaky_issue(
        sqlite_engine,
        repo="pingcap/tidb",
        issue_number=72002,
        case_name="MasterScopedCase",
        issue_branch="master",
        issue_status="closed",
        issue_created_at="2026-04-11 10:00:00",
        issue_closed_at="2026-04-12 12:00:00",
    )
    _insert_flaky_issue_pr_link(
        sqlite_engine,
        issue_repo="pingcap/tidb",
        issue_number=72001,
        pr_repo="pingcap/tidb",
        pr_number=73001,
        linked_at="2026-04-10 11:00:00",
    )
    _insert_flaky_issue_pr_link(
        sqlite_engine,
        issue_repo="pingcap/tidb",
        issue_number=72002,
        pr_repo="pingcap/tidb",
        pr_number=73002,
        linked_at="2026-04-11 11:00:00",
    )
    _insert_pull_ticket(
        sqlite_engine,
        repo="pingcap/tidb",
        number=73001,
        state="open",
        created_at="2026-04-10 11:05:00",
    )
    _insert_pull_ticket(
        sqlite_engine,
        repo="pingcap/tidb",
        number=73002,
        state="closed",
        created_at="2026-04-11 11:05:00",
        closed_at="2026-04-12 12:00:00",
        merged=1,
        merged_at="2026-04-12 12:00:00",
    )

    app.dependency_overrides[get_engine] = lambda: sqlite_engine
    try:
        with TestClient(app) as client:
            page_response = client.get(
                "/api/v1/pages/flaky",
                params={
                    "repo": "pingcap/tidb",
                    "branch": "master",
                    "start_date": "2026-04-01",
                    "end_date": "2026-04-20",
                },
            )
            issue_rates_response = client.get(
                "/api/v1/flaky/issue-weekly-rates",
                params={
                    "repo": "pingcap/tidb",
                    "branch": "master",
                    "start_date": "2026-04-01",
                    "end_date": "2026-04-20",
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert page_response.status_code == 200
    assert issue_rates_response.status_code == 200

    page_body = page_response.json()
    issue_fix_progress = page_body["issue_fix_progress"]
    assert issue_fix_progress["meta"]["ignores_branch_for_issues"] is True
    assert issue_fix_progress["meta"]["applies_branch_to_prs"] is False
    assert issue_fix_progress["filed_issue_count"] == 2
    assert issue_fix_progress["fixed_issue_count"] == 1
    assert issue_fix_progress["open_issue_count"] == 1
    assert issue_fix_progress["in_review_pr_count"] == 1
    assert issue_fix_progress["merged_pr_count"] == 1

    issue_lifecycle = page_body["issue_lifecycle"]
    assert issue_lifecycle["meta"]["ignores_branch"] is True
    assert issue_lifecycle["scoped_issue_count"] == 2

    issue_lifecycle_weekly = page_body["issue_lifecycle_weekly"]
    assert issue_lifecycle_weekly["meta"]["ignores_branch"] is True

    issue_rates_body = issue_rates_response.json()
    assert issue_rates_body["meta"]["ignores_branch"] is True
    rows_by_issue = {
        row["issue_number"]: row
        for row in issue_rates_body["rows"]
    }
    assert rows_by_issue[72001]["issue_branch"] == "release-8.5"
    assert rows_by_issue[72001]["display_name"] == "[release-8.5] ReleaseScopedCase"
    assert rows_by_issue[72002]["display_name"] == "[master] MasterScopedCase"
