"""Synthetic-source acceptance child; never an installed/product command."""

import json
import os
import socket
import sys
import threading
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]
import coverage

measurement = coverage.Coverage(
    data_file=os.environ["COVERAGE_FILE"] + ".child-" + str(os.getpid()),
    source=[str(ROOT / "src/cost_insight")],
    branch=True,
    config_file=False,
)
measurement.start()
import pytest
from sqlalchemy import URL, create_engine

from cost_insight.jobs import cli
from cost_insight.utilization import azure, azure_rounds
from test_azure_formal_tidb import reader_seam

for module in (cli, azure, azure_rounds):
    assert Path(module.__file__).resolve().is_relative_to(ROOT / "src")
sock, day, number, expected_json = sys.argv[1:]
assert sock == os.environ["AZURE_FORMAL_SOCKET"]
connect_original = socket.socket.connect


def connect(self, address):
    assert self.family == socket.AF_UNIX and address == sock, "only exact owned socket is allowed"
    return connect_original(self, address)


def denied_egress(*args, **kwargs):
    raise RuntimeError("child forbids DNS, metadata and datagram egress")


socket.socket.connect = connect
socket.socket.sendto = denied_egress
socket.getaddrinfo = denied_egress
engine = create_engine(
    URL.create("mysql+pymysql", username="root", database="test", query={"unix_socket": sock}),
    pool_size=1,
    max_overflow=0,
    connect_args={"connect_timeout": 3, "read_timeout": 5, "write_timeout": 5},
)

engine._formal_held = threading.local()
patch = pytest.MonkeyPatch()
calls = []
reader_seam(patch, engine, date.fromisoformat(day), calls)
try:
    argv = [
        "drain-azure-utilization-day",
        "--account-id",
        azure.ACCOUNT_ID,
        "--usage-day",
        day,
        "--round-id",
        number,
    ]
    code = cli.main(argv)
    actual = sorted(machine for group in calls for machine in group)
    expected = sorted(json.loads(expected_json))
    assert actual == expected, {"expected": expected, "actual": actual}
    print(
        json.dumps(
            {
                "child_argv": argv,
                "exit": code,
                "expected_remaining": expected,
                "actual_source_ids": actual,
                "pid": os.getpid(),
            }
        )
    )
finally:
    patch.undo()
    engine.dispose()
    measurement.stop()
    measurement.save()
raise SystemExit(code)
