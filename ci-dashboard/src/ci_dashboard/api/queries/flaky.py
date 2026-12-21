from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any
from urllib import parse as urllib_parse

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from ci_dashboard.api.queries.base import (
    CommonFilters,
    MAX_RANKING_LIMIT,
    build_multi_value_clause,
    branch_match_expr,
    builds_table_expr,
    bucket_expr,
    filter_complete_week_rows,
    failure_like_expr,
    rate_pct,
    to_number,
)
from ci_dashboard.jobs.build_url_matcher import (
    GCP_PUBLIC_HOST,
    GITHUB_ACTIONS_RUN_PATTERN,
    TENCENT_HOST,
    normalize_github_actions_build_url,
)

DEFAULT_DISTINCT_CASE_REPO = "pingcap/tidb"
TOP_CASES_LIMIT = 10
MAX_CASE_BUILD_LINKS = 10
UNKNOWN_ISSUE_BRANCH = "__unknown__"
_CASE_BUILD_BRANCH_EXPR = "COALESCE(p.target_branch, NULLIF(b.target_branch, ''), NULLIF(b.base_ref, ''))"


def get_flaky_trend(
    engine: Engine, filters: CommonFilters, *, _rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    rows = _query_bucketed_flaky_metrics(engine, filters) if _rows is None else _rows

    flaky_points: list[list[Any]] = []
    total_points: list[list[Any]] = []
    for row in rows:
        bucket = str(row["bucket_start"])
        total_failure_like = int(row["total_failure_like_count"] or 0)
        flaky_build_count = int(row["flaky_build_count"] or 0)
        flaky_points.append([bucket, rate_pct(flaky_build_count, total_failure_like)])
        total_points.append([bucket, total_failure_like])

    return {
        "series": [
            {"key": "flaky_rate_pct", "type": "line", "axis": "right", "points": flaky_points},
            {"key": "total_failure_like_count", "type": "bar", "axis": "left", "points": total_points},
        ],
        "meta": filters.meta(),
    }


def get_flaky_composition(
    engine: Engine, filters: CommonFilters, *, _rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    rows = _query_bucketed_flaky_metrics(engine, filters) if _rows is None else _rows

    flaky_points: list[list[Any]] = []
    retry_points: list[list[Any]] = []
    noisy_points: list[list[Any]] = []
    total_points: list[list[Any]] = []
    for row in rows:
        bucket = str(row["bucket_start"])
        total_failure_like = int(row["total_failure_like_count"] or 0)
        flaky_build_count = int(row["flaky_build_count"] or 0)
        retry_loop_build_count = int(row["retry_loop_build_count"] or 0)
        noisy_build_count = int(row["noisy_build_count"] or 0)

        flaky_points.append([bucket, rate_pct(flaky_build_count, total_failure_like)])
        retry_points.append([bucket, rate_pct(retry_loop_build_count, total_failure_like)])
        noisy_points.append([bucket, rate_pct(noisy_build_count, total_failure_like)])
        total_points.append([bucket, total_failure_like])

    return {
        "series": [
            {"key": "flaky_rate_pct", "type": "line", "axis": "right", "points": flaky_points},
            {"key": "retry_loop_rate_pct", "type": "line", "axis": "right", "points": retry_points},
            {"key": "noisy_rate_pct", "type": "line", "axis": "right", "points": noisy_points},
            {"key": "total_failure_like_count", "type": "bar", "axis": "left", "points": total_points},
        ],
        "meta": filters.meta(),
    }


def get_flaky_bucketed_rate_view(
    engine: Engine, filters: CommonFilters, *, _rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    effective_granularity = _flaky_rate_bucket_granularity(filters.granularity)
    effective_filters = CommonFilters(
        repo=filters.repo,
        branch=filters.branch,
        job_name=filters.job_name,
        cloud_phase=filters.cloud_phase,
        issue_status=None,
        start_date=filters.start_date,
        end_date=filters.end_date,
        granularity=effective_granularity,
    )
    rows = _query_bucketed_flaky_metrics(
        engine,
        effective_filters,
        exclude_partial_weeks=False,
    ) if _rows is None else _rows

    points: list[list[Any]] = []
    table_rows: list[dict[str, Any]] = []
    previous_rate: float | None = None

    for row in rows:
        bucket_start = str(row["bucket_start"])
        total_failure_like = int(row["total_failure_like_count"] or 0)
        flaky_build_count = int(row["flaky_build_count"] or 0)
        flaky_rate_pct = rate_pct(flaky_build_count, total_failure_like)
        time_to_time_pct = _period_over_period_delta(flaky_rate_pct, previous_rate)

        points.append([bucket_start, flaky_rate_pct])
        table_rows.append(
            {
                "time": bucket_start,
                "flaky_rate_pct": flaky_rate_pct,
                "time_to_time_pct": time_to_time_pct,
            }
        )
        previous_rate = flaky_rate_pct

    return {
        "series": [
            {
                "key": "flaky_rate_pct",
                "label": "Flaky rate",
                "type": "line",
                "points": points,
            }
        ],
        "rows": table_rows,
        "meta": {
            **filters.meta(),
            "requested_granularity": filters.granularity,
            "effective_granularity": effective_granularity,
            "ignores_issue_status": True,
        },
    }


def get_flaky_top_cases(engine: Engine, filters: CommonFilters) -> dict[str, Any]:
    """Rank reported flaky cases, independently of their tracking issue's branch/state."""
    conditions = ["pcr.flaky = 1", "pcr.case_name IS NOT NULL", "TRIM(pcr.case_name) <> ''"]
    params: dict[str, Any] = {}
    for value, clause, key in (
        (filters.repo, "pcr.repo = :repo", "repo"),
        (filters.branch, "pcr.branch = :branch", "branch"),
        (filters.start_date, "pcr.report_time >= :report_from", "report_from"),
        (
            filters.end_date + timedelta(days=1) if filters.end_date else None,
            "pcr.report_time < :report_to",
            "report_to",
        ),
    ):
        if value:
            conditions.append(clause)
            params[key] = value
    job_clause, job_params = build_multi_value_clause(
        "b.job_name", filters.job_names, bind_prefix="case_job"
    )
    params.update(job_params)
    if filters.cloud_phase:
        params["case_cloud"] = filters.cloud_phase.upper()

    with engine.begin() as connection:
        job_filter = ""
        if job_clause:
            job_filter = f"""AND EXISTS (
              SELECT 1 FROM ci_l1_builds b
              WHERE b.normalized_build_url IN (
                cr.build_match_key,
                REPLACE(cr.build_match_key, 'https://prow.tidb.net/', 'https://do.pingcap.net/')
              )
                AND UPPER(COALESCE(NULLIF(b.cloud_phase, ''), 'TENCENT')) = cr.cloud_phase
                AND {_case_build_time_match_expr(connection, "cr.report_time", "b.start_time")}
                AND {job_clause}
            )"""
        rows = connection.execute(
            text(
                f"""
                WITH reported_cases AS (
                  SELECT pcr.repo, pcr.case_name, pcr.report_time,
                    {_case_run_identity_columns(connection, include_github_actions=True)}
                  FROM problem_case_runs pcr
                  WHERE {" AND ".join(conditions)}
                ),
                case_reports AS (
                  SELECT repo, case_name, report_time, cloud_phase,
                    {_legacy_tencent_build_key_expr("build_key")} AS build_match_key
                  FROM reported_cases
                  WHERE build_key IS NOT NULL AND build_key <> ''
                    {_optional_clause(filters.cloud_phase or None, "AND cloud_phase = :case_cloud")}
                ),
                case_builds AS (
                  SELECT cr.repo, cr.case_name, cr.build_match_key, cr.cloud_phase,
                    MAX(cr.report_time) AS last_report_time
                  FROM case_reports cr
                  WHERE 1=1
                    {job_filter}
                  GROUP BY cr.repo, cr.case_name, cr.build_match_key, cr.cloud_phase
                ),
                case_counts AS (
                  SELECT repo, case_name, COUNT(*) AS affected_build_count
                  FROM case_builds
                  GROUP BY repo, case_name
                ),
                top_cases AS (
                  SELECT repo, case_name, affected_build_count
                  FROM case_counts
                  ORDER BY affected_build_count DESC, repo ASC, case_name ASC
                  LIMIT {TOP_CASES_LIMIT}
                ),
                ranked_builds AS (
                  SELECT
                    cb.repo,
                    cb.case_name,
                    cb.build_match_key,
                    cb.cloud_phase,
                    cb.last_report_time,
                    ROW_NUMBER() OVER (
                      PARTITION BY cb.repo, cb.case_name
                      ORDER BY cb.last_report_time DESC, cb.build_match_key ASC, cb.cloud_phase ASC
                    ) AS rn
                  FROM case_builds cb
                  JOIN top_cases t
                    ON t.repo = cb.repo
                   AND t.case_name = cb.case_name
                )
                SELECT
                  t.repo,
                  t.case_name,
                  t.affected_build_count,
                  rb.build_match_key,
                  rb.cloud_phase,
                  rb.last_report_time
                FROM top_cases t
                JOIN ranked_builds rb
                  ON rb.repo = t.repo
                 AND rb.case_name = t.case_name
                WHERE rb.rn <= {MAX_CASE_BUILD_LINKS}
                ORDER BY t.affected_build_count DESC, t.repo ASC, t.case_name ASC,
                         rb.rn ASC
                """
            ),
            params,
        ).mappings()
        cases: list[dict[str, Any]] = []
        by_case: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            key = (str(row["repo"]), str(row["case_name"]))
            case = by_case.get(key)
            if case is None:
                case = {
                    "repo": row["repo"],
                    "case_name": row["case_name"],
                    "affected_build_count": int(row["affected_build_count"]),
                    "issues": [],
                    "builds": [],
                }
                by_case[key] = case
                cases.append(case)
            # The expansion keeps only the most recently seen builds; the count stays exact.
            case["builds"].append(
                {
                    "build_url": _case_build_link(
                        str(row["build_match_key"]), str(row["cloud_phase"])
                    ),
                    "cloud_phase": row["cloud_phase"],
                    "last_report_time": str(row["last_report_time"]),
                }
            )
        # Match only the ten ranked cases; issue branch, status and lifetime do not
        # decide whether a reported release-branch occurrence belongs in the ranking.
        if cases:
            issue_params: dict[str, Any] = {}
            issue_conditions = []
            for index, row in enumerate(cases):
                issue_conditions.append(
                    f"(repo = :issue_repo_{index} AND case_name = :issue_case_{index})"
                )
                issue_params[f"issue_repo_{index}"] = row["repo"]
                issue_params[f"issue_case_{index}"] = row["case_name"]
            issue_rows = connection.execute(
                text(f"""
                    SELECT repo, case_name, issue_number, issue_url, issue_status, issue_title
                    FROM ci_l1_flaky_issues
                    WHERE {" OR ".join(issue_conditions)}
                    ORDER BY CASE WHEN LOWER(issue_status) = 'open' THEN 0 ELSE 1 END,
                             issue_number DESC
                """),
                issue_params,
            ).mappings()
            for issue in issue_rows:
                case = by_case.get((issue["repo"], issue["case_name"]))
                if case is not None:
                    case["issues"].append({
                        "issue_number": int(issue["issue_number"]),
                        "issue_url": issue["issue_url"],
                        "issue_status": issue["issue_status"],
                        "issue_title": issue["issue_title"],
                    })

    return {
        "rows": cases,
        "meta": {**filters.meta(), "limit": TOP_CASES_LIMIT, "time_basis": "report_time",
                 "ignores_issue_status": True, "ignores_issue_branch": True,
                 "build_links_per_case": MAX_CASE_BUILD_LINKS},
    }


def _case_build_link(build_match_key: str, cloud_phase: str) -> str:
    """Point at the build URL on the controller that actually reported the case."""
    github_run = normalize_github_actions_build_url(build_match_key)
    if github_run:
        return github_run
    path = urllib_parse.urlparse(build_match_key).path
    host = GCP_PUBLIC_HOST if cloud_phase.upper() == "GCP" else TENCENT_HOST
    return f"{host}{path if path.startswith('/') else '/' + path}"


def get_flaky_top_jobs(
    engine: Engine,
    filters: CommonFilters,
    *,
    limit: int = 10,
) -> dict[str, Any]:
    effective_limit = min(limit, MAX_RANKING_LIMIT)
    failure_like = failure_like_expr("b")
    flaky = _flaky_build_expr("b")

    with engine.begin() as connection:
        where_clause, params = _build_build_where(filters, table_alias="b")
        builds_table = builds_table_expr(connection, filters, alias="b")
        rows = connection.execute(
            text(
                f"""
                WITH job_stats AS (
                  SELECT
                    b.job_name,
                    COUNT(*) AS failure_like_build_count,
                    SUM(CASE WHEN {flaky} THEN 1 ELSE 0 END) AS flaky_build_count,
                    SUM(CASE WHEN b.is_retry_loop = 1 THEN 1 ELSE 0 END) AS retry_loop_build_count,
                    SUM(CASE WHEN {flaky} OR b.is_retry_loop = 1 THEN 1 ELSE 0 END) AS noisy_build_count
                  FROM {builds_table}
                  WHERE {where_clause}
                    AND {failure_like}
                  GROUP BY b.job_name
                )
                SELECT
                  job_name,
                  failure_like_build_count,
                  flaky_build_count,
                  retry_loop_build_count,
                  noisy_build_count,
                  CASE
                    WHEN failure_like_build_count > 0
                    THEN noisy_build_count * 100.0 / failure_like_build_count
                    ELSE 0
                  END AS noisy_rate_pct
                FROM job_stats
                WHERE failure_like_build_count > 0
                ORDER BY noisy_rate_pct DESC, noisy_build_count DESC, failure_like_build_count DESC, job_name ASC
                LIMIT :limit
                """
            ),
            {**params, "limit": effective_limit},
        ).mappings()

        items = []
        for row in rows:
            failure_like_build_count = int(row["failure_like_build_count"] or 0)
            noisy_build_count = int(row["noisy_build_count"] or 0)
            items.append(
                {
                    "name": row["job_name"],
                    "value": to_number(row["noisy_rate_pct"]),
                    "failure_like_build_count": failure_like_build_count,
                    "flaky_build_count": int(row["flaky_build_count"] or 0),
                    "retry_loop_build_count": int(row["retry_loop_build_count"] or 0),
                    "noisy_build_count": noisy_build_count,
                    "noisy_rate_pct": to_number(row["noisy_rate_pct"]),
                }
            )

    meta = filters.meta()
    meta["limit"] = effective_limit
    meta["value_key"] = "noisy_rate_pct"
    return {"items": items, "meta": meta}


def get_flaky_period_comparison(
    engine: Engine,
    *,
    repo: str | None,
    branch: str | None,
    job_name: str | None,
    cloud_phase: str | None,
    period_a_start: date,
    period_a_end: date,
    period_b_start: date,
    period_b_end: date,
) -> dict[str, Any]:
    period_a_filters = CommonFilters(
        repo=repo,
        branch=branch,
        job_name=job_name,
        cloud_phase=cloud_phase,
        start_date=period_a_start,
        end_date=period_a_end,
    )
    period_b_filters = CommonFilters(
        repo=repo,
        branch=branch,
        job_name=job_name,
        cloud_phase=cloud_phase,
        start_date=period_b_start,
        end_date=period_b_end,
    )

    period_a_summary = _query_period_summary(engine, period_a_filters)
    period_b_summary = _query_period_summary(engine, period_b_filters)

    return {
        "groups": [
            {"name": "period_a", "values": period_a_summary},
            {"name": "period_b", "values": period_b_summary},
        ],
        "meta": {
            "repo": repo,
            "branch": branch,
            "job_name": job_name,
            "cloud_phase": cloud_phase,
            "period_a_start": period_a_start.isoformat(),
            "period_a_end": period_a_end.isoformat(),
            "period_b_start": period_b_start.isoformat(),
            "period_b_end": period_b_end.isoformat(),
        },
    }


def get_distinct_flaky_case_counts_by_branch(
    engine: Engine,
    filters: CommonFilters,
) -> dict[str, Any]:
    effective_repo = filters.repo or DEFAULT_DISTINCT_CASE_REPO

    with engine.begin() as connection:
        rows = connection.execute(
            text(
                f"""
                WITH {_case_build_scope_ctes(connection, filters)},
                case_runs_raw AS (
                  SELECT
                    pcr.branch,
                    pcr.case_name,
                    {_case_run_identity_columns(connection)},
                    pcr.report_time,
                    CASE WHEN pcr.flaky = 1 THEN 1 ELSE 0 END AS flaky_flag
                  FROM problem_case_runs pcr
                  WHERE pcr.repo = :repo
                    AND pcr.branch IS NOT NULL
                    AND pcr.branch <> ''
                    AND pcr.case_name IS NOT NULL
                    AND pcr.case_name <> ''
                    {_optional_clause(filters.branch, "AND pcr.branch = :branch")}
                    {_optional_clause(filters.start_date, "AND pcr.report_time >= :case_report_time_from")}
                    {_optional_clause(filters.end_date, "AND pcr.report_time < :case_report_time_to")}
                ),
                case_runs AS (
                  SELECT
                    branch,
                    case_name,
                    build_key,
                    {_legacy_tencent_build_key_expr("build_key")} AS build_match_key,
                    cloud_phase,
                    report_time,
                    MAX(flaky_flag) AS flaky_flag
                  FROM case_runs_raw
                  GROUP BY branch, case_name, build_key, cloud_phase, report_time
                )
                SELECT
                  cr.branch,
                  bs.week_start,
                  COUNT(DISTINCT cr.case_name) AS distinct_flaky_case_count
                FROM build_scope bs
                JOIN case_runs cr
                  ON cr.build_match_key = bs.build_match_key
                 AND cr.cloud_phase = bs.cloud_phase
                 AND {_case_build_time_match_expr(connection, "cr.report_time", "bs.start_time")}
                WHERE cr.flaky_flag = 1
                GROUP BY cr.branch, bs.week_start
                ORDER BY cr.branch, bs.week_start
                """
            ),
            _distinct_case_params(filters, effective_repo),
        ).mappings()
        data_rows = [dict(row) for row in rows]

    week_columns = _week_columns(filters.start_date, filters.end_date, data_rows)
    counts_by_branch_week: dict[str, dict[str, int]] = {}
    for row in data_rows:
        branch = str(row["branch"])
        week_start = str(row["week_start"])
        counts_by_branch_week.setdefault(branch, {})[week_start] = int(
            row["distinct_flaky_case_count"] or 0
        )

    branches = _ordered_branches(counts_by_branch_week.keys(), filters.branch)
    rows_payload = [
        {
            "branch": branch,
            "values": [counts_by_branch_week.get(branch, {}).get(week, 0) for week in week_columns],
        }
        for branch in branches
    ]

    meta = filters.meta()
    meta.update(
        {
            "requested_repo": filters.repo,
            "effective_repo": effective_repo,
            "bucket_granularity": "week",
            "defaulted_repo": filters.repo is None,
        }
    )
    return {
        "weeks": week_columns,
        "rows": rows_payload,
        "meta": meta,
    }


def get_flaky_case_flow_v2(
    engine: Engine,
    filters: CommonFilters,
) -> dict[str, Any]:
    """V2: confirm state changes using two consecutive weeks to reduce jitter."""
    effective_repo = filters.repo or DEFAULT_DISTINCT_CASE_REPO
    with engine.begin() as connection:
        presence_rows = _fetch_weekly_flaky_case_presence(connection, filters, effective_repo)

    week_columns = _week_columns(filters.start_date, filters.end_date, presence_rows)
    presence_by_case: dict[tuple[str, str], set[str]] = {}
    for row in presence_rows:
        key = (str(row["branch"]), str(row["case_name"]))
        presence_by_case.setdefault(key, set()).add(str(row["week_start"]))

    new_by_week = {week: 0 for week in week_columns}
    resolved_by_week = {week: 0 for week in week_columns}
    new_by_branch_week: dict[str, dict[str, int]] = {}
    resolved_by_branch_week: dict[str, dict[str, int]] = {}

    for (branch, _case_name), presence_weeks in presence_by_case.items():
        presence_bits = [week in presence_weeks for week in week_columns]
        for index, week in enumerate(week_columns):
            # Confirm "new" on the 2nd consecutive flaky week.
            # A missing week before range start is treated as non-flaky.
            is_new = (
                index >= 1
                and presence_bits[index]
                and presence_bits[index - 1]
                and (index < 2 or not presence_bits[index - 2])
            )
            if is_new:
                new_by_week[week] += 1
                new_by_branch_week.setdefault(branch, {}).setdefault(week, 0)
                new_by_branch_week[branch][week] += 1

            # Confirm "resolved" on the 2nd consecutive non-flaky week
            # after the case was flaky in the preceding week.
            is_resolved = (
                index >= 2
                and not presence_bits[index]
                and not presence_bits[index - 1]
                and presence_bits[index - 2]
            )
            if is_resolved:
                resolved_by_week[week] += 1
                resolved_by_branch_week.setdefault(branch, {}).setdefault(week, 0)
                resolved_by_branch_week[branch][week] += 1

    net_by_week = {
        week: new_by_week.get(week, 0) - resolved_by_week.get(week, 0)
        for week in week_columns
    }

    summary_rows = [
        {
            "week_start": week,
            "new_case_count": new_by_week.get(week, 0),
            "resolved_case_count": resolved_by_week.get(week, 0),
            "net_case_count": net_by_week.get(week, 0),
        }
        for week in week_columns
    ]

    branch_rows = [
        {
            "branch": branch,
            "new_values": [new_by_branch_week.get(branch, {}).get(week, 0) for week in week_columns],
            "resolved_values": [
                resolved_by_branch_week.get(branch, {}).get(week, 0) for week in week_columns
            ],
        }
        for branch in _ordered_branches(
            {branch for branch, _case_name in presence_by_case.keys()},
            filters.branch,
        )
    ]

    meta = filters.meta()
    meta.update(
        {
            "requested_repo": filters.repo,
            "effective_repo": effective_repo,
            "bucket_granularity": "week",
            "defaulted_repo": filters.repo is None,
            "confirmation_rule": "2_consecutive_weeks",
            "week_count": len(week_columns),
            "case_count_in_scope": len(presence_by_case),
        }
    )
    return {
        "weeks": week_columns,
        "series": [
            {
                "key": "new_case_count",
                "label": "New (2-week confirmed)",
                "type": "bar",
                "axis": "left",
                "points": [[week, new_by_week.get(week, 0)] for week in week_columns],
            },
            {
                "key": "resolved_case_count",
                "label": "Resolved (2-week confirmed)",
                "type": "bar",
                "axis": "left",
                "points": [[week, resolved_by_week.get(week, 0)] for week in week_columns],
            },
        ],
        "summary": summary_rows,
        "rows": branch_rows,
        "meta": meta,
    }


def get_issue_filtered_weekly_case_rates(
    engine: Engine,
    filters: CommonFilters,
) -> dict[str, Any]:
    effective_repo = filters.repo or DEFAULT_DISTINCT_CASE_REPO
    issue_filters = _issue_query_filters(filters)

    with engine.begin() as connection:
        issue_cases = _fetch_issue_cases(connection, issue_filters, effective_repo)
        data_rows = (
            _fetch_issue_weekly_rate_rows(connection, issue_filters, effective_repo)
            if issue_cases else []
        )

    week_columns = _week_columns(filters.start_date, filters.end_date, data_rows)
    metrics_by_case_week: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for row in data_rows:
        case_key = _issue_case_key(
            issue_branch=row["issue_branch"],
            case_name=row["case_name"],
        )
        week_start = str(row["week_start"])
        metrics_by_case_week.setdefault(case_key, {})[week_start] = _build_rate_metric(
            week_start=week_start,
            flaky_runs=int(row["flaky_runs"] or 0),
            total_runs_est=int(row["total_runs_est"] or 0),
        )

    totals_by_week = {
        week: {"flaky_runs": 0, "total_runs_est": 0}
        for week in week_columns
    }
    rows_payload: list[dict[str, Any]] = []
    for issue in issue_cases:
        case_name = str(issue["case_name"])
        issue_branch = issue["issue_branch"]
        case_key = _issue_case_key(issue_branch=issue_branch, case_name=case_name)
        weekly_metrics = [
            metrics_by_case_week.get(case_key, {}).get(
                week,
                _build_rate_metric(week_start=week, flaky_runs=0, total_runs_est=0),
            )
            for week in week_columns
        ]
        for metric in weekly_metrics:
            totals_by_week[metric["week_start"]]["flaky_runs"] += metric["flaky_runs"]
            totals_by_week[metric["week_start"]]["total_runs_est"] += metric["total_runs_est"]

        rows_payload.append(
            {
                "case_name": case_name,
                "display_name": _issue_display_name(
                    case_name=case_name,
                    issue_branch=issue_branch,
                    selected_branch=issue_filters.branch,
                ),
                "issue_branch": issue_branch,
                "issue_number": int(issue["issue_number"]),
                "issue_url": issue["issue_url"],
                "issue_title": issue["issue_title"],
                "issue_status": issue["issue_status"],
                "issue_created_at": issue["issue_created_at"],
                "issue_closed_at": issue["issue_closed_at"],
                "last_reopened_at": issue["last_reopened_at"],
                "reopen_count": int(issue["reopen_count"] or 0),
                "cells": [metric["cell"] for metric in weekly_metrics],
                "metrics": weekly_metrics,
            }
        )

    trend_points: list[list[Any]] = []
    summary_rows: list[dict[str, Any]] = []
    for week in week_columns:
        metric = _build_rate_metric(
            week_start=week,
            flaky_runs=totals_by_week[week]["flaky_runs"],
            total_runs_est=totals_by_week[week]["total_runs_est"],
        )
        trend_points.append([week, metric["flaky_rate_pct"]])
        summary_rows.append(metric)

    meta = filters.meta()
    meta.update(
        {
            "requested_repo": filters.repo,
            "effective_repo": effective_repo,
            "bucket_granularity": "week",
            "defaulted_repo": filters.repo is None,
            "issue_case_count": len(rows_payload),
            "ignores_branch": True,
        }
    )
    return {
        "weeks": week_columns,
        "rows": rows_payload,
        "trend": {
            "series": [
                {
                    "key": "issue_filtered_flaky_rate_pct",
                    "type": "line",
                    "points": trend_points,
                }
            ],
            "summary": summary_rows,
            "meta": meta,
        },
        "meta": meta,
    }


def get_issue_lifecycle_snapshot(
    engine: Engine,
    filters: CommonFilters,
    *,
    _issue_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    effective_repo = filters.repo or DEFAULT_DISTINCT_CASE_REPO
    issue_filters = _issue_query_filters(filters)
    latest_full_week_start = _latest_complete_week_start(filters.end_date)
    latest_full_week_end = (
        latest_full_week_start + timedelta(days=6)
        if latest_full_week_start is not None
        else None
    )

    issue_rows = (
        _query_issue_latest_rows(engine, issue_filters, effective_repo)
        if _issue_rows is None else _issue_rows
    )

    scoped_issue_rows = [
        row
        for row in issue_rows
        if _issue_overlaps_window(
            row,
            start_date=filters.start_date,
            end_date=filters.end_date,
        )
    ]

    week_start_dt = (
        datetime.combine(latest_full_week_start, datetime.min.time())
        if latest_full_week_start is not None
        else None
    )
    week_end_exclusive_dt = (
        week_start_dt + timedelta(days=7) if week_start_dt is not None else None
    )

    created_this_week = [
        row
        for row in scoped_issue_rows
        if week_start_dt is not None
        and _parse_datetime_value(row.get("issue_created_at")) is not None
        and week_start_dt
        <= _parse_datetime_value(row.get("issue_created_at"))
        < week_end_exclusive_dt
    ]
    closed_this_week = [
        row
        for row in scoped_issue_rows
        if week_start_dt is not None
        and _parse_datetime_value(row.get("issue_closed_at")) is not None
        and week_start_dt
        <= _parse_datetime_value(row.get("issue_closed_at"))
        < week_end_exclusive_dt
    ]
    reopened_this_week = [
        row
        for row in scoped_issue_rows
        if int(row.get("reopen_count") or 0) > 0
        and week_start_dt is not None
        and _parse_datetime_value(row.get("last_reopened_at")) is not None
        and week_start_dt
        <= _parse_datetime_value(row.get("last_reopened_at"))
        < week_end_exclusive_dt
    ]

    meta = filters.meta()
    meta.update(
        {
            "requested_repo": filters.repo,
            "effective_repo": effective_repo,
            "defaulted_repo": filters.repo is None,
            "latest_full_week_start": (
                latest_full_week_start.isoformat() if latest_full_week_start else None
            ),
            "latest_full_week_end": (
                latest_full_week_end.isoformat() if latest_full_week_end else None
            ),
            "ignores_issue_status": True,
            "ignores_branch": True,
        }
    )

    return {
        "meta": meta,
        "scoped_issue_count": len(scoped_issue_rows),
        "scoped_open_count": sum(
            1
            for row in scoped_issue_rows
            if str(row.get("issue_status") or "").lower() == "open"
        ),
        "scoped_closed_count": sum(
            1
            for row in scoped_issue_rows
            if str(row.get("issue_status") or "").lower() == "closed"
        ),
        "latest_week_created_count": len(created_this_week),
        "latest_week_created_open_count": sum(
            1
            for row in created_this_week
            if str(row.get("issue_status") or "").lower() == "open"
        ),
        "latest_week_created_closed_count": sum(
            1
            for row in created_this_week
            if str(row.get("issue_status") or "").lower() == "closed"
        ),
        "latest_week_closed_count": len(closed_this_week),
        "latest_week_reopened_count": len(reopened_this_week),
    }


def get_issue_fix_progress_snapshot(
    engine: Engine,
    filters: CommonFilters,
    *,
    _issue_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    effective_repo = filters.repo or DEFAULT_DISTINCT_CASE_REPO
    as_of_date = filters.end_date or date.today()
    comparison_as_of_date = as_of_date - timedelta(days=7)
    issue_filters = _issue_query_filters(filters)

    with engine.begin() as connection:
        issue_rows = (
            _fetch_issue_latest_rows(connection, issue_filters, effective_repo)
            if _issue_rows is None else _issue_rows
        )

        current_issue_rows = [
            row for row in issue_rows if _entity_exists_as_of(row.get("issue_created_at"), as_of_date)
        ]
        previous_issue_rows = [
            row for row in issue_rows if _entity_exists_as_of(row.get("issue_created_at"), comparison_as_of_date)
        ]

        current_keys = [(str(row["repo"]), int(row["issue_number"])) for row in current_issue_rows]
        previous_keys = [(str(row["repo"]), int(row["issue_number"])) for row in previous_issue_rows]
        current_pull_rows = _fetch_linked_pull_rows(connection, current_keys)
        previous_pull_rows = (
            current_pull_rows if current_keys == previous_keys
            else _fetch_linked_pull_rows(connection, previous_keys)
        )

    current_fixed_issue_count = sum(
        1 for row in current_issue_rows if _resolve_issue_state_as_of(row, as_of_date) == "closed"
    )
    previous_fixed_issue_count = sum(
        1
        for row in previous_issue_rows
        if _resolve_issue_state_as_of(row, comparison_as_of_date) == "closed"
    )
    current_open_issue_count = sum(
        1 for row in current_issue_rows if _resolve_issue_state_as_of(row, as_of_date) == "open"
    )

    current_in_review_pr_count = sum(
        1 for row in current_pull_rows if _resolve_pull_state_as_of(row, as_of_date) == "open"
    )
    previous_in_review_pr_count = sum(
        1
        for row in previous_pull_rows
        if _resolve_pull_state_as_of(row, comparison_as_of_date) == "open"
    )
    current_merged_pr_count = sum(
        1 for row in current_pull_rows if _resolve_pull_state_as_of(row, as_of_date) == "merged"
    )
    previous_merged_pr_count = sum(
        1
        for row in previous_pull_rows
        if _resolve_pull_state_as_of(row, comparison_as_of_date) == "merged"
    )

    meta = filters.meta()
    meta.update(
        {
            "requested_repo": filters.repo,
            "effective_repo": effective_repo,
            "defaulted_repo": filters.repo is None,
            "as_of_date": as_of_date.isoformat(),
            "comparison_as_of_date": comparison_as_of_date.isoformat(),
            "ignores_start_date": True,
            "ignores_job_name": True,
            "ignores_cloud_phase": True,
            "ignores_issue_status": True,
            "ignores_branch_for_issues": True,
            "applies_branch_to_prs": False,
        }
    )

    return {
        "meta": meta,
        "filed_issue_count": len(current_issue_rows),
        "filed_issue_delta": len(current_issue_rows) - len(previous_issue_rows),
        "fixed_issue_count": current_fixed_issue_count,
        "fixed_issue_delta": current_fixed_issue_count - previous_fixed_issue_count,
        "open_issue_count": current_open_issue_count,
        "in_review_pr_count": current_in_review_pr_count,
        "in_review_pr_delta": current_in_review_pr_count - previous_in_review_pr_count,
        "merged_pr_count": current_merged_pr_count,
        "merged_pr_delta": current_merged_pr_count - previous_merged_pr_count,
    }


def get_issue_lifecycle_weekly(
    engine: Engine,
    filters: CommonFilters,
    *,
    _issue_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    effective_repo = filters.repo or DEFAULT_DISTINCT_CASE_REPO
    issue_filters = _issue_query_filters(filters)
    issue_rows = (
        _query_issue_latest_rows(engine, issue_filters, effective_repo)
        if _issue_rows is None else _issue_rows
    )

    scoped_issue_rows = [
        row
        for row in issue_rows
        if _issue_overlaps_window(
            row,
            start_date=filters.start_date,
            end_date=filters.end_date,
        )
    ]

    weeks = _week_columns(
        filters.start_date,
        filters.end_date,
        [
            {"week_start": _week_start_iso_from_datetime(_parse_datetime_value(row.get("issue_created_at")))}
            for row in scoped_issue_rows
            if _parse_datetime_value(row.get("issue_created_at")) is not None
        ],
    )
    created_by_week = {week: 0 for week in weeks}
    closed_by_week = {week: 0 for week in weeks}
    reopened_by_week = {week: 0 for week in weeks}
    open_by_week = {week: 0 for week in weeks}

    for row in scoped_issue_rows:
        created_at = _parse_datetime_value(row.get("issue_created_at"))
        if created_at is not None:
            week = _week_start_iso_from_datetime(created_at)
            if week in created_by_week:
                created_by_week[week] += 1

        closed_at = _parse_datetime_value(row.get("issue_closed_at"))
        if closed_at is not None:
            week = _week_start_iso_from_datetime(closed_at)
            if week in closed_by_week:
                closed_by_week[week] += 1

        reopened_at = _parse_datetime_value(row.get("last_reopened_at"))
        if int(row.get("reopen_count") or 0) > 0 and reopened_at is not None:
            week = _week_start_iso_from_datetime(reopened_at)
            if week in reopened_by_week:
                reopened_by_week[week] += 1

    for week in weeks:
        week_start = date.fromisoformat(week)
        week_end = week_start + timedelta(days=6)
        as_of_date = min(week_end, filters.end_date) if filters.end_date else week_end
        open_by_week[week] = sum(
            1
            for row in scoped_issue_rows
            if _resolve_issue_state_as_of(row, as_of_date) == "open"
        )

    meta = filters.meta()
    meta.update(
        {
            "requested_repo": filters.repo,
            "effective_repo": effective_repo,
            "defaulted_repo": filters.repo is None,
            "bucket_granularity": "week",
            "ignores_issue_status": True,
            "ignores_branch": True,
        }
    )
    return {
        "weeks": weeks,
        "series": [
            {
                "key": "issue_created_count",
                "label": "Created issues",
                "type": "bar",
                "axis": "left",
                "points": [[week, created_by_week.get(week, 0)] for week in weeks],
            },
            {
                "key": "issue_closed_count",
                "label": "Closed issues",
                "type": "bar",
                "axis": "left",
                "points": [[week, closed_by_week.get(week, 0)] for week in weeks],
            },
            {
                "key": "issue_reopened_count",
                "label": "Reopened issues",
                "type": "bar",
                "axis": "left",
                "points": [[week, reopened_by_week.get(week, 0)] for week in weeks],
            },
            {
                "key": "issue_open_count",
                "label": "Open issues at week end",
                "type": "line",
                "axis": "right",
                "points": [[week, open_by_week.get(week, 0)] for week in weeks],
            },
        ],
        "meta": meta,
    }


def get_flaky_chart_sections(engine: Engine, filters: CommonFilters) -> dict[str, Any]:
    """Build the page's three charts from request-local, unfiltered raw buckets."""
    rate_granularity = _flaky_rate_bucket_granularity(filters.granularity)
    raw_rows = {
        granularity: _query_bucketed_flaky_metrics(
            engine, replace(filters, granularity=granularity), exclude_partial_weeks=False,
        )
        for granularity in dict.fromkeys((filters.granularity, "week", rate_granularity))
    }

    def complete_rows(granularity: str) -> list[dict[str, Any]]:
        rows = raw_rows[granularity]
        return filter_complete_week_rows(
            rows, start_date=filters.start_date, end_date=filters.end_date,
        ) if granularity == "week" else rows

    return {
        "trend": get_flaky_trend(engine, filters, _rows=complete_rows(filters.granularity)),
        "composition": get_flaky_composition(
            engine, replace(filters, granularity="week"), _rows=complete_rows("week"),
        ),
        "bucketed_flaky_rate": get_flaky_bucketed_rate_view(
            engine, filters, _rows=raw_rows[rate_granularity],
        ),
    }


def _query_issue_latest_rows(
    engine: Engine, filters: CommonFilters, effective_repo: str,
) -> list[dict[str, Any]]:
    with engine.begin() as connection:
        return _fetch_issue_latest_rows(connection, filters, effective_repo)


def get_issue_lifecycle_sections(engine: Engine, filters: CommonFilters) -> dict[str, Any]:
    """Share materialized Issue rows, never a connection, between the page views."""
    issue_rows = _query_issue_latest_rows(
        engine, _issue_query_filters(filters), filters.repo or DEFAULT_DISTINCT_CASE_REPO,
    )
    return {
        "issue_fix_progress": get_issue_fix_progress_snapshot(engine, filters, _issue_rows=issue_rows),
        "issue_lifecycle": get_issue_lifecycle_snapshot(engine, filters, _issue_rows=issue_rows),
        "issue_lifecycle_weekly": get_issue_lifecycle_weekly(engine, filters, _issue_rows=issue_rows),
    }


def _query_bucketed_flaky_metrics(
    engine: Engine,
    filters: CommonFilters,
    *,
    exclude_partial_weeks: bool = True,
) -> list[dict[str, Any]]:
    with engine.begin() as connection:
        where_clause, params = _build_build_where(filters, table_alias="b")
        bucket = bucket_expr(connection, "b.start_time", filters.granularity)
        failure_like = failure_like_expr("b")
        flaky = _flaky_build_expr("b")
        builds_table = builds_table_expr(connection, filters, alias="b")
        rows = connection.execute(
            text(
                f"""
                SELECT
                  {bucket} AS bucket_start,
                  COUNT(*) AS total_failure_like_count,
                  SUM(CASE WHEN {flaky} THEN 1 ELSE 0 END) AS flaky_build_count,
                  SUM(CASE WHEN b.is_retry_loop = 1 THEN 1 ELSE 0 END) AS retry_loop_build_count,
                  SUM(CASE WHEN {flaky} OR b.is_retry_loop = 1 THEN 1 ELSE 0 END) AS noisy_build_count
                FROM {builds_table}
                WHERE {where_clause}
                  AND {failure_like}
                GROUP BY bucket_start
                ORDER BY bucket_start
                """
            ),
            params,
        ).mappings()
        data_rows = [dict(row) for row in rows]
        if exclude_partial_weeks and filters.granularity == "week":
            data_rows = filter_complete_week_rows(
                data_rows,
                start_date=filters.start_date,
                end_date=filters.end_date,
            )
        return data_rows


def _flaky_rate_bucket_granularity(granularity: str) -> str:
    if granularity == "month":
        return "month"
    return "week"


def _period_over_period_delta(current: float, previous: float | None) -> float | None:
    if previous is None:
        return None
    return to_number(current - previous)


def _query_period_summary(
    engine: Engine,
    filters: CommonFilters,
) -> dict[str, Any]:
    with engine.begin() as connection:
        where_clause, params = _build_build_where(filters, table_alias="b")
        builds_table = builds_table_expr(connection, filters, alias="b")
        summary = _fetch_period_summary(connection, builds_table, where_clause, params)

    total_build_count = int(summary["total_build_count"] or 0)
    failure_like_build_count = int(summary["failure_like_build_count"] or 0)
    flaky_build_count = int(summary["flaky_build_count"] or 0)
    retry_loop_build_count = int(summary["retry_loop_build_count"] or 0)
    noisy_build_count = int(summary["noisy_build_count"] or 0)
    total_pr_count = int(summary["total_pr_count"] or 0)
    affected_pr_count = int(summary["affected_pr_count"] or 0)

    return {
        "total_build_count": total_build_count,
        "failure_like_build_count": failure_like_build_count,
        "flaky_build_count": flaky_build_count,
        "retry_loop_build_count": retry_loop_build_count,
        "noisy_build_count": noisy_build_count,
        "total_pr_count": total_pr_count,
        "affected_pr_count": affected_pr_count,
        "flaky_rate_pct": rate_pct(flaky_build_count, failure_like_build_count),
        "retry_loop_rate_pct": rate_pct(retry_loop_build_count, failure_like_build_count),
        "noisy_rate_pct": rate_pct(noisy_build_count, failure_like_build_count),
        "affected_pr_rate_pct": rate_pct(affected_pr_count, total_pr_count),
    }


def _fetch_period_summary(
    connection: Connection,
    builds_table: str,
    where_clause: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    failure_like = failure_like_expr("b")
    flaky = _flaky_build_expr("b")
    distinct_pr_key = _distinct_pr_key_expr(connection, "b")
    row = connection.execute(
        text(
            f"""
            SELECT
              COUNT(*) AS total_build_count,
              SUM(CASE WHEN {failure_like} THEN 1 ELSE 0 END) AS failure_like_build_count,
              SUM(CASE WHEN {failure_like} AND {flaky} THEN 1 ELSE 0 END) AS flaky_build_count,
              SUM(CASE WHEN {failure_like} AND b.is_retry_loop = 1 THEN 1 ELSE 0 END) AS retry_loop_build_count,
              SUM(CASE WHEN {failure_like} AND ({flaky} OR b.is_retry_loop = 1) THEN 1 ELSE 0 END) AS noisy_build_count,
              COUNT(DISTINCT CASE WHEN b.pr_number IS NOT NULL THEN {distinct_pr_key} END) AS total_pr_count,
              COUNT(DISTINCT CASE
                WHEN b.pr_number IS NOT NULL AND ({flaky} OR b.is_retry_loop = 1) THEN {distinct_pr_key}
              END) AS affected_pr_count
            FROM {builds_table}
            WHERE {where_clause}
            """
        ),
        params,
    ).mappings().one()

    return {key: to_number(value) for key, value in dict(row).items()}


def _fetch_issue_cases(
    connection: Connection,
    filters: CommonFilters,
    effective_repo: str,
) -> list[dict[str, Any]]:
    issue_scope_ctes, params = _build_issue_scope_ctes(filters, effective_repo)
    order_clause = "case_name ASC" if filters.branch else "issue_branch ASC, case_name ASC"
    rows = connection.execute(
        text(
            f"""
            WITH {issue_scope_ctes}
            SELECT
              case_name,
              issue_branch,
              issue_number,
              issue_url,
              issue_title,
              issue_status,
              issue_created_at,
              issue_closed_at,
              last_reopened_at,
              reopen_count
            FROM issue_cases
            ORDER BY {order_clause}
            """
        ),
        params,
    ).mappings()
    return [dict(row) for row in rows]


def _case_build_scope_ctes(
    connection: Connection,
    filters: CommonFilters,
) -> str:
    # Test repo/branch filters belong to problem_case_runs, not the triggering PR.
    # Resolve trigger identity from build-keyed snapshots, never stale timeline rows.
    branch = _CASE_BUILD_BRANCH_EXPR
    job_clause, _ = build_multi_value_clause(
        "b.job_name", filters.job_names, bind_prefix="job_name"
    )
    return f"""
        build_scope AS (
          SELECT DISTINCT
            b.repo_full_name AS trigger_repo,
            {branch} AS trigger_branch,
            {bucket_expr(connection, "b.start_time", "week")} AS week_start,
            b.start_time,
            NULLIF(b.normalized_build_url, '') AS normalized_build_url,
            {_legacy_tencent_build_key_expr("NULLIF(b.normalized_build_url, '')")} AS build_match_key,
            b.job_name,
            UPPER(COALESCE(NULLIF(b.cloud_phase, ''), 'TENCENT')) AS cloud_phase
          FROM {builds_table_expr(connection, filters.without_repo(), alias="b")}
          LEFT JOIN ci_l1_pr_events p
            ON p.repo = b.repo_full_name
           AND p.pr_number = b.pr_number
           AND p.event_key = 'pr_snapshot'
           AND p.event_type = 'pr_snapshot'
           AND p.target_branch <> ''
          WHERE b.start_time IS NOT NULL
            AND NULLIF(b.normalized_build_url, '') IS NOT NULL
            {f"AND {job_clause}" if job_clause else ""}
            {_optional_clause(filters.cloud_phase or None, "AND UPPER(COALESCE(NULLIF(b.cloud_phase, ''), 'TENCENT')) = :cloud_phase")}
            {_optional_clause(filters.start_date, "AND b.start_time >= :start_time_from")}
            {_optional_clause(filters.end_date, "AND b.start_time < :start_time_to")}
        )
    """


def _fetch_issue_weekly_rate_rows(
    connection: Connection,
    filters: CommonFilters,
    effective_repo: str,
) -> list[dict[str, Any]]:
    issue_scope_ctes, issue_params = _build_issue_scope_ctes(filters, effective_repo)
    job_clause, _ = build_multi_value_clause(
        "b.job_name", filters.job_names, bind_prefix="job_name"
    )
    def case_run_select(*, normalized_key: bool) -> str:
        # Keep historical non-flaky membership: only the identity calculation differs.
        return f"""
              SELECT
                pcr.branch,
                pcr.case_name,
                {_case_run_identity_columns(connection, normalized_key=normalized_key)},
                pcr.report_time,
                CASE WHEN pcr.flaky = 1 THEN 1 ELSE 0 END AS flaky_flag
              FROM problem_case_runs pcr
              WHERE pcr.repo = :repo
                AND pcr.branch IS NOT NULL
                AND pcr.branch <> ''
                AND pcr.case_name IS NOT NULL
                AND pcr.case_name <> ''
                {_optional_clause(filters.branch, "AND pcr.branch = :branch")}
                {_optional_clause(filters.end_date, "AND pcr.report_time < :case_report_time_to")}
                AND EXISTS (
                  SELECT 1
                  FROM issue_cases ic
                  WHERE ic.case_name = pcr.case_name
                    AND ic.issue_branch = pcr.branch
                )
                AND NULLIF(pcr.normalized_build_key, '') IS {"NOT NULL" if normalized_key else "NULL"}
        """

    rows = connection.execute(
        text(
            f"""
            WITH {issue_scope_ctes},
            {_case_build_scope_ctes(connection, filters)},
            case_runs_raw AS (
              {case_run_select(normalized_key=True)}
              UNION ALL
              {case_run_select(normalized_key=False)}
            ),
            case_runs AS (
              SELECT
                branch,
                case_name,
                build_key,
                {_legacy_tencent_build_key_expr("build_key")} AS build_match_key,
                cloud_phase,
                report_time,
                MAX(flaky_flag) AS flaky_flag
              FROM case_runs_raw
              GROUP BY branch, case_name, build_key, cloud_phase, report_time
            ),
            -- Keep the historical build join an indexed URL equality on both hosts.
            case_job_build_keys AS (
              SELECT branch, case_name, cloud_phase, report_time, build_match_key AS build_lookup_key
              FROM case_runs
              UNION ALL
              SELECT branch, case_name, cloud_phase, report_time,
                REPLACE(build_match_key, 'https://prow.tidb.net/', 'https://do.pingcap.net/')
              FROM case_runs
            ),
            -- Historical evidence discovers jobs independently of the window start.
            case_job_scope AS (
              SELECT
                ic.case_name,
                ic.issue_branch,
                b.repo_full_name AS trigger_repo,
                {_CASE_BUILD_BRANCH_EXPR} AS trigger_branch,
                b.job_name
              FROM issue_cases ic
              JOIN case_job_build_keys cr
                ON cr.case_name = ic.case_name
               AND cr.branch = ic.issue_branch
              JOIN ci_l1_builds b
                ON b.normalized_build_url = cr.build_lookup_key
               AND UPPER(COALESCE(NULLIF(b.cloud_phase, ''), 'TENCENT')) = cr.cloud_phase
               AND {_case_build_time_match_expr(connection, "cr.report_time", "b.start_time")}
              LEFT JOIN ci_l1_pr_events p
                ON p.repo = b.repo_full_name
               AND p.pr_number = b.pr_number
               AND p.event_key = 'pr_snapshot'
               AND p.event_type = 'pr_snapshot'
               AND p.target_branch <> ''
              WHERE 1=1
                {f"AND {job_clause}" if job_clause else ""}
                {_optional_clause(filters.cloud_phase or None, "AND UPPER(COALESCE(NULLIF(b.cloud_phase, ''), 'TENCENT')) = :cloud_phase")}
                {_optional_clause(filters.end_date, "AND b.start_time < :start_time_to")}
              GROUP BY ic.case_name, ic.issue_branch, b.repo_full_name, trigger_branch, b.job_name
            ),
            case_weekly_flaky AS (
              SELECT
                ic.case_name,
                ic.issue_branch,
                bs.week_start,
                SUM(CASE WHEN cr.flaky_flag = 1 THEN 1 ELSE 0 END) AS flaky_runs
              FROM issue_cases ic
              JOIN case_runs cr
                ON cr.case_name = ic.case_name
               AND cr.branch = ic.issue_branch
              JOIN build_scope bs
                ON bs.build_match_key = cr.build_match_key
               AND bs.cloud_phase = cr.cloud_phase
               AND {_case_build_time_match_expr(connection, "cr.report_time", "bs.start_time")}
              GROUP BY ic.case_name, ic.issue_branch, bs.week_start
            ),
            -- Follow evidenced trigger repo/job/branch scopes across clouds; unrelated
            -- same-named jobs/branches must not inflate this testcase's estimate.
            case_weekly_denominator AS (
              SELECT
                cjs.case_name,
                cjs.issue_branch,
                bs.week_start,
                COUNT(DISTINCT bs.normalized_build_url) AS total_runs_est
              FROM case_job_scope cjs
              JOIN build_scope bs
                ON bs.trigger_repo = cjs.trigger_repo
               AND COALESCE(bs.trigger_branch, '') = COALESCE(cjs.trigger_branch, '')
               AND bs.job_name = cjs.job_name
              GROUP BY cjs.case_name, cjs.issue_branch, bs.week_start
            ),
            case_weekly_keys AS (
              SELECT case_name, issue_branch, week_start
              FROM case_weekly_flaky
              UNION
              SELECT case_name, issue_branch, week_start
              FROM case_weekly_denominator
            )
            SELECT
              cwk.case_name,
              cwk.issue_branch,
              cwk.week_start,
              COALESCE(cwf.flaky_runs, 0) AS flaky_runs,
              COALESCE(cwd.total_runs_est, 0) AS total_runs_est
            FROM case_weekly_keys cwk
            LEFT JOIN case_weekly_flaky cwf
              ON cwf.case_name = cwk.case_name
             AND cwf.issue_branch = cwk.issue_branch
             AND cwf.week_start = cwk.week_start
            LEFT JOIN case_weekly_denominator cwd
              ON cwd.case_name = cwk.case_name
             AND cwd.issue_branch = cwk.issue_branch
             AND cwd.week_start = cwk.week_start
            ORDER BY cwk.issue_branch, cwk.case_name, cwk.week_start
            """
        ),
        {**_distinct_case_params(filters, effective_repo), **issue_params},
    ).mappings()
    return [dict(row) for row in rows]


def _issue_query_filters(filters: CommonFilters) -> CommonFilters:
    return CommonFilters(
        repo=filters.repo,
        branch=None,
        job_name=filters.job_name,
        cloud_phase=filters.cloud_phase,
        issue_status=filters.issue_status,
        start_date=filters.start_date,
        end_date=filters.end_date,
        granularity=filters.granularity,
    )


def _fetch_weekly_flaky_case_presence(
    connection: Connection,
    filters: CommonFilters,
    effective_repo: str,
) -> list[dict[str, Any]]:
    rows = connection.execute(
        text(
            f"""
            WITH {_case_build_scope_ctes(connection, filters)},
            case_runs_raw AS (
              SELECT
                pcr.branch,
                pcr.case_name,
                {_case_run_identity_columns(connection)},
                pcr.report_time,
                CASE WHEN pcr.flaky = 1 THEN 1 ELSE 0 END AS flaky_flag
              FROM problem_case_runs pcr
              WHERE pcr.repo = :repo
                AND pcr.branch IS NOT NULL
                AND pcr.branch <> ''
                AND pcr.case_name IS NOT NULL
                AND pcr.case_name <> ''
                {_optional_clause(filters.branch, "AND pcr.branch = :branch")}
                {_optional_clause(filters.start_date, "AND pcr.report_time >= :case_report_time_from")}
                {_optional_clause(filters.end_date, "AND pcr.report_time < :case_report_time_to")}
            ),
            case_runs AS (
              SELECT
                branch,
                case_name,
                build_key,
                {_legacy_tencent_build_key_expr("build_key")} AS build_match_key,
                cloud_phase,
                report_time,
                MAX(flaky_flag) AS flaky_flag
              FROM case_runs_raw
              GROUP BY branch, case_name, build_key, cloud_phase, report_time
            )
            SELECT DISTINCT
              cr.branch,
              bs.week_start,
              cr.case_name
            FROM build_scope bs
            JOIN case_runs cr
              ON cr.build_match_key = bs.build_match_key
             AND cr.cloud_phase = bs.cloud_phase
             AND {_case_build_time_match_expr(connection, "cr.report_time", "bs.start_time")}
            WHERE cr.flaky_flag = 1
            ORDER BY cr.branch, cr.case_name, bs.week_start
            """
        ),
        _distinct_case_params(filters, effective_repo),
    ).mappings()
    return [dict(row) for row in rows]


def _build_issue_scope_ctes(
    filters: CommonFilters,
    effective_repo: str,
    *,
    include_issue_status: bool = True,
) -> tuple[str, dict[str, Any]]:
    conditions = [
        "fi.repo = :repo",
        "fi.case_name IS NOT NULL",
        "fi.case_name <> ''",
    ]
    params: dict[str, Any] = {"repo": effective_repo}

    if filters.branch:
        conditions.append("fi.issue_branch = :branch")
        params["branch"] = filters.branch
    else:
        conditions.append("fi.issue_branch IS NOT NULL")
        conditions.append("fi.issue_branch <> ''")

    if include_issue_status and filters.issue_status:
        conditions.append("LOWER(fi.issue_status) = :issue_status")
        params["issue_status"] = filters.issue_status.lower()

    if filters.end_date:
        conditions.append("fi.issue_created_at < :issue_window_end")
        params["issue_window_end"] = filters.end_date + timedelta(days=1)

    if filters.start_date:
        conditions.append(
            "(LOWER(fi.issue_status) <> 'closed' OR fi.issue_closed_at IS NULL OR fi.issue_closed_at >= :issue_window_start)"
        )
        params["issue_window_start"] = filters.start_date

    where_clause = " AND ".join(conditions)
    ctes = f"""
        ranked_issues AS (
          SELECT
            fi.repo,
            fi.issue_number,
            fi.issue_url,
            fi.issue_title,
            fi.case_name,
            fi.issue_status,
            fi.issue_branch,
            fi.issue_created_at,
            fi.issue_closed_at,
            fi.last_reopened_at,
            fi.reopen_count,
            ROW_NUMBER() OVER (
              PARTITION BY fi.repo, COALESCE(NULLIF(fi.issue_branch, ''), '{UNKNOWN_ISSUE_BRANCH}'), fi.case_name
              ORDER BY fi.issue_created_at DESC, fi.issue_number DESC
            ) AS rn
          FROM ci_l1_flaky_issues fi
          WHERE {where_clause}
        ),
        issue_cases AS (
          SELECT
            repo,
            issue_number,
            issue_url,
            issue_title,
            case_name,
            issue_status,
            issue_branch,
            issue_created_at,
            issue_closed_at,
            last_reopened_at,
            reopen_count
          FROM ranked_issues
          WHERE rn = 1
        )
    """
    return ctes, params


def _fetch_issue_latest_rows(
    connection: Connection,
    filters: CommonFilters,
    effective_repo: str,
) -> list[dict[str, Any]]:
    conditions = [
        "fi.repo = :repo",
        "fi.issue_number IS NOT NULL",
    ]
    params: dict[str, Any] = {"repo": effective_repo}

    if filters.branch:
        conditions.append("fi.issue_branch = :branch")
        params["branch"] = filters.branch
    else:
        conditions.append("fi.issue_branch IS NOT NULL")
        conditions.append("fi.issue_branch <> ''")

    rows = connection.execute(
        text(
            f"""
            WITH ranked_issues AS (
              SELECT
                fi.*,
                ROW_NUMBER() OVER (
                  PARTITION BY fi.repo, fi.issue_number
                  ORDER BY fi.issue_updated_at DESC, fi.updated_at DESC, fi.id DESC
                ) AS rn
              FROM ci_l1_flaky_issues fi
              WHERE {' AND '.join(conditions)}
            )
            SELECT
              repo,
              issue_number,
              issue_status,
              issue_branch,
              issue_created_at,
              issue_closed_at,
              last_reopened_at,
              reopen_count
            FROM ranked_issues
            WHERE rn = 1
            """
        ),
        params,
    ).mappings()
    return [dict(row) for row in rows]


def _fetch_linked_pull_rows(
    connection: Connection,
    issue_keys: list[tuple[str, int]],
) -> list[dict[str, Any]]:
    if not issue_keys:
        return []

    clauses: list[str] = []
    params: dict[str, Any] = {}
    for index, (issue_repo, issue_number) in enumerate(issue_keys):
        clauses.append(
            f"(l.issue_repo = :issue_repo_{index} AND l.issue_number = :issue_number_{index})"
        )
        params[f"issue_repo_{index}"] = issue_repo
        params[f"issue_number_{index}"] = issue_number

    rows = connection.execute(
        text(
            f"""
            SELECT DISTINCT
              p.pr_repo AS repo,
              p.pr_number AS number,
              p.pr_state AS state,
              p.pr_created_at AS created_at,
              p.pr_closed_at AS closed_at,
              CASE WHEN p.pr_merged_at IS NOT NULL THEN 1 ELSE 0 END AS merged,
              p.pr_merged_at AS merged_at
            FROM ci_l1_flaky_issue_pr_links l
            JOIN ci_l1_flaky_linked_prs p
              ON p.pr_repo = l.pr_repo
             AND p.pr_number = l.pr_number
            WHERE ({' OR '.join(clauses)})
            ORDER BY p.pr_repo, p.pr_number
            """
        ),
        params,
    ).mappings()
    return [dict(row) for row in rows]

def _latest_complete_week_start(end_date: date | None) -> date | None:
    if end_date is None:
        return None
    week_start = end_date - timedelta(days=end_date.weekday())
    if end_date >= week_start + timedelta(days=6):
        return week_start
    return week_start - timedelta(days=7)


def _parse_datetime_value(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    raw = str(value).strip()
    if raw == "":
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _week_start_iso_from_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    week_start = value.date() - timedelta(days=value.date().weekday())
    return week_start.isoformat()


def _entity_exists_as_of(value: Any, as_of_date: date) -> bool:
    timestamp = _parse_datetime_value(value)
    if timestamp is None:
        return False
    return timestamp < datetime.combine(as_of_date + timedelta(days=1), datetime.min.time())


def _resolve_issue_state_as_of(row: dict[str, Any], as_of_date: date) -> str | None:
    if not _entity_exists_as_of(row.get("issue_created_at"), as_of_date):
        return None

    as_of_exclusive = datetime.combine(as_of_date + timedelta(days=1), datetime.min.time())
    latest_state = "open"
    latest_event_time = _parse_datetime_value(row.get("issue_created_at")) or datetime.min

    issue_closed_at = _parse_datetime_value(row.get("issue_closed_at"))
    if issue_closed_at is not None and issue_closed_at < as_of_exclusive and issue_closed_at >= latest_event_time:
        latest_state = "closed"
        latest_event_time = issue_closed_at

    last_reopened_at = _parse_datetime_value(row.get("last_reopened_at"))
    if (
        last_reopened_at is not None
        and last_reopened_at < as_of_exclusive
        and last_reopened_at >= latest_event_time
    ):
        latest_state = "open"
        latest_event_time = last_reopened_at

    current_status = str(row.get("issue_status") or "").lower()
    if current_status == "closed" and issue_closed_at is None:
        return "closed"
    return latest_state


def _resolve_pull_state_as_of(row: dict[str, Any], as_of_date: date) -> str | None:
    if not _entity_exists_as_of(row.get("created_at"), as_of_date):
        return None

    as_of_exclusive = datetime.combine(as_of_date + timedelta(days=1), datetime.min.time())
    latest_state = "open"
    latest_event_time = _parse_datetime_value(row.get("created_at")) or datetime.min

    closed_at = _parse_datetime_value(row.get("closed_at"))
    if closed_at is not None and closed_at < as_of_exclusive and closed_at >= latest_event_time:
        latest_state = "closed"

    merged_at = _parse_datetime_value(row.get("merged_at"))
    # Merged is terminal, even if GitHub records the PR's closure later.
    if merged_at is not None and merged_at < as_of_exclusive:
        latest_state = "merged"

    current_state = str(row.get("state") or "").lower()
    if current_state == "closed" and closed_at is None and merged_at is None:
        return "closed"
    return latest_state


def _issue_overlaps_window(
    row: dict[str, Any],
    *,
    start_date: date | None,
    end_date: date | None,
) -> bool:
    created_at = _parse_datetime_value(row.get("issue_created_at"))
    if created_at is None:
        return False

    start_dt = datetime.combine(start_date, datetime.min.time()) if start_date else None
    end_exclusive_dt = (
        datetime.combine(end_date + timedelta(days=1), datetime.min.time())
        if end_date
        else None
    )
    closed_at = _parse_datetime_value(row.get("issue_closed_at"))
    status = str(row.get("issue_status") or "").lower()

    if end_exclusive_dt and created_at >= end_exclusive_dt:
        return False
    if start_dt:
        if status != "closed" or closed_at is None:
            return True
        return closed_at >= start_dt
    return True


def _flaky_build_expr(table_alias: str) -> str:
    """Filter inferred flaky builds by the current, human-review-first error category."""
    return (
        f"({table_alias}.is_flaky = 1 AND "
        f"COALESCE({table_alias}.revise_error_l1_category, "
        f"{table_alias}.error_l1_category, '') <> 'INFRA')"
    )


def _build_build_where(
    filters: CommonFilters,
    *,
    table_alias: str,
) -> tuple[str, dict[str, Any]]:
    conditions = ["1=1"]
    params: dict[str, Any] = {}
    prefix = f"{table_alias}."

    if filters.repo:
        conditions.append(f"{prefix}repo_full_name = :repo")
        params["repo"] = filters.repo

    if filters.branch:
        conditions.append(branch_match_expr(table_alias))
        params["branch"] = filters.branch

    job_clause, job_params = build_multi_value_clause(
        f"{prefix}job_name",
        filters.job_names,
        bind_prefix="job_name",
    )
    if job_clause:
        conditions.append(job_clause)
        params.update(job_params)

    if filters.cloud_phase:
        conditions.append(f"{prefix}cloud_phase = :cloud_phase")
        params["cloud_phase"] = filters.cloud_phase

    if filters.start_date:
        conditions.append(f"{prefix}start_time >= :start_time_from")
        params["start_time_from"] = filters.start_date

    if filters.end_date:
        conditions.append(f"{prefix}start_time < :start_time_to")
        params["start_time_to"] = filters.end_date + timedelta(days=1)

    return " AND ".join(conditions), params


def _distinct_case_params(filters: CommonFilters, effective_repo: str) -> dict[str, Any]:
    params: dict[str, Any] = {"repo": effective_repo}
    if filters.branch:
        params["branch"] = filters.branch
    _, job_params = build_multi_value_clause(
        "b.job_name",
        filters.job_names,
        bind_prefix="job_name",
    )
    params.update(job_params)
    if filters.cloud_phase:
        params["cloud_phase"] = filters.cloud_phase.upper()
    if filters.start_date:
        params["start_time_from"] = filters.start_date
        params["case_report_time_from"] = filters.start_date
    if filters.end_date:
        params["start_time_to"] = filters.end_date + timedelta(days=1)
        params["case_report_time_to"] = filters.end_date + timedelta(days=2)
    return params


def _distinct_pr_key_expr(connection: Connection, table_alias: str) -> str:
    prefix = f"{table_alias}."
    if connection.dialect.name == "sqlite":
        return f"{prefix}repo_full_name || '#' || CAST({prefix}pr_number AS TEXT)"
    return f"CONCAT({prefix}repo_full_name, '#', CAST({prefix}pr_number AS CHAR))"


def _optional_clause(value: object | None, clause: str) -> str:
    return clause if value is not None else ""


def _case_run_identity_columns(
    connection: Connection, *, include_github_actions: bool = False, normalized_key: bool = False,
) -> str:
    build_key = "pcr.normalized_build_key" if normalized_key else f"""COALESCE(
        NULLIF(pcr.normalized_build_key, ''),
        {_normalize_case_build_key_expr(connection, "pcr.build_url")}
    )"""
    cloud_phase = f"""UPPER(COALESCE(
        NULLIF(pcr.cloud_phase, ''),
        {_case_cloud_phase_expr("pcr.build_url")}
    ))"""
    if include_github_actions:
        github_run = _github_actions_build_key_expr(connection, "pcr.build_url")
        build_key = f"COALESCE({github_run}, {build_key})"
        # Old derived rows classify unsupported controllers as TENCENT. A GitHub
        # workflow's URL does not establish where its runners actually execute.
        cloud_phase = f"CASE WHEN {github_run} IS NOT NULL THEN 'UNKNOWN' ELSE {cloud_phase} END"
    return f"{build_key} AS build_key, {cloud_phase} AS cloud_phase"


def _github_actions_build_key_expr(connection: Connection, column_name: str) -> str:
    if connection.dialect.name == "sqlite":
        return f"normalize_github_actions_build_url({column_name})"
    trimmed = f"TRIM(COALESCE({column_name}, ''))"
    return (
        f"CASE WHEN REGEXP_LIKE({trimmed}, '{GITHUB_ACTIONS_RUN_PATTERN}', 'c') "
        f"THEN CONCAT(TRIM(TRAILING '/' FROM LOWER(REGEXP_REPLACE({trimmed}, "
        "'/attempts/[1-9][0-9]*/?$', ''))), '/') ELSE NULL END"
    )


def _normalize_case_build_key_expr(connection: Connection, column_name: str) -> str:
    if connection.dialect.name == "sqlite":
        return f"normalize_build_url({column_name})"

    trimmed = f"TRIM(COALESCE({column_name}, ''))"
    without_redirect = f"REPLACE({trimmed}, '/display/redirect', '')"
    canonical_host = (
        "CASE "
        f"WHEN {without_redirect} = '' THEN NULL "
        f"WHEN {without_redirect} REGEXP '^https?://prow\\\\.(tidb|pingcap)\\\\.net/' THEN 'https://prow.tidb.net' "
        f"WHEN {without_redirect} LIKE 'https://do.pingcap.net/%' THEN 'https://do.pingcap.net' "
        f"WHEN {without_redirect} REGEXP '^https?://jenkins\\\\.jenkins\\\\.svc\\\\.cluster\\\\.local(:[0-9]+)?/' THEN 'https://prow.tidb.net' "
        f"WHEN {without_redirect} NOT REGEXP '^https?://' THEN 'https://prow.tidb.net' "
        "ELSE NULL "
        "END"
    )
    stripped_known_host = (
        "CASE "
        f"WHEN {without_redirect} = '' THEN NULL "
        f"WHEN {without_redirect} REGEXP '^https?://prow\\\\.(tidb|pingcap)\\\\.net/' "
        f"THEN REGEXP_REPLACE({without_redirect}, '^https?://prow\\\\.(tidb|pingcap)\\\\.net', '') "
        f"WHEN {without_redirect} REGEXP '^https?://do\\\\.pingcap\\\\.net/' "
        f"THEN REGEXP_REPLACE({without_redirect}, '^https?://do\\\\.pingcap\\\\.net', '') "
        f"WHEN {without_redirect} REGEXP '^https?://jenkins\\\\.jenkins\\\\.svc\\\\.cluster\\\\.local(:[0-9]+)?/' "
        f"THEN REGEXP_REPLACE({without_redirect}, '^https?://jenkins\\\\.jenkins\\\\.svc\\\\.cluster\\\\.local(:[0-9]+)?', '') "
        f"ELSE {without_redirect} "
        "END"
    )
    normalized_path = (
        "CASE "
        f"WHEN {stripped_known_host} IS NULL OR {stripped_known_host} = '' THEN NULL "
        f"WHEN LEFT({stripped_known_host}, 1) = '/' THEN {stripped_known_host} "
        f"ELSE CONCAT('/', TRIM(LEADING '/' FROM {stripped_known_host})) "
        "END"
    )
    canonical_path = (
        "CASE "
        f"WHEN {normalized_path} IS NULL THEN NULL "
        f"WHEN {normalized_path} LIKE '/job/%' THEN CONCAT('/jenkins', {normalized_path}) "
        f"ELSE {normalized_path} "
        "END"
    )
    return (
        "CASE "
        f"WHEN {canonical_path} IS NULL OR {canonical_path} = '' OR {canonical_host} IS NULL THEN NULL "
        f"WHEN RIGHT({canonical_path}, 1) = '/' THEN CONCAT({canonical_host}, {canonical_path}) "
        f"ELSE CONCAT({canonical_host}, {canonical_path}, '/') "
        "END"
    )


def _legacy_tencent_build_key_expr(column_name: str) -> str:
    return f"REPLACE({column_name}, 'https://do.pingcap.net/', 'https://prow.tidb.net/')"


def _case_cloud_phase_expr(column_name: str) -> str:
    return (
        "CASE "
        f"WHEN COALESCE({column_name}, '') LIKE 'https://prow.tidb.net/%' "
        f"OR COALESCE({column_name}, '') LIKE 'https://prow.pingcap.net/%' THEN 'GCP' "
        "ELSE 'TENCENT' "
        "END"
    )


def _case_build_time_match_expr(connection: Connection, report_time_column: str, start_time_column: str) -> str:
    if connection.dialect.name == "sqlite":
        return f"{report_time_column} BETWEEN {start_time_column} AND datetime({start_time_column}, '+24 hours')"
    return f"{report_time_column} BETWEEN {start_time_column} AND {start_time_column} + INTERVAL 24 HOUR"


def _week_columns(
    start_date: date | None,
    end_date: date | None,
    rows: list[dict[str, Any]],
) -> list[str]:
    if start_date and end_date:
        current = start_date - timedelta(days=start_date.weekday())
        last = end_date - timedelta(days=end_date.weekday())
        weeks: list[str] = []
        while current <= last:
            weeks.append(current.isoformat())
            current += timedelta(days=7)
        return weeks
    return sorted({str(row["week_start"]) for row in rows if row.get("week_start") is not None})


def _ordered_branches(branches: Any, selected_branch: str | None) -> list[str]:
    if selected_branch:
        return [selected_branch]

    preferred_order = {"master": 0, "release-8.5": 1}
    return sorted(set(branches), key=lambda item: (preferred_order.get(item, 99), item))


def _issue_case_key(*, issue_branch: Any, case_name: Any) -> tuple[str, str]:
    return (str(issue_branch or ""), str(case_name))


def _issue_display_name(
    *,
    case_name: str,
    issue_branch: Any,
    selected_branch: str | None,
) -> str:
    if selected_branch or not issue_branch:
        return case_name
    return f"[{issue_branch}] {case_name}"


def _build_rate_metric(
    *,
    week_start: str,
    flaky_runs: int,
    total_runs_est: int,
) -> dict[str, Any]:
    flaky_rate_pct = rate_pct(flaky_runs, total_runs_est) if total_runs_est else None
    rate_label = f"{flaky_rate_pct:.2f}%" if flaky_rate_pct is not None else "N/A"
    return {
        "week_start": week_start,
        "flaky_runs": flaky_runs,
        "total_runs_est": total_runs_est,
        "flaky_rate_pct": flaky_rate_pct,
        "cell": f"{rate_label} ({flaky_runs}/{total_runs_est})",
    }
