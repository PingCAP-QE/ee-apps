"""Azure Dev daily originals: three independent source readers, one SQL writer.

The caller owns the dedicated partition exclusively and verifies publication and
final broker/SQL accounting. Close the paused originals consumer before creating
a fresh consumer for retry_tail; never resume it. No external recovery artifacts
or historical queue state are needed.
"""
import contextlib
import hashlib
import io
import json
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import date
from decimal import Decimal

from kafka import TopicPartition, errors
from kafka.future import Future
from kafka.protocol.commit import OffsetFetchRequest
from kafka.structs import OffsetAndMetadata

from cost_insight.utilization import azure, azure_queue
from cost_insight.utilization.azure_backfill_worker import WorkerStopped, process_one

MAX_ORIGINALS = 5000
READERS = 3
INPUT_WAIT_SECONDS = 60
TAIL_WAIT_SECONDS = 13800


class ObservedReader:
    """Compare native float results with an independent raw Decimal oracle.

    One wrapper/native reader per source thread. The owner closes reader.close().
    Missing source pairs remain missing, including confirmed unavailable members.
    """

    def __init__(self, reader):
        self.reader = reader
        self.fresh_complete = self.oracle_comparisons = 0
        self.last = None
        original = reader.opener

        @contextlib.contextmanager
        def observed(request, **kwargs):
            with original(request, **kwargs) as response:
                raw = response.read(azure.MAX_RESPONSE_BYTES + 1)
                if response.status != 200 or len(raw) > azure.MAX_RESPONSE_BYTES:
                    raise ValueError('invalid native source response')
                self.payloads.append(json.loads(raw))

                class Response(io.BytesIO):
                    status = 200

                with Response(raw) as replay:
                    yield replay
        reader.opener = observed

    def daily(self, day, region, resource_class, ids):
        self.payloads = []
        self.last = self.reader.daily(day, region, resource_class, ids)
        expected = {}
        for payload in self.payloads:
            for resource in payload['values']:
                values = {}
                for metric in resource['value']:
                    series = metric.get('timeseries') or []
                    points = series[0].get('data', []) if series else []
                    if not points:
                        continue
                    point = points[0]
                    pairs = ([('cpu_avg_percent', 'average'), ('cpu_peak_percent', 'maximum')]
                             if metric['name']['value'] == 'Percentage CPU' else
                             [('memory_avg_percent', 'average'), ('memory_peak_percent', 'minimum')])
                    for output, source in pairs:
                        if point.get(source) is not None:
                            value = Decimal(str(point[source]))
                            values[output] = Decimal(100) - value if output.startswith('memory') else value
                expected[resource['resourceid']] = values
        for machine, values in expected.items():
            for key, value in values.items():
                actual = self.last[machine][key]
                if actual is None or abs(Decimal(str(actual)) - value) > Decimal('0.000000001'):
                    raise ValueError('independent native Decimal oracle mismatch')
                self.oracle_comparisons += 1
        self.fresh_complete += sum(all(v is not None for v in values.values()) for values in self.last.values())
        return self.last


def _initial_offset_fetch(consumer, tp):
    # 2.2.3 discards every negative wire offset into {}; accept ONLY explicit -1
    # for this exact partition, never an empty/foreign/other-negative response.
    coordinator = consumer._coordinator
    node = coordinator.coordinator()
    if node is None:
        return Future().failure(errors.GroupCoordinatorNotAvailableError)
    if not consumer._client.ready(node):
        return Future().failure(errors.NodeNotReadyError)
    request = OffsetFetchRequest[1](coordinator.group_id, [(tp.topic, [tp.partition])])
    result = Future()

    def received(response):
        try:
            topics = response.topics
            if len(topics) != 1 or topics[0][0] != tp.topic or len(topics[0][1]) != 1:
                raise ValueError
            partition, offset, metadata, code = topics[0][1][0]
            if (partition != tp.partition or type(offset) is not int or offset < -1
                    or type(code) is not int):
                raise ValueError
            if code == 0 and offset == -1:
                result.success({tp: OffsetAndMetadata(-1, metadata)})
            else:
                coordinator._handle_offset_fetch_response(result, response)
        except Exception:  # noqa: BLE001 -- malformed protocol data must fail closed, without payloads.
            result.failure(WorkerStopped('invalid initial broker OffsetFetch response'))

    consumer._client.send(node, request).add_callback(received).add_errback(result.failure)
    return result


def _broker_committed(consumer, tp, *, initial_zero=False):
    # Pinned 2.2.3: owned committed() is cached; poll(future=...) is unbounded.
    # Retry ONLY completed, explicitly transient read failures, never the commit.
    transient = (errors.NodeNotReadyError, errors.GroupLoadInProgressError,
                 errors.GroupCoordinatorNotAvailableError, errors.NotCoordinatorForGroupError,
                 errors.RequestTimedOutError, errors.KafkaConnectionError)
    deadline = time.monotonic() + 20
    phase, attempt = 'ownership', 0

    def owned():
        nonlocal phase
        if consumer.assignment() != {tp}:
            phase = 'offset_fetch_ownership'
            raise WorkerStopped('partition ownership changed during OffsetFetch')
        if time.monotonic() >= deadline:
            phase = 'offset_fetch_deadline'
            raise WorkerStopped('broker OffsetFetch deadline exceeded')

    def poll(timeout_ms):
        owned()
        # Re-cap at the call boundary; no future means exactly one SDK iteration.
        consumer._client.poll(timeout_ms=min(timeout_ms, max(0, int(
            (deadline - time.monotonic()) * 1000))))
        owned()

    try:
        for attempt in range(1, 6):
            phase = 'ownership'
            owned()
            phase = 'offset_fetch_send'
            future = (_initial_offset_fetch(consumer, tp) if initial_zero else
                      consumer._coordinator._send_offset_fetch_request([tp]))
            phase = 'offset_fetch_poll'
            poll(0)
            while not future.is_done:
                poll(min(100, max(0, int((deadline - time.monotonic()) * 1000))))
            phase = 'offset_fetch_response'
            if future.succeeded():
                offsets = future.value
                if (not isinstance(offsets, dict) or set(offsets) != {tp}
                        or not isinstance(offsets[tp], OffsetAndMetadata)
                        or type(offsets[tp].offset) is not int
                        or offsets[tp].offset < (-1 if initial_zero else 0)):
                    raise WorkerStopped('invalid broker OffsetFetch response')
                return max(0, offsets[tp].offset)
            error = future.exception
            error_type = error if isinstance(error, type) else type(error)
            if error_type not in transient or attempt == 5:
                _log('parallel_offset_fetch_failed', {'phase': phase, 'attempt': attempt,
                                                       'error_type': error_type.__name__})
                raise WorkerStopped('broker OffsetFetch not confirmed')
            _log('parallel_offset_fetch_retry', {'phase': phase, 'attempt': attempt,
                                                  'error_type': error_type.__name__})
            phase = 'offset_fetch_backoff'
            # Service metadata refresh/connections during a bounded linear backoff.
            retry_at = min(deadline, time.monotonic() + attempt * 0.1)
            while time.monotonic() < retry_at:
                poll(min(100, max(0, int((retry_at - time.monotonic()) * 1000))))
    except Exception as exc:  # noqa: BLE001 -- never log exception payloads.
        _log('parallel_offset_fetch_stopped', {'phase': phase, 'attempt': attempt,
                                               'error_type': type(exc).__name__})
        raise WorkerStopped('broker OffsetFetch not confirmed') from None


def _hash(keys):
    return hashlib.sha256('\n'.join(sorted(set(keys))).encode()).hexdigest()


def _log(event, result):
    # No raw identity, retry_keys, source body, SDK or SQL exception payloads.
    print(json.dumps({'event': event, **{k: v for k, v in result.items()
                                       if k != 'retry_keys'}}, sort_keys=True), flush=True)


class _CachedReader:
    def __init__(self, message, values, error):
        self.message, self.values, self.error = message, values, error
        self.last = None
        self.used = False

    def daily(self, day, region, resource_class, ids):
        m = self.message
        if (self.used or str(day) != m['usage_date'] or region != m['region']
                or resource_class != m['resource_class'] or ids != [m['machine_id']]):
            raise WorkerStopped('cached source identity changed')
        self.used = True
        if self.error is not None:
            raise self.error
        self.last = self.values
        return self.last


class _SingleRecord:
    def __init__(self, consumer, tp, record, check):
        self.consumer, self.tp, self.record, self.check = consumer, tp, record, check
        self.polled = self.acked = self.commit_started = False

    def poll(self, *, timeout_ms, max_records):
        if self.polled or (timeout_ms, max_records) != (1000, 1):
            raise WorkerStopped('invalid local single-record poll')
        self.polled = True
        return {self.tp: [self.record]}

    def commit(self):
        if not self.polled or self.commit_started:
            raise WorkerStopped('invalid local single-record ACK')
        self.check()
        self.commit_started = True
        target = self.record.offset + 1
        # NEVER commit the underlying position, which already includes prefetch.
        try:
            self.consumer.commit(offsets={self.tp: OffsetAndMetadata(target, '')})
        except Exception as exc:  # noqa: BLE001 -- uncertain commit is terminal, never retried here.
            _log('parallel_ack_stopped', {'phase': 'commit_call', 'error_type': type(exc).__name__})
            raise WorkerStopped('explicit offset commit uncertain') from None
        if _broker_committed(self.consumer, self.tp) != target:
            _log('parallel_ack_stopped', {'phase': 'offset_target', 'error_type': 'OffsetMismatch'})
            raise WorkerStopped('explicit offset ACK not confirmed')
        self.check()
        self.acked = True


def run_originals(engine, reader_factory, consumer, producer, *, day, replay_days,
                  record_bypass, start_offset, topic, expected_input_key_sha256, count) -> dict:
    """Process exactly count distinct retry=0 originals, or fail closed (no result).

    count is required and bounded to 1..5000. The caller must close this paused
    consumer before a fresh serial retry-tail consumer, carrying the returned
    consecutive_db_errors into the next formal process_one call.

    Only this calling thread touches Kafka or SQL. Source threads each own one
    ObservedReader and native credential. Counters include all attempted source
    prefetches, even a read unused after a pre-read DB failure. inserted retains
    process_one's verified-new-row semantics, not a total of all SQL side effects.
    """
    started = time.monotonic()
    result = {'processed': 0, 'done': 0, 'retry': 0, 'bypass': 0, 'rows_inserted': 0,
              'oracle_comparisons': 0, 'fresh_complete': 0, 'elapsed_seconds': 0.0,
              'source_429': 0, 'http_requests': 0, 'max_inflight': 0, 'db_errors': 0,
              'done_key_sha256': _hash([]), 'retry_key_sha256': _hash([]),
              'input_key_sha256': _hash([]), 'retry_keys': [], 'consecutive_db_errors': 0}
    readers, pending = [], deque()
    local, lock, fatal = threading.local(), threading.Lock(), threading.Event()
    active = 0
    tp = TopicPartition(topic, 0)
    pool = None
    consecutive = 0
    done_keys, inputs, machine_ids = set(), set(), set()

    def check():
        if fatal.is_set():
            raise WorkerStopped('uncertain source prefetch; originals stopped')
        if consumer.assignment() != {tp}:
            raise WorkerStopped('partition ownership changed')

    def heartbeat():
        check()
        if consumer.paused() != {tp} or consumer.poll(timeout_ms=0, max_records=1):
            raise WorkerStopped('paused consumer returned records or lost pause')
        check()
        if consumer.paused() != {tp}:
            raise WorkerStopped('partition pause changed during heartbeat')

    def fetch(message):
        nonlocal active
        try:
            if fatal.is_set():
                raise WorkerStopped('source pipeline stopped')
            if not hasattr(local, 'observed'):
                observed = reader_factory()
                with lock:
                    # Factory must return independent wrappers AND native readers.
                    if any(observed is r or observed.reader is r.reader for r in readers):
                        raise WorkerStopped('reader factory reused a reader')
                    readers.append(observed)
                original = observed.reader.opener

                @contextlib.contextmanager
                def counted(request, **kwargs):
                    with lock:
                        result['http_requests'] += 1
                    try:
                        with original(request, **kwargs) as response:
                            yield response
                    except Exception as exc:
                        if azure.http_status(exc) == 429:
                            with lock:
                                result['source_429'] += 1
                            _log('parallel_source_429', {'http_status': 429})
                        raise
                observed.reader.opener = counted
                local.observed = observed
            observed = local.observed
            with lock:
                active += 1
                result['max_inflight'] = max(result['max_inflight'], active)
            try:
                return observed.daily(date.fromisoformat(day), message['region'],
                                      message['resource_class'], [message['machine_id']]), None
            finally:
                with lock:
                    active -= 1
        except Exception as exc:  # noqa: BLE001 -- preserve formal classification, never log payloads.
            # Known source transport failures retain the formal worker retry path.
            # Unknown identity/parser/oracle failures stop ALL later ACKs immediately.
            if not azure.transient_error(exc):
                fatal.set()
            return None, exc

    def database_error(diagnostic):
        if diagnostic.get('error_class') == 'DatabaseError':
            result['db_errors'] += 1
            _log('parallel_database_error', {k: diagnostic[k] for k in
                                            ('phase', 'db_code', 'consecutive_db_errors')})

    def progress(event):
        result['elapsed_seconds'] = round(time.monotonic() - started, 6)
        # Oracle totals and identity hashes are finalized only after threads close.
        counters = ('processed', 'done', 'retry', 'bypass', 'rows_inserted', 'elapsed_seconds',
                    'source_429', 'http_requests', 'max_inflight', 'db_errors')
        _log(event, result if event == 'parallel_complete' else {k: result[k] for k in counters})

    try:
        if (type(count) is not int or not 1 <= count <= MAX_ORIGINALS
                or type(day) is not str or date.fromisoformat(day).isoformat() != day
                or type(start_offset) is not int or start_offset < 0
                or type(topic) is not str or not topic.startswith('azure-')
                or type(expected_input_key_sha256) is not str
                or len(expected_input_key_sha256) != 64
                or any(c not in '0123456789abcdef' for c in expected_input_key_sha256)):
            raise WorkerStopped('invalid originals scope')
        azure.validate_day(date.fromisoformat(day), replay_days=replay_days)
        if (consumer.config.get('enable_auto_commit') is not False
                or producer.topic != topic or consumer.partitions_for_topic(topic) != {0}):
            raise WorkerStopped('unexpected Kafka configuration')
        if consumer.assignment() and consumer.assignment() != {tp}:
            raise WorkerStopped('unexpected initial partition ownership')
        records = []
        assigned = bool(consumer.assignment())
        deadline = time.monotonic() + INPUT_WAIT_SECONDS
        # Initial group join can return empty polls. Bound the entire prefetch,
        # without sleeping or counting empties as records. Never poll count+1.
        while len(records) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WorkerStopped('original input prefetch deadline exceeded')
            batches = consumer.poll(timeout_ms=min(1000, max(1, int(remaining * 1000))), max_records=1)
            ownership = consumer.assignment()
            if ownership not in (set(), {tp}) or (assigned and not ownership):
                raise WorkerStopped('partition ownership changed during input')
            assigned = assigned or bool(ownership)
            if not batches:
                continue
            if set(batches) != {tp} or len(batches[tp]) != 1:
                raise WorkerStopped('expected original record absent or foreign batch')
            check()
            record = batches[tp][0]
            if (record.topic != topic or record.partition != 0
                    or type(record.offset) is not int or record.offset != start_offset + len(records)):
                raise WorkerStopped('original record offset or baseline changed')
            raw = record.value
            if isinstance(raw, (bytes, str)):
                if len(raw) > 4096:
                    raise WorkerStopped('oversized original record')
                raw = json.loads(raw)
            m = azure_queue.validate_message(raw)
            key = m['region'] + '|' + m['machine_id']
            if (m['usage_date'] != day or m['retry'] != 0 or m['recompute']
                    or m['billed_minutes'] is not None or not m['memory_supported']
                    or key in inputs or m['machine_id'] in machine_ids):
                raise WorkerStopped('unexpected or duplicate original identity')
            inputs.add(key)
            machine_ids.add(m['machine_id'])
            records.append((record, m))
        result['input_key_sha256'] = _hash(inputs)
        if result['input_key_sha256'] != expected_input_key_sha256:
            raise WorkerStopped('frozen input identity hash mismatch')
        if start_offset == 0 and consumer.beginning_offsets([tp]) != {tp: 0}:
            raise WorkerStopped('initial broker beginning offset changed')
        if _broker_committed(consumer, tp, initial_zero=start_offset == 0) != start_offset:
            raise WorkerStopped('initial broker committed offset changed')
        check()
        consumer.pause(tp)
        heartbeat()
        pool = ThreadPoolExecutor(max_workers=READERS, thread_name_prefix='azure-originals')
        cursor = iter(records)

        def submit():
            item = next(cursor, None)
            if item is not None:
                record, message = item
                pending.append((record, message, pool.submit(fetch, message)))

        for _ in range(READERS):
            submit()
        while pending:
            record, message, future = pending.popleft()
            while True:
                heartbeat()
                try:
                    values, error = future.result(timeout=0.25)
                    break
                except FutureTimeout:
                    continue
            check()
            adapter = _SingleRecord(consumer, tp, record, check)
            try:
                current = process_one(engine, _CachedReader(message, values, error), adapter, producer,
                                      day=day, replay_days=replay_days, record_bypass=record_bypass,
                                      consecutive_db_errors=consecutive)
            except WorkerStopped as exc:
                # The pinned worker exposes a sanitized JSON diagnostic on DB stop,
                # including the fifth fault which has no returned/ACKed outcome.
                try:
                    diagnostic = json.loads(str(exc))
                except ValueError:
                    diagnostic = {}
                if isinstance(diagnostic, dict):
                    database_error(diagnostic)
                raise
            if current is None or not adapter.acked or current['status'] not in ('done', 'retry', 'bypass'):
                raise WorkerStopped('unexpected formal worker outcome')
            status = current['status']
            key = message['region'] + '|' + message['machine_id']
            result['processed'] += 1
            result[status] += 1
            result['rows_inserted'] += int(current['inserted'])
            consecutive = result['consecutive_db_errors'] = current['consecutive_db_errors']
            if status == 'done':
                done_keys.add(key)
            elif status == 'retry':
                result['retry_keys'].append(key)
            database_error(current)
            if result['processed'] % 10 == 0:
                progress('parallel_progress')
            submit()
        heartbeat()
        if (result['processed'] != count or result['processed'] != sum(result[s] for s in ('done', 'retry', 'bypass'))
                or not adapter.acked or record.offset + 1 != start_offset + count):
            raise WorkerStopped('originals accounting mismatch')
    except Exception:  # noqa: BLE001 -- redact all external exception payloads.
        # No result implies uncertain/failed execution; caller must retain failed Job.
        fatal.set()
        progress('parallel_stopped')
        raise WorkerStopped('parallel originals stopped; no continuation authorized') from None
    finally:
        fatal.set()
        for _, _, future in pending:
            future.cancel()
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
        close_failed = False
        for observed in readers:
            result['oracle_comparisons'] += observed.oracle_comparisons
            result['fresh_complete'] += observed.fresh_complete
            try:
                observed.reader.close()  # ObservedReader itself has no close().
            except Exception:  # noqa: BLE001 -- disposal uncertainty is terminal and redacted.
                close_failed = True
        if close_failed:
            progress('parallel_close_failed')
            raise WorkerStopped('native reader disposal uncertain') from None
    result['done_key_sha256'] = _hash(done_keys)
    result['retry_key_sha256'] = _hash(result['retry_keys'])
    progress('parallel_complete')
    return result


def retry_tail(engine, reader, consumer, producer, *, day, replay_days, record_bypass,
               original, start_offset, topic):
    """Drain only this day's newly produced retries with a fresh consumer.

    original is run_originals' returned dict; start_offset is the first retry's
    offset. The caller closes consumer and the ObservedReader's native reader,
    then verifies final broker end/committed offsets and SQL/bypass accounting.
    """
    totals = {'processed': 0, 'done': 0, 'retry': 0, 'bypass': 0, 'rows_inserted': 0,
              'db_errors': 0, 'consecutive_db_errors': 0}
    tp = TopicPartition(topic, 0)

    def check():
        if consumer.assignment() != {tp} or consumer.paused():
            raise WorkerStopped('tail partition ownership or pause changed')

    try:
        if (type(day) is not str or date.fromisoformat(day).isoformat() != day
                or type(start_offset) is not int or start_offset < 0
                or type(topic) is not str or not topic.startswith('azure-')
                or not isinstance(reader, ObservedReader)):
            raise WorkerStopped('invalid retry scope')
        azure.validate_day(date.fromisoformat(day), replay_days=replay_days)
        keys = original['retry_keys']
        counters = ('processed', 'done', 'retry', 'bypass', 'consecutive_db_errors')
        if (any(type(original[k]) is not int or original[k] < 0 for k in counters)
                or not 1 <= original['processed'] <= MAX_ORIGINALS
                or original['processed'] != original['done'] + original['retry']
                or original['bypass'] != 0 or original['consecutive_db_errors'] >= 5
                or not isinstance(keys, list) or any(type(k) is not str for k in keys)
                or len(set(keys)) != len(keys) or len(keys) != original['retry']
                or _hash(keys) != original['retry_key_sha256']):
            raise WorkerStopped('invalid original retry evidence')
        if (consumer.config.get('enable_auto_commit') is not False or consumer.paused()
                or producer.topic != topic or consumer.partitions_for_topic(topic) != {0}
                or (consumer.assignment() and consumer.assignment() != {tp})):
            raise WorkerStopped('unexpected fresh tail consumer configuration')
        waiting = deque((identity, 1) for identity in keys)
        consecutive = totals['consecutive_db_errors'] = original['consecutive_db_errors']
        deadline = time.monotonic() + TAIL_WAIT_SECONDS
        assigned = bool(consumer.assignment())
        while waiting:
            if time.monotonic() >= deadline or totals['processed'] >= MAX_ORIGINALS * 3:
                raise WorkerStopped('tail finite deadline exceeded')
            batch = consumer.poll(timeout_ms=1000, max_records=1)
            ownership = consumer.assignment()
            if ownership not in (set(), {tp}) or (assigned and not ownership) or consumer.paused():
                raise WorkerStopped('tail partition ownership or pause changed')
            assigned = assigned or bool(ownership)
            if not batch:
                continue
            check()
            if set(batch) != {tp} or len(batch[tp]) != 1:
                raise WorkerStopped('foreign tail partition/batch')
            record = batch[tp][0]
            if (record.topic != topic or record.partition != 0 or type(record.offset) is not int
                    or record.offset != start_offset + totals['processed']):
                raise WorkerStopped('tail record offset changed')
            raw = record.value
            if isinstance(raw, (str, bytes)):
                if len(raw) > 4096:
                    raise WorkerStopped('oversized retry')
                raw = json.loads(raw)
            message = azure_queue.validate_message(raw)
            expected_key, expected_retry = waiting[0]
            if (message['usage_date'] != day
                    or message['region'] + '|' + message['machine_id'] != expected_key
                    or message['retry'] != expected_retry or message['recompute']
                    or message['billed_minutes'] is not None or not message['memory_supported']):
                raise WorkerStopped('foreign or out-of-order retry; no SQL or ACK')
            if totals['processed'] == 0 and _broker_committed(consumer, tp) != start_offset:
                raise WorkerStopped('initial tail broker committed offset changed')
            adapter = _SingleRecord(consumer, tp, record, check)
            current = process_one(engine, reader, adapter, producer, day=day,
                                  replay_days=replay_days, consecutive_db_errors=consecutive,
                                  record_bypass=record_bypass)
            if (current is None or not adapter.acked or current['status'] not in ('done', 'retry', 'bypass')
                    or current['region'] + '|' + current['machine_id'] != expected_key
                    or current['retry'] != expected_retry):
                raise WorkerStopped('invalid formal tail outcome')
            waiting.popleft()
            status = current['status']
            if status == 'retry':
                if expected_retry >= azure_queue.MAX_RETRIES:
                    raise WorkerStopped('retry budget exceeded')
                waiting.append((expected_key, expected_retry + 1))
            totals['processed'] += 1
            totals[status] += 1
            totals['rows_inserted'] += int(current['inserted'])
            totals['db_errors'] += current.get('error_class') == 'DatabaseError'
            consecutive = totals['consecutive_db_errors'] = current['consecutive_db_errors']
            if totals['processed'] % 10 == 0:
                _log('serial_tail_progress', totals)
        return totals
    except Exception:  # noqa: BLE001 -- no source, SDK or persistence payloads escape.
        _log('serial_tail_stopped', totals)
        raise WorkerStopped('serial retry tail stopped; no continuation authorized') from None
