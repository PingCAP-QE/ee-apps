"""CLI, bounded pool, rebuild receipt and unchanged synchronous caller boundaries."""

import json
from datetime import date

import pytest
from sqlalchemy.exc import TimeoutError

from cost_insight.common import db
from cost_insight.common.config import get_settings
from cost_insight.jobs import azure_utilization_rebuild as rebuild
from cost_insight.jobs import cli
from cost_insight.jobs.azure_utilization_day import process_day
from cost_insight.utilization import azure, store
from test_azure_day_worker import EMPTY, Reader, seed
from test_azure_machine_jobs import DAY, A
from test_azure_utilization_rebuild import EPOCH, config

pytest_plugins = ["test_azure_machine_jobs"]


@pytest.fixture(autouse=True)
def isolated_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_cli_uses_explicit_bounded_pool_and_preserves_same_round(setup, monkeypatch, capsys):
    seed(setup, A)
    monkeypatch.setattr(cli, "build_engine", db.build_engine)
    reader = Reader({A: EMPTY})
    monkeypatch.setattr(azure, "AzureReader", lambda profile: reader)
    argv = [
        "drain-azure-utilization-day",
        "--account-id",
        azure.ACCOUNT_ID,
        "--usage-day",
        str(DAY),
    ]
    assert cli.main(argv) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["round_id"] == 1 and receipt["missing_tasks"] == 1
    assert cli.main(argv + ["--round-id", "1"]) == 0
    same = json.loads(capsys.readouterr().out)
    assert same["population_hash"] == receipt["population_hash"] and len(reader.calls) == 1
    # A new round does not override the provider retry due time.
    assert cli.main(argv) == 2
    assert not json.loads(capsys.readouterr().out)["processing_complete"]


def test_cli_source_error_keeps_resume_identity_without_source_payload(setup, monkeypatch, capsys):
    seed(setup, A)
    monkeypatch.setattr(cli, "build_engine", db.build_engine)
    monkeypatch.setattr(
        azure, "AzureReader", lambda profile: Reader(error=ValueError("SYNTHETIC_PRIVATE_PAYLOAD"))
    )
    assert (
        cli.main(
            [
                "drain-azure-utilization-day",
                "--account-id",
                azure.ACCOUNT_ID,
                "--usage-day",
                str(DAY),
            ]
        )
        == 1
    )
    output = capsys.readouterr().out
    receipt = json.loads(output)
    assert receipt["round_id"] == 1 and len(receipt["population_hash"]) == 64
    assert not receipt["processing_complete"] and "SYNTHETIC_PRIVATE_PAYLOAD" not in output


def test_pool_has_zero_overflow_and_actual_fifth_borrow_times_out(setup):
    engine = db.build_engine(get_settings(), pool_size=4, pool_timeout=1)
    assert engine.pool.size() == 4 and engine.pool._max_overflow == 0
    connections = [engine.connect() for _ in range(4)]
    try:
        with pytest.raises(TimeoutError):
            engine.connect()
    finally:
        for connection in connections:
            connection.close()
        engine.dispose()


@pytest.mark.parametrize("size,timeout", [(0, 1), (2, 1), (True, 1), (4, 0), (1, 0.5)])
def test_invalid_pool_configuration_rejected_without_connecting(setup, size, timeout):
    with pytest.raises(ValueError):
        db.build_engine(get_settings(), pool_size=size, pool_timeout=timeout)


def test_explicitly_unsupported_memory_is_not_missing_or_written_as_zero(setup):
    engine, _, profile, _ = setup
    profile = {**profile, "credential": "workload_identity"}
    store.configure_azure(engine, profile, start_date=DAY, enabled=True)
    token = store.begin_azure_plan(engine, DAY)
    store.plan_azure_day(
        engine,
        DAY,
        {
            "account_id": azure.ACCOUNT_ID,
            "usage_date": str(DAY),
            "instances": [
                {
                    "region": "westus3",
                    "machine_id": A,
                    "resource_class": "azure_vm",
                    "billed_minutes": None,
                    "memory_supported": False,
                }
            ],
        },
        token,
    )
    store.release_azure_plan(engine, DAY, token)
    receipt = process_day(
        engine, DAY, reader=Reader({A: {**EMPTY, "cpu_avg_percent": 0, "cpu_peak_percent": 100}})
    )
    assert receipt["processing_complete"] and receipt["measurement_complete"]
    assert (
        receipt["missing_tasks"] == receipt["memory_supported"] == receipt["memory_measured"] == 0
    )
    with engine.connect() as c:
        assert c.exec_driver_sql(
            "SELECT memory_percent_sum,memory_peak_percent FROM machine_utilization_daily"
        ).one() == (0, None)
    # Rebuild accepts the same supported-pair distinction, rather than forcing unsupported to zero/done memory.
    cfg = config(round_ids={"2026-12-07": receipt["round_id"]})
    context = {
        "epoch": receipt["lease_epoch"],
        "candidates": {str(DAY): 1},
        "populations": {str(DAY): receipt["population_hash"]},
    }
    progress = {
        key: 0
        for key in (
            "completed_days",
            "processed_candidates",
            "cpu_measured",
            "memory_measured",
            "missing_tasks",
        )
    }
    rebuild._accept(receipt, "day", DAY, cfg, context, progress)
    assert progress["completed_days"] == 1


def test_rebuild_transmits_only_explicit_round_and_day_concurrency():
    cfg, days = rebuild._config(config(concurrency=4, round_ids={"2026-11-01": 7}))
    first = rebuild._manifest(cfg, "day", days[0], "f" * 64, expected_epoch=EPOCH)
    second = rebuild._manifest(cfg, "day", days[1], "f" * 64, expected_epoch=EPOCH)
    args = first["spec"]["template"]["spec"]["containers"][0]["args"]
    assert (
        args[args.index("--round-id") + 1] == "7" and args[args.index("--concurrency") + 1] == "4"
    )
    assert "--round-id" not in second["spec"]["template"]["spec"]["containers"][0]["args"]
    canary = rebuild._manifest(cfg, "canary", days[0], "f" * 64, expected_epoch=EPOCH)
    assert "--concurrency" not in canary["spec"]["template"]["spec"]["containers"][0]["args"]


@pytest.mark.parametrize(
    "changes",
    [
        {"concurrency": 2},
        {"concurrency": True},
        {"round_ids": {"2026-11-01": 0}},
        {"round_ids": {"2026-11-03": 1}},
        {"round_ids": {"2026-11-01": True}},
    ],
)
def test_rebuild_rejects_unbounded_or_implicit_round_config(changes):
    with pytest.raises(ValueError):
        rebuild._config(config(**changes))


@pytest.mark.parametrize("damage", ["population", "round", "missing_population"])
def test_rebuild_day_requires_exact_planner_population_and_explicit_round(damage):
    cfg = config(round_ids={"2026-11-01": 7})
    context = {
        "epoch": EPOCH,
        "candidates": {"2026-11-01": 1},
        "populations": {"2026-11-01": "f" * 64},
    }
    receipt = {
        "account_id": azure.ACCOUNT_ID,
        "lease_epoch": EPOCH,
        "usage_day": "2026-11-01",
        "candidates": 1,
        "selected_tasks": 1,
        "mode": "day",
        "processing_complete": True,
        "canary_complete": False,
        "cpu_measured": 1,
        "memory_measured": 1,
        "memory_supported": 1,
        "missing_tasks": 0,
        "checkpoint_counts": {"done": 1},
        "population_hash": "f" * 64,
        "round_id": 7,
    }
    if damage == "population":
        receipt["population_hash"] = "a" * 64
    elif damage == "round":
        receipt["round_id"] = 8
    else:
        receipt.pop("population_hash")
    with pytest.raises(ValueError, match="population"):
        rebuild._accept(receipt, "day", date(2026, 11, 1), cfg, context, {})
