"""Actual public day entrypoint through attribution SQL and native publication."""
import json
from datetime import date

import pytest
from sqlalchemy import event, text

from cost_insight.jobs.sync_pub_ci_qa_billing import (
    ReplacementAuthority,
    inspect_legacy_billing_day,
    reference_digest,
    sync_billing_day,
)
from cost_insight.sources.pub_ci_qa_billing_export import freeze_billing_day
from test_pub_ci_qa_billing import APPROVED_ACCOUNTS, scope, source_row


def _register_public_source(connection, billing_scope):
    connection.execute(text("INSERT INTO cost_sources VALUES(:v,:a,NULL,NULL,1,:table,"
        "'pub_ci_qa_usd_v1','2026-01-01','2026-12-01')"),
        {'v': billing_scope.vendor, 'a': billing_scope.account_id, 'table': billing_scope.table})


def _create_tcms_table(connection):
    connection.exec_driver_sql('CREATE TABLE resource_allocation(id INTEGER,vendor TEXT,account_id TEXT,'
        'vendor_tags_json TEXT,icost_owner_email TEXT,icost_service TEXT,icost_project TEXT,'
        'icost_service_exec_id TEXT,valid_from DATE,valid_to DATE)')


def _legacy_replacement_args(engine, frozen, run_id, authorization_id='approved', tcms=None):
    with engine.connect() as c:
        evidence = inspect_legacy_billing_day(c, frozen.scope)
        lookup = reference_digest(c, frozen.scope, tcms)
    args = {'owner': 'fixture', 'run_id': run_id, 'lookup_digest': lookup, 'enabled': True,
        'authority': ReplacementAuthority.local_fixture(frozen, authorization_id, legacy_snapshot=evidence)}
    if tcms is not None:
        args['tcms_allocation_table'] = tcms
    return evidence, args


@pytest.fixture
def watch_deletes(pub_engine, request):
    """Start observing at the call site, after intentional setup writes."""
    def watch():
        statements = []
        def observe(c, cur, sql, *unused):
            if sql.lstrip().upper().startswith('DELETE'):
                statements.append(sql)
        event.listen(pub_engine, 'before_cursor_execute', observe)
        request.addfinalizer(lambda: event.remove(pub_engine, 'before_cursor_execute', observe))
        return statements
    return watch


def test_disabled_and_unknown_revision_cannot_reach_database():
    frozen = freeze_billing_day(scope(), [source_row()])
    with pytest.raises(ValueError, match='opt-in'):
        sync_billing_day(None, frozen, owner='owner', run_id='run', lookup_digest='lookups')
    with pytest.raises(ValueError, match='authority'):
        sync_billing_day(None, frozen, owner='owner', run_id='run', lookup_digest='lookups', enabled=True)


def test_day_entrypoint_uses_real_attribution_and_serving_then_fences_old_run(pub_engine, watch_deletes):
    frozen = freeze_billing_day(scope(), [source_row()])
    authority = ReplacementAuthority.local_fixture(frozen, 'synthetic-full-day')
    with pub_engine.connect() as connection:
        lookups = reference_digest(connection, frozen.scope)
    args = {'owner': 'synthetic-owner', 'run_id': 'run-1', 'lookup_digest': lookups,
            'enabled': True, 'authority': authority}
    first = sync_billing_day(pub_engine, frozen, **args)
    assert first['stage'] == 'complete'
    assert sync_billing_day(pub_engine, frozen, **args) == first
    with pub_engine.connect() as c:
        row = c.execute(text('SELECT * FROM cost_attribution_daily')).mappings().one()
        assert row['source_summary_row_hash'] == frozen.summaries[0]['source_row_hash']
        assert row['attribution_status'] == 'unmatched'
        assert row['net_cost'] is None and row['effective_cost'] is None and row['credit_amount'] is None
        assert c.execute(text("SELECT COUNT(*) FROM cost_job_state WHERE last_status='pending'")).scalar() == 0
    changed = freeze_billing_day(scope(), [source_row(list_price_usd='2.125')])
    corrected = sync_billing_day(pub_engine, changed, owner='synthetic-owner', run_id='run-2',
        lookup_digest=lookups, enabled=True,
        authority=ReplacementAuthority.local_fixture(changed, 'authorized-correction',
                                                     predecessor=first['binding_digest']))
    deletes = watch_deletes()
    with pytest.raises(ValueError, match='predecessor|superseded'):
        sync_billing_day(pub_engine, frozen, **args)
    assert deletes == []
    assert corrected['input_digest'] != first['input_digest']


def test_public_input_stays_in_memory_not_sql_facts_state_or_logs(pub_engine, caplog):
    from cost_insight.sources.pub_ci_qa_billing_export import canonical_json

    marker = 'sensitive-source-only-marker'
    raw = source_row(source_ledger=marker, resource_daily_cost_key=marker * 200,
        original_note=marker, list_price='7.12345678901234567890123456789')
    frozen = freeze_billing_day(scope(), [raw])
    with pub_engine.connect() as c:
        for table in ('cost_bq_export_summary_daily', 'cost_unmatched_resource_daily'):
            assert 'source_payload_json' not in tuple(c.execute(text(f'SELECT * FROM {table}')).keys())
        lookup = reference_digest(c, frozen.scope)
    statements = []
    def observe(c, cur, sql, parameters, *unused):
        statements.append((sql, parameters))
    event.listen(pub_engine, 'before_cursor_execute', observe)
    try:
        args = {'owner': 'fixture', 'run_id': 'no-raw-input', 'lookup_digest': lookup,
            'enabled': True, 'authority': ReplacementAuthority.local_fixture(frozen, 'approved')}
        result = sync_billing_day(pub_engine, frozen, **args)
        # A retry must rebuild from the same caller-provided input, not stored raw rows.
        reloaded = freeze_billing_day(scope(), [raw])
        assert sync_billing_day(pub_engine, reloaded, **args) == result
        with pub_engine.connect() as c:
            stored = {table: [dict(row) for row in c.execute(text(f'SELECT * FROM {table}')).mappings()]
                for table in ('cost_bq_export_summary_daily', 'cost_unmatched_resource_daily',
                    'cost_attribution_daily', 'cost_resource_serving_daily',
                    'cost_resource_serving_publication', 'cost_job_state')}
    finally:
        event.remove(pub_engine, 'before_cursor_execute', observe)
    assert result['stage'] == 'complete'
    assert marker not in repr(statements) + canonical_json(stored) + repr(frozen) + caplog.text
    assert '7.12345678901234567890123456789' not in repr(statements) + canonical_json(stored)
    assert 'source_payload_json' not in repr(statements)
    assert stored['cost_bq_export_summary_daily'][0]['source_row_hash'] == frozen.summaries[0]['source_row_hash']
    assert stored['cost_attribution_daily'][0]['list_cost'] == pytest.approx(1.000000001)


@pytest.mark.parametrize('projection,field', [
    ('summaries', 'list_cost'), ('summaries', 'vendor_tags_json'),
    ('summaries', 'source_row_hash'), ('details', 'list_cost'), ('details', 'resource_id'),
])
def test_mutable_projection_is_rebuilt_before_any_database_access(projection, field):
    frozen = freeze_billing_day(scope(), [source_row()])
    getattr(frozen, projection)[0][field] *= 2
    with pytest.raises(ValueError, match='input or projection changed'):
        sync_billing_day(None, frozen, owner='fixture', run_id='tampered', lookup_digest='unused',
            enabled=True, authority=ReplacementAuthority.local_fixture(frozen, 'approved-input'))


def test_self_reported_digest_cannot_replace_this_attempts_input():
    from dataclasses import replace

    frozen = freeze_billing_day(scope(), [source_row()])
    for forged in (replace(frozen, input_digest='f' * 64), replace(frozen, _source_rows_json=())):
        with pytest.raises(ValueError, match='input or projection changed'):
            sync_billing_day(None, forged, owner='fixture', run_id='forged', lookup_digest='unused',
                enabled=True, authority=ReplacementAuthority.local_fixture(forged, 'self-reported'))


def test_stale_or_forged_split_frozen_day_fails_before_database():
    frozen = freeze_billing_day(scope('aws', '296171618728'), [
        source_row(provider='aws', account_id='296171618728', billing_account_id='')])
    object.__setattr__(frozen.scope, 'account_id', '946646677266')
    with pytest.raises(ValueError, match='legacy split'):
        sync_billing_day(None, frozen, owner='o', run_id='r', lookup_digest='l', enabled=True,
                         authority=ReplacementAuthority.local_fixture(frozen, 'fixture'))


def test_split_manifest_and_cli_reject_before_input_settings_or_database(tmp_path, monkeypatch):
    from cost_insight.jobs import cli
    from cost_insight.jobs.sync_pub_ci_qa_billing import sync_frozen_manifest

    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({'vendor': 'aws', 'account_id': '946646677266',
        'usage_date': '2026-12-11', 'billing_periods': ['2026-12-01'],
        'input_path': str(tmp_path / 'must-not-read.jsonl')}))
    with pytest.raises(ValueError, match='legacy split'):
        sync_frozen_manifest(None, manifest, enabled=True)
    def forbid_settings(**kwargs):
        pytest.fail('Rejected public CLI must not read settings or build an engine')
    monkeypatch.setattr(cli, 'get_settings', forbid_settings)
    with pytest.raises(ValueError, match='legacy split'):
        cli.main(['sync-pub-ci-qa-billing', '--vendor', 'aws', '--account-id', '946646677266',
                  '--usage-date', '2026-12-11', '--manifest', 'must-not-read.json',
                  '--enable-pub-billing'])


def test_pre_cutover_fails_before_database():
    from cost_insight.sources.pub_ci_qa_billing_export import BillingScope
    s=BillingScope('gcp','pingcap-testing-account',date(2026,11,30),(date(2026,11,1),))
    old=freeze_billing_day(s,[source_row(usage_date=s.usage_date,billing_period=s.billing_periods[0])])
    with pytest.raises(ValueError, match='before the cutover'):
        sync_billing_day(None,old,owner='o',run_id='r',lookup_digest='l',enabled=True,
            authority=ReplacementAuthority.local_fixture(old,'fixture'))


@pytest.mark.parametrize('legacy,phase', [
    pytest.param(False, phase, id=f'new-{phase}')
    for phase in ('summary', 'detail', 'queue', 'attribution', 'serving', 'publication')
] + [
    pytest.param(True, phase, id=f'legacy-{phase}')
    for phase in ('summary', 'detail', 'attribution', 'publication')
])
def test_actual_transaction_failure_is_atomic_and_same_frozen_input_recovers(pub_engine, legacy, phase):
    if legacy:
        _seed_legacy_day(pub_engine)
    frozen = freeze_billing_day(scope(), [source_row()])
    with pub_engine.connect() as c:
        evidence = inspect_legacy_billing_day(c, frozen.scope) if legacy else None
        lookup = reference_digest(c, frozen.scope)
    args = {'owner': 'fixture' if legacy else 'fault-owner',
        'run_id': 'old-partition-fault' if legacy else 'fault-run',
        'lookup_digest': lookup, 'enabled': True,
        'authority': ReplacementAuthority.local_fixture(
            frozen, 'approved' if legacy else 'fault-fixture', legacy_snapshot=evidence)}
    marker = {'summary': 'cost_bq_export_summary_daily', 'detail': 'cost_unmatched_resource_daily',
        'queue': "'pending'", 'attribution': 'cost_attribution_daily',
        'serving': 'cost_resource_serving_daily', 'publication': 'cost_resource_serving_publication'}[phase]
    message = 'synthetic legacy replacement failure' if legacy else 'synthetic database fault'
    triggered = []
    def fail(c, cur, sql, *unused):
        sql = sql.lower().strip()
        if not triggered and sql.startswith('insert') and marker in sql:
            triggered.append(True)
            raise RuntimeError(message)
    event.listen(pub_engine, 'after_cursor_execute', fail)
    try:
        with pytest.raises(RuntimeError, match=message):
            sync_billing_day(pub_engine, frozen, **args)
    finally:
        event.remove(pub_engine, 'after_cursor_execute', fail)
    assert triggered
    if legacy and phase in ('summary', 'detail'):
        assert _literal_legacy_evidence(pub_engine, frozen) == evidence
    with pub_engine.connect() as c:
        count = c.execute(text('SELECT COUNT(*) FROM cost_bq_export_summary_daily')).scalar_one()
        expected = evidence['tables']['cost_bq_export_summary_daily']['row_count'] if legacy else 0
        assert count == (expected if phase in ('summary', 'detail', 'queue') else 1)
        assert c.execute(text('SELECT COUNT(*) FROM cost_resource_serving_publication')).scalar_one() == 0
    result = sync_billing_day(pub_engine, frozen, **args)
    assert result['stage'] == 'complete'
    if legacy:
        assert result['legacy_snapshot'] == evidence
        assert sync_billing_day(pub_engine, frozen, **args) == result
        corrected = freeze_billing_day(scope(), [source_row(list_price_usd='2.125')])
        assert sync_billing_day(pub_engine, corrected, owner='fixture', run_id='l4-correction',
            lookup_digest=lookup, enabled=True, authority=ReplacementAuthority.local_fixture(
                corrected, 'correction', predecessor=result['binding_digest']))['stage'] == 'complete'


@pytest.mark.parametrize('damage', ['absent', 'null', 'empty', 'profile', 'binding', 'control'])
def test_same_input_resume_requires_intact_queue_ownership(pub_engine, watch_deletes, damage):
    frozen = freeze_billing_day(scope(), [source_row()])
    with pub_engine.connect() as c:
        lookup = reference_digest(c, frozen.scope)
    args = {'owner': 'fixture', 'run_id': 'queue-resume', 'lookup_digest': lookup, 'enabled': True,
        'authority': ReplacementAuthority.local_fixture(frozen, 'approved')}
    interrupted = []
    def interrupt(c, cur, sql, *unused):
        if sql.lstrip().upper().startswith('DELETE FROM COST_ATTRIBUTION_DAILY'):
            interrupted.append(True)
            raise RuntimeError('interrupt before attribution')
    event.listen(pub_engine, 'before_cursor_execute', interrupt)
    try:
        with pytest.raises(RuntimeError, match='interrupt before attribution'):
            sync_billing_day(pub_engine, frozen, **args)
    finally:
        event.remove(pub_engine, 'before_cursor_execute', interrupt)
    assert interrupted
    with pub_engine.begin() as c:
        pending = c.execute(text("SELECT job_name,watermark_json FROM cost_job_state WHERE "
            "job_name LIKE 'pub_billing:%' OR job_name LIKE 'daily_attribution:%'")).all()
        assert len(pending) == 2
        for name, raw in pending:
            watermark = json.loads(raw)
            key = 'generation' if name.startswith('daily_attribution:') else 'queue_stamp'
            assert watermark[key]
            if damage == 'absent':
                del watermark[key]
            elif damage in ('null', 'empty'):
                watermark[key] = None if damage == 'null' else ''
            elif name.startswith('daily_attribution:'):
                if damage == 'profile':
                    watermark['profile'] = 'legacy-profile'
                elif damage == 'binding':
                    watermark['binding_digest'] = 'f' * 64
            c.execute(text('UPDATE cost_job_state SET watermark_json=:wm WHERE job_name=:name'),
                {'name': name, 'wm': json.dumps(watermark)})
    def queue_snapshot():
        with pub_engine.connect() as c:
            return c.execute(text('SELECT job_name,watermark_json,last_status FROM cost_job_state '
                'ORDER BY job_name')).all()
    before = queue_snapshot()
    facts = _literal_legacy_evidence(pub_engine, frozen)
    deletes = watch_deletes()
    if damage == 'control':
        result = sync_billing_day(pub_engine, frozen, **args)
        assert result['stage'] == 'complete'
        assert sync_billing_day(pub_engine, frozen, **args) == result
    else:
        with pytest.raises(ValueError, match='queue'):
            sync_billing_day(pub_engine, frozen, **args)
        assert deletes == []
        assert queue_snapshot() == before
    assert _literal_legacy_evidence(pub_engine, frozen) == facts
    with pub_engine.connect() as c:
        for table in ('cost_attribution_daily', 'cost_resource_serving_daily', 'cost_resource_serving_publication'):
            assert c.execute(text(f'SELECT COUNT(*) FROM {table}')).scalar_one() == (1 if damage == 'control' else 0)
        queued = c.execute(text("SELECT COUNT(*) FROM cost_job_state WHERE job_name LIKE 'daily_attribution:%'"))
        assert queued.scalar_one() == (0 if damage == 'control' else 1)


def test_generic_legacy_writers_and_queue_cannot_overwrite_public_day(pub_engine):
    from cost_insight.jobs import daily_attribution
    from cost_insight.jobs.sync_gcp_billing_summary import replace_summary_partition_usage_dates
    with pytest.raises(ValueError, match='cutover'):
        replace_summary_partition_usage_dates(pub_engine,[],vendor='gcp',account_id='pingcap-testing-account',
            export_partition_date=date(2026,12,1),usage_start_date=date(2026,12,11),
            usage_end_date=date(2026,12,11),dry_run=False,batch_size=2)
    with pub_engine.begin() as c:
        daily_attribution.enqueue_days(c,'gcp','pingcap-testing-account',[date(2026,12,11)])
        c.execute(text("UPDATE cost_job_state SET watermark_json=:wm"),
                  {'wm':json.dumps({'generation':'fixed','profile':'pub_ci_qa_usd_v1'})})
    calls=[]
    assert daily_attribution.drain_days(pub_engine,'gcp','pingcap-testing-account',calls.append)==[date(2026,12,11)]
    assert calls==[]


def test_public_source_labels_win_over_tcms_fallback(pub_engine):
    from cost_insight.sources.pub_ci_qa_billing_export import BillingScope
    s=BillingScope('aws','296171618728',date(2026,12,11),(date(2026,12,1),))
    with pub_engine.begin() as c:
        _register_public_source(c, s)
        _create_tcms_table(c)
        c.exec_driver_sql("INSERT INTO resource_allocation VALUES(1,'aws','296171618728','{}',"
            "'fallback@fixture.invalid','fallback-service','fallback-project','fallback-exec',NULL,NULL)")
        c.exec_driver_sql("INSERT INTO roster_employees VALUES(900,'source@fixture.invalid','fixture-author','Fixture',9,10)")
    frozen=freeze_billing_day(s,[source_row(provider='aws',account_id=s.account_id,billing_account_id='',
        labels_json=json.dumps({'icost_owner_email':'source@fixture.invalid','icost_project':'source-project',
                               'icost_service':'source-service','icost_service_exec_id':'source-exec'}))])
    with pub_engine.connect() as c:lookup=reference_digest(c,s,'resource_allocation')
    result=sync_billing_day(pub_engine,frozen,owner='owner',run_id='labels',lookup_digest=lookup,
        authority=ReplacementAuthority.local_fixture(frozen,'fixture'),enabled=True,
        tcms_allocation_table='resource_allocation')
    assert result['stage']=='complete'
    with pub_engine.connect() as c:
        row=c.execute(text("SELECT owner,project,service,service_exec_id,employee_id FROM cost_attribution_daily")).one()
        assert tuple(row)==('source@fixture.invalid','source-project','source-service','source-exec','900')


def test_roster_pvc_and_missing_governance_owner_use_real_rules(pub_engine, watch_deletes):
    with pub_engine.begin() as c:
        c.exec_driver_sql("INSERT INTO roster_employees VALUES(900,'synthetic@fixture.invalid','synthetic-pvc','Fixture',9,10)")
        c.exec_driver_sql("INSERT INTO cost_kubernetes_pvc_pod_mapping VALUES('gcp','pingcap-testing-account','pvc-synthetic','pod-1','synthetic-pvc','fixture-org','fixture-repo')")
    frozen=freeze_billing_day(scope(),[source_row(labels_json='null',resource_name='pvc-synthetic',
        account_owner_email='governance@fixture.invalid',department_name='Governance')])
    with pub_engine.connect() as c:lookup=reference_digest(c,frozen.scope)
    args={'owner': 'owner', 'run_id': 'pvc', 'lookup_digest': lookup, 'enabled': True,
          'authority': ReplacementAuthority.local_fixture(frozen,'fixture')}
    assert sync_billing_day(pub_engine,frozen,**args)['stage']=='complete'
    with pub_engine.connect() as c:
        row=c.execute(text('SELECT attribution_source,employee_id,repo FROM cost_attribution_daily')).one()
        assert tuple(row)==('pvc_pod_github','900','fixture-repo')
    with pub_engine.begin() as c:c.exec_driver_sql("UPDATE roster_employees SET github_id='changed'")
    deletes = watch_deletes()
    with pytest.raises(ValueError,match='lookup input changed'):
        sync_billing_day(pub_engine,frozen,**args)
    assert deletes==[]


def test_manifest_and_cli_require_explicit_bound_scope(pub_engine, tmp_path):
    import hashlib
    from dataclasses import asdict

    from cost_insight.jobs import cli
    from cost_insight.jobs.sync_pub_ci_qa_billing import sync_frozen_manifest
    from cost_insight.sources.pub_ci_qa_billing_export import canonical_json

    with pytest.raises(ValueError, match='opt-in'):
        cli.main(['sync-pub-ci-qa-billing','--manifest','unused','--vendor','gcp',
                  '--account-id','pingcap-testing-account','--usage-date','2026-12-11'])
    frozen=freeze_billing_day(scope(),[source_row()])
    path=tmp_path/'source.jsonl'
    path.write_text(canonical_json(source_row())+'\n')
    with pub_engine.connect() as c:lookup=reference_digest(c,frozen.scope)
    manifest={'input_path':str(path),'input_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
        'vendor':'gcp','account_id':'pingcap-testing-account','usage_date':'2026-12-11',
        'billing_periods':['2026-12-01'],'complete_result':True,'owner':'fixture','run_id':'manifest',
        'lookup_digest':lookup,'authority':asdict(ReplacementAuthority.local_fixture(frozen,'fixture'))}
    manifest_path=tmp_path/'manifest.json'
    manifest_path.write_text(canonical_json(manifest))
    with pytest.raises(ValueError, match='CLI scope differs'):
        sync_frozen_manifest(None,manifest_path,enabled=True,expected_identity=('aws','bad','2026-12-11'))
    assert sync_frozen_manifest(pub_engine,manifest_path,enabled=True)['stage']=='complete'
    path.write_text(canonical_json(source_row(list_price_usd='3'))+'\n')
    with pytest.raises(ValueError,match='file digest changed'):
        sync_frozen_manifest(None,manifest_path,enabled=True)


@pytest.mark.parametrize('vendor,account', APPROVED_ACCOUNTS)
def test_each_public_replacement_preserves_7266_facts_history_registry_and_checkpoints(pub_engine, vendor, account):
    from cost_insight.common.config import AwsBillingSettings
    from cost_insight.jobs.cli import _resolve_aws_sources
    from cost_insight.sources.pub_ci_qa_billing_export import BillingScope

    s = BillingScope(vendor, account, date(2026, 12, 11), (date(2026, 12, 1),))
    tables = ('cost_sources', 'cost_bq_export_summary_daily', 'cost_unmatched_resource_daily',
              'cost_attribution_daily', 'cost_resource_serving_daily', 'cost_resource_serving_publication')
    with pub_engine.begin() as c:
        c.exec_driver_sql("INSERT INTO cost_sources VALUES('aws','946646677266',NULL,'legacy',1,"
            "'pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost',"
            "'aws_split_cost_v1','2026-08-01',NULL)")
        if (vendor, account) != ('gcp', 'pingcap-testing-account'):
            _register_public_source(c, s)
        _create_tcms_table(c)
        for table in tables[1:-1]:
            for day in ('2026-11-30', '2026-12-11'):
                c.execute(text(f"INSERT INTO {table}(vendor,account_id,usage_date,currency,"
                    "list_cost,effective_cost,credit_amount,net_cost) "
                    "VALUES('aws','946646677266',:day,'USD',12.5,10,-2.5,7.5)"), {'day': day})
        c.exec_driver_sql("INSERT INTO cost_resource_serving_publication(vendor,account_id,usage_date,"
            "basis_key,active_materialization_version,total_list_cost) "
            "VALUES('aws','946646677266','2026-12-11','native','legacy-v1',12.5)")
        for name, status in [('sync_aws_billing_summary:aws:946646677266', 'succeeded'),
                             ('daily_attribution:aws:946646677266:2026-12-11', 'pending')]:
            c.execute(text("INSERT INTO cost_job_state(job_name,watermark_json,last_status) VALUES(:n,:wm,:s)"),
                {'n': name, 's': status, 'wm': '{"account_id":"946646677266","generation":"old-stamp"}'})
    def legacy_snapshot():
        with pub_engine.connect() as c:
            result = {t: [tuple(row) for row in c.execute(text(
                f"SELECT * FROM {t} WHERE vendor='aws' AND account_id='946646677266'"))] for t in tables}
            result['cost_job_state'] = [tuple(row) for row in c.execute(text(
                "SELECT * FROM cost_job_state WHERE job_name LIKE '%946646677266%' ORDER BY job_name"))]
            return result
    old = legacy_snapshot()
    resolved = _resolve_aws_sources(pub_engine, settings=AwsBillingSettings())
    assert [(r.account_id, r.schema_version, r.billing_table) for r in resolved] == [
        ('946646677266', 'aws_split_cost_v1',
         'pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost')]
    raw = source_row(provider=vendor, account_id=account, billing_account_id='',
        tag_used_by='prod-us-west-2-f04' if account == '380838443567' else None)
    frozen = freeze_billing_day(s, [raw])
    tcms = 'resource_allocation' if vendor in ('aws', 'azure') else None
    with pub_engine.connect() as c:
        lookups = reference_digest(c, s, tcms)
    assert sync_billing_day(pub_engine, frozen, owner='fixture', run_id='mixed', lookup_digest=lookups,
        enabled=True, authority=ReplacementAuthority.local_fixture(frozen, 'fixture'),
        tcms_allocation_table=tcms)['stage'] == 'complete'
    assert legacy_snapshot() == old


def test_mixed_registry_legacy_import_reads_original_split_query_and_keeps_legacy_amounts(monkeypatch):
    from types import SimpleNamespace

    from google.cloud import bigquery

    from cost_insight.common.config import AwsBillingSettings
    from cost_insight.jobs.cli import _resolve_aws_sources
    from cost_insight.jobs.sync_aws_billing_summary import run_sync_aws_billing_summary
    from test_sync_aws_jobs import _sqlite_engine, _summary_row

    engine = _sqlite_engine()
    try:
        with engine.begin() as c:
            for vendor, account in APPROVED_ACCOUNTS:
                c.execute(text("INSERT INTO cost_sources(vendor,account_id,source_table,source_schema_version) "
                    "VALUES(:v,:a,:table,'pub_ci_qa_usd_v1')"), {'v': vendor, 'a': account,
                    'table': f'warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.{vendor}_resource_daily_cost'})
            c.exec_driver_sql("INSERT INTO cost_sources(vendor,account_id,source_table,source_schema_version,"
                "source_available_from) VALUES('aws','946646677266',"
                "'pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost',"
                "'aws_split_cost_v1','2026-08-01')")
        (legacy,) = _resolve_aws_sources(engine, settings=AwsBillingSettings())
        calls = []
        raw = {**_summary_row('2026-12-11'), 'export_partition_date': '2026-12-01',
               'source_allocation_scope': 'split_child', 'namespace': 'qa', 'workload_name': 'runner'}
        def query(sql, *, job_config):
            calls.append((sql, job_config))
            rows = [] if len(calls) == 1 else [raw]  # Real guardrail, then existing split summary query.
            return SimpleNamespace(result=lambda **kwargs: rows)
        monkeypatch.setattr(bigquery, 'Client', lambda **kwargs: SimpleNamespace(query=query))
        result = run_sync_aws_billing_summary(engine, settings=AwsBillingSettings(),
            account_id='946646677266', source=legacy, export_partition_start=date(2026, 12, 1),
            export_partition_end=date(2026, 12, 1), queue_attribution=True)
        assert result.rows_seen == result.rows_written == 1 and len(calls) == 2
        for sql, config in calls:
            assert 'pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost' in sql
            assert 'split_line_item' in sql and 'pub_ci_qa' not in sql and '.mart_cloud_cost.' not in sql
            assert next(p.value for p in config.query_parameters if p.name == 'account_id') == '946646677266'
        with engine.connect() as c:
            row = c.execute(text('SELECT source_schema_version,source_allocation_scope,list_cost,'
                'effective_cost,credit_amount,net_cost FROM cost_bq_export_summary_daily')).one()
            assert tuple(row) == ('aws_split_cost_v1', 'split_child', 10, 8, -1, 7)
            assert c.execute(text("SELECT COUNT(*) FROM cost_job_state WHERE job_name LIKE 'pub_billing:%'")).scalar_one() == 0
            assert c.execute(text("SELECT last_status FROM cost_job_state WHERE "
                "job_name='daily_attribution:aws:946646677266:2026-12-11'")).scalar_one() == 'pending'
    finally:
        engine.dispose()


@pytest.mark.parametrize('explicit', [False, True])
def test_invalid_sibling_cutover_does_not_block_legacy_route_but_bad_public_source_stays_fenced(pub_engine, watch_deletes, explicit):
    from cost_insight.common.config import AwsBillingSettings
    from cost_insight.jobs.billing_cutover import assert_legacy_scope
    from cost_insight.jobs.cli import _resolve_aws_sources
    from cost_insight.jobs.cost_sources import get_cost_source

    with pub_engine.begin() as c:
        c.exec_driver_sql("INSERT INTO cost_sources VALUES('aws','946646677266',NULL,'legacy',1,"
            "'pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost',"
            "'aws_split_cost_v1','2026-08-01',NULL)")
        c.exec_driver_sql("INSERT INTO cost_sources VALUES('aws','131464424160',NULL,'bad public',1,"
            "'warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.aws_resource_daily_cost',"
            "'pub_ci_qa_usd_v1','2026-01-01','0000-00-00')")
    args = {'account_id': '946646677266'} if explicit else {}
    resolved = _resolve_aws_sources(pub_engine, settings=AwsBillingSettings(), **args)
    assert [(s.account_id, s.schema_version, s.billing_table, s.available_from) for s in resolved] == [
        ('946646677266', 'aws_split_cost_v1',
         'pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost', date(2026, 8, 1))]
    with pytest.raises(ValueError, match='Public source requires'):
        _resolve_aws_sources(pub_engine, settings=AwsBillingSettings(), account_id='131464424160')
    with pub_engine.connect() as c:
        with pytest.raises(ValueError):
            get_cost_source(c, vendor='aws', account_id='131464424160')
        with pytest.raises(ValueError):
            assert_legacy_scope(c, 'aws', '131464424160', date(2026, 12, 11), date(2026, 12, 11))
    frozen = freeze_billing_day(scope('aws', '131464424160'), [
        source_row(provider='aws', account_id='131464424160', billing_account_id='')])
    deletes = watch_deletes()
    with pytest.raises(ValueError):
        sync_billing_day(pub_engine, frozen, owner='fixture', run_id='bad-cutover', lookup_digest='unused',
            enabled=True, authority=ReplacementAuthority.local_fixture(frozen, 'fixture'))
    assert deletes == []


def test_missing_billing_period_rejects_before_database():
    frozen=freeze_billing_day(scope(),[source_row()])
    authority=ReplacementAuthority(frozen.input_digest,(date(2026,12,1),date(2026,11,1)),
                                   'local-fixture','fixture',complete_day=True,local_test=True)
    with pytest.raises(ValueError,match='authority'):
        sync_billing_day(None,frozen,owner='fixture',run_id='missing-period',lookup_digest='unused',
            authority=authority,enabled=True)


def test_f04_mixed_old_scope_cannot_gain_account_delete_authority(pub_engine, watch_deletes):
    from cost_insight.sources.pub_ci_qa_billing_export import BillingScope
    s=BillingScope('aws','380838443567',date(2026,12,11),(date(2026,12,1),))
    with pub_engine.begin() as c:
        _register_public_source(c, s)
        _create_tcms_table(c)
    frozen=freeze_billing_day(s,[source_row(provider='aws',account_id=s.account_id,billing_account_id='',
        labels_json='{}',tag_used_by='prod-us-west-2-f04')])
    with pub_engine.connect() as c:lookup=reference_digest(c,s,'resource_allocation')
    first=sync_billing_day(pub_engine,frozen,owner='fixture',run_id='f04',lookup_digest=lookup,
        authority=ReplacementAuthority.local_fixture(frozen,'fixture'),enabled=True,tcms_allocation_table='resource_allocation')
    with pub_engine.begin() as c:
        c.execute(text('UPDATE cost_bq_export_summary_daily SET vendor_tags_json=:tags'),{'tags':'{"usedby":"other"}'})
    deletes = watch_deletes()
    with pytest.raises(ValueError,match='old F04 scope'):
        sync_billing_day(pub_engine,frozen,owner='fixture',run_id='f04-next',lookup_digest=lookup,
            authority=ReplacementAuthority.local_fixture(frozen,'fixture',predecessor=first['binding_digest']),
            enabled=True,tcms_allocation_table='resource_allocation')
    assert deletes==[]


def test_authorized_key_correction_and_deletion_preserve_siblings(pub_engine):
    rows=[source_row(resource_daily_cost_key='a'),
          source_row(resource_daily_cost_key='b',list_price_usd='0.5'),
          source_row(resource_daily_cost_key='c',list_price_usd='-0.25')]
    frozen=freeze_billing_day(scope(),rows)
    with pub_engine.begin() as c:
        c.exec_driver_sql("INSERT INTO cost_bq_export_summary_daily(vendor,account_id,export_partition_date,"
            "usage_date,source_row_hash,list_cost,currency) VALUES('tencent','100050658403','2026-12-01',"
            "'2026-12-11','untouched',65,'CNY')")
        lookup=reference_digest(c,frozen.scope)
    first=sync_billing_day(pub_engine,frozen,owner='fixture',run_id='keys',lookup_digest=lookup,
        authority=ReplacementAuthority.local_fixture(frozen,'fixture'),enabled=True)
    corrected=freeze_billing_day(scope(),[
        source_row(resource_daily_cost_key='a',list_price_usd='1.125000001'),
        source_row(resource_daily_cost_key='b-new',list_price_usd='0.5')])
    result=sync_billing_day(pub_engine,corrected,owner='fixture',run_id='keys-next',lookup_digest=lookup,
        authority=ReplacementAuthority.local_fixture(corrected,'fixture-correction',predecessor=first['binding_digest']),enabled=True)
    assert result['stage']=='complete'
    with pub_engine.connect() as c:
        hashes=set(c.execute(text("SELECT source_row_hash FROM cost_bq_export_summary_daily WHERE vendor='gcp'")).scalars())
        assert hashes=={r['source_row_hash'] for r in corrected.summaries}
        assert c.execute(text("SELECT list_cost FROM cost_bq_export_summary_daily WHERE source_row_hash='untouched'")).scalar_one()==65
        assert c.execute(text("SELECT COUNT(DISTINCT materialization_version) FROM cost_resource_serving_daily WHERE vendor='gcp'")).scalar_one()==1
    empty=freeze_billing_day(scope(),[])
    with pytest.raises(ValueError,match='authority'):
        sync_billing_day(pub_engine,empty,owner='fixture',run_id='empty',lookup_digest=lookup,
            authority=ReplacementAuthority.local_fixture(empty,'fixture'),enabled=True)


@pytest.mark.parametrize('legacy_name,watermark,blocked', [
    ('sync_aws_warehouse_daily', {'vendor':'gcp','accounts':['pingcap-testing-account'],
      'windows':[{'account_id':'pingcap-testing-account','start':'2026-12-10','end':'2026-12-12'}]}, True),
    ('sync_gcp_billing_summary:gcp:pingcap-testing-account', {'account_id':'pingcap-testing-account',
      'export_partition_start':'2026-12-01','export_partition_end':'2026-12-12'}, True),
    ('sync_azure_warehouse_daily', {'vendor':'gcp','accounts':['pingcap-testing-account'],
      'windows':[{'account_id':'pingcap-testing-account','start':'2026-12-01','end':'2026-12-10'}]}, False),
    ('utilization:synthetic', {'vendor':'gcp','account_id':'pingcap-testing-account'}, False),
])
def test_existing_legacy_owner_shapes_are_not_bypassed_or_over_broad(pub_engine,watch_deletes,legacy_name,watermark,blocked):
    frozen=freeze_billing_day(scope(),[source_row()])
    with pub_engine.begin() as c:
        c.execute(text("INSERT INTO cost_job_state(job_name,watermark_json,last_status) VALUES(:n,:w,'failed')"),
                  {'n':legacy_name,'w':json.dumps(watermark)})
        lookup=reference_digest(c,frozen.scope)
    args={'owner':'fixture','run_id':'legacy-fence','lookup_digest':lookup,'enabled':True,
          'authority':ReplacementAuthority.local_fixture(frozen,'fixture')}
    if blocked:
        deletes = watch_deletes()
        with pytest.raises(ValueError,match='legacy owner'):
            sync_billing_day(pub_engine,frozen,**args)
        assert deletes==[]
    else:
        assert sync_billing_day(pub_engine,frozen,**args)['stage']=='complete'
    with pub_engine.connect() as c:
        assert c.execute(text('SELECT last_status FROM cost_job_state WHERE job_name=:name'),{'name':legacy_name}).scalar_one()=='failed'


def test_concurrent_same_binding_cannot_reenter_writes_after_peer_completed(pub_engine):
    from contextlib import contextmanager

    frozen=freeze_billing_day(scope(),[source_row()])
    with pub_engine.connect() as c:lookup=reference_digest(c,frozen.scope)
    args={'owner':'fixture','run_id':'same-binding-race','lookup_digest':lookup,'enabled':True,
          'authority':ReplacementAuthority.local_fixture(frozen,'fixture')}
    peer=[]
    class PeerCompletes:
        def __getattr__(self,name):return getattr(pub_engine,name)
        @contextmanager
        def begin(self):
            started=[]
            with pub_engine.begin() as c:
                def observe(c,cur,sql,params,*unused):
                    values=params.values() if isinstance(params,dict) else params
                    if sql.lower().lstrip().startswith('insert') and 'cost_job_state' in sql.lower() and any(
                        isinstance(v,str) and v.startswith('refresh_cost_attribution_from_summary:') for v in values
                    ):started.append(True)
                event.listen(c,'after_cursor_execute',observe)
                try:yield c
                finally:event.remove(c,'after_cursor_execute',observe)
            if started and not peer:
                peer.append(True)
                assert sync_billing_day(pub_engine,frozen,**args)['stage']=='complete'
    with pytest.raises(ValueError,match='already complete'):
        sync_billing_day(PeerCompletes(),frozen,**args)
    assert peer
    assert sync_billing_day(pub_engine,frozen,**args)['stage']=='complete'
    with pub_engine.connect() as c:
        assert c.execute(text("SELECT last_status FROM cost_job_state WHERE job_name LIKE 'refresh_cost_attribution_from_summary:%'")).scalar_one()=='succeeded'
        assert c.execute(text('SELECT COUNT(*) FROM cost_resource_serving_publication')).scalar_one()==1
        assert c.execute(text("SELECT COUNT(*) FROM cost_job_state WHERE last_status='pending'")).scalar_one()==0


@pytest.mark.parametrize('revision', ['unknown','no_data_unknown',' ',None,'local-fixture'])
def test_unknown_or_fixture_revision_is_not_production_authority(revision):
    with pytest.raises(ValueError,match='known revision'):
        ReplacementAuthority('x'*64,(date(2026,12,1),),revision,'fixture',complete_day=True)


def test_pre_cutover_legacy_cleanup_cannot_delete_published_public_unknown_dimensions(pub_engine):
    from cost_insight.jobs.sync_gcp_billing_summary import (
        _normalize_summary_row,
        write_summary_rows,
    )

    frozen=freeze_billing_day(scope(),[source_row(service=None,service_code=None,sku=None,sku_description=None)])
    with pub_engine.connect() as c:lookup=reference_digest(c,frozen.scope)
    sync_billing_day(pub_engine,frozen,owner='fixture',run_id='cross-cutover-cleanup',lookup_digest=lookup,
        enabled=True,authority=ReplacementAuthority.local_fixture(frozen,'fixture'))
    legacy=_normalize_summary_row({'vendor':'gcp','account_id':'pingcap-testing-account',
        'export_partition_date':date(2026,12,1),'usage_date':date(2026,11,30),
        'service_name':'Legacy compute','sku_name':'Legacy CPU','currency':'USD','list_cost':'2'})
    write_summary_rows(pub_engine,[legacy],dry_run=False)
    with pub_engine.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM cost_bq_export_summary_daily WHERE source_schema_version='pub_ci_qa_usd_v1'")).scalar_one()==1
        assert c.execute(text('SELECT COUNT(*) FROM cost_resource_serving_publication')).scalar_one()==1
        assert c.execute(text("SELECT list_cost FROM cost_bq_export_summary_daily WHERE usage_date='2026-11-30'")).scalar_one()==2


@pytest.mark.parametrize('status', ['failed','running'])
@pytest.mark.parametrize('overlap', [True, False])
def test_actual_f04_warehouse_owner_key_is_fenced_without_reset(pub_engine,watch_deletes,status,overlap):
    s=scope('aws','380838443567')
    with pub_engine.begin() as c:
        _register_public_source(c, s)
        _create_tcms_table(c)
        wm={'vendor':'aws','accounts':[s.account_id],'source_profile':'aws_tidb_cloud_f04_v1',
            'windows':[{'account_id':s.account_id,'start':'2026-12-01',
                        'end':'2026-12-12' if overlap else '2026-12-10'}]}
        c.execute(text('INSERT INTO cost_job_state(job_name,watermark_json,last_status) VALUES(:n,:w,:s)'),
            {'n':'sync_aws_f04_warehouse_daily','w':json.dumps(wm),'s':status})
        for unrelated in ('utilization:synthetic','sync-gcs-cache-last-seen'):
            c.execute(text("INSERT INTO cost_job_state(job_name,watermark_json,last_status) VALUES(:n,:w,'failed')"),
                      {'n':unrelated,'w':json.dumps({'vendor':'aws','account_id':s.account_id})})
        lookup=reference_digest(c,s,'resource_allocation')
    frozen=freeze_billing_day(s,[source_row(provider='aws',account_id=s.account_id,
        billing_account_id='',labels_json='{}',tag_used_by='prod-us-west-2-f04')])
    args={'owner':'fixture','run_id':'f04-owner','lookup_digest':lookup,'enabled':True,
        'authority':ReplacementAuthority.local_fixture(frozen,'fixture'),'tcms_allocation_table':'resource_allocation'}
    deletes = watch_deletes()
    if overlap:
        with pytest.raises(ValueError,match='legacy owner'):
            sync_billing_day(pub_engine,frozen,**args)
        assert deletes==[]
    else:
        assert sync_billing_day(pub_engine,frozen,**args)['stage']=='complete'
    with pub_engine.connect() as c:
        assert c.execute(text("SELECT last_status FROM cost_job_state WHERE job_name='sync_aws_f04_warehouse_daily'")).scalar_one()==status


def _seed_legacy_day(engine, *, vendor='gcp', account='pingcap-testing-account',
                     day='2026-12-11', partitions=('2026-12-11', '2026-12-13'),
                     schema=None, details=True):
    """Use the real legacy normalizers/identities, never relabel L4 rows as old."""
    from cost_insight.jobs.sync_gcp_billing_summary import (
        _normalize_summary_row,
        _write_summary_rows,
    )
    from cost_insight.jobs.sync_gcp_unmatched_resources import (
        _normalize_resource_row,
        _write_unmatched_resource_rows,
    )

    with engine.begin() as c:
        # Model the real sequence: old writers first, explicit registry activation later.
        c.execute(text('UPDATE cost_sources SET source_schema_version=NULL '
                       'WHERE vendor=:v AND account_id=:a'), {'v': vendor, 'a': account})
        for partition in partitions:
            raw = {'vendor': vendor, 'account_id': account, 'usage_date': day,
                   'export_partition_date': partition, 'service_name': 'Legacy compute',
                   'sku_name': 'Legacy CPU', 'resource_name': 'legacy-vm', 'currency': 'USD',
                   'list_cost': '3', 'effective_cost': '2', 'credit_amount': '-0.5', 'net_cost': '1.5',
                   'source_schema_version': schema}
            if schema == 'gke_cost_allocation_v1':
                raw.update(source_allocation_scope='gke_direct', namespace='legacy-ns',
                           workload_name='legacy-workload', kubernetes_cost_class='direct')
            if account == '380838443567':
                raw.update(vendor_tags_json={'usedby': 'prod-us-west-2-f04'},
                           summary_vendor_tags_json={'usedby': 'prod-us-west-2-f04'})
            summary = _normalize_summary_row(raw)
            _write_summary_rows(c, [summary], cleanup_superseded=False)
            if details:
                detail = _normalize_resource_row({**raw, 'summary_resource_name': 'legacy-vm'})
                _write_unmatched_resource_rows(c, [detail], target_table='cost_unmatched_resource_daily')
        c.execute(text("UPDATE cost_sources SET source_schema_version='pub_ci_qa_usd_v1' "
                       'WHERE vendor=:v AND account_id=:a'), {'v': vendor, 'a': account})


def _literal_legacy_evidence(engine, frozen):
    """Independent small-fixture expectation for the read-only evidence format."""
    import hashlib

    from cost_insight.sources.pub_ci_qa_billing_export import canonical_json

    result = {'vendor': frozen.scope.vendor, 'account_id': frozen.scope.account_id,
              'usage_date': frozen.scope.usage_date.isoformat(), 'tables': {}}
    with engine.connect() as c:
        for table in ('cost_bq_export_summary_daily', 'cost_unmatched_resource_daily'):
            rows = [dict(row) for row in c.execute(text(f'SELECT * FROM {table} WHERE '
                'vendor=:vendor AND account_id=:account_id AND usage_date=:usage_date'), result).mappings()]
            result['tables'][table] = {
                'partitions': sorted({row['export_partition_date'] for row in rows}),
                'row_count': len(rows),
                'row_digest': hashlib.sha256(canonical_json(sorted(
                    hashlib.sha256(canonical_json(row).encode()).hexdigest() for row in rows)).encode()).hexdigest(),
            }
    return result


def test_legacy_export_days_are_independent_of_new_monthly_period_in_manifest(pub_engine, tmp_path):
    import hashlib
    from dataclasses import asdict

    from cost_insight.jobs.sync_pub_ci_qa_billing import sync_frozen_manifest
    from cost_insight.sources.pub_ci_qa_billing_export import canonical_json

    _seed_legacy_day(pub_engine)
    frozen = freeze_billing_day(scope(), [source_row()])
    evidence = _literal_legacy_evidence(pub_engine, frozen)
    assert evidence['tables']['cost_bq_export_summary_daily']['partitions'] == ['2026-12-11', '2026-12-13']
    path = tmp_path / 'source.jsonl'
    path.write_text(canonical_json(source_row()) + '\n')
    with pub_engine.connect() as c:
        lookup = reference_digest(c, frozen.scope)
    authority = {**asdict(ReplacementAuthority.local_fixture(frozen, 'approved-old-snapshot')),
                 'legacy_snapshot': evidence}
    manifest = {'input_path': str(path), 'input_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
        'vendor': 'gcp', 'account_id': 'pingcap-testing-account', 'usage_date': '2026-12-11',
        'billing_periods': ['2026-12-01'], 'complete_result': True, 'owner': 'fixture',
        'run_id': 'legacy-export-days', 'lookup_digest': lookup, 'authority': authority}
    manifest_path = tmp_path / 'manifest.json'
    manifest_path.write_text(canonical_json(manifest))
    result = sync_frozen_manifest(pub_engine, manifest_path, enabled=True)
    assert result['stage'] == 'complete'
    assert result['legacy_snapshot'] == evidence
    assert sync_frozen_manifest(pub_engine, manifest_path, enabled=True) == result
    with pub_engine.connect() as c:
        for table in ('cost_bq_export_summary_daily', 'cost_unmatched_resource_daily'):
            assert c.execute(text(f'SELECT DISTINCT export_partition_date FROM {table}')).scalars().all() == ['2026-12-01']


@pytest.mark.parametrize('vendor,account,schema,partitions,details', [
    ('gcp', 'pingcap-testing-account', 'gke_cost_allocation_v1', ('2026-12-11', '2026-12-13'), True),
    ('gcp', 'pingcap-testing-account', None, ('2026-12-01',), True),
    ('alibaba', '5028760335873601', None, ('2026-12-08', '2026-12-12'), False),
])
def test_real_legacy_shapes_are_bound_without_a_detail_profile_column(
        pub_engine, vendor, account, schema, partitions, details):
    s = scope(vendor, account)
    if vendor != 'gcp':
        with pub_engine.begin() as c:
            _register_public_source(c, s)
    _seed_legacy_day(pub_engine, vendor=vendor, account=account, schema=schema,
                     partitions=partitions, details=details)
    frozen = freeze_billing_day(s, [source_row(provider=vendor, account_id=account, billing_account_id='')])
    with pub_engine.connect() as c:
        columns = set(c.execute(text('SELECT * FROM cost_unmatched_resource_daily')).keys())
        assert 'source_schema_version' not in columns
        evidence = inspect_legacy_billing_day(c, s)
        lookup = reference_digest(c, s)
    assert evidence == _literal_legacy_evidence(pub_engine, frozen)
    args = {'owner': 'fixture', 'run_id': 'real-old-shapes', 'lookup_digest': lookup, 'enabled': True,
            'authority': ReplacementAuthority.local_fixture(frozen, 'approved', legacy_snapshot=evidence)}
    assert sync_billing_day(pub_engine, frozen, **args)['stage'] == 'complete'


def test_legacy_inspection_is_select_only_and_binds_tables_separately(pub_engine):
    _seed_legacy_day(pub_engine, partitions=('2026-12-01', '2026-12-11', '2026-12-13'))
    with pub_engine.begin() as c:
        c.exec_driver_sql("DELETE FROM cost_unmatched_resource_daily WHERE export_partition_date<>'2026-12-01'")
    frozen = freeze_billing_day(scope(), [source_row()])
    statements = []
    def observe(c, cur, sql, *unused):
        statements.append(sql)
    event.listen(pub_engine, 'before_cursor_execute', observe)
    with pub_engine.connect() as c:
        evidence = inspect_legacy_billing_day(c, frozen.scope)
        lookup = reference_digest(c, frozen.scope)
    event.remove(pub_engine, 'before_cursor_execute', observe)
    assert statements and all(sql.lstrip().upper().startswith('SELECT') for sql in statements)
    assert evidence['tables']['cost_bq_export_summary_daily']['partitions'] == ['2026-12-01', '2026-12-11', '2026-12-13']
    assert evidence['tables']['cost_unmatched_resource_daily']['partitions'] == ['2026-12-01']
    assert sync_billing_day(pub_engine, frozen, owner='fixture', run_id='separate-old-tables',
        lookup_digest=lookup, enabled=True, authority=ReplacementAuthority.local_fixture(
            frozen, 'approved', legacy_snapshot=evidence))['stage'] == 'complete'


@pytest.mark.parametrize('change', [
    'missing-summary-partition', 'missing-detail-partition', 'missing-table',
    'summary-digest', 'detail-digest', 'summary-count', 'detail-count',
    'wrong-account', 'wrong-day', 'wrong-vendor', 'new-partition',
    'summary-amount', 'summary-timestamp', 'detail-amount', 'detail-resource',
    'unknown-source', 'mixed-public', 'unknown-lineage', 'summary-labels',
])
def test_legacy_snapshot_omission_drift_and_unknown_ownership_do_zero_deletes(pub_engine, watch_deletes, change):
    _seed_legacy_day(pub_engine)
    frozen = freeze_billing_day(scope(), [source_row()])
    with pub_engine.connect() as c:
        evidence = inspect_legacy_billing_day(c, frozen.scope)
        lookup = reference_digest(c, frozen.scope)
    summary = evidence['tables']['cost_bq_export_summary_daily']
    detail = evidence['tables']['cost_unmatched_resource_daily']
    if change == 'missing-summary-partition':
        summary['partitions'].pop()
    elif change == 'missing-detail-partition':
        detail['partitions'].pop()
    elif change == 'missing-table':
        del evidence['tables']['cost_unmatched_resource_daily']
    elif change.endswith('-digest'):
        (summary if change.startswith('summary') else detail)['row_digest'] = '0' * 64
    elif change.endswith('-count'):
        (summary if change.startswith('summary') else detail)['row_count'] -= 1
    elif change == 'wrong-account':
        evidence['account_id'] = 'qa-infra-dev'
    elif change == 'wrong-day':
        evidence['usage_date'] = '2026-12-12'
    elif change == 'wrong-vendor':
        evidence['vendor'] = 'aws'
    elif change == 'new-partition':
        _seed_legacy_day(pub_engine, partitions=('2026-12-14',))
    else:
        sql = {
            'summary-amount': 'UPDATE cost_bq_export_summary_daily SET net_cost=999',
            'summary-timestamp': "UPDATE cost_bq_export_summary_daily SET updated_at='2026-12-15 01:02:03'",
            'detail-amount': 'UPDATE cost_unmatched_resource_daily SET list_cost=999',
            'detail-resource': "UPDATE cost_unmatched_resource_daily SET resource_name='changed-resource'",
            'unknown-source': "UPDATE cost_bq_export_summary_daily SET source_schema_version='unknown-v1'",
            'mixed-public': "UPDATE cost_bq_export_summary_daily SET source_schema_version='pub_ci_qa_usd_v1' WHERE id=1",
            'unknown-lineage': "UPDATE cost_unmatched_resource_daily SET source_summary_row_hash='unowned'",
            'summary-labels': "UPDATE cost_bq_export_summary_daily SET vendor_tags_json='{\"old\":\"changed\"}'",
        }[change]
        with pub_engine.begin() as c:
            c.exec_driver_sql(sql)
    before = _literal_legacy_evidence(pub_engine, frozen)
    deletes = watch_deletes()
    with pytest.raises(ValueError, match='legacy|ownership'):
        sync_billing_day(pub_engine, frozen, owner='fixture', run_id='must-not-delete',
            lookup_digest=lookup, enabled=True, authority=ReplacementAuthority.local_fixture(
                frozen, 'approved-before-drift', legacy_snapshot=evidence))
    assert deletes == []
    assert _literal_legacy_evidence(pub_engine, frozen) == before


@pytest.mark.parametrize('partitions', [('2026-12-01',), ('2026-12-11', '2026-12-13')])
def test_nonempty_legacy_day_never_auto_authorizes_without_a_snapshot(pub_engine, watch_deletes, partitions):
    _seed_legacy_day(pub_engine, partitions=partitions)
    frozen = freeze_billing_day(scope(), [source_row()])
    with pub_engine.connect() as c:
        lookup = reference_digest(c, frozen.scope)
    deletes = watch_deletes()
    with pytest.raises(ValueError, match='snapshot authority'):
        sync_billing_day(pub_engine, frozen, owner='fixture', run_id='no-legacy-authority',
            lookup_digest=lookup, enabled=True,
            authority=ReplacementAuthority.local_fixture(frozen, 'new-input-only'))
    assert deletes == []


@pytest.mark.parametrize('orphan,basis', [
    ('cost_attribution_daily', None),
    *[('cost_resource_serving_daily', basis) for basis in
      (None, 'native', 'amortized', 'zz_future_basis')],
    *[('cost_resource_serving_publication', basis) for basis in
      (None, 'native', 'amortized')],
])
def test_no_old_facts_does_not_hide_orphan_outputs(pub_engine, watch_deletes, orphan, basis):
    frozen = freeze_billing_day(scope(), [source_row()])
    with pub_engine.begin() as c:
        evidence = inspect_legacy_billing_day(c, frozen.scope)
        assert all(t['row_count'] == 0 and t['partitions'] == [] for t in evidence['tables'].values())
        lookup = reference_digest(c, frozen.scope)
        columns, values = ('', '') if orphan == 'cost_attribution_daily' else (',basis_key', ',:basis')
        c.execute(text(f'INSERT INTO {orphan}(vendor,account_id,usage_date{columns}) '
                       f'VALUES(:v,:a,:d{values})'),
            {'v': 'gcp', 'a': 'pingcap-testing-account', 'd': '2026-12-11', 'basis': basis})
        c.exec_driver_sql("INSERT INTO cost_resource_serving_daily "
                         "(vendor,account_id,usage_date,basis_key) "
                         "VALUES('gcp','other-account','2026-12-11','native')")
    deletes = watch_deletes()
    for snapshot in (None, evidence):
        with pytest.raises(ValueError, match='Orphan'):
            sync_billing_day(pub_engine, frozen, owner='fixture', run_id='orphan-day',
                lookup_digest=lookup, enabled=True, authority=ReplacementAuthority.local_fixture(
                    frozen, 'input-approval', legacy_snapshot=snapshot))
    assert deletes == []


def test_empty_legacy_day_uses_index_when_serving_basis_domain_is_native(pub_engine):
    with pub_engine.begin() as c:
        c.exec_driver_sql('CREATE INDEX idx_resource_serving_owner_date '
                         'ON cost_resource_serving_daily '
                         '(basis_key,vendor,account_id,owner_key,usage_date)')
        c.exec_driver_sql("INSERT INTO cost_resource_serving_daily "
                         "(vendor,account_id,usage_date,basis_key) "
                         "VALUES('gcp','other-account','2026-12-11','native')")
    statements = []

    def observe(c, cur, sql, parameters, *unused):
        if sql.startswith('SELECT') and 'FROM cost_resource_serving_daily' in sql:
            statements.append((sql, parameters))

    event.listen(pub_engine, 'before_cursor_execute', observe)
    try:
        with pub_engine.connect() as c:
            evidence = inspect_legacy_billing_day(c, scope())
            assert all(t['row_count'] == 0 for t in evidence['tables'].values())
            sql, parameters = next((sql, params) for sql, params in statements
                                   if sql.startswith('SELECT 1'))
            assert "basis_key='native'" in sql
            plan = c.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, parameters).all()
            assert any('SEARCH cost_resource_serving_daily USING COVERING INDEX '
                       'idx_resource_serving_owner_date' in row[3] for row in plan)
            endpoints = [sql for sql, _ in statements if sql.startswith('SELECT basis_key')]
            assert len(endpoints) == 2
            assert any('ORDER BY basis_key ASC LIMIT 1' in sql for sql in endpoints)
            assert any('ORDER BY basis_key DESC LIMIT 1' in sql for sql in endpoints)
    finally:
        event.remove(pub_engine, 'before_cursor_execute', observe)


@pytest.mark.parametrize('edges', [
    ('native', 'native'), ('amortized', 'native'), (None, 'native'), (None, None),
])
def test_mysql_empty_day_only_locks_the_requested_account_day(edges):
    from unittest.mock import Mock

    from cost_insight.jobs.sync_pub_ci_qa_billing import _stored_billing_rows

    connection = Mock()
    connection.dialect.name = 'mysql'
    endpoints = iter(edges)
    statements = []

    def execute(statement, parameters=None):
        sql = str(statement)
        statements.append((sql, parameters))
        result = Mock()
        result.mappings.return_value = []
        result.first.return_value = None
        if sql.startswith('SELECT basis_key'):
            result.scalar_one_or_none.return_value = next(endpoints)
        elif sql.startswith('SELECT group_id'):
            result.scalar_one_or_none.return_value = None
        return result

    connection.execute.side_effect = execute
    _stored_billing_rows(connection, scope(), for_update=True)
    probes = [sql for sql, _ in statements if sql.startswith('SELECT basis_key')]
    assert probes == [
        'SELECT basis_key FROM cost_resource_serving_daily '
        'FORCE INDEX(idx_resource_serving_owner_date) '
        f'ORDER BY basis_key {order} LIMIT 1' for order in ('ASC', 'DESC')
    ]
    checks = [(sql, params) for sql, params in statements if sql.startswith('SELECT 1')]
    assert len(checks) == 3
    for sql, params in checks:
        assert all(part in sql for part in (
            'vendor=:vendor', 'account_id=:account_id', 'usage_date=:usage_date'))
        assert sql.endswith('LIMIT 1 FOR UPDATE')
        assert params == {'vendor': 'gcp', 'account_id': 'pingcap-testing-account',
                          'usage_date': date(2026, 12, 11)}
    serving = next(sql for sql, _ in checks if 'FROM cost_resource_serving_daily' in sql)
    assert ("basis_key='native'" in serving) == (edges == ('native', 'native'))
    seeks = [sql for sql, _ in statements if sql.startswith('SELECT group_id')]
    assert len(seeks) == int(edges == ('native', 'native'))
    assert all('FOR UPDATE' not in sql for sql in seeks)


@pytest.mark.parametrize('basis', [None, 'amortized', 'zz_future_basis'])
@pytest.mark.parametrize('other', ['vendor', 'account_id', 'usage_date'])
def test_other_window_basis_never_rejects_this_empty_day(pub_engine, basis, other):
    frozen = freeze_billing_day(scope(), [source_row()])
    unrelated = {'vendor': 'gcp', 'account_id': 'pingcap-testing-account',
                 'usage_date': '2026-12-11', 'basis': basis}
    unrelated[other] = '2026-12-10' if other == 'usage_date' else 'other'
    with pub_engine.begin() as c:
        c.execute(text('INSERT INTO cost_resource_serving_daily '
                       '(vendor,account_id,usage_date,basis_key) '
                       'VALUES(:vendor,:account_id,:usage_date,:basis)'), unrelated)
        c.exec_driver_sql("INSERT INTO cost_resource_serving_daily "
                         "(vendor,account_id,usage_date,basis_key) "
                         "VALUES('gcp','native-other-account','2026-12-11','native')")
    statements = []

    def observe(c, cur, sql, *unused):
        if sql.startswith('SELECT 1 FROM cost_resource_serving_daily'):
            statements.append(sql)

    event.listen(pub_engine, 'before_cursor_execute', observe)
    try:
        evidence, args = _legacy_replacement_args(pub_engine, frozen, 'unrelated-basis')
        assert all(t['row_count'] == 0 for t in evidence['tables'].values())
        assert statements and all('basis_key=' not in sql for sql in statements)
        assert sync_billing_day(pub_engine, frozen, **args)['stage'] == 'complete'
    finally:
        event.remove(pub_engine, 'before_cursor_execute', observe)


def test_empty_serving_domain_keeps_original_orphan_query(pub_engine):
    statements = []

    def observe(c, cur, sql, *unused):
        if sql.startswith('SELECT 1 FROM cost_resource_serving_daily'):
            statements.append(sql)

    event.listen(pub_engine, 'before_cursor_execute', observe)
    try:
        with pub_engine.connect() as c:
            inspect_legacy_billing_day(c, scope())
        assert len(statements) == 1 and 'basis_key=' not in statements[0]
    finally:
        event.remove(pub_engine, 'before_cursor_execute', observe)


@pytest.mark.parametrize('arrived', [False, True])
def test_explicit_empty_old_snapshot_is_bound_and_rejects_arriving_facts(pub_engine, watch_deletes, arrived):
    frozen = freeze_billing_day(scope(), [source_row()])
    evidence, args = _legacy_replacement_args(pub_engine, frozen, 'empty-old-snapshot', 'empty-proof')
    if arrived:
        _seed_legacy_day(pub_engine, partitions=('2026-12-01',))
    if arrived:
        deletes = watch_deletes()
        with pytest.raises(ValueError, match='snapshot changed'):
            sync_billing_day(pub_engine, frozen, **args)
        assert deletes == []
    else:
        result = sync_billing_day(pub_engine, frozen, **args)
        assert result['stage'] == 'complete' and result['legacy_snapshot'] == evidence


@pytest.mark.parametrize('loss', ['state', 'period', 'legacy-snapshot-on-correction'])
def test_l4_predecessor_period_and_state_protection_survive_legacy_fix(pub_engine, watch_deletes, loss):
    from cost_insight.sources.pub_ci_qa_billing_export import BillingScope

    s = BillingScope('gcp', 'pingcap-testing-account', date(2026, 12, 11),
                     (date(2026, 11, 1), date(2026, 12, 1)))
    frozen = freeze_billing_day(s, [source_row(billing_period=date(2026, 11, 1)),
        source_row(resource_daily_cost_key='december', billing_period=date(2026, 12, 1))])
    with pub_engine.connect() as c:
        lookup = reference_digest(c, s)
    first = sync_billing_day(pub_engine, frozen, owner='fixture', run_id='multi-period',
        lookup_digest=lookup, enabled=True, authority=ReplacementAuthority.local_fixture(frozen, 'approved'))
    if loss == 'state':
        with pub_engine.begin() as c:
            c.exec_driver_sql("DELETE FROM cost_job_state WHERE job_name LIKE 'pub_billing:%'")
    corrected = freeze_billing_day(scope(), [source_row()]) if loss == 'period' else frozen
    predecessor = None if loss == 'state' else first['binding_digest']
    snapshot = {} if loss == 'legacy-snapshot-on-correction' else None
    deletes = watch_deletes()
    with pytest.raises(ValueError, match='mixed|billing period|predecessor'):
        sync_billing_day(pub_engine, corrected, owner='fixture', run_id='invalid-correction',
            lookup_digest=lookup, enabled=True, authority=ReplacementAuthority.local_fixture(
                corrected, 'correction', predecessor=predecessor, legacy_snapshot=snapshot))
    assert deletes == []


def test_lost_source_commit_ack_resumes_the_original_legacy_manifest_without_deleting_twice(pub_engine, watch_deletes):
    from contextlib import contextmanager

    _seed_legacy_day(pub_engine)
    frozen = freeze_billing_day(scope(), [source_row()])
    evidence, args = _legacy_replacement_args(pub_engine, frozen, 'unknown-commit')
    class LostAck:
        def __getattr__(self, name):
            return getattr(pub_engine, name)
        @contextmanager
        def begin(self):
            with pub_engine.begin() as c:
                yield c
            raise RuntimeError('synthetic COMMIT acknowledgement lost')
    with pytest.raises(RuntimeError, match='acknowledgement lost'):
        sync_billing_day(LostAck(), frozen, **args)
    with pub_engine.connect() as c:
        wm = json.loads(c.execute(text("SELECT watermark_json FROM cost_job_state WHERE job_name LIKE 'pub_billing:%'")).scalar_one())
        assert wm['stage'] == 'pending' and wm['legacy_snapshot'] == evidence
    deletes = watch_deletes()
    assert sync_billing_day(pub_engine, frozen, **args)['stage'] == 'complete'
    assert not any('cost_bq_export_summary_daily' in sql or 'cost_unmatched_resource_daily' in sql for sql in deletes)


@pytest.mark.parametrize('mixed', [False, True])
def test_real_legacy_f04_snapshot_keeps_tag_and_lineage_boundary(pub_engine, watch_deletes, mixed):
    s = scope('aws', '380838443567')
    with pub_engine.begin() as c:
        _register_public_source(c, s)
        _create_tcms_table(c)
    _seed_legacy_day(pub_engine, vendor='aws', account=s.account_id, partitions=('2026-12-01',))
    if mixed:
        with pub_engine.begin() as c:
            c.exec_driver_sql("UPDATE cost_bq_export_summary_daily SET vendor_tags_json='{}'")
    frozen = freeze_billing_day(s, [source_row(provider='aws', account_id=s.account_id,
        billing_account_id='', labels_json='{}', tag_used_by='prod-us-west-2-f04')])
    _, args = _legacy_replacement_args(pub_engine, frozen, 'old-f04', tcms='resource_allocation')
    if mixed:
        deletes = watch_deletes()
        with pytest.raises(ValueError, match='old F04 scope'):
            sync_billing_day(pub_engine, frozen, **args)
        assert deletes == []
    else:
        assert sync_billing_day(pub_engine, frozen, **args)['stage'] == 'complete'


def test_bound_old_replacement_preserves_adjacent_days_and_accounts(pub_engine):
    _seed_legacy_day(pub_engine)
    _seed_legacy_day(pub_engine, day='2026-12-12')
    _seed_legacy_day(pub_engine, account='qa-infra-dev')
    frozen = freeze_billing_day(scope(), [source_row()])
    def siblings():
        with pub_engine.connect() as c:
            return {table: c.execute(text(f'SELECT * FROM {table} WHERE '
                "usage_date='2026-12-12' OR account_id='qa-infra-dev' ORDER BY id")).all()
                for table in ('cost_bq_export_summary_daily', 'cost_unmatched_resource_daily')}
    before = siblings()
    _, args = _legacy_replacement_args(pub_engine, frozen, 'exact-old-scope')
    assert sync_billing_day(pub_engine, frozen, **args)['stage'] == 'complete'
    assert siblings() == before


def test_legacy_inspection_rejects_7266_and_pre_cutover_before_sql():
    from types import SimpleNamespace

    from cost_insight.sources.pub_ci_qa_billing_export import BillingScope

    with pytest.raises(ValueError, match='legacy split'):
        inspect_legacy_billing_day(None, SimpleNamespace(
            vendor='aws', account_id='946646677266', usage_date=date(2026, 12, 11)))
    with pytest.raises(ValueError, match='before the cutover'):
        inspect_legacy_billing_day(None, BillingScope('gcp', 'pingcap-testing-account',
            date(2026, 11, 30), (date(2026, 11, 1),)))


@pytest.mark.parametrize('vendor,account', [
    ('aws', '296171618728'), ('azure', 'aaa5414d-7537-4e24-99bd-a7a841221810'),
])
@pytest.mark.parametrize('table', [None, '', ' ', 'bad;sql', 'too.many.parts', 'missing_table', 'missing_columns'])
def test_required_tcms_config_rejects_before_dml_and_corrected_config_can_retry(pub_engine, vendor, account, table):
    from sqlalchemy.exc import SQLAlchemyError

    s = scope(vendor, account)
    with pub_engine.begin() as c:
        c.execute(text('UPDATE cost_sources SET vendor=:v,account_id=:a,source_table=:t'),
            {'v': vendor, 'a': account, 't': s.table})
        _create_tcms_table(c)
        c.exec_driver_sql('CREATE TABLE missing_columns(id INTEGER)')
    _seed_legacy_day(pub_engine, vendor=vendor, account=account, partitions=('2026-12-01',))
    frozen = freeze_billing_day(s, [source_row(provider=vendor, account_id=account, labels_json='{}')])
    with pub_engine.connect() as c:
        evidence = inspect_legacy_billing_day(c, s)
        lookup = reference_digest(c, s, 'resource_allocation')
        incomplete_lookup = reference_digest(c, s)
    args = {'owner': 'fixture', 'run_id': 'tcms-preflight', 'lookup_digest': lookup, 'enabled': True,
        'authority': ReplacementAuthority.local_fixture(frozen, 'approved', legacy_snapshot=evidence)}
    writes = []
    def observe(c, cur, sql, *unused):
        if sql.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')):
            writes.append(sql)
    event.listen(pub_engine, 'before_cursor_execute', observe)
    with pytest.raises((ValueError, SQLAlchemyError)):
        sync_billing_day(pub_engine, frozen, tcms_allocation_table=table,
            **{**args, 'lookup_digest': incomplete_lookup if not table else lookup})
    event.remove(pub_engine, 'before_cursor_execute', observe)
    assert writes == []
    assert _literal_legacy_evidence(pub_engine, frozen) == evidence
    with pub_engine.connect() as c:
        assert c.execute(text('SELECT COUNT(*) FROM cost_job_state')).scalar_one() == 0
    assert sync_billing_day(pub_engine, frozen, tcms_allocation_table='resource_allocation', **args)['stage'] == 'complete'


@pytest.mark.parametrize('damage', ['missing', 'null', 'empty', 'short', 'forged',
                                    'missing-input', 'changed-owner', 'changed-version'])
def test_damaged_complete_predecessor_never_authorizes_a_replacement(pub_engine, watch_deletes, damage):
    frozen = freeze_billing_day(scope(), [source_row()])
    with pub_engine.connect() as c:
        lookup = reference_digest(c, frozen.scope)
    first = sync_billing_day(pub_engine, frozen, owner='fixture', run_id='intact-binding',
        lookup_digest=lookup, enabled=True, authority=ReplacementAuthority.local_fixture(frozen, 'approved'))
    with pub_engine.begin() as c:
        row = c.execute(text("SELECT job_name,watermark_json FROM cost_job_state WHERE job_name LIKE 'pub_billing:%'")).one()
        damaged = json.loads(row.watermark_json)
        predecessor = first['binding_digest']
        if damage in ('missing', 'null', 'empty', 'short', 'forged'):
            predecessor = {'missing': None, 'null': None, 'empty': '', 'short': 'short', 'forged': 'f' * 64}[damage]
            if damage == 'missing':
                del damaged['binding_digest']
            else:
                damaged['binding_digest'] = predecessor
        elif damage == 'missing-input':
            del damaged['input_digest']
        elif damage == 'changed-owner':
            damaged['owner'] = 'damaged-owner'
        else:
            damaged['materialization_version'] = 'damaged-version'
        c.execute(text('UPDATE cost_job_state SET watermark_json=:wm WHERE job_name=:name'),
            {'wm': json.dumps(damaged), 'name': row.job_name})
    before = _literal_legacy_evidence(pub_engine, frozen)
    changed = freeze_billing_day(scope(), [source_row(list_price_usd='9')])
    deletes = watch_deletes()
    with pytest.raises(ValueError, match='predecessor|binding|superseded'):
        sync_billing_day(pub_engine, changed, owner='fixture', run_id='damaged-predecessor',
            lookup_digest=lookup, enabled=True, authority=ReplacementAuthority.local_fixture(
                changed, 'correction', predecessor=predecessor))
    assert deletes == []
    assert _literal_legacy_evidence(pub_engine, frozen) == before
    with pub_engine.connect() as c:
        assert json.loads(c.execute(text('SELECT watermark_json FROM cost_job_state WHERE job_name=:name'),
            {'name': row.job_name}).scalar_one()) == damaged


@pytest.mark.parametrize('layer', ['cost_unmatched_resource_daily', 'cost_attribution_daily'])
@pytest.mark.parametrize('tags,valid', [
    ({key: 'not-f04', **({} if key == 'usedby' else {'usedby': 'prod-us-west-2-f04'})}, False)
    for key in ('usedby', 'user_usedby', 'used_by', 'user:usedby', 'user_used_by')
] + [(None, True), ({}, True), ({'usedby': ''}, True),
     ({'user:usedby': 'prod-us-west-2-f04'}, True)])
def test_f04_child_tags_cannot_conflict_even_with_valid_parent_lineage(pub_engine, watch_deletes, layer, tags, valid):
    s = scope('aws', '380838443567')
    with pub_engine.begin() as c:
        c.execute(text('UPDATE cost_sources SET vendor=:v,account_id=:a,source_table=:t'),
            {'v': s.vendor, 'a': s.account_id, 't': s.table})
        _create_tcms_table(c)
    _seed_legacy_day(pub_engine, vendor='aws', account=s.account_id, partitions=('2026-12-01',))
    with pub_engine.begin() as c:
        if layer == 'cost_attribution_daily':
            c.exec_driver_sql('INSERT INTO cost_attribution_daily(vendor,account_id,usage_date,source_summary_row_hash) '
                'SELECT vendor,account_id,usage_date,source_row_hash FROM cost_bq_export_summary_daily')
        c.execute(text(f'UPDATE {layer} SET vendor_tags_json=:tags'),
            {'tags': None if tags is None else json.dumps(tags)})
    frozen = freeze_billing_day(s, [source_row(provider='aws', account_id=s.account_id,
        labels_json='{}', tag_used_by='prod-us-west-2-f04')])
    evidence, args = _legacy_replacement_args(pub_engine, frozen, 'f04-child-tags', tcms='resource_allocation')
    deletes = watch_deletes()
    if valid:
        assert sync_billing_day(pub_engine, frozen, **args)['stage'] == 'complete'
    else:
        with pytest.raises(ValueError, match='F04'):
            sync_billing_day(pub_engine, frozen, **args)
        assert deletes == []
        assert _literal_legacy_evidence(pub_engine, frozen) == evidence
        with pub_engine.connect() as c:
            assert c.execute(text('SELECT COUNT(*) FROM cost_job_state')).scalar_one() == 0


@pytest.mark.parametrize('conflict', ['failed', 'running', 'missing-pointer', 'replaced-pointer', 'pending-queue'])
def test_completed_predecessor_must_still_own_succeeded_publication_and_queue(pub_engine, watch_deletes, conflict):
    from cost_insight.jobs.daily_attribution import enqueue_days

    frozen = freeze_billing_day(scope(), [source_row()])
    with pub_engine.connect() as c:
        lookup = reference_digest(c, frozen.scope)
    first = sync_billing_day(pub_engine, frozen, owner='fixture', run_id='completed-predecessor',
        lookup_digest=lookup, enabled=True, authority=ReplacementAuthority.local_fixture(frozen, 'approved'))
    with pub_engine.begin() as c:
        if conflict in ('failed', 'running'):
            c.execute(text("UPDATE cost_job_state SET last_status=:s WHERE job_name LIKE 'pub_billing:%'"),
                {'s': conflict})
        elif conflict == 'missing-pointer':
            c.exec_driver_sql('DELETE FROM cost_resource_serving_publication')
        elif conflict == 'replaced-pointer':
            c.exec_driver_sql("UPDATE cost_resource_serving_publication SET active_materialization_version='another-version'")
        else:
            enqueue_days(c, frozen.scope.vendor, frozen.scope.account_id, [frozen.scope.usage_date])
    before = _literal_legacy_evidence(pub_engine, frozen)
    corrected = freeze_billing_day(scope(), [source_row(list_price_usd='2')])
    deletes = watch_deletes()
    with pytest.raises(ValueError, match='predecessor|superseded'):
        sync_billing_day(pub_engine, corrected, owner='fixture', run_id='must-not-supersede',
            lookup_digest=lookup, enabled=True, authority=ReplacementAuthority.local_fixture(
                corrected, 'correction', predecessor=first['binding_digest']))
    assert deletes == []
    assert _literal_legacy_evidence(pub_engine, frozen) == before


def test_authorized_correction_may_bind_new_lookups_without_revalidating_old_lookup_digest(pub_engine):
    frozen = freeze_billing_day(scope(), [source_row()])
    with pub_engine.connect() as c:
        lookup = reference_digest(c, frozen.scope)
    first = sync_billing_day(pub_engine, frozen, owner='fixture', run_id='old-lookup',
        lookup_digest=lookup, enabled=True, authority=ReplacementAuthority.local_fixture(frozen, 'approved'))
    with pub_engine.begin() as c:
        c.exec_driver_sql('INSERT INTO roster_groups VALUES(9,1,10)')
        changed_lookup = reference_digest(c, frozen.scope)
    assert changed_lookup != lookup
    corrected = freeze_billing_day(scope(), [source_row(list_price_usd='2')])
    args = {'owner': 'fixture', 'run_id': 'new-lookup', 'lookup_digest': changed_lookup, 'enabled': True,
        'authority': ReplacementAuthority.local_fixture(corrected, 'correction', predecessor=first['binding_digest'])}
    result = sync_billing_day(pub_engine, corrected, **args)
    assert result['stage'] == 'complete' and result['lookup_digest'] == changed_lookup
    assert sync_billing_day(pub_engine, corrected, **args) == result


@pytest.mark.parametrize('target_table', ['cost_unmatched_resource_daily', 'isolated_details'])
def test_bounded_legacy_detail_delete_cannot_remove_published_public_day(pub_engine, watch_deletes, target_table):
    from cost_insight.jobs.sync_gcp_unmatched_resources import (
        replace_unmatched_resource_usage_dates,
    )
    from test_sync_gcp_unmatched_resources import _normalize_resource_row, _resource_row

    frozen = freeze_billing_day(scope(), [source_row()])
    with pub_engine.connect() as c:
        lookup = reference_digest(c, frozen.scope)
    sync_billing_day(pub_engine, frozen, owner='fixture', run_id='bounded-delete-fence',
        lookup_digest=lookup, enabled=True, authority=ReplacementAuthority.local_fixture(frozen, 'approved'))
    def snapshot():
        with pub_engine.connect() as c:
            return {table: c.execute(text(f'SELECT * FROM {table}')).all() for table in (
                'cost_unmatched_resource_daily', 'cost_resource_serving_publication')}
    before = snapshot()
    if target_table == 'isolated_details':
        with pub_engine.begin() as c:
            c.exec_driver_sql('CREATE TABLE isolated_details AS SELECT * FROM cost_unmatched_resource_daily')
            c.exec_driver_sql('CREATE UNIQUE INDEX isolated_details_identity ON isolated_details '
                '(vendor,account_id,export_partition_date,source_row_hash)')
    legacy = _normalize_resource_row({**_resource_row(), 'usage_date': frozen.scope.usage_date,
        'export_partition_date': frozen.scope.billing_periods[0]})
    deletes = watch_deletes()
    args = {'row_count': 1, 'vendor': 'gcp', 'account_id': frozen.scope.account_id,
        'usage_start_date': frozen.scope.usage_date, 'usage_end_date': frozen.scope.usage_date,
        'dry_run': False, 'batch_size': 1, 'transaction_row_limit': 1, 'target_table': target_table}
    if target_table == 'cost_unmatched_resource_daily':
        with pytest.raises(ValueError, match='cutover'):
            replace_unmatched_resource_usage_dates(pub_engine, [legacy], **args)
        assert deletes == []
    else:
        assert replace_unmatched_resource_usage_dates(pub_engine, [legacy], **args) == 1
        assert all('isolated_details' in sql for sql in deletes)
    assert snapshot() == before


@pytest.fixture
def pub_engine():
    from sqlalchemy import create_engine

    from cost_insight.jobs.refresh_attribution_daily import _TCMS_COLUMNS
    from test_materialize_resource_serving import _SCHEMA
    from test_refresh_attribution_daily import _register_mysqlish_sqlite_functions
    frozen = freeze_billing_day(scope(), [source_row()])
    engine = create_engine('sqlite://')
    with engine.begin() as c:
        _register_mysqlish_sqlite_functions(c)
        for name, columns in [('cost_bq_export_summary_daily', frozen.summaries[0]),
                              ('cost_unmatched_resource_daily', frozen.details[0])]:
            # The deployed schema never had the cancelled raw-input column.
            columns = {k: v for k, v in columns.items() if k != 'source_payload_json'}
            if name == 'cost_unmatched_resource_daily':
                # Match actual 003/010/018/020/024 DDL, not adapter-only metadata.
                columns = {k: v for k, v in columns.items() if k not in {
                    'source_schema_version', 'is_split_source', 'summary_resource_name',
                    'summary_vendor_tags_json', 'cluster_name', 'cluster_location',
                    'kubernetes_cost_class', 'kubernetes_residual_type', 'kubernetes_cost_component',
                }}
            fields = ','.join('"'+k+'" '+('NUMERIC' if k.endswith('_cost') or k == 'credit_amount'
                else "TEXT NOT NULL DEFAULT 'USD'" if name == 'cost_unmatched_resource_daily' and k == 'currency'
                else 'TEXT') for k in columns)
            c.exec_driver_sql(f'CREATE TABLE {name}(id INTEGER PRIMARY KEY, {fields}, '
                              'created_at TEXT, updated_at TEXT, '
                              'UNIQUE(vendor,account_id,export_partition_date,source_row_hash))')
        c.exec_driver_sql('CREATE TABLE cost_sources(vendor TEXT, account_id TEXT, billing_account_id TEXT,'
            'display_name TEXT,is_active INTEGER,source_table TEXT,source_schema_version TEXT,'
            'source_available_from TEXT,billing_cutover_usage_date TEXT,UNIQUE(vendor,account_id))')
        c.execute(text("INSERT INTO cost_sources VALUES ('gcp','pingcap-testing-account',NULL,NULL,1,"
                       ":table,'pub_ci_qa_usd_v1','2026-01-01','2026-12-01')"), {'table':scope().table})
        fields = ','.join('"'+k+'" '+('NUMERIC' if k.endswith('_cost') or k == 'credit_amount'
                         else 'TEXT') for k in _TCMS_COLUMNS)
        c.exec_driver_sql(f'CREATE TABLE cost_attribution_daily(id INTEGER PRIMARY KEY,{fields},'
                         'updated_at TEXT, UNIQUE(usage_date, dimension_hash))')
        for statement in _SCHEMA:
            if any(f'CREATE TABLE {name}' in statement for name in
                   ('cost_attribution_daily', 'cost_unmatched_resource_daily',
                    'cost_bq_export_summary_daily')):
                continue
            c.exec_driver_sql(statement)
        for column in ('last_started_at', 'last_succeeded_at', 'last_error', 'updated_at'):
            c.exec_driver_sql(f'ALTER TABLE cost_job_state ADD COLUMN {column} TEXT')
        c.exec_driver_sql('CREATE TABLE cost_kubernetes_pvc_pod_mapping(vendor TEXT,account_id TEXT,'
                         'persistent_volume_name TEXT,pod_uid TEXT,author TEXT,org TEXT,repo TEXT)')
        c.exec_driver_sql('CREATE TABLE roster_employees(id INTEGER,email TEXT,github_id TEXT,'
                         'en_name TEXT,group_id INTEGER,manager_id INTEGER)')
        c.exec_driver_sql('CREATE TABLE roster_groups(id INTEGER,is_active INTEGER,manager_id INTEGER)')
    yield engine
    engine.dispose()
