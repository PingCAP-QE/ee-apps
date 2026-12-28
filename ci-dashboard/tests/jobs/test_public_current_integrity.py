"""CP3 observes actual displayed rows, never completion/version/digest metadata."""
from sqlalchemy import event

from ci_dashboard.jobs.cost_latest_integrity import run_latest_cost_checks
from test_cost_latest_integrity import SETTINGS, NOW, engine as engine, register, seed_day


def test_current_corruption_is_detected_without_old_mode_or_state_queries(engine, monkeypatch):
    register(engine, vendor='gcp', account='qa-infra-dev', profile='pub_ci_qa_usd_v1',
        source_table='warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.gcp_resource_daily_cost',
        cutover='2026-12-01')
    seed_day(engine, vendor='gcp', account='qa-infra-dev', day='2026-12-24', net=None)
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', 'old')
    statements = []
    event.listen(engine, 'before_cursor_execute', lambda c, cur, sql, params, ctx, many: statements.append(sql))
    with engine.begin() as c:
        c.exec_driver_sql('UPDATE cost_resource_serving_current_daily SET list_cost=90')
    result = run_latest_cost_checks(engine, SETTINGS, now=NOW)[0]
    assert '差额(总览-明细)=+10 USD' in result.cp3
    assert all(not any(word in sql for word in ('cost_job_state','publication','materialization_version','digest'))
               for sql in statements)


def test_gcp_public_cud_amount_stays_in_actual_overview(engine):
    register(engine, vendor='gcp', account='qa-infra-dev', profile='pub_ci_qa_usd_v1',
        source_table='warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.gcp_resource_daily_cost',
        cutover='2026-12-01')
    seed_day(engine, vendor='gcp', account='qa-infra-dev', day='2026-12-24', net=None,
             sku='Compute Flexible Committed Use Discounts test')
    with engine.begin() as c:
        c.exec_driver_sql("UPDATE cost_bq_export_summary_daily SET source_row_hash='h',source_schema_version='pub_ci_qa_usd_v1'")
        c.exec_driver_sql("UPDATE cost_attribution_daily SET source_summary_row_hash='h'")
    result = run_latest_cost_checks(engine, SETTINGS, now=NOW)[0]
    assert result.cp3 == '正常'
