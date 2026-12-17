"""Real daily/recovery CLI regressions; only provider/config boundaries are synthetic."""
from functools import partial

import pytest
from sqlalchemy import event, text

from cost_insight.common.config import load_settings
from cost_insight.jobs import cli, state_store
from cost_insight.jobs import resource_current as current
from cost_insight.jobs.daily_attribution import drain_days
from cost_insight.jobs.job_keys import source_job_name
from cost_insight.jobs.sync_aws_parent_residual_allocations import (
    run_sync_aws_parent_residual_allocations,
)
from test_public_billing_current import current_engine as current_engine  # noqa: PLC0414
from test_public_billing_current import pub_engine as pub_engine  # noqa: PLC0414
from test_resource_current import recovery_cli
from test_resource_current_review_regressions import ACCOUNT, full_attribution_schema
from test_resource_current_review_regressions import schema as schema  # noqa: PLC0414
from test_resource_current_source_variants import DAY, payload


def test_aws_split_daily_cli_waits_for_a_then_publishes_and_acks(schema, monkeypatch):
    from cost_insight.jobs import sync_aws_billing_summary as summary
    from cost_insight.jobs import sync_aws_unmatched_resources as detail
    from test_sync_aws_kubernetes_workload_allocations import _sqlite_engine

    full_attribution_schema(schema)
    donor = _sqlite_engine()
    with donor.connect() as c:
        ddl = c.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name IN "
            "('cost_aws_parent_residual_allocation_daily','cost_kubernetes_workload_allocation_daily')")).scalars().all()
    donor.dispose()
    with schema.begin() as c:
        for statement in ddl:
            c.exec_driver_sql(statement)
        c.execute(text('INSERT INTO cost_sources(vendor,account_id,display_name,source_table,source_schema_version) '
            "VALUES('aws',:account,'synthetic','synthetic.aws.split',:profile)"),
            {'account': ACCOUNT, 'profile': summary.AWS_SPLIT_COST_SCHEMA_VERSION})
    rows = [{**r, 'source_schema_version': summary.AWS_SPLIT_COST_SCHEMA_VERSION} for r in payload('aws')]
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'new')
    monkeypatch.setattr(summary, 'fetch_aws_split_cost_summary_rows', lambda **_: iter(rows))
    monkeypatch.setattr(detail, 'fetch_aws_split_cost_unmatched_resource_rows', lambda **_: iter(rows))
    monkeypatch.setattr(cli, 'run_sync_aws_parent_residual_allocations',
        partial(run_sync_aws_parent_residual_allocations, fetch_rows=lambda **_: iter(())))
    monkeypatch.setattr(cli, 'get_settings', lambda **_: load_settings({
        'COST_INSIGHT_DB_URL': 'sqlite+pysqlite:///:memory:', 'COST_INSIGHT_TCMS_ALLOCATION_TABLE': 'resource_allocation'}))
    monkeypatch.setattr(cli, 'build_engine', lambda _: schema)
    acknowledgements = []
    def observe(c, cursor, statement, parameters, context, many):
        if statement.lstrip().startswith('DELETE FROM cost_job_state') and "last_status='pending'" in statement:
            acknowledgements.append(cursor.rowcount)
    event.listen(schema, 'after_cursor_execute', observe)
    try:
        assert cli.main(['sync-aws-billing-summary', '--account-id', ACCOUNT, '--daily-attribution']) == 0
    finally:
        event.remove(schema, 'after_cursor_execute', observe)
    w = current.window('aws', ACCOUNT, DAY)
    with schema.connect() as c:
        control = current.load(c, w)
        certificate = current.verify_certificate(c, w)
        job = state_store.get_job_state(c, source_job_name(detail.JOB_NAME, vendor='aws', account_id=ACCOUNT))
        assert job.last_status == 'succeeded'
        assert control['inputs']['D']['status'] == 'complete'
        assert certificate['output_row_count'] == 2 and certificate['total_list_cost'] == 30
        assert control['ack_receipt'] == current.ack_request(control, certificate)
        assert current.queue(c, w) is None
    assert acknowledgements == [1]
    assert drain_days(schema, 'aws', ACCOUNT, lambda _: pytest.fail('already ACKed')) == []


@pytest.mark.parametrize('kind,pending', [(k, False) for k in ('writer', 'S', 'D', 'A')] + [('S', True), ('D', True)])
def test_public_recovery_preserves_completion_and_same_binding_resume(current_engine, monkeypatch, tmp_path, kind, pending):
    from test_public_billing_current import GCP, run
    from test_resource_current_alignment import snapshot

    engine = current_engine
    if pending:
        fired = []
        def fail(c, cursor, statement, *args):
            if not fired and ' '.join(statement.split()).startswith('INSERT INTO cost_attribution_daily'):
                fired.append(True)
                raise RuntimeError('interrupted attribution')
        event.listen(engine, 'before_cursor_execute', fail)
        try:
            with pytest.raises(current.UnknownCommit, match='original input scope requires recovery'):
                run(engine)
        finally:
            event.remove(engine, 'before_cursor_execute', fail)
        assert fired
    else:
        assert run(engine)['completed_usage_dates'] == [DAY.isoformat()]
    w = current.window('gcp', GCP, DAY)
    with engine.connect() as c:
        state = current.load(c, w)
        assert kind == 'writer' or state['inputs'][kind]['status'] == 'complete'
    target = state['writer']['run'] if kind == 'writer' else state['inputs'][kind]['token']
    before = snapshot(engine)
    assert recovery_cli(engine, monkeypatch, tmp_path, w, kind, target) == 0
    assert snapshot(engine) == before
    assert run(engine)['completed_usage_dates'] == ([DAY.isoformat()] if pending else [])
    if not pending:
        assert snapshot(engine) == before
    assert run(engine)['completed_usage_dates'] == []
