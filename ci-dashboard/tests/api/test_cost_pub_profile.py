from datetime import date

from sqlalchemy import text

from ci_dashboard.api.queries.base import CommonFilters
from ci_dashboard.api.queries.cost import get_cost_trend


def test_public_cud_keeps_price_by_exact_row_lineage_and_tencent_cny_is_unchanged(sqlite_engine):
    with sqlite_engine.begin() as c:
        c.execute(text('''INSERT INTO cost_attribution_daily
            (usage_date,vendor,account_id,sku_name,list_cost,effective_cost,net_cost,currency,
             attribution_source,attribution_status,dimension_hash,source_summary_row_hash)
            VALUES
            ('2026-11-30','gcp','pingcap-testing-account',
             'Compute Flexible Committed Use Discounts old',100,90,80,'USD','fixture','unmatched','old','same-hash'),
            ('2026-12-11','gcp','pingcap-testing-account',
             'Compute Flexible Committed Use Discounts new',2.5,NULL,NULL,'USD','fixture','unmatched','pub','same-hash'),
            ('2026-12-11','tencent','100050658403','old CNY',6.5,6.5,6.5,'CNY','fixture','matched','cny','tencent')'''))
        c.execute(text('''INSERT INTO cost_bq_export_summary_daily
            (vendor,account_id,export_partition_date,usage_date,source_row_hash,source_schema_version)
            VALUES ('gcp','pingcap-testing-account','2026-12-01','2026-12-11','same-hash','pub_ci_qa_usd_v1'),
                   ('gcp','foreign-account','2026-11-01','2026-11-30','same-hash','pub_ci_qa_usd_v1')'''))
    result=get_cost_trend(sqlite_engine,CommonFilters(
        start_date=date(2026,11,30),end_date=date(2026,12,11),granularity='week'))
    assert result['meta']['summary']['list_cost']==3.5
    assert result['meta']['summary']['effective_cost']==91
    assert result['meta']['summary']['net_cost']==81
    with sqlite_engine.connect() as c:
        assert c.execute(text("SELECT net_cost FROM cost_attribution_daily WHERE dimension_hash='pub'")).scalar_one() is None
