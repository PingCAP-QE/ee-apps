"""Execute the CUR selection offline, adapting only BigQuery functions to SQLite."""

import re
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from cost_insight.utilization import aws, policy


def test_terminal_fleet_uses_independent_completed_metered_usage():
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
               line_item_usage_amount, line_item_usage_start_date, line_item_usage_end_date)""")

    def add(
        left, right, *, service="Other", kind="Usage", account=aws.ACCOUNT_ID, instance="other"
    ):
        db.execute(
            "INSERT INTO cur VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                account,
                service,
                "RunInstances",
                "BoxUsage:m5",
                kind,
                "us-east-1",
                instance,
                1,
                left.isoformat(),
                right.isoformat(),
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
                    "region": r,
                    "instance_id": i,
                    "usage_end": datetime.fromisoformat(t) if t else None,
                }
                for r, i, t in rows
            ]
        )

    client = SimpleNamespace(query=query)
    try:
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
        assert snapshot["instances"] == [{"region": "us-east-1", "instance_id": "i-00000001"}]
        assert snapshot["latest_usage_end"] == (end + timedelta(hours=1)).isoformat()
    finally:
        db.close()
