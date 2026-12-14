"""Formal narrow durable protocol checks on the same owned TiDB schema fixture."""

import os

import pytest
from sqlalchemy import and_

from cost_insight.utilization import azure_rounds, store
from cost_insight.utilization.schema import tasks
from test_azure_formal_tidb import (
    formal_tidb as formal_tidb,  # noqa: PLC0414 -- expose pytest fixture.
)
from test_azure_formal_tidb import seed

pytestmark = pytest.mark.skipif(
    os.environ.get("AZURE_FORMAL_SOCKET") is None, reason="owned private TiDB socket required"
)
EMPTY = {
    "cpu_avg_percent": None,
    "cpu_peak_percent": None,
    "memory_avg_percent": None,
    "memory_peak_percent": None,
}
VALUES = {
    "cpu_avg_percent": 0,
    "cpu_peak_percent": 100,
    "memory_avg_percent": 20,
    "memory_peak_percent": 40,
}


def test_actual_tidb_cancellation_atomicity_gc_and_epoch(formal_tidb, monkeypatch):
    engine, day = formal_tidb
    ids = seed(engine, day)
    rounds = azure_rounds.Rounds(engine, store.load_azure_state(engine)["lease_epoch"])
    header = rounds.create(day)
    _, refs = rounds.resume(day, header["round"])
    claim_op = azure_rounds.operation_id(header["round"])
    claims = rounds.claim(header["round"], refs, claim_op)
    settle_op = azure_rounds.operation_id(header["round"])
    daily = {machine: dict(EMPTY) for machine in ids}
    result = rounds.settle(header["round"], claims, daily, settle_op)
    assert all(value["legal"] and value["outcome"] == "retry" for value in result.values())
    assert (
        rounds.reconcile(
            header["round"],
            settle_op,
            "settle",
            request={"claims": claims, "daily": daily, "error": None},
        )
        == result
    )
    assert rounds.finish(day, header["round"], 0)["round_complete"]
    for _ in range(12):
        gc = rounds.gc(header["round"], batch=1)
        assert gc["removed"] <= 1
        if gc["finished"]:
            break
    assert gc["finished"]
    with pytest.raises(azure_rounds.Expired):
        rounds.reconcile(header["round"], settle_op, "settle")
    with pytest.raises(azure_rounds.Expired):
        rounds.create(day, header["round"])
    new = rounds.create(day)
    assert new["round"] == 2
    assert rounds.claim(new["round"], refs) == []  # Provider due remains authoritative.
    with engine.begin() as c:
        c.exec_driver_sql(
            "UPDATE utilization_task SET due_at=UTC_TIMESTAMP(6) WHERE status='retry'"
        )
    cancellation = azure_rounds.operation_id(new["round"])
    with pytest.raises(azure_rounds.KnownRollback):
        rounds.reconcile(new["round"], cancellation, "claim", request=sorted(refs))
    with pytest.raises(azure_rounds.KnownRollback):
        rounds.claim(new["round"], refs, cancellation)
    claims = rounds.claim(new["round"], refs)
    original = rounds.bulk

    def conditional_failure(c, table, patches, predicate=None):
        if table is tasks:
            predicate = and_(predicate, tasks.c.id == "f" * 64)
        return original(c, table, patches, predicate)

    monkeypatch.setattr(rounds, "bulk", conditional_failure)
    with pytest.raises(azure_rounds.Fenced, match="rowcount"):
        rounds.settle(new["round"], claims, {machine: dict(VALUES) for machine in ids})
    with engine.connect() as c:
        assert (
            c.exec_driver_sql(
                "SELECT COUNT(*) FROM machine_utilization_daily WHERE cpu_peak_percent IS NULL AND memory_peak_percent IS NULL"
            ).scalar_one()
            == 3
        )
        assert (
            c.exec_driver_sql(
                "SELECT COUNT(*) FROM azure_utilization_member WHERE round_no=2 AND completed_op IS NULL AND owner_op IS NOT NULL"
            ).scalar_one()
            == 3
        )
        assert (
            c.exec_driver_sql(
                "SELECT COUNT(*) FROM utilization_task WHERE status='running'"
            ).scalar_one()
            == 3
        )
        assert (
            c.exec_driver_sql(
                "SELECT COUNT(*) FROM azure_utilization_operation WHERE round_no=2 AND kind='settle'"
            ).scalar_one()
            == 0
        )
    monkeypatch.setattr(rounds, "bulk", original)
    state = store.load_azure_state(engine)
    store.configure_azure(engine, state["profile"], start_date=day, enabled=False)
    with pytest.raises(store.AzureCollectionDisabled):
        rounds.settle(new["round"], claims, {machine: dict(VALUES) for machine in ids})
