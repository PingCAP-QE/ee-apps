"""Read-only V3 machine observations and bounded, label-based workload statistics."""

from __future__ import annotations

import json
import math
import os
import re
from datetime import UTC, date, datetime, timedelta
from sys import float_info
from zoneinfo import ZoneInfo

from sqlalchemy import DateTime, bindparam, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from ci_dashboard.common.config import get_settings

VENDOR = "tencent"
ACCOUNT_ID = "100050658403"
STATE_KEY = f"utilization:{VENDOR}:{ACCOUNT_ID}"
AWS_ACCOUNT_ID = "946646677266"
AWS_STATE_KEY = f"utilization:aws-ec2:{AWS_ACCOUNT_ID}"
AZURE_ACCOUNT_ID = "aaa5414d-7537-4e24-99bd-a7a841221810"
AZURE_STATE_KEY = f"utilization:azure:{AZURE_ACCOUNT_ID}"
ACCOUNTS = {
    ACCOUNT_ID: {"vendor": VENDOR, "label": "Tencent CICD", "classes": ("cvm", "tke_native")},
    AWS_ACCOUNT_ID: {"vendor": "aws", "label": "AWS qa-infra-dev", "classes": ("ec2",)},
    AZURE_ACCOUNT_ID: {"vendor": "azure", "label": "Azure Dev", "classes": ("azure_vm", "azure_vmss")},
}
BEIJING = ZoneInfo("Asia/Shanghai")
IDENTITY_KEYS = {
    "author", "owner", "email", "user", "username", "employee", "employeeid",
    "poduid", "podname", "buildid", "buildnumber", "runid", "executionid",
    "testexecutionid", "jobuid", "jobrunid",
}


def _label_key(key):
    return (isinstance(key, str) and bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,62}", key))
            and re.sub(r"[._-]", "", key.lower()) not in IDENTITY_KEYS)


METRICS = ("cpu", "memory")
MACHINE_FIELDS = ("percent_sum", "sample_minutes", "peak_percent")
WORKLOAD_FIELDS = ("used", "requested", "matched_pod_minutes")
WORKLOAD_STATS = ("expected_pod_minutes",) + tuple(
    f"{metric}_{field}" for metric in METRICS for field in WORKLOAD_FIELDS
)
WORKLOAD_ROW_LIMIT = 10_000
# Both accounts can have more than 5,000 distinct machines in a 30-day window.
MACHINE_REPORT_LIMIT = 10_000
AWS_MACHINE_REPORT_LIMIT = 10_000
MACHINE_REPORT_DEFAULT_DAYS = 30
MACHINE_REPORT_MAX_DAYS = 31
MACHINE_IDENTITY = ("region", "cluster_id", "machine_id")


def is_enabled() -> bool:
    return os.environ.get("CI_DASHBOARD_UTILIZATION_ENABLED", "false").strip().lower() == "true"


def utc_now() -> datetime:
    return datetime.now(UTC)


def _machine_window_start(today: date) -> date:
    return today - timedelta(days=364)


def _workload_window_start(today: date) -> date:
    return today - timedelta(days=today.weekday() + 7)


def date_range(
    start: date | None, end: date | None, *, kind: str = "machine", now: datetime | None = None
) -> tuple[date, date]:
    today = (now or utc_now()).astimezone(BEIJING).date()
    if (start is None) != (end is None):
        raise ValueError("start_date and end_date must be supplied together")
    if start is None:
        start, end = _workload_window_start(today), today
    if start < date(1970, 1, 1) or start > end or end > today:
        raise ValueError("dates must be ordered, between 1970-01-01 and today in Asia/Shanghai")
    if kind == "machine" and start < _machine_window_start(today):
        raise ValueError("machine dates must be within the last 365 Beijing days, including today")
    if kind == "workload" and start < _workload_window_start(today):
        raise ValueError("workloads retain only the current and previous Beijing week")
    return start, end


def _account(account_id: str) -> dict:
    if account_id not in ACCOUNTS:
        raise ValueError("unsupported utilization account")
    return ACCOUNTS[account_id]


def _base(account_id: str = ACCOUNT_ID) -> dict:
    return {
        "enabled": is_enabled(), "version": 3, "vendor": _account(account_id)["vendor"],
        "account_id": account_id, "timezone": BEIJING.key,
        **({"statistic_basis": "provider_daily", "duration_basis": "billed_compute_approx",
            "population_basis": "billing_candidates"} if account_id == AZURE_ACCOUNT_ID else {}),
    }


def unavailable(reason: str, account_id: str = ACCOUNT_ID) -> dict:
    return {**_base(account_id), "available": False, "configured": None, "reason": reason, "items": []}


def _failure_reason(error: SQLAlchemyError) -> str:
    missing = any(word in str(error).lower() for word in (
        "no such table", "doesn't exist", "unknown column", "no such column",
    ))
    return "missing_schema" if missing else "database_unavailable"


def _failure(error: SQLAlchemyError, account_id: str) -> dict:
    return unavailable(_failure_reason(error), account_id)


def _json(value):
    try:
        return json.loads(value) if isinstance(value, str) else value
    except (ValueError, TypeError):
        return None


def _iso(value):
    if value is None:
        return None
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.replace(tzinfo=UTC).isoformat() if parsed.tzinfo is None else parsed.isoformat()


def _state(connection, account_id: str) -> dict:
    value = _json(connection.execute(
        text("SELECT watermark_json FROM cost_job_state WHERE job_name=:key"),
        {"key": AZURE_STATE_KEY if account_id == AZURE_ACCOUNT_ID else
            AWS_STATE_KEY if account_id == AWS_ACCOUNT_ID else STATE_KEY},
    ).scalar_one_or_none())
    return value if isinstance(value, dict) else {}


def _configured(state: dict, account_id: str) -> bool:
    if account_id == AZURE_ACCOUNT_ID:
        return state.get("provider_contract") == "azure-vm-native-daily-v1"
    if account_id == AWS_ACCOUNT_ID:
        # The EC2 publisher records successful day checkpoints, not a Tencent V3 contract.
        return bool(state)
    scope = state.get("scope")
    return bool(state.get("version") == 3 and isinstance(state.get("contracts"), dict)
                and state["contracts"] and isinstance(scope, dict)
                and scope.get("account_id") == ACCOUNT_ID)


def _pod_stop_at(state: dict) -> datetime | None:
    value = state.get("pod_stop_at")
    if not isinstance(value, str):
        return None
    try:
        stop = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stop if stop.utcoffset() == timedelta(0) else None


def _workload_history(connection, start: date, end: date) -> bool:
    return connection.execute(text(
        "SELECT 1 FROM workload_utilization_daily WHERE account_id=:account "
        "AND usage_date BETWEEN :start AND :end LIMIT 1"
    ), {"account": ACCOUNT_ID, "start": start.isoformat(), "end": end.isoformat()}).scalar() == 1


def _valid_number(value):
    if not math.isfinite(value) or value < 0:
        raise ValueError("invalid metric")
    return value


def _machine_stats(row, metric):
    total = _valid_number(row[f"{metric}_percent_sum"])
    count = row[f"{metric}_sample_minutes"]
    peak = row[f"{metric}_peak_percent"]
    # Tencent's native daily point is an average, with no minute count or peak.
    if count == -1 and peak is None and total <= 100:
        return total, None, None
    count = _valid_number(count)
    if peak is not None:
        _valid_number(peak)
    if (peak is None) != (count == 0) or (not count and total):
        raise ValueError("invalid machine observation")
    return total, count, peak


def _machine_metric(total, count, peak, *, daily_average=False):
    return {"avg": total if daily_average or count is None else total / count if count else None,
            "peak": peak, "sample_minutes": count}


def _native_interval_metric(avg, days):
    return {"avg": avg, "peak": None, "sample_minutes": None, "valid_days": days}


def _tencent_daily_mean_sql(metric):
    total, minutes = f"{metric}_percent_sum", f"{metric}_sample_minutes"
    return f"CASE WHEN {minutes} = -1 THEN {total} ELSE {total} / NULLIF({minutes}, 0) END"


TENCENT_NATIVE_DAY = "(cpu_sample_minutes = -1 OR memory_sample_minutes = -1)"


def _workload_metrics(stats):
    expected = stats["expected_pod_minutes"]
    result = {}
    for metric in METRICS:
        used, requested, matched = (stats[f"{metric}_{field}"] for field in WORKLOAD_FIELDS)
        result[metric] = {
            "avg": _valid_number(100 * (used / requested)) if requested else None,
            "coverage": matched / expected if expected else None,
        }
    return result


def _ec2_billed_minutes(value):
    if value is not None and (type(value) is not int or not 0 <= value <= 1440):
        raise ValueError("invalid billing observation minutes")
    return value or None


def _ec2_metrics(total=None, peak=None, days=0, *, minutes=None) -> dict:
    cpu = _machine_metric(total / days if days else None, minutes, peak, daily_average=True)
    return {"cpu": {**cpu, "observed_days": days},
            "memory": _machine_metric(None, None, None)}


def _ec2_daily_cpu(row) -> tuple[float, float | None]:
    avg, cpu_minutes, peak = (row[f"cpu_{field}"] for field in MACHINE_FIELDS)
    mem_total, mem_minutes, mem_peak = (row[f"memory_{field}"] for field in MACHINE_FIELDS)
    _ec2_billed_minutes(cpu_minutes)
    if (row["resource_class"] != "ec2" or row["cluster_id"] != ""
            or mem_total != 0 or mem_minutes != 0 or mem_peak is not None
            or not (avg == 0 if peak is None else 0 <= avg <= peak + 1e-9 and 0 <= peak <= 100)):
        raise ValueError("invalid EC2 daily statistics")
    return avg, peak


def _azure_identity_valid(row) -> bool:
    machine = row["machine_id"]
    resource = {"azure_vm": r"virtualmachines/[a-z0-9_.()-]+",
                "azure_vmss": r"virtualmachinescalesets/[a-z0-9_.()-]+/virtualmachines/(0|[1-9][0-9]*)"}.get(row["resource_class"])
    return bool(isinstance(machine, str) and machine == machine.lower() and len(machine) <= 255
                and row["region"] in {"westus3", "japaneast"} and row["cluster_id"] == "" and resource and re.fullmatch(
                    rf"/subscriptions/{AZURE_ACCOUNT_ID}/resourcegroups/[a-z0-9_.()-]+/providers/microsoft\.compute/{resource}",
                    machine))


def _azure_daily_metrics(row) -> dict:
    if (not _azure_identity_valid(row) or type(row["cpu_sample_minutes"]) is not int
            or row["cpu_sample_minutes"] != row["memory_sample_minutes"]):
        raise ValueError("invalid Azure machine identity or duration")
    minutes = _ec2_billed_minutes(row["cpu_sample_minutes"])
    metrics = {}
    for metric in METRICS:
        avg, _, peak = (row[f"{metric}_{field}"] for field in MACHINE_FIELDS)
        if not (avg == 0 if peak is None else 0 <= avg <= peak + 1e-9 and 0 <= peak <= 100):
            raise ValueError("invalid Azure daily statistics")
        metrics[metric] = {**_machine_metric(avg if peak is not None else None, minutes, peak,
                                            daily_average=True), "observed_days": int(peak is not None)}
    return metrics


def _machine_interval_summary(rows, max_days: int, account_id: str) -> dict | None:
    if not rows:
        return None
    keys = ("region", "cluster_id", "machine_id")
    identity = {key: rows[0][key] for key in keys}
    if len(rows) > max_days or any(
        row[key] != identity[key] for row in rows for key in keys
    ):
        return {"reason": "ambiguous_machine"}
    try:
        if account_id == AZURE_ACCOUNT_ID:
            daily = [_azure_daily_metrics(row) for row in rows]
            minutes = [day["cpu"]["sample_minutes"] for day in daily]
            duration = sum(minutes) if len(rows) == max_days and all(value is not None for value in minutes) else None
            metrics = {}
            for metric in METRICS:
                observed = [day[metric] for day in daily if day[metric]["avg"] is not None]
                metrics[metric] = {
                    **_machine_metric(math.fsum(value["avg"] for value in observed) / len(observed)
                                      if observed else None, duration,
                                      max((value["peak"] for value in observed), default=None), daily_average=True),
                    "observed_days": len(observed),
                }
        elif account_id == AWS_ACCOUNT_ID:
            observed = [(avg, peak) for avg, peak in map(_ec2_daily_cpu, rows) if peak is not None]
            metrics = _ec2_metrics(math.fsum(avg for avg, _ in observed),
                                   max((peak for _, peak in observed), default=None), len(observed))
        else:
            metrics = {}
            native = any(row[f"{metric}_sample_minutes"] == -1 for row in rows for metric in METRICS)
            for metric in METRICS:
                stats = [_machine_stats(row, metric) for row in rows]
                if native:
                    daily = [avg for stat in stats if (avg := _machine_metric(*stat)["avg"]) is not None]
                    metrics[metric] = _native_interval_metric(math.fsum(daily) / len(daily) if daily else None, len(daily))
                else:
                    totals, counts, peaks = zip(*stats, strict=True)
                    metrics[metric] = _machine_metric(
                        math.fsum(totals), sum(counts), max((peak for peak in peaks if peak is not None), default=None),
                    )
    except (ValueError, TypeError, OverflowError):
        return {"reason": "invalid_data"}
    return {**identity, "account_id": account_id, "days_with_facts": len(rows), "metrics": metrics}


def _workload_partial(connection, start: date, end: date, now: datetime, stop: datetime | None) -> bool:
    def utc_day(day):
        return datetime.combine(day, datetime.min.time(), BEIJING).astimezone(UTC)

    range_start = utc_day(start)
    range_end = min(utc_day(end + timedelta(days=1)), now, stop or now).replace(second=0, microsecond=0)
    if range_end <= range_start:
        return False
    one_minute = timedelta(minutes=1)
    # Match collection's ceil(planned_until) / floor(observed_until) interval.
    # A tail must contain at least one whole confirmed minute in the selected range.
    if connection.dialect.name == "sqlite":
        last_confirmed_minute = "datetime(substr(observed_until,1,16),'-1 minute') || '.000000'"
    else:
        last_confirmed_minute = "TIMESTAMPADD(MINUTE,-1,DATE_FORMAT(observed_until,'%Y-%m-%d %H:%i:00'))"
    # Registered tasks are whole-minute, single-day windows; a valid pre-stop
    # task must be wholly in bounds. Unplanned tails can be clipped at the stop.
    task_bounds = ("window_start>=:range_start AND window_end<=:range_end" if stop is not None
                   else "window_start<:range_end AND window_end>:range_start")
    # Account/date-level evidence also applies conservatively to label filters.
    query = text(f"""
        SELECT EXISTS (
            SELECT 1 FROM utilization_task WHERE account_id=:account AND kind='pod'
            AND status IN ('pending','running','retry') AND {task_bounds}
        ) OR EXISTS (
            SELECT 1 FROM pod_utilization_context WHERE account_id=:account
            AND planned_until<=:last_start AND observed_until>=:first_end
            AND planned_until<=({last_confirmed_minute})
        )
    """)
    bounds = {"range_start": range_start, "range_end": range_end,
              "last_start": range_end - one_minute, "first_end": range_start + one_minute}
    query = query.bindparams(*(bindparam(key, type_=DateTime) for key in bounds))
    return bool(connection.execute(query, {"account": ACCOUNT_ID, **{
        key: value.replace(tzinfo=None) for key, value in bounds.items()
    }}).scalar_one())


def _review_predicates(account_id: str) -> tuple[str, str]:
    if account_id == AZURE_ACCOUNT_ID:
        return "cpu_peak_percent >= 0 AND memory_peak_percent >= 0", "FALSE"
    measured, low = "cpu_peak_percent >= 0", "cpu_peak_percent < 1"
    if account_id == AWS_ACCOUNT_ID:
        return measured, low
    measured += " AND memory_peak_percent >= 0 AND cpu_sample_minutes > 0 AND memory_sample_minutes > 0"
    low += " AND memory_peak_percent < 10"
    for metric, threshold in (("cpu", 1), ("memory", 10)):
        low += f" AND ({_tencent_daily_mean_sql(metric)}) < {threshold}"
    return measured, low


def _review_summary(connection, where: str, params: dict, selected_days: int, measured: str, low: str) -> dict:
    # Count the original scope, including unmeasured machines, before focus filtering or pagination.
    scoped = f"FROM machine_utilization_daily WHERE {where}"
    flagged = f"CASE WHEN {measured} AND {low} THEN 1 ELSE 0 END"
    result = connection.execute(text(f"""
        SELECT COUNT(*) AS total_machines, COUNT(CASE WHEN flagged=1 THEN 1 END) AS machines FROM (
            SELECT MAX({flagged}) AS flagged {scoped} GROUP BY {','.join(MACHINE_IDENTITY)}
        ) AS identities
    """), params).mappings().one()
    daily = [dict(row, usage_date=str(row["usage_date"])[:10]) for row in connection.execute(text(f"""
        SELECT usage_date, COUNT(*) AS total_machines,
            COUNT(CASE WHEN {measured} AND {low} THEN 1 END) AS flagged_machines,
            COUNT(CASE WHEN {measured} THEN 1 END) AS assessable_machines
        {scoped} GROUP BY usage_date ORDER BY usage_date
    """), params).mappings()]
    recorded_days = len(daily)
    machine_days = sum(row["flagged_machines"] for row in daily)
    total_machine_days = sum(row["total_machines"] for row in daily)
    return {
        **result, "selected_days": selected_days, "recorded_days": recorded_days,
        "assessable_days": sum(row["assessable_machines"] > 0 for row in daily),
        "assessable_machine_days": sum(row["assessable_machines"] for row in daily),
        "machine_days": machine_days, "total_machine_days": total_machine_days,
        "avg_machines_per_day": machine_days / recorded_days if recorded_days else None,
        "avg_total_machines_per_day": total_machine_days / recorded_days if recorded_days else None,
        "daily_counts": daily,
    }


def get_daily(
    engine: Engine | None, *, start_date: date | None = None, end_date: date | None = None,
    kind: str = "machine", machine_id: str | None = None, region: str | None = None,
    cluster_id: str | None = None, resource_class: str | None = None, label_key: str | None = None,
    label_value: str | None = None, group_by: str | None = None,
    page: int = 1, page_size: int = 50, now: datetime | None = None, account_id: str = ACCOUNT_ID,
    sort_by: str | None = None, sort_direction: str | None = None,
    include_review_summary: bool = False, focus_only: bool = False,
) -> dict:
    account = _account(account_id)
    if account_id == AZURE_ACCOUNT_ID and (include_review_summary or focus_only):
        raise ValueError("Azure screening and focus rules are not defined")
    if kind not in {"machine", "workload"} or not 1 <= page <= 1000 or not 1 <= page_size <= 100:
        raise ValueError("invalid kind or pagination (page 1..1000, page_size 1..100)")
    if sort_by is not None and (kind != "machine" or sort_by not in {"cpu_avg", "cpu_peak"}):
        raise ValueError("only machine CPU averages or peaks can be sorted")
    if sort_direction is not None and (sort_by is None or sort_direction not in {"asc", "desc"}):
        raise ValueError("sort_direction requires a sort_by and must be asc or desc")
    if (include_review_summary or focus_only) and kind != "machine":
        raise ValueError("review summary and focus filtering apply only to machines")
    now = (now or utc_now()).astimezone(UTC)
    start, end = date_range(start_date, end_date, kind=kind, now=now)
    max_days = (end - start).days + 1
    if include_review_summary and max_days > MACHINE_REPORT_MAX_DAYS:
        raise ValueError("review summaries can include at most 31 Beijing days")
    if label_key is not None and not _label_key(label_key):
        raise ValueError("unsupported business label key")
    if group_by is not None and not _label_key(group_by):
        raise ValueError("unsupported business group_by label")
    if (label_key is None) != (label_value is None):
        raise ValueError("label_key and label_value must be supplied together")
    if kind == "machine" and any(value is not None for value in (label_key, label_value, group_by)):
        raise ValueError("business labels apply only to workloads")
    machine_filters = {"machine_id": machine_id, "region": region, "cluster_id": cluster_id,
                       "resource_class": resource_class}
    if kind == "workload" and any(value is not None for value in machine_filters.values()):
        raise ValueError("machine filters apply only to machines")
    if resource_class is not None and resource_class not in account["classes"]:
        raise ValueError("unsupported machine resource class for this account")
    if any(value is not None and len(value) > 512 for value in (machine_id, region, cluster_id, label_value)):
        raise ValueError("filter exceeds 512 characters")
    if not is_enabled():
        return unavailable("disabled", account_id)
    if engine is None:
        return unavailable("database_unavailable", account_id)
    params = {
        "account": account_id, "start": start.isoformat(), "end": end.isoformat(),
        "limit": page_size + 1 if kind == "machine" else WORKLOAD_ROW_LIMIT + 1,
        "offset": (page - 1) * page_size,
    }
    clauses = ["account_id=:account", "usage_date BETWEEN :start AND :end"]
    for key, value in machine_filters.items():
        if value is not None:
            clauses.append(f"{key}=:{key}")  # Column names are fixed, never user input.
            params[key] = value
    if kind == "workload":
        if label_key is not None:
            extract = "JSON_EXTRACT(labels_json,:label_path)"
            if engine.dialect.name != "sqlite":
                extract = f"JSON_UNQUOTE({extract})"
            clauses.append(f"{extract}=:label_value")
            params.update(label_path=f'$."{label_key}"', label_value=label_value)
        columns = "labels_json," + ",".join(WORKLOAD_STATS)
        table, order = "workload_utilization_daily", "usage_date,group_key"
    else:
        columns = "usage_date,region,cluster_id,machine_id,resource_class," + ",".join(
            f"{metric}_{field}" for metric in METRICS for field in MACHINE_FIELDS
        )
        measured, low = _review_predicates(account_id)
        focus = f"{measured} AND {low} AND cpu_sample_minutes > 120"
        if account_id != AWS_ACCOUNT_ID:
            focus += " AND memory_sample_minutes > 120"
        columns += (f", CASE WHEN {measured} AND {low} THEN 1 ELSE 0 END AS review_candidate"
                    f", CASE WHEN {focus} THEN 1 ELSE 0 END AS focus_candidate")
        table, order = "machine_utilization_daily", "usage_date DESC,region,cluster_id,machine_id"
        if sort_by is not None:
            cpu_avg = ("CASE WHEN cpu_peak_percent IS NOT NULL THEN cpu_percent_sum END"
                       if account_id in {AWS_ACCOUNT_ID, AZURE_ACCOUNT_ID} else _tencent_daily_mean_sql("cpu"))
            metric = cpu_avg if sort_by == "cpu_avg" else "cpu_peak_percent"
            direction = "ASC" if sort_direction == "asc" else "DESC"
            # Keep unmeasured rows after observed zero and use the stable identity order for ties.
            order = f"({metric}) IS NULL ASC, ({metric}) {direction}, {order}"
    where = " AND ".join(clauses)
    select = text(
        f"SELECT {columns} FROM {table} WHERE {where} ORDER BY {order} LIMIT :limit"
        + (" OFFSET :offset" if kind == "machine" else "")
    )
    detail_select = text(
        f"SELECT {columns} FROM {table} WHERE {where} AND {focus} ORDER BY {order} LIMIT :limit OFFSET :offset"
    ) if focus_only else select
    interval_rows, partial, review_summary = None, False, None
    try:
        with engine.connect() as connection:
            state = _state(connection, account_id)
            if not _configured(state, account_id):
                return {**unavailable("unconfigured", account_id), "configured": False}
            if kind == "workload":
                if account_id in {AWS_ACCOUNT_ID, AZURE_ACCOUNT_ID}:
                    return {**unavailable("pod_collection_disabled", account_id), "configured": True}
                pod_enabled = state.get("pod_collection_enabled") is True
                stop = None if pod_enabled else _pod_stop_at(state)
                if not pod_enabled:
                    if stop is None:
                        return {**unavailable("pod_collection_disabled"), "configured": True}
                    # Check before reading facts so concurrent settlement can
                    # leave a conservative warning, not hide the workload.
                    partial = _workload_partial(connection, start, end, now, stop)
                    if not partial:
                        today = now.astimezone(BEIJING).date()
                        retained_start = _workload_window_start(today)
                        # Other dates can keep workloads available without
                        # marking the selected range partial.
                        draining_elsewhere = (start, end) != (retained_start, today) and _workload_partial(
                            connection, retained_start, today, now, stop,
                        )
                        if not draining_elsewhere and not _workload_history(connection, retained_start, today):
                            return {**unavailable("pod_collection_disabled"), "configured": True}
                approved = state["scope"].get("labels") or []
                if any(key is not None and key not in approved for key in (label_key, group_by)):
                    raise ValueError("business label is not enabled in the collection scope")
                if pod_enabled:
                    partial = _workload_partial(connection, start, end, now, None)
            if kind == "machine" and machine_id:
                # A physical identity has at most one fact per day. Read one extra to detect
                # overflow; reuse the same snapshot for day detail whenever a summary is possible.
                interval_rows = connection.execute(
                    select, {**params, "limit": max_days + 1, "offset": 0},
                ).mappings().all()
            if interval_rows is not None and len(interval_rows) <= max_days:
                offset = params["offset"]
                matching = [row for row in interval_rows if not focus_only or row["focus_candidate"]]
                rows = matching[offset:offset + params["limit"]]
            else:
                rows = connection.execute(detail_select, params).mappings().all()
            if kind == "machine" and include_review_summary and page == 1:
                review_summary = _review_summary(connection, where, params, max_days, measured, low)
    except SQLAlchemyError as error:
        return _failure(error, account_id)
    if kind == "workload" and len(rows) > WORKLOAD_ROW_LIMIT:
        return {**unavailable("query_too_large"), "row_limit": WORKLOAD_ROW_LIMIT}
    try:
        if kind == "machine":
            items = []
            for row in rows[:page_size]:
                item = {key: row[key] for key in (
                    "region", "cluster_id", "machine_id", "resource_class",
                )}
                if account_id == AZURE_ACCOUNT_ID:
                    metrics = _azure_daily_metrics(row)
                elif account_id == AWS_ACCOUNT_ID:
                    avg, peak = _ec2_daily_cpu(row)
                    metrics = _ec2_metrics(avg, peak, int(peak is not None),
                                           minutes=_ec2_billed_minutes(row["cpu_sample_minutes"]))
                else:
                    metrics = {metric: _machine_metric(*_machine_stats(row, metric)) for metric in METRICS}
                item.update(account_id=account_id, usage_date=str(row["usage_date"])[:10], metrics=metrics,
                            review_candidate=bool(row["review_candidate"]),
                            focus_candidate=bool(row["focus_candidate"]))
                items.append(item)
            has_more = len(rows) > page_size
        else:
            # ponytail: <=10,000 selected label-set rows; fail closed above, no rollup tables.
            groups = {}
            for row in rows:
                labels = _json(row["labels_json"])
                if not isinstance(labels, dict):
                    raise ValueError("invalid stored labels")
                value = labels.get(group_by) if group_by else None
                if value is not None and not isinstance(value, str):
                    raise ValueError("invalid stored label value")
                expected = row["expected_pod_minutes"]
                if any(row[f"{metric}_matched_pod_minutes"] > expected for metric in METRICS):
                    raise ValueError("matched Pod minutes exceed expected Pod minutes")
                group = groups.setdefault(value, {})
                for key in WORKLOAD_STATS:
                    group[key] = _valid_number(group.get(key, 0) + _valid_number(row[key]))
            ordered = sorted(groups, key=lambda value: (value is not None, value or ""))
            summaries = [{"group_value": value, "metrics": _workload_metrics(groups[value])} for value in ordered]
            offset = params["offset"]
            items = summaries[offset:offset + page_size]
            has_more = len(summaries) > offset + page_size
    except (ValueError, TypeError, OverflowError):
        return unavailable("invalid_data", account_id)
    interval_summary = _machine_interval_summary(interval_rows, max_days, account_id)
    return {
        **_base(account_id), "available": True, "configured": True, "kind": kind,
        **({"interval_summary": interval_summary} if interval_summary is not None else {}),
        **({"review_summary": review_summary} if review_summary is not None else {}),
        **({"partial": partial} if kind == "workload" else {}),
        "start_date": start.isoformat(), "end_date": end.isoformat(), "group_by": group_by,
        "page": page, "page_size": page_size, "has_more": has_more, "items": items,
    }


def get_machine_metadata(
    engine: Engine | None, *, account_id: str, usage_date: date, machine_id: str,
    region: str, cluster_id: str = "", now: datetime | None = None,
) -> dict:
    vendor = _account(account_id)["vendor"]
    date_range(usage_date, usage_date, now=now)
    if vendor == "aws" and get_settings().cost_maintenance:
        return unavailable("maintenance", account_id)
    if not is_enabled():
        return unavailable("disabled", account_id)
    if engine is None:
        return unavailable("database_unavailable", account_id)
    params = {"account": account_id, "day": usage_date.isoformat(), "machine": machine_id,
              "region": region, "cluster": cluster_id}
    try:
        with engine.connect() as connection:
            if not _configured(_state(connection, account_id), account_id):
                return unavailable("unconfigured", account_id)
            fact = connection.execute(text("""
                SELECT resource_class FROM machine_utilization_daily WHERE account_id=:account AND usage_date=:day
                AND machine_id=:machine AND region=:region AND cluster_id=:cluster
            """), params).scalar_one_or_none()
            if fact not in _account(account_id)["classes"]:
                return unavailable("machine_not_found", account_id)
            # Billing keys do not always carry the region; don't assign an ambiguous ID's tags.
            other = connection.execute(text("""
                SELECT 1 FROM machine_utilization_daily WHERE account_id=:account AND usage_date=:day
                AND machine_id=:machine AND cluster_id=:cluster AND region<>:region LIMIT 1
            """), params).scalar()
            if other:
                return unavailable("ambiguous_machine", account_id)
            if vendor == VENDOR:
                billing_id = f"{cluster_id}_{machine_id}" if fact == "tke_native" else machine_id
                query = text("""
                    SELECT DISTINCT vendor_tags_json FROM cost_bq_export_summary_daily
                    WHERE vendor='tencent' AND account_id=:account AND usage_date=:day
                    AND resource_name=:billing_id AND vendor_tags_json IS NOT NULL LIMIT 101
                """)
                rows = connection.execute(query, {**params, "billing_id": billing_id}).scalars().all()
            else:
                # Read only the active native-basis publication for this billing date.
                query = text("""
                    SELECT DISTINCT d.representative_labels_json
                    FROM cost_resource_serving_publication p JOIN cost_resource_serving_daily d
                    ON d.materialization_version=p.active_materialization_version AND d.basis_key=p.basis_key
                    AND d.vendor=p.vendor AND d.account_id=p.account_id AND d.usage_date=p.usage_date
                    WHERE p.vendor='aws' AND p.account_id=:account AND p.usage_date=:day AND p.basis_key='native'
                    AND d.resource_id=:machine AND d.representative_labels_json IS NOT NULL LIMIT 101
                """)
                from ci_dashboard.common.cost_serving import current_enabled
                if current_enabled():
                    query = text('''SELECT DISTINCT representative_labels_json
                        FROM cost_resource_serving_current_daily
                        WHERE vendor='aws' AND account_id=:account AND usage_date=:day
                          AND resource_id=:machine
                          AND representative_labels_json IS NOT NULL LIMIT 101''')
                rows = connection.execute(query, params).scalars().all()
    except SQLAlchemyError as error:
        return _failure(error, account_id)
    if len(rows) > 100:
        return unavailable("metadata_too_large", account_id)
    tags: dict[str, set[str]] = {}
    for value in rows:
        metadata = _json(value)
        if not isinstance(metadata, dict):
            continue
        for key, label in metadata.items():
            if key != "__tencent_product_code" and isinstance(label, str):
                tags.setdefault(key, set()).add(label)
    names = {value for key, values in tags.items() if key.lower() == "name"
             for value in values if value and value != machine_id} if vendor == "aws" else set()
    return {"available": True, "source": f"{vendor}_billing", "name": next(iter(names)) if len(names) == 1 else None,
            "tags": [{"key": key, "values": sorted(values)} for key, values in sorted(tags.items())]}


EC2_BILLED_MINUTES_VALID = """(cpu_sample_minutes IS NULL OR
    (cpu_sample_minutes BETWEEN 0 AND 1440 AND ROUND(cpu_sample_minutes, 0)=cpu_sample_minutes))"""

# Billing minutes can be known before CPU is measured; placeholders must not become fleet observations.
MACHINE_REPORT_FACTS = f"""
    account_id=:account AND usage_date BETWEEN :start AND :end
    AND NOT COALESCE(((cpu_sample_minutes=0 OR
        (account_id='{AWS_ACCOUNT_ID}' AND resource_class='ec2' AND cluster_id='' AND {EC2_BILLED_MINUTES_VALID}))
        AND cpu_percent_sum=0 AND cpu_peak_percent IS NULL
        AND memory_sample_minutes=0 AND memory_percent_sum=0 AND memory_peak_percent IS NULL), FALSE)
"""


def _ec2_report_rows(connection, params):
    # AWS stores the CloudWatch per-day Average in cpu_percent_sum, not a sum of minutes.
    identity = ",".join(MACHINE_IDENTITY)
    return connection.execute(text(f"""
        SELECT {identity}, 'ec2' AS resource_class,
            SUM(cpu_percent_sum) AS cpu_total, COUNT(cpu_peak_percent) AS observed_days,
            MAX(cpu_peak_percent) AS cpu_peak,
            MAX(CASE WHEN resource_class='ec2' AND cluster_id='' AND {EC2_BILLED_MINUTES_VALID}
                AND memory_percent_sum=0 AND memory_sample_minutes=0 AND memory_peak_percent IS NULL
                AND cpu_percent_sum>=0 AND cpu_percent_sum<=cpu_peak_percent+1e-9
                AND cpu_peak_percent BETWEEN 0 AND 100 THEN 0 ELSE 1 END) AS invalid_data
        FROM machine_utilization_daily WHERE {MACHINE_REPORT_FACTS}
        GROUP BY {identity} ORDER BY {identity} LIMIT :limit
    """), params).mappings().all()


def _azure_report_rows(connection, params):
    columns = []
    valid = ["resource_class IN ('azure_vm','azure_vmss')", "cluster_id=''",
             "cpu_sample_minutes=memory_sample_minutes", "cpu_sample_minutes BETWEEN 0 AND 1440",
             "ROUND(cpu_sample_minutes,0)=cpu_sample_minutes"]
    # PAD SPACE collation can merge malformed identities; reject padding before GROUP BY.
    valid.extend(f"LENGTH({field})=LENGTH(RTRIM({field}))"
                 for field in (*MACHINE_IDENTITY, "resource_class"))
    for metric in METRICS:
        total, _, peak = (f"{metric}_{field}" for field in MACHINE_FIELDS)
        columns.extend((f"AVG(CASE WHEN {peak} IS NOT NULL THEN {total} END) AS {metric}_avg",
                        f"COUNT({peak}) AS {metric}_observed_days", f"MAX({peak}) AS {metric}_peak"))
        valid.append(f"(({total}=0 AND {peak} IS NULL) OR ({total}>=0 "
                     f"AND {total}<={peak}+1e-9 AND {peak} BETWEEN 0 AND 100))")
    identity = ",".join(MACHINE_IDENTITY)
    return connection.execute(text(f"""
        SELECT {identity}, MIN(resource_class) AS resource_class, MAX(resource_class) AS max_class,
            {','.join(columns)}, MAX(CASE WHEN {' AND '.join(valid)} THEN 0 ELSE 1 END) AS invalid_data,
            CASE WHEN COUNT(CASE WHEN cpu_sample_minutes>0 THEN 1 END)=:days
                THEN SUM(cpu_sample_minutes) END AS duration
        FROM machine_utilization_daily WHERE account_id=:account AND usage_date BETWEEN :start AND :end
        GROUP BY {identity} ORDER BY {identity} LIMIT :limit
    """), params).mappings().all()


def _machine_report_rows(connection, params):
    columns = []
    valid = ["resource_class IN ('cvm', 'tke_native')"]
    for metric in METRICS:
        total, minutes, peak = (f"{metric}_{field}" for field in MACHINE_FIELDS)
        daily_mean = _tencent_daily_mean_sql(metric)
        columns.extend((
            f"SUM(CASE WHEN {minutes} > 0 THEN {total} ELSE 0 END) AS {total}",
            f"SUM(CASE WHEN {minutes} > 0 THEN {minutes} ELSE 0 END) AS {minutes}", f"MAX({peak}) AS {peak}",
            f"AVG({daily_mean}) AS {metric}_day_avg", f"COUNT({daily_mean}) AS {metric}_observed_days",
            f"COUNT(CASE WHEN qualified AND {peak} >= 85 THEN 1 END) AS {metric}_peak_days",
        ))
        # Match _machine_stats on the daily rows before SUM/MAX can mask bad facts.
        valid.append(f"""({total} BETWEEN 0 AND :finite_max
            AND (({minutes} = -1 AND {total} <= 100 AND {peak} IS NULL)
                 OR ({minutes} = 0 AND {total} = 0 AND {peak} IS NULL)
                 OR ({minutes} > 0 AND {minutes} <= :finite_max AND {peak} BETWEEN 0 AND :finite_max)))""")
    identity = ",".join(MACHINE_IDENTITY)
    # ponytail: return one extra machine to detect the cap, never publish partial fleet KPIs.
    return connection.execute(text(f"""
        SELECT {identity}, MIN(resource_class) AS resource_class, MAX(resource_class) AS max_class,
            {','.join(columns)}, MAX(CASE WHEN {' AND '.join(valid)} THEN 0 ELSE 1 END) AS invalid_data,
            MAX(CASE WHEN {TENCENT_NATIVE_DAY} THEN 1 ELSE 0 END) AS native_day,
            COUNT(CASE WHEN qualified THEN 1 END) AS qualified_days,
            COUNT(CASE WHEN qualified AND (cpu_percent_sum >= 65 * cpu_sample_minutes
                OR memory_percent_sum >= 65 * memory_sample_minutes) THEN 1 END) AS high_mean_days,
            COUNT(CASE WHEN qualified AND cpu_peak_percent < 25 AND memory_peak_percent < 40
                THEN 1 END) AS low_days
        FROM (
            SELECT *, (cpu_sample_minutes >= 60 AND memory_sample_minutes >= 60) AS qualified
            FROM machine_utilization_daily WHERE {MACHINE_REPORT_FACTS}
        ) AS facts
        GROUP BY {identity} ORDER BY {identity} LIMIT :limit
    """), {**params, "finite_max": float_info.max}).mappings().all()


def _machine_report_daily_trend(connection, params) -> list[dict]:
    if params["account"] == AZURE_ACCOUNT_ID:
        columns = []
        for metric in METRICS:
            columns.extend((f"AVG(CASE WHEN {metric}_peak_percent IS NOT NULL THEN {metric}_percent_sum END) AS {metric}_avg",
                            f"COUNT({metric}_peak_percent) AS {metric}_machines"))
        rows = connection.execute(text(f"""
            SELECT usage_date,{','.join(columns)} FROM machine_utilization_daily
            WHERE account_id=:account AND usage_date BETWEEN :start AND :end
            GROUP BY usage_date ORDER BY usage_date
        """), params).mappings()
        return [{"usage_date": str(row["usage_date"])[:10], "metrics": {
            metric: {"avg": row[f"{metric}_avg"], "machines": row[f"{metric}_machines"], "sample_minutes": None}
            for metric in METRICS
        }} for row in rows]
    if params["account"] == AWS_ACCOUNT_ID:
        rows = connection.execute(text(f"""
            SELECT usage_date, AVG(cpu_percent_sum) AS cpu_avg, COUNT(*) AS machines
            FROM machine_utilization_daily WHERE {MACHINE_REPORT_FACTS}
            GROUP BY usage_date ORDER BY usage_date
        """), params).mappings()
        return [{"usage_date": str(row["usage_date"])[:10], "metrics": {
            "cpu": {"avg": row["cpu_avg"], "machines": row["machines"], "sample_minutes": None},
            "memory": {"avg": None, "machines": 0, "sample_minutes": None},
        }} for row in rows]
    columns = []
    for metric in METRICS:
        total, minutes = f"{metric}_percent_sum", f"{metric}_sample_minutes"
        mean = _tencent_daily_mean_sql(metric)
        columns.extend((f"SUM(CASE WHEN {minutes} > 0 THEN {total} ELSE 0 END) AS {total}",
                        f"SUM(CASE WHEN {minutes} > 0 THEN {minutes} ELSE 0 END) AS {minutes}",
                        f"AVG({mean}) AS {metric}_day_avg", f"COUNT({mean}) AS {metric}_machines"))
    rows = connection.execute(text(f"""
        SELECT usage_date, MAX(CASE WHEN {TENCENT_NATIVE_DAY} THEN 1 ELSE 0 END) AS native_day, {','.join(columns)}
        FROM machine_utilization_daily WHERE {MACHINE_REPORT_FACTS}
        GROUP BY usage_date ORDER BY usage_date
    """), params).mappings()

    trend = []
    for row in rows:
        metrics = {}
        for metric in METRICS:
            if row["native_day"]:
                avg, minutes = row[f"{metric}_day_avg"], None
            else:
                total = _valid_number(row[f"{metric}_percent_sum"])
                minutes = int(_valid_number(row[f"{metric}_sample_minutes"]))
                avg = total / minutes if minutes else None
            metrics[metric] = {"avg": _valid_number(avg) if avg is not None else None,
                               "sample_minutes": minutes, "machines": int(row[f"{metric}_machines"])}
        trend.append({"usage_date": str(row["usage_date"])[:10], "metrics": metrics})
    return trend


def _machine_report_status(row, metrics: dict, days: int) -> str:
    # Screening only; missing observation days count against eligibility.
    qualified, low = row["qualified_days"], row["low_days"]
    if 10 * qualified < 7 * days:
        return "thin"
    if any(row[f"{metric}_peak_days"] >= 3 for metric in METRICS):
        return "load" if row["high_mean_days"] >= 3 else "spike"
    if (low >= min(3, days) and 5 * low >= 4 * qualified
            and all((metrics[metric]["peak"] or 0) < 85 for metric in METRICS)):
        return "low"
    return "keep"


def get_machine_report(
    engine: Engine | None, *, start_date: date | None = None, end_date: date | None = None,
    now: datetime | None = None, account_id: str = ACCOUNT_ID,
) -> dict:
    _account(account_id)
    is_aws = account_id == AWS_ACCOUNT_ID
    is_azure = account_id == AZURE_ACCOUNT_ID
    now = now or utc_now()
    if start_date is None and end_date is None:
        end_date = now.astimezone(BEIJING).date()
        start_date = end_date - timedelta(days=MACHINE_REPORT_DEFAULT_DAYS - 1)
    start, end = date_range(start_date, end_date, now=now)
    days = (end - start).days + 1
    if days > MACHINE_REPORT_MAX_DAYS:
        raise ValueError("machine reports can include at most 31 Beijing days")
    if not is_enabled():
        return unavailable("disabled", account_id)
    if engine is None:
        return unavailable("database_unavailable", account_id)
    limit = AWS_MACHINE_REPORT_LIMIT if is_aws else MACHINE_REPORT_LIMIT
    params = {"account": account_id, "start": start.isoformat(), "end": end.isoformat(), "limit": limit + 1,
              "days": days}
    try:
        with engine.connect() as connection:
            if not _configured(_state(connection, account_id), account_id):
                return {**unavailable("unconfigured", account_id), "configured": False}
            rows = (_azure_report_rows(connection, params) if is_azure else
                    _ec2_report_rows(connection, params) if is_aws else _machine_report_rows(connection, params))
            if len(rows) > limit:
                return {**unavailable("report_too_large", account_id), "row_limit": limit}
            if any(row["invalid_data"] or (not is_aws and row["resource_class"] != row["max_class"])
                   for row in rows):
                return unavailable("invalid_data", account_id)
            daily_trend = _machine_report_daily_trend(connection, params) if rows else []
    except SQLAlchemyError as error:
        return _failure(error, account_id)
    except (ValueError, TypeError, OverflowError):
        return unavailable("invalid_data", account_id)
    items, averages = [], {metric: [] for metric in METRICS}
    try:
        for row in rows:
            if is_azure:
                if not _azure_identity_valid(row):
                    raise ValueError("invalid Azure machine identity")
                metrics = {metric: {
                    **_machine_metric(row[f"{metric}_avg"], int(row["duration"]) if row["duration"] is not None else None,
                                      row[f"{metric}_peak"], daily_average=True),
                    "observed_days": row[f"{metric}_observed_days"],
                } for metric in METRICS}
                signal = None
            elif is_aws:
                metrics = _ec2_metrics(row["cpu_total"], row["cpu_peak"], row["observed_days"])
                signal = None  # Tencent's screening rules require CPU and memory minutes.
            elif row["native_day"]:
                metrics = {metric: _native_interval_metric(row[f"{metric}_day_avg"], row[f"{metric}_observed_days"])
                           for metric in METRICS}
                signal = "thin"  # No coverage or peaks comparable across all observed days.
            else:
                metrics = {}
                for metric in METRICS:
                    total, count, peak = _machine_stats(row, metric)
                    # MySQL SUM over integer minutes returns DECIMAL, not int.
                    metrics[metric] = _machine_metric(total, int(count), peak)
                signal = _machine_report_status(row, metrics, days)
            for metric in METRICS:
                if metrics[metric]["avg"] is not None:
                    averages[metric].append(_valid_number(metrics[metric]["avg"]))
            items.append({**{key: row[key] for key in MACHINE_IDENTITY},
                          "resource_class": row["resource_class"], "metrics": metrics, "status": signal})
        fleet_metrics = {metric: {"avg": math.fsum(values) / len(values) if values else None,
                                  "machines": len(values)} for metric, values in averages.items()}
    except (ValueError, TypeError, OverflowError):
        return unavailable("invalid_data", account_id)
    return {
        **(_base(account_id) if is_azure else {}),
        "available": True, "configured": True, "version": 3, "account_id": account_id,
        "timezone": BEIJING.key, "start_date": start.isoformat(), "end_date": end.isoformat(),
        **({"uses_native_daily": True} if not is_aws and not is_azure and any(row["native_day"] for row in rows) else {}),
        "metrics": fleet_metrics, "items": items, "daily_trend": daily_trend,
    }


def get_aws_ec2_daily(
    engine: Engine | None, *, start_date: date | None = None, end_date: date | None = None,
    instance_id: str | None = None, region: str | None = None, page: int = 1, page_size: int = 50,
) -> dict:
    """Keep the existing AWS API shape and ordering for clients outside the unified report."""
    if not 1 <= page <= 1000 or not 1 <= page_size <= 100:
        raise ValueError("invalid pagination (page 1..1000, page_size 1..100)")
    now = utc_now()
    start, end = date_range(start_date, end_date, now=now)
    today = now.astimezone(BEIJING).date()
    base = {"enabled": is_enabled(), "vendor": "aws", "account_id": AWS_ACCOUNT_ID,
            "timezone": "Asia/Shanghai"}

    def unavailable_aws(reason: str) -> dict:
        return {**base, "available": False, "reason": reason, "items": []}

    if not base["enabled"]:
        return unavailable_aws("disabled")
    if engine is None:
        return unavailable_aws("database_unavailable")
    clauses = ["account_id=:account", "usage_date BETWEEN :start AND :end", "resource_class='ec2'", "cluster_id=''"]
    params = {
        "account": AWS_ACCOUNT_ID, "start": start.isoformat(), "end": end.isoformat(),
        "limit": page_size + 1, "offset": (page - 1) * page_size,
    }
    for key, value in (("machine_id", instance_id), ("region", region)):
        if value is not None:
            clauses.append(f"{key}=:{key}")  # Fixed column names; bind the user input.
            params[key] = value
    query = text(
        "SELECT usage_date,region,machine_id AS instance_id,cpu_percent_sum,cpu_peak_percent,cpu_sample_minutes "
        "FROM machine_utilization_daily WHERE " + " AND ".join(clauses)
        + " ORDER BY usage_date DESC,region DESC,machine_id DESC LIMIT :limit OFFSET :offset"
    )
    try:
        with engine.connect() as connection:
            rows = connection.execute(query, params).mappings().all()
    except SQLAlchemyError as error:
        return unavailable_aws(_failure_reason(error))

    items = []
    try:
        for row in rows[:page_size]:
            minutes = _ec2_billed_minutes(row["cpu_sample_minutes"])
            avg = _valid_number(row["cpu_percent_sum"])
            peak = row["cpu_peak_percent"]
            if peak is None:
                if avg:
                    raise ValueError("daily average requires a peak")
                avg = None
            elif _valid_number(peak) > 100 or avg > peak + 1e-9:
                raise ValueError("invalid CloudWatch CPU percentages")
            items.append({
                "usage_date": str(row["usage_date"])[:10], "region": row["region"],
                "instance_id": row["instance_id"],
                "cpu_avg_percent": avg, "cpu_peak_percent": peak,
                "metrics": {"cpu": _machine_metric(avg, minutes or None, peak, daily_average=True),
                            "memory": _machine_metric(None, None, None)},
            })
    except (ValueError, TypeError, OverflowError):
        return unavailable_aws("invalid_data")
    return {
        **base, "available": True, "start_date": start.isoformat(), "end_date": end.isoformat(),
        "machine_window": {"start_date": _machine_window_start(today).isoformat(),
                           "end_date": today.isoformat()},
        "page": page, "page_size": page_size, "has_more": len(rows) > page_size, "items": items,
    }


def get_status(engine: Engine | None, *, now: datetime | None = None, account_id: str = ACCOUNT_ID) -> dict:
    account_fields = {
        "accounts": [{"account_id": key, "label": account["label"], "vendor": account["vendor"]}
                     for key, account in ACCOUNTS.items()],
    }
    base = {**_base(account_id), **account_fields}
    if not is_enabled():
        return {**unavailable("disabled", account_id), **account_fields}
    if engine is None:
        return {**unavailable("database_unavailable", account_id), **account_fields}
    now = (now or utc_now()).astimezone(UTC)
    start, end = date_range(None, None, now=now)
    is_aws = account_id == AWS_ACCOUNT_ID
    params = {"account": account_id, "now": now.replace(tzinfo=None),
              "first": _machine_window_start(end).isoformat(), "end": end.isoformat()}
    windows = {
        "machine_window": {"start_date": params["first"], "end_date": params["end"]},
        "machine_report_window": {
            "start_date": (end - timedelta(days=MACHINE_REPORT_DEFAULT_DAYS - 1)).isoformat(),
            "end_date": params["end"],
        },
    }
    try:
        with engine.connect() as connection:
            state = _state(connection, account_id)
            latest_machine_usage_date = connection.execute(text(
                "SELECT MAX(usage_date) FROM machine_utilization_daily WHERE account_id=:account "
                "AND usage_date BETWEEN :first AND :end"
                + (" AND cpu_peak_percent IS NOT NULL" if is_aws else
                   " AND (cpu_peak_percent IS NOT NULL OR memory_peak_percent IS NOT NULL)"
                   if account_id == AZURE_ACCOUNT_ID else "")
            ), params).scalar()
            if not _configured(state, account_id):
                return {**base, "available": True, "configured": False, "reason": "unconfigured"}
            latest = str(latest_machine_usage_date)[:10] if latest_machine_usage_date else None
            if account_id == AZURE_ACCOUNT_ID:
                counts = dict(connection.execute(text("""
                    SELECT COUNT(*) AS candidate_machine_days,
                        COUNT(CASE WHEN cpu_peak_percent IS NOT NULL AND memory_peak_percent IS NOT NULL
                            THEN 1 END) AS complete_machine_days,
                        COUNT(CASE WHEN (cpu_peak_percent IS NULL AND memory_peak_percent IS NOT NULL)
                            OR (cpu_peak_percent IS NOT NULL AND memory_peak_percent IS NULL)
                            THEN 1 END) AS partial_machine_days,
                        COUNT(CASE WHEN cpu_peak_percent IS NULL AND memory_peak_percent IS NULL
                            THEN 1 END) AS missing_machine_days
                    FROM machine_utilization_daily WHERE account_id=:account AND usage_date BETWEEN :first AND :end
                """), params).mappings().one())
                backlog = dict(connection.execute(text("""
                    SELECT status,COUNT(*) FROM utilization_task WHERE account_id=:account AND kind='machine'
                    AND status IN ('pending','running','retry') AND deadline_at>:now GROUP BY status
                """), params).all())
                return {**base, **windows, **counts, "available": True, "configured": True, "reason": None,
                        "latest_machine_usage_date": latest,
                        "task_backlog": {key: backlog.get(key, 0) for key in ("pending", "running", "retry")}}
            if is_aws:
                return {**base, **windows, "available": True, "configured": True,
                        "reason": None, "latest_machine_usage_date": latest}
            pod_enabled = state.get("pod_collection_enabled") is True
            # The stop marker outlives the drained Pod contract.
            stop = None if pod_enabled else _pod_stop_at(state)
            workload_draining = stop is not None and _workload_partial(connection, start, end, now, stop)
            workload_history = (pod_enabled or stop is not None) and _workload_history(connection, start, end)
            active_contexts = connection.execute(text(
                "SELECT COUNT(*) FROM pod_utilization_context WHERE account_id=:account "
                "AND closed_at IS NULL AND expires_at>:now"
            ), params).scalar() if pod_enabled else None
            backlog = dict(connection.execute(text(
                "SELECT status,COUNT(*) FROM utilization_task WHERE account_id=:account "
                "AND status IN ('pending','running','retry') AND deadline_at>:now "
                + ("" if pod_enabled or workload_draining else "AND kind='machine' ")
                + "GROUP BY status"
            ), params).all())
    except SQLAlchemyError as error:
        return {**_failure(error, account_id), **account_fields}
    timestamps = {}
    for field in ("maintenance_at", "bytes_observed_at"):
        try:
            timestamps[field] = _iso(state.get(field))
        except ValueError:
            timestamps[field] = None
    health_reasons = []
    for field, stamp in timestamps.items():
        if stamp is None or not -60 <= (now - datetime.fromisoformat(stamp)).total_seconds() <= 14400:
            health_reasons.append(f"{field}_stale")
    rows, size = state.get("retained_rows"), state.get("observed_bytes")
    if state.get("counts_reliable") is not True or not isinstance(rows, int) or rows < 0:
        health_reasons.append("counts_unreliable")
    elif rows >= 2_000_000:
        health_reasons.append("row_budget")
    if not isinstance(size, (int, float)) or not math.isfinite(size) or size < 0:
        health_reasons.append("bytes_unreliable")
    elif size >= 8 * 1024**3:
        health_reasons.append("byte_budget")
    if not state.get("enabled"):
        health_reasons.append("collection_disabled")
    if state.get("paused"):
        health_reasons.append("paused")
    maintenance_stale = "maintenance_at_stale" in health_reasons
    healthy = not health_reasons
    default_window = {"start_date": start.isoformat(), "end_date": end.isoformat()}
    result = {
        **base, **windows, "available": True, "configured": True,
        "reason": None if healthy else "unhealthy", "healthy": healthy, "health_reasons": health_reasons,
        "collection_enabled": state.get("enabled"),
        "paused": state.get("paused"), "pause_reasons": state.get("pause_reasons", []),
        "maintenance_at": timestamps["maintenance_at"], "maintenance_stale": maintenance_stale,
        "counts_reliable": state.get("counts_reliable") is True,
        "latest_machine_usage_date": latest,
        "pod_collection_enabled": pod_enabled, "pod_collection_stopped": stop is not None,
        "workload_draining": workload_draining, "workload_history_available": workload_history,
        "task_backlog": {key: backlog.get(key, 0) for key in ("pending", "running", "retry")},
        "default_window": default_window,
    }
    if pod_enabled:
        result["active_contexts"] = active_contexts
    if pod_enabled or workload_draining or workload_history:
        approved = state["scope"].get("labels") or []
        result.update(workload_window=default_window, label_keys=[key for key in approved[:32] if _label_key(key)])
    return result
