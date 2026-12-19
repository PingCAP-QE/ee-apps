"""Public new-day imports at the real daily/manifest and completion seams.

Only the warehouse boundary and clock are synthetic; SQLite executes source,
attribution, serving and receipt SQL. Real TiDB acceptance is separate.
"""
import json
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import event, text

from cost_insight.jobs import resource_current as current
from cost_insight.jobs.sync_pub_ci_qa_billing import (
    ReplacementAuthority,
    reference_digest,
    sync_billing_day,
    sync_frozen_manifest,
)
from cost_insight.jobs.sync_public_billing_daily import run_sync_public_billing_daily
from cost_insight.sources.pub_ci_qa_billing_export import (
    ACCOUNTS,
    BillingScope,
    canonical_json,
    freeze_billing_day,
)
from test_pub_billing_sync import pub_engine as pub_engine  # noqa: PLC0414
from test_public_billing_daily import APPROVED, DAY, GCP, NOW, BillingClient, prepare, raw
from test_resource_current_alignment import snapshot
from test_resource_current_review_regressions import _SCHEMA_BY_TABLE


@pytest.fixture
def current_engine(pub_engine, monkeypatch):
    daily = _SCHEMA_BY_TABLE['cost_resource_serving_daily'].replace(
        'cost_resource_serving_daily', current.DAILY).replace(
        'materialization_version TEXT', 'row_identity TEXT, materialization_version TEXT').replace(
        'UNIQUE (materialization_version, basis_key, vendor, account_id, usage_date,\n              owner_key, resource_key, target_branch)',
        'UNIQUE (vendor,account_id,usage_date,row_identity)')
    for column in ('materialization_version TEXT', 'basis_key TEXT', 'resource_identity_kind TEXT',
                   'metadata_variant_count INTEGER', 'source_row_count INTEGER', 'calculated_at TEXT'):
        daily = daily.replace(', ' + column, '')
    certificate = _SCHEMA_BY_TABLE['cost_resource_serving_publication'].replace(
        'cost_resource_serving_publication', current.PUBLICATION).replace(
        'active_materialization_version TEXT,',
        'refresh_epoch INTEGER, source_revision INTEGER, output_row_count INTEGER, output_digest TEXT,').replace(
        'PRIMARY KEY (basis_key, vendor, account_id, usage_date)',
        'PRIMARY KEY (vendor, account_id, usage_date)')
    for column in ('basis_key TEXT,', 'source_allocation_version TEXT,', 'detail_list_cost REAL,',
                   'published_at TEXT DEFAULT CURRENT_TIMESTAMP,', 'tiflash_ready_at TEXT,'):
        certificate = certificate.replace(column, '')
    with pub_engine.begin() as c:
        c.exec_driver_sql(daily)
        c.exec_driver_sql(certificate)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    return pub_engine


def prepare_once(engine, vendor, account):
    with engine.connect() as c:
        registered = c.execute(text('SELECT 1 FROM cost_sources WHERE vendor=:v AND account_id=:a'),
                               {'v': vendor, 'a': account}).first()
    if not registered:
        return prepare(engine, vendor, account)
    return 'resource_allocation' if vendor in ('aws', 'azure') else None


def run(engine, vendor='gcp', account=GCP, rows=None, **kwargs):
    tcms = prepare_once(engine, vendor, account)
    return run_sync_public_billing_daily(engine, vendor=vendor, account_id=account,
        tcms_allocation_table=tcms, enabled=True, now=NOW,
        client=BillingClient(vendor, account, {DAY: rows or [raw(vendor, account)]}), **kwargs)


@pytest.mark.parametrize('vendor,account', APPROVED)
def test_new_daily_completes_with_current_certificate_public_receipt_and_exact_ack(current_engine, vendor, account):
    assert run(current_engine, vendor, account)['completed_usage_dates'] == [DAY.isoformat()]
    w = current.window(vendor, account, DAY)
    with current_engine.connect() as c:
        cert = current.verify_certificate(c, w)
        control = current.load(c, w)
        public = json.loads(c.execute(text("SELECT watermark_json FROM cost_job_state "
            "WHERE job_name LIKE 'pub_billing:%'")).scalar_one())
        assert public['stage'] == 'complete' and public['serving_protocol'] == 'current_v1'
        assert public['current_receipt'] == control['ack_receipt']
        assert public['current_receipt']['output_digest'] == cert['output_digest']
        assert c.execute(text('SELECT currency,effective_cost,credit_amount,net_cost FROM '
                              + current.DAILY)).one() == ('USD', None, None, None)
        assert c.execute(text('SELECT COUNT(*) FROM cost_resource_serving_daily')).scalar_one() == 0
        assert c.execute(text("SELECT COUNT(*) FROM cost_job_state WHERE job_name LIKE 'daily_attribution:%'")).scalar_one() == 0
    assert run(current_engine, vendor, account)['completed_usage_dates'] == []


def explicit(engine, vendor='gcp', account=GCP, rows=None, *, authority_changes=None):
    tcms = prepare_once(engine, vendor, account)
    frozen = freeze_billing_day(BillingScope(vendor, account, DAY, (DAY,)), rows or [raw(vendor, account)])
    authority = ReplacementAuthority.local_fixture(frozen, 'explicit-new-day')
    if authority_changes:
        authority = replace(authority, **authority_changes)
    with engine.connect() as c:
        lookup = reference_digest(c, frozen.scope, tcms)
    return sync_billing_day(engine, frozen, owner='fixture', run_id='explicit',
        lookup_digest=lookup, authority=authority, enabled=True, tcms_allocation_table=tcms)


@pytest.mark.parametrize('vendor,account', [(v, a) for v, accounts in ACCOUNTS.items() for a in sorted(accounts)])
def test_explicit_new_day_keeps_all_thirteen_accounts(current_engine, vendor, account):
    assert explicit(current_engine, vendor, account)['stage'] == 'complete'
    before = snapshot(current_engine)
    assert explicit(current_engine, vendor, account)['stage'] == 'complete'
    assert snapshot(current_engine) == before


@pytest.mark.parametrize('length', [512, 513, 1024])
def test_public_resource_ids_are_preserved_not_truncated(current_engine, length):
    explicit(current_engine, rows=[raw(resource_id='x' * length, resource_name='named')])
    with current_engine.connect() as c:
        assert c.execute(text('SELECT resource_id FROM ' + current.DAILY)).scalar_one() == 'x' * length


def test_overlong_public_id_rejected_without_mutating_any_table(current_engine):
    before = snapshot(current_engine)
    with pytest.raises(ValueError, match='resource_id'):
        explicit(current_engine, rows=[raw(resource_id='x' * 1025, resource_name='named')])
    assert snapshot(current_engine) == before


def test_no_resource_day_completes_real_zero_detail_obligation(current_engine):
    rows = [raw(resource_id=None, resource_name=None, list_price_usd='0')]
    explicit(current_engine, rows=rows)
    with current_engine.connect() as c:
        control = current.load(c, current.window('gcp', GCP, DAY))
        assert control['inputs']['D']['status'] == 'complete'
        assert c.execute(text('SELECT COUNT(*) FROM cost_unmatched_resource_daily')).scalar_one() == 0
        assert c.execute(text('SELECT list_cost,effective_cost,credit_amount,net_cost FROM '
                              + current.DAILY)).one() == (0, None, None, None)


def test_rounding_negative_zero_and_resource_free_fallback_keep_usd_null_contract(current_engine):
    rows = [raw(resource_daily_cost_key='positive', list_price_usd='1.0000000005'),
            raw(resource_daily_cost_key='negative', list_price_usd='-0.0000000005'),
            raw(resource_daily_cost_key='free', resource_id=None, resource_name=None, list_price_usd='0.0000000005'),
            raw(resource_daily_cost_key='zero', resource_id='zero', resource_name='zero', list_price_usd='0')]
    explicit(current_engine, rows=rows)
    with current_engine.connect() as c:
        result = c.execute(text('SELECT list_cost,effective_cost,credit_amount,net_cost FROM ' + current.DAILY)).all()
        assert sum((Decimal(str(row[0])) for row in result), Decimal()) == Decimal('1.000000001')
        assert all(tuple(row[1:]) == (None, None, None) for row in result)
        assert c.execute(text('SELECT COUNT(*) FROM cost_unmatched_resource_daily')).scalar_one() == 3


@pytest.mark.parametrize('key,value', [('predecessor', 'f' * 64), ('legacy_snapshot', {'approved': True})])
def test_current_authority_does_not_authorize_history_or_correction(current_engine, key, value):
    before = snapshot(current_engine)
    with pytest.raises(ValueError, match='new days'):
        explicit(current_engine, authority_changes={key: value})
    assert snapshot(current_engine) == before


@pytest.mark.parametrize('vendor,account', [APPROVED[0], ('aws', '380838443567')])
def test_new_only_schema_does_not_require_legacy_output_tables(current_engine, vendor, account):
    with current_engine.begin() as c:
        c.exec_driver_sql('DROP TABLE cost_resource_serving_daily')
        c.exec_driver_sql('DROP TABLE cost_resource_serving_publication')
    assert run(current_engine, vendor, account)['completed_usage_dates'] == [DAY.isoformat()]
    assert run(current_engine, vendor, account)['completed_usage_dates'] == []


@pytest.mark.parametrize('explicit_import', [False, True])
def test_orphan_queue_is_not_new_day_authority(current_engine, explicit_import):
    from cost_insight.jobs.daily_attribution import enqueue_days
    with current_engine.begin() as c:
        enqueue_days(c, 'gcp', GCP, [DAY])
    before = snapshot(current_engine)
    with pytest.raises(ValueError, match='existing attribution queue'):
        if explicit_import:
            explicit(current_engine)
        else:
            run_sync_public_billing_daily(current_engine, vendor='gcp', account_id=GCP,
                enabled=True, now=NOW, client_factory=lambda: pytest.fail('orphan queue fetched source'))
    assert snapshot(current_engine) == before


@pytest.mark.parametrize('stage_sql', ['INSERT INTO cost_unmatched_resource_daily',
    'INSERT INTO cost_attribution_daily', 'INSERT INTO cost_resource_serving_current_daily',
    'DELETE FROM cost_job_state WHERE job_name='])
def test_same_binding_recovers_after_source_attribution_current_or_final_failure(current_engine, stage_sql):
    fired = []
    def fail(c, cursor, statement, *args):
        sql = ' '.join(statement.replace('`', '').split())
        if not fired and sql.startswith(stage_sql):
            fired.append(sql)
            raise RuntimeError('synthetic boundary failure')
    event.listen(current_engine, 'before_cursor_execute', fail)
    try:
        with pytest.raises(RuntimeError):
            run(current_engine)
    finally:
        event.remove(current_engine, 'before_cursor_execute', fail)
    assert len(fired) == 1
    with current_engine.connect() as c:
        assert c.execute(text('SELECT COUNT(*) FROM ' + current.PUBLICATION)).scalar_one() == 0
        rows = c.execute(text("SELECT watermark_json FROM cost_job_state WHERE job_name LIKE 'pub_billing:%'")).scalars().all()
        assert all(json.loads(wm)['stage'] != 'complete' for wm in rows)
    assert run(current_engine)['completed_usage_dates'] == [DAY.isoformat()]
    before = snapshot(current_engine)
    assert run(current_engine)['completed_usage_dates'] == []
    assert snapshot(current_engine) == before


def test_historical_old_prefix_is_checked_then_skipped_without_changing_any_old_day(current_engine, monkeypatch):
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'old')
    run(current_engine)
    before = snapshot(current_engine)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    day2 = date(2026, 12, 2)
    result = run_sync_public_billing_daily(current_engine, vendor='gcp', account_id=GCP,
        enabled=True, now=datetime(2026, 12, 5, tzinfo=UTC),
        client=BillingClient('gcp', GCP, {day2: [raw(day=day2)]}))
    assert result['completed_usage_dates'] == [day2.isoformat()]
    after = snapshot(current_engine)
    for table, rows in before.items():
        for row in rows:
            if table == 'cost_job_state' and row['job_name'].startswith('refresh_cost_attribution_from_summary:'):
                continue  # The existing account-wide diagnostic tracks the newly appended day.
            assert row in after[table]
    with current_engine.connect() as c:
        assert c.execute(text('SELECT DISTINCT usage_date FROM ' + current.DAILY)).scalars().all() == [day2.isoformat()]


def test_aws8728_old_history_through16_is_skipped_before_new_due17(current_engine, monkeypatch):
    from test_public_billing_daily_safety import no_client, publish_history

    account = '296171618728'
    tcms = prepare_once(current_engine, 'aws', account)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'old')
    for n in range(1, 17):
        assert publish_history(current_engine, 'aws', account, date(2026, 12, n), tcms)['stage'] == 'complete'
    before = snapshot(current_engine)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    assert run_sync_public_billing_daily(current_engine, vendor='aws', account_id=account,
        tcms_allocation_table=tcms, enabled=True, now=datetime(2026, 12, 19, tzinfo=UTC),
        client_factory=no_client)['completed_usage_dates'] == []
    assert snapshot(current_engine) == before
    due = date(2026, 12, 17)
    client = BillingClient('aws', account, {due: [raw('aws', account, due)]})
    result = run_sync_public_billing_daily(current_engine, vendor='aws', account_id=account,
        tcms_allocation_table=tcms, enabled=True, now=datetime(2026, 12, 20, tzinfo=UTC), client=client)
    assert result['target_usage_date'] == '2026-12-17'
    assert result['completed_usage_dates'] == ['2026-12-17']
    assert client.reads == [due]
    assert {params['usage_date'] for _, _, params in client.calls} == {due}
    after = snapshot(current_engine)
    for table, rows in before.items():
        for row in rows:
            if table == 'cost_job_state' and row['job_name'].startswith('refresh_cost_attribution_from_summary:'):
                continue  # Account-wide diagnostic advances to the newly appended day.
            assert row in after[table]
    with current_engine.connect() as c:
        assert c.execute(text('SELECT DISTINCT usage_date FROM ' + current.DAILY)).scalars().all() == ['2026-12-17']


def test_pending_protocol_mismatch_is_rejected_before_source_access(current_engine, monkeypatch):
    fired = []
    def fail(c, cursor, statement, *args):
        if not fired and statement.startswith('INSERT INTO cost_resource_serving_current_daily'):
            fired.append(True)
            raise RuntimeError('partial current attempt')
    event.listen(current_engine, 'before_cursor_execute', fail)
    try:
        with pytest.raises(RuntimeError):
            run(current_engine)
    finally:
        event.remove(current_engine, 'before_cursor_execute', fail)
    assert fired
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'old')
    before = snapshot(current_engine)
    with pytest.raises(ValueError, match='protocol'):
        run_sync_public_billing_daily(current_engine, vendor='gcp', account_id=GCP,
            enabled=True, now=NOW, client_factory=lambda: pytest.fail('protocol mismatch fetched source'))
    assert snapshot(current_engine) == before


@pytest.mark.parametrize('orphan', ['rows', 'certificate', 'control'])
def test_current_orphans_cannot_be_adopted_as_a_new_public_day(current_engine, orphan):
    w = current.window('gcp', GCP, DAY)
    with current_engine.begin() as c:
        if orphan == 'control':
            current.lock(c, w, create_mode='live')
        else:
            table = current.DAILY if orphan == 'rows' else current.PUBLICATION
            c.execute(text(f'INSERT INTO {table}(vendor,account_id,usage_date) VALUES(:vendor,:account_id,:usage_date)'), w)
    before = snapshot(current_engine)
    with pytest.raises(current.CurrentConflict, match='Orphan'):
        explicit(current_engine)
    assert snapshot(current_engine) == before


def test_partial_current_rows_stay_readable_without_false_completion_and_recover(current_engine):
    rows = [raw(resource_daily_cost_key=f'k{i}', resource_id=f'id{i}', resource_name=f'name{i}',
                list_price_usd='1') for i in range(1001)]
    inserts = []
    def fail(c, cursor, statement, *args):
        if statement.startswith('INSERT INTO cost_resource_serving_current_daily'):
            inserts.append(True)
            if len(inserts) == 2:
                raise RuntimeError('second current batch interrupted')
    event.listen(current_engine, 'before_cursor_execute', fail)
    try:
        with pytest.raises(current.UnknownCommit):
            explicit(current_engine, rows=rows)
    finally:
        event.remove(current_engine, 'before_cursor_execute', fail)
    assert len(inserts) == 2
    with current_engine.connect() as c:
        assert c.execute(text('SELECT COUNT(*) FROM ' + current.DAILY)).scalar_one() == 1000
        assert c.execute(text('SELECT COUNT(*) FROM ' + current.PUBLICATION)).scalar_one() == 0
        assert c.execute(text("SELECT last_status FROM cost_job_state WHERE job_name LIKE 'daily_attribution:%'")).scalar_one() == 'pending'
    assert explicit(current_engine, rows=rows)['stage'] == 'complete'
    with current_engine.connect() as c:
        cert = current.verify_certificate(c, current.window('gcp', GCP, DAY))
        assert cert['output_row_count'] == 1001 and cert['total_list_cost'] == 1001


@pytest.mark.parametrize('stage', ['pending', 'complete'])
def test_committed_source_and_final_ack_loss_replay_only_same_binding(current_engine, monkeypatch, stage):
    import sqlite3

    from sqlalchemy.exc import OperationalError

    armed, fired = [], []
    original = current_engine.dialect.do_commit
    def observe(c, cursor, statement, parameters, *args):
        values = parameters.values() if isinstance(parameters, dict) else parameters
        for value in values:
            if isinstance(value, str) and value.startswith('{'):
                wm = json.loads(value)
                if wm.get('stage') == stage and wm.get('profile') == 'pub_ci_qa_usd_v1':
                    armed.append(True)
    def commit(dbapi):
        original(dbapi)
        if armed and not fired:
            fired.append(True)
            raise sqlite3.OperationalError('synthetic COMMIT response lost after actual commit')
    event.listen(current_engine, 'before_cursor_execute', observe)
    monkeypatch.setattr(current_engine.dialect, 'do_commit', commit)
    try:
        with pytest.raises((OperationalError, current.UnknownCommit)):
            explicit(current_engine)
    finally:
        event.remove(current_engine, 'before_cursor_execute', observe)
        monkeypatch.setattr(current_engine.dialect, 'do_commit', original)
    assert fired
    with current_engine.connect() as c:
        wm = json.loads(c.execute(text("SELECT watermark_json FROM cost_job_state WHERE job_name LIKE 'pub_billing:%'")).scalar_one())
        assert wm['stage'] == stage
        assert c.execute(text('SELECT COUNT(*) FROM cost_bq_export_summary_daily')).scalar_one() == 1
    before = snapshot(current_engine)
    assert explicit(current_engine)['stage'] == 'complete'
    if stage == 'complete':
        assert snapshot(current_engine) == before


def test_explicit_frozen_file_manifest_keeps_sha_identity_and_same_binding_replay(current_engine, tmp_path):
    import hashlib

    source = raw()
    frozen = freeze_billing_day(BillingScope('gcp', GCP, DAY, (DAY,)), [source])
    payload = (canonical_json(source) + '\n').encode()
    file = tmp_path / 'input.jsonl'
    file.write_bytes(payload)
    with current_engine.connect() as c:
        lookup = reference_digest(c, frozen.scope)
    manifest = {'vendor': 'gcp', 'account_id': GCP, 'usage_date': DAY.isoformat(),
        'billing_periods': [DAY.isoformat()], 'input_path': str(file),
        'input_sha256': hashlib.sha256(payload).hexdigest(), 'complete_result': True,
        'owner': 'fixture', 'run_id': 'manifest', 'lookup_digest': lookup,
        'authority': {'input_digest': frozen.input_digest, 'billing_periods': [DAY.isoformat()],
            'revision': 'local-fixture', 'authorization_id': 'new-day-file', 'complete_day': True, 'local_test': True}}
    path = tmp_path / 'manifest.json'
    path.write_text(json.dumps(manifest))
    assert sync_frozen_manifest(current_engine, path, enabled=True,
        expected_identity=('gcp', GCP, DAY.isoformat()))['stage'] == 'complete'
    before = snapshot(current_engine)
    assert sync_frozen_manifest(current_engine, path, enabled=True)['stage'] == 'complete'
    assert snapshot(current_engine) == before
    file.write_bytes(payload + b' ')
    with pytest.raises((ValueError, json.JSONDecodeError)):
        sync_frozen_manifest(current_engine, path, enabled=True)
    assert snapshot(current_engine) == before


def test_new_queue_is_not_consumed_by_old_public_completion_or_historical_ack(current_engine):
    from cost_insight.jobs.daily_attribution import enqueue_days

    completed = explicit(current_engine)
    w = current.window('gcp', GCP, DAY)
    with current_engine.begin() as c:
        enqueue_days(c, 'gcp', GCP, [DAY])
    before = snapshot(current_engine)
    current.acknowledge(current_engine, w, completed['current_receipt'])
    assert snapshot(current_engine) == before
    with pytest.raises(ValueError, match='superseded'):
        explicit(current_engine)
    assert snapshot(current_engine) == before


def test_lookup_drift_after_source_commit_cannot_register_or_take_over_attribution(current_engine):
    armed, fired = [], []
    def observe(c, cursor, statement, parameters, *args):
        values = parameters.values() if isinstance(parameters, dict) else parameters
        if any(isinstance(value, str) and '"stage": "pending"' in value for value in values):
            armed.append(True)
    def drift(c):
        if armed and not fired:
            fired.append(True)
            c.exec_driver_sql("INSERT INTO roster_employees(id,email) VALUES(99,'changed@fixture.invalid')")
    event.listen(current_engine, 'before_cursor_execute', observe)
    event.listen(current_engine, 'commit', drift)
    try:
        with pytest.raises((ValueError, current.UnknownCommit)):
            explicit(current_engine)
    finally:
        event.remove(current_engine, 'before_cursor_execute', observe)
        event.remove(current_engine, 'commit', drift)
    assert fired
    with current_engine.connect() as c:
        control = current.load(c, current.window('gcp', GCP, DAY))
        assert 'A' not in control['inputs']
        assert c.execute(text('SELECT COUNT(*) FROM cost_attribution_daily')).scalar_one() == 0


def test_changed_input_cannot_replace_completed_current_binding(current_engine):
    explicit(current_engine)
    before = snapshot(current_engine)
    with pytest.raises(ValueError, match='overwrite'):
        explicit(current_engine, rows=[raw(list_price_usd='2')])
    assert snapshot(current_engine) == before


def test_new_daily_never_enumerates_unrelated_current_window_controls(current_engine):
    broad_reads = []
    def observe(c, cursor, statement, parameters, *args):
        if 'job_name LIKE' in statement and 'resource_current:%' in str(parameters):
            broad_reads.append(statement)
    event.listen(current_engine, 'before_cursor_execute', observe)
    try:
        run(current_engine)
    finally:
        event.remove(current_engine, 'before_cursor_execute', observe)
    assert broad_reads == []


def test_completed_daily_history_uses_one_metadata_connection_and_no_resource_scan(current_engine):
    run(current_engine)
    connects, statements = [], []
    def connected(c):
        connects.append(c)
    def observed(c, cursor, statement, *args):
        statements.append(statement.lower())
    event.listen(current_engine, 'engine_connect', connected)
    event.listen(current_engine, 'before_cursor_execute', observed)
    try:
        result = run_sync_public_billing_daily(current_engine, vendor='gcp', account_id=GCP,
            enabled=True, now=NOW, client_factory=lambda: pytest.fail('completed day queried source'))
    finally:
        event.remove(current_engine, 'engine_connect', connected)
        event.remove(current_engine, 'before_cursor_execute', observed)
    assert result['completed_usage_dates'] == []
    assert len(connects) == 1
    assert not any('from cost_resource_serving_current_daily' in sql for sql in statements)
