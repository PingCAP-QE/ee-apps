"""Bill-discovered EC2 day inventory and native CloudWatch CPU day statistics."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import boto3
from botocore.config import Config
from google.cloud import bigquery

from cost_insight.common.bigquery import build_billing_bigquery_client
from cost_insight.utilization import policy

ACCOUNT_ID = "946646677266"
BILLING_TABLE = "pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost"
MAX_CANDIDATES = 5_000
MAX_BILLING_BYTES = 3 * 1024**3  # Leave headroom for CUR line-identity deduplication.
STATS = ("Average", "Maximum")
READ_CONFIG = Config(connect_timeout=5, read_timeout=30, retries={"mode": "standard", "max_attempts": 3})


def _utc_window(day: date) -> tuple[datetime, datetime]:
    start = policy.day_start(day).replace(tzinfo=UTC)
    return start, start + timedelta(days=1)


def validate_day(day: date, *, now: datetime | None = None) -> None:
    age = (policy.usage_date(now or datetime.now(UTC)) - day).days
    if not 2 <= age <= 364:
        raise ValueError("AWS EC2 usage day must be D-2 through D-364 (Beijing dates)")


def _inventory(day: date, through: Any, instances: Iterable[tuple[str, str, Any]]) -> dict:
    if not isinstance(through, datetime) or through.tzinfo is None or through < _utc_window(day)[1]:
        raise ValueError("EC2 billing evidence has not reached the end of this Beijing usage day")
    identities = {}
    for region, instance, minutes in instances:
        if not isinstance(region, str) or not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d+", region):
            raise ValueError("EC2 billing row has no valid region")
        if not isinstance(instance, str) or not re.fullmatch(r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})", instance):
            raise ValueError("EC2 billing row has no valid instance ID")
        item = {"region": region, "instance_id": instance}
        if minutes is not None:
            if (isinstance(minutes, bool) or not math.isfinite(minutes)
                    or int(minutes) != minutes or not 0 <= minutes <= 1440):
                raise ValueError("EC2 billing minutes must be a whole number in 0..1440")
            item["cpu_sample_minutes"] = int(minutes)
        identities[region, instance] = item
    if not 1 <= len(identities) <= MAX_CANDIDATES:
        raise ValueError(f"EC2 inventory must contain 1..{MAX_CANDIDATES} distinct instances")
    return {
        "account_id": ACCOUNT_ID,
        "usage_date": day.isoformat(),
        "latest_usage_end": through.astimezone(UTC).isoformat(),
        "instances": [identities[key] for key in sorted(identities)],
    }


def fetch_inventory(day: date, *, client=None) -> dict:
    """Discover EC2 IDs, billed whole minutes and independent progress in one CUR scan."""
    validate_day(day)
    start, end = _utc_window(day)
    query = f"""
        WITH metered AS (
            SELECT line_item_usage_start_date < @end AND line_item_product_code = 'AmazonEC2'
                     AND STARTS_WITH(line_item_operation, 'RunInstances')
                     AND REGEXP_CONTAINS(line_item_usage_type,
                             r'(^|[-:])(BoxUsage|SpotUsage|DedicatedUsage|HostBoxUsage):') AS candidate,
                   NULLIF(product_region_code, '') AS region, line_item_resource_id AS instance_id,
                   NULLIF(identity_line_item_id, '') AS line_id,
                   line_item_usage_start_date AS usage_start, line_item_usage_end_date AS usage_end,
                   line_item_usage_amount AS usage_amount, pricing_unit,
                   line_item_operation, line_item_usage_type, line_item_line_item_type,
                   DATE(line_item_usage_start_date) AS source_day,
                   CASE WHEN LOWER(pricing_unit) IN ('hrs', 'hour', 'hours') THEN line_item_usage_amount * 60
                        WHEN LOWER(pricing_unit) IN ('min', 'minute', 'minutes') THEN line_item_usage_amount
                        WHEN LOWER(pricing_unit) IN ('sec', 'second', 'seconds') THEN line_item_usage_amount / 60
                   END AS billed_minutes,
                   CAST(line_item_usage_amount AS BIGNUMERIC) *
                       CASE WHEN LOWER(pricing_unit) IN ('hrs', 'hour', 'hours') THEN 3600000000
                            WHEN LOWER(pricing_unit) IN ('min', 'minute', 'minutes') THEN 60000000
                            WHEN LOWER(pricing_unit) IN ('sec', 'second', 'seconds') THEN 1000000
                       END AS billed_microseconds,
                   IF(line_item_usage_end_date <= CURRENT_TIMESTAMP()
                      AND line_item_usage_end_date <= TIMESTAMP_ADD(line_item_usage_start_date, INTERVAL 1 DAY),
                      line_item_usage_end_date, NULL) AS metered_end
            FROM `{BILLING_TABLE}`
            WHERE line_item_usage_account_id = @account AND line_item_usage_amount > 0
              AND line_item_line_item_type IN ('Usage', 'DiscountedUsage', 'SavingsPlanCoveredUsage')
              AND line_item_usage_end_date > @start
              AND line_item_usage_end_date > line_item_usage_start_date
        ), deduplicated AS (
            SELECT DISTINCT * FROM metered
        ), line_metadata AS (
            -- Count source-day versions before collapsing stable metadata across days.
            SELECT DISTINCT line_id, region, instance_id, pricing_unit,
                            line_item_operation, line_item_usage_type, line_item_line_item_type,
                            COUNT(*) OVER (PARTITION BY line_id, source_day) AS versions
            FROM deduplicated WHERE candidate
        ), line_versions AS (
            SELECT line_id, MAX(versions) AS versions, COUNT(*) AS metadata_count
            FROM line_metadata GROUP BY line_id
        ), intervals AS (
            SELECT *, usage_start < @start OR usage_end > @end AS cross_day,
                   MAX(usage_end) OVER (PARTITION BY candidate, region, instance_id
                       ORDER BY usage_start, usage_end ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prior_end,
                   CASE WHEN usage_start >= @start AND usage_end <= @end THEN billed_minutes
                        WHEN metered_end IS NOT NULL
                             AND billed_microseconds = TIMESTAMP_DIFF(usage_end, usage_start, MICROSECOND)
                        THEN TIMESTAMP_DIFF(LEAST(usage_end, @end), GREATEST(usage_start, @start), MICROSECOND)
                             / 60000000.0
                   END AS minutes
            FROM deduplicated
        ), grouped AS (
            SELECT candidate, IF(candidate, region, NULL) AS region, IF(candidate, instance_id, NULL) AS instance_id,
                   MAX(metered_end) AS latest,
                   CASE WHEN COUNT(line_id) <> COUNT(*) OR COUNT(minutes) <> COUNT(*)
                                  OR MAX(versions) > 1 OR MAX(metadata_count) > 1 OR SUM(minutes) > 1440
                                  OR (COUNTIF(cross_day) > 0 AND COUNTIF(usage_start < prior_end) > 0) THEN NULL
                        ELSE FLOOR(SUM(minutes)) END AS cpu_sample_minutes
            FROM intervals LEFT JOIN line_versions USING (line_id) GROUP BY 1, 2, 3
        )
        SELECT region, instance_id, usage_end, cpu_sample_minutes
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
    return _inventory(day, through, ((row["region"], row["instance_id"], row.get("cpu_sample_minutes"))
                                     for row in rows))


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
        if avg is None or peak is None:
            continue  # No measured pair for this machine; other pairs may be usable.
        if not (math.isfinite(avg) and math.isfinite(peak)):
            raise ValueError("CloudWatch returned incomplete or invalid CPU statistics")
        if not (0 <= avg <= peak + 1e-9 and 0 <= peak <= 100):
            raise ValueError("CloudWatch returned inconsistent CPU statistics")
        yield instance, {"cpu_avg_percent": avg, "cpu_peak_percent": peak}


class EC2Reader:
    """Read native CloudWatch CPU pairs for one regional group of machine tasks."""

    def __init__(self, session=None):
        self.session = session or boto3.Session()
        sts = self.session.client("sts", region_name="us-east-1", config=READ_CONFIG)
        if sts.get_caller_identity()["Account"] != ACCOUNT_ID:
            raise ValueError(f"AWS caller must belong to account {ACCOUNT_ID}")
        self.clients = {}

    def daily(self, day, region, instance_ids):
        if not 1 <= len(instance_ids) <= 500 // len(STATS):
            raise ValueError("EC2 daily query exceeds CloudWatch batch limits")
        if region not in self.clients:
            self.clients[region] = self.session.client("cloudwatch", region_name=region, config=READ_CONFIG)
        return dict(_daily_metrics(self.clients[region], instance_ids, *_utc_window(day)))
