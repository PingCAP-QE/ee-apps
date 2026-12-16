"""Real Azure parser/handler/SQLite and transport; only external I/O is injected."""
import copy
import importlib.util
import io
import json
import socket
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from pymysql.err import OperationalError as MySQLOperationalError
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import OperationalError

from cost_insight.utilization import azure, azure_queue, transport
from cost_insight.utilization import azure_backfill_worker as worker
from cost_insight.utilization.schema import machines
from test_azure_utilization import HTTP, VMSS, Credential, native_response

DAY = "2026-12-07"


class Observed:
    """Reader protocol stand-in; offline acceptance also runs frozen ops' oracle."""

    def __init__(self, reader):
        self.reader, self.last = reader, None

    def daily(self, *args, **kwargs):
        self.last = self.reader.daily(*args, **kwargs)
        return self.last


class Broker:
    def __init__(self, messages):
        self.messages = copy.deepcopy(messages)
        self.position = 0
        self.trace = []
        self.polls = []
        self.send_error = self.commit_error = None
        self.publish_unknown = False
        self.bypass = []
        self.acked = []

    def poll(self, **kwargs):
        assert kwargs == {"timeout_ms": 1000, "max_records": 1}
        if self.position == len(self.messages):
            return {}
        self.current = self.messages[self.position]
        self.polls.append(copy.deepcopy(self.current))
        return {0: [SimpleNamespace(value=json.dumps(self.current).encode())]}

    def publish(self, message, *, key=None):
        self.trace.append("publish_start")
        assert key == azure_queue.message_key(message)
        if self.publish_unknown:
            self.messages.append(copy.deepcopy(message))
        if self.send_error:
            raise self.send_error
        self.messages.append(copy.deepcopy(message))
        self.trace.append("publish_confirm")

    def commit(self):
        self.trace.append("ack_start")
        if self.commit_error:
            raise self.commit_error
        self.acked.append(copy.deepcopy(self.current))
        self.position += 1
        self.trace.append("ack_confirm")

    def record(self, entry):
        self.trace.append("bypass_persist")
        self.bypass.append(copy.deepcopy(entry))


def message(**changes):
    return {"account_id": azure.ACCOUNT_ID, "region": "westus3", "machine_id": VMSS,
            "resource_class": "azure_vmss", "usage_date": DAY, "retry": 0, **changes}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*args, **kwargs):
        pytest.fail("external network is forbidden")

    for owner, name in ((socket.socket, "connect"), (socket.socket, "connect_ex"),
                        (socket, "create_connection"), (socket, "getaddrinfo")):
        monkeypatch.setattr(owner, name, denied)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, tzinfo=UTC)

    monkeypatch.setattr(azure, "datetime", Clock)


@pytest.fixture
def engine():
    db = create_engine("sqlite:///:memory:")
    machines.create(db)
    yield db
    db.dispose()


def source(payload=None, opener=None):
    native = azure.AzureReader(credential=Credential(), opener=opener or HTTP(payload or native_response()))
    return Observed(native)


def run(engine, broker, reader=None, counter=0, record=None, day=DAY):
    return worker.process_one(engine, reader or source(), broker, broker, day=day,
                              replay_days=90, record_bypass=record or broker.record,
                              consecutive_db_errors=counter)


def rows(engine):
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(select(machines)).mappings()]


def db_error(code=2013, text="sensitive SQL password token", *, timeout=False):
    return OperationalError("SECRET SQL", {"password": "SECRET"},
                            MySQLOperationalError(code, text + (" read timeout" if timeout else "")),
                            connection_invalidated=code in {2006, 2013})


def inject(engine, *, phase, code=2013, times=1, target=VMSS, timeout=False):
    state = {"count": 0, "target_selects": 0}

    @event.listens_for(engine, "before_cursor_execute")
    def fault(connection, cursor, statement, parameters, context, executemany):
        if target not in parameters:
            return
        if statement.startswith("SELECT"):
            state["target_selects"] += 1
            # Each complete call: pre-read, handler class SELECT, saved SELECT, post-read.
            selected = {"pre_read": 1, "transaction_read": 2, "post_read": 4}.get(phase)
            hit = selected is not None and state["target_selects"] % 4 == selected % 4
        else:
            hit = phase == "insert" and statement.startswith("INSERT")
        if hit and state["count"] < times:
            state["count"] += 1
            # A failed attempt has no later SELECTs, reset numbering for next poll.
            state["target_selects"] = 0
            raise db_error(code, timeout=timeout)

    return state


def test_done_and_duplicate_preserve_original_values_and_unknown_duration(engine):
    broker = Broker([message(), message()])
    reader = source()
    first = run(engine, broker, reader, counter=3)
    assert first == {"status": "done", "region": "westus3", "machine_id": VMSS,
                     "resource_class": "azure_vmss", "retry": 0, "inserted": True,
                     "consecutive_db_errors": 0}
    payload = native_response()
    payload["values"][0]["value"][0]["timeseries"][0]["data"][0].update(average=20, maximum=30)
    second = run(engine, broker, source(payload))
    assert second["status"] == "done" and not second["inserted"]
    row, = rows(engine)
    assert (row["cpu_percent_sum"], row["cpu_peak_percent"]) == (2.2132847222222223, 3.5)
    assert (row["memory_percent_sum"], row["memory_peak_percent"]) == (14, 14)
    assert (row["cpu_sample_minutes"], row["memory_sample_minutes"]) == (0, 0)
    assert run(engine, broker) is None


@pytest.mark.parametrize("phase", ["pre_read", "transaction_read", "insert", "post_read"])
@pytest.mark.parametrize("code,timeout", [(2006, False), (2013, False), (2013, True),
                                          (2006, True), (2003, False), (1205, False), (1213, False)])
def test_disconnect_or_transient_in_every_database_boundary_requeues_then_verifies(
        engine, phase, code, timeout):
    broker = Broker([message(), message(machine_id=VMSS[:-1] + "1")])
    state = inject(engine, phase=phase, code=code, timeout=timeout)

    def opener(request, **kwargs):
        identity = json.loads(request.data)["resourceids"][0]
        return HTTP(json.loads(json.dumps(native_response()).replace(VMSS, identity)))(request, **kwargs)

    reader = source(opener=opener)
    result = run(engine, broker, reader)
    assert result["status"] == "retry" and result["retry"] == 0
    assert result["consecutive_db_errors"] == 1 and result["db_code"] == code
    assert broker.trace == ["publish_start", "publish_confirm", "ack_start", "ack_confirm"]
    assert broker.messages[-1]["retry"] == 1
    assert run(engine, broker, reader, counter=1)["status"] == "done"
    assert run(engine, broker, reader)["status"] == "done"
    assert [m["retry"] for m in broker.polls] == [0, 0, 1]
    assert state["count"] == 1 and len(rows(engine)) == 2
    assert len(broker.bypass) == 0


@pytest.mark.parametrize("committed", [False, True])
def test_commit_unknown_is_reconciled_by_idempotent_queue_replay(engine, monkeypatch, committed):
    original = engine.dialect.do_commit
    injected = False

    def commit(connection):
        nonlocal injected
        if not injected:
            injected = True
            if committed:
                original(connection)
            raise db_error(2013)
        original(connection)

    monkeypatch.setattr(engine.dialect, "do_commit", commit)
    broker = Broker([message()])
    assert run(engine, broker)["status"] == "retry"
    assert len(rows(engine)) == int(committed)
    result = run(engine, broker, counter=1)
    assert result["status"] == "done" and result["inserted"] == (not committed)
    row, = rows(engine)
    assert row["cpu_peak_percent"] == 3.5 and row["memory_peak_percent"] == 14
    assert [m["retry"] for m in broker.acked] == [0, 1]


def test_existing_retry_one_has_three_attempts_left_then_bypass_not_retry_four(engine):
    broker = Broker([message(retry=1)])
    inject(engine, phase="insert", times=10)
    counter, results = 0, []
    while (result := run(engine, broker, counter=counter)) is not None:
        counter = result["consecutive_db_errors"]
        results.append(result)
    assert [r["status"] for r in results] == ["retry", "retry", "bypass"]
    assert [r["retry"] for r in results] == [1, 2, 3]
    assert [m["retry"] for m in broker.messages] == [1, 2, 3]
    entry, = broker.bypass
    assert entry["attempts"] == 4 and entry["phase"] == "handle_message" and entry["db_code"] == 2013
    assert entry["reason"] == "database_error" and entry["day"] == DAY
    assert broker.trace[-3:] == ["bypass_persist", "ack_start", "ack_confirm"]
    assert not rows(engine)


def test_missing_single_machine_bypasses_after_exactly_four_attempts_without_zero(engine):
    payload = native_response()
    payload["values"][0]["value"][1]["timeseries"] = []
    broker = Broker([message()])
    results = [run(engine, broker, source(payload)) for _ in range(4)]
    assert [r["status"] for r in results] == ["retry", "retry", "retry", "bypass"]
    assert [r["retry"] for r in results] == [0, 1, 2, 3]
    entry, = broker.bypass
    assert entry["reason"] == "missing_metrics" and entry["attempts"] == 4
    row, = rows(engine)
    assert row["cpu_peak_percent"] == 3.5 and row["memory_peak_percent"] is None
    assert run(engine, broker) is None


def test_retry_three_successful_write_but_postread_disconnect_is_unknown_not_absent(engine):
    broker = Broker([message(retry=3)])
    inject(engine, phase="post_read")
    result = run(engine, broker)
    assert result["status"] == "bypass" and result["reason"] == "verification_unavailable"
    assert result["inserted"] is False
    assert broker.bypass[0]["phase"] == "post_read" and broker.bypass[0]["db_code"] == 2013
    assert len(broker.messages) == 1 and len(rows(engine)) == 1
    assert rows(engine)[0]["memory_peak_percent"] == 14


def test_five_consecutive_db_failures_stop_before_requeue_bypass_or_ack(engine):
    broker = Broker([message(machine_id=VMSS[:-1] + str(i)) for i in range(6)])

    @event.listens_for(engine, "before_cursor_execute")
    def unavailable(connection, cursor, statement, parameters, context, executemany):
        raise db_error(2003)

    counter = 0
    for _ in range(4):
        result = run(engine, broker, counter=counter)
        assert result["status"] == "retry"
        counter = result["consecutive_db_errors"]
    with pytest.raises(worker.WorkerStopped, match='"consecutive_db_errors": 5'):
        run(engine, broker, counter=counter)
    assert len(broker.acked) == 4 and len(broker.messages) == 10 and broker.bypass == []


@pytest.mark.parametrize("unknown", [False, True])
def test_retry_publish_failure_or_confirmation_unknown_never_acks(engine, unknown):
    broker = Broker([message()])
    broker.send_error = ConnectionError("Kafka unavailable")
    broker.publish_unknown = unknown
    inject(engine, phase="insert")
    with pytest.raises(ConnectionError):
        run(engine, broker)
    assert broker.acked == [] and "ack_start" not in broker.trace
    assert len(broker.messages) == 1 + int(unknown)


def test_bypass_persistence_failure_never_acks(engine):
    broker = Broker([message(retry=3)])
    inject(engine, phase="insert")

    def failed(entry):
        raise OSError("persistent ledger unavailable")

    with pytest.raises(OSError):
        run(engine, broker, record=failed)
    assert broker.acked == [] and len(broker.messages) == 1


def test_durable_bypass_is_redelivered_if_offset_commit_fails(engine):
    broker = Broker([message(retry=3)])
    inject(engine, phase="insert", times=2)
    broker.commit_error = ConnectionError("offset commit reply lost")
    with pytest.raises(ConnectionError):
        run(engine, broker)
    assert broker.position == 0 and len(broker.bypass) == 1
    broker.commit_error = None
    assert run(engine, broker)["status"] == "bypass"
    # The durable callback must reconcile the same stable identity and outcome;
    # observation timing is not a reason to overwrite or reject its first entry.
    stable = ("day", "account_id", "region", "machine_id", "resource_class", "retry",
              "attempts", "reason", "phase", "db_code", "http_status", "error_class")
    assert {key: broker.bypass[0][key] for key in stable} == {
        key: broker.bypass[1][key] for key in stable}
    assert broker.trace[:3] == ["bypass_persist", "ack_start", "bypass_persist"]
    assert broker.position == 1


def test_offset_commit_failure_then_redelivery_is_idempotent(engine):
    broker = Broker([message()])
    broker.commit_error = ConnectionError("commit ACK lost")
    with pytest.raises(ConnectionError):
        run(engine, broker)
    assert broker.position == 0 and len(rows(engine)) == 1
    broker.commit_error = None
    result = run(engine, broker)
    assert result["status"] == "done" and not result["inserted"] and len(rows(engine)) == 1


@pytest.mark.parametrize("changes", [{"usage_date": "2026-12-06"}, {"recompute": True},
                                     {"account_id": "wrong"}, {"region": "unknown"},
                                     {"retry": 4}, {"retry": -1}, {"billed_minutes": 20},
                                     {"memory_supported": False}, {"extra": "secret"}])
def test_invalid_or_foreign_message_stops_without_retirement(engine, changes):
    broker = Broker([message(**changes)])
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker)
    assert not rows(engine) and broker.acked == [] and broker.bypass == []
    assert len(broker.messages) == 1


@pytest.mark.parametrize("error", [RuntimeError("SECRET"), ValueError("raw mismatch SECRET"),
                                   db_error(1045), db_error(1142), db_error(1064)])
def test_unknown_auth_and_sql_errors_fail_closed_and_redacted(engine, error, caplog):
    broker = Broker([message()])

    def broken(*args, **kwargs):
        raise error

    reader = SimpleNamespace(last=None, daily=broken)
    with pytest.raises(worker.WorkerStopped) as caught:
        run(engine, broker, reader)
    assert "SECRET" not in str(caught.value) + caplog.text
    assert "password" not in str(caught.value) + caplog.text
    assert broker.acked == [] and broker.bypass == [] and len(broker.messages) == 1


@pytest.mark.parametrize("status", [401, 403, 404])
def test_source_auth_or_unconfirmed_missing_is_not_bypassed(engine, status, monkeypatch):
    monkeypatch.setattr(azure, "sleep", lambda _: None)

    def broken(request, **kwargs):
        raise HTTPError("https://secret", status, "SECRET", {}, io.BytesIO(b"{}"))

    broker = Broker([message(retry=3)])
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source(opener=broken))
    assert broker.acked == [] and broker.bypass == []


@pytest.mark.parametrize("status", [429, 503])
def test_recoverable_source_failure_has_bounded_queue_retries(engine, status, monkeypatch):
    monkeypatch.setattr(azure, "sleep", lambda _: None)

    def broken(request, **kwargs):
        raise HTTPError("https://secret", status, "SECRET", {}, io.BytesIO(b"{}"))

    broker = Broker([message()])
    for attempt in range(4):
        result = run(engine, broker, source(opener=broken), counter=2)
        assert result["status"] == ("retry" if attempt < 3 else "bypass")
        assert result["consecutive_db_errors"] == 0 and result["http_status"] == status
    assert broker.bypass[0]["reason"] == "source_transient"


@pytest.mark.parametrize("damage", ["missing_row", "raw_values", "duration", "class", "old_values", "invalid"])
def test_success_path_sql_or_raw_mismatch_is_fatal_even_on_last_attempt(engine, damage, monkeypatch):
    broker = Broker([message(retry=3)])
    if damage == "old_values":
        azure_queue.handle_message(engine, azure_queue.validate_message(message()), source(), replay_days=90)
    fact = worker._fact
    calls = 0

    def corrupted(db, msg):
        nonlocal calls
        calls += 1
        row = fact(db, msg)
        if calls == 2:
            if damage == "missing_row":
                return None
            if damage in {"raw_values", "old_values"}:
                row["cpu_peak_percent"] = 50
            if damage == "invalid":
                row["cpu_percent_sum"] = -1
                # Keep equality so the independent SQL range guard is exercised.
                reader.last[VMSS]["cpu_avg_percent"] = -1
            if damage == "duration":
                row["cpu_sample_minutes"] = 10
            if damage == "class":
                row["resource_class"] = "azure_vm"
        return row

    monkeypatch.setattr(worker, "_fact", corrupted)
    reader = source()
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, reader)
    assert broker.acked == [] and broker.bypass == []


def test_poll_bounds_and_input_validation(engine):
    broker = Broker([])
    for kwargs in ({"day": "bad"}, {"counter": -1}, {"counter": True}):
        with pytest.raises(ValueError):
            run(engine, broker, **kwargs)
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, counter=5)
    broker.poll = lambda **kwargs: {0: [SimpleNamespace(value=message())] * 2}
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker)
    assert broker.acked == []


def test_malformed_and_oversized_payloads_are_not_acked(engine):
    broker = Broker([])
    for raw in (b"{", b"x" * 4097, None):
        broker.poll = lambda raw=raw, **kwargs: {0: [SimpleNamespace(value=raw)]}
        with pytest.raises(worker.WorkerStopped):
            run(engine, broker)
    assert broker.acked == []


@pytest.mark.parametrize("fault_kind", ["one_disconnect", "persistent_disconnect", "missing_memory"])
def test_resume_existing_414_records_preserves_146_facts_and_isolates_target(engine, fault_kind):
    ids = [VMSS.rsplit("/", 1)[0] + "/" + str(i) for i in range(560)]
    target = ids[146]

    def opener(request, **kwargs):
        identity = json.loads(request.data)["resourceids"][0]
        payload = json.loads(json.dumps(native_response()).replace(VMSS, identity))
        if identity == target and fault_kind == "missing_memory":
            payload["values"][0]["value"][1]["timeseries"] = []
        return HTTP(payload)(request, **kwargs)

    reader = source(opener=opener)
    # Reproduce the frozen SQL146 / 413 untouched original messages + retry1.
    # No publisher, offset reset or deletion is involved in the resume.
    for identity in ids[:146]:
        azure_queue.handle_message(engine, message(machine_id=identity), reader, replay_days=90)
    baseline = copy.deepcopy(rows(engine))
    broker = Broker([message(machine_id=identity) for identity in ids[147:]]
                    + [message(machine_id=target, retry=1)])
    assert len(broker.messages) == 414
    if fault_kind != "missing_memory":
        inject(engine, phase="insert", target=target,
               times=1 if fault_kind == "one_disconnect" else 10)
    results, counter = [], 0
    while (result := run(engine, broker, reader, counter=counter)) is not None:
        results.append(result)
        counter = result["consecutive_db_errors"]
    saved = rows(engine)
    assert [row for row in saved if row["machine_id"] in ids[:146]] == baseline
    complete = {row["machine_id"] for row in saved
                if row["cpu_peak_percent"] is not None and row["memory_peak_percent"] is not None}
    done = {result["machine_id"] for result in results if result["status"] == "done"}
    if fault_kind == "one_disconnect":
        assert complete == set(ids) and done == set(ids[146:])
        assert not broker.bypass
    else:
        assert complete == set(ids) - {target} and done == set(ids[147:])
        assert len(broker.bypass) == 1 and broker.bypass[0]["machine_id"] == target
        assert [m["retry"] for m in broker.polls if m["machine_id"] == target] == [1, 2, 3]
    assert broker.position == len(broker.messages)
    assert all(m["retry"] <= 3 for m in broker.messages)


def test_script_entry_is_the_same_packaged_worker():
    script = Path(__file__).resolve().parents[1] / "scripts/azure_backfill_worker.py"
    spec = importlib.util.spec_from_file_location("legacy_worker", script)
    legacy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(legacy)
    assert legacy.process_one is worker.process_one
    assert legacy.WorkerStopped is worker.WorkerStopped
    assert legacy.DB_ERROR_LIMIT == worker.DB_ERROR_LIMIT


def test_released_transport_waits_for_broker_confirmation():
    trace = []

    class Future:
        def get(self, *, timeout):
            assert timeout == 20
            trace.append("confirmed")

    class Client:
        def send(self, topic, **kwargs):
            trace.append("send")
            return Future()

    producer = object.__new__(transport.Producer)
    producer.topic, producer.client = "azure-offline", Client()
    producer.publish(message(), key=azure_queue.message_key(message()))
    trace.append("returned")
    assert trace == ["send", "confirmed", "returned"]
