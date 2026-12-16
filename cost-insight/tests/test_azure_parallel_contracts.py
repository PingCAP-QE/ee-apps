"""Additional boundary and unchanged worker/transport contract acceptance."""
import copy
import threading
from collections import deque
from types import SimpleNamespace

import pytest
from kafka import KafkaConsumer, TopicPartition
from kafka.consumer.fetcher import Fetcher
from kafka.consumer.subscription_state import SubscriptionState
from kafka.coordinator.consumer import ConsumerCoordinator
from kafka.future import Future
from kafka.structs import OffsetAndMetadata

from cost_insight.utilization import azure_parallel as pilot
from test_azure_parallel import (  # fixtures explicitly re-exported
    DAY,
    START,
    TOPIC,
    TP,
    Broker,
    Sources,
    db_error,
    engine,
    message,
    offline,
    rows,
    run,
    worker,
)

__all__ = ['engine', 'offline']


def test_slow_prefetch_keeps_partition_paused_and_polling(engine):
    broker, source = Broker(), Sources()
    release = threading.Event()
    polls = 0
    original = source.factory
    def factory():
        observed = original()
        daily = observed.daily
        def blocked(*args, **kwargs):
            assert release.wait(5)
            return daily(*args, **kwargs)
        observed.daily = blocked
        return observed
    source.factory = factory
    def heartbeat(b):
        nonlocal polls
        polls += 1
        if polls == 4:
            release.set()
    broker.heartbeat_hook = heartbeat
    result = run(engine, broker, source)
    assert polls >= 4 and result['done'] == 300
    assert broker.paused() == {TP}


def test_actual_kafka_pause_paused_and_committed_methods():
    sub = SubscriptionState('earliest')
    sub.assign_from_user([TP])
    sub.assignment[TP].committed = OffsetAndMetadata(START, '')
    fake = SimpleNamespace(_subscription=sub, config={'api_version': (2, 0, 0), 'group_id': 'azure-pilot'})
    KafkaConsumer.pause(fake, TP)
    assert KafkaConsumer.paused(fake) == {TP}
    assert KafkaConsumer.committed(fake, TP) == START
    assert KafkaConsumer.assignment(fake) == {TP}
    assert TopicPartition(TOPIC, 0) == TP


@pytest.mark.parametrize('change', [{'day': 'bad'}, {'day': '2026-12-7'}, {'start_offset': -1},
                                   {'start_offset': True}, {'topic': 'shared'}, {'replay_days': 1}])
def test_invalid_scope_stops_before_poll(engine, change):
    broker, source = Broker(), Sources()
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source, **change)
    assert not broker.polled and not source.readers and not rows(engine)


@pytest.mark.parametrize('kind', ['auto_commit', 'producer_topic', 'partitions', 'assignment'])
def test_invalid_transport_configuration_stops_before_poll(engine, kind):
    broker, source = Broker(), Sources()
    if kind == 'auto_commit':
        broker.config['enable_auto_commit'] = True
    elif kind == 'producer_topic':
        broker.topic = 'shared'
    elif kind == 'partitions':
        broker.partitions_for_topic = lambda _: {0, 1}
    else:
        broker.assigned = {TopicPartition(TOPIC, 1)}
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source)
    assert not broker.polled and not source.readers


def test_short_batch_is_not_accepted_as_success(engine, monkeypatch):
    monkeypatch.setattr(pilot, 'INPUT_WAIT_SECONDS', 0.01)
    broker, source = Broker(count=299), Sources()
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source)
    assert not broker.commits and not source.readers and not rows(engine)


@pytest.mark.parametrize('raw', [b'x' * 4097, b'{', b'[]', b'null'])
def test_malformed_or_oversized_raw_input(engine, raw):
    broker, source = Broker(), Sources()
    def corrupt(record):
        record.value = raw
        return {TP: [record]}
    broker.bad_batch = corrupt
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source)
    assert not source.readers and not broker.commits


def test_close_native_failure_is_terminal_and_redacted(engine, capsys):
    source = Sources()
    factory = source.factory
    def broken_factory():
        observed = factory()
        def close():
            raise OSError('SECRET credentials')
        observed.reader.close = close
        return observed
    source.factory = broken_factory
    with pytest.raises(worker.WorkerStopped, match='disposal uncertain') as caught:
        run(engine, sources=source)
    assert 'SECRET' not in str(caught.value) + capsys.readouterr().out


def test_factory_error_cannot_ack(engine, capsys):
    broker, source = Broker(), Sources()
    def failed():
        raise ValueError('SECRET credentials')
    source.factory = failed
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source)
    assert not broker.commits and not rows(engine)
    assert 'SECRET' not in capsys.readouterr().out


def test_mixed_db_failures_reset_consecutive_error_counter(engine, monkeypatch):
    original = worker._fact
    indices = {0, 1, 3, 4, 5, 7, 8, 10, 12}
    def fact(db, m):
        if int(m['machine_id'].rsplit('/', 1)[1]) in indices:
            raise db_error()
        return original(db, m)
    monkeypatch.setattr(worker, '_fact', fact)
    result = run(engine)
    assert result['db_errors'] == result['retry'] == len(indices)
    assert result['done'] == 300 - len(indices)


def test_unknown_db_failure_never_requeues_or_acks(engine, monkeypatch, capsys):
    broker = Broker()
    def fact(*args):
        raise db_error(1045)
    monkeypatch.setattr(worker, '_fact', fact)
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker)
    assert not broker.commits and len(broker.messages) == 1271
    assert 'SECRET' not in capsys.readouterr().out


def test_bypass_still_requires_durable_callback_before_exact_ack(engine):
    m = message(retry=3)
    record = SimpleNamespace(value=m, topic=TOPIC, partition=0, offset=START)
    broker = Broker()
    broker.position = START + 300  # real underlying consumer already prefetched.
    cached = pilot._CachedReader(m, {m['machine_id']: {
        'cpu_avg_percent': 1, 'cpu_peak_percent': 2,
        'memory_avg_percent': None, 'memory_peak_percent': None}}, None)
    adapter = pilot._SingleRecord(broker, TP, record, lambda: None)
    entries = []
    def persist(entry):
        assert broker.commits == []
        entries.append(copy.deepcopy(entry))
    result = worker.process_one(engine, cached, adapter, broker, day=DAY, replay_days=90,
                                record_bypass=persist, consecutive_db_errors=0)
    assert result['status'] == 'bypass' and entries[0]['attempts'] == 4
    assert broker.commits == [START + 1]


def test_bypass_failed_persistence_never_calls_underlying_commit(engine):
    m = message(retry=3)
    record = SimpleNamespace(value=m, topic=TOPIC, partition=0, offset=START)
    broker = Broker()
    cached = pilot._CachedReader(m, None, TimeoutError('SECRET'))
    adapter = pilot._SingleRecord(broker, TP, record, lambda: None)
    def failed(entry):
        raise OSError('SECRET ledger')
    with pytest.raises(OSError):
        worker.process_one(engine, cached, adapter, broker, day=DAY, replay_days=90,
                           record_bypass=failed, consecutive_db_errors=0)
    assert not broker.commits


def test_single_record_adapter_forbids_duplicate_poll_and_ack():
    broker = Broker()
    record = SimpleNamespace(offset=START)
    adapter = pilot._SingleRecord(broker, TP, record, lambda: None)
    with pytest.raises(worker.WorkerStopped):
        adapter.commit()
    adapter.poll(timeout_ms=1000, max_records=1)
    with pytest.raises(worker.WorkerStopped):
        adapter.poll(timeout_ms=1000, max_records=1)
    adapter.commit()
    with pytest.raises(worker.WorkerStopped):
        adapter.commit()
    assert broker.commits == [START + 1]


def test_single_record_adapter_detects_wrong_active_response_even_when_cache_matches():
    broker = Broker()
    broker.committed = lambda _: START + 1
    broker._coordinator._send_offset_fetch_request = lambda _: Future().success(
        {TP: OffsetAndMetadata(START + 2, '')})
    adapter = pilot._SingleRecord(broker, TP, SimpleNamespace(offset=START), lambda: None)
    adapter.poll(timeout_ms=1000, max_records=1)
    with pytest.raises(worker.WorkerStopped):
        adapter.commit()
    assert broker.commits == [START + 1]


def test_cached_reader_is_single_use_and_checks_all_identity_fields():
    m = message()
    reader = pilot._CachedReader(m, {'ok': 'value'}, None)
    with pytest.raises(worker.WorkerStopped):
        reader.daily(DAY, 'wrong', m['resource_class'], [m['machine_id']])
    assert reader.daily(DAY, m['region'], m['resource_class'], [m['machine_id']]) == {'ok': 'value'}
    with pytest.raises(worker.WorkerStopped):
        reader.daily(DAY, m['region'], m['resource_class'], [m['machine_id']])


def test_initial_join_empty_polls_then_300_success(engine):
    broker, source = Broker(), Sources()
    original = broker.poll
    broker.assigned = set()
    calls = 0
    def poll(**kwargs):
        nonlocal calls
        calls += 1
        if calls <= 2:
            return {}
        broker.assigned = {TP}
        return original(**kwargs)
    broker.poll = poll
    assert run(engine, broker, source)['processed'] == 300
    assert len(broker.polled) == 300 and calls > 302


def test_empty_poll_after_assignment_loss_is_immediate_stop(engine):
    broker, source = Broker(), Sources()
    def lost(**kwargs):
        broker.assigned = set()
        return {}
    broker.poll = lost
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source)
    assert not source.readers and not broker.commits


def test_frozen_identity_hash_mismatch_stops_before_source_sql_ack(engine):
    broker, source = Broker(), Sources()
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source, expected_input_key_sha256='0' * 64)
    assert len(broker.polled) == 300 and not source.readers and not rows(engine)
    assert not broker.commits and broker.offset_fetches == 0


def test_stale_public_committed_cache_is_never_used(engine):
    broker = Broker()
    def forbidden(*args):
        pytest.fail('cached committed() must not be used')
    broker.committed = forbidden
    assert run(engine, broker)['done'] == 300
    assert broker.offset_fetches == 301


@pytest.mark.parametrize('count', [16, 971, 1974, 5000])
def test_real_kafka_paused_poll_does_not_deliver_buffered_tail_or_advance_position(count):
    sub = SubscriptionState('earliest')
    sub.assign_from_user([TP])
    sub.seek(TP, START + count)
    calls = []
    client = SimpleNamespace(poll=lambda **kwargs: calls.append(('client', kwargs)))
    fetcher = object.__new__(Fetcher)
    fetcher._subscriptions = sub
    fetcher._client = client
    fetcher.config = {'api_version': (2, 0, 0)}
    fetcher._completed_fetches = deque()
    fetcher._fetch_futures = deque()
    tail = Fetcher.PartitionRecords(START + count, TP, [SimpleNamespace(offset=START + count)])
    fetcher._next_partition_records = tail
    consumer = object.__new__(KafkaConsumer)
    consumer._closed = False
    consumer._subscription = sub
    consumer._fetcher = fetcher
    consumer._client = client
    consumer._coordinator = SimpleNamespace(poll=lambda: calls.append(('heartbeat', None)),
                                            time_to_next_poll=lambda: 1, need_rejoin=lambda: False)
    try:
        consumer.pause(TP)
        assert consumer.poll(timeout_ms=0, max_records=1) == {}
        assert consumer.position(TP) == START + count
        assert consumer.paused() == {TP} and not tail
        assert calls == [('heartbeat', None), ('client', {'timeout_ms': 0})]
    finally:
        consumer._closed = True


def test_real_kafka_one_shot_offset_fetch_encodes_request_and_decodes_broker_response():
    calls = []
    coordinator = object.__new__(ConsumerCoordinator)
    coordinator._heartbeat_thread = None
    coordinator.config = {'api_version': (2, 0, 0)}
    coordinator.group_id = 'azure-pilot'
    coordinator.coordinator = lambda: 1
    def send(node, request):
        assert node == 1 and request.consumer_group == 'azure-pilot'
        assert request.topics == [(TOPIC, {0})]
        calls.append('send')
        return Future().success(SimpleNamespace(topics=[(TOPIC, [(0, START, '', 0)])]))
    client = SimpleNamespace(ready=lambda _: True, send=send,
                             poll=lambda **kwargs: calls.append('poll'))
    coordinator._client = client
    consumer = SimpleNamespace(_coordinator=coordinator, _client=client, assignment=lambda: {TP})
    assert pilot._broker_committed(consumer, TP) == START
    assert calls == ['send', 'poll']


@pytest.mark.parametrize('kind', ['pending', 'rejected', 'missing', 'wrong_type'])
def test_active_offset_fetch_uncertainty_is_not_retried(kind, monkeypatch):
    calls = []
    def fetch(partitions):
        calls.append('send')
        if kind == 'pending':
            return Future()
        if kind == 'rejected':
            return Future().failure(OSError('SECRET'))
        return Future().success({} if kind == 'missing' else {TP: START})
    clock = [0.0]
    monkeypatch.setattr(pilot.time, 'monotonic', lambda: clock[0])
    def poll(**kwargs):
        calls.append('poll')
        if kind == 'pending':
            clock[0] = 20.0
    consumer = SimpleNamespace(_coordinator=SimpleNamespace(_send_offset_fetch_request=fetch),
                               _client=SimpleNamespace(poll=poll), assignment=lambda: {TP})
    with pytest.raises(worker.WorkerStopped):
        pilot._broker_committed(consumer, TP)
    assert calls == ['send', 'poll']
