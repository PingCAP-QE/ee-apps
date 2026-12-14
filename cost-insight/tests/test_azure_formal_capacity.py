"""Bounded 5000-member creation and a three-member point lookup, no source calls."""

import json
import os

import pytest

from cost_insight.utilization import azure_rounds, store
from test_azure_formal_tidb import (
    formal_tidb as formal_tidb,  # noqa: PLC0414 -- expose pytest fixture.
)
from test_azure_formal_tidb import seed

pytestmark = pytest.mark.skipif(
    os.environ.get("AZURE_FORMAL_SOCKET") is None, reason="owned private TiDB socket required"
)


def test_fixed_population_maximum_uses_small_header_and_bounded_hot_group(formal_tidb):
    engine, day = formal_tidb
    seed(engine, day, 5000)
    rounds = azure_rounds.Rounds(engine, store.load_azure_state(engine)["lease_epoch"])
    header = rounds.create(day)
    assert header["count"] == 5000 and len(azure_rounds.encoded(header).encode()) <= 4096
    with engine.connect() as c:
        assert (
            c.exec_driver_sql(
                "SELECT COUNT(*) FROM azure_utilization_member WHERE round_no=1"
            ).scalar_one()
            == 5000
        )
        refs = (
            c.exec_driver_sql(
                "SELECT task_id FROM azure_utilization_member WHERE round_no=1 ORDER BY task_id LIMIT 3"
            )
            .scalars()
            .all()
        )
        # Only fixture-generated hex identifiers enter this literal EXPLAIN.
        assert all(len(ref) == 64 and all(ch in "0123456789abcdef" for ch in ref) for ref in refs)
        explain = c.exec_driver_sql(
            "EXPLAIN SELECT * FROM azure_utilization_member WHERE round_no=1 AND task_id IN ("
            + ",".join("'" + ref + "'" for ref in refs)
            + ")"
        ).all()
        assert any("Batch_Point_Get" in row[0] or "Point_Get" in row[0] for row in explain)
    assert len(rounds.claim(header["round"], refs)) == 3
    with engine.connect() as c:
        assert (
            c.exec_driver_sql(
                "SELECT COUNT(*) FROM utilization_task WHERE status='running'"
            ).scalar_one()
            == 3
        )
        assert (
            c.exec_driver_sql(
                "SELECT COUNT(*) FROM azure_utilization_operation WHERE round_no=1"
            ).scalar_one()
            == 2
        )
    print(
        json.dumps(
            {
                "population": 5000,
                "header_bytes": len(azure_rounds.encoded(header).encode()),
                "claimed": 3,
                "point_explain": [list(row) for row in explain],
                "source_calls": 0,
                "formal_migration_executed": False,
            }
        )
    )
