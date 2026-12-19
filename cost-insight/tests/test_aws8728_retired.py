"""Four-version retirement contract, using synthetic identities only on both DBs."""
import hashlib
import json
import os
from dataclasses import replace

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError, OperationalError

from cost_insight.jobs import aws8728_pending as handoff
from cost_insight.jobs import resource_current as current
from cost_insight.jobs import sync_pub_ci_qa_billing as product
from cost_insight.sources.pub_ci_qa_billing_export import canonical_json, freeze_billing_day
from test_aws8728_tidb import prepare_handoff
from test_pub_billing_sync import _create_tcms_table

pytest_plugins = ['test_public_billing_current', 'test_aws8728_tidb']
VERSIONS = tuple(f'resource_synthetic_retired_{i}' for i in range(4))
COUNTS = (2, 1, 1, 1)


def sha(version):
    return hashlib.sha256(version.encode()).hexdigest()


def approve(c, f, args):
    args['approved_snapshot'] = handoff.inspect_aws8728_pending(c, f)
    args['permit']['old_snapshot_digest'] = handoff.digest(args['approved_snapshot'])
    args['permit']['retired_serving_cleanup'] = 'delete_on_complete'


@pytest.fixture(params=['sqlite', 'tidb'])
def retired(request, monkeypatch):
    if request.param == 'tidb' and os.environ.get('COST_TEST_AWS8728_TIDB') != '1':
        pytest.skip('private TiDB opt-in')
    engine = request.getfixturevalue('tidb8728' if request.param == 'tidb' else 'current_engine')
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'old')
    if request.param == 'sqlite':
        with engine.begin() as c:
            _create_tcms_table(c)
    # The real four SHA/count constants must never match synthetic resources.
    monkeypatch.setattr(handoff, 'RETIRED_SERVING_COUNTS', dict(zip(map(sha, VERSIONS), COUNTS)))
    monkeypatch.setattr(handoff, 'RETIRED_PREVIOUS_SHA', sha(VERSIONS[0]))
    f, old, args, new = prepare_handoff(engine)
    with engine.begin() as c:
        wm = json.loads(c.execute(text('SELECT watermark_json FROM cost_job_state WHERE job_name=:n'),
                                  {'n': product._state_name(f)}).scalar_one())
        wm['previous_publication_version'] = VERSIONS[0]
        c.execute(text('UPDATE cost_job_state SET watermark_json=:wm WHERE job_name=:n'),
                  {'wm': canonical_json(wm), 'n': product._state_name(f)})
        for version, count in zip(VERSIONS, COUNTS):
            for i in range(count):
                c.execute(text(f'INSERT INTO {product.SERVING}(basis_key,vendor,account_id,usage_date,'
                    'materialization_version,owner_key,resource_group_key,resource_key,resource_name,'
                    'resource_identity_kind,list_cost,net_cost) '
                    "VALUES('native','aws',:a,:d,:v,'old-owner','old-group',:r,:r,'resource_id',1.5,1.25)"),
                    {'a': handoff.ACCOUNT, 'd': handoff.DAY, 'v': version, 'r': f'old-{i}'})
        approve(c, f, args)
    return engine, f, old, args, new


def test_exact_four_are_preserved_until_atomic_completion_and_reentry(retired):
    engine, f, _, args, new = retired
    snapshot = args['approved_snapshot']
    assert {k: v['count'] for k, v in snapshot['retired_serving_versions'].items()} == dict(zip(map(sha, VERSIONS), COUNTS))
    assert all(len(v['digest']) == 64 for v in snapshot['retired_serving_versions'].values())
    handoff.handoff_aws8728_pending(engine, f, **args)
    with engine.connect() as c:
        assert handoff.fact_digests(c, f)[product.SERVING] == snapshot['facts'][product.SERVING]
    done = handoff.resume_aws8728_pending(engine, f, **args)
    assert done['stage'] == 'complete'
    assert handoff.resume_aws8728_pending(engine, f, **args) == done
    with engine.connect() as c:
        assert c.execute(text(f'SELECT DISTINCT materialization_version FROM {product.SERVING}')).scalars().all() == [new['materialization_version']]
        assert product._guard(c, f, new, allow_complete=True)[0].last_status == 'succeeded'


def stored_old(engine):
    with engine.connect() as c:
        return sorted(canonical_json(dict(r)) for r in c.execute(text(
            f'SELECT * FROM {product.SERVING} WHERE materialization_version LIKE :p'),
            {'p': 'resource_synthetic_retired_%'}).mappings())


def mutate(c, f, damage):
    if damage in {'additional-row', 'extra-version', 'other-basis'}:
        row = dict(c.execute(text(f'SELECT * FROM {product.SERVING} WHERE materialization_version=:v LIMIT 1'),
                             {'v': VERSIONS[0]}).mappings().one())
        row.pop('id')
        row['resource_key'] = 'additional-row'
        if damage == 'extra-version':
            row['materialization_version'] = 'resource_unapproved_extra'
        if damage == 'other-basis':
            row['basis_key'] = 'other'
        c.execute(text(f'INSERT INTO {product.SERVING}({",".join(row)}) VALUES({",".join(":" + k for k in row)})'), row)
    elif damage == 'current-control':
        w = product._window(f)
        c.execute(text("INSERT INTO cost_job_state(job_name,watermark_json,last_status) VALUES(:n,:wm,'never')"),
            {'n': current.job_name(w), 'wm': current.canonical(current.initial(w, 'live'))})
    elif damage == 'current-output':
        c.execute(text(f'INSERT INTO {current.DAILY}(vendor,account_id,usage_date,row_identity,owner_key,'
            "resource_group_key,resource_key,resource_name,list_cost,currency) VALUES('aws',:a,:d,'x','x','x','x','x',0,'USD')"),
            {'a': handoff.ACCOUNT, 'd': handoff.DAY})
    elif damage == 'current-publication':
        c.execute(text(f'INSERT INTO {current.PUBLICATION}(vendor,account_id,usage_date,refresh_epoch,'
            'source_revision,output_row_count,output_digest,currency,source_row_count,total_list_cost) '
            "VALUES('aws',:a,:d,1,1,1,'x','USD',1,0)"), {'a': handoff.ACCOUNT, 'd': handoff.DAY})
    elif damage in {'native-pointer', 'other-pointer'}:
        c.execute(text(f'INSERT INTO {product.PUBLICATION}(basis_key,vendor,account_id,usage_date,'
            "active_materialization_version) VALUES(:b,'aws',:a,:d,'unapproved')"),
            {'b': 'native' if damage == 'native-pointer' else 'other', 'a': handoff.ACCOUNT, 'd': handoff.DAY})
    elif damage == 'previous':
        wm = json.loads(c.execute(text('SELECT watermark_json FROM cost_job_state WHERE job_name=:n'),
                                  {'n': product._state_name(f)}).scalar_one())
        wm['previous_publication_version'] = VERSIONS[1]
        c.execute(text('UPDATE cost_job_state SET watermark_json=:wm WHERE job_name=:n'),
                  {'wm': canonical_json(wm), 'n': product._state_name(f)})
    elif damage in {'missing-version', 'missing-row'}:
        c.execute(text(f'DELETE FROM {product.SERVING} WHERE materialization_version=:v AND resource_key=:r'),
                  {'v': VERSIONS[1] if damage == 'missing-version' else VERSIONS[0], 'r': 'old-0'})
    else:
        changes = {'content': "resource_name='changed-nonamount'", 'mixed': "materialization_version='resource_unknown'",
                   'basis': "basis_key='other'", 'null-version': 'materialization_version=NULL'}
        if damage == 'extra-row':
            # Preserve the version set but violate one version's exact count.
            c.execute(text(f'UPDATE {product.SERVING} SET materialization_version=:v '
                'WHERE materialization_version=:old AND resource_key=\'old-0\''),
                {'v': VERSIONS[0], 'old': VERSIONS[1]})
        else:
            c.execute(text(f'UPDATE {product.SERVING} SET {changes[damage]} '
                'WHERE materialization_version=:v AND resource_key=\'old-0\''), {'v': VERSIONS[0]})


@pytest.mark.parametrize('damage', ['missing-version', 'missing-row', 'mixed', 'extra-row', 'additional-row',
    'extra-version', 'content', 'digest', 'previous', 'action', 'native-pointer', 'other-pointer'])
def test_only_exact_identity_count_content_previous_and_action_are_authorized(retired, damage):
    engine, f, _, args, _ = retired
    with engine.begin() as c:
        if damage == 'action':
            args['permit'].pop('retired_serving_cleanup')
        elif damage == 'digest':
            args['approved_snapshot']['retired_serving_versions'][sha(VERSIONS[0])]['digest'] = '0' * 64
            args['permit']['old_snapshot_digest'] = handoff.digest(args['approved_snapshot'])
        else:
            mutate(c, f, damage)
            if damage != 'content':
                # A caller cannot bless wrong versions/counts/previous/pointers by approving their hash.
                approve(c, f, args)
    before = stored_old(engine)
    with pytest.raises(ValueError):
        handoff.handoff_aws8728_pending(engine, f, **args)
    assert stored_old(engine) == before
    with engine.connect() as c:
        assert c.execute(text('SELECT 1 FROM cost_job_state WHERE job_name=:n'), {'n': handoff.AUDIT_NAME}).first() is None


@pytest.mark.parametrize('damage', ['missing-row', 'mixed', 'content', 'basis', 'null-version', 'previous',
    'extra-version', 'other-pointer', 'current-control', 'current-output', 'current-publication'])
def test_every_pending_guard_rechecks_the_old_set(retired, damage):
    engine, f, _, args, new = retired
    handoff.handoff_aws8728_pending(engine, f, **args)
    if damage == 'null-version' and engine.dialect.name != 'sqlite':
        # The real schema fences NULL before the product guard can observe it.
        with engine.begin() as c, pytest.raises(IntegrityError):
            mutate(c, f, damage)
        with engine.begin() as c:
            product._guard(c, f, new)
        return
    with engine.begin() as c:
        mutate(c, f, damage)
    before = stored_old(engine)
    with engine.begin() as c, pytest.raises(ValueError):
        product._guard(c, f, new)
    with pytest.raises(ValueError):
        handoff.resume_aws8728_pending(engine, f, **args)
    assert stored_old(engine) == before


@pytest.mark.parametrize('failure', ['before-publication', 'second-delete', 'after-delete'])
def test_publication_and_all_four_deletes_really_roll_back_together(retired, failure):
    engine, f, _, args, new = retired
    handoff.handoff_aws8728_pending(engine, f, **args)
    before = stored_old(engine)
    deletes = 0
    def fail(c, cursor, sql, params, *unused):
        nonlocal deletes
        if failure == 'before-publication' and sql.lstrip().startswith('INSERT INTO cost_resource_serving_publication'):
            raise RuntimeError('synthetic before-publication failure')
        if sql.startswith(f'DELETE FROM {product.SERVING}') and "AND basis_key='native' AND materialization_version=" in sql:
            deletes += 1
            assert 'materialization_version<>' not in sql
            if (failure == 'second-delete' and deletes == 2) or (failure == 'after-delete' and deletes == 4):
                raise RuntimeError('synthetic retirement failure')
    event.listen(engine, 'after_cursor_execute', fail)
    try:
        with pytest.raises(RuntimeError):
            handoff.resume_aws8728_pending(engine, f, **args)
    finally:
        event.remove(engine, 'after_cursor_execute', fail)
    assert stored_old(engine) == before
    assert deletes == {'before-publication': 0, 'second-delete': 2, 'after-delete': 4}[failure]
    with engine.begin() as c:
        assert c.execute(text(f'SELECT COUNT(*) FROM {product.PUBLICATION}')).scalar_one() == 0
        assert product._guard(c, f, new)[0].watermark['stage'] == 'pending'
    assert handoff.resume_aws8728_pending(engine, f, **args)['stage'] == 'complete'


def test_completed_retirement_allows_new_input_and_next_correction(retired):
    engine, f, _, args, _ = retired
    done = handoff.resume_aws8728_pending(engine, f, **args)
    with engine.connect() as c:
        audit = c.execute(text('SELECT * FROM cost_job_state WHERE job_name=:n'), {'n': handoff.AUDIT_NAME}).one()
    raw = [json.loads(row)['source'] for row in f._source_rows_json]
    raw[0]['list_price_usd'] = '9.125'
    corrected = freeze_billing_day(f.scope, raw, complete_result=True, revision='synthetic-corrected')
    authority = product.ReplacementAuthority(corrected.input_digest, corrected.scope.billing_periods,
        corrected.revision, 'synthetic-correction', predecessor=done['binding_digest'], complete_day=True)
    first = product.sync_billing_day(engine, corrected, owner=done['owner'], run_id='correction-1',
        lookup_digest=args['lookup_digest'], authority=authority, enabled=True,
        tcms_allocation_table='resource_allocation')
    assert first['stage'] == 'complete' and first['predecessor'] == done['binding_digest']
    authority = replace(authority, authorization_id='synthetic-next', predecessor=first['binding_digest'])
    second = product.sync_billing_day(engine, corrected, owner=done['owner'], run_id='correction-2',
        lookup_digest=args['lookup_digest'], authority=authority, enabled=True,
        tcms_allocation_table='resource_allocation')
    assert second['stage'] == 'complete' and second['predecessor'] == first['binding_digest']
    with pytest.raises(ValueError):
        handoff.resume_aws8728_pending(engine, f, **args)
    with engine.connect() as c:
        assert c.execute(text('SELECT * FROM cost_job_state WHERE job_name=:n'), {'n': handoff.AUDIT_NAME}).one() == audit


def test_successful_completion_rejects_reappearing_retired_rows(retired):
    engine, f, _, args, new = retired
    with engine.connect() as c:
        row = dict(c.execute(text(f'SELECT * FROM {product.SERVING} LIMIT 1')).mappings().one())
    handoff.resume_aws8728_pending(engine, f, **args)
    with engine.begin() as c:
        c.execute(text(f'INSERT INTO {product.SERVING}({",".join(row)}) VALUES({",".join(":" + k for k in row)})'), row)
    with engine.begin() as c, pytest.raises(ValueError, match='retired serving'):
        product._guard(c, f, new, allow_complete=True)
    with pytest.raises(ValueError, match='retired serving'):
        handoff.resume_aws8728_pending(engine, f, **args)


def test_final_cleanup_rechecks_old_content_after_final_output_validation(retired):
    engine, f, _, args, _ = retired
    handoff.handoff_aws8728_pending(engine, f, **args)
    before = stored_old(engine)
    changed = False
    def drift(c, cursor, sql, *unused):
        nonlocal changed
        if not changed and sql.startswith(f'SELECT COUNT(*) FROM {product.DETAIL} WHERE'):
            changed = True
            mutate(c, f, 'content')
    event.listen(engine, 'after_cursor_execute', drift)
    try:
        with pytest.raises(ValueError, match='retired serving'):
            handoff.resume_aws8728_pending(engine, f, **args)
    finally:
        event.remove(engine, 'after_cursor_execute', drift)
    assert changed and stored_old(engine) == before
    with engine.connect() as c:
        assert c.execute(text(f'SELECT COUNT(*) FROM {product.PUBLICATION}')).scalar_one() == 0
    assert handoff.resume_aws8728_pending(engine, f, **args)['stage'] == 'complete'


def test_cleanup_preserves_other_accounts_and_dates(retired):
    engine, f, _, args, _ = retired
    with engine.begin() as c:
        original = dict(c.execute(text(f'SELECT * FROM {product.SERVING} LIMIT 1')).mappings().one())
        sentinels = []
        for account, day in [('946646677266', handoff.DAY), (handoff.ACCOUNT, '2026-12-06')]:
            row = {**original, 'account_id': account, 'usage_date': day}
            row.pop('id')
            c.execute(text(f'INSERT INTO {product.SERVING}({",".join(row)}) VALUES({",".join(":" + k for k in row)})'), row)
            sentinels.append((account, str(day)))
        before = sorted(canonical_json(dict(r)) for r in c.execute(text(f'SELECT * FROM {product.SERVING} '
            'WHERE account_id<>:a OR usage_date<>:d'), {'a': handoff.ACCOUNT, 'd': handoff.DAY}).mappings())
    handoff.resume_aws8728_pending(engine, f, **args)
    with engine.connect() as c:
        after = sorted(canonical_json(dict(r)) for r in c.execute(text(f'SELECT * FROM {product.SERVING} '
            'WHERE account_id<>:a OR usage_date<>:d'), {'a': handoff.ACCOUNT, 'd': handoff.DAY}).mappings())
    assert len(before) == len(sentinels) == 2 and after == before


@pytest.mark.parametrize('damage', ['content', 'extra-version', 'other-basis', 'other-pointer', 'current-output'])
def test_tidb_current_locking_read_rejects_drift_hidden_by_an_earlier_rr_snapshot(retired, damage):
    engine, f, _, args, new = retired
    if engine.dialect.name == 'sqlite':
        pytest.skip('TiDB RR/current-read semantics')
    handoff.handoff_aws8728_pending(engine, f, **args)
    with engine.begin() as c:
        query = text(f'SELECT resource_name FROM {product.SERVING} '
                     "WHERE materialization_version=:v AND resource_key='old-0'")
        before = c.execute(query, {'v': VERSIONS[0]}).scalar_one()
        with engine.begin() as other:
            mutate(other, f, damage)
        assert c.execute(query, {'v': VERSIONS[0]}).scalar_one() == before
        with pytest.raises(ValueError):
            product._guard(c, f, new)


def test_tidb_completion_commit_ack_loss_reenters_with_no_partial_retirement(retired):
    from pymysql.err import OperationalError
    engine, f, _, args, _ = retired
    if engine.dialect.name == 'sqlite':
        pytest.skip('Real TiDB COMMIT with synthetic ACK loss')
    handoff.handoff_aws8728_pending(engine, f, **args)
    deletes = 0
    lost = False
    def observe(c, cursor, sql, *unused):
        nonlocal deletes
        if sql.startswith(f'DELETE FROM {product.SERVING}') and "AND basis_key='native' AND materialization_version=" in sql:
            deletes += 1
    def lose_ack(c):
        nonlocal lost
        if deletes == 4 and not lost:
            lost = True
            c.connection.driver_connection.commit()
            raise OperationalError(2013, 'synthetic lost completion ACK')
    event.listen(engine, 'after_cursor_execute', observe)
    event.listen(engine, 'commit', lose_ack)
    try:
        done = handoff.resume_aws8728_pending(engine, f, **args)
    finally:
        event.remove(engine, 'after_cursor_execute', observe)
        event.remove(engine, 'commit', lose_ack)
    assert lost and deletes == 4 and done['stage'] == 'complete'
    assert not stored_old(engine)
    assert handoff.resume_aws8728_pending(engine, f, **args) == done


def test_tidb_old_rows_remain_locked_through_the_completion_transaction(retired):
    engine, f, _, args, new = retired
    if engine.dialect.name == 'sqlite':
        pytest.skip('TiDB pessimistic row-lock semantics')
    handoff.handoff_aws8728_pending(engine, f, **args)
    with engine.begin() as c:
        product._guard(c, f, new)
        with engine.connect() as other:
            other.exec_driver_sql('SET innodb_lock_wait_timeout=1')
            with pytest.raises(OperationalError) as failure:
                mutate(other, f, 'content')
            assert failure.value.orig.args[0] == 1205
            other.rollback()
    with engine.begin() as other:
        mutate(other, f, 'content')
    with engine.begin() as c, pytest.raises(ValueError, match='retired serving'):
        product._guard(c, f, new)


def test_final_output_must_be_valid_before_any_retired_delete(retired):
    engine, f, _, args, new = retired
    handoff.handoff_aws8728_pending(engine, f, **args)
    before = stored_old(engine)
    changed = False
    deleted = []
    def damage(c, cursor, sql, *unused):
        nonlocal changed
        if not changed and sql.lstrip().startswith('INSERT INTO cost_resource_serving_publication'):
            changed = True
            c.execute(text(f'UPDATE {product.SERVING} SET list_cost=999 WHERE materialization_version=:v'),
                      {'v': new['materialization_version']})
        if sql.startswith(f'DELETE FROM {product.SERVING}') and "AND basis_key='native' AND materialization_version=" in sql:
            deleted.append(sql)
    event.listen(engine, 'after_cursor_execute', damage)
    try:
        with pytest.raises(ValueError, match='conserve USD'):
            handoff.resume_aws8728_pending(engine, f, **args)
    finally:
        event.remove(engine, 'after_cursor_execute', damage)
    assert changed and not deleted and stored_old(engine) == before
    with engine.connect() as c:
        assert c.execute(text(f'SELECT COUNT(*) FROM {product.PUBLICATION}')).scalar_one() == 0
    assert handoff.resume_aws8728_pending(engine, f, **args)['stage'] == 'complete'
