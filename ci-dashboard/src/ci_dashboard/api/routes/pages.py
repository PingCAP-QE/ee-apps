from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.engine import Engine

from ci_dashboard.api.cost_maintenance import require_cost_available
from ci_dashboard.api.dependencies import get_engine
from ci_dashboard.api.queries.base import MAX_RANKING_LIMIT, CommonFilters
from ci_dashboard.api.queries.cost import COST_DRILLDOWN_CHILD_GROUPS, CIWeeklyCostSection
from ci_dashboard.api.queries.pages import (
    FlakySection,
    get_build_trend_page,
    get_cost_budget_pace_page,
    get_cost_engineering_group_share_page,
    get_cost_filter_values_page,
    get_cost_insight_page,
    get_cost_repo_group_stack_page,
    get_cost_share_page,
    get_cost_sources_page,
    get_cost_trend_page,
    get_cost_unmatched_resources_page,
    get_cost_weekly_account_summaries_page,
    get_ci_weekly_cost_report_page,
    get_weekly_cost_allocation_page,
    get_weekly_cost_report_page,
    get_weekly_cost_trend_page,
    get_flaky_page,
    get_overview_page,
    get_runtime_insights_page,
)
from ci_dashboard.api.queries.runtime import get_error_builds, get_error_top_jobs
from ci_dashboard.api.routes.common import get_common_filters, get_cost_filters

router = APIRouter(prefix="/api/v1/pages", tags=["pages"])


@router.get("/overview")
def overview_page(
    filters: CommonFilters = Depends(get_common_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_overview_page(engine, filters)


@router.get("/ci-status")
def ci_status_page(
    filters: CommonFilters = Depends(get_common_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_build_trend_page(engine, filters)


@router.get("/flaky")
def flaky_page(
    filters: CommonFilters = Depends(get_common_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_flaky_page(engine, filters)


@router.get("/flaky/{section}")
def flaky_page_section(
    section: FlakySection,
    filters: CommonFilters = Depends(get_common_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    """Return one independent query family without waiting for unrelated panels."""
    return get_flaky_page(engine, filters, section=section)


@router.get("/runtime-insights")
def runtime_insights_page(
    filters: CommonFilters = Depends(get_common_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_runtime_insights_page(engine, filters)


@router.get("/cost", dependencies=[Depends(require_cost_available)])
def cost_page(
    filters: CommonFilters = Depends(get_cost_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_cost_insight_page(engine, filters)


@router.get("/cost-sources", dependencies=[Depends(require_cost_available)])
def cost_sources_page(
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_cost_sources_page(engine)


@router.get("/cost-filter-values", dependencies=[Depends(require_cost_available)])
def cost_filter_values_page(
    filters: CommonFilters = Depends(get_cost_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_cost_filter_values_page(engine, filters)


@router.get("/cost-trend", dependencies=[Depends(require_cost_available)])
def cost_trend_page(
    drilldown_group: str | None = Query(default=None, pattern="^(team|cost_driver)$"),
    drilldown_value: str | None = None,
    allocation_basis: str | None = Query(default=None, pattern="^current_attribution$"),
    filters: CommonFilters = Depends(get_cost_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_cost_trend_page(
        engine,
        filters,
        drilldown_group=drilldown_group,
        drilldown_value=drilldown_value,
    )


@router.get("/cost-share", dependencies=[Depends(require_cost_available)])
def cost_share_page(
    allocation_basis: str | None = Query(default=None, pattern="^current_attribution$"),
    dimension: str = Query(
        "owner",
        pattern="^(account|owner|team|service|sku|cost_driver|project|service_exec_id|region)$",
    ),
    drilldown_group: str | None = Query(default=None, pattern="^(team|cost_driver)$"),
    drilldown_value: str | None = None,
    filters: CommonFilters = Depends(get_cost_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    _validate_cost_drilldown_child(dimension, drilldown_group)
    return get_cost_share_page(
        engine,
        filters,
        dimension=dimension,
        drilldown_group=drilldown_group,
        drilldown_value=drilldown_value,
    )


@router.get("/cost-budget-pace", dependencies=[Depends(require_cost_available)])
def cost_budget_pace_page(
    filters: CommonFilters = Depends(get_cost_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_cost_budget_pace_page(engine, filters)


@router.get("/cost-weekly-account-summaries", dependencies=[Depends(require_cost_available)])
def cost_weekly_account_summaries_page(
    filters: CommonFilters = Depends(get_cost_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_cost_weekly_account_summaries_page(engine, filters)


@router.get("/ci-weekly-cost", dependencies=[Depends(require_cost_available)])
def ci_weekly_cost_report_page(
    section: CIWeeklyCostSection = "all",
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_ci_weekly_cost_report_page(engine, section=section)


@router.get("/weekly-cost", dependencies=[Depends(require_cost_available)])
def weekly_cost_report_page(
    include_trend: bool = Query(True),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_weekly_cost_report_page(engine, include_trend=include_trend)


@router.get("/weekly-cost/trend", dependencies=[Depends(require_cost_available)])
def weekly_cost_trend_page(
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_weekly_cost_trend_page(engine)


@router.get("/weekly-cost/allocation", dependencies=[Depends(require_cost_available)])
def weekly_cost_allocation_page(
    period: str = Query("month", pattern="^(week|month|current_month)$"),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_weekly_cost_allocation_page(engine, period)


@router.get("/cost-repo-group-stack", dependencies=[Depends(require_cost_available)])
def cost_repo_group_stack_page(
    allocation_basis: str | None = Query(default=None, pattern="^current_attribution$"),
    group_by: str = Query(
        "repo",
        pattern="^(repo|author|account|owner|team|target_branch|service|sku|cost_driver|project|region|service_exec_id)$",
    ),
    drilldown_group: str | None = Query(default=None, pattern="^(team|cost_driver)$"),
    drilldown_value: str | None = None,
    filters: CommonFilters = Depends(get_cost_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    _validate_cost_drilldown_child(group_by, drilldown_group)
    return get_cost_repo_group_stack_page(
        engine,
        filters,
        group_by=group_by,
        drilldown_group=drilldown_group,
        drilldown_value=drilldown_value,
    )


@router.get("/cost-engineering-group-share", dependencies=[Depends(require_cost_available)])
def cost_engineering_group_share_page(
    allocation_basis: str | None = Query(default=None, pattern="^current_attribution$"),
    filters: CommonFilters = Depends(get_cost_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_cost_engineering_group_share_page(
        engine,
        filters,
    )


@router.get("/cost-unmatched-resources", dependencies=[Depends(require_cost_available)])
def cost_unmatched_resources_page(
    allocation_basis: str | None = Query(default=None, pattern="^current_attribution$"),
    owner: str | None = Query(default=None, max_length=255),
    service_name: str | None = None,
    sort_by: str = Query("list_cost", pattern="^(list_cost|duration)$"),
    page_size: int = Query(50, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=512),
    scope_dimension: str | None = Query(default=None, pattern="^(team|project)$"),
    scope_value: str | None = Query(default=None, max_length=255),
    filters: CommonFilters = Depends(get_cost_filters),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    try:
        return get_cost_unmatched_resources_page(
            engine,
            filters,
            owner=owner,
            service_name=service_name,
            sort_by=sort_by,
            page_size=page_size,
            cursor=cursor,
            scope_dimension=scope_dimension,
            scope_value=scope_value,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def _validate_cost_drilldown_child(child_group: str, drilldown_group: str | None) -> None:
    if not drilldown_group:
        return
    expected_child = COST_DRILLDOWN_CHILD_GROUPS.get(drilldown_group)
    if expected_child != child_group:
        raise HTTPException(
            status_code=400,
            detail=f"drilldown_group={drilldown_group!r} requires {expected_child!r} child group",
        )


@router.get("/runtime-error-top-jobs")
def runtime_error_top_jobs(
    filters: CommonFilters = Depends(get_common_filters),
    error_l1_category: str | None = None,
    error_l2_subcategory: str | None = None,
    limit: int = Query(default=10, ge=1),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_error_top_jobs(
        engine,
        filters,
        limit=min(limit, MAX_RANKING_LIMIT),
        l1_category=error_l1_category,
        l2_subcategory=error_l2_subcategory,
    )


@router.get("/runtime-error-builds")
def runtime_error_builds(
    filters: CommonFilters = Depends(get_common_filters),
    selected_job_name: str | None = None,
    error_l1_category: str | None = None,
    error_l2_subcategory: str | None = None,
    limit: int = Query(default=15, ge=1),
    engine: Engine = Depends(get_engine),
) -> dict[str, object]:
    return get_error_builds(
        engine,
        filters,
        job_name=selected_job_name,
        limit=min(limit, MAX_RANKING_LIMIT),
        l1_category=error_l1_category,
        l2_subcategory=error_l2_subcategory,
    )
