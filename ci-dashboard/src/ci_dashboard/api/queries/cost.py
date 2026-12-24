from __future__ import annotations

import base64
import binascii
import calendar
import hashlib
import json
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from ci_dashboard.api.queries.base import CommonFilters, bucket_expr, rate_pct, to_number
from ci_dashboard.api.queries.ci_cost_categories import (
    CI_WEEKLY_COST_SOURCES,
    get_ci_weekly_cost_category_share,
)

from ci_dashboard.common.cost_serving import ESSD_SOURCE, ESSD_TABLES, current_enabled, essd_tables_available, serving_tables

COST_STACK_LIMIT = 8
COST_STACK_OTHERS_DIMENSION = "__cost_stack_others__"
VALID_COST_STACK_GROUPS = frozenset(
    {
        "repo",
        "author",
        "account",
        "owner",
        "team",
        "target_branch",
        "service",
        "sku",
        "cost_driver",
        "project",
        "region",
        "service_exec_id",
    }
)
COST_SHARE_LIMIT = 8
WEEKLY_COST_TEAM_SHARE_LIMIT = 8
WEEKLY_COST_UNATTRIBUTED_TEAM_NAME = "Unattributed"
WEEKLY_COST_NO_PROJECT_NAME = "(no project)"
VALID_COST_SHARE_DIMENSIONS = frozenset(
    {"account", "owner", "team", "service", "sku", "cost_driver", "project", "service_exec_id", "region"}
)
COST_DRILLDOWN_CHILD_GROUPS = {
    "team": "owner",
    "cost_driver": "sku",
}
RESOURCE_BREAKDOWN_DEFAULT_PAGE_SIZE = 50
RESOURCE_BREAKDOWN_MAX_PAGE_SIZE = 100
UNMATCHED_RESOURCE_SORTS = frozenset({"list_cost", "duration"})
RESOURCE_BREAKDOWN_SCOPE_DIMENSIONS = frozenset({"team", "project"})
NO_OWNER_LABEL = "(no owner)"
NO_TEAM_LABEL = "(no team)"
ENGINEERING_GROUP_NAME = "Engineering Group"
COST_DATA_LAG_DAYS = 4
CNY_PER_USD = Decimal("6.5")
FORECAST_WINDOW_DAYS = 14
BUDGET_FALLBACK_MAX_DAYS = 31
CURRENT_ATTRIBUTION_BASIS = "current_attribution"
COST_ATTRIBUTION_SOURCE_DATE_INDEX = "idx_cost_attribution_source_date_employee"
TIFLASH_COST_SOURCES = frozenset(
    {
        ("gcp", "pingcap-testing-account"),
        ("aws", "946646677266"),
    }
)
COST_UNMATCHED_SOURCE_DATE_NAMESPACE_INDEX = "idx_cost_unmatched_source_date_namespace"
WeeklyCostBudgetScope = tuple[set[tuple[str, str]], set[str] | None, date, date]
CIWeeklyCostSection = Literal["all", "overview", "share", "categories"]
COST_DRIVER_LABELS = {
    "compute": "Compute",
    "block_storage": "Block storage",
    "nat": "NAT",
    "data_transfer": "Data transfer",
    "object_storage": "Object storage",
    "logs": "Logs",
    "other": "Other",
}


@dataclass(frozen=True)
class BudgetPeriod:
    amount: float
    start_date: date
    end_date: date

    @property
    def days(self) -> int:
        return max((self.end_date - self.start_date).days + 1, 1)


def get_cost_page(engine: Engine, filters: CommonFilters) -> dict[str, Any]:
    cost_filters = _cost_filters(filters)
    if engine.dialect.name == "sqlite":
        sections = {
            "cost_trend": get_cost_trend(engine, cost_filters),
            "repo_group_stack": get_repo_group_cost_stack(engine, cost_filters),
            "engineering_group_share": get_engineering_group_share(engine, cost_filters),
        }
    else:
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = {
                "cost_trend": executor.submit(get_cost_trend, engine, cost_filters),
                "repo_group_stack": executor.submit(
                    get_repo_group_cost_stack,
                    engine,
                    cost_filters,
                ),
                "engineering_group_share": executor.submit(
                    get_engineering_group_share,
                    engine,
                    cost_filters,
                ),
            }
            sections = {name: future.result() for name, future in futures.items()}

    return {
        "scope": cost_filters.meta(),
        **sections,
    }


def get_cost_trend(
    engine: Engine,
    filters: CommonFilters,
    *,
    drilldown_group: str | None = None,
    drilldown_value: str | None = None,
) -> dict[str, Any]:
    with engine.begin() as connection:
        where_clause, params = _build_cost_where(filters, table_alias="c")
        drilldown = _cost_drilldown_filter(
            connection,
            child_group=None,
            drilldown_group=drilldown_group,
            drilldown_value=drilldown_value,
        )
        from_clause = "cost_attribution_daily c"
        index_hint = _cost_aggregate_read_hint(connection, filters)
        if drilldown:
            from_clause = drilldown["from_clause"]
            where_clause = f"{where_clause} AND {drilldown['condition']}"
            params = {**params, **drilldown["params"]}
        from_clause, team_filter_params = _cost_filter_from_clause(connection, filters, from_clause)
        params.update(team_filter_params)
        bucket = bucket_expr(connection, "c.usage_date", filters.granularity)
        list_cost_expr = _billing_report_list_cost_expr("c")
        net_cost_expr = _usd_cost_expr("c", "c.net_cost")
        effective_cost_expr = _usd_cost_expr("c", "c.effective_cost")
        rows = connection.execute(
            text(
                f"""
                WITH bucketed AS (
                  SELECT {index_hint}
                    {bucket} AS bucket_start,
                    SUM({net_cost_expr}) AS net_cost,
                    SUM({effective_cost_expr}) AS effective_cost,
                    SUM({list_cost_expr}) AS list_cost,
                    SUM(CASE WHEN c.list_cost IS NOT NULL THEN {list_cost_expr} ELSE 0 END) AS total_resource_cost,
                    SUM(CASE WHEN c.list_cost IS NOT NULL AND c.attribution_status = 'matched' THEN {list_cost_expr} ELSE 0 END) AS matched_resource_cost
                  FROM {from_clause}
                  WHERE {where_clause}
                  GROUP BY bucket_start
                )
                SELECT bucket_start,
                  net_cost,
                  effective_cost,
                  list_cost,
                  SUM(total_resource_cost) OVER () AS total_resource_cost,
                  SUM(matched_resource_cost) OVER () AS matched_resource_cost
                FROM bucketed
                ORDER BY bucket_start
                """
            ),
            params,
        ).mappings()
        data_rows = [dict(row) for row in rows]
        buckets = _bucket_starts(filters, data_rows)
    summary_net_cost = sum(_money(row["net_cost"]) for row in data_rows)
    summary_effective_cost = sum(_money(row["effective_cost"]) for row in data_rows)
    summary_list_cost = sum(_money(row["list_cost"]) for row in data_rows)
    total_resource_cost = _money(data_rows[0]["total_resource_cost"]) if data_rows else 0.0
    matched_resource_cost = _money(data_rows[0]["matched_resource_cost"]) if data_rows else 0.0

    net_cost_by_bucket = {bucket: 0.0 for bucket in buckets}
    list_cost_by_bucket = {bucket: 0.0 for bucket in buckets}
    for row in data_rows:
        bucket_start = str(row["bucket_start"])
        net_cost_by_bucket[bucket_start] = _money(row["net_cost"])
        list_cost_by_bucket[bucket_start] = _money(row["list_cost"])

    return {
        "series": [
            {
                "key": "list_cost",
                "label": "List cost",
                "type": "bar",
                "points": [[bucket, list_cost_by_bucket[bucket]] for bucket in buckets],
            },
            {
                "key": "net_cost",
                "label": "Net cost",
                "type": "line",
                "points": [[bucket, net_cost_by_bucket[bucket]] for bucket in buckets],
            },
        ],
        "meta": {
            **filters.meta(),
            **(
                {
                    "drilldown_group": drilldown["group"],
                    "drilldown_value": drilldown["value"],
                }
                if drilldown
                else {}
            ),
            "allocation_basis": CURRENT_ATTRIBUTION_BASIS,
            "summary": {
                "net_cost": round(summary_net_cost, 2),
                "effective_cost": round(summary_effective_cost, 2),
                "list_cost": round(summary_list_cost, 2),
                "matched_resource_pct": rate_pct(matched_resource_cost, total_resource_cost),
                "matched_resource_cost": matched_resource_cost,
                "total_resource_cost": total_resource_cost,
            },
        },
    }








def get_budget_pace(engine: Engine, filters: CommonFilters) -> dict[str, Any]:
    cost_filters = _cost_filters(filters)
    with engine.begin() as connection:
        budget_health = _budget_health_snapshot(connection, cost_filters)
    return {
        "scope": cost_filters.meta(),
        "budget_health": budget_health,
    }


def get_repo_group_cost_stack(
    engine: Engine,
    filters: CommonFilters,
    *,
    group_by: str = "repo",
    drilldown_group: str | None = None,
    drilldown_value: str | None = None,
) -> dict[str, Any]:
    if group_by not in VALID_COST_STACK_GROUPS:
        group_by = "repo"

    with engine.begin() as connection:
        where_clause, params = _build_cost_where(filters, table_alias="c")
        index_hint = _cost_aggregate_read_hint(connection, filters)
        bucket = bucket_expr(connection, "c.usage_date", filters.granularity)
        dimension = _cost_stack_dimension(connection, group_by)
        dimension_key_expr = _cost_stack_dimension_key_expr(connection, dimension["expr"])
        dimension_label_expr = _cost_stack_dimension_label_expr(connection, dimension["expr"])
        drilldown = _cost_drilldown_filter(
            connection,
            child_group=group_by,
            drilldown_group=drilldown_group,
            drilldown_value=drilldown_value,
        )
        if drilldown:
            dimension = {
                **dimension,
                "from_clause": drilldown["from_clause"],
                "params": {**dimension["params"], **drilldown["params"]},
            }
            where_clause = f"{where_clause} AND {drilldown['condition']}"
        from_clause, team_filter_params = _cost_filter_from_clause(
            connection, filters, dimension["from_clause"]
        )
        dimension = {**dimension, "from_clause": from_clause}
        params.update(team_filter_params)

        list_cost_expr = _billing_report_list_cost_expr("c")
        rows = connection.execute(
            text(
                f"""
                SELECT {index_hint}
                  {bucket} AS bucket_start,
                  {dimension_key_expr} AS dimension_key,
                  {dimension_label_expr} AS dimension_name,
                  SUM({list_cost_expr}) AS list_cost
                FROM {dimension["from_clause"]}
                WHERE {where_clause}
                GROUP BY bucket_start, dimension_key
                ORDER BY bucket_start, dimension_key
                """
            ),
            {**params, **dimension["params"]},
        ).mappings()
        data_rows = [dict(row) for row in rows]

    dimension_totals: dict[str, Any] = {}
    labels_by_dimension_key: dict[str, str] = {}
    for row in data_rows:
        dimension_name = str(row["dimension_name"] or dimension["empty_label"])
        dimension_key = str(row["dimension_key"] or dimension_name.lower())
        labels_by_dimension_key[dimension_key] = min(
            labels_by_dimension_key.get(dimension_key, dimension_name),
            dimension_name,
        )
        list_cost = row["list_cost"]
        if dimension_key not in dimension_totals:
            dimension_totals[dimension_key] = list_cost
        elif list_cost is not None:
            dimension_totals[dimension_key] = (
                list_cost
                if dimension_totals[dimension_key] is None
                else dimension_totals[dimension_key] + list_cost
            )

    top_dimensions = sorted(
        dimension_totals,
        key=lambda key: (
            dimension_totals[key] is None,
            -(dimension_totals[key] or 0),
            key,
        ),
    )
    if not top_dimensions:
        return {
            "series": [],
            "items": [],
            "meta": _cost_dimension_meta(
                filters,
                limit=COST_STACK_LIMIT,
                dimension_key="group_by",
                dimension=group_by,
                drilldown=drilldown,
            ),
        }

    has_others = len(top_dimensions) > COST_STACK_LIMIT
    visible_dimensions = (
        top_dimensions[: COST_STACK_LIMIT - 1] if has_others else top_dimensions
    )
    visible_dimension_keys = set(visible_dimensions)
    if has_others:
        for row in data_rows:
            dimension_key = str(row["dimension_key"] or "")
            if dimension_key not in visible_dimension_keys:
                row["dimension_key"] = COST_STACK_OTHERS_DIMENSION

    buckets = _bucket_starts(filters, data_rows)
    stack_dimensions = [
        *visible_dimensions,
        *([COST_STACK_OTHERS_DIMENSION] if has_others else []),
    ]
    labels_by_dimension_key[COST_STACK_OTHERS_DIMENSION] = "Others"
    others_key = (
        _cost_stack_key(group_by, COST_STACK_OTHERS_DIMENSION, len(stack_dimensions) - 1)
        if has_others
        else None
    )
    stack_keys = {
        dimension_key: _cost_stack_key(
            group_by,
            labels_by_dimension_key[dimension_key]
            if dimension_key != COST_STACK_OTHERS_DIMENSION
            else dimension_key,
            index,
        )
        for index, dimension_key in enumerate(stack_dimensions)
    }
    values_by_key = {
        stack_keys[dimension_key]: {bucket: 0.0 for bucket in buckets}
        for dimension_key in stack_dimensions
    }
    labels_by_key = {
        stack_keys[dimension_key]: labels_by_dimension_key[dimension_key]
        for dimension_key in stack_dimensions
    }
    for row in data_rows:
        dimension_key = str(row["dimension_key"] or "")
        key = stack_keys[dimension_key]
        bucket_start = str(row["bucket_start"])
        values_by_key[key][bucket_start] += float(row["list_cost"] or 0)

    return {
        "series": [
            {
                "key": key,
                "label": labels_by_key[key],
                "type": "bar",
                "points": [[bucket, _money(values_by_key[key].get(bucket))] for bucket in buckets],
            }
            for key in values_by_key
        ],
        "items": [
            {
                "name": labels_by_key[key],
                "value": round(sum(_money(value) for value in values_by_key[key].values()), 2),
                **(
                    {"interactive": False}
                    if key == others_key
                    else {}
                ),
            }
            for key in values_by_key
        ],
        "meta": _cost_dimension_meta(
            filters,
            limit=COST_STACK_LIMIT,
            dimension_key="group_by",
            dimension=group_by,
            drilldown=drilldown,
        ),
    }


def get_cost_share(
    engine: Engine,
    filters: CommonFilters,
    *,
    dimension: str = "owner",
    drilldown_group: str | None = None,
    drilldown_value: str | None = None,
) -> dict[str, Any]:
    if dimension not in VALID_COST_SHARE_DIMENSIONS:
        dimension = "owner"

    with engine.begin() as connection:
        where_clause, params = _build_cost_where(filters, table_alias="c")
        index_hint = _cost_aggregate_read_hint(connection, filters)
        dimension_config = _cost_share_dimension(connection, dimension)
        drilldown = _cost_drilldown_filter(
            connection,
            child_group=dimension,
            drilldown_group=drilldown_group,
            drilldown_value=drilldown_value,
        )
        if drilldown:
            dimension_config = {
                **dimension_config,
                "from_clause": drilldown["from_clause"],
                "params": {**dimension_config["params"], **drilldown["params"]},
            }
            where_clause = f"{where_clause} AND {drilldown['condition']}"
        from_clause, team_filter_params = _cost_filter_from_clause(
            connection, filters, dimension_config["from_clause"]
        )
        dimension_config = {**dimension_config, "from_clause": from_clause}
        params.update(team_filter_params)
        list_cost_expr = _billing_report_list_cost_expr("c")
        rows = connection.execute(
            text(
                f"""
                SELECT {index_hint}
                  {dimension_config["expr"]} AS dimension_name,
                  SUM({list_cost_expr}) AS list_cost
                FROM {dimension_config["from_clause"]}
                WHERE {where_clause}
                  AND c.list_cost IS NOT NULL
                GROUP BY dimension_name
                ORDER BY list_cost DESC, dimension_name
                """
            ),
            {**params, **dimension_config["params"]},
        ).mappings()
        all_items = []
        for row in rows:
            value = _money(row["list_cost"])
            if value <= 0:
                continue
            all_items.append(
                {
                    "name": str(row["dimension_name"] or dimension_config["empty_label"]),
                    "value": value,
                }
            )

    total = sum(item["value"] for item in all_items)
    for item in all_items:
        item["share_pct"] = rate_pct(item["value"], total)
        item["interactive"] = False
    if dimension == "region":
        all_items = [item for item in all_items if item["share_pct"] >= 0.05]

    meta = _cost_dimension_meta(
        filters,
        limit=COST_SHARE_LIMIT,
        dimension_key="dimension",
        dimension=dimension,
        drilldown=drilldown,
        total_list_cost=round(total, 2),
    )
    return {
        "items": _share_items_limited_with_others(
            all_items,
            limit=COST_SHARE_LIMIT,
            total=total,
        ),
        "meta": meta,
    }


def get_engineering_group_share(
    engine: Engine,
    filters: CommonFilters,
) -> dict[str, Any]:
    with engine.begin() as connection:
        root = connection.execute(
            text(
                """
                SELECT id, path
                FROM roster_groups
                WHERE name = :group_name
                  AND is_active = 1
                ORDER BY id
                LIMIT 1
                """
            ),
            {"group_name": ENGINEERING_GROUP_NAME},
        ).mappings().first()
        if root is None:
            return {
                "level1": {
                    "items": [],
                    "meta": {
                        **filters.meta(),
                        "group_name": ENGINEERING_GROUP_NAME,
                        "allocation_basis": CURRENT_ATTRIBUTION_BASIS,
                    },
                },
                "level2": {
                    "items": [],
                    "meta": {
                        **filters.meta(),
                        "group_name": ENGINEERING_GROUP_NAME,
                        "allocation_basis": CURRENT_ATTRIBUTION_BASIS,
                    },
                },
            }

        where_clause, params = _build_cost_where(filters, table_alias="c")
        index_hint = _cost_aggregate_read_hint(connection, filters)
        list_cost_expr = _billing_report_list_cost_expr("c")
        level1_match = _like_prefix_expr(connection, "c_group.path", "level1_group.path")
        level2_match = _like_prefix_expr(connection, "c_group.path", "level2_group.path")
        from_clause, team_filter_params = _cost_filter_from_clause(
            connection,
            filters,
            f"""cost_attribution_daily c
                JOIN roster_groups c_group ON c_group.id = c.group_id
                JOIN roster_groups level1_group
                  ON level1_group.is_active = 1
                 AND level1_group.parent_id = :root_id
                 AND {level1_match}
                LEFT JOIN roster_groups level2_group
                  ON level2_group.is_active = 1
                 AND level2_group.parent_id = level1_group.id
                 AND {level2_match}""",
        )
        params.update(team_filter_params)
        rows = connection.execute(
            text(
                f"""
                SELECT {index_hint}
                  level1_group.id AS level1_id,
                  level1_group.name AS level1_name,
                  level2_group.id AS level2_id,
                  level2_group.name AS level2_name,
                  SUM({list_cost_expr}) AS list_cost
                FROM {from_clause}
                WHERE {where_clause}
                  AND c_group.path IS NOT NULL
                  AND c_group.path LIKE :root_path_like
                GROUP BY level1_group.id, level1_group.name, level2_group.id, level2_group.name
                """
            ),
            {
                **params,
                "root_id": root["id"],
                "root_path_like": f"{root['path']}%",
            },
        ).mappings()
        level1_costs: dict[tuple[Any, str], Any] = {}
        level2_costs: dict[tuple[Any, str], Any] = {}
        for row in rows:
            list_cost = row["list_cost"]
            level1_key = (row["level1_id"], str(row["level1_name"]))
            if level1_key not in level1_costs:
                level1_costs[level1_key] = list_cost
            elif list_cost is not None:
                level1_costs[level1_key] = (
                    list_cost
                    if level1_costs[level1_key] is None
                    else level1_costs[level1_key] + list_cost
                )
            if row["level2_id"] is not None:
                level2_key = (row["level2_id"], str(row["level2_name"]))
                if level2_key not in level2_costs:
                    level2_costs[level2_key] = list_cost
                elif list_cost is not None:
                    level2_costs[level2_key] = (
                        list_cost
                        if level2_costs[level2_key] is None
                        else level2_costs[level2_key] + list_cost
                    )

    level1_items = [
        {"name": key[1], "value": _money(level1_costs[key])}
        for key in sorted(
            level1_costs,
            key=lambda key: (level1_costs[key] is None, -(level1_costs[key] or 0), key[1]),
        )
    ]
    level2_items = [
        {"name": key[1], "value": _money(level2_costs[key])}
        for key in sorted(
            level2_costs,
            key=lambda key: (level2_costs[key] is None, -(level2_costs[key] or 0), key[1]),
        )
    ]
    for level, items in ((1, level1_items), (2, level2_items)):
        total = sum(item["value"] for item in items)
        for item in items:
            item["share_pct"] = rate_pct(item["value"], total)
            item["interactive"] = False
        share = {
            "items": items,
            "meta": {
                **filters.meta(),
                "group_name": ENGINEERING_GROUP_NAME,
                "level": level,
                "total_list_cost": round(total, 2),
                "allocation_basis": CURRENT_ATTRIBUTION_BASIS,
            },
        }
        if level == 1:
            level1 = share
        else:
            level2 = share

    return {"level1": level1, "level2": level2}


def list_cost_sources(engine: Engine) -> dict[str, Any]:
    with engine.begin() as connection:
        category = (
            "category" if _table_has_column(connection, "cost_sources", "category") else "NULL"
        )
        rows = connection.execute(
            text(
                f"""
                SELECT vendor, account_id, display_name, {category} AS category
                FROM cost_sources
                WHERE is_active = :is_active
                ORDER BY vendor, account_id
                """
            ),
            {"is_active": 1},
        ).mappings()
        items = [
            {
                "value": _cost_source_value(str(row["vendor"]), str(row["account_id"])),
                "label": _cost_source_label(str(row["vendor"]), str(row["account_id"])),
                "vendor": str(row["vendor"]),
                "account_id": str(row["account_id"]),
                "display_name": str(row["display_name"] or ""),
                "category": str(row["category"] or "") or None,
            }
            for row in rows
        ]
    return {"items": items}


def get_cost_filter_values(engine: Engine, filters: CommonFilters) -> dict[str, Any]:
    scope_filters = CommonFilters(
        start_date=filters.start_date,
        end_date=filters.end_date,
        branch=filters.branch,
        granularity=filters.granularity,
        cost_vendor=filters.cost_vendor,
        cost_account_id=filters.cost_account_id,
        cost_sources=filters.cost_sources,
    )
    with engine.begin() as connection:
        where_clause, params = _build_cost_where(scope_filters, table_alias="c")
        dimensions = {
            "owner": _cost_share_dimension(connection, "owner"),
            "team": _cost_share_dimension(connection, "team"),
            "project": _cost_share_dimension(connection, "project"),
        }
        values: dict[str, list[dict[str, str]]] = {}
        for key, dimension in dimensions.items():
            rows = connection.execute(
                text(
                    f"""
                    SELECT DISTINCT {dimension["expr"]} AS value
                    FROM {dimension["from_clause"]}
                    WHERE {where_clause}
                    ORDER BY value
                    """
                ),
                {**params, **dimension["params"]},
            ).mappings()
            values[key] = [
                {"value": str(row["value"] or dimension["empty_label"]), "label": str(row["value"] or dimension["empty_label"])}
                for row in rows
            ]
    return {"items": values}


def _weekly_cost_qa_source_clause(connection: Connection, *, table_alias: str = "s") -> str | None:
    prefix = f"{table_alias}." if table_alias else ""
    if _table_has_column(connection, "cost_sources", "category"):
        return f"{prefix}category = 'QA'"
    if _table_has_column(connection, "cost_sources", "purpose"):
        return f"NULLIF(TRIM({prefix}purpose), '') IS NOT NULL"
    return None


def _weekly_cost_purpose_expr(connection: Connection, *, table_alias: str = "s") -> str:
    prefix = f"{table_alias}." if table_alias else ""
    return f"TRIM({prefix}purpose)" if _table_has_column(connection, "cost_sources", "purpose") else "''"


def _weekly_cost_week_start(day: date) -> date:
    """Sunday-based UTC billing week; other dashboard weekly buckets stay unchanged."""
    return day - timedelta(days=(day.weekday() + 1) % 7)


def get_weekly_cost_report(engine: Engine, *, include_trend: bool = True) -> dict[str, Any]:
    today = _today()
    last_week_start = _weekly_cost_week_start(today) - timedelta(days=7)
    last_week_end = last_week_start + timedelta(days=6)
    previous_week_end = last_week_start - timedelta(days=1)
    previous_week_start = previous_week_end - timedelta(days=6)
    previous_month_end = today.replace(day=1) - timedelta(days=1)
    previous_month_start = previous_month_end.replace(day=1)
    current_month_start = today.replace(day=1)
    data_start = min(previous_week_start, previous_month_start, current_month_start)
    data_end = today
    history_start = last_week_start - timedelta(days=49)
    history_weeks = [
        {
            "start_date": (history_start + timedelta(days=7 * index)).isoformat(),
            "end_date": (history_start + timedelta(days=7 * index + 6)).isoformat(),
        }
        for index in range(8)
    ]
    report: dict[str, Any] = {
        "meta": {
            "calendar_timezone": "UTC",
            "cost_metric": "list_cost",
            "purpose_schema_available": False,
        },
        "last_week": {
            "start_date": last_week_start.isoformat(),
            "end_date": last_week_end.isoformat(),
        },
        "previous_week": {
            "start_date": previous_week_start.isoformat(),
            "end_date": previous_week_end.isoformat(),
        },
        "previous_month": {
            "start_date": previous_month_start.isoformat(),
            "end_date": previous_month_end.isoformat(),
        },
        "current_month": {
            "start_date": current_month_start.isoformat(),
            "end_date": today.isoformat(),
        },
        "summary": {
            "last_week_cost": 0.0,
            "previous_week_cost": 0.0,
            "week_wow_pct": None,
            "previous_month_cost": 0.0,
            "current_month_cost": 0.0,
        },
        "items": [],
    }
    list_cost_history: dict[str, Any] | None = None
    if include_trend:
        report["list_cost_history"] = _weekly_cost_empty_list_cost_history(
            history_start,
            last_week_end,
            history_weeks,
        )

    with engine.begin() as connection:
        qa_source_clause = _weekly_cost_qa_source_clause(connection)
        if qa_source_clause is None:
            return report
        report["meta"]["purpose_schema_available"] = True
        source_items = _weekly_cost_active_source_items(
            connection, qa_source_clause=qa_source_clause,
        )
        windows = {
            "last_week_cost": (last_week_start, last_week_end),
            "previous_week_cost": (previous_week_start, previous_week_end),
            "previous_month_cost": (previous_month_start, previous_month_end),
            "current_month_cost": (current_month_start, today),
        }
        rows = [
            {**item, **{field: Decimal(0) for field in windows}}
            for item in source_items
        ]
        rows_by_source = {(row["vendor"], row["account_id"]): row for row in rows}
        daily_rows = _weekly_cost_list_cost_rows(
            connection, list(rows_by_source), data_start, data_end,
        )
        for daily_row in daily_rows:
            row = rows_by_source[(daily_row["vendor"], daily_row["account_id"])]
            usage_date = _parse_date(daily_row["usage_date"])
            amount = Decimal(str(daily_row["list_cost"] or 0))
            for field, (start_date, end_date) in windows.items():
                if start_date <= usage_date <= end_date:
                    row[field] += amount
        items = [
            {
                "cost_source": _cost_source_value(str(row["vendor"]), str(row["account_id"])),
                "vendor": str(row["vendor"]),
                "account_id": str(row["account_id"]),
                "display_name": str(row["display_name"] or ""),
                "purpose": str(row["purpose"] or ""),
                "last_week_cost": _money(row["last_week_cost"]),
                "previous_week_cost": _money(row["previous_week_cost"]),
                "previous_month_cost": _money(row["previous_month_cost"]),
                "current_month_cost": _money(row["current_month_cost"]),
            }
            for row in rows
        ]
        if include_trend:
            list_cost_history = _weekly_cost_list_cost_history(
                connection,
                items,
                last_week_start,
                last_week_end,
                qa_source_clause=qa_source_clause,
            )
        weekly_dimension_rows, roster_group_rows, budget_rows = _weekly_cost_allocation_inputs(
            connection,
            last_week_start,
            last_week_end,
            qa_source_clause=qa_source_clause,
        )

    total_last_week_cost = _money(sum(item["last_week_cost"] for item in items))
    total_previous_week_cost = _money(sum(item["previous_week_cost"] for item in items))
    total_previous_month_cost = _money(sum(item["previous_month_cost"] for item in items))
    for item in items:
        item["week_wow_pct"] = _nullable_rate_pct(
            item["last_week_cost"] - item["previous_week_cost"],
            item["previous_week_cost"],
        )
        item["last_week_share_pct"] = _nullable_rate_pct(
            item["last_week_cost"], total_last_week_cost
        )

    report["summary"] = {
        "last_week_cost": total_last_week_cost,
        "previous_week_cost": total_previous_week_cost,
        "week_wow_pct": _nullable_rate_pct(
            total_last_week_cost - total_previous_week_cost,
            total_previous_week_cost,
        ),
        "previous_month_cost": total_previous_month_cost,
        "current_month_cost": _money(
            sum((Decimal(str(row["current_month_cost"] or 0)) for row in rows), Decimal(0))
        ),
    }
    report["items"] = items
    if list_cost_history is not None:
        report["list_cost_history"] = list_cost_history
    allocation = _weekly_cost_allocation_response(
        weekly_dimension_rows,
        roster_group_rows,
        budget_rows,
        last_week_start,
        last_week_end,
        total_last_week_cost,
        {(item["vendor"], item["account_id"]) for item in items},
    )
    report["team_share"] = allocation["team_share"]
    report["budget_pace"] = allocation["budget_pace"]
    return report


def get_ci_weekly_cost_report(
    engine: Engine, *, section: CIWeeklyCostSection = "all"
) -> dict[str, Any]:
    """Query only the requested panels; keep the full report as the default."""
    today = _today()
    last_week_start = _weekly_cost_week_start(today) - timedelta(days=7)
    last_week_end = last_week_start + timedelta(days=6)
    previous_week_end = last_week_start - timedelta(days=1)
    previous_week_start = previous_week_end - timedelta(days=6)
    eight_week_start = last_week_start - timedelta(days=49)
    previous_month_end = today.replace(day=1) - timedelta(days=1)
    previous_month_start = previous_month_end.replace(day=1)
    report: dict[str, Any] = {
        "meta": {
            "calendar_timezone": "UTC",
            "cost_metric": "budget_basis_spend",
        },
        "last_complete_week": _ci_weekly_cost_period(last_week_start, last_week_end),
        "previous_complete_week": _ci_weekly_cost_period(previous_week_start, previous_week_end),
        "last_complete_month": _ci_weekly_cost_period(previous_month_start, previous_month_end),
    }

    with engine.begin() as connection:
        if section in ("all", "overview"):
            budget_rows = _ci_weekly_cost_budget_rows(connection)
            active_plans = _ci_weekly_cost_active_plans(budget_rows, today)
            source_bases = _ci_weekly_cost_source_bases(budget_rows)
            data_start = min(
                [
                    eight_week_start,
                    previous_month_start,
                    *(plan["period_start_date"] for plan in active_plans),
                ]
            )
            cost_values = _ci_weekly_cost_values(connection, data_start, today)
            report["accounts"] = [
                _ci_weekly_cost_account(
                    source,
                    budget_rows.get(source, ()),
                    source_bases.get(source),
                    cost_values,
                    last_week_start,
                    last_week_end,
                    previous_week_start,
                    previous_week_end,
                    previous_month_start,
                    previous_month_end,
                )
                for source in CI_WEEKLY_COST_SOURCES
            ]
            report["budget_period_cost"] = _ci_weekly_cost_budget_period_cost(
                active_plans, cost_values, today
            )
            # Both top panels reuse the same daily totals rather than scanning twice.
            report["weekly_cost_history"] = _ci_weekly_cost_weekly_history(
                cost_values, budget_rows, eight_week_start, last_week_end
            )
        if section in ("all", "share"):
            report["last_week_cost_share"] = _ci_weekly_cost_last_week_cost_share(
                connection, last_week_start, last_week_end
            )
        if section in ("all", "categories"):
            report["last_week_category_share"] = get_ci_weekly_cost_category_share(
                connection,
                last_week_start,
                last_week_end,
                list_cost_expr=_billing_report_list_cost_expr("c"),
                net_cost_expr=_usd_cost_expr("c", "c.net_cost"),
            )
    return report


def _ci_weekly_cost_period(start_date: date, end_date: date) -> dict[str, str]:
    return {"start_date": start_date.isoformat(), "end_date": end_date.isoformat()}


def _ci_weekly_cost_last_week_cost_share(
    connection: Connection,
    start_date: date,
    end_date: date,
) -> dict[str, Any]:
    list_cost_expr = _billing_report_list_cost_expr("c")
    # Only team/repo totals are consumed; owner/project subdivisions are redundant.
    rows = connection.execute(
        text(
            f"""
            SELECT c.vendor, c.account_id, c.usage_date, c.group_id, c.repo,
                   NULL AS owner, NULL AS project,
                   SUM(COALESCE({list_cost_expr}, 0)) AS list_cost
            FROM cost_attribution_daily c
            WHERE (
                (c.vendor = 'gcp' AND c.account_id = 'pingcap-testing-account')
                OR (c.vendor = 'tencent' AND c.account_id = '100050658403')
            )
              AND c.usage_date BETWEEN :start_date AND :end_date
            GROUP BY c.vendor, c.account_id, c.usage_date, c.group_id, c.repo
            """
        ),
        {"start_date": start_date, "end_date": end_date},
    ).mappings()
    roster_groups = connection.execute(
        text(
            """
            SELECT id, parent_id, name, path
            FROM roster_groups
            WHERE is_active = :is_active
            ORDER BY id
            """
        ),
        {"is_active": 1},
    ).mappings()
    dimensions = _weekly_cost_team_dimensions(tuple(rows), tuple(roster_groups))
    team_items, total = _weekly_cost_share_items(dimensions["cross_account_teams"])
    repo_items, _ = _weekly_cost_share_items(dimensions["repos"])
    return {
        "metric": "list_cost",
        "total_list_cost": _money(total),
        "teams": {"items": team_items},
        "repos": {"items": repo_items},
    }


def _ci_weekly_cost_budget_rows(
    connection: Connection,
) -> dict[tuple[str, str], tuple[dict[str, Any], ...]]:
    rows = connection.execute(
        text(
            """
            SELECT vendor, accounts, period_start_date, period_end_date, budget_name, budget_amount,
                   label_filters, cost_basis
            FROM cost_budgets
            WHERE LOWER(TRIM(platform)) = 'cicd'
              AND (projects IS NULL OR TRIM(projects) IN ('', '[]'))
            ORDER BY vendor, period_start_date, period_end_date, budget_name
            """
        )
    ).mappings()
    plans: dict[tuple[str, str], list[dict[str, Any]]] = {
        source: [] for source in CI_WEEKLY_COST_SOURCES
    }
    for row in rows:
        period_start = _parse_date(row["period_start_date"])
        period_end = _parse_date(row["period_end_date"])
        if period_start is None or period_end is None or period_start > period_end:
            continue
        if _weekly_cost_label_filters(row["label_filters"]):
            continue
        vendor = str(row["vendor"] or "")
        for account_id in _weekly_cost_string_list(row["accounts"]):
            source = (vendor, account_id)
            if source in plans:
                plans[source].append(
                    {
                        "source": source,
                        "period_start_date": period_start,
                        "period_end_date": period_end,
                        "budget_name": str(row["budget_name"] or ""),
                        "budget_amount": Decimal(str(row["budget_amount"] or 0)),
                        "cost_basis": str(row["cost_basis"] or ""),
                    }
                )
    _ci_weekly_cost_validate_plan_windows(plans)
    return {source: tuple(rows) for source, rows in plans.items()}


def _ci_weekly_cost_validate_plan_windows(
    plans_by_source: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
) -> None:
    for source, plans in plans_by_source.items():
        previous_plan: Mapping[str, Any] | None = None
        for plan in sorted(
            plans,
            key=lambda item: (
                item["period_start_date"],
                item["period_end_date"],
                str(item["budget_name"]),
            ),
        ):
            if (
                previous_plan is not None
                and plan["period_start_date"] <= previous_plan["period_end_date"]
            ):
                raise ValueError(
                    f"overlapping CI budget plans for {_cost_source_value(*source)}: "
                    f"{previous_plan['budget_name']!r} and {plan['budget_name']!r}"
                )
            previous_plan = plan


def _ci_weekly_cost_active_plans(
    budget_rows: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
    today: date,
) -> list[Mapping[str, Any]]:
    return [
        plan
        for plans in budget_rows.values()
        for plan in plans
        if plan["period_start_date"] <= today <= plan["period_end_date"]
    ]


def _ci_weekly_cost_plan_overlaps(
    plan: Mapping[str, Any],
    start_date: date,
    end_date: date,
) -> bool:
    return plan["period_start_date"] <= end_date and start_date <= plan["period_end_date"]


def _ci_weekly_cost_source_bases(
    plans_by_source: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
) -> dict[tuple[str, str], str]:
    # Fixed CI sources have one basis; report bases per period if that contract changes.
    return {
        source: str(plans[0]["cost_basis"])
        for source, plans in plans_by_source.items()
        if plans
    }


def _ci_weekly_cost_values(
    connection: Connection,
    start_date: date,
    end_date: date,
) -> dict[tuple[tuple[str, str], date], dict[str, Decimal]]:
    # Pin the native DECIMAL(16,9) / 6.5 scale (9 + 4) before aggregation:
    # TiKV partial SUM can otherwise retain extra division digits.
    list_cost_expr = (
        f"CASE WHEN c.currency = 'CNY' THEN ROUND(c.list_cost / {CNY_PER_USD}, 13) "
        "ELSE c.list_cost END"
    )
    net_cost_expr = (
        f"CASE WHEN c.currency = 'CNY' THEN ROUND(c.net_cost / {CNY_PER_USD}, 13) "
        "ELSE c.net_cost END"
    )
    # Keep lineage probes out of the main aggregate so it can run in TiFlash.
    base_list_cost_expr = (
        "CASE WHEN c.vendor = 'gcp' "
        "AND c.sku_name LIKE 'Compute Flexible Committed Use Discounts%' "
        f"THEN 0 ELSE {list_cost_expr} END"
    )
    # Keep the supplemental CASE and pub-scoped INL_JOIN paired: without
    # the hint, the date-pushdown shape chose a full source scan on TiDB.
    rows = connection.execute(
        text(
            f"""
            SELECT vendor, account_id, usage_date,
                   SUM(list_cost) AS list_cost, SUM(net_cost) AS net_cost
            FROM (
                SELECT c.vendor, c.account_id, c.usage_date,
                       SUM(COALESCE({base_list_cost_expr}, 0)) AS list_cost,
                       SUM(COALESCE({net_cost_expr}, 0)) AS net_cost
                FROM cost_attribution_daily c
                WHERE (
                    (c.vendor = 'gcp' AND c.account_id = 'pingcap-testing-account')
                    OR (c.vendor = 'tencent' AND c.account_id = '100050658403')
                )
                  AND c.usage_date BETWEEN :start_date AND :end_date
                GROUP BY c.vendor, c.account_id, c.usage_date

                UNION ALL

                SELECT /*+ INL_JOIN(pub_source@pub) */ c.vendor, c.account_id, c.usage_date,
                       SUM(COALESCE({list_cost_expr}, 0)) AS list_cost,
                       0 AS net_cost
                FROM cost_attribution_daily c
                WHERE c.vendor = 'gcp' AND c.account_id = 'pingcap-testing-account'
                  AND c.usage_date BETWEEN :start_date AND :end_date
                  AND CASE WHEN (c.sku_name LIKE 'Compute Flexible Committed Use Discounts%') THEN 1 ELSE 0 END = 1
                  AND c.list_cost <> 0
                  AND EXISTS (
                      SELECT /*+ QB_NAME(pub) */ 1 FROM cost_bq_export_summary_daily pub_source
                      WHERE pub_source.vendor = c.vendor
                        AND pub_source.account_id = c.account_id
                        AND pub_source.usage_date = c.usage_date
                        AND pub_source.source_row_hash = c.source_summary_row_hash
                        AND pub_source.source_schema_version = 'pub_ci_qa_usd_v1'
                  )
                GROUP BY c.vendor, c.account_id, c.usage_date
            ) combined
            GROUP BY vendor, account_id, usage_date
            """
        ),
        {"start_date": start_date, "end_date": end_date},
    ).mappings()
    return {
        ((str(row["vendor"]), str(row["account_id"])), usage_date): {
            "list_cost": Decimal(str(row["list_cost"] or 0)),
            "net_cost": Decimal(str(row["net_cost"] or 0)),
        }
        for row in rows
        if (usage_date := _parse_date(row["usage_date"])) is not None
    }


def _ci_weekly_cost_account(
    source: tuple[str, str],
    budget_rows: Sequence[Mapping[str, Any]],
    cost_basis: str | None,
    cost_values: Mapping[tuple[tuple[str, str], date], Mapping[str, Decimal]],
    last_week_start: date,
    last_week_end: date,
    previous_week_start: date,
    previous_week_end: date,
    previous_month_start: date,
    previous_month_end: date,
) -> dict[str, Any]:
    vendor, account_id = source
    last_week = _ci_weekly_cost_usage(
        source, budget_rows, cost_basis, cost_values, last_week_start, last_week_end
    )
    previous_week = _ci_weekly_cost_usage(
        source, budget_rows, cost_basis, cost_values, previous_week_start, previous_week_end
    )
    return {
        "cost_source": _cost_source_value(vendor, account_id),
        "vendor": vendor,
        "account_id": account_id,
        "cost_basis": cost_basis,
        "last_complete_week": last_week,
        "week_wow_pct": _nullable_rate_pct(
            last_week["actual_cost"] - previous_week["actual_cost"],
            previous_week["actual_cost"],
        ),
        "last_complete_month": _ci_weekly_cost_usage(
            source, budget_rows, cost_basis, cost_values, previous_month_start, previous_month_end
        ),
    }


def _ci_weekly_cost_usage(
    source: tuple[str, str],
    budget_rows: Sequence[Mapping[str, Any]],
    cost_basis: str | None,
    cost_values: Mapping[tuple[tuple[str, str], date], Mapping[str, Decimal]],
    start_date: date,
    end_date: date,
) -> dict[str, float | None]:
    period_plans = [
        plan for plan in budget_rows if _ci_weekly_cost_plan_overlaps(plan, start_date, end_date)
    ]
    budget = sum(
        (_weekly_cost_budget_amount_for_window(plan, start_date, end_date) for plan in period_plans),
        Decimal(0),
    )
    actual = (
        sum(
            (
                _ci_weekly_cost_actual(
                    cost_values,
                    source,
                    str(plan["cost_basis"]),
                    max(start_date, plan["period_start_date"]),
                    min(end_date, plan["period_end_date"]),
                )
                for plan in period_plans
            ),
            Decimal(0),
        )
        if period_plans
        else _ci_weekly_cost_actual(cost_values, source, cost_basis, start_date, end_date)
    )
    actual_money = _money(actual)
    budget_money = _money(budget) if period_plans else None
    return {
        "actual_cost": actual_money,
        "period_budget": budget_money,
        "utilization_pct": _nullable_rate_pct(actual_money, budget_money)
        if budget_money is not None
        else None,
    }


def _ci_weekly_cost_actual(
    cost_values: Mapping[tuple[tuple[str, str], date], Mapping[str, Decimal]],
    source: tuple[str, str],
    cost_basis: str | None,
    start_date: date,
    end_date: date,
) -> Decimal:
    return sum(
        (
            amounts.get(cost_basis, Decimal(0))
            for (fact_source, usage_date), amounts in cost_values.items()
            if fact_source == source and start_date <= usage_date <= end_date
        ),
        Decimal(0),
    )


def _ci_weekly_cost_weekly_history(
    cost_values: Mapping[tuple[tuple[str, str], date], Mapping[str, Decimal]],
    budget_rows: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
    start_date: date,
    end_date: date,
) -> dict[str, Any]:
    week_starts = [start_date + timedelta(days=7 * index) for index in range(8)]
    return {
        "period": _ci_weekly_cost_period(start_date, end_date),
        "budget_points": _ci_weekly_cost_budget_points(budget_rows, week_starts),
        "series": [
            {
                "cost_source": _cost_source_value(*source),
                "cost_metric": cost_metric,
                "points": [
                    {
                        "week_start": week_start.isoformat(),
                        "cost": _money(
                            _ci_weekly_cost_actual(
                                cost_values,
                                source,
                                cost_metric,
                                week_start,
                                week_start + timedelta(days=6),
                            )
                        ),
                    }
                    for week_start in week_starts
                ],
            }
            for cost_metric in ("list_cost", "net_cost")
            for source in CI_WEEKLY_COST_SOURCES
        ],
    }


def _ci_weekly_cost_budget_points(
    budget_rows: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
    week_starts: Sequence[date],
) -> list[dict[str, Any]]:
    return [
        {
            "week_start": week_start.isoformat(),
            "period_budget": _ci_weekly_cost_total_weekly_budget(
                budget_rows,
                week_start,
                week_start + timedelta(days=6),
            ),
        }
        for week_start in week_starts
    ]


def _ci_weekly_cost_total_weekly_budget(
    budget_rows: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
    start_date: date,
    end_date: date,
) -> float | None:
    total = Decimal(0)
    for source in CI_WEEKLY_COST_SOURCES:
        period_plans = [
            plan
            for plan in budget_rows.get(source, ())
            if _ci_weekly_cost_plan_overlaps(plan, start_date, end_date)
        ]
        if not period_plans:
            return None
        for plan in period_plans:
            overlap_start = max(start_date, plan["period_start_date"])
            overlap_end = min(end_date, plan["period_end_date"])
            overlap_days = (overlap_end - overlap_start).days + 1
            plan_days = (plan["period_end_date"] - plan["period_start_date"]).days + 1
            # Round only after combining the prorated account budgets.
            total += Decimal(str(plan["budget_amount"])) * overlap_days / plan_days
    return _money(total)


def _ci_weekly_cost_budget_period_cost(
    active_plans: Sequence[Mapping[str, Any]],
    cost_values: Mapping[tuple[tuple[str, str], date], Mapping[str, Decimal]],
    today: date,
) -> dict[str, Any]:
    return {
        "metric": "budget_basis_spend",
        "accounts": [
            _ci_weekly_cost_account_period_cost(source, plans, cost_values, today)
            for source in CI_WEEKLY_COST_SOURCES
            if (plans := [plan for plan in active_plans if plan["source"] == source])
        ],
    }


def _ci_weekly_cost_account_period_cost(
    source: tuple[str, str],
    plans: Sequence[Mapping[str, Any]],
    cost_values: Mapping[tuple[tuple[str, str], date], Mapping[str, Decimal]],
    today: date,
) -> dict[str, Any]:
    start_date = min(plan["period_start_date"] for plan in plans)
    weekly_costs: dict[date, Decimal] = {}
    for plan in plans:
        for (fact_source, usage_date), amounts in cost_values.items():
            if fact_source != source or not plan["period_start_date"] <= usage_date <= plan["period_end_date"]:
                continue
            week_start = _weekly_cost_week_start(usage_date)
            weekly_costs[week_start] = weekly_costs.get(week_start, Decimal(0)) + amounts[
                str(plan["cost_basis"])
            ]

    week_start = _weekly_cost_week_start(start_date)
    current_week_start = _weekly_cost_week_start(today)
    cumulative_cost = Decimal(0)
    points = []
    while week_start <= current_week_start:
        budget_basis_cost = weekly_costs.get(week_start, Decimal(0))
        cumulative_cost += budget_basis_cost
        points.append(
            {
                "week_start": week_start.isoformat(),
                "budget_basis_cost": _money(budget_basis_cost),
                "cumulative_budget_basis_cost": _money(cumulative_cost),
            }
        )
        week_start += timedelta(days=7)

    return {
        "cost_source": _cost_source_value(*source),
        "cost_basis": str(plans[0]["cost_basis"]),
        "period": _ci_weekly_cost_period(start_date, today),
        "total_budget": _money(sum((plan["budget_amount"] for plan in plans), Decimal(0))),
        "points": points,
    }


def get_weekly_cost_trend(engine: Engine) -> dict[str, Any]:
    today = _today()
    last_week_start = _weekly_cost_week_start(today) - timedelta(days=7)
    last_week_end = last_week_start + timedelta(days=6)
    history_start = last_week_start - timedelta(days=49)
    history_weeks = [
        {
            "start_date": (history_start + timedelta(days=7 * index)).isoformat(),
            "end_date": (history_start + timedelta(days=7 * index + 6)).isoformat(),
        }
        for index in range(8)
    ]
    report: dict[str, Any] = {
        "meta": {"purpose_schema_available": False},
        "list_cost_history": _weekly_cost_empty_list_cost_history(
            history_start,
            last_week_end,
            history_weeks,
        ),
    }
    with engine.begin() as connection:
        qa_source_clause = _weekly_cost_qa_source_clause(connection)
        if qa_source_clause is None:
            return report
        report["meta"]["purpose_schema_available"] = True
        items = _weekly_cost_active_source_items(connection, qa_source_clause=qa_source_clause)
        sources = {(str(item["vendor"]), str(item["account_id"])) for item in items}
        plans = _weekly_cost_product_budget_plans(
            _weekly_cost_budget_rows(connection, today, today), sources, today,
        )
        rows = _weekly_cost_trend_rows(
            connection, sources, plans, history_start, last_week_end, today,
        )
        report["list_cost_history"] = _weekly_cost_list_cost_history(
            connection,
            items,
            last_week_start,
            last_week_end,
            qa_source_clause=qa_source_clause,
            history_rows=rows,
        )
        budget_period_cost = _weekly_cost_budget_period_cost(connection, today, plans, rows)
        if budget_period_cost["points"]:
            report["budget_period_cost"] = budget_period_cost
    return report


def _weekly_cost_active_source_items(
    connection: Connection,
    *,
    qa_source_clause: str,
) -> list[dict[str, Any]]:
    purpose_expr = _weekly_cost_purpose_expr(connection)
    rows = connection.execute(
        text(
            f"""
            SELECT vendor, account_id, display_name, {purpose_expr} AS purpose
            FROM cost_sources s
            WHERE is_active = :is_active
              AND {qa_source_clause}
            ORDER BY
              CASE vendor
                WHEN 'aws' THEN 0
                WHEN 'gcp' THEN 1
                ELSE 2
              END,
              account_id
            """
        ),
        {"is_active": 1},
    ).mappings()
    return [
        {
            "cost_source": _cost_source_value(str(row["vendor"]), str(row["account_id"])),
            "vendor": str(row["vendor"]),
            "account_id": str(row["account_id"]),
            "display_name": str(row["display_name"] or ""),
            "purpose": str(row["purpose"] or ""),
        }
        for row in rows
    ]


def _weekly_cost_empty_list_cost_history(
    history_start: date,
    last_week_end: date,
    history_weeks: Sequence[Mapping[str, str]],
) -> dict[str, Any]:
    return {
        "metric": "list_cost",
        "start_date": history_start.isoformat(),
        "end_date": last_week_end.isoformat(),
        "weeks": list(history_weeks),
        "series": [],
    }


def _weekly_cost_list_cost_history(
    connection: Connection,
    items: Sequence[Mapping[str, Any]],
    last_week_start: date,
    last_week_end: date,
    *,
    qa_source_clause: str,
    history_rows: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    history_start = last_week_start - timedelta(days=49)
    history_weeks = [
        {
            "start_date": (history_start + timedelta(days=7 * index)).isoformat(),
            "end_date": (history_start + timedelta(days=7 * index + 6)).isoformat(),
        }
        for index in range(8)
    ]
    if history_rows is None:
        history_rows = _weekly_cost_list_cost_rows(
            connection,
            [(str(item["vendor"]), str(item["account_id"])) for item in items],
            history_start,
            last_week_end,
        )
    history_values = {
        item["cost_source"]: {week["start_date"]: Decimal(0) for week in history_weeks}
        for item in items
    }
    for row in history_rows:
        usage_date = _parse_date(row["usage_date"])
        if usage_date is None or not history_start <= usage_date <= last_week_end:
            continue
        week_start = _weekly_cost_week_start(usage_date)
        source = _cost_source_value(str(row["vendor"]), str(row["account_id"]))
        if source in history_values:
            history_values[source][week_start.isoformat()] += Decimal(str(row["list_cost"] or 0))
    series = []
    for item in items:
        values = history_values[item["cost_source"]]
        total_list_cost = sum(values.values())
        series.append(
            {
                "cost_source": item["cost_source"],
                "vendor": item["vendor"],
                "account_id": item["account_id"],
                "display_name": item["display_name"],
                "purpose": item["purpose"],
                "total_list_cost": _money(total_list_cost),
                "points": [
                    {"week_start": week["start_date"], "list_cost": _money(values[week["start_date"]])}
                    for week in history_weeks
                ],
            }
        )
    series.sort(
        key=lambda item: (
            -sum(history_values[item["cost_source"]].values()),
            item["vendor"],
            item["account_id"],
        )
    )
    return {
        **_weekly_cost_empty_list_cost_history(history_start, last_week_end, history_weeks),
        "series": series,
    }


def _weekly_cost_empty_budget_period_cost() -> dict[str, Any]:
    return {
        "metric": "list_cost",
        "period": None,
        "total_budget": 0.0,
        "points": [],
    }


def _weekly_cost_project_classes(connection: Connection, projects: set[str]) -> dict[str, int]:
    names = sorted(projects)
    if not names or connection.dialect.name == "sqlite":
        # SQLite's native project grouping is BINARY, not TiDB's unicode_ci.
        return {name: index for index, name in enumerate(names)}
    values = " UNION ALL ".join(
        f"SELECT {index} AS ord, CAST(:project_{index} AS CHAR CHARACTER SET utf8mb4) AS project"
        for index in range(len(names))
    )
    rows = connection.execute(
        text(
            "SELECT ord, DENSE_RANK() OVER (ORDER BY project COLLATE utf8mb4_unicode_ci) AS class_id "
            f"FROM ({values}) project_names"
        ),
        {f"project_{index}": name for index, name in enumerate(names)},
    ).mappings()
    ranks = {int(row["ord"]): int(row["class_id"]) for row in rows}
    return {name: ranks[index] for index, name in enumerate(names)}


def _weekly_cost_budget_period_cost(
    connection: Connection,
    today: date,
    plans: Sequence[tuple[WeeklyCostBudgetScope, Decimal]],
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    if not plans:
        return _weekly_cost_empty_budget_period_cost()

    start_date = min(scope[2] for scope, _budget in plans)
    sources = {source for scope, _budget in plans for source in scope[0]}
    selected = [
        (row, usage_date) for row in rows
        if (str(row["vendor"]), str(row["account_id"])) in sources
        and (usage_date := _parse_date(row["usage_date"])) is not None
        and start_date <= usage_date <= today
    ]
    classes = _weekly_cost_project_classes(connection, {
        *(_weekly_cost_project_name(row["project"]) for row, _day in selected),
        *(project for scope, _budget in plans for project in (scope[1] or ())),
    })
    scopes = [
        (sources, None if projects is None else {classes[project] for project in projects}, start, end)
        for (sources, projects, start, end), _budget in plans
    ]
    weekly_costs: dict[date, Decimal] = {}
    for row, usage_date in selected:
        project_class = classes[_weekly_cost_project_name(row["project"])]
        if any(
            (str(row["vendor"]), str(row["account_id"])) in sources
            and (projects is None or project_class in projects)
            and start <= usage_date <= end
            for sources, projects, start, end in scopes
        ):
            week_start = _weekly_cost_week_start(usage_date)
            weekly_costs[week_start] = (
                weekly_costs.get(week_start, Decimal(0)) + Decimal(str(row["list_cost"] or 0))
            )

    week_start = _weekly_cost_week_start(start_date)
    current_week_start = _weekly_cost_week_start(today)
    cumulative_cost = Decimal(0)
    points = []
    while week_start <= current_week_start:
        list_cost = weekly_costs.get(week_start, Decimal(0))
        cumulative_cost += list_cost
        points.append(
            {
                "week_start": week_start.isoformat(),
                "list_cost": _money(list_cost),
                "cumulative_list_cost": _money(cumulative_cost),
            }
        )
        week_start += timedelta(days=7)

    return {
        "metric": "list_cost",
        "period": {"start_date": start_date.isoformat(), "end_date": today.isoformat()},
        "total_budget": _money(sum((budget for _scope, budget in plans), Decimal(0))),
        "points": points,
    }


def get_weekly_cost_allocation(engine: Engine, period: str = "week") -> dict[str, Any]:
    today = _today()
    if period == "week":
        start_date = _weekly_cost_week_start(today) - timedelta(days=7)
        end_date = start_date + timedelta(days=6)
    elif period == "month":
        end_date = today.replace(day=1) - timedelta(days=1)
        start_date = end_date.replace(day=1)
    elif period == "current_month":
        start_date = today.replace(day=1)
        next_month = date(
            start_date.year + (start_date.month == 12),
            start_date.month % 12 + 1,
            1,
        )
        end_date = next_month - timedelta(days=1)
    else:
        raise ValueError(f"unsupported allocation period: {period}")

    report: dict[str, Any] = {
        "period": {"start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
        "meta": {"purpose_schema_available": False},
    }
    with engine.begin() as connection:
        qa_source_clause = _weekly_cost_qa_source_clause(connection)
        if qa_source_clause is None:
            return report
        report["meta"]["purpose_schema_available"] = True
        qa_sources = _weekly_cost_qa_sources(connection, qa_source_clause=qa_source_clause)
        dimension_rows, roster_group_rows, budget_rows = _weekly_cost_allocation_inputs(
            connection,
            start_date,
            end_date,
            qa_source_clause=qa_source_clause,
        )

    total_actual = _money(sum((Decimal(str(row["list_cost"] or 0)) for row in dimension_rows), Decimal(0)))
    report.update(
        _weekly_cost_allocation_response(
            dimension_rows,
            roster_group_rows,
            budget_rows,
            start_date,
            end_date,
            total_actual,
            qa_sources,
            include_daily_cost=period == "month",
        )
    )
    return report


def _weekly_cost_qa_sources(
    connection: Connection,
    *,
    qa_source_clause: str,
) -> set[tuple[str, str]]:
    rows = connection.execute(
        text(
            f"""
            SELECT vendor, account_id
            FROM cost_sources s
            WHERE is_active = :is_active
              AND {qa_source_clause}
            """
        ),
        {"is_active": 1},
    ).mappings()
    return {(str(row["vendor"]), str(row["account_id"])) for row in rows}


def _weekly_cost_allocation_inputs(
    connection: Connection,
    start_date: date,
    end_date: date,
    *,
    qa_source_clause: str,
) -> tuple[tuple[Mapping[str, Any], ...], tuple[Mapping[str, Any], ...], tuple[Mapping[str, Any], ...]]:
    dimension_rows = _weekly_cost_allocation_dimension_rows(
        connection,
        start_date,
        end_date,
        qa_source_clause=qa_source_clause,
    )
    roster_group_rows, budget_rows = _weekly_cost_allocation_metadata(
        connection,
        start_date,
        end_date,
    )
    return dimension_rows, roster_group_rows, budget_rows


def _weekly_cost_allocation_dimension_rows(
    connection: Connection,
    start_date: date,
    end_date: date,
    *,
    qa_source_clause: str,
) -> tuple[Mapping[str, Any], ...]:
    sources = _weekly_cost_qa_sources(connection, qa_source_clause=qa_source_clause)
    return _weekly_cost_list_cost_rows(
        connection, sorted(sources), start_date, end_date, include_dimensions=True,
    )


def _weekly_cost_trend_rows(
    connection: Connection,
    sources: set[tuple[str, str]],
    plans: Sequence[tuple[WeeklyCostBudgetScope, Decimal]],
    history_start: date,
    history_end: date,
    today: date,
) -> tuple[Mapping[str, Any], ...]:
    windows = [(sorted(sources), history_start, history_end)]
    plan_sources = sorted({source for scope, _budget in plans for source in scope[0]})
    if plans:
        windows.append((plan_sources, min(scope[2] for scope, _budget in plans), today))
    return _weekly_cost_list_cost_window_rows(
        connection, windows, dimensions=("project",), project_sources=plan_sources,
    )


def _weekly_cost_list_cost_rows(
    connection: Connection,
    sources: Sequence[tuple[str, str]],
    start_date: date,
    end_date: date,
    *,
    include_dimensions: bool = False,
) -> tuple[Mapping[str, Any], ...]:
    return _weekly_cost_list_cost_window_rows(
        connection, [(sources, start_date, end_date)],
        dimensions=("group_id", "owner", "project", "repo") if include_dimensions else (),
    )


def _weekly_cost_list_cost_window_rows(
    connection: Connection,
    windows: Sequence[tuple[Sequence[tuple[str, str]], date, date]],
    *,
    dimensions: Sequence[str] = (),
    project_sources: Sequence[tuple[str, str]] | None = None,
) -> tuple[Mapping[str, Any], ...]:
    windows = [(sources, start, end) for sources, start, end in windows if sources]
    if not windows:
        return ()
    params: dict[str, Any] = {
        "start_date": min(start for _sources, start, _end in windows),
        "end_date": max(end for _sources, _start, end in windows),
    }

    def source_scope(public: bool) -> str:
        clauses = []
        for index, (sources, start, end) in enumerate(windows):
            prefix = "qa_public" if public else "qa"
            if index:
                prefix += f"_{index}"
            clause, bindings = _cost_source_pair_clause(
                [source for source in sources if not public or source[0] == "gcp"],
                vendor_expr="c.vendor", account_expr="c.account_id", bind_prefix=prefix,
            )
            params.update(bindings)
            clause = clause or "0 = 1"
            if len(windows) > 1:
                params[f"window_start_{index}"] = start
                params[f"window_end_{index}"] = end
                clause = (
                    f"({clause} AND c.usage_date BETWEEN :window_start_{index} AND :window_end_{index})"
                )
            clauses.append(clause)
        return "(" + " OR ".join(clauses) + ")"

    source_clause, public_clause = source_scope(False), source_scope(True)
    column_names = ("vendor", "account_id", "usage_date", *dimensions)
    expressions = {column: f"c.{column}" for column in column_names}
    if project_sources is not None:
        project_clause, bindings = _cost_source_pair_clause(
            project_sources, vendor_expr="c.vendor", account_expr="c.account_id", bind_prefix="qa_project",
        )
        params.update(bindings)
        # History-only accounts need no project subdivisions or budget identity.
        expressions["project"] = f"CASE WHEN {project_clause or '0 = 1'} THEN c.project ELSE NULL END"
    columns = ", ".join(column_names)
    keys = ", ".join(expressions.values())
    selected_keys = ", ".join(
        f"{expression} AS project" if column == "project" and project_sources is not None else expression
        for column, expression in expressions.items()
    )
    # Preserve native DECIMAL(16,9) / 6.5 row precision before partial SUM.
    list_cost_expr = (
        f"CASE WHEN c.currency = 'CNY' THEN ROUND(c.list_cost / {CNY_PER_USD}, 13) "
        "ELSE c.list_cost END"
    )
    base_list_cost_expr = (
        "CASE WHEN c.vendor = 'gcp' "
        "AND c.sku_name LIKE 'Compute Flexible Committed Use Discounts%' "
        f"THEN 0 ELSE {list_cost_expr} END"
    )
    # Pair the supplemental CASE with the scoped hint: CASE alone chose a full source scan.
    return tuple(connection.execute(
        text(f"""
            SELECT {columns}, SUM(list_cost) AS list_cost
            FROM (
                SELECT {selected_keys}, SUM(COALESCE({base_list_cost_expr}, 0)) AS list_cost
                FROM cost_attribution_daily c
                WHERE {source_clause}
                  AND c.usage_date BETWEEN :start_date AND :end_date
                GROUP BY {keys}

                UNION ALL

                SELECT /*+ INL_JOIN(pub_source@pub) */ {selected_keys},
                       SUM(COALESCE({list_cost_expr}, 0)) AS list_cost
                FROM cost_attribution_daily c
                WHERE {public_clause or '0 = 1'}
                  AND c.usage_date BETWEEN :start_date AND :end_date
                  AND CASE WHEN (c.sku_name LIKE 'Compute Flexible Committed Use Discounts%') THEN 1 ELSE 0 END = 1
                  AND c.list_cost <> 0
                  AND EXISTS (
                      SELECT /*+ QB_NAME(pub) */ 1 FROM cost_bq_export_summary_daily pub_source
                      WHERE pub_source.vendor = c.vendor
                        AND pub_source.account_id = c.account_id
                        AND pub_source.usage_date = c.usage_date
                        AND pub_source.source_row_hash = c.source_summary_row_hash
                        AND pub_source.source_schema_version = 'pub_ci_qa_usd_v1'
                  )
                GROUP BY {keys}
            ) combined
            GROUP BY {columns}
        """),
        params,
    ).mappings())


def _weekly_cost_allocation_metadata(
    connection: Connection,
    start_date: date,
    end_date: date,
) -> tuple[tuple[Mapping[str, Any], ...], tuple[Mapping[str, Any], ...]]:
    roster_group_rows = tuple(
        connection.execute(
            text(
                """
                SELECT id, parent_id, name, path
                FROM roster_groups
                WHERE is_active = :is_active
                ORDER BY id
                """
            ),
            {"is_active": 1},
        ).mappings()
    )
    return roster_group_rows, _weekly_cost_budget_rows(connection, start_date, end_date)


def _weekly_cost_allocation_response(
    dimension_rows: Sequence[Mapping[str, Any]],
    roster_group_rows: Sequence[Mapping[str, Any]],
    budget_rows: Sequence[Mapping[str, Any]],
    start_date: date,
    end_date: date,
    total_actual: float,
    qa_sources: set[tuple[str, str]],
    include_daily_cost: bool = False,
) -> dict[str, Any]:
    team_dimensions = _weekly_cost_team_dimensions(dimension_rows, roster_group_rows)
    budget_pace, budget_scopes = _weekly_cost_budget_pace(
        team_dimensions,
        budget_rows,
        start_date,
        end_date,
        total_actual,
        qa_sources,
    )
    budget_pace["team_cost"] = _weekly_cost_team_cost(team_dimensions)
    if include_daily_cost:
        budget_pace["overall"]["daily_list_cost"] = _weekly_cost_cumulative_daily_cost(
            team_dimensions,
            start_date,
            end_date,
            budget_scopes,
        )
    return {
        "team_share": _weekly_cost_team_share(team_dimensions),
        "budget_pace": budget_pace,
    }


def _weekly_cost_team_dimensions(
    dimension_rows: Sequence[Mapping[str, Any]],
    roster_group_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    groups_by_id = {
        group_id: {
            "id": group_id,
            "parent_id": _weekly_cost_group_id(row["parent_id"]),
            "name": str(row["name"] or "(unnamed team)"),
            "path": str(row["path"] or ""),
        }
        for row in roster_group_rows
        if (group_id := _weekly_cost_group_id(row["id"])) is not None
    }
    root = next(
        (
            group
            for group in groups_by_id.values()
            if group["name"] == ENGINEERING_GROUP_NAME
        ),
        None,
    )
    level1_groups = (
        [group for group in groups_by_id.values() if group["parent_id"] == root["id"]]
        if root
        else []
    )
    unallocated_level1 = {
        "key": "team:unattributed",
        "name": WEEKLY_COST_UNATTRIBUTED_TEAM_NAME,
    }
    unallocated_level2 = {
        "key": "team:unattributed",
        "name": WEEKLY_COST_UNATTRIBUTED_TEAM_NAME,
    }

    def level_descriptors(group_id: int | None) -> tuple[dict[str, str], dict[str, str]]:
        group = groups_by_id.get(group_id) if group_id is not None else None
        if not root or not group or not _weekly_cost_path_contains(root["path"], group["path"]):
            return unallocated_level1, unallocated_level2
        level1 = next(
            (
                candidate
                for candidate in level1_groups
                if _weekly_cost_path_contains(candidate["path"], group["path"])
            ),
            None,
        )
        if level1 is None:
            return unallocated_level1, unallocated_level2
        level1_descriptor = {
            "key": f"team:{level1['id']}",
            "name": level1["name"],
        }
        level2 = next(
            (
                candidate
                for candidate in groups_by_id.values()
                if candidate["parent_id"] == level1["id"]
                and candidate["path"]
                and _weekly_cost_path_contains(candidate["path"], group["path"])
            ),
            None,
        )
        if level2 is None:
            return level1_descriptor, {
                "key": f"team:{level1['id']}:unassigned",
                "name": "(not in a level 2 team)",
            }
        return level1_descriptor, {
            "key": f"team:{level2['id']}",
            "name": level2["name"],
        }

    def cross_account_team_descriptor(group_id: int | None) -> dict[str, str]:
        level2 = level_descriptors(group_id)[1]
        if level2["key"] == "team:unattributed" or level2["key"].endswith(":unassigned"):
            return {"key": "team:none", "name": "(no team)"}
        return {
            "key": level2["key"],
            "name": level2["name"],
        }

    level1_values: dict[str, dict[str, Any]] = {}
    level2_values: dict[str, dict[str, Any]] = {}
    project_values: dict[str, dict[str, Any]] = {}
    repo_values: dict[str, dict[str, Any]] = {}
    cross_account_team_values: dict[str, dict[str, Any]] = {}
    owner_values: dict[str, dict[str, Any]] = {}
    source_project_values: dict[tuple[str, str, date, str], Decimal] = {}
    daily_list_cost: dict[date, Decimal] = {}
    for row in dimension_rows:
        amount = Decimal(str(row["list_cost"] or 0))
        group_id = _weekly_cost_group_id(row["group_id"])
        level1, level2 = level_descriptors(group_id)
        cross_account_team = cross_account_team_descriptor(group_id)
        owner_name = _weekly_cost_owner_name(row["owner"])
        project_name = _weekly_cost_project_name(row["project"])
        repo_name = str(row.get("repo") or "").strip() or "(no repo)"
        usage_date = _parse_date(row["usage_date"])
        if usage_date is None:
            continue
        source = (str(row["vendor"]), str(row["account_id"]), usage_date)
        source_project_key = (*source, project_name)
        source_project_values[source_project_key] = (
            source_project_values.get(source_project_key, Decimal(0)) + amount
        )
        daily_list_cost[usage_date] = daily_list_cost.get(usage_date, Decimal(0)) + amount
        _add_weekly_cost_dimension_value(level1_values, level1, amount)
        _add_weekly_cost_dimension_value(level2_values, level2, amount)
        _add_weekly_cost_dimension_value(cross_account_team_values, cross_account_team, amount)
        _add_weekly_cost_dimension_value(
            owner_values,
            {"key": f"owner:{owner_name}", "name": owner_name},
            amount,
        )
        _add_weekly_cost_dimension_value(
            project_values,
            {"key": f"project:{project_name}", "name": project_name},
            amount,
        )
        _add_weekly_cost_dimension_value(
            repo_values,
            {"key": f"repo:{repo_name}", "name": repo_name},
            amount,
        )
    return {
        "root_available": root is not None,
        "level1": level1_values,
        "level2": level2_values,
        "projects": project_values,
        "repos": repo_values,
        "cross_account_teams": cross_account_team_values,
        "owners": owner_values,
        "source_project_values": source_project_values,
        "daily_list_cost": daily_list_cost,
    }


def _weekly_cost_cumulative_daily_cost(
    dimensions: Mapping[str, Any],
    start_date: date,
    end_date: date,
    budget_scopes: Sequence[WeeklyCostBudgetScope] | None,
) -> list[dict[str, Any]]:
    daily_values = dimensions["daily_list_cost"]
    if budget_scopes is not None:
        daily_values = {}
        for (vendor, account_id, usage_date, project), amount in dimensions[
            "source_project_values"
        ].items():
            if _weekly_cost_matches_budget_scopes(
                vendor, account_id, usage_date, project, budget_scopes
            ):
                daily_values[usage_date] = daily_values.get(usage_date, Decimal(0)) + amount
    cumulative = Decimal(0)
    days = (end_date - start_date).days + 1
    items = []
    for offset in range(days):
        usage_date = start_date + timedelta(days=offset)
        list_cost = daily_values.get(usage_date, Decimal(0))
        cumulative += list_cost
        items.append(
            {
                "date": usage_date.isoformat(),
                "list_cost": _money(list_cost),
                "cumulative_list_cost": _money(cumulative),
            }
        )
    return items


def _weekly_cost_path_contains(parent_path: str, child_path: str) -> bool:
    if not parent_path or not child_path:
        return False
    normalized_parent = parent_path.rstrip("/")
    normalized_child = child_path.rstrip("/")
    return normalized_child == normalized_parent or normalized_child.startswith(
        f"{normalized_parent}/"
    )


def _weekly_cost_team_share(dimensions: Mapping[str, Any]) -> dict[str, Any]:
    level1_items, total_list_cost = _weekly_cost_share_items(dimensions["level1"])
    level2_items, _ = _weekly_cost_share_items(dimensions["level2"])
    project_items, _ = _weekly_cost_share_items(dimensions["projects"])
    owner_items, _ = _weekly_cost_share_items(dimensions["owners"])
    return {
        "metric": "list_cost",
        "total_list_cost": _money(total_list_cost),
        "root_group_name": ENGINEERING_GROUP_NAME,
        "root_group_available": bool(dimensions["root_available"]),
        "level1": {"items": level1_items},
        "level2": {"items": level2_items},
        "projects": {"items": project_items},
        "owners": {"items": owner_items},
    }


def _weekly_cost_team_cost(dimensions: Mapping[str, Any]) -> dict[str, Any]:
    items, total_list_cost = _weekly_cost_share_items(dimensions["cross_account_teams"])
    return {
        "metric": "list_cost",
        "total_list_cost": _money(total_list_cost),
        "items": [
            {
                "key": item["key"],
                "name": item["name"],
                "actual_list_cost": item["value"],
                "share_pct": item["share_pct"],
                "interactive": False,
            }
            for item in items
        ],
    }


def _weekly_cost_budget_pace(
    dimensions: Mapping[str, Any],
    budget_rows: Sequence[Mapping[str, Any]],
    start_date: date,
    end_date: date,
    overall_actual: float,
    qa_sources: set[tuple[str, str]],
) -> tuple[
    dict[str, Any],
    Sequence[WeeklyCostBudgetScope] | None,
]:
    overall_budget = Decimal(0)
    has_overall_budget = False
    project_values: dict[str, dict[str, Any]] = {}
    budget_scopes: list[WeeklyCostBudgetScope] = []
    planned_projects: set[str] = set()
    project_budgets: dict[str, Decimal] = {}
    project_names: dict[str, str] = {}

    for row in budget_rows:
        budget_window = _weekly_cost_budget_window(row, start_date, end_date)
        if budget_window is None:
            continue
        period_budget, scope_start, scope_end = budget_window
        sources = _weekly_cost_budget_sources(row, qa_sources)
        if not sources:
            continue
        label_filters = _weekly_cost_label_filters(row["label_filters"])
        has_unsupported_scope = (
            row["group_id"] is not None
            or row["manager_id"] is not None
            or bool(str(row["repo"] or "").strip())
            or set(label_filters) - {"project"}
        )
        if has_unsupported_scope:
            continue
        projects = _weekly_cost_string_list(row["projects"])
        if not projects:
            projects = _weekly_cost_string_list(label_filters.get("project"))
        overall_budget += period_budget
        has_overall_budget = True
        budget_scopes.append((sources, set(projects) or None, scope_start, scope_end))
        if projects:
            planned_projects.update(projects)
        if projects or period_budget > 0:
            plan_key = f"budget-plan:{row['id']}"
            plan_name = str(
                row["budget_name"]
                or " / ".join(projects)
                or (
                    " / ".join(
                        f"{vendor.upper()} / {account_id}"
                        for vendor, account_id in sorted(sources)
                    )
                    + f" (plan {row['id']})"
                )
            )
            project_values[plan_key] = {
                "name": plan_name,
                "value": _weekly_cost_scoped_actual(
                    dimensions,
                    sources,
                    set(projects) or None,
                    scope_start,
                    scope_end,
                ),
                "project_account_usage": _weekly_cost_project_account_usage(
                    dimensions,
                    sources,
                    set(projects) or None,
                    scope_start,
                    scope_end,
                    period_budget,
                ),
            }
            project_names[plan_key] = plan_name
            project_budgets[plan_key] = period_budget

    for key, item in dimensions["projects"].items():
        if item["name"] not in planned_projects:
            project_values[key] = {"name": item["name"], "value": item["value"]}

    overall_actual = (
        _weekly_cost_budget_scoped_actual(dimensions, budget_scopes)
        if budget_rows else Decimal(str(overall_actual))
    )
    return (
        {
            "metric": "list_cost",
            "period": {"start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
            "overall": {
                "actual_list_cost": _money(overall_actual),
                "period_budget": _money(overall_budget) if has_overall_budget else None,
                "utilization_pct": (
                    _nullable_rate_pct(overall_actual, _money(overall_budget))
                    if has_overall_budget
                    else None
                ),
            },
            "projects": _weekly_cost_budget_items(project_values, project_budgets, project_names),
        },
        budget_scopes if budget_rows else None,
    )


def _weekly_cost_budget_rows(
    connection: Connection,
    start_date: date,
    end_date: date,
) -> tuple[Mapping[str, Any], ...]:
    return tuple(
        row for row in _budget_rows_for_window(connection, start_date, end_date)
        if str(row["platform"] or "").strip().lower() == "qa"
    )


def _budget_rows_for_window(
    connection: Connection,
    start_date: date,
    end_date: date,
) -> tuple[Mapping[str, Any], ...]:
    """Read the deployed membership schema; scalar account_id budgets are retired."""
    return tuple(connection.execute(
        text("""
            SELECT id, vendor, accounts, projects, team, platform,
                   period_start_date, period_end_date, budget_name,
                   label_filters, group_id, manager_id, repo, budget_amount
            FROM cost_budgets
            WHERE period_start_date <= :end_date AND period_end_date >= :start_date
        """),
        {"start_date": start_date, "end_date": end_date},
    ).mappings())


def _weekly_cost_budget_sources(
    row: Mapping[str, Any],
    qa_sources: set[tuple[str, str]],
) -> set[tuple[str, str]]:
    vendor = str(row["vendor"] or "")
    accounts = _weekly_cost_string_list(row["accounts"])
    return {(vendor, account_id) for account_id in accounts if (vendor, account_id) in qa_sources}


def _weekly_cost_product_budget_plans(
    budget_rows: Sequence[Mapping[str, Any]],
    qa_sources: set[tuple[str, str]],
    today: date,
) -> list[tuple[WeeklyCostBudgetScope, Decimal]]:
    if not budget_rows:
        return []

    plans = []
    for row in budget_rows:
        period_start = _parse_date(row["period_start_date"])
        period_end = _parse_date(row["period_end_date"])
        if (
            period_start is None
            or period_end is None
            or period_start > period_end
            or not period_start <= today <= period_end
        ):
            continue
        sources = _weekly_cost_budget_sources(row, qa_sources)
        if not sources:
            continue
        label_filters = _weekly_cost_label_filters(row["label_filters"])
        if (
            row["group_id"] is not None
            or row["manager_id"] is not None
            or bool(str(row["repo"] or "").strip())
            or set(label_filters) - {"project"}
        ):
            continue
        projects = _weekly_cost_string_list(row["projects"])
        if not projects:
            projects = _weekly_cost_string_list(label_filters.get("project"))
        if not projects:
            continue
        budget_amount = Decimal(str(row["budget_amount"] or 0))
        if budget_amount <= 0:
            continue
        plans.append(
            (
                (sources, set(projects), period_start, min(period_end, today)),
                budget_amount,
            )
        )
    return plans


def _weekly_cost_matches_budget_scopes(
    vendor: str,
    account_id: str,
    usage_date: date,
    project: str,
    budget_scopes: Sequence[WeeklyCostBudgetScope],
) -> bool:
    return any(
        (vendor, account_id) in sources
        and (projects is None or project in projects)
        and scope_start <= usage_date <= scope_end
        for sources, projects, scope_start, scope_end in budget_scopes
    )


def _weekly_cost_budget_scoped_actual(
    dimensions: Mapping[str, Any],
    budget_scopes: Sequence[WeeklyCostBudgetScope],
) -> Decimal:
    return sum(
        (
            amount
            for (vendor, account_id, usage_date, project), amount in dimensions[
                "source_project_values"
            ].items()
            if _weekly_cost_matches_budget_scopes(
                vendor, account_id, usage_date, project, budget_scopes
            )
        ),
        Decimal(0),
    )


def _weekly_cost_scoped_actual(
    dimensions: Mapping[str, Any],
    sources: set[tuple[str, str]],
    projects: set[str] | None,
    start_date: date,
    end_date: date,
) -> Decimal:
    return sum(
        (
            amount
            for (vendor, account_id, usage_date, project), amount in dimensions[
                "source_project_values"
            ].items()
            if (vendor, account_id) in sources
            and (projects is None or project in projects)
            and start_date <= usage_date <= end_date
        ),
        Decimal(0),
    )



def _weekly_cost_project_account_usage(
    dimensions: Mapping[str, Any],
    sources: set[tuple[str, str]],
    projects: set[str] | None,
    start_date: date,
    end_date: date,
    period_budget: Decimal,
) -> list[dict[str, Any]]:
    values: dict[tuple[str, str, str], Decimal] = {}
    daily_values: dict[tuple[str, str, str], dict[date, Decimal]] = {}
    for (vendor, account_id, usage_date, project), amount in dimensions[
        "source_project_values"
    ].items():
        if (
            (vendor, account_id) not in sources
            or (projects is not None and project not in projects)
            or not start_date <= usage_date <= end_date
        ):
            continue
        key = (project, vendor, account_id)
        values[key] = values.get(key, Decimal(0)) + amount
        daily_values.setdefault(key, {})
        daily_values[key][usage_date] = daily_values[key].get(usage_date, Decimal(0)) + amount

    budget = _money(period_budget)
    items = []
    for (project, vendor, account_id), actual in values.items():
        if not actual:
            continue
        cumulative = Decimal(0)
        daily_list_cost = []
        for offset in range((end_date - start_date).days + 1):
            usage_date = start_date + timedelta(days=offset)
            list_cost = daily_values[(project, vendor, account_id)].get(usage_date, Decimal(0))
            cumulative += list_cost
            daily_list_cost.append(
                {
                    "date": usage_date.isoformat(),
                    "list_cost": _money(list_cost),
                    "cumulative_list_cost": _money(cumulative),
                }
            )
        items.append(
            {
                "key": f"project-account:{project}:{vendor}:{account_id}",
                "project": project,
                "vendor": vendor,
                "account_id": account_id,
                "actual_list_cost": _money(actual),
                "utilization_pct": _nullable_rate_pct(_money(actual), budget),
                "daily_list_cost": daily_list_cost,
            }
        )
    return sorted(
        items,
        key=lambda item: (
            -item["actual_list_cost"],
            item["project"],
            item["vendor"],
            item["account_id"],
        ),
    )


def _weekly_cost_budget_items(
    actual_values: Mapping[str, Mapping[str, Any]],
    budgets: Mapping[str, Decimal],
    budget_names: Mapping[str, str],
) -> list[dict[str, Any]]:
    items = []
    for key in sorted(set(actual_values) | set(budgets)):
        actual = Decimal(str(actual_values.get(key, {}).get("value", 0)))
        budget = budgets.get(key)
        item = {
            "key": key,
            "name": str(actual_values.get(key, {}).get("name") or budget_names[key]),
            "actual_list_cost": _money(actual),
            "period_budget": _money(budget) if budget is not None else None,
            "utilization_pct": _nullable_rate_pct(_money(actual), _money(budget))
            if budget is not None
            else None,
        }
        if usage := actual_values.get(key, {}).get("project_account_usage"):
            item["project_account_usage"] = usage
        items.append(item)
    return sorted(
        items,
        key=lambda item: (
            item["period_budget"] is None,
            -(item["utilization_pct"] if item["utilization_pct"] is not None else -1),
            -item["actual_list_cost"],
            item["name"],
        ),
    )


def _weekly_cost_share_items(
    values: Mapping[str, Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], Decimal]:
    positive_items = [
        {
            "key": key,
            "name": str(item["name"]),
            "value": Decimal(str(item["value"])),
            "interactive": False,
        }
        for key, item in values.items()
        if Decimal(str(item["value"])) > 0
    ]
    positive_items.sort(key=lambda item: (-item["value"], item["name"]))
    total = sum((item["value"] for item in positive_items), Decimal(0))
    visible_items = positive_items
    if len(positive_items) > WEEKLY_COST_TEAM_SHARE_LIMIT:
        visible_items = positive_items[: WEEKLY_COST_TEAM_SHARE_LIMIT - 1]
        visible_items.append(
            {
                "key": "others",
                "name": "Others",
                "value": total - sum((item["value"] for item in visible_items), Decimal(0)),
                "interactive": False,
            }
        )
    items = []
    for item in visible_items:
        value = _money(item["value"])
        share_pct = rate_pct(value, _money(total))
        # The UI renders shares to one decimal place; avoid a visible "0.0%"
        # legend entry even when a tiny positive allocation rounds down.
        if share_pct < 0.05:
            continue
        items.append({**item, "value": value, "share_pct": share_pct})
    return items, total


def _add_weekly_cost_dimension_value(
    values: dict[str, dict[str, Any]],
    descriptor: Mapping[str, str],
    amount: Decimal,
) -> None:
    key = descriptor["key"]
    current = values.setdefault(key, {"name": descriptor["name"], "value": Decimal(0)})
    current["value"] += amount


def _weekly_cost_budget_amount_for_window(
    row: Mapping[str, Any],
    start_date: date,
    end_date: date,
) -> Decimal | None:
    window = _weekly_cost_budget_window(row, start_date, end_date)
    return window[0] if window else None


def _weekly_cost_budget_window(
    row: Mapping[str, Any],
    start_date: date,
    end_date: date,
) -> tuple[Decimal, date, date] | None:
    period_start = _parse_date(row["period_start_date"])
    period_end = _parse_date(row["period_end_date"])
    if period_start is None or period_end is None or period_start > period_end:
        return None
    overlap_start = max(start_date, period_start)
    overlap_end = min(end_date, period_end)
    if overlap_start > overlap_end:
        return None
    amount = Decimal(
        str(
            _budget_amount_for_window(
                BudgetPeriod(_money(row["budget_amount"]), period_start, period_end),
                start_date,
                end_date,
            )
        )
    )
    return amount, overlap_start, overlap_end


def _weekly_cost_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = [value]
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [normalized for item in value if (normalized := str(item).strip())]


def _weekly_cost_label_filters(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items()}
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if not isinstance(value, str):
        return {"__unsupported__": value}
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return {"__unsupported__": value}
    if not isinstance(decoded, Mapping):
        return {"__unsupported__": decoded}
    return {str(key): item for key, item in decoded.items()}


def _weekly_cost_group_id(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _weekly_cost_owner_name(value: Any) -> str:
    normalized = str(value or "").strip()
    return normalized or NO_OWNER_LABEL


def _weekly_cost_project_name(value: Any) -> str:
    normalized = str(value or "").strip()
    return normalized or WEEKLY_COST_NO_PROJECT_NAME


def get_weekly_account_summaries(
    engine: Engine,
    filters: CommonFilters,
) -> dict[str, Any]:
    cost_filters = _cost_filters(filters)
    previous_start, previous_end = _previous_window(cost_filters)
    if (
        cost_filters.start_date is None
        or cost_filters.end_date is None
        or previous_start is None
        or previous_end is None
    ):
        return {"scope": cost_filters.meta(), "items": []}

    branch_join_clause = "AND c.target_branch = :branch" if cost_filters.branch else ""
    params = {
        "current_start": cost_filters.start_date,
        "current_end": cost_filters.end_date,
        "previous_start": previous_start,
        "previous_end": previous_end,
        "is_active": 1,
    }
    if cost_filters.branch:
        params["branch"] = cost_filters.branch
    net_cost_expr = _usd_cost_expr("c", "c.net_cost")

    with engine.begin() as connection:
        rows = connection.execute(
            text(
                f"""
                SELECT
                  s.vendor,
                  s.account_id,
                  s.display_name,
                  SUM(
                    CASE WHEN c.usage_date BETWEEN :current_start AND :current_end
                      THEN COALESCE({net_cost_expr}, 0) ELSE 0 END
                  ) AS net_cost,
                  SUM(
                    CASE WHEN c.usage_date BETWEEN :previous_start AND :previous_end
                      THEN COALESCE({net_cost_expr}, 0) ELSE 0 END
                  ) AS previous_net_cost
                FROM cost_sources s
                LEFT JOIN cost_attribution_daily c
                  ON c.vendor = s.vendor
                 AND c.account_id = s.account_id
                 AND c.usage_date BETWEEN :previous_start AND :current_end
                 {branch_join_clause}
                WHERE s.is_active = :is_active
                GROUP BY s.vendor, s.account_id, s.display_name
                ORDER BY s.vendor, s.account_id
                """
            ),
            params,
        ).mappings()
        budget_periods_by_account = _budget_periods_by_account_for_window(
            connection,
            start_date=cost_filters.start_date,
            end_date=cost_filters.end_date,
        )
        previous_budget_periods_by_account = _budget_periods_by_account_for_window(
            connection,
            start_date=cost_filters.end_date - timedelta(days=BUDGET_FALLBACK_MAX_DAYS),
            end_date=cost_filters.end_date - timedelta(days=1),
        )
        items = []
        for row in rows:
            vendor = str(row["vendor"])
            account_id = str(row["account_id"])
            budget_key = (vendor, account_id)
            budget_periods = budget_periods_by_account.get(budget_key, [])
            budget_period = _budget_period_for_date(budget_periods, cost_filters.end_date)
            if budget_period is None:
                budget_period = _recent_previous_budget_period(
                    previous_budget_periods_by_account.get(budget_key, []),
                    cost_filters.end_date,
                )
            annual_budget = budget_period.amount if budget_period else None
            net_cost = _money(row["net_cost"])
            previous_net_cost = _money(row["previous_net_cost"])
            weekly_budget = _budget_amount_for_periods(
                budget_periods,
                cost_filters.start_date,
                cost_filters.end_date,
            )
            if weekly_budget is None and budget_period:
                weekly_budget = _budget_amount_for_days(
                    budget_period,
                    (cost_filters.end_date - cost_filters.start_date).days + 1,
                )
            items.append(
                {
                    "cost_source": _cost_source_value(
                        vendor,
                        account_id,
                    ),
                    "vendor": vendor,
                    "account_id": account_id,
                    "display_name": str(row["display_name"] or ""),
                    "net_cost": net_cost,
                    "previous_net_cost": previous_net_cost,
                    "net_cost_wow_pct": rate_pct(
                        net_cost - previous_net_cost,
                        previous_net_cost,
                    ),
                    "annual_budget": annual_budget,
                    "period_budget": annual_budget,
                    "weekly_budget": weekly_budget,
                    "over_budget": weekly_budget is not None and net_cost > weekly_budget,
                }
            )

    return {
        "scope": cost_filters.meta(),
        "previous_scope": {
            **cost_filters.meta(),
            "start_date": previous_start.isoformat(),
            "end_date": previous_end.isoformat(),
        },
        "items": items,
    }


def get_unmatched_resources(
    engine: Engine,
    filters: CommonFilters,
    *,
    owner: str | None = None,
    service_name: str | None = None,
    sort_by: str = "list_cost",
    page_size: int = RESOURCE_BREAKDOWN_DEFAULT_PAGE_SIZE,
    cursor: str | None = None,
    scope_dimension: str | None = None,
    scope_value: str | None = None,
) -> dict[str, Any]:
    return _get_published_unmatched_resources(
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


def _get_published_unmatched_resources(
    engine: Engine,
    filters: CommonFilters,
    *,
    owner: str | None,
    service_name: str | None,
    sort_by: str,
    page_size: int,
    cursor: str | None,
    scope_dimension: str | None,
    scope_value: str | None,
) -> dict[str, Any]:
    """Read the selected projection; current rows remain visible during refresh.

    Old mode still requires a complete publication. In current mode completion
    metadata only contributes pending-date hints, never a data-visibility gate.
    """
    requested_filters = filters
    current = current_enabled()
    daily_table, publication_table = serving_tables()
    serving_join = '' if current else '''JOIN cost_resource_serving_publication p
        ON p.basis_key=s.basis_key AND p.vendor=s.vendor AND p.account_id=s.account_id
        AND p.usage_date=s.usage_date AND p.active_materialization_version=s.materialization_version'''
    if sort_by not in UNMATCHED_RESOURCE_SORTS:
        sort_by = "list_cost"
    if not 1 <= page_size <= RESOURCE_BREAKDOWN_MAX_PAGE_SIZE:
        raise ValueError("page_size must be between 1 and 100")
    if scope_dimension is not None and scope_dimension not in RESOURCE_BREAKDOWN_SCOPE_DIMENSIONS:
        raise ValueError("scope_dimension must be team or project")
    if scope_dimension is not None and not scope_value:
        raise ValueError("scope_value is required when scope_dimension is set")
    cursor_values = _decode_resource_cursor(cursor, sort_by=sort_by)
    basis_key = "native"
    selected_owner = owner or (scope_value if scope_dimension else NO_OWNER_LABEL)
    service_filter_name = service_name or None
    expected_dates = _resource_serving_dates(filters.start_date, filters.end_date)

    with engine.begin() as connection:
        source_available_column = (
            "source_available_from"
            if _table_has_column(connection, "cost_sources", "source_available_from")
            else "NULL"
        )
        source_filter_clause, source_filter_params = _cost_source_pair_clause(
            filters.cost_source_pairs,
            vendor_expr="vendor",
            account_expr="account_id",
            bind_prefix="resource_source",
        )
        source_filter_clause = source_filter_clause or "1=1"
        sources = tuple(
            connection.execute(
                text(
                    f"""
                    SELECT vendor, account_id, {source_available_column} AS source_available_from
                    FROM cost_sources
                    WHERE is_active = 1
                      AND {source_filter_clause}
                    ORDER BY vendor, account_id
                    """
                ),
                source_filter_params,
            ).mappings()
        )
        expected_windows = {
            (str(source["vendor"]), str(source["account_id"]), usage_date)
            for source in sources
            for usage_date in expected_dates
            if (
                _parse_date(source["source_available_from"]) is None
                or _parse_date(source["source_available_from"]) <= usage_date
            )
        }
        has_serving_tables = (
            _table_exists(connection, daily_table)
            and _table_exists(connection, publication_table)
            and _table_has_column(connection, daily_table, "currency")
        )
        publication_rows: dict[tuple[str, str, date], Mapping[str, Any]] = {}
        if has_serving_tables and expected_dates:
            publication_basis_clause = "1 = 1" if current else "p.basis_key = :basis_key"
            serving_row_count = "p.output_row_count" if current else f"""CASE WHEN p.source_row_count = 0 THEN 0
                WHEN EXISTS (
                  SELECT /*+ NO_DECORRELATE() */ 1 FROM {daily_table} s
                  WHERE s.basis_key = p.basis_key AND s.vendor = p.vendor
                    AND s.account_id = p.account_id AND s.usage_date = p.usage_date
                    AND s.materialization_version = p.active_materialization_version
                  LIMIT 1
                ) THEN 1 ELSE 0 END"""
            rows = connection.execute(
                text(
                    f"""
                    WITH scoped_sources AS (
                      SELECT vendor, account_id
                      FROM cost_sources
                      WHERE is_active = 1
                        AND {source_filter_clause}
                    )
                    SELECT p.vendor, p.account_id, p.usage_date, p.source_row_count,
                      {serving_row_count} AS serving_row_count
                    FROM {publication_table} p
                    JOIN scoped_sources scope
                      ON scope.vendor = p.vendor AND scope.account_id = p.account_id
                    WHERE {publication_basis_clause}
                      AND p.usage_date BETWEEN :start_date AND :end_date
                    """
                ),
                {
                    "basis_key": basis_key,
                    "start_date": filters.start_date,
                    "end_date": filters.end_date,
                    **source_filter_params,
                },
            ).mappings()
            publication_rows = {
                (str(row["vendor"]), str(row["account_id"]), _parse_date(row["usage_date"])): row
                for row in rows
                if _parse_date(row["usage_date"]) is not None
            }

        pending_dates = sorted(
            {
                usage_date.isoformat()
                for vendor, account_id, usage_date in expected_windows
                if not _resource_serving_window_is_valid(
                    publication_rows.get((vendor, account_id, usage_date)),
                    basis_key=basis_key,
                )
            }
        )
        if pending_dates and not current:
            return _resource_serving_response(
                items=[],
                filters=filters,
                requested_filters=requested_filters,
                selected_owner=selected_owner,
                service_name=service_filter_name,
                sort_by=sort_by,
                services=[],
                pending_dates=pending_dates,
                detail_list_cost=0.0,
                total_list_cost=0.0,
                resource_data_source="attribution_fallback",
                scope_dimension=scope_dimension,
                scope_value=scope_value,
                page_size=page_size,
            )
        if not has_serving_tables:
            # This only occurs before migration while no active source/date is
            # expected. Never use the historical broad CTE as a compatibility path.
            return _resource_serving_response(
                items=[], filters=filters, requested_filters=requested_filters,
                selected_owner=selected_owner, service_name=service_filter_name, sort_by=sort_by,
                services=[], pending_dates=[],
                detail_list_cost=0.0, total_list_cost=0.0,
                resource_data_source="attribution_fallback",
                scope_dimension=scope_dimension,
                scope_value=scope_value,
                page_size=page_size,
            )
        if (
            scope_dimension == "project"
            or filters.project_include
            or filters.project_exclude
        ) and not _table_has_column(connection, daily_table, "project"):
            return _resource_serving_response(
                items=[], filters=filters, requested_filters=requested_filters,
                selected_owner=selected_owner, service_name=service_filter_name, sort_by=sort_by,
                services=[],
                pending_dates=sorted({usage_date.isoformat() for _, _, usage_date in expected_windows}),
                detail_list_cost=0.0, total_list_cost=0.0,
                resource_data_source="attribution_fallback",
                scope_dimension=scope_dimension,
                scope_value=scope_value,
                page_size=page_size,
            )

        branch_clause = "AND s.target_branch = :branch" if filters.branch else ""
        source_clause, source_params = _resource_serving_source_clause(sources)
        scope_clause, scope_params = _resource_serving_scope_clause(
            connection,
            filters=filters,
            owner=owner,
            scope_dimension=scope_dimension,
            scope_value=scope_value,
        )
        team_filter_join, team_filter_params = _cost_filter_from_clause(
            connection, filters, "", table_alias="s"
        )
        params = {
            "basis_key": basis_key,
            "start_date": filters.start_date,
            "end_date": filters.end_date,
            "service_name": service_filter_name,
            **source_params,
            **scope_params,
            **team_filter_params,
        }
        if filters.branch:
            params["branch"] = filters.branch
        basis_clause = "1 = 1" if current else "s.basis_key = :basis_key"
        validity_clause = "1 = 1" if current else "s.basis_key = 'native'"
        serving_list_cost_usd = _usd_cost_expr("s", "s.list_cost")
        serving_detail_cost_usd = _usd_cost_expr("s", "s.detail_list_cost")
        serving_fallback_cost_usd = _usd_cost_expr("s", "s.fallback_list_cost")
        filtered_cte = f"""ordinary_filtered AS (
            SELECT s.resource_group_key, s.resource_id, s.resource_name, s.service_name,
              s.representative_labels_json, s.usage_seconds, s.currency,
              s.list_cost AS source_list_cost,
              {serving_list_cost_usd} AS list_cost,
              {serving_detail_cost_usd} AS detail_list_cost,
              {serving_fallback_cost_usd} AS fallback_list_cost,
              {serving_list_cost_usd} AS label_list_cost,
              s.usage_date, s.resource_key, s.target_branch
            FROM {daily_table} s
            {serving_join}
            {team_filter_join}
            WHERE {basis_clause} AND ({scope_clause})
              AND s.usage_date BETWEEN :start_date AND :end_date
              AND ({source_clause}) AND {validity_clause} {branch_clause}
        )"""
        compact_scope = current and any((str(source['vendor']), str(source['account_id'])) == ESSD_SOURCE for source in sources)
        if compact_scope and essd_tables_available(connection, *ESSD_SOURCE):
            # Filter the frozen vector first, convert each original amount before
            # summing, and only then join disks. Never expand disks x members.
            filtered_cte += f""", allocation_totals AS (
                SELECT s.vendor, s.account_id, s.usage_date, s.allocation_fingerprint,
                  SUM(s.list_cost) AS source_list_cost,
                  SUM({serving_list_cost_usd}) AS list_cost,
                  MAX(ABS({serving_list_cost_usd})) AS label_list_cost
                FROM {ESSD_TABLES[1]} s
                {team_filter_join}
                WHERE ({scope_clause}) AND ({source_clause})
                  AND s.usage_date BETWEEN :start_date AND :end_date
                  {'AND 1 = 0' if filters.branch else ''}
                GROUP BY s.vendor, s.account_id, s.usage_date, s.allocation_fingerprint
            ), filtered AS (
                SELECT * FROM ordinary_filtered
                UNION ALL
                SELECT d.resource_group_key, d.resource_id, d.resource_name, d.service_name,
                  d.representative_labels_json, NULL AS usage_seconds, d.currency,
                  a.source_list_cost, a.list_cost, a.list_cost AS detail_list_cost, 0 AS fallback_list_cost,
                  a.label_list_cost, d.usage_date, '' AS resource_key, NULL AS target_branch
                FROM {ESSD_TABLES[0]} d
                JOIN allocation_totals a ON a.vendor=d.vendor AND a.account_id=d.account_id
                  AND a.usage_date=d.usage_date AND a.allocation_fingerprint=d.allocation_fingerprint
            )"""
        else:
            filtered_cte += ', filtered AS (SELECT * FROM ordinary_filtered)'
        service_rows = connection.execute(
            text(f"""WITH {filtered_cte}
                SELECT DISTINCT COALESCE(NULLIF(service_name, ''), '(no service)') AS service_name
                FROM filtered ORDER BY service_name"""), params,
        ).mappings()
        services = [
            {"value": str(row["service_name"]), "label": str(row["service_name"])}
            for row in service_rows
        ]
        order_by = (
            "a.usage_seconds IS NULL ASC, a.usage_seconds DESC, a.list_cost DESC, "
            "a.resource_group_key ASC"
            if sort_by == "duration"
            else "a.list_cost DESC, a.usage_seconds IS NULL ASC, a.usage_seconds DESC, "
            "a.resource_group_key ASC"
        )
        cursor_clause, cursor_params = _resource_cursor_clause(cursor_values, sort_by=sort_by)
        page_rows = tuple(
            connection.execute(
                text(
                    f"""
                    WITH {filtered_cte},
                    ranked AS (
                      SELECT *, ROW_NUMBER() OVER (
                        PARTITION BY resource_group_key
                        ORDER BY ABS(label_list_cost) DESC, usage_date ASC, resource_key ASC,
                          COALESCE(target_branch, '') ASC,
                          COALESCE(representative_labels_json, '') ASC
                      ) AS label_rank
                      FROM filtered
                      WHERE (:service_name IS NULL OR service_name = :service_name)
                    ),
                    aggregated AS (
                      SELECT /*+ STREAM_AGG() */ resource_group_key, MIN(resource_id) AS resource_id,
                        MIN(resource_name) AS resource_name,
                        GROUP_CONCAT(DISTINCT service_name ORDER BY service_name) AS service_name,
                        MAX(CASE WHEN label_rank = 1 THEN representative_labels_json END)
                          AS representative_labels_json,
                        SUM(usage_seconds) AS usage_seconds,
                        MAX(currency) AS source_currency,
                        SUM(source_list_cost) AS source_list_cost,
                        SUM(list_cost) AS list_cost,
                        SUM(detail_list_cost) AS detail_list_cost,
                        SUM(fallback_list_cost) AS fallback_list_cost,
                        SUM(SUM(detail_list_cost)) OVER () AS total_detail_list_cost,
                        SUM(SUM(fallback_list_cost)) OVER () AS total_fallback_list_cost,
                        SUM(SUM(list_cost)) OVER () AS total_list_cost
                      FROM ranked
                      GROUP BY resource_group_key
                      HAVING SUM(list_cost) <> 0
                    )
                    SELECT a.resource_group_key, a.resource_id, a.resource_name,
                      a.service_name, a.representative_labels_json, a.usage_seconds,
                      a.source_currency, a.source_list_cost, a.list_cost,
                      a.detail_list_cost, a.fallback_list_cost,
                      a.total_detail_list_cost, a.total_fallback_list_cost, a.total_list_cost
                    FROM aggregated a
                    WHERE {cursor_clause}
                    ORDER BY {order_by}
                    LIMIT :limit
                    """
                ),
                {**params, **cursor_params, "limit": page_size + 1},
            ).mappings()
        )
        has_next_page = len(page_rows) > page_size
        rows = page_rows[:page_size]
        if rows:
            detail_list_cost = Decimal(str(to_number(rows[0]["total_detail_list_cost"]) or 0))
            fallback_list_cost = Decimal(str(to_number(rows[0]["total_fallback_list_cost"]) or 0))
            total_list_cost = Decimal(str(to_number(rows[0]["total_list_cost"]) or 0))
        else:
            coverage = connection.execute(
                text(
                    f"""
                    WITH {filtered_cte}
                    SELECT
                      COALESCE(SUM(g.detail_list_cost), 0) AS detail_list_cost,
                      COALESCE(SUM(g.fallback_list_cost), 0) AS fallback_list_cost,
                      COALESCE(SUM(g.list_cost), 0) AS total_list_cost
                    FROM (
                      SELECT resource_group_key,
                        SUM(detail_list_cost) AS detail_list_cost,
                        SUM(fallback_list_cost) AS fallback_list_cost,
                        SUM(list_cost) AS list_cost
                      FROM filtered
                      WHERE (:service_name IS NULL OR service_name = :service_name)
                      GROUP BY resource_group_key
                      HAVING SUM(list_cost) <> 0
                    ) g
                    """
                ),
                params,
            ).mappings().one()
            detail_list_cost = Decimal(str(to_number(coverage["detail_list_cost"]) or 0))
            fallback_list_cost = Decimal(str(to_number(coverage["fallback_list_cost"]) or 0))
            total_list_cost = Decimal(str(to_number(coverage["total_list_cost"]) or 0))
        items = []
        for row in rows:
            detail = to_number(row["detail_list_cost"]) or 0
            fallback = to_number(row["fallback_list_cost"]) or 0
            usage_seconds = to_number(row["usage_seconds"])
            items.append(
                {
                    "resource_key": str(row["resource_group_key"]),
                    "resource_id": str(row["resource_id"]) if row["resource_id"] else None,
                    "resource_name": str(row["resource_name"] or "(no resource name)"),
                    "service_name": str(row["service_name"] or ""),
                    "sku_name": "",
                    "repo_name": "",
                    "labels": _format_vendor_labels(row["representative_labels_json"]),
                    "allocation_buckets": "",
                    "first_seen_date": "",
                    "last_seen_date": "",
                    "observed_days": 0,
                    "attribution_source": "",
                    "attribution_status": "",
                    "usage_seconds": None if usage_seconds is None else round(float(usage_seconds), 2),
                    "list_cost": _money(row["list_cost"]),
                    "display_currency": "USD",
                    "source_list_cost": _money(row["source_list_cost"]),
                    "source_currency": str(row["source_currency"] or "USD"),
                    "cny_per_usd": (
                        float(CNY_PER_USD) if row["source_currency"] == "CNY" else None
                    ),
                    "resource_data_source": (
                        "mixed" if detail != 0 and fallback != 0 else
                        "resource_detail" if detail != 0 else "attribution_fallback"
                    ),
                    "resource_detail_cost": _money(detail),
                }
            )
    resource_data_source = "mixed" if detail_list_cost != 0 and fallback_list_cost != 0 else (
        "resource_detail" if detail_list_cost != 0 else "attribution_fallback"
    )
    return _resource_serving_response(
        items=items, filters=filters, requested_filters=requested_filters,
        selected_owner=selected_owner, service_name=service_filter_name, sort_by=sort_by,
        services=services, pending_dates=pending_dates,
        detail_list_cost=float(detail_list_cost), total_list_cost=float(total_list_cost),
        resource_data_source=resource_data_source,
        scope_dimension=scope_dimension,
        scope_value=scope_value,
        page_size=page_size,
        next_cursor=(
            _encode_resource_cursor(rows[-1], sort_by=sort_by) if has_next_page and rows else None
        ),
    )


def _resource_serving_dates(start_date: date | None, end_date: date | None) -> tuple[date, ...]:
    if start_date is None or end_date is None:
        return ()
    dates = []
    current = start_date
    while current <= end_date:
        dates.append(current)
        current += timedelta(days=1)
    return tuple(dates)


def _resource_serving_source_clause(
    sources: Sequence[Mapping[str, Any]],
) -> tuple[str, dict[str, str]]:
    """Constrain serving reads with literal source pairs so TiDB uses the owner/date index."""
    clauses = []
    params: dict[str, str] = {}
    for index, source in enumerate(sources):
        vendor_key = f"resource_vendor_{index}"
        account_key = f"resource_account_{index}"
        clauses.append(f"(s.vendor = :{vendor_key} AND s.account_id = :{account_key})")
        params[vendor_key] = str(source["vendor"])
        params[account_key] = str(source["account_id"])
    return " OR ".join(clauses) or "1 = 0", params


def _resource_serving_scope_clause(
    connection: Connection,
    *,
    filters: CommonFilters,
    owner: str | None,
    scope_dimension: str | None,
    scope_value: str | None,
) -> tuple[str, dict[str, Any]]:
    clauses = []
    params: dict[str, Any] = {}
    if scope_dimension is None or owner is not None:
        owner_value = "" if owner in (None, NO_OWNER_LABEL) else owner
        clauses.append("s.owner_key = :resource_owner_key")
        params["resource_owner_key"] = hashlib.sha256(owner_value.encode("utf-8")).hexdigest()

    if scope_dimension == "project":
        if scope_value == "(no project)":
            clauses.append("(s.project IS NULL OR s.project = '')")
        else:
            clauses.append("s.project = :resource_scope_project")
            params["resource_scope_project"] = scope_value
    elif scope_dimension == "team":
        team_clause, team_params = _resource_serving_team_clause(connection, scope_value or "")
        clauses.append(team_clause)
        params.update(team_params)

    owner_clause, owner_params = _cost_dimension_filter_clause(
        f"COALESCE(NULLIF(s.owner, ''), '{NO_OWNER_LABEL}')",
        filters.owner_include,
        filters.owner_exclude,
        bind_prefix="resource_filter_owner",
    )
    project_clause, project_params = _cost_dimension_filter_clause(
        f"COALESCE(NULLIF(s.project, ''), '{WEEKLY_COST_NO_PROJECT_NAME}')",
        filters.project_include,
        filters.project_exclude,
        bind_prefix="resource_filter_project",
    )
    team_clause, team_params = _cost_dimension_filter_clause(
        _cost_team_filter_expr(),
        filters.team_include,
        filters.team_exclude,
        bind_prefix="resource_filter_team",
    )
    for clause, clause_params in (
        (owner_clause, owner_params),
        (project_clause, project_params),
        (team_clause, team_params),
    ):
        if clause:
            clauses.append(clause)
            params.update(clause_params)

    return " AND ".join(clauses) or "1 = 1", params


def _resource_serving_team_clause(
    connection: Connection,
    scope_value: str,
) -> tuple[str, dict[str, int]]:
    if not _table_exists(connection, "roster_groups"):
        return "1 = 0", {}

    target_rows = connection.execute(
        text(
            """
            SELECT target_group.path
            FROM roster_groups root_group
            JOIN roster_groups target_parent
              ON target_parent.is_active = 1 AND target_parent.parent_id = root_group.id
            JOIN roster_groups target_group
              ON target_group.is_active = 1 AND target_group.parent_id = target_parent.id
            WHERE root_group.name = :root_group_name AND root_group.is_active = 1
            """
            + ("AND target_group.name = :resource_scope_team" if scope_value != "(no team)" else "")
        ),
        {
            "root_group_name": ENGINEERING_GROUP_NAME,
            **({"resource_scope_team": scope_value} if scope_value != "(no team)" else {}),
        },
    ).mappings()
    target_paths = tuple(str(row["path"]) for row in target_rows if row["path"])
    if not target_paths:
        return "1 = 0", {}

    group_rows = connection.execute(
        text("SELECT id, path FROM roster_groups WHERE path IS NOT NULL")
    ).mappings()
    group_ids = tuple(
        int(row["id"])
        for row in group_rows
        if row["id"] is not None and any(str(row["path"]).startswith(path) for path in target_paths)
    )
    if scope_value == "(no team)":
        if not group_ids:
            return "1 = 1", {}
        bind_names = [f"resource_scope_group_{index}" for index in range(len(group_ids))]
        return (
            "(s.group_id IS NULL OR s.group_id NOT IN (" + ", ".join(f":{name}" for name in bind_names) + "))",
            dict(zip(bind_names, group_ids, strict=True)),
        )
    if not group_ids:
        return "1 = 0", {}
    bind_names = [f"resource_scope_group_{index}" for index in range(len(group_ids))]
    return (
        "s.group_id IN (" + ", ".join(f":{name}" for name in bind_names) + ")",
        dict(zip(bind_names, group_ids, strict=True)),
    )


def _encode_resource_cursor(row: Mapping[str, Any], *, sort_by: str) -> str:
    list_cost = _cursor_decimal_text(row["list_cost"])
    usage_seconds = (
        None if row["usage_seconds"] is None else _cursor_decimal_text(row["usage_seconds"])
    )
    values = (
        [list_cost, usage_seconds is None, usage_seconds, str(row["resource_group_key"])]
        if sort_by == "list_cost"
        else [usage_seconds is None, usage_seconds, list_cost, str(row["resource_group_key"])]
    )
    return base64.urlsafe_b64encode(json.dumps(values, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode_resource_cursor(cursor: str | None, *, sort_by: str) -> dict[str, Any] | None:
    if cursor is None:
        return None
    try:
        encoded = cursor + "=" * (-len(cursor) % 4)
        values = json.loads(base64.urlsafe_b64decode(encoded.encode()))
        if not isinstance(values, list) or len(values) != 4:
            raise ValueError
        if sort_by == "list_cost":
            list_cost, usage_is_null, usage_seconds, resource_group_key = values
        else:
            usage_is_null, usage_seconds, list_cost, resource_group_key = values
        if (
            isinstance(usage_is_null, bool) is False
            or (usage_is_null and usage_seconds is not None)
            or not isinstance(resource_group_key, str)
            or not resource_group_key
        ):
            raise ValueError
        list_cost = _cursor_decimal_text(list_cost)
        usage_seconds = None if usage_is_null else _cursor_decimal_text(usage_seconds)
    except (binascii.Error, TypeError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("invalid resource cursor") from None
    return {
        "list_cost": list_cost,
        "usage_is_null": usage_is_null,
        "usage_seconds": usage_seconds,
        "resource_group_key": resource_group_key,
    }


def _cursor_decimal_text(value: Any) -> str:
    if isinstance(value, bool):
        raise ValueError
    decimal_value = Decimal(str(value))
    if not decimal_value.is_finite():
        raise ValueError
    return format(decimal_value.normalize(), "f")


def _resource_cursor_clause(
    cursor: Mapping[str, Any] | None, *, sort_by: str
) -> tuple[str, dict[str, Any]]:
    if cursor is None:
        return "1=1", {}
    flag = "CASE WHEN a.usage_seconds IS NULL THEN 1 ELSE 0 END"
    list_cost = "CAST(:cursor_list_cost AS DECIMAL(38,9))"
    usage_seconds = "CAST(:cursor_usage_seconds AS DECIMAL(38,9))"
    params = {
        "cursor_list_cost": cursor["list_cost"],
        "cursor_usage_is_null": int(cursor["usage_is_null"]),
        "cursor_usage_seconds": cursor["usage_seconds"],
        "cursor_resource_group_key": cursor["resource_group_key"],
    }
    if sort_by == "duration":
        return (
            f"""(
              {flag} > :cursor_usage_is_null
              OR ({flag} = :cursor_usage_is_null AND :cursor_usage_is_null = 0
                  AND a.usage_seconds < {usage_seconds})
              OR ({flag} = :cursor_usage_is_null
                  AND (:cursor_usage_is_null = 1 OR a.usage_seconds = {usage_seconds})
                  AND a.list_cost < {list_cost})
              OR ({flag} = :cursor_usage_is_null
                  AND (:cursor_usage_is_null = 1 OR a.usage_seconds = {usage_seconds})
                  AND a.list_cost = {list_cost}
                  AND a.resource_group_key > :cursor_resource_group_key)
            )""",
            params,
        )
    return (
        f"""(
          a.list_cost < {list_cost}
          OR (a.list_cost = {list_cost} AND {flag} > :cursor_usage_is_null)
          OR (a.list_cost = {list_cost} AND {flag} = :cursor_usage_is_null
              AND :cursor_usage_is_null = 0 AND a.usage_seconds < {usage_seconds})
          OR (a.list_cost = {list_cost} AND {flag} = :cursor_usage_is_null
              AND (:cursor_usage_is_null = 1 OR a.usage_seconds = {usage_seconds})
              AND a.resource_group_key > :cursor_resource_group_key)
        )""",
        params,
    )


def _resource_serving_window_is_valid(
    row: Mapping[str, Any] | None,
    *,
    basis_key: str,
) -> bool:
    if row is None:
        return False
    if int(row["source_row_count"] or 0) > 0 and int(row["serving_row_count"] or 0) == 0:
        return False
    return basis_key == "native"


def _resource_serving_response(
    *,
    items: list[dict[str, Any]],
    filters: CommonFilters,
    requested_filters: CommonFilters,
    selected_owner: str,
    service_name: str | None,
    sort_by: str,
    services: list[dict[str, str]],
    pending_dates: list[str],
    detail_list_cost: float,
    total_list_cost: float,
    resource_data_source: str,
    scope_dimension: str | None = None,
    scope_value: str | None = None,
    page_size: int = RESOURCE_BREAKDOWN_DEFAULT_PAGE_SIZE,
    next_cursor: str | None = None,
) -> dict[str, Any]:
    return {
        "items": items,
        "meta": {
            **filters.meta(),
            "requested_start_date": (
                requested_filters.start_date.isoformat() if requested_filters.start_date else None
            ),
            "window_limited": False,
            "limit": page_size,
            "next_cursor": next_cursor,
            "owner": selected_owner,
            "scope_dimension": scope_dimension,
            "scope_value": scope_value,
            "service_name": service_name,
            "sort_by": sort_by,
            "allocation_basis": CURRENT_ATTRIBUTION_BASIS,
            "resource_data_source": resource_data_source,
            "resource_detail_cost": _money(detail_list_cost),
            "resource_detail_coverage_pct": rate_pct(detail_list_cost, total_list_cost),
            "materialized": True,
            "pending_dates": pending_dates,
            "serving_mode": "new" if current_enabled() else "old",
            "services": services,
        },
    }


def _cost_summary(connection: Connection, filters: CommonFilters) -> dict[str, float]:
    where_clause, params = _build_cost_where(filters, table_alias="c")
    from_clause, team_filter_params = _cost_filter_from_clause(
        connection, filters, "cost_attribution_daily c"
    )
    params.update(team_filter_params)
    index_hint = _cost_aggregate_read_hint(connection, filters)
    list_cost_expr = _billing_report_list_cost_expr("c")
    net_cost_expr = _usd_cost_expr("c", "c.net_cost")
    row = connection.execute(
        text(
            f"""
            SELECT {index_hint}
              SUM({list_cost_expr}) AS list_cost,
              SUM({net_cost_expr}) AS net_cost
            FROM {from_clause}
            WHERE {where_clause}
            """
        ),
        params,
    ).mappings().first()
    return {
        "list_cost": _money(row["list_cost"]) if row else 0.0,
        "net_cost": _money(row["net_cost"]) if row else 0.0,
    }


def _budget_health_snapshot(
    connection: Connection,
    filters: CommonFilters,
) -> dict[str, Any] | None:
    today = _today()
    observed_through = today - timedelta(days=COST_DATA_LAG_DAYS)
    budget_period = _budget_period_for_filters(
        connection,
        filters,
        target_date=observed_through,
        allow_previous=True,
    )
    if budget_period is None:
        return None
    annual_budget = budget_period.amount
    period_start = budget_period.start_date
    period_end = budget_period.end_date
    observed_through = min(max(period_start, observed_through), period_end)
    current_scope = CommonFilters(
        start_date=period_start,
        end_date=observed_through,
        granularity=filters.granularity,
        cost_vendor=filters.cost_vendor,
        cost_account_id=filters.cost_account_id,
    )
    current_summary = _cost_summary(connection, current_scope)
    current_cost = current_summary["net_cost"]
    days_elapsed = max((observed_through - period_start).days + 1, 1)
    period_days = budget_period.days
    days_remaining = max((period_end - observed_through).days, 0)
    budget_to_date = round(annual_budget * days_elapsed / period_days, 2)
    variance = round(current_cost - budget_to_date, 2)

    recent_window_days = min(days_elapsed, FORECAST_WINDOW_DAYS)
    recent_window_start = observed_through - timedelta(days=recent_window_days - 1)
    recent_scope = CommonFilters(
        start_date=recent_window_start,
        end_date=observed_through,
        granularity=filters.granularity,
        cost_vendor=filters.cost_vendor,
        cost_account_id=filters.cost_account_id,
    )
    recent_summary = _cost_summary(connection, recent_scope)
    recent_window_cost = recent_summary["net_cost"]
    recent_daily_cost = round(recent_window_cost / recent_window_days, 2) if recent_window_days else 0.0
    forecast_remaining_cost = round(recent_daily_cost * days_remaining, 2)
    forecast_total_cost = round(current_cost + forecast_remaining_cost, 2)
    forecast_variance = round(forecast_total_cost - annual_budget, 2)
    is_healthy = forecast_total_cost <= annual_budget

    return {
        "metric_key": "net_cost",
        "annual_budget": round(annual_budget, 2),
        "period_budget": round(annual_budget, 2),
        "budget_start_date": period_start.isoformat(),
        "budget_end_date": period_end.isoformat(),
        "weekly_budget": round(annual_budget * 7 / period_days, 2),
        "budget_to_date": budget_to_date,
        "current_cost": current_cost,
        "through_date": observed_through.isoformat(),
        "days_elapsed": days_elapsed,
        "period_days": period_days,
        "days_remaining": days_remaining,
        "annual_budget_pct": rate_pct(current_cost, annual_budget),
        "budget_to_date_pct": rate_pct(current_cost, budget_to_date),
        "variance": variance,
        "variance_pct": rate_pct(variance, budget_to_date),
        "recent_window_days": recent_window_days,
        "recent_window_cost": recent_window_cost,
        "recent_daily_cost": recent_daily_cost,
        "forecast_remaining_cost": forecast_remaining_cost,
        "forecast_total_cost": forecast_total_cost,
        "forecast_budget_pct": rate_pct(forecast_total_cost, annual_budget),
        "forecast_variance": forecast_variance,
        "forecast_variance_pct": rate_pct(forecast_variance, annual_budget),
        "status": "healthy" if is_healthy else "warning",
        "status_label": "Healthy" if is_healthy else "Warning",
    }


def _share_items_limited_with_others(
    all_items: list[dict[str, Any]],
    *,
    limit: int,
    total: float,
) -> list[dict[str, Any]]:
    if limit < 2 or len(all_items) <= limit:
        return all_items[:limit]

    visible_items = all_items[: limit - 1]
    hidden_items = all_items[limit - 1 :]
    others_value = total - sum(_number_or_zero(item.get("value")) for item in visible_items)
    if others_value <= 0:
        return visible_items
    others_item = {
        "name": "Others",
        "value": _money(others_value),
        "share_pct": rate_pct(others_value, total),
        "interactive": False,
    }
    if any(item.get("highlight") for item in hidden_items):
        others_item["highlight"] = True

    return [*visible_items, others_item]


def _previous_window(filters: CommonFilters) -> tuple[date | None, date | None]:
    if filters.start_date is None or filters.end_date is None:
        return None, None
    span_days = max((filters.end_date - filters.start_date).days + 1, 1)
    previous_end = filters.start_date - timedelta(days=1)
    previous_start = previous_end - timedelta(days=span_days - 1)
    return previous_start, previous_end


def _number_or_zero(value: Any) -> float:
    return float(to_number(value) or 0)


def _cost_drilldown_filter(
    connection: Connection,
    *,
    child_group: str | None,
    drilldown_group: str | None,
    drilldown_value: str | None,
) -> dict[str, Any] | None:
    if not drilldown_group or drilldown_value is None:
        return None
    if child_group is not None and COST_DRILLDOWN_CHILD_GROUPS.get(drilldown_group) != child_group:
        return None

    parent_dimension = _cost_stack_dimension(connection, drilldown_group)
    return {
        "group": drilldown_group,
        "value": drilldown_value,
        "from_clause": parent_dimension["from_clause"],
        "condition": f"{parent_dimension['expr']} = :cost_drilldown_value",
        "params": {
            **parent_dimension["params"],
            "cost_drilldown_value": drilldown_value,
        },
    }


def _cost_dimension_meta(
    filters: CommonFilters,
    *,
    limit: int,
    dimension_key: str,
    dimension: str,
    drilldown: dict[str, Any] | None,
    total_list_cost: float | None = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        **filters.meta(),
        dimension_key: dimension,
        "limit": limit,
        "allocation_basis": CURRENT_ATTRIBUTION_BASIS,
    }
    if total_list_cost is not None:
        meta["total_list_cost"] = total_list_cost
    if drilldown:
        meta["drilldown_group"] = drilldown["group"]
        meta["drilldown_value"] = drilldown["value"]
    return meta


def _budget_period_for_filters(
    connection: Connection,
    filters: CommonFilters,
    *,
    target_date: date,
    allow_previous: bool = False,
) -> BudgetPeriod | None:
    if not filters.cost_vendor or not filters.cost_account_id:
        return None

    periods = _budget_periods_for_window(
        connection,
        filters,
        start_date=target_date,
        end_date=target_date,
    )
    period = _budget_period_for_date(periods, target_date)
    if period or not allow_previous:
        return period
    previous_periods = _budget_periods_for_window(
        connection,
        filters,
        start_date=target_date - timedelta(days=BUDGET_FALLBACK_MAX_DAYS),
        end_date=target_date - timedelta(days=1),
    )
    return _recent_previous_budget_period(previous_periods, target_date)


def _budget_targets_for_filters(
    connection: Connection,
    filters: CommonFilters,
    *,
    buckets: list[str],
) -> dict[str, float]:
    bucket_ranges = []
    for bucket in buckets:
        bucket_start = _parse_date(bucket)
        if bucket_start is None:
            continue
        bucket_ranges.append((bucket, bucket_start, _bucket_end(bucket_start, filters.granularity)))
    if not bucket_ranges:
        return {}
    periods = _budget_periods_for_window(
        connection,
        filters,
        start_date=min(start_date for _, start_date, _ in bucket_ranges),
        end_date=max(end_date for _, _, end_date in bucket_ranges),
    )
    targets: dict[str, float] = {}
    for bucket, bucket_start, bucket_end in bucket_ranges:
        target = _budget_amount_for_periods(periods, bucket_start, bucket_end)
        if target is not None:
            targets[bucket] = target
    return targets


def _budget_amount_for_periods(
    periods: list[BudgetPeriod],
    start_date: date,
    end_date: date,
) -> float | None:
    window_periods = [
        period
        for period in periods
        if period.start_date <= end_date and period.end_date >= start_date
    ]
    if not window_periods:
        return None
    return round(
        sum(_budget_amount_for_window(period, start_date, end_date) for period in window_periods),
        2,
    )


def _budget_periods_for_window(
    connection: Connection,
    filters: CommonFilters,
    *,
    start_date: date,
    end_date: date,
) -> list[BudgetPeriod]:
    if not filters.cost_vendor or not filters.cost_account_id:
        return []

    periods_by_account = _budget_periods_by_account_for_window(
        connection,
        start_date=start_date,
        end_date=end_date,
        vendor=filters.cost_vendor,
        account_id=filters.cost_account_id,
    )
    return periods_by_account.get((filters.cost_vendor, filters.cost_account_id), [])


def _budget_periods_by_account_for_window(
    connection: Connection,
    *,
    start_date: date,
    end_date: date,
    vendor: str | None = None,
    account_id: str | None = None,
) -> dict[tuple[str, str], list[BudgetPeriod]]:
    rows = _budget_rows_for_window(connection, start_date, end_date)
    # A shared plan is not an allocation to each member. Account-only widgets can
    # show single-account budgets, but must not duplicate multi-account totals.
    grouped: dict[tuple[str, str, date, date], Decimal] = {}
    for row in rows:
        accounts = set(_weekly_cost_string_list(row["accounts"]))
        row_vendor = str(row["vendor"] or "")
        if len(accounts) != 1 or not row_vendor:
            continue
        member = next(iter(accounts))
        if (vendor and row_vendor != vendor) or (account_id and member != account_id):
            continue
        start = _parse_date(row["period_start_date"])
        end = _parse_date(row["period_end_date"])
        if start is None or end is None or start > end:
            continue
        if (row["group_id"] is not None or row["manager_id"] is not None
                or row["repo"] or _weekly_cost_label_filters(row["label_filters"])
                or _weekly_cost_string_list(row["projects"])):
            # Project/repo/group budgets cannot be compared to whole-account actual.
            continue
        key = (row_vendor, member, start, end)
        grouped[key] = grouped.get(key, Decimal(0)) + Decimal(str(row["budget_amount"] or 0))

    periods_by_account: dict[tuple[str, str], list[BudgetPeriod]] = {}
    for (row_vendor, member, start, end), amount in sorted(grouped.items()):
        periods_by_account.setdefault((row_vendor, member), []).append(
            BudgetPeriod(_money(amount), start, end)
        )
    return periods_by_account


def _budget_period_for_date(periods: list[BudgetPeriod], target_date: date) -> BudgetPeriod | None:
    matching = [
        period
        for period in periods
        if period.start_date <= target_date <= period.end_date
    ]
    return max(matching, key=lambda period: period.start_date, default=None)


def _recent_previous_budget_period(periods: list[BudgetPeriod], target_date: date) -> BudgetPeriod | None:
    previous_period = max(periods, key=lambda period: period.end_date, default=None)
    if previous_period and (target_date - previous_period.end_date).days <= BUDGET_FALLBACK_MAX_DAYS:
        return previous_period
    return None


def _budget_amount_for_window(
    budget_period: BudgetPeriod,
    start_date: date,
    end_date: date,
) -> float:
    overlap_start = max(start_date, budget_period.start_date)
    overlap_end = min(end_date, budget_period.end_date)
    if overlap_start > overlap_end:
        return 0.0
    overlap_days = (overlap_end - overlap_start).days + 1
    return round(budget_period.amount * overlap_days / budget_period.days, 2)


def _budget_amount_for_days(budget_period: BudgetPeriod, days: int) -> float:
    return round(budget_period.amount * max(days, 0) / budget_period.days, 2)


def _cost_filters(filters: CommonFilters) -> CommonFilters:
    granularity = filters.granularity if filters.granularity in {"day", "week", "month"} else "week"
    return CommonFilters(
        start_date=filters.start_date,
        end_date=filters.end_date,
        branch=filters.branch,
        granularity=granularity,
        cost_vendor=filters.cost_vendor,
        cost_account_id=filters.cost_account_id,
        cost_sources=filters.cost_sources,
        owner_include=filters.owner_include,
        owner_exclude=filters.owner_exclude,
        team_include=filters.team_include,
        team_exclude=filters.team_exclude,
        project_include=filters.project_include,
        project_exclude=filters.project_exclude,
    )




















def _table_exists(connection: Connection, table_name: str) -> bool:
    if connection.dialect.name == "sqlite":
        return connection.execute(
            text(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = :table_name
                """
            ),
            {"table_name": table_name},
        ).first() is not None
    return connection.execute(
        text(
            """
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = DATABASE() AND table_name = :table_name
            """
        ),
        {"table_name": table_name},
    ).first() is not None


def _table_has_column(connection: Connection, table_name: str, column_name: str) -> bool:
    if connection.dialect.name == "sqlite":
        rows = connection.execute(text(f"PRAGMA table_info({table_name})")).mappings()
        return any(row["name"] == column_name for row in rows)
    row = connection.execute(
        text(
            """
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = DATABASE()
              AND table_name = :table_name
              AND column_name = :column_name
            LIMIT 1
            """
        ),
        {"table_name": table_name, "column_name": column_name},
    ).first()
    return row is not None


def _build_cost_where(
    filters: CommonFilters,
    *,
    table_alias: str = "",
) -> tuple[str, dict[str, Any]]:
    prefix = f"{table_alias}." if table_alias else ""
    conditions = ["1=1"]
    params: dict[str, Any] = {}
    if filters.start_date:
        conditions.append(f"{prefix}usage_date >= :usage_date_from")
        params["usage_date_from"] = filters.start_date
    if filters.end_date:
        conditions.append(f"{prefix}usage_date <= :usage_date_to")
        params["usage_date_to"] = filters.end_date
    source_clause, source_params = _cost_source_pair_clause(
        filters.cost_source_pairs,
        vendor_expr=f"{prefix}vendor",
        account_expr=f"{prefix}account_id",
        bind_prefix="cost_source",
    )
    if source_clause:
        conditions.append(source_clause)
        params.update(source_params)
    if filters.branch:
        conditions.append(f"{prefix}target_branch = :branch")
        params["branch"] = filters.branch

    owner_clause, owner_params = _cost_dimension_filter_clause(
        f"COALESCE(NULLIF({prefix}owner, ''), '{NO_OWNER_LABEL}')",
        filters.owner_include,
        filters.owner_exclude,
        bind_prefix="cost_owner",
    )
    project_clause, project_params = _cost_dimension_filter_clause(
        f"COALESCE(NULLIF({prefix}project, ''), '{WEEKLY_COST_NO_PROJECT_NAME}')",
        filters.project_include,
        filters.project_exclude,
        bind_prefix="cost_project",
    )
    team_clause, team_params = _cost_dimension_filter_clause(
        _cost_team_filter_expr(),
        filters.team_include,
        filters.team_exclude,
        bind_prefix="cost_team",
    )
    for clause, clause_params in (
        (owner_clause, owner_params),
        (project_clause, project_params),
        (team_clause, team_params),
    ):
        if clause:
            conditions.append(clause)
            params.update(clause_params)
    return " AND ".join(conditions), params


def _cost_source_pair_clause(
    pairs: Sequence[tuple[str, str]],
    *,
    vendor_expr: str,
    account_expr: str,
    bind_prefix: str,
) -> tuple[str | None, dict[str, str]]:
    if not pairs:
        return None, {}
    clauses = []
    params: dict[str, str] = {}
    for index, (vendor, account_id) in enumerate(pairs):
        vendor_bind = f"{bind_prefix}_vendor_{index}"
        account_bind = f"{bind_prefix}_account_{index}"
        clauses.append(f"({vendor_expr} = :{vendor_bind} AND {account_expr} = :{account_bind})")
        params[vendor_bind] = vendor
        params[account_bind] = account_id
    return "(" + " OR ".join(clauses) + ")", params


def _cost_dimension_filter_clause(
    expression: str,
    include: Sequence[str],
    exclude: Sequence[str],
    *,
    bind_prefix: str,
) -> tuple[str | None, dict[str, str]]:
    conditions = []
    params: dict[str, str] = {}
    for operator, values, suffix in (("IN", include, "include"), ("NOT IN", exclude, "exclude")):
        if not values:
            continue
        bind_names = []
        for index, value in enumerate(values):
            bind_name = f"{bind_prefix}_{suffix}_{index}"
            bind_names.append(f":{bind_name}")
            params[bind_name] = value
        conditions.append(f"{expression} {operator} ({', '.join(bind_names)})")
    return " AND ".join(conditions) or None, params


def _cost_filter_from_clause(
    connection: Connection,
    filters: CommonFilters,
    from_clause: str,
    *,
    table_alias: str = "c",
) -> tuple[str, dict[str, str]]:
    if not (filters.team_include or filters.team_exclude):
        return from_clause, {}
    team_match = _like_prefix_expr(connection, "cost_filter_group.path", "cost_filter_team.path")
    return (
        f"""{from_clause}
                LEFT JOIN roster_groups cost_filter_group
                  ON cost_filter_group.id = {table_alias}.group_id
                LEFT JOIN (
                  SELECT target_group.name, target_group.path
                  FROM roster_groups root_group
                  JOIN roster_groups target_parent
                    ON target_parent.is_active = 1
                   AND target_parent.parent_id = root_group.id
                  JOIN roster_groups target_group
                    ON target_group.is_active = 1
                   AND target_group.parent_id = target_parent.id
                  WHERE root_group.name = :cost_filter_team_root_group_name
                    AND root_group.is_active = 1
                ) cost_filter_team
                  ON cost_filter_group.path IS NOT NULL
                 AND {team_match}""",
        {"cost_filter_team_root_group_name": ENGINEERING_GROUP_NAME},
    )


def _cost_team_filter_expr() -> str:
    return f"COALESCE(NULLIF(cost_filter_team.name, ''), '{NO_TEAM_LABEL}')"


def _cost_attribution_index_hint(
    connection: Connection,
    filters: CommonFilters,
    table_alias: str = "c",
) -> str:
    return _source_date_index_hint(
        connection,
        filters,
        table_alias=table_alias,
        index_name=COST_ATTRIBUTION_SOURCE_DATE_INDEX,
    )


def _cost_aggregate_read_hint(
    connection: Connection,
    filters: CommonFilters,
    *,
    table_alias: str = "c",
) -> str:
    source_pairs = set(filters.cost_source_pairs)
    if (
        connection.dialect.name != "sqlite"
        and source_pairs
        and source_pairs <= TIFLASH_COST_SOURCES
        and filters.start_date
        and filters.end_date
    ):
        return f"/*+ READ_FROM_STORAGE(TIFLASH[{table_alias}]) */"
    return _cost_attribution_index_hint(connection, filters, table_alias)








def _cost_unmatched_resource_index_hint(
    connection: Connection,
    filters: CommonFilters,
    table_alias: str = "r",
) -> str:
    return _source_date_index_hint(
        connection,
        filters,
        table_alias=table_alias,
        index_name=COST_UNMATCHED_SOURCE_DATE_NAMESPACE_INDEX,
    )


def _source_date_index_hint(
    connection: Connection,
    filters: CommonFilters,
    *,
    table_alias: str,
    index_name: str,
) -> str:
    if connection.dialect.name == "sqlite":
        return ""
    if not filters.cost_source_pairs:
        return ""
    if not (filters.start_date or filters.end_date):
        return ""
    return f"/*+ USE_INDEX({table_alias}, {index_name}) */"


def _billing_report_list_cost_expr(table_alias: str) -> str:
    prefix = f"{table_alias}." if table_alias else ""
    source_amount = (
        "CASE "
        f"WHEN {prefix}vendor = 'gcp' "
        f"AND {prefix}sku_name LIKE 'Compute Flexible Committed Use Discounts%' "
        "AND NOT EXISTS (SELECT 1 FROM cost_bq_export_summary_daily pub_source "
        f"WHERE pub_source.vendor={prefix}vendor AND pub_source.account_id={prefix}account_id "
        f"AND pub_source.usage_date={prefix}usage_date "
        f"AND pub_source.source_row_hash={prefix}source_summary_row_hash "
        "AND pub_source.source_schema_version='pub_ci_qa_usd_v1') "
        "THEN 0 "
        f"ELSE {prefix}list_cost "
        "END"
    )
    return _usd_cost_expr(table_alias, source_amount)


def _usd_cost_expr(table_alias: str, source_amount: str) -> str:
    prefix = f"{table_alias}." if table_alias else ""
    return (
        "CASE "
        f"WHEN {prefix}currency = 'CNY' THEN ({source_amount}) / {CNY_PER_USD} "
        f"ELSE {source_amount} "
        "END"
    )




























def _cost_billing_summary_table_exists(connection: Connection) -> bool:
    if connection.dialect.name == "sqlite":
        row = connection.execute(
            text(
                """
                SELECT 1
                FROM sqlite_master
                WHERE type = 'table'
                  AND name = 'cost_bq_export_summary_daily'
                """
            )
        ).first()
    else:
        row = connection.execute(
            text(
                """
                SELECT 1
                FROM information_schema.tables
                WHERE table_schema = DATABASE()
                  AND table_name = 'cost_bq_export_summary_daily'
                """
            )
        ).first()
    return row is not None

def _format_vendor_labels(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if not isinstance(parsed, Mapping):
        return raw

    labels = []
    for key, label_value in sorted(parsed.items()):
        if label_value in (None, ""):
            continue
        text_value = (
            json.dumps(label_value, sort_keys=True)
            if isinstance(label_value, (dict, list))
            else str(label_value)
        )
        labels.append(f"{key}={text_value}")
    return ", ".join(labels)


def _like_prefix_expr(connection: Connection, value_expr: str, prefix_expr: str) -> str:
    if connection.dialect.name == "sqlite":
        return f"{value_expr} LIKE {prefix_expr} || '%'"
    return f"{value_expr} LIKE CONCAT({prefix_expr}, '%')"


def _null_safe_eq(connection: Connection, left_expr: str, right_expr: str) -> str:
    if connection.dialect.name == "sqlite":
        return f"{left_expr} IS {right_expr}"
    return f"{left_expr} <=> {right_expr}"


def _cost_stack_dimension(connection: Connection, group_by: str) -> dict[str, Any]:
    if group_by not in VALID_COST_STACK_GROUPS:
        group_by = "repo"

    if group_by == "account":
        return {
            "expr": _cost_account_expr(connection, "c"),
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(no account)",
        }
    if group_by == "author":
        return {
            "expr": "COALESCE(NULLIF(c.author, ''), '(unknown author)')",
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(unknown author)",
        }
    if group_by == "owner":
        return {
            "expr": "COALESCE(NULLIF(c.owner, ''), '(no owner)')",
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(no owner)",
        }
    if group_by == "team":
        team_match = _like_prefix_expr(connection, "c_group.path", "target_group.path")
        return {
            "expr": "COALESCE(NULLIF(target_group.name, ''), '(no team)')",
            "from_clause": f"""
                cost_attribution_daily c
                LEFT JOIN roster_groups c_group
                  ON c_group.id = c.group_id
                LEFT JOIN (
                  SELECT target_group.name, target_group.path
                  FROM roster_groups root_group
                  JOIN roster_groups target_parent
                    ON target_parent.is_active = 1
                   AND target_parent.parent_id = root_group.id
                  JOIN roster_groups target_group
                    ON target_group.is_active = 1
                   AND target_group.parent_id = target_parent.id
                  WHERE root_group.name = :cost_stack_root_group_name
                    AND root_group.is_active = 1
                ) target_group
                  ON c_group.path IS NOT NULL
                 AND {team_match}
            """,
            "params": {"cost_stack_root_group_name": ENGINEERING_GROUP_NAME},
            "empty_label": "(no team)",
        }
    if group_by == "target_branch":
        return {
            "expr": "COALESCE(NULLIF(c.target_branch, ''), '(no target branch)')",
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(no target branch)",
        }
    if group_by == "service":
        return {
            "expr": _cost_service_share_expr("c"),
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(no service)",
        }
    if group_by == "sku":
        return {
            "expr": _cost_sku_share_expr(connection, "c"),
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(no SKU)",
        }
    if group_by == "cost_driver":
        return {
            "expr": _cost_driver_share_expr("c"),
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "Other",
        }
    if group_by == "project":
        return {
            "expr": "COALESCE(NULLIF(c.project, ''), '(no project)')",
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(no project)",
        }
    if group_by == "region":
        return {
            "expr": _cost_region_expr("c"),
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(no region)",
        }
    if group_by == "service_exec_id":
        return {
            "expr": "COALESCE(NULLIF(c.service_exec_id, ''), '(no service exec id)')",
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(no service exec id)",
        }
    return {
        "expr": "COALESCE(NULLIF(c.repo, ''), '(no repo)')",
        "from_clause": "cost_attribution_daily c",
        "params": {},
        "empty_label": "(no repo)",
    }


def _cost_stack_dimension_key_expr(connection: Connection, dimension_expr: str) -> str:
    return f"LOWER({dimension_expr})"


def _cost_stack_dimension_label_expr(connection: Connection, dimension_expr: str) -> str:
    if connection.dialect.name == "sqlite":
        return f"MIN({dimension_expr} COLLATE BINARY)"
    return f"CONVERT(MIN(BINARY ({dimension_expr})) USING utf8mb4)"


def _cost_share_dimension(connection: Connection, dimension: str) -> dict[str, Any]:
    if dimension not in VALID_COST_SHARE_DIMENSIONS:
        dimension = "owner"

    if dimension == "account":
        return _cost_stack_dimension(connection, "account")
    if dimension == "owner":
        return {
            "expr": "COALESCE(NULLIF(c.owner, ''), '(no owner)')",
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(no owner)",
        }
    if dimension == "team":
        return _cost_stack_dimension(connection, "team")
    if dimension == "service":
        return {
            "expr": _cost_service_share_expr("c"),
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(no service)",
        }
    if dimension == "sku":
        return {
            "expr": _cost_sku_share_expr(connection, "c"),
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(no SKU)",
        }
    if dimension == "cost_driver":
        return {
            "expr": _cost_driver_share_expr("c"),
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "Other",
        }
    if dimension == "project":
        return {
            "expr": "COALESCE(NULLIF(c.project, ''), '(no project)')",
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(no project)",
        }
    if dimension == "region":
        return {
            "expr": _cost_region_expr("c"),
            "from_clause": "cost_attribution_daily c",
            "params": {},
            "empty_label": "(no region)",
        }
    return {
        "expr": "COALESCE(NULLIF(c.service_exec_id, ''), '(no service exec id)')",
        "from_clause": "cost_attribution_daily c",
        "params": {},
        "empty_label": "(no service exec id)",
    }


def _cost_region_expr(table_alias: str) -> str:
    prefix = f"{table_alias}." if table_alias else ""
    # HEX keeps alias matching exact even under TiDB's case/accent-insensitive collation.
    return (
        "COALESCE(NULLIF(CASE "
        f"WHEN HEX({prefix}vendor) = HEX('azure') THEN CASE HEX({prefix}region) "
        "WHEN HEX('US West 3') THEN 'westus3' "
        "WHEN HEX('US East 2') THEN 'eastus2' "
        "WHEN HEX('JA East') THEN 'japaneast' "
        "WHEN HEX('US West 2') THEN 'westus2' "
        f"ELSE {prefix}region END "
        f"ELSE {prefix}region END, ''), '(no region)')"
    )


def _cost_account_expr(connection: Connection, table_alias: str) -> str:
    prefix = f"{table_alias}." if table_alias else ""
    if connection.dialect.name == "sqlite":
        return f"{prefix}vendor || ' / ' || {prefix}account_id"
    return f"CONCAT({prefix}vendor, ' / ', {prefix}account_id)"


def _cost_service_share_expr(table_alias: str) -> str:
    prefix = f"{table_alias}." if table_alias else ""
    service = f"{prefix}service_name"
    sku = f"{prefix}sku_name"
    return (
        "CASE "
        f"WHEN LOWER(COALESCE({service}, '')) = 'amazonec2' "
        f"AND (LOWER(COALESCE({sku}, '')) LIKE '%ebs%' "
        f"OR LOWER(COALESCE({sku}, '')) LIKE '%volume%' "
        f"OR LOWER(COALESCE({sku}, '')) LIKE '%snapshot%' "
        f"OR LOWER(COALESCE({sku}, '')) LIKE '%elastic block store%') "
        "THEN 'EBS' "
        f"WHEN LOWER(COALESCE({service}, '')) = 'amazonec2' THEN 'EC2' "
        f"WHEN LOWER(COALESCE({service}, '')) = 'amazons3' THEN 'S3' "
        f"WHEN NULLIF({service}, '') IS NULL THEN '(no service)' "
        f"ELSE {service} "
        "END"
    )


def _cost_sku_share_expr(connection: Connection, table_alias: str) -> str:
    prefix = f"{table_alias}." if table_alias else ""
    usage = f"NULLIF({prefix}usage_type, '')"
    sku = f"NULLIF({prefix}sku_name, '')"
    service = f"NULLIF({prefix}service_name, '')"
    if connection.dialect.name == "sqlite":
        readable_usage = (
            "CASE "
            f"WHEN {prefix}vendor = 'aws' "
            f"AND COALESCE({prefix}cost_driver_key, '') = 'compute' "
            f"AND {usage} LIKE '%-BoxUsage:%' "
            f"THEN substr({usage}, instr({usage}, '-BoxUsage:') + length('-BoxUsage:')) "
            f"WHEN {prefix}vendor = 'aws' "
            f"AND COALESCE({prefix}cost_driver_key, '') = 'compute' "
            f"AND {usage} LIKE 'BoxUsage:%' "
            f"THEN substr({usage}, length('BoxUsage:') + 1) "
            f"ELSE {usage} "
            "END"
        )
    else:
        readable_usage = (
            "CASE "
            f"WHEN {prefix}vendor = 'aws' "
            f"AND COALESCE({prefix}cost_driver_key, '') = 'compute' "
            f"AND {usage} LIKE '%-BoxUsage:%' "
            f"THEN SUBSTRING({usage}, LOCATE('-BoxUsage:', {usage}) + LENGTH('-BoxUsage:')) "
            f"WHEN {prefix}vendor = 'aws' "
            f"AND COALESCE({prefix}cost_driver_key, '') = 'compute' "
            f"AND {usage} LIKE 'BoxUsage:%' "
            f"THEN SUBSTRING({usage}, LENGTH('BoxUsage:') + 1) "
            f"ELSE {usage} "
            "END"
        )
    # Tencent's console category is the product (`service_name`), not its billing cycle.
    # Preserve the detailed SKU only when the source omits that product category.
    return (
        "COALESCE("
        f"CASE WHEN {prefix}vendor = 'tencent' THEN {service} ELSE {readable_usage} END, "
        f"{sku}, '(no SKU)')"
    )


def _cost_driver_share_expr(table_alias: str) -> str:
    prefix = f"{table_alias}." if table_alias else ""
    key = f"COALESCE(NULLIF({prefix}cost_driver_key, ''), 'other')"
    branches = " ".join(
        f"WHEN {key} = '{driver_key}' THEN '{label}'"
        for driver_key, label in COST_DRIVER_LABELS.items()
        if driver_key != "other"
    )
    return (
        f"CASE {branches} "
        f"ELSE '{COST_DRIVER_LABELS['other']}' "
        "END"
    )


def _cost_stack_key(group_by: str, dimension_name: str, index: int) -> str:
    if group_by == "account" and dimension_name == "(no account)":
        return "account__no_account"
    if group_by == "repo" and dimension_name == "(no repo)":
        return "repo__no_repo"
    if group_by == "author" and dimension_name == "(unknown author)":
        return "author__unknown_author"
    if group_by == "owner" and dimension_name == "(no owner)":
        return "owner__no_owner"
    if group_by == "team" and dimension_name == "(no team)":
        return "team__no_team"
    if group_by == "target_branch" and dimension_name == "(no target branch)":
        return "target_branch__no_target_branch"
    if group_by == "service" and dimension_name == "(no service)":
        return "service__no_service"
    if group_by == "cost_driver" and dimension_name == "Other":
        return "cost_driver__other"
    if group_by == "project" and dimension_name == "(no project)":
        return "project__no_project"
    if group_by == "service_exec_id" and dimension_name == "(no service exec id)":
        return "service_exec_id__no_service_exec_id"
    return f"{group_by}__{index}"


def _cost_source_value(vendor: str, account_id: str) -> str:
    return f"{vendor}:{account_id}"


def _cost_source_label(vendor: str, account_id: str) -> str:
    return f"{vendor} / {account_id}"


def _bucket_starts(filters: CommonFilters, rows: list[dict[str, Any]]) -> list[str]:
    if filters.start_date and filters.end_date:
        if filters.granularity == "day":
            return _day_bucket_starts(filters.start_date, filters.end_date)
        if filters.granularity == "month":
            return _month_bucket_starts(filters.start_date, filters.end_date)
        return _week_bucket_starts(filters.start_date, filters.end_date)
    return sorted({str(row["bucket_start"]) for row in rows})


def _day_bucket_starts(start_date: date, end_date: date) -> list[str]:
    return [(start_date + timedelta(days=offset)).isoformat() for offset in range((end_date - start_date).days + 1)]


def _week_bucket_starts(start_date: date, end_date: date) -> list[str]:
    cursor = start_date - timedelta(days=start_date.weekday())
    buckets: list[str] = []
    while cursor <= end_date:
        buckets.append(cursor.isoformat())
        cursor += timedelta(days=7)
    return buckets


def _month_bucket_starts(start_date: date, end_date: date) -> list[str]:
    cursor = start_date.replace(day=1)
    end_bucket = end_date.replace(day=1)
    buckets: list[str] = []
    while cursor <= end_bucket:
        buckets.append(cursor.isoformat())
        if cursor.month == 12:
            cursor = cursor.replace(year=cursor.year + 1, month=1)
        else:
            cursor = cursor.replace(month=cursor.month + 1)
    return buckets


def _bucket_end(bucket_start: date, granularity: str) -> date:
    if granularity == "day":
        return bucket_start
    if granularity == "month":
        last_day = calendar.monthrange(bucket_start.year, bucket_start.month)[1]
        return bucket_start.replace(day=last_day)
    return bucket_start + timedelta(days=6)


def _resource_labels(row: Mapping[str, Any]) -> str:
    pairs = []
    seen_keys = set()
    for key, value in _resource_vendor_tag_pairs(row.get("vendor_tags_json")):
        pairs.append(f"{key}={value}")
        seen_keys.add(key)

    for key, label in (
        ("org_name", "org"),
        ("repo_name", "repo"),
        ("target_branch", "branch"),
        ("author_name", "author"),
        ("owner_mail", "owner_mail"),
    ):
        value = str(row[key] or "").strip()
        if value and label not in seen_keys:
            pairs.append(f"{label}={value}")
            seen_keys.add(label)
    return ", ".join(pairs)


def _resource_vendor_tag_pairs(value: Any) -> list[tuple[str, str]]:
    if value is None:
        return []

    raw_tags: Any
    if isinstance(value, Mapping):
        raw_tags = value
    else:
        text_value = str(value).strip()
        if not text_value:
            return []
        try:
            raw_tags = json.loads(text_value)
        except json.JSONDecodeError:
            return []

    if not isinstance(raw_tags, Mapping):
        return []

    pairs = []
    for raw_key in sorted(raw_tags):
        raw_value = raw_tags[raw_key]
        if raw_value is None:
            continue
        key = str(raw_key).strip()
        if not key:
            continue
        if isinstance(raw_value, (Mapping, list, tuple)):
            label_value = json.dumps(raw_value, ensure_ascii=False, sort_keys=True)
        else:
            label_value = str(raw_value).strip()
        if label_value:
            pairs.append((key, label_value))
    return pairs


def _money(value: Any) -> float:
    numeric = to_number(value)
    return round(float(numeric or 0), 2)


def _nullable_rate_pct(numerator: int | float, denominator: int | float) -> float | None:
    if not denominator:
        return None
    return round(float(numerator) * 100.0 / float(denominator), 2)


def _today() -> date:
    return datetime.now(UTC).date()


def _date_text(value: Any) -> str | None:
    parsed = _parse_date(value)
    return parsed.isoformat() if parsed else None


def _observed_days(
    first_value: Any,
    last_value: Any,
    *,
    window_start: date | None = None,
    window_end: date | None = None,
) -> int | None:
    first_seen = _parse_date(first_value)
    last_seen = _parse_date(last_value)
    if first_seen is None or last_seen is None:
        return None
    # If the resource touches either edge of the selected window, we only know a lower
    # bound for how long it existed. Show no duration rather than implying exact uptime.
    if (window_start and first_seen <= window_start) or (window_end and last_seen >= window_end):
        return None
    return max((last_seen - first_seen).days + 1, 1)


def _parse_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None
