"""Execute the CUR selection offline, adapting only BigQuery functions to SQLite."""

import re
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from cost_insight.utilization import aws, policy


@pytest.fixture
def billing_source():
    day = policy.usage_date(datetime.now(UTC)) - timedelta(days=3)
    start, end = aws._utc_window(day)
    db = sqlite3.connect(":memory:")
    db.create_function("STARTS_WITH", 2, str.startswith)
    db.create_function("REGEXP_CONTAINS", 2, lambda s, pattern: bool(re.search(pattern, s)))
    db.create_function(
        "day_after", 1, lambda s: (datetime.fromisoformat(s) + timedelta(days=1)).isoformat()
    )
    db.execute("""CREATE TABLE cur(line_item_usage_account_id, line_item_product_code, line_item_operation,
               line_item_usage_type, line_item_line_item_type, product_region_code, line_item_resource_id,
               line_item_usage_amount, line_item_usage_start_date, line_item_usage_end_date,
               identity_line_item_id, pricing_unit)""")
    db.create_function("FLOOR", 1, lambda value: int(value) if value is not None else None)

    def add(
        left, right, *, service="Other", kind="Usage", account=aws.ACCOUNT_ID, instance="other",
        amount=1, unit="Hrs", line_id="default", region="us-east-1",
        operation="RunInstances", usage_type="BoxUsage:m5",
    ):
        db.execute(
            "INSERT INTO cur VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                account,
                service,
                operation,
                usage_type,
                kind,
                region,
                instance,
                amount,
                left.isoformat(),
                right.isoformat(),
                line_id,
                unit,
            ),
        )

    def query(sql, *, job_config):
        assert sql.count(aws.BILLING_TABLE) == 1
        sql = (
            re.sub(r"\bIF\(", "IIF(", sql)
            .replace(f"`{aws.BILLING_TABLE}`", "cur")
            .replace("r'(^|", "'(^|")
            .replace("CURRENT_TIMESTAMP()", ":now")
            .replace(
                "TIMESTAMP_ADD(line_item_usage_start_date, INTERVAL 1 DAY)",
                "day_after(line_item_usage_start_date)",
            )
        )
        params = {
            p.name: p.value.isoformat() if isinstance(p.value, datetime) else p.value
            for p in job_config.query_parameters
        }
        rows = db.execute(sql, {**params, "now": datetime.now(UTC).isoformat()}).fetchall()
        return SimpleNamespace(
            result=lambda **_: [
                {
                    "region": row[0],
                    "instance_id": row[1],
                    "usage_end": datetime.fromisoformat(row[2]) if row[2] else None,
                    "cpu_sample_minutes": row[3] if len(row) > 3 else None,
                }
                for row in rows
            ]
        )

    try:
        yield day, start, end, SimpleNamespace(query=query), add
    finally:
        db.close()


def test_terminal_fleet_uses_independent_completed_metered_usage(billing_source):
    day, start, end, client, add = billing_source
    add(start, start + timedelta(hours=1), service="AmazonEC2", instance="i-00000001")
    add(end, end + timedelta(hours=1), account="another")
    add(end, end + timedelta(hours=1), kind="Fee")
    add(start - timedelta(days=25), end + timedelta(hours=1))
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    add(tomorrow, tomorrow + timedelta(hours=1))
    with pytest.raises(ValueError, match="has not reached"):
        aws.fetch_inventory(day, client=client)
    add(end, end + timedelta(hours=1))  # Only non-EC2 metered usage advanced.
    snapshot = aws.fetch_inventory(day, client=client)
    assert snapshot["instances"] == [{"region": "us-east-1", "instance_id": "i-00000001",
                                       "cpu_sample_minutes": 60}]
    assert snapshot["latest_usage_end"] == (end + timedelta(hours=1)).isoformat()


def test_billed_usage_not_bucket_width_and_duplicate_lines_are_not_double_counted(billing_source):
    day, start, end, client, add = billing_source
    # Real CUR samples: both cover a one-hour bucket but bill ~60s and ~82s.
    for instance, amount in (("i-00000001", 0.016667), ("i-00000002", 0.0227779999)):
        for _ in range(2):  # Duplicate export of the same line ID.
            add(start, start + timedelta(hours=1), service="AmazonEC2", instance=instance,
                amount=amount, kind="SavingsPlanCoveredUsage", line_id=instance)
    add(end, end + timedelta(hours=1))
    snapshot = aws.fetch_inventory(day, client=client)
    assert snapshot["instances"] == [{"region": "us-east-1", "instance_id": instance,
                                       "cpu_sample_minutes": 1}
                                      for instance in ("i-00000001", "i-00000002")]


@pytest.mark.parametrize("unit,offset", [("GB", 0), ("Hrs", -30), (None, 0)])
def test_unknown_unit_or_cross_day_bucket_keeps_duration_unknown(billing_source, unit, offset):
    day, start, end, client, add = billing_source
    add(start + timedelta(minutes=offset), start + timedelta(hours=1), service="AmazonEC2",
        instance="i-00000001", amount=0.1, unit=unit)
    add(end, end + timedelta(hours=1))
    assert aws.fetch_inventory(day, client=client)["instances"] == [
        {"region": "us-east-1", "instance_id": "i-00000001"}]


@pytest.mark.parametrize("unit,amount,expected", [("Hrs", 0.01, 0), ("hours", 24, 1440),
                                                 ("second", 82, 1)])
def test_billing_units_and_whole_minute_limits(billing_source, unit, amount, expected):
    day, start, end, client, add = billing_source
    add(start, end, service="AmazonEC2", instance="i-00000001", amount=amount, unit=unit)
    add(end, end + timedelta(hours=1))
    assert aws.fetch_inventory(day, client=client)["instances"][0]["cpu_sample_minutes"] == expected


@pytest.mark.parametrize("line_id", [None, ""])
def test_missing_line_identity_keeps_duration_unknown(billing_source, line_id):
    day, start, end, client, add = billing_source
    add(start, start + timedelta(hours=1), service="AmazonEC2", instance="i-00000001", line_id=line_id)
    add(end, end + timedelta(hours=1))
    assert "cpu_sample_minutes" not in aws.fetch_inventory(day, client=client)["instances"][0]


def test_conflicting_versions_of_the_same_line_keep_duration_unknown(billing_source):
    day, start, end, client, add = billing_source
    for amount in (0.1, 0.2):
        add(start, start + timedelta(hours=1), service="AmazonEC2", instance="i-00000001", amount=amount)
    add(end, end + timedelta(hours=1))
    assert "cpu_sample_minutes" not in aws.fetch_inventory(day, client=client)["instances"][0]


@pytest.mark.parametrize("changed", ["start", "instance", "region", "unit", "operation", "usage_type", "kind"])
def test_conflicting_line_metadata_never_becomes_a_known_duration(billing_source, changed):
    day, start, end, client, add = billing_source
    base = {"service": "AmazonEC2", "instance": "i-00000001", "amount": 0.5, "line_id": "same-line"}
    add(start, start + timedelta(hours=2), **base)
    other = dict(base)
    left = start
    if changed == "start":
        left += timedelta(hours=1)
    elif changed == "instance":
        other["instance"] = "i-00000002"
    elif changed == "region":
        other["region"] = "us-west-2"
    elif changed == "unit":
        other.update(unit="minute", amount=30)
    elif changed == "operation":
        other["operation"] = "RunInstances:0002"
    elif changed == "usage_type":
        other["usage_type"] = "BoxUsage:c6a"
    else:
        other["kind"] = "SavingsPlanCoveredUsage"
    add(left, start + timedelta(hours=2), **other)
    add(end, end + timedelta(hours=1))
    assert all("cpu_sample_minutes" not in row for row in aws.fetch_inventory(day, client=client)["instances"])


def test_implausible_duration_does_not_block_the_remaining_cpu_inventory(billing_source):
    day, start, end, client, add = billing_source
    add(start, end, service="AmazonEC2", instance="i-00000001", amount=25, line_id="bad")
    add(start, end, service="AmazonEC2", instance="i-00000002", amount=1, line_id="good")
    add(end, end + timedelta(hours=1))
    assert aws.fetch_inventory(day, client=client)["instances"] == [
        {"region": "us-east-1", "instance_id": "i-00000001"},
        {"region": "us-east-1", "instance_id": "i-00000002", "cpu_sample_minutes": 60},
    ]


def test_whole_minutes_are_truncated_after_adding_distinct_runtime_lines(billing_source):
    day, start, end, client, add = billing_source
    for line_id in ("line-a", "line-b"):
        add(start, start + timedelta(hours=1), service="AmazonEC2", instance="i-00000001",
            amount=0.5, unit="minute", line_id=line_id)
    add(end, end + timedelta(hours=1))
    assert aws.fetch_inventory(day, client=client)["instances"][0]["cpu_sample_minutes"] == 1
