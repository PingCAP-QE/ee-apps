"""Actual formal CLI slot isolation and fresh-process remainder on private TiDB."""

import json
import os
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from cost_insight.jobs import cli
from cost_insight.jobs.azure_utilization_day import process_day
from cost_insight.utilization import azure
from test_azure_formal_tidb import (
    formal_tidb as formal_tidb,  # noqa: PLC0414 -- expose pytest fixture.
)
from test_azure_formal_tidb import reader_seam, seed, synthetic_opener

pytestmark = pytest.mark.skipif(
    os.environ.get("AZURE_FORMAL_SOCKET") is None, reason="owned private TiDB socket required"
)


def test_four_native_slots_own_credentials_and_claim_only_when_available(
    formal_tidb, monkeypatch, capsys
):
    from azure import identity

    engine, day = formal_tidb
    seed(engine, day, 12)
    barrier = threading.Barrier(4)
    lock = threading.Lock()
    credentials, calls, active = [], [], [0, 0]
    transport = synthetic_opener(engine, day, calls)

    class Credential:
        def __init__(self, **kwargs):
            assert (
                kwargs["connection_timeout"] == 10
                and kwargs["read_timeout"] == 30
                and kwargs["retry_total"] == 0
            )
            self.thread, self.closed = threading.get_ident(), False
            credentials.append(self)

        def get_token(self, scope):
            assert threading.get_ident() == self.thread and not self.closed
            return SimpleNamespace(token="synthetic-token-never-valid")

        def close(self):
            assert not self.closed
            self.closed = True

    def source(request, *, timeout):
        with lock:
            active[0] += 1
            active[1] = max(active[1], active[0])
        try:
            # Source reads occupy all four slots before any settlement. This
            # is synthetic latency, not a performance or production SLA claim.
            barrier.wait(timeout=5)
            return transport(request, timeout=timeout)
        finally:
            with lock:
                active[0] -= 1

    monkeypatch.setattr(identity, "WorkloadIdentityCredential", Credential)
    monkeypatch.setattr(azure, "build_opener", lambda *args: SimpleNamespace(open=source))
    argv = [
        "drain-azure-utilization-day",
        "--account-id",
        azure.ACCOUNT_ID,
        "--usage-day",
        str(day),
        "--concurrency",
        "4",
    ]
    assert cli.main(argv) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["processing_complete"] and receipt["measurement_complete"]
    assert active == [0, 4] and len(calls) == 4 and all(len(group) == 3 for group in calls)
    assert (
        len(credentials) == 4
        and len({c.thread for c in credentials}) == 4
        and all(c.closed for c in credentials)
    )
    assert len(engine._formal_cli_engines) == 1
    assert engine._formal_cli_engines[0].pool.size() == 4
    print(
        json.dumps(
            {
                "argv": argv,
                "exit": 0,
                "source_overlap": 4,
                "credential_slots": 4,
                "max_overflow": 0,
                "pool_timeout": 30,
                "receipt": receipt,
            }
        )
    )


def test_new_process_uses_fixed_remainder_not_retry_due_or_observed_memory(
    formal_tidb, monkeypatch, capsys
):
    engine, day = formal_tidb
    ids = seed(engine, day, 6)
    calls = []
    reader_seam(monkeypatch, engine, day, calls, empty=ids)
    stop = threading.Event()
    profile = {
        "account_id": azure.ACCOUNT_ID,
        "tenant_id": azure.TENANT_ID,
        "cloud": "AzureCloud",
        "credential": "workload_identity",
        "billing_timezone": "Asia/Shanghai",
        "replay_days": 2,
        "billing_evidence_reference": "synthetic-only",
        "metric_evidence_reference": "synthetic-only",
    }
    source = azure.AzureReader(profile)
    daily = source.daily

    def stopping(*args):
        response = daily(*args)
        stop.set()
        return response

    source.daily = stopping
    partial = process_day(engine, day, reader=source, stop=stop)
    assert not partial["processing_complete"] and len(calls) == 1
    attempted = set(calls[0])
    remaining = sorted(set(ids) - attempted)
    with engine.begin() as c:
        # Advance only the retry fixture's eligibility, not the round deadline.
        c.exec_driver_sql(
            "UPDATE utilization_task SET due_at=UTC_TIMESTAMP(6) WHERE status='retry'"
        )
    child = __file__.replace("test_azure_formal_runtime.py", "azure_formal_child.py")
    argv = [
        sys.executable,
        "-I",
        "-B",
        child,
        os.environ["AZURE_FORMAL_SOCKET"],
        str(day),
        str(partial["round_id"]),
        json.dumps(remaining),
    ]
    completed = subprocess.run(
        argv, env=dict(os.environ), capture_output=True, text=True, timeout=40, check=False
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    lines = [json.loads(line) for line in completed.stdout.splitlines() if line.startswith("{")]
    receipt, proof = lines[-2:]
    assert receipt["processing_complete"] and not receipt["measurement_complete"]
    assert receipt["missing_tasks"] == 3 and proof["actual_source_ids"] == remaining
    assert receipt["population_hash"] == partial["population_hash"]
    assert receipt["round_deadline"] == partial["round_deadline"]
    with engine.connect() as c:
        assert (
            c.exec_driver_sql(
                "SELECT COUNT(*) FROM azure_utilization_member WHERE completed_op IS NOT NULL"
            ).scalar_one()
            == 6
        )
        assert (
            c.exec_driver_sql(
                "SELECT COUNT(*) FROM utilization_task WHERE status='retry'"
            ).scalar_one()
            == 3
        )
    print(
        json.dumps(
            {
                "parent_partial": partial,
                "child_argv": argv,
                "child_exit": completed.returncode,
                "child_stdout": completed.stdout,
                "child_stderr": completed.stderr,
                "expected_unattempted": remaining,
                "previous_missing_not_reread": sorted(attempted),
            }
        )
    )
