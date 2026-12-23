"""Synthetic SQLite correctness/recovery evidence; not TiDB performance evidence."""
import weakref
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event, text

from cost_insight.jobs import resource_current as current
from cost_insight.jobs import resource_essd as essd
from cost_insight.jobs.materialize_resource_serving import _base_serving_row

ESSD_SCHEMA = (
    '''CREATE TABLE cost_resource_serving_current_essd_disk (
        id INTEGER PRIMARY KEY, vendor TEXT NOT NULL, account_id TEXT NOT NULL, usage_date TEXT NOT NULL,
        resource_group_key TEXT NOT NULL, resource_id TEXT NOT NULL, resource_name TEXT NOT NULL,
        service_name TEXT NOT NULL, currency TEXT NOT NULL, representative_labels_json TEXT NOT NULL,
        allocation_fingerprint TEXT NOT NULL, UNIQUE(vendor,account_id,usage_date,resource_group_key))''',
    '''CREATE TABLE cost_resource_serving_current_essd_member (
        id INTEGER PRIMARY KEY, vendor TEXT NOT NULL, account_id TEXT NOT NULL, usage_date TEXT NOT NULL,
        allocation_fingerprint TEXT NOT NULL, member_index INTEGER NOT NULL, currency TEXT NOT NULL,
        owner_key TEXT NOT NULL, owner TEXT NOT NULL, group_id INTEGER, manager_id INTEGER, project TEXT,
        list_cost NUMERIC NOT NULL, net_cost NUMERIC,
        UNIQUE(vendor,account_id,usage_date,allocation_fingerprint,member_index))''',
)
W = current.window('tencent', '100050658403', '2026-11-18')


def frozen_rows(n=3, *, day=W['usage_date'], currency='CNY'):
    rows = []
    for disk in range(n):
        for index, (owner, group_id, amount) in enumerate((('', None, '1.000000001'), ('a', 10, '-0.000000001'), ('b', 11, '0'))):
            source = {**W, 'usage_date': day, 'currency': currency, 'owner': owner,
                'group_id': group_id, 'manager_id': None, 'project': 'ci', 'target_branch': None}
            row = _base_serving_row(source, detail={
                'resource_id': f'disk-{disk}', 'resource_name': f'友好盘名 {disk}', 'service_name': 'CBS',
                'vendor_tags_json': '{"__tencent_product_code":"sp_cbs_essd","note":"合成"}'},
                identity_kind='resource_detail', basis_key='native', materialization_version='old-frozen',
                calculated_at=datetime(2026, 11, 19, tzinfo=UTC))
            row.update(list_cost=Decimal(amount), detail_list_cost=Decimal(amount),
                fallback_list_cost=Decimal(0), effective_cost=Decimal(amount),
                credit_amount=None, net_cost=Decimal(amount))
            rows.append(row)
    return rows


def create_tables(c):
    sample = essd.project(frozen_rows(1)[0])
    numeric = set(essd.AMOUNTS) | {'usage_seconds', 'group_id', 'manager_id'}
    columns = ','.join(f'{key} {"NUMERIC" if key in numeric else "TEXT"}' for key in sample)
    c.exec_driver_sql(f'CREATE TABLE {current.DAILY}(id INTEGER PRIMARY KEY,{columns}, UNIQUE(vendor,account_id,usage_date,row_identity))')
    for statement in ESSD_SCHEMA:
        c.exec_driver_sql(statement)
    c.exec_driver_sql('''CREATE TABLE cost_resource_serving_current_publication(
        vendor TEXT, account_id TEXT, usage_date TEXT, refresh_epoch INTEGER, source_revision INTEGER,
        output_row_count INTEGER, output_digest TEXT, currency TEXT, source_row_count INTEGER,
        total_list_cost NUMERIC, PRIMARY KEY(vendor,account_id,usage_date))''')
    c.exec_driver_sql('''CREATE TABLE cost_job_state(job_name TEXT PRIMARY KEY, watermark_json TEXT,
        last_status TEXT, last_started_at TEXT,last_succeeded_at TEXT,last_error TEXT,updated_at TEXT)''')


@pytest.fixture
def engine(tmp_path):
    db = create_engine('sqlite:///' + str(tmp_path/'essd.db'))
    with db.begin() as c:
        create_tables(c)
    yield db
    db.dispose()


def ready(engine, w=W):
    for kind in ('S', 'D', 'A'):
        attempt = current.begin_input(engine, [w], kind, scope={'whole': w}, owner='test')
        current.finish_input(engine, attempt, eof=True, proof={'currency': 'CNY'})
    with engine.connect() as c:
        return current.load(c, w)['source_revision']


def publish(engine, rows, revision):
    totals = {name: sum((row.get(name) or Decimal() for row in rows), Decimal()) for name in essd.AMOUNTS}
    return current.materialize(engine, w=W, source_rows=[{'currency': 'CNY', **totals}], serving_rows=iter(rows),
        captured_revision=revision, currency='CNY', batch_size=2)


def test_roundtrip_exact_vector_reuse_and_literal_q9_nulls():
    rows = frozen_rows()
    bundle = essd.compact_rows(iter(rows), W)
    assert (len(bundle.ordinary), len(bundle.disks), len(bundle.members), bundle.logical_count) == (0, 3, 3, 9)
    current.verify_rows(list(essd.iter_restored_rows(bundle)), [essd.project(row) for row in rows])
    assert bundle.totals['list_cost'] == 3
    assert all(not (set(essd.AMOUNTS) - {'list_cost', 'net_cost'}) & member.keys() for member in bundle.members)
    assert any(row['list_cost'] == Decimal('-0.000000001') for row in bundle.members)
    assert all(disk['resource_name'] != disk['resource_id'] for disk in bundle.disks)
    # Streaming JSON is byte-identical to the established canonical encoding.
    assert essd.payload_digest({'x': Decimal('0.000000001')}) == current.digest({'x': Decimal('0.000000001')})


@pytest.mark.parametrize('field,value', [
    ('effective_cost', None), ('effective_cost', Decimal('1.000000002')),
    ('net_cost', None), ('credit_amount', Decimal(0)), ('credit_amount', Decimal('-0.000000001')),
    ('detail_list_cost', None), ('detail_list_cost', Decimal('1.000000002')),
    ('fallback_list_cost', None), ('fallback_list_cost', Decimal('0.000000001')),
])
def test_one_amount_exception_keeps_whole_group_and_all_values(field, value):
    rows = frozen_rows(2)
    rows[0][field] = value
    bundle = essd.compact_rows(rows, W)
    assert (len(bundle.ordinary), len(bundle.disks), len(bundle.members)) == (3, 1, 3)
    current.verify_rows(list(essd.iter_restored_rows(bundle)), [essd.project(row) for row in rows])
    assert bundle.ordinary[0][field] == value


def test_q9_equality_and_both_null_net_are_losslessly_compressed():
    rows = frozen_rows(1)
    rows[0].update(effective_cost=None, net_cost=None)
    rows[1]['effective_cost'] = Decimal('-0.0000000011')
    bundle = essd.compact_rows(rows, W)
    assert len(bundle.disks) == 1 and len(bundle.members) == 3 and not bundle.ordinary
    restored = list(essd.iter_restored_rows(bundle))
    current.verify_rows(restored, [essd.project(row) for row in rows])
    assert any(row['effective_cost'] is None and row['net_cost'] is None for row in restored)


def test_discounted_net_is_not_replaced_by_list_cost():
    rows = frozen_rows(1)
    rows[0].update(effective_cost=Decimal('0.800000001'), net_cost=Decimal('0.800000001'))
    bundle = essd.compact_rows(rows, W)
    assert len(bundle.disks) == 1 and not bundle.ordinary
    assert any(row['net_cost'] == Decimal('0.800000001') and row['net_cost'] != row['list_cost']
               for row in bundle.members)
    current.verify_rows(list(essd.iter_restored_rows(bundle)), [essd.project(row) for row in rows])


def test_display_name_does_not_change_original_resource_identity():
    rows = frozen_rows(2)
    renamed = [{**row, 'resource_name': '另一个名称'} for row in rows]
    original = essd.compact_rows(rows, W)
    bundle = essd.compact_rows(renamed, W)
    assert len(bundle.disks) == 2 and len(bundle.members) == 3
    for before, after in zip(original.disks, bundle.disks, strict=True):
        assert after['resource_id'] == before['resource_id']
        assert after['resource_group_key'] == before['resource_group_key']
        assert after['allocation_fingerprint'] == before['allocation_fingerprint']
    restored = list(essd.iter_restored_rows(bundle))
    current.verify_rows(restored, [essd.project(row) for row in renamed])
    assert {row['resource_key'] for row in restored} == {row['resource_key'] for row in rows}
    assert {row['row_identity'] for row in restored} == {current.identity(row) for row in rows}


@pytest.mark.parametrize('change', ['branch', 'duration', 'mixed_labels', 'mixed_service', 'variant', 'no_product', 'other_vendor', 'other_account'])
def test_ineligible_entire_group_stays_ordinary(change):
    rows = frozen_rows(1)
    if change == 'branch': rows[0]['target_branch'] = ''
    if change == 'duration': rows[0]['usage_seconds'] = 0
    if change == 'mixed_labels': rows[0]['representative_labels_json'] = '{"__tencent_product_code":"sp_cbs_essd","different":1}'
    if change == 'mixed_service': rows[0]['service_name'] = 'other'
    if change == 'variant': rows[0]['metadata_variant_count'] = 2
    if change == 'no_product': rows[0]['representative_labels_json'] = '{}'
    w = W
    if change in ('other_vendor', 'other_account'):
        w = {**W, 'vendor': 'aws'} if change == 'other_vendor' else {**W, 'account_id': 'other'}
        rows = [{**row, 'vendor': w['vendor'], 'account_id': w['account_id']} for row in rows]
    bundle = essd.compact_rows(rows, w)
    assert len(bundle.ordinary) == 3 and not bundle.disks and not bundle.members


@pytest.mark.parametrize('key', ['resource_group_key', 'resource_key', 'owner_key'])
def test_corrupt_original_identities_refused(key):
    rows = frozen_rows(1)
    for row in rows:
        row[key] = 'x' * 64
    with pytest.raises(current.CurrentConflict):
        essd.compact_rows(rows, W)


def test_duplicate_noncontiguous_and_collision_are_refused(monkeypatch):
    rows = frozen_rows(2)
    with pytest.raises(current.CurrentConflict, match='Duplicate'):
        essd.compact_rows(rows[:1] * 2, W)
    # Ordinary first, compact later must not bypass the whole-group boundary.
    ordinary = {**rows[0], 'metadata_variant_count': 2}
    with pytest.raises(current.CurrentConflict, match='contiguous'):
        essd.compact_rows([ordinary, rows[3], rows[1]], W)
    original = current.digest
    monkeypatch.setattr(current, 'digest', lambda value: 'f' * 64 if isinstance(value, list) and value and isinstance(value[0], dict) and 'owner_key' in value[0] else original(value))
    rows[3]['net_cost'] += 1
    rows[3]['effective_cost'] += 1
    with pytest.raises(current.CurrentConflict, match='Conflicting'):
        essd.compact_rows(rows, W)


@pytest.mark.parametrize('target_account', [False, True])
def test_generic_tencent_interleaved_groups_are_restricted_only_for_target_source(engine, target_account):
    from cost_insight.jobs.materialize_resource_serving import build_resource_serving_rows
    w = {**W, 'account_id': W['account_id'] if target_account else 'synthetic-other-tencent'}
    sources = [{**w, 'currency': 'CNY', 'owner': owner, 'group_id': 10, 'manager_id': None,
        'project': 'ci', 'target_branch': None, 'source_summary_row_hash': 'shared',
        'source_fact_hash': owner, 'service_name': 'CBS', 'usage_seconds': None,
        'list_cost': Decimal(2), 'effective_cost': None, 'credit_amount': None, 'net_cost': Decimal(2)}
        for owner in ('a', 'b')]
    details = [{'source_summary_row_hash': 'shared', 'resource_id': name, 'resource_name': name,
        'currency': 'CNY', 'list_cost': Decimal(1), 'service_name': 'CBS',
        'vendor_tags_json': '{"__tencent_product_code":"sp_cbs_essd"}'} for name in ('disk-A', 'disk-B')]
    rows = build_resource_serving_rows(source_rows=sources, detail_rows=details, basis_key='native',
        materialization_version='generic', calculated_at=datetime(2026, 11, 19, tzinfo=UTC))
    assert [(row['owner'], row['resource_id']) for row in rows] == [
        ('a', 'disk-A'), ('a', 'disk-B'), ('b', 'disk-A'), ('b', 'disk-B')]
    if target_account:
        with pytest.raises(current.CurrentConflict, match='contiguous'):
            essd.compact_rows(rows, w)
        return
    bundle = essd.compact_rows(rows, w)
    assert len(bundle.ordinary) == bundle.logical_count == 4
    assert not bundle.disks and not bundle.members
    current.verify_rows(bundle.ordinary, [essd.project(row) for row in rows])
    revision = ready(engine, w)
    statements = []
    event.listen(engine, 'before_cursor_execute',
        lambda _c, _cur, sql, params, _ctx, _many: statements.append(sql + repr(params)))
    proof = current.materialize(engine, w=w, source_rows=sources, serving_rows=iter(rows),
        captured_revision=revision, currency='CNY', batch_size=2)
    assert proof['output_row_count'] == 4 and proof['total_list_cost'] == Decimal(4)
    assert proof['output_digest'] == current.digest(current.business_rows(bundle.ordinary))
    with engine.connect() as c:
        assert current.verify_certificate(c, w)['output_digest'] == proof['output_digest']
        assert current.load(c, w)['writer'].get('output_format') is None
        actual = c.execute(text(f'SELECT * FROM {current.DAILY}')).mappings().all()
        current.verify_rows(actual, bundle.ordinary)
    assert not any('essd_' in sql for sql in statements)


def test_materialize_certificate_refresh_and_legacy_digest(engine):
    revision = ready(engine)
    rows = frozen_rows()
    cert = publish(engine, rows, revision)
    with engine.connect() as c:
        assert c.execute(text(f'SELECT COUNT(*) FROM {current.DAILY}')).scalar_one() == 0
        assert c.execute(text(f'SELECT COUNT(*) FROM {essd.DISKS}')).scalar_one() == 3
        assert c.execute(text(f'SELECT COUNT(*) FROM {essd.MEMBERS}')).scalar_one() == 3
        assert current.verify_certificate(c, W)['output_digest'] == cert['output_digest']
        current.verify_rows(list(essd.iter_restored_rows(essd.read_bundle(c, W))), [essd.project(row) for row in rows])
    ordinary = [{**row, 'metadata_variant_count': 2} for row in frozen_rows(1)]
    legacy = publish(engine, ordinary, revision)
    assert legacy['output_digest'] == current.digest(current.business_rows([essd.project(row) for row in ordinary]))
    with engine.connect() as c:
        current.verify_certificate(c, W)
        assert c.execute(text(f'SELECT COUNT(*) FROM {essd.DISKS}')).scalar_one() == 0
        assert c.execute(text(f'SELECT COUNT(*) FROM {essd.MEMBERS}')).scalar_one() == 0
    publish(engine, [], revision)
    with engine.connect() as c:
        assert current.verify_certificate(c, W)['output_row_count'] == 0


def test_writer_preserves_null_net_and_zero_credit_ordinary_exception(engine):
    rows = frozen_rows(2)
    rows[0].update(effective_cost=None, net_cost=None)
    rows[3]['credit_amount'] = Decimal(0)
    cert = publish(engine, rows, ready(engine))
    with engine.connect() as c:
        bundle = essd.read_bundle(c, W)
        assert (len(bundle.ordinary), len(bundle.disks), len(bundle.members)) == (3, 1, 3)
        assert any(member['net_cost'] is None for member in bundle.members)
        assert any(row['credit_amount'] == 0 for row in bundle.ordinary)
        assert current.verify_certificate(c, W)['output_digest'] == cert['output_digest']
        current.verify_rows(list(essd.iter_restored_rows(bundle)), [essd.project(row) for row in rows])


@pytest.mark.parametrize('mutation', [
    "UPDATE cost_resource_serving_current_essd_disk SET resource_name='changed' WHERE id=1",
    "UPDATE cost_resource_serving_current_essd_disk SET allocation_fingerprint='missing' WHERE id=1",
    "DELETE FROM cost_resource_serving_current_essd_disk WHERE id=1",
    "UPDATE cost_resource_serving_current_essd_member SET net_cost=9 WHERE id=1",
    "UPDATE cost_resource_serving_current_essd_member SET group_id=123 WHERE id=1",
    "UPDATE cost_resource_serving_current_essd_member SET currency='USD' WHERE id=1",
    "DELETE FROM cost_resource_serving_current_essd_member WHERE id=1",
    "DELETE FROM cost_resource_serving_current_essd_member",
    "DELETE FROM cost_resource_serving_current_essd_disk",
    "INSERT INTO cost_resource_serving_current_essd_member SELECT 99,vendor,account_id,usage_date,allocation_fingerprint,99,currency,owner_key,owner,group_id,manager_id,project,list_cost,net_cost FROM cost_resource_serving_current_essd_member WHERE id=1",
])
def test_certificate_covers_both_physical_sets_and_references(engine, mutation):
    publish(engine, frozen_rows(), ready(engine))
    with engine.begin() as c:
        c.exec_driver_sql(mutation)
    with engine.connect() as c, pytest.raises(current.CurrentConflict):
        current.verify_certificate(c, W)


@pytest.mark.parametrize('field', ['effective_cost', 'credit_amount', 'detail_list_cost', 'fallback_list_cost'])
@pytest.mark.parametrize('compact_output', [False, True])
def test_wide_member_schema_is_rejected_before_replacement(engine, field, compact_output):
    revision = ready(engine)
    rows = frozen_rows(1)
    if not compact_output:
        rows = [{**row, 'metadata_variant_count': 2} for row in rows]
    cert = publish(engine, rows, revision)
    with engine.begin() as c:
        c.exec_driver_sql(f'ALTER TABLE {essd.MEMBERS} ADD COLUMN {field} NUMERIC')
    statements = []
    event.listen(engine, 'before_cursor_execute',
        lambda _c, _cur, sql, _p, _ctx, _many: statements.append(sql))
    with engine.connect() as c, pytest.raises(current.CurrentConflict, match='schema'):
        current.verify_certificate(c, W)
    with pytest.raises(current.CurrentConflict, match='schema'):
        publish(engine, rows, revision)
    # SQLite's existing W lock is a transactional no-op UPDATE; no replacement
    # or control checkpoint may execute before rejecting the schema.
    writes = [sql for sql in statements if sql.lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE '))]
    assert all(sql.startswith('UPDATE cost_job_state SET job_name=job_name WHERE ') for sql in writes)
    with engine.connect() as c:
        assert c.execute(text(f'SELECT COUNT(*) FROM {essd.DISKS}')).scalar_one() == int(compact_output)
        assert c.execute(text(f'SELECT COUNT(*) FROM {essd.MEMBERS}')).scalar_one() == (3 if compact_output else 0)
        assert c.execute(text(f'SELECT output_digest FROM {current.PUBLICATION}')).scalar_one() == cert['output_digest']
        assert current.load(c, W)['writer']['phase'] == 'succeeded'


@pytest.mark.parametrize('kind', ['S', 'D', 'A'])
def test_real_source_connection_wrapper_supports_narrow_035(engine, kind):
    from cost_insight.jobs.resource_current_sources import SourceConnection, SourceEngine
    rows = frozen_rows(2)
    revision = ready(engine)
    wrapped = SourceEngine(engine, kind)
    cert = publish(wrapped, rows, revision)
    with engine.connect() as raw:
        connection = SourceConnection(raw, wrapped)
        assert essd.tables_available(connection, W)
        assert current.verify_certificate(connection, W)['output_digest'] == cert['output_digest']
        bundle = essd.read_bundle(connection, W)
        assert (len(bundle.disks), len(bundle.members)) == (2, 3)
        current.verify_rows(list(essd.iter_restored_rows(bundle)), [essd.project(row) for row in rows])


def test_failed_vector_insertion_is_not_visible_and_fenced_recovery_cleans_it(engine, monkeypatch):
    revision = ready(engine)
    publish(engine, frozen_rows(2), revision)
    original = current.writer_batch
    checked = []
    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        phase, payload = args[3], args[5]
        with engine.connect() as c:
            # No visible disk ever references a vector with fewer than 3 members.
            bad = c.execute(text(f'''SELECT d.id FROM {essd.DISKS} d LEFT JOIN {essd.MEMBERS} m
                ON m.vendor=d.vendor AND m.account_id=d.account_id AND m.usage_date=d.usage_date
                AND m.allocation_fingerprint=d.allocation_fingerprint GROUP BY d.id HAVING COUNT(m.id)<>3''')).all()
            assert not bad
        checked.append(phase)
        if payload[:2] == ['insert', essd.MEMBERS]:
            raise RuntimeError('synthetic process interruption after committed vector batch')
    monkeypatch.setattr(current, 'writer_batch', interrupt)
    with pytest.raises(RuntimeError, match='interruption'):
        publish(engine, frozen_rows(3), revision)
    with engine.connect() as c:
        state = current.load(c, W)
        assert state['writer']['phase'] == 'unknown'
        assert c.execute(text(f'SELECT COUNT(*) FROM {essd.DISKS}')).scalar_one() == 0
        assert c.execute(text(f'SELECT COUNT(*) FROM {current.PUBLICATION}')).scalar_one() == 0
    monkeypatch.setattr(current, 'writer_batch', original)
    current.recover_writer(engine, W, state['writer']['run'], state['writer']['epoch'])
    publish(engine, frozen_rows(1), revision)
    with engine.connect() as c:
        assert current.verify_certificate(c, W)['output_row_count'] == 3
    assert 'deleting' in checked and 'inserting' in checked


def test_real_builder_and_writer_never_retain_the_expanded_day(engine):
    from cost_insight.jobs.materialize_resource_serving import build_tencent_resource_serving_rows
    from test_materialize_resource_serving import _tencent_shared_window
    sources, summaries = _tencent_shared_window()
    sources = [{**row,'usage_date':W['usage_date'],'target_branch':None} for row in sources]
    summaries = [{**row,'vendor_tags_json':'{"__tencent_product_code":"sp_cbs_essd"}'} for row in summaries]
    live = weakref.WeakValueDictionary()
    peak = produced = 0
    class TrackedRow(dict):
        pass
    def rows():
        nonlocal peak, produced
        for row in build_tencent_resource_serving_rows(source_rows=sources,summary_rows=summaries,
                basis_key='native',materialization_version='unused',calculated_at=datetime(2026,11,19,tzinfo=UTC)):
            tracked=TrackedRow(row)
            produced+=1
            live[produced]=tracked
            peak=max(peak,len(live))
            yield tracked
    proof=current.materialize(engine,w=W,source_rows=sources,serving_rows=rows(),
        captured_revision=ready(engine),currency='CNY',batch_size=5)
    assert proof['output_row_count']==produced==480
    assert peak<=26
    with engine.connect() as c:
        assert current.verify_certificate(c,W)['output_row_count']==480
        assert c.execute(text(f'SELECT COUNT(*) FROM {essd.DISKS}')).scalar_one()==40
        assert c.execute(text(f'SELECT COUNT(*) FROM {essd.MEMBERS}')).scalar_one()==12


def test_non_tencent_never_reads_essd_tables_or_parses_labels_and_keeps_cleanup_index(engine):
    w = {**W, 'vendor': 'aws', 'account_id': 'synthetic'}
    rows = [{**row, 'vendor': w['vendor'], 'account_id': w['account_id'],
             'representative_labels_json': None} for row in frozen_rows(1)]
    # A non-JSON string was legal to the existing projector; do not parse it
    # while deciding whether non-Tencent rows need compaction.
    projected = essd.compact_rows([{**rows[0], 'representative_labels_json':'not-json'}],w)
    assert projected.ordinary[0]['representative_labels_json'] == 'not-json'
    revision = ready(engine,w)
    statements = []
    event.listen(engine,'before_cursor_execute',lambda _c,_cur,sql,_p,_ctx,_many:statements.append(sql))
    totals = {name:sum((row.get(name) or Decimal() for row in rows),Decimal()) for name in essd.AMOUNTS}
    for _ in range(2):
        current.materialize(engine,w=w,source_rows=[{'currency':'CNY',**totals}],serving_rows=rows,
            captured_revision=revision,currency='CNY',batch_size=2)
    with engine.connect() as c:
        current.verify_certificate(c,w)
    assert not any('essd_' in sql for sql in statements)
    assert any('ORDER BY row_identity LIMIT' in sql for sql in statements)


@pytest.mark.parametrize('mutation', ['identity','labels','foreign','schema','format','essd_v1'])
def test_bad_input_schema_and_unknown_format_fail_closed(engine, mutation):
    rows = frozen_rows(1)
    if mutation == 'identity':
        rows[0]['row_identity'] = 'incorrect'
        with pytest.raises(current.CurrentConflict,match='Original current row identity'):
            essd.compact_rows(rows,W)
    elif mutation == 'labels':
        rows[0]['representative_labels_json'] = 'invalid'
        assert len(essd.compact_rows(rows,W).ordinary) == 3
    elif mutation == 'foreign':
        rows[0]['usage_date'] = '2026-11-19'
        with pytest.raises(current.CurrentConflict,match='foreign W'):
            essd.compact_rows(rows,W)
    elif mutation == 'schema':
        with engine.begin() as c:
            c.exec_driver_sql(f'DROP TABLE {essd.MEMBERS}')
            with pytest.raises(current.CurrentConflict,match='schema'):
                essd.tables_available(c,W)
    else:
        publish(engine,rows,ready(engine))
        with engine.begin() as c:
            state=current.lock(c,W)
            state['writer']['output_format']='essd_v1' if mutation == 'essd_v1' else 'unknown'
            current.save(c,state)
        with engine.connect() as c,pytest.raises(current.CurrentConflict):
            current.verify_certificate(c,W)
