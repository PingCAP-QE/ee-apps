"""Fences shared legacy writers from explicitly opted-in public billing days."""
from __future__ import annotations

from collections import defaultdict
from datetime import date

from sqlalchemy import inspect, text

from cost_insight.jobs.resource_current_sources import SourceConnection
from cost_insight.sources.pub_ci_qa_billing_export import PROFILE


def assert_legacy_scope(connection, vendor: str, account_id: str,
                        start_date: date, end_date: date) -> None:
    # Older local schemas remain usable before applying the optional migration.
    metadata_connection = connection.connection if isinstance(connection, SourceConnection) else connection
    if not inspect(metadata_connection).has_table('cost_sources'):
        return
    lock = ' FOR UPDATE' if connection.dialect.name != 'sqlite' else ''
    row = connection.execute(text(
        'SELECT * FROM cost_sources WHERE vendor=:vendor AND account_id=:account' + lock
    ), {'vendor': vendor, 'account': account_id}).mappings().first()
    if not row or row.get('source_schema_version') != PROFILE:
        return
    cutover = row.get('billing_cutover_usage_date')
    if cutover is None:
        raise ValueError('Public billing registry is missing its explicit cutover')
    cutover = cutover if type(cutover) is date else date.fromisoformat(str(cutover))
    end_date = end_date if type(end_date) is date else date.fromisoformat(str(end_date))
    if end_date >= cutover:
        raise ValueError('Legacy writer cannot cross the public billing cutover')


def assert_legacy_rows(connection, rows, *, allow_public=False):
    scopes = defaultdict(list)
    for row in rows:
        if row.get('source_schema_version') == PROFILE:
            if not allow_public:
                raise ValueError('Public rows require the frozen day replacement entrypoint')
            continue
        day = row['usage_date']
        day = day if type(day) is date else date.fromisoformat(str(day))
        scopes[(row['vendor'], row['account_id'])].append(day)
    for (vendor, account), days in scopes.items():
        assert_legacy_scope(connection, vendor, account, min(days), max(days))


def assert_legacy_delete(connection, params):
    start = params.get('usage_start_date') or params.get('start_date') or date.min
    end = params.get('usage_end_date') or params.get('end_date') or date.max
    assert_legacy_scope(connection, params['vendor'], params['account_id'], start, end)


def public_summary_lineage_sql(alias: str, *, scoped: bool = False) -> str:
    """No currency/date heuristic: a new price belongs to its exact source row."""
    # Redundant constants bound the summary scan when the outer query is one source/day.
    scope = ("pub_source.vendor=:vendor AND pub_source.account_id=:account_id "
             "AND pub_source.usage_date=:usage_date AND ") if scoped else ""
    return f"""EXISTS (SELECT 1 FROM cost_bq_export_summary_daily pub_source
      WHERE {scope}pub_source.vendor={alias}.vendor AND pub_source.account_id={alias}.account_id
        AND pub_source.usage_date={alias}.usage_date
        AND pub_source.source_row_hash={alias}.source_summary_row_hash
        AND pub_source.source_schema_version='{PROFILE}')"""
