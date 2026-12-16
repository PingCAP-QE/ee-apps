"""Fresh daily retry FIFO: native parser/oracle, SQLite and exact broker ACKs."""
import json
from types import SimpleNamespace

import pytest
from kafka import TopicPartition
from sqlalchemy import event

from cost_insight.utilization import azure_parallel as scale
from test_azure_parallel import (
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


def prepare(engine, *, missing=(0, 2), count=16):
    originals = Broker(count=count)
    original = run(engine, originals, Sources(missing=missing), count=count)
    # A different consumer object on the same dedicated log; never resume originals.
    fresh = Broker(count=0)
    fresh.messages = originals.messages
    fresh.position = fresh.committed_offset = originals.committed_offset
    assert originals.paused() == {TP} and fresh.paused() == set()
    return original, fresh


def tail(engine, original, broker, *, sources=None, persist=None, **changes):
    sources = sources or Sources()
    observed = sources.factory()
    args = {'day': DAY, 'replay_days': 90, 'record_bypass': persist or (lambda _: None),
            'original': original, 'start_offset': START + original['processed'], 'topic': TOPIC}
    args.update(changes)
    return scale.retry_tail(engine, observed, broker, broker, **args)


def test_only_new_retry_fifo_with_fresh_consumer_and_caller_owned_reader(engine):
    original, fresh = prepare(engine)
    sources = Sources()
    result = tail(engine, original, fresh, sources=sources)
    assert result == {'processed': 2, 'done': 2, 'retry': 0, 'bypass': 0, 'rows_inserted': 0,
                      'db_errors': 0, 'consecutive_db_errors': 0}
    assert [json.loads(r.value)['retry'] for r in fresh.polled] == [1, 1]
    assert [json.loads(r.value)['machine_id'] for r in fresh.polled] == [
        message(i)['machine_id'] for i in (0, 2)]
    assert fresh.commits == [START + 17, START + 18]
    assert len(rows(engine)) == 16
    assert sources.readers[0].oracle_comparisons == 8
    assert not sources.closed  # retry_tail never closes caller-owned resources.
    assert all(row['memory_peak_percent'] == 14 for row in rows(engine))


def test_persistent_missing_four_total_attempts_durable_bypass_before_ack(engine):
    original, fresh = prepare(engine)
    entries = []

    def persist(entry):
        fresh.trace.append(('bypass_persist', entry['machine_id']))
        entries.append(entry)

    result = tail(engine, original, fresh, sources=Sources(missing={0, 2}), persist=persist)
    assert result['processed'] == 6 and result['retry'] == 4 and result['bypass'] == 2
    assert result['done'] == result['rows_inserted'] == result['db_errors'] == 0
    assert [json.loads(r.value)['retry'] for r in fresh.polled] == [1, 1, 2, 2, 3, 3]
    assert len(entries) == 2 and all(e['attempts'] == 4 for e in entries)
    assert {e['machine_id'] for e in entries} == {message(i)['machine_id'] for i in (0, 2)}
    assert all(e['reason'] == 'missing_metrics' for e in entries)
    for index, entry in enumerate(fresh.trace):
        if entry[0] == 'bypass_persist':
            assert fresh.trace[index + 1][0] == 'commit_start'
    partial = [row for row in rows(engine) if row['memory_peak_percent'] is None]
    assert len(partial) == 2 and all(row['memory_percent_sum'] == 0 for row in partial)


def test_existing_known_pair_is_preserved_while_missing_pair_is_filled(engine):
    original, fresh = prepare(engine, missing=(0,))
    before = next(row for row in rows(engine) if row['machine_id'] == message(0)['machine_id'])
    assert before['memory_peak_percent'] is None
    assert tail(engine, original, fresh)['done'] == 1
    after = next(row for row in rows(engine) if row['machine_id'] == message(0)['machine_id'])
    assert after['cpu_percent_sum'] == before['cpu_percent_sum']
    assert after['cpu_peak_percent'] == before['cpu_peak_percent']
    assert after['memory_peak_percent'] == 14


def test_consecutive_database_failures_cross_stage_limit_without_fifth_ack(engine, monkeypatch):
    original, fresh = prepare(engine)
    original['consecutive_db_errors'] = 3

    def failure(*args):
        raise db_error(2013)

    monkeypatch.setattr(worker, '_fact', failure)
    with pytest.raises(worker.WorkerStopped):
        tail(engine, original, fresh)
    assert fresh.commits == [START + 17]
    assert len(fresh.messages) == 19
    assert [m['retry'] for m in fresh.messages[-3:]] == [1, 1, 2]


def test_tail_transient_database_failure_retries_then_success_resets_counter(engine):
    original, fresh = prepare(engine, missing=(0,))
    faults = []

    @event.listens_for(engine, 'before_cursor_execute')
    def failure(conn, cursor, statement, params, context, many):
        if not faults and statement.startswith('SELECT'):
            faults.append(True)
            raise db_error()

    result = tail(engine, original, fresh)
    assert result['processed'] == 2 and result['done'] == result['retry'] == result['db_errors'] == 1
    assert result['consecutive_db_errors'] == 0
    assert [json.loads(r.value)['retry'] for r in fresh.polled] == [1, 2]


@pytest.mark.parametrize('kind', ['publish', 'bypass', 'commit', 'offset_confirmation'])
def test_uncertain_retirement_stops_without_later_ack_redacted(engine, kind, capsys):
    original, fresh = prepare(engine)
    if kind == 'publish':
        fresh.send_error = OSError('SECRET publish')
    elif kind == 'commit':
        fresh.commit_error = OSError('SECRET commit')
    elif kind == 'offset_confirmation':
        fresh.commit_confirm_wrong = True

    def persist(entry):
        raise OSError('SECRET ledger')

    with pytest.raises(worker.WorkerStopped) as error:
        tail(engine, original, fresh, sources=Sources(missing={0, 2}), persist=persist)
    assert 'SECRET' not in str(error.value) + capsys.readouterr().out
    assert len(fresh.commits) == (4 if kind == 'bypass' else int(kind == 'offset_confirmation'))


@pytest.mark.parametrize('change', [
    {'retry': 0}, {'retry': 2}, {'retry': 4}, {'usage_date': '2026-12-06'},
    {'account_id': 'wrong'}, {'recompute': True}, {'billed_minutes': 1},
    {'memory_supported': False}, {'machine_id': message(9)['machine_id']},
])
def test_foreign_out_of_order_or_old_retry_is_rejected_before_source_sql_ack(engine, change):
    original, fresh = prepare(engine)
    fresh.messages[16].update(change)
    sources = Sources()
    baseline = [dict(row) for row in rows(engine)]
    with pytest.raises(worker.WorkerStopped):
        tail(engine, original, fresh, sources=sources)
    assert not fresh.commits and not sources.threads
    assert [dict(row) for row in rows(engine)] == baseline


@pytest.mark.parametrize('kind', ['topic', 'partition', 'offset', 'bool_offset', 'batch',
                                  'foreign_partition', 'oversized', 'malformed', 'baseline'])
def test_retry_record_or_broker_baseline_corruption_is_terminal(engine, kind):
    original, fresh = prepare(engine)

    def damage(record):
        if kind == 'baseline':
            fresh.committed_offset += 1
        elif kind == 'batch':
            return {TP: [record, record]}
        elif kind == 'foreign_partition':
            return {TopicPartition(TOPIC, 1): [record]}
        elif kind in ('oversized', 'malformed'):
            record.value = b'x' * 4097 if kind == 'oversized' else b'{'
        else:
            setattr(record, kind.replace('bool_', ''),
                    {'topic': 'wrong', 'partition': 1, 'offset': 1, 'bool_offset': True}[kind])
        return {TP: [record]}

    fresh.bad_batch = damage
    sources = Sources()
    with pytest.raises(worker.WorkerStopped):
        tail(engine, original, fresh, sources=sources)
    assert not fresh.commits and not sources.threads


@pytest.mark.parametrize('kind', ['auto_commit', 'producer', 'partitions', 'assignment', 'paused'])
def test_fresh_consumer_contract_checked_before_poll(engine, kind):
    original, fresh = prepare(engine)
    if kind == 'auto_commit':
        fresh.config['enable_auto_commit'] = True
    elif kind == 'producer':
        fresh.topic = 'wrong'
    elif kind == 'partitions':
        fresh.partitions_for_topic = lambda _: {0, 1}
    elif kind == 'assignment':
        fresh.assigned = {TopicPartition(TOPIC, 1)}
    else:
        fresh.pause(TP)
    with pytest.raises(worker.WorkerStopped):
        tail(engine, original, fresh)
    assert not fresh.polled and not fresh.commits


def test_empty_join_polls_do_not_count_as_tail_records(engine):
    original, fresh = prepare(engine)
    poll = fresh.poll
    fresh.assigned = set()
    calls = []

    def join(**kwargs):
        calls.append(True)
        if len(calls) < 3:
            return {}
        fresh.assigned = {TP}
        return poll(**kwargs)

    fresh.poll = join
    assert tail(engine, original, fresh)['processed'] == 2
    assert len(calls) == 4


@pytest.mark.parametrize('kind', ['lost', 'foreign', 'paused'])
def test_tail_ownership_loss_on_empty_poll_is_terminal(engine, kind):
    original, fresh = prepare(engine)

    def lost(**kwargs):
        if kind == 'paused':
            fresh.paused_set = {TP}
        else:
            fresh.assigned = set() if kind == 'lost' else {TopicPartition(TOPIC, 1)}
        return {}

    fresh.poll = lost
    with pytest.raises(worker.WorkerStopped):
        tail(engine, original, fresh)
    assert not fresh.commits


def test_no_retry_means_no_poll_or_source_read(engine):
    original, fresh = prepare(engine, missing=())
    sources = Sources()
    result = tail(engine, original, fresh, sources=sources)
    assert result['processed'] == 0 and not fresh.polled and not sources.threads


@pytest.mark.parametrize('change', [
    {'day': 'bad'}, {'day': '2026-12-7'}, {'topic': 'shared'}, {'start_offset': True},
    {'start_offset': -1}, {'replay_days': 1},
])
def test_invalid_tail_scope(engine, change):
    original, fresh = prepare(engine)
    with pytest.raises(worker.WorkerStopped):
        tail(engine, original, fresh, **change)
    assert not fresh.polled


@pytest.mark.parametrize('change', [
    {'retry_keys': 'not a list'}, {'retry_keys': [None]}, {'retry_keys': []},
    {'retry_keys': ['same', 'same']}, {'retry_key_sha256': '0' * 64},
    {'processed': 0}, {'processed': 5001}, {'processed': 17}, {'done': True},
    {'bypass': 1}, {'consecutive_db_errors': 5}, {'consecutive_db_errors': -1},
])
def test_invalid_original_evidence_rejected_before_poll(engine, change):
    original, fresh = prepare(engine)
    original.update(change)
    with pytest.raises(worker.WorkerStopped):
        tail(engine, original, fresh)
    assert not fresh.polled


def test_empty_retry_poll_deadline_is_bounded(engine, monkeypatch):
    original, fresh = prepare(engine)
    fresh.messages = fresh.messages[:16]
    monkeypatch.setattr(scale, 'TAIL_WAIT_SECONDS', 0.005)
    with pytest.raises(worker.WorkerStopped):
        tail(engine, original, fresh)
    assert not fresh.commits


def test_tail_progress_redacts_identity(engine, capsys):
    original, fresh = prepare(engine, missing=tuple(range(16)))
    assert tail(engine, original, fresh)['done'] == 16
    output = capsys.readouterr().out
    assert 'serial_tail_progress' in output and '/subscriptions/' not in output


def test_tail_preserves_unexpected_extra_record_for_final_broker_reconciliation(engine):
    original, fresh = prepare(engine, missing=(0,))
    fresh.messages.append(message(7, retry=1))
    assert tail(engine, original, fresh)['done'] == 1
    assert len(fresh.polled) == 1 and fresh.position == START + 17
    assert len(fresh.messages) == 18  # Caller must reject end != committed.


def test_reader_protocol_requires_observed_oracle(engine):
    original, fresh = prepare(engine)
    with pytest.raises(worker.WorkerStopped):
        scale.retry_tail(engine, SimpleNamespace(), fresh, fresh, day=DAY, replay_days=90,
                         record_bypass=lambda _: None, original=original,
                         start_offset=START + 16, topic=TOPIC)
    assert not fresh.polled
