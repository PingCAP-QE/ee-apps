"""Bill-discovered EC2 day inventory and native CloudWatch CPU day statistics."""

from __future__ import annotations

import json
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
from cost_insight.utilization import policy

ACCOUNT_ID = "946646677266"
BILLING_TABLE = "pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost"
MAX_CANDIDATES = 5_000
MAX_BILLING_BYTES = 2 * 1024**3
STATS = ("Average", "Maximum", "SampleCount")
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
    """Project EC2 runtime IDs from raw CUR once; the metrics job need not read BigQuery."""
    validate_day(day)
    start, end = _utc_window(day)
    # Later usage is evidence the feed has advanced, not an inventory candidate.
    # Group it into one bucket so the cursor and day IDs use the same bounded table read.
    query = f"""
        WITH runtime AS (
            SELECT line_item_usage_start_date < @end AS overlaps_day,
                   IF(line_item_usage_start_date < @end, NULLIF(product_region_code, ''), NULL) AS region,
                   IF(line_item_usage_start_date < @end, line_item_resource_id, NULL) AS instance_id,
                   MAX(line_item_usage_end_date) AS usage_end
            FROM `{BILLING_TABLE}`
            WHERE line_item_usage_account_id = @account
              AND line_item_product_code = 'AmazonEC2'
              AND STARTS_WITH(line_item_operation, 'RunInstances')
              AND line_item_usage_amount > 0
              AND line_item_line_item_type IN ('Usage', 'DiscountedUsage', 'SavingsPlanCoveredUsage')
              AND REGEXP_CONTAINS(line_item_usage_type,
                                  r'(^|[-:])(BoxUsage|SpotUsage|DedicatedUsage|HostBoxUsage):')
              AND line_item_usage_end_date > @start
              AND line_item_usage_end_date > line_item_usage_start_date
            GROUP BY 1, 2, 3
        )
        SELECT region, instance_id, usage_end
        FROM (SELECT overlaps_day, region, instance_id, MAX(usage_end) OVER () AS usage_end FROM runtime)
        WHERE overlaps_day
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
        vals = [points[f"m{i}"] for i in range(j * len(STATS), (j + 1) * len(STATS))
                if f"m{i}" in points]
        if not vals:
            yield instance, 0.0, 0, None
            continue
        if len(vals) != len(STATS) or not all(math.isfinite(v) for v in vals):
            raise ValueError("CloudWatch returned incomplete or invalid CPU statistics")
        avg, peak, count = vals
        if not (0 <= avg <= peak + 1e-9 and 0 <= peak <= 100 and 0 < count <= 2**31 - 1
                and count == int(count)):
            raise ValueError("CloudWatch returned inconsistent CPU statistics")
        yield instance, avg * count, int(count), peak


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
        # Three statistics for each metric; the API accepts at most 500 query entries.
        while batch := list(islice(instances, 500 // len(STATS))):
            for instance, total, count, peak in _daily_metrics(client, batch, start, end):
                rows.append({"region": region, "instance_id": instance, "cpu_percent_sum": total,
                             "cpu_sample_count": count, "cpu_peak_percent": peak})
    measured = sum(row["cpu_sample_count"] > 0 for row in rows)
    return {"account_id": ACCOUNT_ID, "usage_date": day.isoformat(),
            "latest_usage_end": inventory["latest_usage_end"], "candidate_count": len(rows),
            "measured_count": measured, "missing_count": len(rows) - measured, "rows": rows}


_INVENTORY_TABLE = "aws_ec2_utilization_inventory_day"
_DAILY_TABLE = "aws_ec2_utilization_daily"


def _key(day: date) -> dict:
    return {"account_id": ACCOUNT_ID, "usage_date": day.isoformat()}


def _load_inventory(connection, day: date, *, lock: bool = False) -> dict | None:
    suffix = " FOR UPDATE" if lock and connection.dialect.name != "sqlite" else ""
    raw = connection.execute(text(f"""
        SELECT inventory_json FROM {_INVENTORY_TABLE}
        WHERE account_id=:account_id AND usage_date=:usage_date{suffix}
    """), _key(day)).scalar_one_or_none()
    if raw is None:
        return None
    return normalize_inventory(day, json.loads(raw) if isinstance(raw, (str, bytes)) else raw)


def load_inventory(engine, day: date) -> dict:
    with engine.connect() as connection:
        snapshot = _load_inventory(connection, day)
    if snapshot is None:
        raise ValueError("No published AWS EC2 inventory for this usage day")
    return snapshot


def publish_inventory(engine, day: date, snapshot: dict) -> None:
    validate_day(day)
    snapshot = normalize_inventory(day, snapshot)
    with engine.begin() as connection:
        _write_inventory(connection, day, snapshot)


def _write_inventory(connection, day: date, snapshot: dict) -> None:
    previous = _load_inventory(connection, day, lock=True)
    params = {**_key(day), "inventory": json.dumps(snapshot)}
    if previous is None:
        connection.execute(text(f"""
            INSERT INTO {_INVENTORY_TABLE} (account_id, usage_date, inventory_json)
            VALUES (:account_id, :usage_date, :inventory)
        """), params)
    elif previous != snapshot:
        if previous["latest_usage_end"] > snapshot["latest_usage_end"]:
            raise ValueError("EC2 billing inventory would regress; refusing to replace it")
        before = {(row["region"], row["instance_id"]) for row in previous["instances"]}
        after = {(row["region"], row["instance_id"]) for row in snapshot["instances"]}
        if before - after:
            raise ValueError("EC2 billing inventory would remove known instances; review the correction")
        connection.execute(text(f"""
            UPDATE {_INVENTORY_TABLE} SET inventory_json=:inventory
            WHERE account_id=:account_id AND usage_date=:usage_date
        """), params)


def publish_report(
    engine, day: date, snapshot: dict, report: Mapping, *, publish_snapshot: bool = False,
) -> None:
    """Replace a day atomically, optionally committing its newly discovered inventory as well."""
    validate_day(day)
    snapshot = normalize_inventory(day, snapshot)
    rows = report["rows"]
    expected = {(row["region"], row["instance_id"]) for row in snapshot["instances"]}
    if not report["measured_count"]:
        raise ValueError("CloudWatch did not observe any EC2 instances; refusing empty replacement")
    if len(rows) != len(expected) or {(row["region"], row["instance_id"]) for row in rows} != expected:
        raise ValueError("AWS EC2 report does not match the inventory")
    if publish_snapshot and any(not row["cpu_sample_count"] for row in rows):
        raise ValueError("Cannot publish a new inventory with missing CPU observations")
    with engine.begin() as connection:
        if publish_snapshot:
            _write_inventory(connection, day, snapshot)
        elif _load_inventory(connection, day, lock=True) != snapshot:
            raise ValueError("AWS EC2 inventory changed during collection; retry the day")
        previous = connection.execute(text(f"""
            SELECT region, instance_id FROM {_DAILY_TABLE}
            WHERE account_id=:account_id AND usage_date=:usage_date AND cpu_sample_count > 0
        """), _key(day))
        old = {(row.region, row.instance_id) for row in previous}
        new_missing = {(row["region"], row["instance_id"]) for row in rows
                       if not row["cpu_sample_count"]}
        if old & new_missing:
            raise ValueError("CloudWatch lost previously observed CPU statistics; retry the day")
        connection.execute(text(f"""
            DELETE FROM {_DAILY_TABLE} WHERE account_id=:account_id AND usage_date=:usage_date
        """), _key(day))
        connection.execute(text(f"""
            INSERT INTO {_DAILY_TABLE} (account_id, usage_date, region, instance_id,
                                      cpu_percent_sum, cpu_sample_count, cpu_peak_percent)
            VALUES (:account_id, :usage_date, :region, :instance_id,
                    :cpu_percent_sum, :cpu_sample_count, :cpu_peak_percent)
        """), [{**row, **_key(day)} for row in rows])
