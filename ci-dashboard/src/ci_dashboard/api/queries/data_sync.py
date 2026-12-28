"""Bounded, read-only business catalog and observed data progress for sync management."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from time import monotonic

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from ci_dashboard.api.queries.utilization import ACCOUNTS, BEIJING, utc_now
from ci_dashboard.common.config import get_settings
from ci_dashboard.common.cost_serving import current_enabled, serving_tables

VENDOR_NAMES = {"aws": "AWS", "gcp": "GCP", "azure": "Azure", "tencent": "Tencent", "alibaba": "Alibaba"}
STATIC_OBJECTS = (
    ("ci/builds", "CI", "CI builds"),
    ("ci/pr-events", "CI", "Pull request events"),
    ("ci/flaky-issues", "CI", "Flaky test issues"),
    ("ci/error-analysis", "CI", "CI error analysis"),
    ("roster", "Roster", "Teams and employees"),
)
SOURCE_BUDGET_SECONDS = 4
QUERY_TIMEOUT_MS = 1800


def _read(engine: Engine, sql: str, params: dict, deadline: float) -> list[dict]:
    remaining_ms = int((deadline - monotonic()) * 1000)
    if remaining_ms <= 0:
        raise TimeoutError("data sync query budget exhausted")
    with engine.connect() as connection:
        # shortcut: checkout uses shared engine timeouts; tighten centrally if cold reads exceed this budget.
        remaining_ms = int((deadline - monotonic()) * 1000)
        if remaining_ms <= 0:
            raise TimeoutError("data sync query budget exhausted")
        timeout_ms = min(QUERY_TIMEOUT_MS, remaining_ms)
        sql = sql.replace("SELECT", f"SELECT /*+ MAX_EXECUTION_TIME({timeout_ms}) */", 1)
        return [dict(row) for row in connection.execute(text(sql), params).mappings()]


def _cost_sources(engine: Engine, deadline: float) -> list[dict]:
    # Same active business scope as list_cost_sources, with the raw purpose needed here.
    return _read(engine, """
        SELECT vendor, account_id, display_name, purpose FROM cost_sources
        WHERE is_active = :active ORDER BY vendor, account_id
    """, {"active": 1}, deadline)


def _catalog_row(key: str, module: str, name: str, account_id="", vendor="", purpose="") -> dict:
    return {"key": key, "module": module, "name": name, "accountId": account_id,
            "vendor": VENDOR_NAMES.get(vendor, vendor), "purpose": purpose or ""}


def get_catalog(engine: Engine) -> tuple[list[dict], bool]:
    deadline = monotonic() + SOURCE_BUDGET_SECONDS
    partial = get_settings().cost_maintenance
    try:
        sources = [] if partial else _cost_sources(engine, deadline)
    except (SQLAlchemyError, TimeoutError):
        sources, partial = [], True
    metadata = {(str(row["vendor"]), str(row["account_id"])): row for row in sources}
    rows = [
        _catalog_row(f"cost/{vendor}/{account}", "Cloud Cost",
                     str(source["display_name"] or account), account, vendor, source["purpose"])
        for (vendor, account), source in metadata.items()
    ]
    for account, config in ACCOUNTS.items():
        vendor = config["vendor"]
        source = metadata.get((vendor, account), {})
        rows.append(_catalog_row(
            f"utilization/{vendor}/{account}", "Cloud Utilization",
            str(source.get("display_name") or config["label"]), account, vendor,
            source.get("purpose"),
        ))
    rows.extend(_catalog_row(*item) for item in STATIC_OBJECTS)
    return rows, partial


def _progress_queries(sources: list[dict], sqlite: bool, today: date) -> tuple[dict, dict]:
    groups: dict[str, list[str]] = {}
    params = {}

    def add(stage, key, table, index, condition, values, has_data="1"):
        number = sum(map(len, groups.values()))
        bound = {name: f"{name}_{number}" for name in values}
        params.update({bound[name]: value for name, value in values.items()})
        params.update({f"stage_{number}": stage, f"key_{number}": key})
        for name, parameter in bound.items():
            condition = condition.replace(f":{name}", f":{parameter}")
        hint = "" if sqlite else f" USE INDEX({index})"
        query = (f"SELECT :stage_{number} AS stage, :key_{number} AS acct, usage_date, "
                 f"{has_data} AS has_data FROM {table}{hint} WHERE {condition} "
                 "ORDER BY usage_date DESC LIMIT 1")
        # SQLite needs a derived table around each ordered/limited UNION branch.
        branch = f"SELECT * FROM ({query}) AS latest_{number}" if sqlite else f"({query})"
        groups.setdefault("machine" if stage == "machine" else "cost", []).append(branch)

    if sources:
        current = current_enabled()
        publication = serving_tables()[1]
        for source in sources:
            vendor, account = str(source["vendor"]), str(source["account_id"])
            key = f"cost/{vendor}/{account}"
            where = "vendor=:vendor AND account_id=:account"
            values = {"vendor": vendor, "account": account}
            for stage, table, index in (
                ("summaryDate", "cost_bq_export_summary_daily", "idx_cost_summary_source_day_hash"),
                ("attributionDate", "cost_attribution_daily", "idx_cost_attribution_source_date_employee"),
            ):
                add(stage, key, table, index, where, values)
            add("publicationDate", key, publication, "PRIMARY",
                where if current else "basis_key=:basis AND " + where,
                values if current else {**values, "basis": "native"},
                "output_row_count > 0" if current else "source_row_count > 0")
    for account, config in ACCOUNTS.items():
        vendor = config["vendor"]
        valid = {"aws": " AND cpu_peak_percent IS NOT NULL",
                 "azure": " AND (cpu_peak_percent IS NOT NULL OR memory_peak_percent IS NOT NULL)"}.get(vendor, "")
        add("machine", f"utilization/{vendor}/{account}", "machine_utilization_daily",
            "ix_machine_utilization_date", "account_id=:account AND usage_date BETWEEN :first AND :end" + valid,
            {"account": account, "first": (today - timedelta(days=29)).isoformat(), "end": today.isoformat()})
    return groups, params


def _batch_read(engine: Engine, branches: list[str], params: dict, deadline: float) -> list[dict]:
    return _read(engine, "SELECT stage, acct, usage_date, has_data FROM (" +
                 " UNION ALL ".join(branches) + ") AS latest", params, deadline)


def _day(value) -> str | None:
    return str(value)[:10] if value is not None else None


def _timestamp(value) -> str | None:
    if value is None:
        return None
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def get_progress(engine: Engine) -> tuple[list[dict], bool]:
    deadline = monotonic() + SOURCE_BUDGET_SECONDS
    partial = get_settings().cost_maintenance
    available = False
    try:
        sources = [] if partial else _cost_sources(engine, deadline)
    except (SQLAlchemyError, TimeoutError):
        sources, partial = [], True
    rows = {f"cost/{source['vendor']}/{source['account_id']}": {
        "key": f"cost/{source['vendor']}/{source['account_id']}", "updatedThrough": None,
        "summaryDate": None, "attributionDate": None, "publicationDate": None,
    } for source in sources}
    for account, config in ACCOUNTS.items():
        key = f"utilization/{config['vendor']}/{account}"
        rows[key] = {"key": key, "updatedThrough": None}
    # Logical CI cursors and last execution times are not reliable business data dates.
    rows.update({key: {"key": key, "updatedThrough": None} for key, _, _ in STATIC_OBJECTS})
    today = utc_now().astimezone(BEIJING).date()
    try:
        groups, params = _progress_queries(sources, engine.dialect.name == "sqlite", today)
    except ValueError:
        partial = True
        groups, params = _progress_queries([], engine.dialect.name == "sqlite", today)
    observations = []
    for group in groups.values():
        try:
            observations.extend(_batch_read(engine, group, params, deadline))
            available = True
        except (SQLAlchemyError, TimeoutError):
            partial = True
    for observation in observations:
        row = rows[observation["acct"]]
        day = _day(observation["usage_date"]) if observation["has_data"] else None
        stage = observation["stage"]
        row["updatedThrough" if stage == "machine" else stage] = day
        if stage == "attributionDate":
            row["updatedThrough"] = day
    roster = rows["roster"]
    for table, field in (("roster_employees", "employeesLastSeenAt"), ("roster_groups", "groupsLastSeenAt")):
        roster[field] = None
        try:
            result = _read(engine, f"SELECT MAX(last_seen_at) AS observed FROM {table}", {}, deadline)
            roster[field] = _timestamp(result[0]["observed"])
            available = True
        except (SQLAlchemyError, TimeoutError, ValueError):
            partial = True
    if roster["employeesLastSeenAt"] and roster["groupsLastSeenAt"]:
        roster["updatedThrough"] = min(roster["employeesLastSeenAt"], roster["groupsLastSeenAt"])
    if not available:
        raise RuntimeError("data sync progress unavailable") from None
    return list(rows.values()), partial
