"""Bill-discovered EC2 day inventory and native CloudWatch CPU day statistics."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from itertools import islice
from typing import Any

import boto3
from botocore.config import Config
from google.cloud import bigquery
from sqlalchemy import text

from cost_insight.common.bigquery import build_billing_bigquery_client
from cost_insight.jobs.state_store import get_job_state, mark_job_succeeded
from cost_insight.utilization import policy
from cost_insight.utilization.store import transaction

ACCOUNT_ID = "946646677266"
BILLING_TABLE = "pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost"
MAX_CANDIDATES = 5_000
MAX_BILLING_BYTES = 2 * 1024**3
STATS = ("Average", "Maximum")
READ_CONFIG = Config(connect_timeout=5, read_timeout=30, retries={"mode": "standard", "max_attempts": 3})


def _utc_window(day: date) -> tuple[datetime, datetime]:
    start = policy.day_start(day).replace(tzinfo=UTC)
    return start, start + timedelta(days=1)


def validate_day(day: date, *, now: datetime | None = None) -> None:
    age = (policy.usage_date(now or datetime.now(UTC)) - day).days
    if not 2 <= age <= 364:
        raise ValueError("AWS EC2 usage day must be D-2 through D-364 (Beijing dates)")


def _inventory(day: date, through: Any, instances: Iterable[tuple[str, str]]) -> dict:
    if not isinstance(through, datetime) or through.tzinfo is None or through < _utc_window(day)[1]:
        raise ValueError("EC2 billing evidence has not reached the end of this Beijing usage day")
    identities = set()
    for region, instance in instances:
        if not isinstance(region, str) or not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d+", region):
            raise ValueError("EC2 billing row has no valid region")
        if not isinstance(instance, str) or not re.fullmatch(r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})", instance):
            raise ValueError("EC2 billing row has no valid instance ID")
        identities.add((region, instance))
    if not 1 <= len(identities) <= MAX_CANDIDATES:
        raise ValueError(f"EC2 inventory must contain 1..{MAX_CANDIDATES} distinct instances")
    return {
        "account_id": ACCOUNT_ID,
        "usage_date": day.isoformat(),
        "latest_usage_end": through.astimezone(UTC).isoformat(),
        "instances": [{"region": r, "instance_id": i} for r, i in sorted(identities)],
    }


def normalize_inventory(day: date, snapshot: dict) -> dict:
    if snapshot.get("account_id") != ACCOUNT_ID or snapshot.get("usage_date") != day.isoformat():
        raise ValueError("EC2 inventory belongs to another account or usage day")
    return _inventory(
        day, datetime.fromisoformat(snapshot["latest_usage_end"]),
        ((row["region"], row["instance_id"]) for row in snapshot["instances"]),
    )


def fetch_inventory(day: date, *, client=None) -> dict:
    """Discover overlapping EC2 IDs and independent metered-account progress in one CUR scan."""
    validate_day(day)
    start, end = _utc_window(day)
    query = f"""
        WITH metered AS (
            SELECT line_item_usage_start_date < @end AND line_item_product_code = 'AmazonEC2'
                     AND STARTS_WITH(line_item_operation, 'RunInstances')
                     AND REGEXP_CONTAINS(line_item_usage_type,
                             r'(^|[-:])(BoxUsage|SpotUsage|DedicatedUsage|HostBoxUsage):') AS candidate,
                   NULLIF(product_region_code, '') AS region, line_item_resource_id AS instance_id,
                   IF(line_item_usage_end_date <= CURRENT_TIMESTAMP()
                      AND line_item_usage_end_date <= TIMESTAMP_ADD(line_item_usage_start_date, INTERVAL 1 DAY),
                      line_item_usage_end_date, NULL) AS metered_end
            FROM `{BILLING_TABLE}`
            WHERE line_item_usage_account_id = @account AND line_item_usage_amount > 0
              AND line_item_line_item_type IN ('Usage', 'DiscountedUsage', 'SavingsPlanCoveredUsage')
              AND line_item_usage_end_date > @start
              AND line_item_usage_end_date > line_item_usage_start_date
        ), grouped AS (
            SELECT candidate, IF(candidate, region, NULL) AS region, IF(candidate, instance_id, NULL) AS instance_id,
                   MAX(metered_end) AS latest
            FROM metered GROUP BY 1, 2, 3
        )
        SELECT region, instance_id, usage_end
        FROM (SELECT *, MAX(latest) OVER () AS usage_end FROM grouped)
        WHERE candidate
        LIMIT {MAX_CANDIDATES + 1}
    """
    client = client or build_billing_bigquery_client()
    job = client.query(query, job_config=bigquery.QueryJobConfig(
        maximum_bytes_billed=MAX_BILLING_BYTES,
        query_parameters=[
            bigquery.ScalarQueryParameter("account", "STRING", ACCOUNT_ID),
            bigquery.ScalarQueryParameter("start", "TIMESTAMP", start),
            bigquery.ScalarQueryParameter("end", "TIMESTAMP", end),
        ],
    ))
    rows = list(job.result(timeout=120))
    through = max((row["usage_end"] for row in rows), default=None)
    return _inventory(day, through, ((row["region"], row["instance_id"]) for row in rows))


def _query(index: int, stat: str, instance: str) -> dict:
    return {"Id": f"m{index}", "MetricStat": {
        "Metric": {"Namespace": "AWS/EC2", "MetricName": "CPUUtilization",
                   "Dimensions": [{"Name": "InstanceId", "Value": instance}]},
        "Period": 86400, "Stat": stat, "Unit": "Percent",
    }}


def _daily_metrics(client, instances: list[str], start: datetime, end: datetime):
    queries = [_query(j, stat, instance)
               for j, (instance, stat) in enumerate((i, s) for i in instances for s in STATS)]
    expected = {q["Id"] for q in queries}
    statuses, points, tokens = {}, {}, set()
    params = {"MetricDataQueries": queries, "StartTime": start, "EndTime": end}
    for _ in range(10):
        response = client.get_metric_data(**params)
        if response.get("Messages"):
            raise ValueError(f"CloudWatch reported an incomplete query: {response['Messages']!r}")
        token = response.get("NextToken")
        seen = set()
        for item in response["MetricDataResults"]:
            key, status = item["Id"], item["StatusCode"]
            if (key not in expected or key in seen or item.get("Messages")
                    or (status != "Complete" and not (status == "PartialData" and token))):
                raise ValueError(f"CloudWatch metric result was not usable: {key} ({status})")
            seen.add(key)
            statuses[key] = status
            times, values = item["Timestamps"], item["Values"]
            if len(times) != len(values) or len(times) > 1:
                raise ValueError("CloudWatch did not return a single aligned daily bucket")
            if times:
                if times[0] != start or (key in points and points[key] != values[0]):
                    raise ValueError("CloudWatch returned a misaligned or conflicting daily bucket")
                points[key] = values[0]
        if not token:
            break
        if token in tokens:
            raise ValueError("CloudWatch repeated a pagination token")
        tokens.add(token)
        params["NextToken"] = token
    else:
        raise ValueError("CloudWatch pagination exceeded the daily query budget")
    if statuses.keys() != expected or any(status != "Complete" for status in statuses.values()):
        raise ValueError("CloudWatch omitted or did not complete one or more requested daily results")
    for j, instance in enumerate(instances):
        avg, peak = (points.get(f"m{i}") for i in range(j * len(STATS), (j + 1) * len(STATS)))
        if avg is None and peak is None:
            yield instance, None, None
            continue
        if avg is None or peak is None or not (math.isfinite(avg) and math.isfinite(peak)):
            raise ValueError("CloudWatch returned incomplete or invalid CPU statistics")
        if not (0 <= avg <= peak + 1e-9 and 0 <= peak <= 100):
            raise ValueError("CloudWatch returned inconsistent CPU statistics")
        yield instance, avg, peak


def collect(day: date, snapshot: dict, *, session=None) -> dict:
    validate_day(day)
    inventory = normalize_inventory(day, snapshot)
    session = session or boto3.Session()
    sts = session.client("sts", region_name="us-east-1", config=READ_CONFIG)
    if sts.get_caller_identity()["Account"] != ACCOUNT_ID:
        raise ValueError(f"AWS caller must belong to account {ACCOUNT_ID}")
    start, end = _utc_window(day)
    regions = defaultdict(list)
    for row in inventory["instances"]:
        regions[row["region"]].append(row["instance_id"])
    rows = []
    for region, targets in sorted(regions.items()):
        client = session.client("cloudwatch", region_name=region, config=READ_CONFIG)
        instances = iter(targets)
        # The API accepts at most 500 query entries.
        while batch := list(islice(instances, 500 // len(STATS))):
            for instance, avg, peak in _daily_metrics(client, batch, start, end):
                rows.append({"region": region, "instance_id": instance,
                             "cpu_avg_percent": avg, "cpu_peak_percent": peak})
    measured = sum(row["cpu_avg_percent"] is not None for row in rows)
    return {"account_id": ACCOUNT_ID, "usage_date": day.isoformat(),
            "latest_usage_end": inventory["latest_usage_end"], "candidate_count": len(rows),
            "measured_count": measured, "missing_count": len(rows) - measured, "rows": rows}


_GUARD = f"utilization:aws-ec2:{ACCOUNT_ID}"
_SCOPE = "account_id=:account_id AND usage_date=:usage_date AND resource_class='ec2' AND cluster_id=''"


def publish_report(engine, day: date, snapshot: dict, report: Mapping) -> None:
    """Replace a complete EC2 day and its checkpoint in one transaction."""
    validate_day(day)
    snapshot = normalize_inventory(day, snapshot)
    rows = report["rows"]
    expected = {(row["region"], row["instance_id"]) for row in snapshot["instances"]}
    if (any(report[key] != snapshot[key] for key in ("account_id", "usage_date", "latest_usage_end"))
            or len(rows) != len(expected) or {(r["region"], r["instance_id"]) for r in rows} != expected):
        raise ValueError("AWS EC2 report does not match the inventory")
    if (report["candidate_count"] != len(rows) or report["measured_count"] != len(rows)
            or report["missing_count"] != 0
            or any(r["cpu_avg_percent"] is None or r["cpu_peak_percent"] is None for r in rows)):
        raise ValueError("Refusing to publish an incomplete EC2 day")
    params = {"account_id": ACCOUNT_ID, "usage_date": day.isoformat()}
    with transaction(engine) as conn:
        # Create the checkpoint on first publish, never reset it on a replay.
        conflict = ("ON CONFLICT(job_name) DO NOTHING" if conn.dialect.name == "sqlite"
                    else "ON DUPLICATE KEY UPDATE job_name=job_name")
        conn.execute(text("INSERT INTO cost_job_state (job_name,watermark_json) VALUES (:key,'{}') "
                          + conflict), {"key": _GUARD})
        guard = get_job_state(conn, _GUARD, for_update=True)
        latest = snapshot["latest_usage_end"]
        if guard.watermark.get(day.isoformat(), "") > latest:
            raise ValueError("AWS EC2 billing progress would regress")
        old = conn.execute(text(f"SELECT region,machine_id FROM machine_utilization_daily WHERE {_SCOPE}"), params)
        if set(old) - expected:
            raise ValueError("AWS EC2 billing would remove known instances")
        conn.execute(text(f"DELETE FROM machine_utilization_daily WHERE {_SCOPE}"), params)
        # EC2 contributes one daily Average to cpu_percent_sum; there are no minute observations.
        conn.execute(text("""
            INSERT INTO machine_utilization_daily (account_id, usage_date, region, machine_id, cluster_id,
                resource_class, cpu_percent_sum, cpu_peak_percent, cpu_sample_minutes,
                memory_percent_sum, memory_sample_minutes, memory_peak_percent)
            VALUES (:account_id, :usage_date, :region, :instance_id, '', 'ec2', :cpu_avg_percent,
                :cpu_peak_percent, 0, 0, 0, NULL)
        """), [{**row, **params} for row in rows])
        first = (policy.usage_date(datetime.now(UTC)) - timedelta(days=364)).isoformat()
        cursors = {d: v for d, v in guard.watermark.items() if d >= first}
        mark_job_succeeded(conn, _GUARD, {**cursors, day.isoformat(): latest})
