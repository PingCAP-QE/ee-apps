"""Exact-count acceptance using real SQLite, parser/oracle and pinned worker."""
import inspect
import json
import threading
from collections import deque
from types import SimpleNamespace

import pytest
from kafka import KafkaConsumer
from kafka.consumer.fetcher import Fetcher
from kafka.consumer.subscription_state import SubscriptionState
from sqlalchemy import event

from cost_insight.utilization import azure_parallel as scale
from test_azure_parallel import (
    DAY,
    START,
    TP,
    Broker,
    Sources,
    db_error,
    engine,
    identity_hash,
    message,
    offline,
    rows,
    run,
    worker,
)

__all__ = ['engine', 'offline']


def test_count_is_required_and_only_new_parameter():
    assert inspect.signature(scale.run_originals).parameters['count'].default is inspect.Parameter.empty
    assert scale.READERS == 3 and scale.MAX_ORIGINALS == 5000


@pytest.mark.parametrize('count', [1, 2, 16, 299, 301, 971, 1974, 5000])
def test_exact_count_real_sql_3_reads_ordered_acks_and_untouched_tail(engine, count, capsys):
    broker, source = Broker(count=count + 7), Sources(ordering=count >= 3)
    db_threads = set()
    event.listen(engine, 'before_cursor_execute', lambda *args: db_threads.add(threading.get_ident()))
    result = run(engine, broker, source, count=count)
    assert result['processed'] == result['done'] == result['rows_inserted'] == count
    assert result['retry'] == result['bypass'] == result['consecutive_db_errors'] == 0
    assert result['fresh_complete'] == result['http_requests'] == count
    assert result['oracle_comparisons'] == count * 4
    assert 1 <= result['max_inflight'] <= min(count, 3)
    if count >= 3:
        assert result['max_inflight'] == 3
        assert source.completed[:3] == [2, 1, 0]
    assert len(source.readers) == len(source.closed) <= 3
    assert db_threads == {broker.owner} and broker.owner not in source.threads
    assert broker.position == broker.committed_offset == START + count
    assert broker.commits == list(range(START + 1, START + count + 1))
    assert len(broker.polled) == len(rows(engine)) == count
    assert broker.offset_fetches == count + 1 and broker.paused() == {TP}
    expected = identity_hash('westus3|' + message(i)['machine_id'] for i in range(count))
    assert result['input_key_sha256'] == result['done_key_sha256'] == expected
    assert result['retry_keys'] == [] and result['retry_key_sha256'] == identity_hash([])
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [v['processed'] for v in logs if v['event'] == 'parallel_progress'] == list(range(10, count + 1, 10))
    assert logs[-1]['event'] == 'parallel_complete' and logs[-1]['processed'] == count
    assert all('retry_keys' not in v and '/subscriptions/' not in str(v) for v in logs)


@pytest.mark.parametrize('count', [0, -1, 5001, True, False, 16.0, '16', None])
def test_invalid_count_rejected_before_any_kafka_or_sql_effect(engine, count):
    broker, source = Broker(count=16), Sources()
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source, count=count)
    assert not broker.polled and not broker.commits and not source.readers and not rows(engine)
    assert broker.offset_fetches == 0


@pytest.mark.parametrize('count', [16, 971, 1974])
def test_retry_tail_never_polled_even_when_originals_are_exhausted(engine, count, capsys):
    broker, source = Broker(count=count), Sources(missing={0, count - 1})
    result = run(engine, broker, source, count=count)
    expected = ['westus3|' + message(i)['machine_id'] for i in (0, count - 1)]
    assert result['processed'] == count and result['retry'] == 2
    assert result['done'] == result['rows_inserted'] == count - 2
    assert result['retry_keys'] == expected and result['retry_key_sha256'] == identity_hash(expected)
    assert result['consecutive_db_errors'] == 0
    assert len(rows(engine)) == count  # Two partial facts are not verified inserts.
    assert len(broker.polled) == count and len(broker.messages) == count + 2
    assert broker.position == broker.committed_offset == START + count
    assert [m['retry'] for m in broker.messages[-2:]] == [1, 1]
    assert all(m.value for m in broker.polled)
    assert '/subscriptions/' not in capsys.readouterr().out


@pytest.mark.parametrize('kind', ['empty', 'short'])
def test_empty_or_insufficient_input_has_bounded_wait_and_no_effect(engine, monkeypatch, kind):
    monkeypatch.setattr(scale, 'INPUT_WAIT_SECONDS', 0.1 if kind == 'empty' else 0.5)
    count = 0 if kind == 'empty' else 970
    broker, source = Broker(count=count), Sources()
    started = scale.time.monotonic()
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source, count=971)
    assert scale.time.monotonic() - started < 2
    assert len(broker.polled) == count
    assert not source.readers and not rows(engine) and not broker.commits


def test_join_and_interspersed_empty_polls_do_not_count_as_originals(engine):
    broker, source = Broker(count=971), Sources()
    original = broker.poll
    broker.assigned = set()
    calls = 0
    def poll(**kwargs):
        nonlocal calls
        calls += 1
        if not broker.paused_set and calls % 4:
            return {}
        broker.assigned = {TP}
        return original(**kwargs)
    broker.poll = poll
    result = run(engine, broker, source, count=971)
    assert result['processed'] == len(broker.polled) == 971
    assert broker.commits[-1] == START + 971


@pytest.mark.parametrize('kind', ['frozen_hash', 'offset', 'retry', 'day'])
def test_full_971_validation_precedes_any_source_sql_or_ack(engine, kind):
    broker, source = Broker(count=971), Sources()
    changes = {'expected_input_key_sha256': '0' * 64} if kind == 'frozen_hash' else {}
    if kind == 'offset':
        def wrong_offset(record):
            if record.offset == START + 970:
                record.offset += 1
            return {TP: [record]}
        broker.bad_batch = wrong_offset
    elif kind in ('retry', 'day'):
        broker.messages[-1].update({'retry': 1} if kind == 'retry' else {'usage_date': '2026-12-06'})
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source, count=971, **changes)
    assert len(broker.polled) == 971
    assert not source.readers and not rows(engine) and not broker.commits


@pytest.mark.parametrize('kind', ['commit_rejected', 'ack_lost', 'publish_unconfirmed'])
def test_minimum_16_failure_does_not_advance_a_later_ack(engine, kind):
    broker = Broker(count=16)
    source = Sources(missing={0} if kind == 'publish_unconfirmed' else ())
    if kind == 'commit_rejected':
        broker.commit_error = OSError('SECRET')
    elif kind == 'ack_lost':
        confirm = broker.confirm_commit
        def uncertain(offsets):
            confirm(offsets)  # Broker accepted, client did not observe acknowledgement.
            raise OSError('SECRET lost ACK')
        broker._coordinator.commit_offsets_sync = uncertain
    else:
        broker.send_error = OSError('SECRET')
    with pytest.raises(worker.WorkerStopped):
        run(engine, broker, source, count=16)
    assert broker.committed_offset == START + int(kind == 'ack_lost')
    assert broker.commits == ([START + 1] if kind == 'ack_lost' else [])
    assert len(rows(engine)) <= 1 and len(source.closed) == len(source.readers)


def test_consecutive_db_errors_carry_into_fresh_serial_tail_and_stop_at_five(engine, monkeypatch):
    broker = Broker(count=16)
    original = worker._fact
    def fact(db, m):
        if int(m['machine_id'].rsplit('/', 1)[1]) >= 13:
            raise db_error()
        return original(db, m)
    monkeypatch.setattr(worker, '_fact', fact)
    result = run(engine, broker, count=16)
    assert result['done'] == 13 and result['retry'] == result['consecutive_db_errors'] == 3
    assert result['db_errors'] == 3 and len(rows(engine)) == 13
    assert len(broker.messages) == 19 and broker.committed_offset == START + 16
    # Test the handoff contract, not a second retry-tail implementation. The
    # parent owns close/new-consumer and tail selection. Never resume originals.
    fresh = Broker(count=0)
    fresh.position = fresh.committed_offset = START + 16
    counter = result['consecutive_db_errors']
    for index, m in enumerate(broker.messages[16:18]):
        record = SimpleNamespace(value=m, offset=START + 16 + index)
        adapter = scale._SingleRecord(fresh, TP, record, lambda: None)
        reader = scale._CachedReader(m, None, None)
        if index == 0:
            current = worker.process_one(engine, reader, adapter, fresh, day=DAY, replay_days=90,
                                         record_bypass=lambda _: pytest.fail('unexpected bypass'),
                                         consecutive_db_errors=counter)
            counter = current['consecutive_db_errors']
            assert counter == 4 and current['status'] == 'retry'
        else:
            with pytest.raises(worker.WorkerStopped) as stopped:
                worker.process_one(engine, reader, adapter, fresh, day=DAY, replay_days=90,
                                   record_bypass=lambda _: pytest.fail('unexpected bypass'),
                                   consecutive_db_errors=counter)
            assert json.loads(str(stopped.value))['consecutive_db_errors'] == 5
    assert fresh.commits == [START + 17] and len(fresh.messages) == 1
    assert len(broker.polled) == 16 and broker.paused() == {TP}


@pytest.mark.parametrize('count', [16, 971, 1974])
def test_full_stage_uses_actual_kafka_223_poll_fetcher_and_pause_without_tail_delivery(engine, count):
    broker = Broker(count=count + 5)
    sub = SubscriptionState('earliest')
    sub.assign_from_user([TP])
    sub.seek(TP, START)
    buffered = [SimpleNamespace(topic=TP.topic, partition=0, offset=START + i,
                                value=json.dumps(m).encode()) for i, m in enumerate(broker.messages)]
    fetcher = object.__new__(Fetcher)
    fetcher._subscriptions = sub
    fetcher._completed_fetches = deque()
    fetcher._fetch_futures = deque()
    fetcher._next_partition_records = Fetcher.PartitionRecords(START, TP, buffered)
    # Only the network request construction boundary is stubbed; poll,
    # _poll_once, fetched_records/_append, position and pause all run natively.
    fetcher._create_fetch_requests = dict
    fetcher._client = SimpleNamespace(poll=lambda **kwargs: None)
    native = object.__new__(KafkaConsumer)
    native._closed = False
    native._subscription = sub
    native._fetcher = fetcher
    native._client = fetcher._client
    native._coordinator = SimpleNamespace(poll=lambda: None, time_to_next_poll=lambda: 1,
                                          need_rejoin=lambda: False)
    def poll(**kwargs):
        broker.own()
        batches = native.poll(**kwargs)
        broker.position = native.position(TP)
        for records in batches.values():
            broker.polled.extend(records)
        return batches
    def pause(*partitions):
        broker.own()
        native.pause(*partitions)
        broker.paused_set = native.paused()
    broker.poll = poll
    broker.pause = pause
    broker.paused = native.paused
    broker.assignment = native.assignment
    try:
        result = run(engine, broker, count=count)
        assert result['done'] == count and len(rows(engine)) == count
        assert len(broker.polled) == count and broker.committed_offset == START + count
        assert native.position(TP) == START + count and native.paused() == {TP}
        assert broker.commits == list(range(START + 1, START + count + 1))
    finally:
        native._closed = True


def test_success_after_db_failure_resets_returned_counter(engine, monkeypatch):
    original = worker._fact
    def fact(db, m):
        if m['machine_id'] == message(14)['machine_id']:
            raise db_error()
        return original(db, m)
    monkeypatch.setattr(worker, '_fact', fact)
    result = run(engine, Broker(count=16), count=16)
    assert result['db_errors'] == result['retry'] == 1
    assert result['consecutive_db_errors'] == 0
