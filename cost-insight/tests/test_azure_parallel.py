"""Offline fault tests: real worker/parser/oracle/SQL + cached Kafka 2.2.3 API."""
import contextlib
import copy
import hashlib
import io
import json
import socket
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from kafka import KafkaConsumer, TopicPartition
from kafka.future import Future
from kafka.structs import OffsetAndMetadata
from sqlalchemy import create_engine, event, select

from cost_insight.utilization import azure, azure_queue, transport
from cost_insight.utilization import azure_backfill_worker as worker
from cost_insight.utilization import azure_parallel as pilot
from cost_insight.utilization.schema import machines
from test_azure_utilization import HTTP, VMSS, Credential, native_response

DAY = '2026-12-07'
TOPIC = 'azure-pilot-offline'
TP = TopicPartition(TOPIC, 0)
START = 500


def message(index=0, **changes):
    return {'account_id': azure.ACCOUNT_ID, 'region': 'westus3',
            'machine_id': VMSS.rsplit('/', 1)[0] + '/' + str(index),
            'resource_class': 'azure_vmss', 'usage_date': DAY, 'retry': 0, **changes}


def identity_hash(keys):
    return hashlib.sha256('\n'.join(sorted(set(keys))).encode()).hexdigest()


def db_error(code=2013):
    from pymysql.err import OperationalError as MySQLError
    from sqlalchemy.exc import OperationalError
    return OperationalError('SECRET SQL', {'password': 'SECRET'}, MySQLError(code, 'SECRET'),
                            connection_invalidated=code == 2013)


class Broker:
    def __init__(self, count=1271):
        self.owner = threading.get_ident()
        self.topic = TOPIC
        self.messages = [message(i) for i in range(count)]
        self.position = self.committed_offset = START
        self.config = {'enable_auto_commit': False, 'api_version': (2, 0, 0), 'group_id': 'azure-pilot'}
        self.commits, self.trace, self.polled = [], [], []
        self.paused_set, self.assigned = set(), {TP}
        self.bad_batch = self.commit_error = self.send_error = None
        self.commit_confirm_wrong = self.paused_record = False
        self.heartbeat_hook = None
        self.offset_fetches = 0
        self._coordinator = SimpleNamespace(commit_offsets_sync=self.confirm_commit,
                                            _send_offset_fetch_request=self.offset_fetch)
        self._client = SimpleNamespace(poll=self.client_poll)
        self._subscription = SimpleNamespace(all_consumed_offsets=self.no_default_commit)

    def own(self):
        assert threading.get_ident() == self.owner, 'Kafka called outside owner thread'

    def offset_fetch(self, partitions):
        self.own()
        assert partitions == [TP]
        self.offset_fetches += 1
        return Future().success({TP: OffsetAndMetadata(self.committed_offset, '')})

    def client_poll(self, *, timeout_ms):
        self.own()
        assert 0 <= timeout_ms <= 100

    def no_default_commit(self):
        pytest.fail('implicit commit of prefetched position is forbidden')

    def assignment(self):
        self.own()
        return self.assigned

    def partitions_for_topic(self, topic):
        self.own()
        assert topic == TOPIC
        return {0}

    def committed(self, tp):
        self.own()
        assert tp == TP
        return self.committed_offset

    def poll(self, *, timeout_ms, max_records):
        self.own()
        assert max_records == 1
        if self.paused_set:
            assert timeout_ms == 0
            if self.heartbeat_hook:
                self.heartbeat_hook(self)
            if not self.paused_record:
                return {}
        else:
            assert 1 <= timeout_ms <= 1000
        if self.position - START >= len(self.messages):
            return {}
        m = self.messages[self.position - START]
        record = SimpleNamespace(topic=TOPIC, partition=0, offset=self.position,
                                 value=json.dumps(m).encode())
        self.position += 1
        self.polled.append(record)
        return self.bad_batch(record) if self.bad_batch else {TP: [record]}

    def pause(self, *partitions):
        self.own()
        assert partitions == (TP,)
        self.paused_set = {TP}

    def paused(self):
        self.own()
        return self.paused_set

    def commit(self, offsets=None):
        self.own()
        # Exercise the actual installed-package public method, not a local signature mock.
        return KafkaConsumer.commit(self, offsets=offsets)

    def confirm_commit(self, offsets):
        self.own()
        assert list(offsets) == [TP]
        assert isinstance(offsets[TP], OffsetAndMetadata)
        target = offsets[TP].offset
        assert target == self.committed_offset + 1
        assert offsets[TP].metadata == ''
        self.trace.append(('commit_start', target))
        if self.commit_error:
            raise self.commit_error
        if not self.commit_confirm_wrong:
            self.committed_offset = target
        self.commits.append(target)
        self.trace.append(('commit_confirm', target))

    def publish(self, m, *, key):
        self.own()
        assert key == azure_queue.message_key(m)
        self.trace.append(('publish_start', m['machine_id']))
        if self.send_error:
            raise self.send_error
        self.messages.append(copy.deepcopy(m))
        self.trace.append(('publish_confirm', m['machine_id']))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError('external network forbidden')
    for owner, name in ((socket.socket, 'connect'), (socket.socket, 'connect_ex'),
                        (socket, 'create_connection'), (socket, 'getaddrinfo')):
        monkeypatch.setattr(owner, name, deny)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, tzinfo=UTC)
    monkeypatch.setattr(azure, 'datetime', Clock)
    monkeypatch.setattr(azure, 'sleep', lambda _: None)


@pytest.fixture
def engine():
    db = create_engine('sqlite:///:memory:')
    machines.create(db)
    yield db
    db.dispose()


class Sources:
    def __init__(self, *, missing=(), errors=None, ordering=False):
        self.missing = set(missing)
        self.errors = errors or {}
        self.readers, self.closed, self.threads, self.completed = [], [], [], []
        self.lock = threading.Lock()
        self.ordering = ordering
        self.done1, self.done2 = threading.Event(), threading.Event()

    def factory(self):
        credential = Credential()
        credential.close = lambda: self.closed.append(credential)

        @contextlib.contextmanager
        def opener(request, **kwargs):
            index = int(json.loads(request.data)['resourceids'][0].rsplit('/', 1)[1])
            if self.ordering and index == 0:
                assert self.done1.wait(5)
            if self.ordering and index == 1:
                assert self.done2.wait(5)
            with self.lock:
                self.threads.append(threading.get_ident())
            if index in self.errors:
                raise self.errors[index]
            payload = json.loads(json.dumps(native_response()).replace(VMSS, message(index)['machine_id']))
            if index in self.missing:
                payload['values'][0]['value'][1]['timeseries'] = []
            with HTTP(payload)(request, **kwargs) as response:
                yield response
            with self.lock:
                self.completed.append(index)
            if index == 2:
                self.done2.set()
            if index == 1:
                self.done1.set()
        reader = pilot.ObservedReader(azure.AzureReader(credential=credential, opener=opener))
        with self.lock:
            self.readers.append(reader)
        return reader


def run(engine, broker=None, sources=None, **changes):
    broker = broker or Broker()
    sources = sources or Sources()
    count = changes.get('count', 300)
    args = {'day': DAY, 'replay_days': 90, 'count': count,
            'record_bypass': lambda _: pytest.fail('retry0 cannot bypass'),
            'start_offset': START, 'topic': TOPIC,
            'expected_input_key_sha256': identity_hash(
                'westus3|' + message(i)['machine_id']
                for i in range(count if type(count) is int and count > 0 else 0))}
    args.update(changes)
    return pilot.run_originals(engine, sources.factory, broker, broker, **args)


def rows(engine):
    with engine.connect() as connection:
        return list(connection.execute(select(machines)).mappings())


def test_300_cap_ordered_acks_real_sql_oracle_and_thread_isolation(engine, capsys):
    broker, source = Broker(), Sources(ordering=True)
    db_threads = set()
    event.listen(engine, 'before_cursor_execute', lambda *args: db_threads.add(threading.get_ident()))
    result = run(engine, broker, source)
    assert result['processed'] == result['done'] == result['rows_inserted'] == 300
    assert result['retry'] == result['bypass'] == result['db_errors'] == result['source_429'] == 0
    assert result['http_requests'] == result['fresh_complete'] == 300
    assert result['oracle_comparisons'] == 1200
    assert result['max_inflight'] == 3
    assert source.completed[:3] == [2, 1, 0]
    assert len(source.readers) == len(source.closed) == 3
    assert len(set(source.threads)) == 3 and broker.owner not in source.threads
    assert db_threads == {broker.owner}
    assert broker.commits == list(range(START + 1, START + 301))
    assert len(broker.polled) == 300 and broker.position == START + 300
    assert broker.offset_fetches == 301
    assert broker.paused() == {TP} and len(rows(engine)) == 300
    assert all(r['cpu_sample_minutes'] == r['memory_sample_minutes'] == 0 for r in rows(engine))
    expected = identity_hash(message(i)['region'] + '|' + message(i)['machine_id'] for i in range(300))
    assert result['done_key_sha256'] == result['input_key_sha256'] == expected
    assert result['retry_key_sha256'] == 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'
    assert result['retry_keys'] == []
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [v['processed'] for v in logs if v['event'] == 'parallel_progress'] == list(range(10, 301, 10))
    assert logs[0]['elapsed_seconds'] <= logs[-1]['elapsed_seconds']
    assert all('retry_keys' not in v for v in logs)


def test_missing_requeues_only_originals_not_tail_and_returns_exact_keys(engine, capsys):
    broker, source = Broker(), Sources(missing={0, 2})
    result = run(engine, broker, source)
    assert result['processed'] == 300 and result['done'] == 298 and result['retry'] == 2
    assert result['bypass'] == 0 and result['rows_inserted'] == 298
    assert len(rows(engine)) == 300  # partial facts are not counted as verified inserts.
    expected = ['westus3|' + message(i)['machine_id'] for i in (0, 2)]
    assert result['retry_keys'] == expected and result['retry_key_sha256'] == identity_hash(expected)
    assert [m['retry'] for m in broker.messages[-2:]] == [1, 1]
    assert len(broker.polled) == 300 and len(broker.messages) == 1273
    assert broker.trace[0][0] == 'publish_start' and broker.trace[1][0] == 'publish_confirm'
    assert broker.trace[2] == ('commit_start', START + 1)
    assert '/subscriptions/' not in capsys.readouterr().out


def test_counts_actual_internal_429_attempts_not_log_lines(engine):
    error = HTTPError('https://SECRET', 429, 'SECRET', {}, io.BytesIO(b'{}'))
    result = run(engine, sources=Sources(errors={0: error}))
    assert result['source_429'] == 3 and result['http_requests'] == 302
    assert result['done'] == 299 and result['retry'] == 1


@pytest.mark.parametrize('phase', ['pre_read', 'insert', 'post_read'])
def test_transient_database_phase_keeps_formal_retry_protection(engine, phase):
    original = worker._fact
    calls = 0
    if phase != 'insert':
        def fact(db, m):
            nonlocal calls
            if m['machine_id'] == message(0)['machine_id']:
                calls += 1
                if calls == (1 if phase == 'pre_read' else 2):
                    raise db_error()
            return original(db, m)
        patch = pytest.MonkeyPatch()
        patch.setattr(worker, '_fact', fact)
    else:
        patch = None
        def failure(conn, cursor, statement, params, context, many):
            if statement.startswith('INSERT') and message(0)['machine_id'] in params:
                raise db_error()
        event.listen(engine, 'before_cursor_execute', failure)
    try:
        result = run(engine)
    finally:
        if patch:
            patch.undo()
    assert result['done'] == 299 and result['retry'] == result['db_errors'] == 1
    assert len(rows(engine)) == (300 if phase == 'post_read' else 299)


def test_five_consecutive_db_errors_stop_before_fifth_retry_or_ack(engine, capsys):
    broker, sources = Broker(), Sources()
    def failure(*args):
        raise db_error(2003)
    event.listen(engine, 'before_cursor_execute', failure)
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, sources)
    assert broker.commits == list(range(START + 1, START + 5))
    assert len(broker.messages) == 1275
    assert sum(len(r.payloads) for r in sources.readers) <= 3
    assert len(sources.completed) <= 7  # three-slot sliding window, not 300 source requests.
    assert len(sources.closed) == len(sources.readers)
    output = capsys.readouterr().out
    assert 'SECRET' not in output
    stopped = [json.loads(line) for line in output.splitlines() if 'parallel_stopped' in line]
    assert stopped[0]['db_errors'] == 5 and stopped[0]['processed'] == 4


@pytest.mark.parametrize('kind', ['publish', 'commit', 'commit_confirmation'])
def test_uncertain_kafka_stops_no_later_acks(engine, kind):
    broker, sources = Broker(), Sources(missing={0} if kind == 'publish' else ())
    if kind == 'publish':
        broker.send_error = OSError('SECRET')
    elif kind == 'commit':
        broker.commit_error = OSError('SECRET')
    else:
        broker.commit_confirm_wrong = True
    with pytest.raises(worker.WorkerStopped, match='no continuation'):
        run(engine, broker, sources)
    assert broker.committed_offset == START
    assert len(broker.commits) == int(kind == 'commit_confirmation')
    assert len(rows(engine)) <= 1


@pytest.mark.parametrize('change', [{'retry': 1}, {'usage_date': '2026-12-06'},
                                   {'recompute': True}, {'billed_minutes': 5},
                                   {'memory_supported': False}, {'account_id': 'wrong'}])
def test_rejects_foreign_or_nonoriginal_input_before_source_sql(engine, change):
    broker, source = Broker(), Sources()
    broker.messages[200].update(change)
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source)
    assert not source.readers and not rows(engine) and not broker.commits


def test_duplicate_identity_rejected_before_any_effect(engine):
    broker, source = Broker(), Sources()
    broker.messages[299] = copy.deepcopy(broker.messages[0])
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source)
    assert not source.readers and not rows(engine) and not broker.commits


@pytest.mark.parametrize('kind', ['topic', 'partition', 'offset', 'bool_offset', 'batch', 'empty', 'baseline'])
def test_kafka_input_contract_stops_without_effect(engine, kind, monkeypatch):
    if kind == 'empty':
        monkeypatch.setattr(pilot, 'INPUT_WAIT_SECONDS', 0.002)
    broker, source = Broker(), Sources()
    def damage(record):
        if kind == 'empty':
            return {}
        if kind == 'batch':
            return {TP: [record, record]}
        if kind == 'baseline':
            broker.committed_offset += 1
        else:
            setattr(record, kind.replace('bool_', ''),
                    {'topic': 'wrong', 'partition': 1, 'offset': START + 1,
                     'bool_offset': True}[kind])
        return {TP: [record]}
    broker.bad_batch = damage
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source)
    assert not source.readers and not rows(engine) and not broker.commits


@pytest.mark.parametrize('kind', ['record', 'rebalance', 'unpaused'])
def test_paused_poll_or_ownership_violation_stops_before_work(engine, kind):
    broker, source = Broker(), Sources()
    if kind == 'record':
        broker.paused_record = True
    else:
        def changed(b):
            if kind == 'rebalance':
                b.assigned = set()
            else:
                b.paused_set = set()
        broker.heartbeat_hook = changed
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source)
    assert not source.readers and not rows(engine) and not broker.commits


@pytest.mark.parametrize('error', [ValueError('SECRET raw oracle'),
                                   HTTPError('SECRET', 403, 'SECRET', {}, io.BytesIO(b'{}'))])
def test_unknown_prefetch_error_stops_all_acks_redacted(engine, error, capsys):
    broker, source = Broker(), Sources(errors={0: error})
    with pytest.raises(worker.WorkerStopped) as caught:
        run(engine, broker, source)
    assert not broker.commits and not rows(engine)
    assert 'SECRET' not in str(caught.value) + capsys.readouterr().out
    assert len(source.closed) == len(source.readers)


def test_preexisting_complete_fact_is_not_rewritten(engine):
    broker = Broker()
    run(engine, broker)
    second = run(engine)
    assert second['done'] == 300 and second['rows_inserted'] == 0 and len(rows(engine)) == 300


def test_real_transport_waits_confirmation_and_uses_acks_all(monkeypatch):
    calls = []
    class Native:
        def __init__(self, **kwargs):
            assert kwargs['acks'] == 'all' and kwargs['retries'] == 0
        def send(self, topic, *, value, key):
            calls.append('send')
            assert topic == TOPIC and value == message()
            def get(*, timeout):
                assert timeout == 20
                calls.append('confirm')
            return SimpleNamespace(get=get)
    monkeypatch.setattr('kafka.KafkaProducer', Native)
    monkeypatch.setattr(transport, '_config', dict)
    monkeypatch.setenv('UTILIZATION_KAFKA_TOPIC', TOPIC)
    transport.Producer().publish(message(), key=azure_queue.message_key(message()))
    assert calls == ['send', 'confirm']
