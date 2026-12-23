"""Opt-in, exclusively owned loopback TiDB checks; never a shared DB."""
import os
import re
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url

from cost_insight.jobs import current_refresh
from cost_insight.jobs import resource_current as p
from cost_insight.jobs.daily_attribution import drain_days
from test_current_refresh import (
    ACCOUNT,
    DAY,
    attribute,
    baseline,
    detail,
    publish,
    rows,
    snapshot,
    summary,
)

pytestmark = pytest.mark.skipif(not os.environ.get('COST_REFRESH_TIDB_URL'), reason='owned local TiDB opt-in')


@pytest.fixture
def tidb():
    url = make_url(os.environ['COST_REFRESH_TIDB_URL'])
    assert url.host == '127.0.0.1' and url.username == 'root' and url.password is None and url.database == 'test'
    engine = create_engine(url, hide_parameters=True)
    sql = Path(__file__).resolve().parents[1] / 'sql'
    with engine.begin() as c:
        assert c.exec_driver_sql('SHOW TABLES').all() == [], 'requires exclusively owned empty TiDB'
        for number in [1, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 14, 16, 17, 18, 19, 20, 21, 24, 27, 32, 34, 35]:
            path, = sql.glob(f'{number:03}_*.sql')
            content = '\n'.join(line for line in path.read_text().splitlines() if not line.lstrip().startswith('--'))
            for statement in re.split(r";(?=(?:[^']*'[^']*')*[^']*$)", content):
                statement = statement.strip()
                match = re.match(r'(ALTER TABLE \w+)\s+(ADD COLUMN.*)', statement, re.DOTALL)
                if match and re.search(r',\s*ADD COLUMN', match[2]):
                    for clause in re.split(r',\s*(?=ADD COLUMN)', match[2]):
                        c.exec_driver_sql(match[1]+' '+clause)
                elif statement:
                    c.exec_driver_sql(statement)
        for statement in (
            'CREATE TABLE roster_employees(id BIGINT PRIMARY KEY,email VARCHAR(255),github_id VARCHAR(255),en_name VARCHAR(255),group_id BIGINT,manager_id BIGINT,is_active INT)',
            'CREATE TABLE roster_groups(id BIGINT PRIMARY KEY,is_active INT,manager_id BIGINT)',
            'CREATE TABLE cost_kubernetes_pvc_pod_mapping(id BIGINT PRIMARY KEY,vendor VARCHAR(32),account_id VARCHAR(128),persistent_volume_name VARCHAR(512),pod_uid VARCHAR(255),author VARCHAR(255),org VARCHAR(255),repo VARCHAR(255))',
            'CREATE TABLE resource_allocation(id BIGINT PRIMARY KEY,vendor VARCHAR(32),account_id VARCHAR(128),vendor_tags_json JSON,icost_owner_email VARCHAR(255),icost_service VARCHAR(255),icost_project VARCHAR(255),icost_service_exec_id VARCHAR(255),valid_from DATE,valid_to DATE)',
        ):
            c.exec_driver_sql(statement)
    try:
        yield engine
    finally:
        with engine.begin() as c:
            for name in c.exec_driver_sql('SHOW TABLES').scalars().all():
                assert re.fullmatch('[a-zA-Z0-9_]+', name)
                c.exec_driver_sql('DROP TABLE `'+name+'`')
        engine.dispose()


def test_real_tidb_identical_overlap_and_d_only_restart(tidb, monkeypatch):
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    publish(tidb, rows())
    before = snapshot(tidb)
    assert summary(tidb, rows()).touched_usage_dates == ()
    detail(tidb, rows())
    assert snapshot(tidb) == before
    fired = []
    def fail(c, cursor, statement, *args):
        if not fired and statement.startswith('INSERT INTO '+p.DAILY):
            fired.append(True)
            raise RuntimeError('real writer SQL fault')
    event.listen(tidb, 'before_cursor_execute', fail)
    try:
        with pytest.raises(p.CurrentConflict):
            detail(tidb, [{**r, 'vendor_tags_json': '{"display":"updated"}'} for r in rows()])
    finally:
        event.remove(tidb, 'before_cursor_execute', fail)
    assert fired
    tidb.dispose()
    recovered = current_refresh.recover(tidb, vendor='aws', account_id=ACCOUNT)
    assert recovered['failed'] == [] and recovered['completed'] == 1
    after = snapshot(tidb)
    assert after[0]['inputs']['A'] == before[0]['inputs']['A']
    assert after[0]['ack_receipt'] == before[0]['ack_receipt'] and after[3] is None
    assert current_refresh.recover(tidb, vendor='aws', account_id=ACCOUNT)['completed'] == 0


def test_real_tidb_scan_continues_after_failed_prefix_and_restart(tidb, monkeypatch):
    from datetime import timedelta

    from test_current_refresh_scan import break_windows, publish_day
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    days = sorted([DAY, DAY + timedelta(days=1)], key=lambda d: p.job_name(p.window('aws', ACCOUNT, d)))
    for day in days:
        publish_day(tidb, day)
    blocked, _ = break_windows(tidb, days)
    first = current_refresh.recover(tidb, vendor='aws', account_id=ACCOUNT, limit=1)
    assert first['failed'] == [{'window': p.job_name(blocked), 'error': 'CurrentConflict'}]
    tidb.dispose()
    second = current_refresh.recover(tidb, vendor='aws', account_id=ACCOUNT, limit=1)
    assert second['completed'] == 1 and second['failed'] == []
    assert snapshot(tidb, days[1])[1]['total_list_cost'] == 30
    third = current_refresh.recover(tidb, vendor='aws', account_id=ACCOUNT, limit=1)
    assert third['failed'] == first['failed']


@pytest.mark.parametrize('account', ['z_%=request:ed', 'z-请求'])
def test_real_tidb_scoped_orphan_before_limit(tidb, monkeypatch, account):
    from datetime import timedelta

    from test_current_refresh_scan import legacy_queue
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    with tidb.begin() as c:
        legacy_queue(c, 'a-unrelated')
        legacy_queue(c, account.upper(), DAY - timedelta(days=1))
        requested = legacy_queue(c, account)
    result = current_refresh.recover(tidb, vendor='aws', account_id=requested['account_id'], limit=1)
    assert result['failed'] == [{'window': p.job_name(requested), 'error': 'MissingCurrentControl'}]
    with tidb.connect() as c:
        assert p.queue(c, requested) == 'legacy-pending'


def test_real_tidb_scheduled_aws_cli_and_noop_repeat(tidb, monkeypatch):
    from datetime import UTC, datetime

    from cost_insight.common.config import load_settings
    from cost_insight.jobs import cli
    from cost_insight.jobs import sync_aws_billing_summary as source_summary
    from cost_insight.jobs import sync_aws_parent_residual_allocations as parent
    from cost_insight.jobs import sync_aws_unmatched_resources as resources
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    with tidb.begin() as c:
        c.execute(text("INSERT INTO cost_sources(vendor,account_id,display_name,is_active,source_table,source_schema_version) "
            "VALUES('aws',:account,'synthetic',1,'synthetic.aws.split','aws_split_cost_v1') "
            "ON DUPLICATE KEY UPDATE source_table='synthetic.aws.split',source_schema_version='aws_split_cost_v1',is_active=1"),
            {'account': ACCOUNT})
    day = datetime.now(UTC).date().replace(day=1)
    items = rows(day)
    monkeypatch.setattr(source_summary, 'fetch_aws_split_cost_summary_rows', lambda **_: iter(items))
    monkeypatch.setattr(resources, 'fetch_aws_split_cost_unmatched_resource_rows', lambda **_: iter(items))
    calls = []
    def parent_rows(**_):
        calls.append(True)
        return iter(())
    monkeypatch.setattr(parent, 'fetch_aws_split_cost_parent_residual_allocation_rows', parent_rows)
    monkeypatch.setattr(cli, 'get_settings', lambda **_: load_settings({'COST_INSIGHT_DB_URL': str(tidb.url),
        'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'}))
    monkeypatch.setattr(cli, 'build_engine', lambda _: tidb)
    assert cli.main(['sync-aws-billing-summary', '--account-id', ACCOUNT, '--daily-attribution']) == 0
    before = snapshot(tidb, day)
    assert all(before[0]['inputs']['S']['followup'][k] == 'complete' for k in ('parent', 'kubernetes', 'detail'))
    assert cli.main(['sync-aws-billing-summary', '--account-id', ACCOUNT, '--daily-attribution']) == 0
    assert snapshot(tidb, day) == before and calls == [True]


def test_real_tidb_exact_protected_receipt_source_takeover(tidb, monkeypatch):
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    publish(tidb, rows())
    original = baseline(tidb)
    w = p.window('aws', ACCOUNT, DAY)
    assert summary(tidb, rows()).touched_usage_dates == ()
    with tidb.connect() as c:
        assert p.load(c, w) == original
    changed = [{**r, 'resource_name': r['resource_name']+'-revised'} for r in rows()]
    summary(tidb, changed)
    with tidb.connect() as c:
        pending = p.load(c, w)
        assert pending['mode'] == 'live' and pending['inputs']['S']['status'] == 'complete'
        assert pending['baseline_provenance'] == original['baseline_provenance']
        assert pending['ack_receipt'] is None and 'A' not in pending['inputs']
        assert c.execute(text('SELECT COUNT(*) FROM '+p.PUBLICATION)).scalar_one() == 0
    detail(tidb, changed)
    assert drain_days(tidb, 'aws', ACCOUNT, lambda day: attribute(tidb, day)) == []
    assert sorted(r['resource_name'] for r in snapshot(tidb)[2]) == ['B-revised', 'C-revised']


@pytest.mark.parametrize('phase', ['serving', 'ack'])
def test_real_tidb_retry_only_unfinished_stage(tidb, monkeypatch, phase):
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    summary(tidb, rows())
    detail(tidb, rows())
    fired = []
    def fail(c, cursor, statement, *args):
        target = 'INSERT INTO '+p.DAILY if phase == 'serving' else 'DELETE FROM cost_job_state'
        if not fired and statement.startswith(target):
            fired.append(True)
            raise RuntimeError('real SQL stage fault')
    event.listen(tidb, 'before_cursor_execute', fail)
    try:
        assert drain_days(tidb, 'aws', ACCOUNT, lambda day: attribute(tidb, day)) == [DAY]
    finally:
        event.remove(tidb, 'before_cursor_execute', fail)
    assert fired
    with tidb.connect() as c:
        before = p.load(c, p.window('aws', ACCOUNT, DAY))
    tidb.dispose()
    assert drain_days(tidb, 'aws', ACCOUNT, lambda _: pytest.fail('completed A repeated')) == []
    after = snapshot(tidb)[0]
    assert after['inputs']['A'] == before['inputs']['A']
    if phase == 'ack':
        assert after['writer'] == before['writer']
