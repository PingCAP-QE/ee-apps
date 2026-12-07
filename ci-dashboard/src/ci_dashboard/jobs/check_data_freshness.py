"""Daily data freshness check for ci-dashboard and Cost Insight core tables.

Runs a battery of SQL queries against their shared TiDB database, compares each
table's latest timestamp against a configured lag threshold, and sends a Lark
alert for any violations.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from ci_dashboard.common.config import Settings
from ci_dashboard.common.db import build_engine
from ci_dashboard.jobs.cost_source_freshness import CostSourceResult, run_cost_source_checks
from ci_dashboard.jobs.cost_latest_integrity import LatestCostResult, run_latest_cost_checks

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Check definition
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    """A single freshness check against a database table or job_state row."""

    name: str  # human-readable label, e.g. "ci_l1_builds"
    level: str  # "HIGH" | "MEDIUM" | "LOW"
    description: str
    # Threshold: if the observed lag exceeds this, the check fails.
    threshold_description: str  # e.g. "4 hours"
    # SQL returns one scalar; empty for external checks supplying their own CheckResult.
    sql: str
    # Owning domain: "ci" | "cost". Both use the shared TiDB database.
    db: str = "ci"
    # If True, the SQL returns a COUNT rather than a timestamp — check value > 0 → fail.
    is_count_check: bool = False
    # DATE watermarks use UTC calendar days, not elapsed time since midnight.
    is_date_check: bool = False
    # Optional: override the formatter for the failure message.
    # Receives the raw query result value.
    format_failure: Callable[[Any], str] | None = None


# ---------------------------------------------------------------------------
# Check definitions — one per monitored table / pipeline
# ---------------------------------------------------------------------------

CHECKS: list[Check] = [
    # --- CI Dashboard tables ---
    Check(
        name="ci_l1_builds",
        level="HIGH",
        description="Latest build start_time in ci_l1_builds",
        threshold_description="4 hours",
        sql="SELECT MAX(start_time) FROM ci_l1_builds WHERE start_time IS NOT NULL",
        db="ci",
    ),
    Check(
        name="ci_l1_pod_lifecycle",
        level="HIGH",
        description="Latest pod event time in ci_l1_pod_lifecycle",
        threshold_description="4 hours",
        sql="SELECT MAX(last_event_at) FROM ci_l1_pod_lifecycle WHERE last_event_at IS NOT NULL",
        db="ci",
    ),
    Check(
        name="archive_error_logs",
        level="MEDIUM",
        description="Pending error-log archivals within the last 4 hours",
        threshold_description="100 pending",
        sql=(
            "SELECT COUNT(*) FROM ci_l1_builds"
            " WHERE state IN ('failure','error','timeout','aborted')"
            " AND log_gcs_uri IS NULL"
            " AND completion_time > NOW() - INTERVAL 4 HOUR"
        ),
        db="ci",
        is_count_check=True,
    ),
    Check(
        name="prow_jobs",
        level="HIGH",
        description="Latest Prow job startTime in prow_jobs",
        threshold_description="4 hours",
        sql="SELECT MAX(startTime) FROM prow_jobs WHERE startTime IS NOT NULL",
        db="ci",
    ),
    Check(
        name="github_tickets",
        level="MEDIUM",
        description="Latest updated_at in github_tickets",
        threshold_description="30 hours",
        sql="SELECT MAX(updated_at) FROM github_tickets",
        db="ci",
    ),
    Check(
        name="ci_l1_flaky_issues",
        level="MEDIUM",
        description="ci-sync-flaky-issues job last succeeded at",
        threshold_description="30 hours",
        sql=(
            "SELECT last_succeeded_at FROM ci_job_state"
            " WHERE job_name = 'ci-sync-flaky-issues'"
        ),
        db="ci",
    ),
    Check(
        name="ci_l1_pr_events",
        level="MEDIUM",
        description="Latest PR event_time in ci_l1_pr_events",
        threshold_description="30 hours",
        sql="SELECT MAX(event_time) FROM ci_l1_pr_events WHERE event_time IS NOT NULL",
        db="ci",
    ),
    Check(
        name="problem_case_runs",
        level="MEDIUM",
        description="Latest report_time in problem_case_runs",
        threshold_description="4 hours",
        sql="SELECT MAX(report_time) FROM problem_case_runs WHERE report_time IS NOT NULL",
        db="ci",
    ),
    Check(
        name="ci_l1_builds_derived",
        level="MEDIUM",
        description="ci-refresh-build-derived job last succeeded at",
        threshold_description="4 hours",
        sql=(
            "SELECT last_succeeded_at FROM ci_job_state"
            " WHERE job_name = 'ci-refresh-build-derived'"
        ),
        db="ci",
    ),
    # --- Cost-Insight tables ---
    Check(
        name="sync_aws_f04_warehouse_daily",
        level="MEDIUM",
        description="Latest AWS F04 (380838443567) warehouse import must not be failed",
        threshold_description="0 pending",
        sql=(
            "SELECT COUNT(*) FROM cost_job_state"
            " WHERE job_name = 'sync_aws_f04_warehouse_daily' AND last_status = 'failed'"
        ),
        db="cost",
        is_count_check=True,
        format_failure=lambda _: "F04 账单导入任务失败，请检查导入任务日志",
    ),
    Check(
        name="cost_bq_export_summary_daily",
        level="MEDIUM",
        description="Latest GCP usage_date in cost_bq_export_summary_daily",
        threshold_description="4 days",
        is_date_check=True,
        sql=(
            "SELECT MAX(usage_date) FROM cost_bq_export_summary_daily"
            " WHERE vendor = 'GCP'"
        ),
        db="cost",
    ),
    Check(
        name="cost_attribution_daily",
        level="MEDIUM",
        description="Latest usage_date in cost_attribution_daily",
        threshold_description="4 days",
        is_date_check=True,
        sql="SELECT MAX(usage_date) FROM cost_attribution_daily",
        db="cost",
    ),
    Check(
        name="cost_unmatched_resource_daily",
        level="LOW",
        description="Latest usage_date in cost_unmatched_resource_daily",
        threshold_description="10 days",
        is_date_check=True,
        sql="SELECT MAX(usage_date) FROM cost_unmatched_resource_daily",
        db="cost",
    ),
    # --- Roster tables ---
    Check(
        name="roster_employees",
        level="MEDIUM",
        description="Latest updated_at in roster_employees",
        threshold_description="30 hours",
        sql="SELECT MAX(updated_at) FROM roster_employees",
        db="ci",
    ),
]


# ---------------------------------------------------------------------------
# Threshold helpers
# ---------------------------------------------------------------------------


def _parse_timestamp(raw: str) -> datetime:
    """Parse an ISO-ish timestamp string into a datetime.

    Handles the TEXT representations that SQLite returns for DATETIME /
    DATE columns as well as standard MySQL formats.
    """
    # Try common ISO variants
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt
        except ValueError:
            continue
    # Last resort: try fromisoformat
    return datetime.fromisoformat(raw)


def _parse_count_threshold(threshold_description: str) -> int:
    """Parse a count threshold like '100 pending' → 100."""
    import re

    m = re.match(r"(\d+)\s+pending", threshold_description.lower())
    if not m:
        raise ValueError(f"Unsupported count threshold: {threshold_description!r}")
    return int(m.group(1))


def _threshold_timedelta(threshold_description: str) -> timedelta:
    """Parse a threshold string like '4 hours', '30 hours', '4 days', '10 days'."""
    import re

    pattern = r"(\d+)\s*(hour|hours|day|days)"
    m = re.match(pattern, threshold_description.lower())
    if not m:
        raise ValueError(f"Unsupported threshold format: {threshold_description!r}")
    value = int(m.group(1))
    unit = m.group(2)
    if unit in ("hour", "hours"):
        return timedelta(hours=value)
    return timedelta(days=value)


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass
class CheckResult:
    check: Check
    passed: bool
    value: Any  # raw DB result
    lag_description: str  # human-readable lag, e.g. "6h 30m" or "—"
    error: str | None = None
    excess_description: str | None = None


@dataclass
class Report:
    timestamp: datetime
    results: list[CheckResult] = field(default_factory=list)
    cost_sources: list[CostSourceResult] = field(default_factory=list)
    cost_latest: list[LatestCostResult] = field(default_factory=list)

    @property
    def failed(self) -> list[CheckResult]:
        return [r for r in self.results if not r.passed]

    @property
    def passed_all(self) -> bool:
        return not self.failed


# ---------------------------------------------------------------------------
# Core logic
# ---------------------------------------------------------------------------


def _format_lag(lag: timedelta, date_only: bool = False) -> str:
    seconds = max(0, int(lag.total_seconds()))
    if date_only:
        return f"{seconds // 86400}d"
    hours, remainder = divmod(seconds, 3600)
    minutes = remainder // 60
    if hours >= 24:
        days, hours = divmod(hours, 24)
        return f"{days}d {hours}h {minutes}m"
    return f"{hours}h {minutes}m"


def run_check(connection: Connection, check: Check) -> CheckResult:
    """Execute a single freshness check and return the result."""
    try:
        row = connection.execute(text(check.sql)).fetchone()
    except Exception as exc:
        logger.error("Check %s failed with error: %s", check.name, exc)
        return CheckResult(
            check=check,
            passed=False,
            value=None,
            lag_description="query error",
            error=str(exc),
        )

    if row is None:
        return CheckResult(
            check=check,
            passed=False,
            value=None,
            lag_description="no data",
            error="query returned no rows",
        )

    raw_value = row[0]

    if raw_value is None:
        return CheckResult(
            check=check,
            passed=False,
            value=None,
            lag_description="NULL — no data yet",
            error="no timestamp found",
        )

    if check.is_count_check:
        count = int(raw_value)
        max_allowed = _parse_count_threshold(check.threshold_description)
        passed = count <= max_allowed
        return CheckResult(
            check=check,
            passed=passed,
            value=count,
            lag_description=(
                check.format_failure(count)
                if check.format_failure and not passed else f"{count} pending"
            ),
            error=None if passed else f"{count} pending (max allowed: {max_allowed})",
            excess_description=None if passed else str(count - max_allowed),
        )

    # Timestamp check — coerce string / date → datetime so subtraction works.
    if isinstance(raw_value, str):
        raw_value = _parse_timestamp(raw_value)
    elif isinstance(raw_value, date) and not isinstance(raw_value, datetime):
        raw_value = datetime.combine(raw_value, datetime.min.time())
    # DB stores naive UTC; compare against naive UTC now to avoid timezone skew.
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    lag = (
        timedelta(days=(now.date() - raw_value.date()).days)
        if check.is_date_check else now - raw_value
    )
    threshold = _threshold_timedelta(check.threshold_description)
    lag_desc = _format_lag(lag, check.is_date_check)
    passed = lag <= threshold

    if check.format_failure:
        lag_desc = check.format_failure(raw_value)

    return CheckResult(
        check=check,
        passed=passed,
        value=raw_value,
        lag_description=lag_desc,
        excess_description=None if passed else _format_lag(lag - threshold, check.is_date_check),
    )


def run_all_checks(engine: Engine) -> Report:
    """Run all freshness checks against the shared CI and Cost Insight database."""
    with engine.begin() as connection:
        results = [run_check(connection, check) for check in CHECKS]

    return Report(timestamp=datetime.now(timezone.utc), results=results)


# ---------------------------------------------------------------------------
# Alert formatting
# ---------------------------------------------------------------------------


def _format_lark_message(report: Report) -> str:
    """One summary and one line per failure; full diagnostics stay in logs."""
    cst = report.timestamp + timedelta(hours=8)
    date_str = cst.strftime("%Y-%m-%d %H:%M CST")
    failed = report.failed
    if not failed:
        return f"✅ 数据新鲜度正常（已评估项） · {date_str}"

    lines = [f"⚠️ 数据新鲜度：{len(failed)} 项异常 · {date_str}"]
    for level, emoji in (("HIGH", "🔴"), ("MEDIUM", "🟡"), ("LOW", "⚪")):
        for r in failed:
            if r.check.level != level:
                continue
            name = r.check.name.removeprefix("cost_source_diff:").removeprefix("cost_latest:")
            detail = r.lag_description
            if r.excess_description is not None:
                allowance = r.check.threshold_description
                if r.check.is_count_check:
                    allowance = str(_parse_count_threshold(allowance))
                elif r.check.is_date_check:
                    allowance = _format_lag(_threshold_timedelta(allowance), date_only=True)
                detail += f"（允许 {allowance}，超出 {r.excess_description}）"
            lines.append(f"{emoji} {name}: {detail}")
    return "\n".join(lines)


def _send_lark_dm(text: str) -> bool:
    """Send a text message to a specific Lark user via the IM API.

    Reads LARK_APP_ID, LARK_APP_SECRET, and FRESHNESS_NOTIFY_OPEN_ID from the
    environment.  Returns True when the message was delivered successfully.
    """
    app_id = os.getenv("LARK_APP_ID")
    app_secret = os.getenv("LARK_APP_SECRET")
    open_id = os.getenv("FRESHNESS_NOTIFY_OPEN_ID")

    if not app_id or not app_secret:
        logger.warning("LARK_APP_ID/LARK_APP_SECRET not set — cannot send DM")
        return False
    if not open_id:
        logger.warning("FRESHNESS_NOTIFY_OPEN_ID not set — cannot send DM")
        return False

    # 1. Obtain tenant access token.
    token_url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
    token_payload = json.dumps(
        {"app_id": app_id, "app_secret": app_secret}
    ).encode("utf-8")
    token_req = urllib.request.Request(
        token_url,
        data=token_payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(token_req, timeout=15) as resp:
            token_body = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        logger.error("Failed to obtain Lark tenant access token: %s", exc)
        return False

    if token_body.get("code") != 0:
        logger.error("Lark token response error: %s", token_body)
        return False

    access_token = token_body.get("tenant_access_token")
    if not access_token:
        logger.error(
            "Lark token response missing tenant_access_token: %s",
            token_body,
        )
        return False

    # 2. Send text message to the user.
    msg_body = json.dumps(
        {
            "receive_id": open_id,
            "msg_type": "text",
            "content": json.dumps({"text": text}),
        }
    ).encode("utf-8")
    msg_req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=open_id",
        data=msg_body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {access_token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(msg_req, timeout=15) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        logger.error("Failed to send Lark DM: %s", exc)
        return False

    if result.get("code") != 0:
        logger.error(
            "Lark IM send returned non-zero code %s: %s",
            result.get("code"),
            result.get("msg", ""),
        )
        return False

    logger.info("Lark DM sent successfully: %s", result.get("data", {}).get("message_id", ""))
    return True


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run_check_data_freshness(settings: Settings) -> Report:
    """Entry point called from the CLI.

    Builds engines, runs all checks, and sends a Lark alert if configured.
    """
    engine = build_engine(settings)
    try:
        report = run_all_checks(engine)
        if settings.cost_freshness.enabled:
            try:
                report.cost_sources = run_cost_source_checks(engine, settings.cost_freshness)
                for result in report.cost_sources:
                    logger.info("Cost source freshness: %s", result.describe())
                    if result.passed is None:
                        continue
                    report.results.append(CheckResult(
                        check=Check(
                            name=f"cost_source_diff:{result.vendor}/{result.account_id}",
                            level=result.level,
                            description="Bounded BigQuery availability vs account-scoped imported dates",
                            threshold_description=result.threshold_description,
                            sql="",
                            db="cost",
                        ),
                        passed=result.passed,
                        value=asdict(result),
                        lag_description=result.brief(),
                        error=None if result.passed else result.detail,
                    ))
            except Exception as exc:
                logger.exception("Cost source freshness runner failed")
                report.results.append(CheckResult(
                    check=Check(
                        name="cost_source_diff:runner",
                        level="MEDIUM",
                        description="Cost source freshness runner completed",
                        threshold_description="cost source checks completed",
                        sql="",
                        db="cost",
                    ),
                    passed=False,
                    value=None,
                    lag_description="成本检查执行失败，详见任务日志",
                    error=str(exc),
                ))
            # Local alignment is independent of upstream BQ support (notably Tencent).
            try:
                report.cost_latest = run_latest_cost_checks(engine, settings.cost_freshness)
            except Exception as exc:
                logger.exception("Latest cost integrity runner failed")
                report.cost_latest = [
                    LatestCostResult("runner", "*", detail="本地检查执行失败", error=str(exc))
                ]
            for result in report.cost_latest:
                logger.info(
                    "Latest cost integrity: %s/%s: %s; day=%s; %s; error=%s",
                    result.vendor,
                    result.account_id,
                    result.status,
                    result.latest_day,
                    result.detail,
                    result.error,
                )
                if result.passed is None:
                    continue
                report.results.append(
                    CheckResult(
                        check=Check(
                            name=f"cost_latest:{result.vendor}/{result.account_id}",
                            level="MEDIUM",
                            description="Latest imported account-day amounts and native publication",
                            threshold_description="same-day amounts and current native publication",
                            sql="",
                            db="cost",
                        ),
                        passed=result.passed,
                        value=asdict(result),
                        lag_description=result.brief(),
                        error=None if result.passed else result.error or result.detail,
                    )
                )
    finally:
        engine.dispose()

    dry_run = os.getenv("FRESHNESS_DRY_RUN", "false").lower() == "true"

    if report.failed:
        message = _format_lark_message(report)
        if dry_run:
            logger.info("DRY RUN — would send:\n%s", message)
            print(message)
        else:
            sent = _send_lark_dm(message)
            logger.info(
                "Alert %s: %d/%d checks failed",
                "sent" if sent else "failed to send",
                len(report.failed),
                len(report.results),
            )
    elif dry_run:
        # Print all-clear message for canary testing.
        print(_format_lark_message(report))

    # Log summary
    for r in report.failed:
        logger.warning(
            "CHECK FAILED [%s] %s: %s (threshold: %s)",
            r.check.level,
            r.check.name,
            r.lag_description,
            r.check.threshold_description,
        )

    return report
