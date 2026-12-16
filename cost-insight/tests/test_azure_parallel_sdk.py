"""Actual pinned SDK readiness/wire regression, external boundaries remain offline."""
import json
import threading
from types import SimpleNamespace

import pytest
from kafka import errors
from kafka.client_async import KafkaClient
from kafka.cluster import ClusterMetadata
from kafka.consumer.subscription_state import SubscriptionState
from kafka.coordinator.consumer import ConsumerCoordinator
from kafka.future import Future
from kafka.protocol.metadata import MetadataResponse
from kafka.structs import OffsetAndMetadata
from sqlalchemy import event

from cost_insight.utilization import azure_parallel as scale
from test_azure_parallel import (
    START,
    TOPIC,
    TP,
    Broker,
    Sources,
    engine,
    offline,
    rows,
    run,
    worker,
)

__all__ = ['engine', 'offline']


class WireClient(KafkaClient):
    """Real 2.2.3 readiness, metadata scheduling and poll; replace only wire I/O.

    Requests and responses use native encode/decode. No constructor or sockets.
    """

    def __init__(self, monkeypatch):
        self.clock = [1000.0]
        import kafka.cluster
        monkeypatch.setattr(kafka.cluster.time, 'time', lambda: self.clock[0])
        self.cluster = ClusterMetadata()
        self.cluster._need_update = False
        self.cluster._last_successful_refresh_ms = 1000000.0
        self.cluster._last_refresh_ms = 1000000.0
        self._metadata_refresh_in_progress = False
        self._conns = {7: SimpleNamespace(connected=lambda: True, can_send_more=lambda: True)}
        self._lock = threading.RLock()
        self._closed = False
        self._connecting = set()
        self._topics = {TOPIC}
        self._idle_expiry_manager = SimpleNamespace(next_check_ms=lambda: float('inf'))
        self.config = {'api_version': (2, 0, 0), 'request_timeout_ms': 20000,
                       'retry_backoff_ms': 100, 'reconnect_backoff_ms': 50}
        self.offset = START
        self.requests = []
        self.poll_timeouts = []
        self.metadata_futures = []
        self.mode = 'good'
        self.expires_at_commit = None
        self.commit_calls = 0
        self.offset_fetch_calls = 0

    def _close(self):
        self._closed = True

    def maybe_connect(self, node_id, **kwargs):
        assert node_id == 7
        return True

    def least_loaded_node(self):
        return 7

    def in_flight_request_count(self):
        return len(self.metadata_futures)

    def _poll(self, timeout):
        self.poll_timeouts.append(timeout)

    def _fire_pending_completed_requests(self):
        return []

    def send(self, node_id, request, **kwargs):
        assert node_id == 7
        req = type(request).decode(request.encode())
        name = type(request).__name__
        self.requests.append(name)
        if name.startswith('MetadataRequest'):
            future = Future()
            self.metadata_futures.append(future)
            return future
        if name.startswith('OffsetCommitRequest'):
            self.commit_calls += 1
            self.offset = req.topics[0][1][0][1]
            if self.commit_calls == self.expires_at_commit:
                self.clock[0] = 1300.0027
            response = request.RESPONSE_TYPE(topics=[(TOPIC, [(0, 0)])])
        elif name.startswith('OffsetFetchRequest'):
            self.offset_fetch_calls += 1
            offset = self.offset - int(self.mode == 'wrong_offset')
            response = request.RESPONSE_TYPE(topics=[(TOPIC, [(0, offset, '', 0)])])
        else:
            raise AssertionError(name)
        return Future().success(type(response).decode(response.encode()))


def attach(broker, client):
    c = object.__new__(ConsumerCoordinator)
    c.config = {'api_version': (2, 0, 0), 'retry_backoff_ms': 100}
    c._heartbeat_thread = None
    c.group_id = 'azure-offline-workers'
    c.coordinator = lambda: 7
    c.coordinator_id = 7
    c.ensure_coordinator_ready = lambda: None
    c._invoke_completed_offset_commit_callbacks = lambda: None
    c._client = client
    c._subscription = SubscriptionState('earliest')
    c._subscription.assign_from_user([TP])
    c.consumer_sensors = SimpleNamespace(commit_latency=SimpleNamespace(record=lambda _: None))
    broker._client, broker._coordinator = client, c
    original_commit = c.commit_offsets_sync

    def tracked(offsets):
        original_commit(offsets)
        broker.committed_offset = client.offset
        broker.commits.append(client.offset)

    c.commit_offsets_sync = tracked
    return c


def recover_metadata(client):
    client.cluster._need_update = False
    client.cluster._last_successful_refresh_ms = client.clock[0] * 1000
    client.cluster._last_refresh_ms = client.clock[0] * 1000
    client._metadata_refresh_in_progress = False
    for future in client.metadata_futures:
        if not future.is_done:
            future.success(MetadataResponse[1](
                brokers=[(7, 'offline-broker', 9092, None)], controller_id=7, topics=[]))


def test_actual_sdk_300_0027_refresh_recovers_without_replaying_sql(engine, monkeypatch, capsys):
    broker, sources = Broker(count=350), Sources(missing={204})
    inserts, handled = [], []
    event.listen(engine, 'before_cursor_execute', lambda conn, cursor, statement, *args:
                 inserts.append(statement) if statement.lstrip().upper().startswith('INSERT') else None)
    original_process = scale.process_one
    def process(*args, **kwargs):
        handled.append(args[2].record.offset)
        return original_process(*args, **kwargs)
    monkeypatch.setattr(scale, 'process_one', process)
    client = WireClient(monkeypatch)
    coordinator = attach(broker, client)
    rejected = []
    original_fetch = coordinator._send_offset_fetch_request
    def fetch(partitions):
        future = original_fetch(partitions)
        if future.failed():
            rejected.append(future.exception)
        return future
    coordinator._send_offset_fetch_request = fetch
    client.expires_at_commit = 345
    original_poll = client._poll
    def poll(timeout):
        original_poll(timeout)
        if rejected and client.metadata_futures:
            recover_metadata(client)
    client._poll = poll
    result = run(engine, broker, sources, count=350)
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert result['processed'] == 350 and result['done'] == 349 and result['retry'] == 1
    assert client.offset == START + 350 and client.commit_calls == 350
    assert len(rows(engine)) == 350 and len(sources.completed) == len(inserts) == 350
    assert handled == list(range(START, START + 350))
    assert client.clock[0] == 1300.0027
    assert any(e['event'] == 'parallel_offset_fetch_retry' and
               e['error_type'] == 'NodeNotReadyError' for e in events)
    assert sum(name.startswith('OffsetCommit') for name in client.requests) == 350


def clocked_client(monkeypatch):
    client = WireClient(monkeypatch)
    elapsed = [0.0]
    monkeypatch.setattr(scale.time, 'monotonic', lambda: elapsed[0])
    original_poll = client._poll
    def poll(timeout):
        assert 0 <= timeout <= 0.1
        original_poll(timeout)
        elapsed[0] = round(elapsed[0] + max(timeout, 0.001), 3)
    client._poll = poll
    return client, elapsed


@pytest.mark.parametrize('refresh', [False, True])
def test_actual_sdk_metadata_expiry_and_inflight_refresh_recovery(monkeypatch, refresh):
    client, elapsed = clocked_client(monkeypatch)
    broker = Broker()
    c = attach(broker, client)
    client.clock[0] = 1300.0027 if not refresh else 1000.0
    client._metadata_refresh_in_progress = refresh
    failures = []
    original_fetch = c._send_offset_fetch_request
    def fetch(partitions):
        future = original_fetch(partitions)
        if future.failed():
            failures.append(future.exception)
        return future
    c._send_offset_fetch_request = fetch
    original_poll = client._poll
    def poll(timeout):
        original_poll(timeout)
        recover_metadata(client)
    client._poll = poll
    assert scale._broker_committed(broker, TP) == START
    assert len(failures) == 1
    assert isinstance(failures[0], errors.NodeNotReadyError)
    assert client.offset_fetch_calls == 1 and client.commit_calls == 0
    assert 0.1 <= elapsed[0] < 20


@pytest.mark.parametrize('code,retry', [(14, True), (15, True), (16, True),
                                       (7, True), (30, False), (29, False), (42, False)])
def test_actual_sdk_wire_error_allowlist(monkeypatch, capsys, code, retry):
    client, elapsed = clocked_client(monkeypatch)
    broker = Broker()
    attach(broker, client)
    original_send = client.send
    requests = []
    def send(node, request, **kwargs):
        if type(request).__name__.startswith('OffsetFetch'):
            requests.append(request)
            if len(requests) == 1:
                response = request.RESPONSE_TYPE(topics=[(TP.topic, [(0, START, 'SECRET', code)])])
                return Future().success(type(response).decode(response.encode()))
        return original_send(node, request, **kwargs)
    client.send = send
    if retry:
        assert scale._broker_committed(broker, TP) == START
        assert len(requests) == 2
    else:
        with pytest.raises(worker.WorkerStopped):
            scale._broker_committed(broker, TP)
        assert len(requests) == 1
    assert client.commit_calls == 0 and elapsed[0] < 20
    assert 'SECRET' not in capsys.readouterr().out


def test_actual_sdk_persistent_node_not_ready_attempt_cap(monkeypatch, capsys):
    client, elapsed = clocked_client(monkeypatch)
    broker = Broker()
    c = attach(broker, client)
    client.clock[0] = 1300.0027
    calls = []
    original = c._send_offset_fetch_request
    def fetch(partitions):
        calls.append(tuple(partitions))
        return original(partitions)
    c._send_offset_fetch_request = fetch
    with pytest.raises(worker.WorkerStopped):
        scale._broker_committed(broker, TP)
    assert len(calls) == 5 and client.offset_fetch_calls == client.commit_calls == 0
    assert 1 <= elapsed[0] < 20
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len([e for e in events if e['event'] == 'parallel_offset_fetch_retry']) == 4
    assert any(e['event'] == 'parallel_offset_fetch_failed' and e['attempt'] == 5 and
               e['error_type'] == 'NodeNotReadyError' for e in events)


def test_actual_sdk_pending_future_monotonic_budget_no_second_request(monkeypatch, capsys):
    client, elapsed = clocked_client(monkeypatch)
    broker = Broker()
    attach(broker, client)
    requests = []
    def pending(node, request, **kwargs):
        requests.append(request)
        return Future()
    client.send = pending
    with pytest.raises(worker.WorkerStopped):
        scale._broker_committed(broker, TP)
    assert len(requests) == 1 and client.commit_calls == 0
    assert elapsed[0] == 20.0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1]['phase'] == 'offset_fetch_deadline'
    assert not any(e['event'] == 'parallel_offset_fetch_retry' for e in events)


@pytest.mark.parametrize('loss', ['before', 'during_poll', 'during_backoff'])
def test_no_read_retry_after_ownership_loss(monkeypatch, capsys, loss):
    client, elapsed = clocked_client(monkeypatch)
    broker = Broker()
    c = attach(broker, client)
    attempts = []
    def fetch(partitions):
        attempts.append(partitions)
        return Future().failure(errors.NodeNotReadyError)
    c._send_offset_fetch_request = fetch
    if loss == 'before':
        broker.assigned = set()
    else:
        original = client._poll
        def poll(timeout):
            original(timeout)
            if loss == 'during_poll' or elapsed[0] > 0.02:
                broker.assigned = set()
        client._poll = poll
    with pytest.raises(worker.WorkerStopped):
        scale._broker_committed(broker, TP)
    assert len(attempts) == (0 if loss == 'before' else 1)
    assert client.commit_calls == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1]['phase'] == 'offset_fetch_ownership'


@pytest.mark.parametrize('offsets', [{}, {TP: 500}, {TP: OffsetAndMetadata(-1, '')},
                                   {TP: OffsetAndMetadata(True, '')}, None,
                                   {TP: OffsetAndMetadata(START, ''), 'foreign': 2}])
def test_malformed_completed_response_never_retries(offsets, capsys):
    broker = Broker()
    attempts = []
    def fetch(partitions):
        attempts.append(partitions)
        return Future().success(offsets)
    broker._coordinator._send_offset_fetch_request = fetch
    with pytest.raises(worker.WorkerStopped):
        scale._broker_committed(broker, TP)
    assert len(attempts) == 1 and not broker.commits
    assert 'parallel_offset_fetch_retry' not in capsys.readouterr().out


@pytest.mark.parametrize('mode', ['wrong_offset', 'permission', 'pending', 'not_ready', 'commit_uncertain'])
def test_real_worker_stops_at_345_without_next_sql_or_commit(engine, monkeypatch, capsys, mode):
    client, _ = clocked_client(monkeypatch)
    broker, sources = Broker(count=350), Sources(missing={204})
    c = attach(broker, client)
    original_send = client.send
    def send(node, request, **kwargs):
        if client.commit_calls == 345 and type(request).__name__.startswith('OffsetFetch'):
            if mode == 'pending':
                return Future()
            if mode == 'permission':
                response = request.RESPONSE_TYPE(topics=[(TP.topic, [(0, client.offset, '', 30)])])
                return Future().success(type(response).decode(response.encode()))
        return original_send(node, request, **kwargs)
    client.send = send
    original_fetch = c._send_offset_fetch_request
    attempts_at_345 = []
    def fetch(partitions):
        if client.commit_calls == 345:
            attempts_at_345.append(partitions)
            if mode == 'wrong_offset':
                client.mode = 'wrong_offset'
            if mode == 'not_ready':
                client.clock[0] = 1300.0027
        return original_fetch(partitions)
    c._send_offset_fetch_request = fetch
    original_commit = c.commit_offsets_sync
    def commit(offsets):
        original_commit(offsets)
        if client.commit_calls == 345 and mode == 'commit_uncertain':
            raise errors.KafkaConnectionError('SECRET commit outcome')
    c.commit_offsets_sync = commit
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, sources, count=350)
    output = capsys.readouterr().out
    events = [json.loads(line) for line in output.splitlines()]
    stopped = next(e for e in events if e['event'] == 'parallel_stopped')
    assert stopped['processed'] == 344 and stopped['done'] == 343 and stopped['retry'] == 1
    assert len(rows(engine)) == 345 and client.commit_calls == 345
    assert client.offset == START + 345
    assert len(attempts_at_345) == (0 if mode == 'commit_uncertain' else 5 if mode == 'not_ready' else 1)
    assert all(record.offset < START + 350 for record in broker.polled)
    assert 'SECRET' not in output
    if mode == 'commit_uncertain':
        assert any(e.get('phase') == 'commit_call' and e['error_type'] == 'KafkaConnectionError'
                   for e in events)


def test_actual_sdk_transient_read_connection_error_only_retries_read(monkeypatch):
    client, _ = clocked_client(monkeypatch)
    broker = Broker()
    attach(broker, client)
    original = client.send
    failed = []
    def send(node, request, **kwargs):
        if not failed:
            failed.append(True)
            return Future().failure(errors.KafkaConnectionError('SECRET'))
        return original(node, request, **kwargs)
    client.send = send
    assert scale._broker_committed(broker, TP) == START
    assert len(failed) == 1 and client.offset_fetch_calls == 1 and client.commit_calls == 0


def test_source_check_after_read_confirmation_prevents_ack(monkeypatch):
    broker = Broker()
    calls = []
    def check():
        calls.append(True)
        if len(calls) == 2:
            raise worker.WorkerStopped('fatal source')
    adapter = scale._SingleRecord(broker, TP, SimpleNamespace(offset=START), check)
    adapter.poll(timeout_ms=1000, max_records=1)
    with pytest.raises(worker.WorkerStopped):
        adapter.commit()
    assert not adapter.acked and broker.commits == [START + 1]


@pytest.mark.parametrize('failure', ['commit', 'confirmation'])
def test_failed_adapter_cannot_issue_commit_twice(failure):
    broker = Broker()
    calls = []
    original = broker.commit
    def commit(**kwargs):
        calls.append(kwargs)
        if failure == 'commit':
            raise errors.KafkaConnectionError('SECRET')
        original(**kwargs)
    broker.commit = commit
    if failure == 'confirmation':
        broker._coordinator._send_offset_fetch_request = lambda _: Future().success({})
    adapter = scale._SingleRecord(broker, TP, SimpleNamespace(offset=START), lambda: None)
    adapter.poll(timeout_ms=1000, max_records=1)
    for _ in range(2):
        with pytest.raises(worker.WorkerStopped):
            adapter.commit()
    assert len(calls) == 1 and not adapter.acked


@pytest.mark.parametrize('point', ['send', 'poll'])
def test_raised_unknown_read_error_is_terminal_and_redacted(point, capsys):
    broker = Broker()
    calls = []
    def fail(*args, **kwargs):
        calls.append(True)
        raise OSError('SECRET')
    if point == 'send':
        broker._coordinator._send_offset_fetch_request = fail
    else:
        broker._client.poll = fail
    with pytest.raises(worker.WorkerStopped):
        scale._broker_committed(broker, TP)
    output = capsys.readouterr().out
    assert len(calls) == 1 and not broker.commits and 'SECRET' not in output
    assert 'OSError' in output and f'offset_fetch_{point}' in output


def test_deadline_is_shared_across_completed_failure_and_pending_retry(monkeypatch):
    client, elapsed = clocked_client(monkeypatch)
    broker = Broker()
    attach(broker, client)
    requests = []
    def send(node, request, **kwargs):
        future = Future()
        requests.append((request, future))
        return future
    client.send = send
    original = client._poll
    def poll(timeout):
        original(timeout)
        if len(requests) == 1 and elapsed[0] >= 15 and not requests[0][1].is_done:
            request, future = requests[0]
            response = request.RESPONSE_TYPE(topics=[(TP.topic, [(0, START, '', 14)])])
            future.success(type(response).decode(response.encode()))
    client._poll = poll
    with pytest.raises(worker.WorkerStopped):
        scale._broker_committed(broker, TP)
    assert elapsed[0] == 20.0 and len(requests) == 2
    assert not requests[1][1].is_done and client.commit_calls == 0


def test_installed_kafka_version_is_the_validated_223():
    import kafka
    assert kafka.__version__ == '2.2.3'


def test_new_topic_real_wire_minus_one_starts_at_zero_without_seed_commit(engine, monkeypatch):
    import test_azure_parallel as base
    monkeypatch.setattr(base, 'START', 0)
    broker = Broker(count=16)
    broker.beginning_offsets = lambda tps: {TP: 0}
    client = WireClient(monkeypatch)
    client.offset = -1  # Exact v1 wire protocol: no group offset, not an empty response.
    attach(broker, client)
    result = run(engine, broker, count=16)
    assert result['processed'] == 16 and len(rows(engine)) == 16
    assert broker.commits == list(range(1, 17))
    assert client.commit_calls == 16 and client.offset_fetch_calls == 17
    assert client.requests[0].startswith('OffsetFetch')  # No seeding OffsetCommit.


@pytest.mark.parametrize('kind', ['empty', 'foreign', 'extra', 'negative', 'wrong_partition', 'permission'])
def test_initial_wire_response_must_be_exact_explicit_uncommitted(monkeypatch, kind, capsys):
    client, _ = clocked_client(monkeypatch)
    broker = Broker()
    attach(broker, client)
    topics = {
        'empty': [], 'foreign': [('azure-foreign', [(0, -1, 'SECRET', 0)])],
        'extra': [(TOPIC, [(0, -1, '', 0), (1, -1, '', 0)])],
        'negative': [(TOPIC, [(0, -2, '', 0)])],
        'wrong_partition': [(TOPIC, [(1, -1, '', 0)])],
        'permission': [(TOPIC, [(0, -1, '', 30)])],
    }[kind]
    calls = []

    def send(node, request, **kwargs):
        calls.append(request)
        response = request.RESPONSE_TYPE(topics=topics)
        return Future().success(type(response).decode(response.encode()))

    client.send = send
    with pytest.raises(worker.WorkerStopped):
        scale._broker_committed(broker, TP, initial_zero=True)
    assert len(calls) == 1 and not broker.commits
    assert 'SECRET' not in capsys.readouterr().out


def test_ack_never_accepts_wire_uncommitted_even_after_first_message(monkeypatch):
    client = WireClient(monkeypatch)
    broker = Broker()
    attach(broker, client)
    send = client.send

    def uncommitted(node, request, **kwargs):
        if type(request).__name__.startswith('OffsetFetch'):
            response = request.RESPONSE_TYPE(topics=[(TOPIC, [(0, -1, '', 0)])])
            return Future().success(type(response).decode(response.encode()))
        return send(node, request, **kwargs)

    client.send = uncommitted
    adapter = scale._SingleRecord(broker, TP, SimpleNamespace(offset=START), lambda: None)
    adapter.poll(timeout_ms=1000, max_records=1)
    with pytest.raises(worker.WorkerStopped):
        adapter.commit()
    assert client.commit_calls == 1 and not adapter.acked


@pytest.mark.parametrize('kind', ['begin_nonzero', 'begin_missing'])
def test_uncommitted_start_zero_requires_confirmed_zero_beginning(engine, monkeypatch, kind):
    import test_azure_parallel as base
    monkeypatch.setattr(base, 'START', 0)
    broker = Broker(count=16)
    broker.beginning_offsets = lambda _: {TP: 1} if kind == 'begin_nonzero' else {}
    sources = Sources()
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, sources, count=16)
    assert not broker.commits and not sources.readers and not rows(engine)


def test_initial_uncommitted_fetch_has_same_readiness_retry_budget(monkeypatch):
    client, elapsed = clocked_client(monkeypatch)
    broker = Broker()
    attach(broker, client)
    client.clock[0] = 1300.0027
    with pytest.raises(worker.WorkerStopped):
        scale._broker_committed(broker, TP, initial_zero=True)
    assert client.offset_fetch_calls == client.commit_calls == 0
    assert 1 <= elapsed[0] < 20


def test_initial_fetch_unknown_coordinator_is_bounded_read_failure(monkeypatch):
    client, _ = clocked_client(monkeypatch)
    broker = Broker()
    c = attach(broker, client)
    c.coordinator = lambda: None
    with pytest.raises(worker.WorkerStopped):
        scale._broker_committed(broker, TP, initial_zero=True)
    assert client.offset_fetch_calls == client.commit_calls == 0


def test_success_arriving_at_budget_is_not_accepted(monkeypatch):
    client, elapsed = clocked_client(monkeypatch)
    broker = Broker()
    attach(broker, client)
    requests = []
    def send(node, request, **kwargs):
        future = Future()
        requests.append((request, future))
        return future
    client.send = send
    original = client._poll
    def poll(timeout):
        original(timeout)
        if elapsed[0] >= 20:
            request, future = requests[0]
            response = request.RESPONSE_TYPE(topics=[(TP.topic, [(0, START, '', 0)])])
            future.success(type(response).decode(response.encode()))
    client._poll = poll
    with pytest.raises(worker.WorkerStopped):
        scale._broker_committed(broker, TP)
    assert elapsed[0] == 20.0 and len(requests) == 1
    assert requests[0][1].succeeded() and client.commit_calls == 0
