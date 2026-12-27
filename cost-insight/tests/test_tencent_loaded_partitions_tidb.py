"""Opt-in isolated TiDB 8.5.3, native importer -> separate-process recovery -> ACK."""
import os

import pytest
from sqlalchemy import event, text

import test_tencent_loaded_partitions as cases
from cost_insight.jobs import resource_current as p
from cost_insight.jobs import tencent_loaded_partitions as loaded
from test_current_refresh_tidb import tidb as tidb  # noqa: PLC0414
from test_tencent_loaded_partitions import (
    ACCOUNT,
    BILL,
    DAY,
    W,
    exercise_failure,
    raw,
    recover_in_new_process,
    run,
    seed,
)

pytestmark = pytest.mark.skipif(not os.environ.get('COST_REFRESH_TIDB_URL'), reason='owned loopback TiDB opt-in')


@pytest.mark.parametrize('fault', ['delete', 'partial', 'final_ack'])
def test_real_tidb_protected_source_fault_and_fresh_process_native_recovery(tidb, tmp_path, monkeypatch, fault):
    _, _, old, pointer, digest = seed(tidb, tmp_path/'evidence.json', monkeypatch)
    exercise_failure(tidb, monkeypatch, old, pointer, digest, fault, restart=True)


@pytest.mark.parametrize('fault', ['serving', 'ack'])
def test_real_tidb_serving_or_ack_fault_recovers_without_repeating_source(tidb, tmp_path, monkeypatch, fault):
    seed(tidb, tmp_path/'evidence.json', monkeypatch)
    run(tidb)
    original_raw = raw(tidb)
    with tidb.connect() as c:
        source_token = p.load(c, W)['inputs']['S']['token']
    fired = []
    def fail(c, cursor, statement, parameters, context, many):
        clean = ' '.join(statement.replace('`', '').upper().split())
        target = 'INSERT INTO '+p.DAILY.upper() if fault == 'serving' else 'DELETE FROM COST_JOB_STATE'
        if not fired and clean.startswith(target):
            fired.append(True)
            raise RuntimeError('synthetic native publication fault')
    event.listen(tidb, 'before_cursor_execute', fail)
    try:
        outcome, fetched = recover_in_new_process(tidb, in_process=True)
    finally:
        event.remove(tidb, 'before_cursor_execute', fail)
    assert fired and outcome['failed'] and fetched == []
    tidb.dispose()
    outcome, fetched = recover_in_new_process(tidb)
    assert not outcome['failed'] and fetched == []
    assert raw(tidb) == original_raw
    with tidb.connect() as c:
        assert p.load(c, W)['inputs']['S']['token'] == source_token
        for day in (DAY, BILL):
            w = p.window('tencent', ACCOUNT, day)
            state = p.load(c, w)
            assert p.queue(c, w) is None
            assert state['ack_receipt'] == p.ack_request(state, p.verify_certificate(c, w))
        assert c.execute(text('SELECT COUNT(*) FROM '+loaded.TABLE)).scalar_one() == 22


def test_real_tidb_strict_negative_then_takeover_noop_and_cross_month(tidb, tmp_path, monkeypatch):
    evidence = seed(tidb, tmp_path/'evidence.json', monkeypatch)
    prepared = (tidb, tmp_path/'evidence.json', evidence)
    monkeypatch.setenv(loaded.EVIDENCE_ENV, str(tmp_path/'missing.json'))
    with pytest.raises(p.CurrentConflict):
        run(tidb)
    assert raw(tidb) == evidence[2]
    monkeypatch.setenv(loaded.EVIDENCE_ENV, str(tmp_path/'evidence.json'))
    cases.test_same_input_noop_and_cross_month_old_new_union(prepared)


@pytest.mark.parametrize('page_size', [1, 8])
def test_real_tidb_bounded_read_amplification(tidb, tmp_path, monkeypatch, page_size):
    evidence = seed(tidb, tmp_path/'evidence.json', monkeypatch)
    cases.test_raw_read_amplification_is_not_per_page_and_writes_are_partition_bounded(
        (tidb, tmp_path/'evidence.json', evidence), monkeypatch, page_size)


@pytest.mark.parametrize('change', ['none', 'approved_focus', 'unapproved_other'])
def test_real_tidb_scheduled_d5_keeps_unchanged_protected_windows(tidb, tmp_path, monkeypatch, change):
    evidence = seed(tidb, tmp_path/'evidence.json', monkeypatch)
    cases.test_scheduled_d5_preserves_unchanged_unapproved_protected_windows(
        (tidb, tmp_path/'evidence.json', evidence), change)
