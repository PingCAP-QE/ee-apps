"""Negative/concurrency acceptance at the real calculation and recovery seams."""
import copy
import json
import os
from dataclasses import replace
from datetime import date

import pytest
from sqlalchemy import event, text

from cost_insight.jobs import aws8728_pending as handoff
from cost_insight.jobs import refresh_attribution_daily as attribution
from cost_insight.jobs import resource_current as current
from cost_insight.jobs import state_store
from cost_insight.jobs import sync_pub_ci_qa_billing as product
from cost_insight.sources.pub_ci_qa_billing_export import canonical_json
from test_aws8728_tidb import ACCOUNT, DAY, SOURCE, frozen, prepare_handoff, projection, seed

pytest_plugins = ['test_aws8728_tidb']
pytestmark = pytest.mark.skipif(os.environ.get('COST_TEST_AWS8728_TIDB') != '1', reason='private TiDB opt-in')


def all_rows(engine):
    with engine.connect() as c:
        tables = c.exec_driver_sql('SHOW TABLES').scalars().all()
        return {t: projection(c.execute(text(f'SELECT * FROM `{t}`')).mappings()) for t in tables}


def wm_update(c, name, change):
    row = state_store.get_job_state(c, name)
    wm = copy.deepcopy(row.watermark)
    change(wm)
    c.execute(text('UPDATE cost_job_state SET watermark_json=:wm WHERE job_name=:name'),
              {'wm': canonical_json(wm), 'name': name})


def test_rule_edges_match_original_priority_and_author_fallback(tidb8728):
    engine = tidb8728
    seed(engine)
    p = {'vendor': 'aws', 'account_id': ACCOUNT, 'start_date': DAY, 'end_date': DAY}
    variants = ["icost_owner_email=NULL", "icost_owner_email='u@fixture.invalid',valid_to='2026-12-06'",
        "valid_to=NULL,valid_from='2026-12-08'", "valid_from='2026-12-07',valid_to='2026-12-07'",
        'account_id=NULL', "account_id='different'", "vendor_tags_json='{\"shared_pool\":null,\"shared-pool\":\"pool-a\"}'",
        "vendor_tags_json='{\"shared_pool\":\"pool-a\",\"tenant\":\"tenant-a\"}'",
        "vendor_tags_json='{\"cluster\":null,\"usedby\":\"synthetic\"}'", "vendor_tags_json='{}'"]
    for variant in variants:
        with engine.begin() as c:
            c.exec_driver_sql('UPDATE resource_allocation SET ' + variant)
        with engine.begin() as c:
            attribution._consistent_reads(c)
            expected = c.execute(attribution._build_tcms_select('resource_allocation'), p).mappings().all()
            candidate = attribution.calculate_aws8728_day(c, source=SOURCE, usage_date=DAY,
                tcms_allocation_table='resource_allocation')
            assert projection(candidate.rows) == projection(expected), variant


def test_all_read_batches_share_one_rr_snapshot(tidb8728):
    engine = tidb8728
    seed(engine, 1001)
    changed = False
    def change_after_first_batch(conn, cursor, sql, *unused):
        nonlocal changed
        if not changed and 'WHERE allocation_raw.id IN' in sql:
            changed = True
            with engine.begin() as other:
                other.exec_driver_sql("UPDATE resource_allocation SET icost_service='concurrent-service'")
    event.listen(engine, 'after_cursor_execute', change_after_first_batch)
    try:
        with engine.begin() as c:
            attribution._consistent_reads(c)
            candidate = attribution.calculate_aws8728_day(c, source=SOURCE, usage_date=DAY,
                tcms_allocation_table='resource_allocation')
    finally:
        event.remove(engine, 'after_cursor_execute', change_after_first_batch)
    assert changed and len(candidate.rows) == 1001
    assert {r['service'] for r in candidate.rows} == {'old-service', 'pool-service'}


@pytest.mark.parametrize('field,value', [('source_schema_version', 'unknown'), ('currency', 'EUR'),
    ('effective_cost', '1'), ('net_cost', '0'), ('credit_amount', '-1'),
    ('vendor_tags_json', '{"shared_pool":["pool-a"]}'), ('vendor_tags_json', '[]')])
def test_calculation_rejects_unsupported_summary_inputs(tidb8728, field, value):
    engine = tidb8728
    seed(engine)
    with engine.begin() as c:
        c.execute(text(f'UPDATE {product.SUMMARY} SET {field}=:value WHERE id=(SELECT id FROM '
                       f'(SELECT MIN(id) AS id FROM {product.SUMMARY}) first_row)'), {'value': value})
    before = all_rows(engine)
    with engine.begin() as c, pytest.raises(ValueError):
        attribution._consistent_reads(c)
        attribution.calculate_aws8728_day(c, source=SOURCE, usage_date=DAY,
            tcms_allocation_table='resource_allocation')
    assert all_rows(engine) == before


@pytest.mark.parametrize('damage', ['state-missing', 'queue-missing', 'state-status', 'state-error',
    'stage', 'protocol', 'owner', 'queue-profile', 'queue-generation', 'summary-name',
    'detail-name', 'summary-time', 'lookup', 'registry', 'old-serving', 'unknown-serving',
    'native-pointer', 'other-pointer', 'current-control', 'current-output', 'current-publication'])
def test_handoff_rejects_drift_and_all_candidate_protocols(tidb8728, damage):
    engine = tidb8728
    f, old, args, new = prepare_handoff(engine)
    with engine.begin() as c:
        name, queue = product._state_name(f), product._queue_name(f)
        if damage.endswith('-missing'):
            c.execute(text('DELETE FROM cost_job_state WHERE job_name=:n'),
                      {'n': name if damage == 'state-missing' else queue})
        elif damage in {'state-status', 'state-error'}:
            col, value = ('last_status', 'succeeded') if damage == 'state-status' else ('last_error', 'changed')
            c.execute(text(f'UPDATE cost_job_state SET {col}=:v WHERE job_name=:n'), {'v': value, 'n': name})
        elif damage in {'stage', 'protocol', 'owner', 'queue-profile', 'queue-generation'}:
            key, value = {'stage': ('stage', 'complete'), 'protocol': ('serving_protocol', 'current_v1'),
                'owner': ('owner', 'not-original'), 'queue-profile': ('profile', 'unknown'),
                'queue-generation': ('generation', '1' * 32)}[damage]
            wm_update(c, queue if damage.startswith('queue-') else name, lambda wm: wm.update({key: value}))
        elif damage in {'summary-name', 'detail-name', 'summary-time'}:
            table = product.DETAIL if damage == 'detail-name' else product.SUMMARY
            c.exec_driver_sql(f'UPDATE {table} SET ' + ("updated_at='2026-12-18 01:02:03'" if damage == 'summary-time'
                                                       else "resource_name='unexpected'"))
        elif damage == 'lookup':
            c.exec_driver_sql("UPDATE resource_allocation SET icost_project='drift'")
        elif damage == 'registry':
            c.exec_driver_sql('UPDATE cost_sources SET is_active=0')
        elif damage.endswith('-serving'):
            c.execute(text(f'INSERT INTO {product.SERVING}(basis_key,vendor,account_id,usage_date,'
                'materialization_version,owner_key,resource_group_key,resource_key,resource_name,'
                'resource_identity_kind,list_cost,net_cost) '
                "VALUES('native','aws',:a,:d,:v,'x','x','x','x','resource_id',0,0)"),
                {'a': ACCOUNT, 'd': DAY, 'v': old['materialization_version'] if damage == 'old-serving' else 'unknown'})
        elif damage.endswith('-pointer'):
            c.execute(text(f'INSERT INTO {product.PUBLICATION}(basis_key,vendor,account_id,usage_date,'
                "active_materialization_version) VALUES(:b,'aws',:a,:d,:v)"),
                {'b': 'native' if damage == 'native-pointer' else 'unknown', 'a': ACCOUNT,
                 'd': DAY, 'v': new['materialization_version']})
        elif damage == 'current-control':
            w = product._window(f)
            c.execute(text('INSERT INTO cost_job_state(job_name,watermark_json,last_status) VALUES(:n,:wm,\'never\')'),
                      {'n': current.job_name(w), 'wm': current.canonical(current.initial(w, 'live'))})
        elif damage == 'current-output':
            c.execute(text(f'INSERT INTO {current.DAILY}(vendor,account_id,usage_date,row_identity,owner_key,'
                "resource_group_key,resource_key,resource_name,list_cost,currency) VALUES('aws',:a,:d,'x','x','x','x','x',0,'USD')"),
                {'a': ACCOUNT, 'd': DAY})
        elif damage == 'current-publication':
            c.execute(text(f'INSERT INTO {current.PUBLICATION}(vendor,account_id,usage_date,refresh_epoch,'
                'source_revision,output_row_count,output_digest,currency,source_row_count,total_list_cost) '
                "VALUES('aws',:a,:d,1,1,1,'x','USD',1,0)"), {'a': ACCOUNT, 'd': DAY})
        if damage in {'summary-name', 'detail-name'}:
            # Inspection itself now rejects wrong written input, before approval.
            with pytest.raises(ValueError, match='projection changed'):
                handoff.inspect_aws8728_pending(c, f)
        elif damage in {'old-serving', 'unknown-serving', 'native-pointer', 'other-pointer'}:
            # Even an explicitly approved hash cannot bless a serving candidate.
            args['approved_snapshot'] = handoff.inspect_aws8728_pending(c, f)
            args['permit']['old_snapshot_digest'] = handoff.digest(args['approved_snapshot'])
    before = all_rows(engine)
    with pytest.raises(ValueError):
        handoff.handoff_aws8728_pending(engine, f, **args)
    assert all_rows(engine) == before


@pytest.mark.parametrize('phase', ['queue', 'audit', 'state'])
def test_handoff_cas_and_audit_rollback_are_atomic(tidb8728, phase):
    engine = tidb8728
    f, _, args, _ = prepare_handoff(engine)
    before = all_rows(engine)
    def fail(conn, cursor, sql, params, *unused):
        if phase == 'audit' and sql.startswith('INSERT INTO cost_job_state') and isinstance(params, dict) and params.get('name') == handoff.AUDIT_NAME:
            raise RuntimeError('synthetic audit failure')
        if phase in {'queue', 'state'} and sql.startswith('UPDATE cost_job_state SET watermark_json='):
            key = product._queue_name(f) if phase == 'queue' else product._state_name(f)
            if isinstance(params, dict) and params.get('old_job_name') == key:
                raise RuntimeError('synthetic CAS failure')
    event.listen(engine, 'before_cursor_execute', fail)
    try:
        with pytest.raises(RuntimeError):
            handoff.handoff_aws8728_pending(engine, f, **args)
    finally:
        event.remove(engine, 'before_cursor_execute', fail)
    assert all_rows(engine) == before
    assert handoff.resume_aws8728_pending(engine, f, **args)['stage'] == 'complete'


@pytest.mark.parametrize('complete,damage', [(done, damage) for done in (False, True)
    for damage in ('summary', 'detail', 'audit', 'generation', 'link', 'all-links')])
def test_handoff_guard_and_replay_never_bypass_original_audit(tidb8728, complete, damage):
    engine = tidb8728
    f, _, args, new = prepare_handoff(engine)
    handoff.handoff_aws8728_pending(engine, f, **args)
    if complete:
        handoff.resume_aws8728_pending(engine, f, **args)
    with engine.begin() as c:
        if damage in ('summary', 'detail'):
            table = product.SUMMARY if damage == 'summary' else product.DETAIL
            c.exec_driver_sql(f"UPDATE {table} SET resource_name='post-handoff-drift'")
        elif damage == 'audit':
            c.execute(text('DELETE FROM cost_job_state WHERE job_name=:n'), {'n': handoff.AUDIT_NAME})
        elif damage == 'generation':
            wm_update(c, product._state_name(f), lambda wm: wm.update(queue_stamp='2' * 32))
            if not complete:
                wm_update(c, product._queue_name(f), lambda wm: wm.update(generation='2' * 32))
        else:
            def remove_link(wm):
                wm.pop('handoff_record_digest')
                if damage == 'all-links':
                    wm.pop('handoff_id')
            wm_update(c, product._state_name(f), remove_link)
    before = all_rows(engine)
    with pytest.raises(ValueError):
        handoff.resume_aws8728_pending(engine, f, **args)
    with pytest.raises(ValueError):
        product.sync_billing_day(engine, f, owner=new['owner'], run_id=new['run_id'],
            lookup_digest=new['lookup_digest'], authority=args['authority'], enabled=True,
            tcms_allocation_table='resource_allocation')
    assert all_rows(engine) == before


def test_exact_handoff_scope_new_authority_and_old_lookup_fencing(tidb8728, monkeypatch):
    engine = tidb8728
    f, old, args, _ = prepare_handoff(engine)
    for changed in (replace(f, scope=replace(f.scope, usage_date=date(2026, 12, 8))),
                    replace(f, scope=replace(f.scope, account_id='131464424160'))):
        with pytest.raises(ValueError, match='scope'):
            handoff.handoff_aws8728_pending(engine, changed, **args)
    for field in ('old_owner', 'old_run_id', 'new_lookup', 'old_snapshot_digest', 'new_binding_digest', 'writers_quiesced'):
        changed = copy.deepcopy(args)
        changed['permit'][field] = False if field == 'writers_quiesced' else 'wrong'
        with pytest.raises(ValueError, match='permit'):
            handoff.handoff_aws8728_pending(engine, f, **changed)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    with pytest.raises(ValueError, match='old-protocol'):
        handoff.handoff_aws8728_pending(engine, f, **args)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'old')
    handoff.handoff_aws8728_pending(engine, f, **args)
    with engine.begin() as c:
        c.exec_driver_sql("UPDATE resource_allocation SET icost_service='old-service' WHERE id=1")
    with engine.begin() as c, pytest.raises(ValueError, match='superseded'):
        product._guard(c, f, old)
    with pytest.raises(ValueError, match='lookup'):
        handoff.resume_aws8728_pending(engine, f, **args)


@pytest.mark.parametrize('candidate', ['unknown-serving', 'other-publication'])
def test_successor_rejects_new_unapproved_output_candidates(tidb8728, candidate):
    engine = tidb8728
    f, _, args, _ = prepare_handoff(engine)
    handoff.handoff_aws8728_pending(engine, f, **args)
    with engine.begin() as c:
        if candidate == 'unknown-serving':
            c.execute(text(f'INSERT INTO {product.SERVING}(basis_key,vendor,account_id,usage_date,'
                'materialization_version,owner_key,resource_group_key,resource_key,resource_name,'
                'resource_identity_kind,list_cost) '
                "VALUES('native','aws',:a,:d,'unknown','x','x','x','x','resource_id',0)"), {'a': ACCOUNT, 'd': DAY})
        else:
            c.execute(text(f'INSERT INTO {product.PUBLICATION}(basis_key,vendor,account_id,usage_date,'
                "active_materialization_version) VALUES('other','aws',:a,:d,'unknown')"), {'a': ACCOUNT, 'd': DAY})
    before = all_rows(engine)
    with pytest.raises(ValueError, match='candidate'):
        handoff.resume_aws8728_pending(engine, f, **args)
    assert all_rows(engine) == before


@pytest.mark.parametrize('row_kind', ['queue', 'state'])
def test_full_row_cas_detects_last_moment_nonwatermark_change(tidb8728, row_kind):
    engine = tidb8728
    f, _, args, _ = prepare_handoff(engine)
    before = all_rows(engine)
    changed = False
    target = product._queue_name(f) if row_kind == 'queue' else product._state_name(f)
    def mutate(conn, cursor, sql, params, *unused):
        nonlocal changed
        if not changed and sql.startswith('UPDATE cost_job_state SET watermark_json=') and params.get('old_job_name') == target:
            changed = True
            conn.execute(text("UPDATE cost_job_state SET last_error='CAS-conflict' WHERE job_name=:n"), {'n': target})
    event.listen(engine, 'before_cursor_execute', mutate)
    try:
        with pytest.raises(ValueError, match='CAS lost'):
            handoff.handoff_aws8728_pending(engine, f, **args)
    finally:
        event.remove(engine, 'before_cursor_execute', mutate)
    assert changed and all_rows(engine) == before


def test_committed_handoff_with_lost_ack_replays_same_audit_and_generation(tidb8728):
    from pymysql.err import OperationalError
    engine = tidb8728
    f, _, args, _ = prepare_handoff(engine)
    lost = False
    def lose_ack(conn):
        nonlocal lost
        if not lost:
            lost = True
            # Real server COMMIT, then a synthetic lost-ACK exception. No mocked SQL.
            conn.connection.driver_connection.commit()
            raise OperationalError(2013, 'synthetic lost commit ACK')
    event.listen(engine, 'commit', lose_ack)
    try:
        state = handoff.handoff_aws8728_pending(engine, f, **args)
    finally:
        event.remove(engine, 'commit', lose_ack)
    assert lost
    before = all_rows(engine)
    assert handoff.handoff_aws8728_pending(engine, f, **args) == state
    assert all_rows(engine) == before
    assert handoff.resume_aws8728_pending(engine, f, **args)['stage'] == 'complete'


@pytest.mark.parametrize('drift', ['summary', 'reference'])
def test_stage_to_write_drift_refuses_before_attribution_delete(tidb8728, drift):
    engine = tidb8728
    f, binding, authority = seed(engine, 1001)
    calculated = changed = False
    deleted = []
    def observe(conn, cursor, sql, *unused):
        nonlocal calculated
        if 'WHERE allocation_raw.id IN' in sql:
            calculated = True
        if sql.startswith('DELETE FROM cost_attribution_daily'):
            deleted.append(sql)
    def mutate_after_calculation(conn):
        nonlocal changed
        if calculated and not changed:
            changed = True
            with engine.begin() as other:
                other.exec_driver_sql(f"UPDATE {product.SUMMARY} SET resource_name='drift'" if drift == 'summary'
                    else "UPDATE resource_allocation SET icost_project='drift'")
    event.listen(engine, 'after_cursor_execute', observe)
    event.listen(engine, 'commit', mutate_after_calculation)
    try:
        with pytest.raises(ValueError, match='inputs changed|lookup input changed'):
            product.sync_billing_day(engine, f, owner=binding['owner'], run_id=binding['run_id'],
                lookup_digest=binding['lookup_digest'], authority=authority, enabled=True,
                tcms_allocation_table='resource_allocation')
    finally:
        event.remove(engine, 'after_cursor_execute', observe)
        event.remove(engine, 'commit', mutate_after_calculation)
    assert changed and not deleted
    with engine.connect() as c:
        assert c.execute(text(f'SELECT COUNT(*) FROM {product.PUBLICATION}')).scalar_one() == 0


def test_values_batches_rollback_together_and_same_binding_resumes(tidb8728):
    engine = tidb8728
    f, binding, authority = seed(engine, 1001)
    with engine.begin() as c:
        c.execute(attribution._build_insert_attribution_daily_from_summary_with_tcms('resource_allocation'),
            {'vendor': 'aws', 'account_id': ACCOUNT, 'start_date': DAY, 'end_date': DAY})
    before = all_rows(engine)[product.ATTRIBUTION]
    batches = 0
    def fail_second_batch(conn, cursor, sql, params, *unused):
        nonlocal batches
        if sql.startswith('INSERT INTO cost_attribution_daily') and 'VALUES' in sql:
            batches += 1
            assert isinstance(params, list) and len(params) <= 500
            if batches == 2:
                raise RuntimeError('synthetic second VALUES failure')
    event.listen(engine, 'before_cursor_execute', fail_second_batch)
    call = lambda: product.sync_billing_day(engine, f, owner=binding['owner'], run_id=binding['run_id'],
        lookup_digest=binding['lookup_digest'], authority=authority, enabled=True,
        tcms_allocation_table='resource_allocation')
    try:
        with pytest.raises(RuntimeError):
            call()
    finally:
        event.remove(engine, 'before_cursor_execute', fail_second_batch)
    assert batches == 2 and all_rows(engine)[product.ATTRIBUTION] == before
    assert call()['stage'] == 'complete'


def test_completion_callback_rechecks_full_facts_and_rolls_back_pointer(tidb8728):
    engine = tidb8728
    f, _, args, _ = prepare_handoff(engine)
    handoff.handoff_aws8728_pending(engine, f, **args)
    changed = False
    def mutate(conn, cursor, sql, *unused):
        nonlocal changed
        if not changed and sql.lstrip().startswith('INSERT INTO cost_resource_serving_publication'):
            changed = True
            conn.exec_driver_sql(f"UPDATE {product.SUMMARY} SET resource_name='completion-drift'")
    event.listen(engine, 'after_cursor_execute', mutate)
    try:
        with pytest.raises(ValueError, match='projection changed'):
            handoff.resume_aws8728_pending(engine, f, **args)
    finally:
        event.remove(engine, 'after_cursor_execute', mutate)
    assert changed
    with engine.connect() as c:
        assert handoff.fact_digests(c, f, (product.SUMMARY, product.DETAIL)) == {
            t: args['approved_snapshot']['facts'][t] for t in (product.SUMMARY, product.DETAIL)}
        assert c.execute(text(f'SELECT COUNT(*) FROM {product.PUBLICATION}')).scalar_one() == 0
    assert handoff.resume_aws8728_pending(engine, f, **args)['stage'] == 'complete'


def test_fresh_current_day_preserves_current_receipt_and_legacy_outputs(tidb8728, monkeypatch):
    engine = tidb8728
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    f, binding, authority = seed(engine, day=date(2026, 12, 14))
    before = all_rows(engine)
    result = product.sync_billing_day(engine, f, owner=binding['owner'], run_id=binding['run_id'],
        lookup_digest=binding['lookup_digest'], authority=authority, enabled=True,
        tcms_allocation_table='resource_allocation')
    assert result['stage'] == 'complete' and result['serving_protocol'] == product.CURRENT_PROTOCOL
    assert result['current_receipt']
    with engine.connect() as c:
        product.verify_current_publication(c, f.scope, result)
    after = all_rows(engine)
    for table in (product.SERVING, product.PUBLICATION):
        assert after[table] == before[table]


def test_prior_six_days_and_split_account_are_unchanged(tidb8728):
    engine = tidb8728
    f, _, args, _ = prepare_handoff(engine)
    for day in range(1, 7):
        prior = frozen(date(2026, 12, day))
        authority = product.ReplacementAuthority(prior.input_digest, prior.scope.billing_periods,
            prior.revision, f'prior-{day}', complete_day=True)
        product.sync_billing_day(engine, prior, owner='original-owner', run_id=f'prior-{day}',
            lookup_digest=args['lookup_digest'], authority=authority, enabled=True,
            tcms_allocation_table='resource_allocation')
    with engine.begin() as c:
        c.exec_driver_sql(f"INSERT INTO {product.SUMMARY}(vendor,account_id,usage_date,export_partition_date,"
            "source_row_hash,source_schema_version,list_cost,effective_cost,credit_amount,net_cost,currency) "
            "VALUES('aws','946646677266','2026-12-07','2026-12-01','split-sentinel','aws_split_cost_v1',2,1,-.1,.9,'USD')")
        c.execute(attribution._build_insert_attribution_daily_from_summary_with_tcms('resource_allocation'),
            {'vendor': 'aws', 'account_id': '946646677266', 'start_date': DAY, 'end_date': DAY})
        state_store.mark_job_started(c, 'split-sentinel:aws:946646677266', {'run_id': 'split-original'})
    before = all_rows(engine)
    handoff.resume_aws8728_pending(engine, f, **args)
    after = all_rows(engine)
    # Exclude only the exact approved target rows, plus its generic refresh status.
    def protected(snapshot):
        result = {}
        for table, rows in snapshot.items():
            if table in (*handoff.FACTS, 'cost_job_state'):
                filtered = []
                for raw in rows:
                    row = json.loads(raw)
                    if table == 'cost_job_state':
                        name = row['job_name']
                        if name in {product._state_name(f), product._queue_name(f), handoff.AUDIT_NAME,
                            f'{attribution.SUMMARY_JOB_NAME}:aws:{ACCOUNT}'}:
                            continue
                    elif row.get('account_id') == ACCOUNT and row.get('usage_date') == DAY.isoformat():
                        continue
                    filtered.append(raw)
                result[table] = filtered
            else:
                result[table] = rows
        return result
    assert protected(before) == protected(after)
