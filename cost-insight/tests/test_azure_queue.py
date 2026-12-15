"""Azure complete-message worker: real SQL and injected cloud/queue boundaries."""
import copy
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, inspect, select

from cost_insight.jobs import cli
from cost_insight.utilization import azure, azure_queue, transport
from cost_insight.utilization.schema import machines
from test_azure_utilization import HTTP, VMSS, Credential, native_response, profile

NOW = datetime(2026, 12, 9, tzinfo=UTC)


@pytest.fixture
def engine(tmp_path):
    database = create_engine(f"sqlite:///{tmp_path}/azure.db")
    machines.create(database)
    yield database
    database.dispose()


def message(**changes):
    return {
        "account_id": azure.ACCOUNT_ID,
        "region": "westus3",
        "resource_class": "azure_vmss",
        "machine_id": VMSS,
        "usage_date": "2026-12-07",
        "retry": 0,
        **changes,
    }


def test_complete_message_writes_without_task_or_state_tables(engine):
    reader = azure.AzureReader(credential=Credential(), opener=HTTP(native_response()))
    assert azure_queue.handle_message(engine, message(), reader, now=NOW) == "done"
    with engine.connect() as connection:
        row = connection.execute(select(machines)).mappings().one()
    assert row["machine_id"] == VMSS
    assert row["cpu_percent_sum"] == pytest.approx(2.2132847222222223)
    assert row["cpu_peak_percent"] == 3.5
    assert (row["memory_percent_sum"], row["memory_peak_percent"]) == (14, 14)
    assert (row["cpu_sample_minutes"], row["memory_sample_minutes"]) == (0, 0)
    assert inspect(engine).get_table_names() == ["machine_utilization_daily"]


class Queue:
    """Only the Kafka boundary is replaced; SQL and worker logic stay real."""

    def __init__(self, messages=()):
        self.pending = list(messages)
        self.sent = []
        self.acked = []
        self.current = None
        self.send_error = self.commit_error = None

    def publish(self, value, *, key=None):
        if self.send_error:
            raise self.send_error
        self.sent.append((copy.deepcopy(value), key))
        self.pending.append(copy.deepcopy(value))

    def poll(self, **kwargs):
        assert kwargs["max_records"] == 1
        if not self.pending:
            return {}
        self.current = self.pending.pop(0)
        return {"partition": [SimpleNamespace(value=self.current)]}

    def commit(self):
        if self.commit_error:
            raise self.commit_error
        self.acked.append(copy.deepcopy(self.current))

    def close(self):
        pass


def source(payload=None):
    return azure.AzureReader(credential=Credential(), opener=HTTP(payload or native_response()))


def test_billing_snapshot_publishes_complete_messages_without_a_database():
    queue = Queue()
    snapshot = {"account_id": azure.ACCOUNT_ID, "usage_date": "2026-12-07", "instances": [
        {"region": "westus3", "resource_class": "azure_vmss", "machine_id": VMSS,
         "billed_minutes": 720, "memory_supported": True}]}
    assert azure_queue.publish_day(snapshot, queue, recompute=True) == 1
    payload, key = queue.sent[0]
    assert payload == message(billed_minutes=720, memory_supported=True, recompute=True)
    assert key == f"{azure.ACCOUNT_ID}|2026-12-07|{VMSS}".encode()
    assert "task_id" not in payload


def test_entire_inventory_is_validated_before_any_publish():
    queue = Queue()
    snapshot = {"account_id": azure.ACCOUNT_ID, "usage_date": "2026-12-07", "instances": [
        {"region": "westus3", "resource_class": "azure_vmss", "machine_id": VMSS},
        {"region": "unknown", "resource_class": "azure_vmss", "machine_id": VMSS}]}
    with pytest.raises(ValueError):
        azure_queue.publish_day(snapshot, queue)
    assert queue.sent == []


def test_three_message_retries_then_exhausted_error_is_retired(engine, caplog):
    queue = Queue([message()])
    reader = Mock()
    reader.daily.side_effect = TimeoutError("source unavailable")
    result = azure_queue.consume(engine, reader, queue, queue, now=NOW)
    assert result == {"processed": 5, "done": 0, "retry": 4, "failed": 1, "invalid": 0}
    assert [payload["retry"] for payload, _ in queue.sent] == [1, 2, 3, 4]
    assert len(queue.acked) == 5 and reader.daily.call_count == 4
    assert "exhausted" in caplog.text.lower()
    with engine.connect() as connection:
        assert connection.execute(select(machines)).first() is None


def test_committed_sql_with_lost_reply_requeues_without_duplicate_rows(engine, monkeypatch):
    commit = engine.dialect.do_commit
    first = True

    def lost_reply(connection):
        nonlocal first
        commit(connection)
        if first:
            first = False
            raise OSError("injected lost database commit reply")

    monkeypatch.setattr(engine.dialect, "do_commit", lost_reply)
    queue = Queue([message()])
    result = azure_queue.consume(engine, source(), queue, queue, now=NOW)
    assert result["retry"] == 1 and result["done"] == 1
    assert [payload["retry"] for payload, _ in queue.sent] == [1]
    with engine.connect() as connection:
        row = connection.execute(select(machines)).mappings().one()
    assert row["cpu_peak_percent"] == 3.5 and row["memory_peak_percent"] == 14


def test_confirmed_unsupported_memory_is_not_fabricated_as_zero(engine):
    payload = native_response()
    payload["values"][0]["value"][1]["timeseries"] = []
    assert azure_queue.handle_message(engine, message(memory_supported=False), source(payload), now=NOW) == "done"
    with engine.connect() as connection:
        row = connection.execute(select(machines)).mappings().one()
    assert row["cpu_peak_percent"] == 3.5 and row["memory_peak_percent"] is None


def test_retry_enqueue_failure_does_not_acknowledge_original(engine):
    queue = Queue([message()])
    queue.send_error = ConnectionError("Kafka unavailable")
    reader = Mock()
    reader.daily.side_effect = TimeoutError("source unavailable")
    with pytest.raises(ConnectionError):
        azure_queue.consume(engine, reader, queue, queue, now=NOW)
    assert queue.acked == [] and queue.sent == []


def test_write_commit_before_kafka_failure_can_be_redelivered(engine):
    queue = Queue([message()])
    queue.commit_error = ConnectionError("lost commit reply")
    with pytest.raises(ConnectionError):
        azure_queue.consume(engine, source(), queue, queue, now=NOW)
    queue = Queue([message(), message()])
    assert azure_queue.consume(engine, source(), queue, queue, now=NOW)["done"] == 2
    with engine.connect() as connection:
        rows = connection.execute(select(machines)).mappings().all()
    assert len(rows) == 1 and rows[0]["cpu_peak_percent"] == 3.5


def test_missing_pairs_are_na_and_retried_without_erasing_saved_pairs(engine):
    payload = native_response()
    payload["values"][0]["value"][1]["timeseries"][0]["data"][0] = {"timeStamp": "2026-12-07T00:00:00Z"}
    with pytest.raises(azure_queue.MissingMetrics):
        azure_queue.handle_message(engine, message(billed_minutes=720), source(payload), now=NOW)
    with engine.connect() as connection:
        partial = connection.execute(select(machines)).mappings().one()
    assert partial["cpu_peak_percent"] == 3.5 and partial["memory_peak_percent"] is None
    assert partial["cpu_sample_minutes"] == 720
    payload = native_response()
    payload["values"][0]["value"][0]["timeseries"][0]["data"][0].update(average=66, maximum=88)
    azure_queue.handle_message(engine, message(retry=1), source(payload), now=NOW)
    with engine.connect() as connection:
        full = connection.execute(select(machines)).mappings().one()
    assert full["cpu_percent_sum"] == pytest.approx(2.2132847222222223)
    assert full["memory_peak_percent"] == 14 and full["cpu_sample_minutes"] == 720


def test_explicit_recompute_replaces_values_and_can_reduce_known_billing_minutes(engine):
    azure_queue.handle_message(engine, message(billed_minutes=720), source(), now=NOW)
    payload = native_response()
    payload["values"][0]["value"][0]["timeseries"][0]["data"][0].update(minimum=0, average=0, maximum=0)
    azure_queue.handle_message(engine, message(billed_minutes=660, recompute=True), source(payload), now=NOW)
    with engine.connect() as connection:
        row = connection.execute(select(machines)).mappings().one()
    assert (row["cpu_percent_sum"], row["cpu_peak_percent"]) == (0, 0)
    assert (row["cpu_sample_minutes"], row["memory_sample_minutes"]) == (660, 660)
    assert row["memory_peak_percent"] == 14


def test_fresh_recompute_missing_data_is_not_success_and_does_not_erase_old_values(engine):
    azure_queue.handle_message(engine, message(), source(), now=NOW)
    payload = native_response()
    for metric in payload["values"][0]["value"]:
        metric["timeseries"] = []
    with pytest.raises(azure_queue.MissingMetrics):
        azure_queue.handle_message(engine, message(recompute=True), source(payload), now=NOW)
    with engine.connect() as connection:
        row = connection.execute(select(machines)).mappings().one()
    assert (row["cpu_peak_percent"], row["memory_peak_percent"]) == (3.5, 14)


@pytest.mark.parametrize("changes", [
    {"retry": -1}, {"retry": True}, {"retry": 1.5}, {"retry": "1"},
    {"account_id": "other"}, {"region": "unknown"}, {"usage_date": "2026-12-7"},
    {"memory_supported": 1}, {"recompute": "yes"}, {"billed_minutes": True},
    {"billed_minutes": 1441}, {"secret": "not allowed"},
])
def test_invalid_complete_messages_are_rejected_before_source_or_sql(engine, changes):
    reader = Mock()
    with pytest.raises((ValueError, TypeError)):
        azure_queue.handle_message(engine, message(**changes), reader, now=NOW)
    reader.daily.assert_not_called()


def test_malformed_json_is_logged_and_retired_without_source_access(engine, caplog):
    queue = Queue([b"{", json.dumps(message()).encode()])
    result = azure_queue.consume(engine, source(), queue, queue, now=NOW)
    assert result["invalid"] == 1 and result["done"] == 1
    assert len(queue.acked) == 2 and "invalid" in caplog.text.lower()


def test_expired_message_has_a_finite_retry_chain_and_no_source_access(engine):
    reader = Mock()
    queue = Queue([message(usage_date="2020-01-01")])
    result = azure_queue.consume(engine, reader, queue, queue, now=NOW)
    assert result["failed"] == 1 and result["retry"] == 4
    reader.daily.assert_not_called()


def test_invalid_poll_batch_cannot_advance_past_unprocessed_messages(engine):
    consumer = Mock()
    consumer.poll.return_value = {"partition": [SimpleNamespace(value=message()), SimpleNamespace(value=message())]}
    with pytest.raises(ValueError, match="one"):
        azure_queue.consume(engine, source(), consumer, Queue(), now=NOW)
    consumer.commit.assert_not_called()


@pytest.fixture
def profile_path(tmp_path, monkeypatch):
    path = tmp_path / "azure-profile.json"
    path.write_text(json.dumps(profile(billing_timezone="UTC", billing_evidence_reference="offline",
                                       replay_days=90)))
    monkeypatch.setenv("UTILIZATION_KAFKA_TOPIC", "azure-utilization-test")
    monkeypatch.setenv("UTILIZATION_KAFKA_GROUP", "azure-utilization-test-workers")
    return path


def test_cli_publishes_azure_day_without_database_or_execution_registry(profile_path, monkeypatch, capsys):
    producer = Mock()
    snapshot = {"account_id": azure.ACCOUNT_ID, "usage_date": "2026-12-07", "instances": [
        {"region": "westus3", "resource_class": "azure_vmss", "machine_id": VMSS}]}
    monkeypatch.setattr(azure, "fetch_inventory", Mock(return_value=snapshot))
    monkeypatch.setattr(transport, "Producer", lambda: producer)
    monkeypatch.setattr(cli, "build_engine", lambda *a, **kw: pytest.fail("publisher accessed database"))
    assert cli.main(["plan-azure-utilization", "--profile", str(profile_path),
                     "--usage-day", "2026-12-07", "--recompute"]) == 0
    assert json.loads(capsys.readouterr().out)["sent"] == 1
    assert producer.publish.call_args.args[0] == message(billed_minutes=None, memory_supported=True, recompute=True)
    producer.close.assert_called_once()


def test_cli_worker_uses_complete_messages_and_only_fact_table(engine, profile_path, monkeypatch, capsys):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(azure, "datetime", Clock)
    queue = Queue([message()])
    monkeypatch.setenv("COST_INSIGHT_DB_URL", str(engine.url))
    monkeypatch.setattr(cli, "build_engine", lambda *a, **kw: engine)
    monkeypatch.setattr(transport, "consumer", lambda: queue)
    monkeypatch.setattr(transport, "Producer", lambda: queue)
    reader = source()
    monkeypatch.setattr(azure, "AzureReader", lambda *a, **kw: reader)
    assert cli.main(["azure-utilization-worker", "--profile", str(profile_path), "--limit", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["done"] == 1
    assert inspect(engine).get_table_names() == ["machine_utilization_daily"]


def test_publisher_dry_run_needs_no_database_or_kafka(profile_path, monkeypatch, capsys):
    monkeypatch.setattr(azure, "fetch_inventory", lambda *a, **kw: {"instances": [{"machine_id": VMSS}]})
    monkeypatch.setattr(cli, "build_engine", lambda *a, **kw: pytest.fail("dry-run accessed DB"))
    monkeypatch.setattr(transport, "Producer", lambda: pytest.fail("dry-run accessed Kafka"))
    assert cli.main(["plan-azure-utilization", "--profile", str(profile_path),
                     "--usage-day", "2026-12-07", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["sent"] == 0


def test_azure_worker_refuses_default_shared_business_topic(engine, profile_path, monkeypatch):
    monkeypatch.setenv("COST_INSIGHT_DB_URL", str(engine.url))
    monkeypatch.setenv("UTILIZATION_KAFKA_TOPIC", "tencent-utilization-tasks")
    monkeypatch.setattr(cli, "build_engine", lambda *a, **kw: pytest.fail("invalid scope accessed DB"))
    monkeypatch.setattr(transport, "Producer", lambda: pytest.fail("invalid scope accessed Kafka"))
    assert cli.main(["azure-utilization-worker", "--profile", str(profile_path)]) == 1
