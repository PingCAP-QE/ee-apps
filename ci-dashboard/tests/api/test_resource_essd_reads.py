"""Real writer + independent Dashboard SQL on SQLite, not TiDB plan evidence."""
from dataclasses import replace
from datetime import date
from decimal import Decimal
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, text

from ci_dashboard.api.queries.base import CommonFilters
from ci_dashboard.api.queries.cost import get_unmatched_resources, _encode_resource_cursor
from ci_dashboard.common.cost_serving import verify_completion
from test_resource_serving import _SCHEMA


@pytest.fixture
def contract(monkeypatch):
    # The projects deploy independently. Only this integration fixture imports
    # the actual sibling writer; Dashboard production has no such dependency.
    repo = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(repo/'cost-insight'/'src'))
    monkeypatch.syspath_prepend(str(repo/'cost-insight'/'tests'))
    from cost_insight.jobs import resource_current as current, resource_essd as essd
    from test_resource_essd import create_tables, frozen_rows, W
    return current, essd, create_tables, frozen_rows, W


def insert(c, table, rows):
    from cost_insight.common.row_utils import bind_decimal_rows
    if rows:
        columns = tuple(rows[0])
        c.execute(text(f'INSERT INTO {table} ('+','.join(columns)+') VALUES ('+','.join(':'+k for k in columns)+')'), bind_decimal_rows(rows))


@pytest.fixture
def comparison(tmp_path, monkeypatch, contract):
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    current, essd, create_tables, frozen_rows, w = contract
    expanded, compact = [create_engine('sqlite:///'+str(tmp_path/name)) for name in ('expanded.db','compact.db')]
    datasets = {}
    for day in ('2026-11-18','2026-11-19','2026-11-20'):
        rows = frozen_rows(3, day=day)
        for index, row in enumerate(rows):
            disk, participant = divmod(index, 3)
            values = ((6.5,13,-6.5), (13,6.5,0), (6.5,13,-6.5))
            amount = Decimal(str(values[int(day[-2:])-18][participant]))
            if disk == 1:
                amount = -amount
            if disk == 2:
                amount = Decimal(0)
            row.update(list_cost=amount, detail_list_cost=amount, effective_cost=amount, net_cost=amount)
            if disk == 2:
                row['credit_amount'] = Decimal(0)  # whole-group ordinary amount exception
            row['representative_labels_json'] = json.dumps({'__tencent_product_code':'sp_cbs_essd', 'day':day})
            if day.endswith('19'):
                row['metadata_variant_count'] = 2  # mixed expanded + compact dates
        datasets[day] = rows
    for db in (expanded, compact):
        with db.begin() as c:
            create_tables(c)
            for statement in _SCHEMA:
                c.exec_driver_sql(statement)
            c.exec_driver_sql(f"INSERT INTO cost_sources VALUES ('tencent','{w['account_id']}',1,NULL)")
            c.exec_driver_sql("INSERT INTO roster_groups VALUES (1,'Engineering Group','/1/',NULL,1),(2,'Department','/1/2/',1,1),(10,'Alpha','/1/2/10/',2,1),(11,'Beta','/1/2/11/',2,1)")
    for day, rows in datasets.items():
        day_w = {**w, 'usage_date': day}
        with expanded.begin() as c:
            insert(c, current.DAILY, [essd.project(row) for row in rows])
            c.execute(text(f'''INSERT INTO {current.PUBLICATION} VALUES
                ('tencent',:account,:day,1,1,:count,'fixture','CNY',1,0)'''), dict(account=w['account_id'],day=day,count=len(rows)))
        for kind in ('S','D','A'):
            attempt = current.begin_input(compact,[day_w],kind,scope={'whole':day_w},owner='integration')
            current.finish_input(compact,attempt,eof=True,proof={'currency':'CNY'})
        with compact.connect() as c:
            revision = current.load(c,day_w)['source_revision']
        totals = {name: sum((row.get(name) or Decimal() for row in rows),Decimal()) for name in essd.AMOUNTS}
        current.materialize(compact,w=day_w,source_rows=[{'currency':'CNY',**totals}],serving_rows=rows,
            captured_revision=revision,currency='CNY',batch_size=2)
        with compact.connect() as c:
            assert verify_completion(c,'tencent',w['account_id'],day)['output_row_count'] == len(rows)
    filters = CommonFilters(start_date=date(2026,11,18),end_date=date(2026,11,20),granularity='day',
        cost_vendor='tencent',cost_account_id=w['account_id'])
    yield expanded, compact, filters
    expanded.dispose()
    compact.dispose()


@pytest.mark.parametrize('compact_schema', [False, True])
def test_legacy_034_certificate_unchanged_with_absent_or_empty_compact_tables(contract, compact_schema):
    from test_resource_essd import publish, ready
    current, essd, create_tables, frozen_rows, w = contract
    db = create_engine('sqlite://')
    try:
        with db.begin() as c:
            create_tables(c)
            if not compact_schema:
                for table in (essd.DISKS, essd.MEMBERS):
                    c.exec_driver_sql(f'DROP TABLE {table}')
        rows = frozen_rows(1)
        rows[0]['credit_amount'] = Decimal(0)  # valid ordinary row, not narrow-eligible
        cert = publish(db, rows, ready(db))
        assert cert['output_digest'] == current.digest(current.business_rows([essd.project(row) for row in rows]))
        with db.connect() as c:
            assert current.load(c, w)['writer'].get('output_format') is None
            assert current.verify_certificate(c, w)['output_digest'] == cert['output_digest']
            assert verify_completion(c, w['vendor'], w['account_id'], w['usage_date'])['output_digest'] == cert['output_digest']
    finally:
        db.dispose()


@pytest.mark.parametrize('scope', [
    {}, {'owner':'a'}, {'owner':'b'}, {'scope_dimension':'project','scope_value':'ci'},
    {'scope_dimension':'team','scope_value':'Alpha'},
    {'scope_dimension':'team','scope_value':'Alpha','owner':'a'},
    {'scope_dimension':'team','scope_value':'Alpha','owner':'b'},
    {'scope_dimension':'team','scope_value':'(no team)'},
])
@pytest.mark.parametrize('sort_by', ['list_cost','duration'])
def test_actual_queries_match_expanded_through_all_pages(comparison, scope, sort_by):
    expanded, compact, filters = comparison
    cursor = None
    all_items = []
    for _ in range(10):
        options = dict(scope, sort_by=sort_by, page_size=1, cursor=cursor)
        before = get_unmatched_resources(expanded, filters, **options)
        after = get_unmatched_resources(compact, filters, **options)
        assert after == before
        all_items.extend(after['items'])
        cursor = after['meta']['next_cursor']
        if cursor is None:
            break
    else:
        pytest.fail('pagination did not terminate')
    assert len({item['resource_key'] for item in all_items}) == len(all_items)
    # An empty terminal page must retain full-scope coverage and services.
    empty_cursor = _encode_resource_cursor({'resource_group_key':'last','list_cost':'-999','usage_seconds':None},sort_by=sort_by)
    assert get_unmatched_resources(compact,filters,**scope,sort_by=sort_by,cursor=empty_cursor) == get_unmatched_resources(expanded,filters,**scope,sort_by=sort_by,cursor=empty_cursor)


@pytest.mark.parametrize('changes', [
    {'owner_include':('a','b')}, {'owner_exclude':('a',)}, {'team_include':('Alpha',)},
    {'team_exclude':('Alpha',)}, {'project_include':('ci',)}, {'project_exclude':('ci',)},
    {'owner_include':('b',),'team_include':('Alpha',)}, {'branch':'master'},
])
def test_filter_intersections_services_and_branch(comparison, changes):
    expanded, compact, filters = comparison
    filters = replace(filters, **changes)
    for service in (None,'CBS','missing'):
        options = dict(scope_dimension='project',scope_value='ci',service_name=service)
        assert get_unmatched_resources(compact,filters,**options) == get_unmatched_resources(expanded,filters,**options)


def test_labels_rank_by_maximum_original_row_not_disk_sum(comparison):
    expanded, compact, filters = comparison
    options = dict(scope_dimension='project',scope_value='ci')
    before = get_unmatched_resources(expanded,filters,**options)
    after = get_unmatched_resources(compact,filters,**options)
    assert after == before
    assert after['items']
    # 11/19 has larger scope sum, but equal largest row. Earlier 11/18 wins.
    assert all('2026-11-18' in item['labels'] for item in after['items'])
    assert all(item['resource_name'] != item['resource_id'] for item in after['items'])


def test_partial_rows_remain_visible_without_completion_and_sql_aggregates_before_disk_join(comparison):
    _, compact, filters = comparison
    statements = []
    event.listen(compact,'before_cursor_execute',lambda _c,_cur,sql,_p,_ctx,_many:statements.append(sql))
    with compact.begin() as c:
        c.exec_driver_sql('DELETE FROM cost_resource_serving_current_publication')
        c.exec_driver_sql("UPDATE cost_job_state SET last_status='failed'")
    after = get_unmatched_resources(compact,filters,scope_dimension='project',scope_value='ci')
    assert after['items'] and after['meta']['pending_dates'] == ['2026-11-18','2026-11-19','2026-11-20']
    sql = next(sql for sql in statements if 'ROW_NUMBER()' in sql)
    assert 'GROUP BY s.vendor, s.account_id, s.usage_date, s.allocation_fingerprint' in sql
    assert 'JOIN allocation_totals a' in sql
    assert 'MAX(ABS(' in sql
    assert 'FROM cost_resource_serving_current_essd_member s' in sql
    assert 'JOIN cost_resource_serving_current_essd_member' not in sql


@pytest.mark.parametrize('mutation', [
    "UPDATE cost_resource_serving_current_essd_member SET list_cost=9 WHERE id=1",
    "UPDATE cost_resource_serving_current_essd_member SET manager_id=123 WHERE id=1",
    "UPDATE cost_resource_serving_current_essd_disk SET representative_labels_json='{}' WHERE id=1",
    "DELETE FROM cost_resource_serving_current_essd_member WHERE id=1",
    "DELETE FROM cost_resource_serving_current_essd_member",
    "DELETE FROM cost_resource_serving_current_essd_disk",
])
def test_dashboard_verifier_rejects_tampered_compact_certificate(comparison, mutation):
    _, compact, filters = comparison
    with compact.begin() as c:
        c.exec_driver_sql(mutation)
    with compact.connect() as c, pytest.raises(ValueError):
        verify_completion(c,'tencent',filters.cost_account_id,'2026-11-18')


@pytest.mark.parametrize('mutation',['schema','format','essd_v1','wide_schema'])
def test_incomplete_schema_or_unknown_representation_is_rejected(comparison, contract, mutation):
    _, compact, filters = comparison
    current, essd, _, _, w = contract
    with compact.begin() as c:
        if mutation == 'schema':
            c.exec_driver_sql(f'DROP TABLE {essd.MEMBERS}')
        elif mutation == 'wide_schema':
            c.exec_driver_sql(f'ALTER TABLE {essd.MEMBERS} ADD COLUMN effective_cost NUMERIC')
        else:
            state = current.lock(c,w)
            state['writer']['output_format'] = 'essd_v1' if mutation == 'essd_v1' else 'unknown'
            current.save(c,state)
    with compact.connect() as c, pytest.raises(ValueError):
        verify_completion(c,'tencent',filters.cost_account_id,'2026-11-18')
    if mutation in ('schema', 'wide_schema'):
        with pytest.raises(ValueError,match='schema'):
            get_unmatched_resources(compact,filters)


def test_usd_compact_and_mixed_currency_dates_keep_original_conversion(comparison, contract):
    expanded, compact, filters = comparison
    current, essd, _, frozen_rows, w = contract
    day = '2026-11-21'
    rows = frozen_rows(2,day=day,currency='USD')
    day_w = {**w,'usage_date':day}
    with expanded.begin() as c:
        insert(c,current.DAILY,[essd.project(row) for row in rows])
        c.execute(text(f'''INSERT INTO {current.PUBLICATION} VALUES
            ('tencent',:account,:day,1,1,:count,'fixture','USD',1,2)'''),dict(account=w['account_id'],day=day,count=len(rows)))
    for kind in ('S','D','A'):
        task = current.begin_input(compact,[day_w],kind,scope={'whole':day_w},owner='integration')
        current.finish_input(compact,task,eof=True,proof={'currency':'USD'})
    with compact.connect() as c:
        revision=current.load(c,day_w)['source_revision']
    totals={name:sum((row.get(name) or Decimal() for row in rows),Decimal()) for name in essd.AMOUNTS}
    current.materialize(compact,w=day_w,source_rows=[{'currency':'USD',**totals}],serving_rows=rows,
        captured_revision=revision,currency='USD')
    with compact.connect() as c:
        verify_completion(c,'tencent',w['account_id'],day)
    for start in (filters.start_date,date.fromisoformat(day)):
        mixed=replace(filters,start_date=start,end_date=date.fromisoformat(day))
        for options in ({},{'scope_dimension':'project','scope_value':'ci'}):
            assert get_unmatched_resources(compact,mixed,**options)==get_unmatched_resources(expanded,mixed,**options)


@pytest.mark.parametrize('sources',['empty','non_tencent','mixed'])
def test_source_sets_only_enable_essd_for_the_tencent_account(comparison, contract, sources):
    expanded, compact, filters = comparison
    current, essd, _, frozen_rows, _ = contract
    filters=replace(filters,cost_vendor=None,cost_account_id=None)
    for db in (expanded,compact):
        with db.begin() as c:
            if sources!='mixed':
                c.exec_driver_sql('DELETE FROM cost_sources')
            if sources!='empty':
                c.exec_driver_sql("INSERT INTO cost_sources VALUES ('aws','other',1,NULL),('gcp','other',1,NULL)")
                ordinary={**frozen_rows(1)[0],'vendor':'aws','account_id':'other',
                    'resource_group_key':'aws-group','resource_key':'aws-resource','resource_id':'aws-instance',
                    'currency':'USD','list_cost':Decimal(2),'detail_list_cost':Decimal(2),
                    'usage_seconds':90,'representative_labels_json':'{"source":"aws"}'}
                insert(c,current.DAILY,[essd.project(ordinary)])
    statements=[]
    event.listen(compact,'before_cursor_execute',lambda _c,_cur,sql,params,_ctx,_many:statements.append(sql+repr(params)))
    expected=get_unmatched_resources(expanded,filters)
    actual=get_unmatched_resources(compact,filters)
    assert actual==expected
    if sources=='mixed':
        assert any('JOIN allocation_totals' in sql for sql in statements)
    else:
        assert not any('essd_' in sql for sql in statements)
    assert any(item['resource_id']=='aws-instance' for item in actual['items']) == (sources!='empty')
