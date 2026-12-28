from __future__ import annotations

import logging
import pickle
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Engine

from cost_insight.common.config import AwsBillingSettings
from cost_insight.common.db_retry import replay_safe_transaction
from cost_insight.jobs import resource_current, state_store
from cost_insight.jobs.cost_sources import ensure_cost_source_enabled, upsert_cost_source
from cost_insight.jobs.job_keys import source_job_name
from cost_insight.jobs.materialize_resource_serving import run_materialize_resource_serving
from cost_insight.jobs.resource_current_sources import fetched
from cost_insight.jobs.sync_aws_billing_summary import (
    AWS_CUR_LEGACY_SCHEMA_VERSION,
    AWS_SPLIT_COST_SCHEMA_VERSION,
    AwsBillingSource,
)
from cost_insight.jobs.sync_gcp_billing_summary import _dump_spooled_row, _iter_spooled_rows
from cost_insight.jobs.sync_gcp_unmatched_resources import (
    SyncGcpUnmatchedResourcesSummary,
    _normalize_resource_row,
    _replace_resource_scope,
    replace_unmatched_resource_usage_dates,
    write_unmatched_resource_rows,
)
from cost_insight.jobs.sync_gcp_unmatched_resources import (
    _watermark as gcp_watermark,
)
from cost_insight.sources.aws_billing_export import fetch_aws_unmatched_resource_rows
from cost_insight.sources.aws_split_cost_export import fetch_aws_split_cost_unmatched_resource_rows

LOG = logging.getLogger(__name__)

JOB_NAME = "sync_aws_unmatched_resources"
RowFetcher = Callable[..., Iterable[dict[str, Any]]]


@dataclass(frozen=True)
class SyncAwsUnmatchedResourcesSummary(SyncGcpUnmatchedResourcesSummary):
    pass


@fetched('D')
def run_sync_aws_unmatched_resources(
    engine: Engine,
    *,
    settings: AwsBillingSettings,
    account_id: str,
    usage_start_date: date,
    usage_end_date: date,
    export_partition_start: date | None = None,
    export_partition_end: date | None = None,
    dry_run: bool = False,
    limit: int | None = None,
    replace_existing_usage_dates: bool = False,
    split_replacement_by_day: bool = False,
    validate_guardrail: bool = True,
    source: AwsBillingSource | None = None,
    fetch_rows: RowFetcher | None = None,
    transaction_guard=None,
    on_complete=None,
    allow_empty_replacement: bool = False,
) -> SyncAwsUnmatchedResourcesSummary:
    if usage_start_date > usage_end_date:
        raise ValueError("usage_start_date must be before or equal to usage_end_date")
    resolved_source = source or AwsBillingSource(
        account_id=account_id,
        billing_table=settings.billing_table,
    )
    if resolved_source.account_id != account_id:
        raise ValueError("AWS source account_id must match the requested account_id")
    if resolved_source.schema_version not in {
        AWS_CUR_LEGACY_SCHEMA_VERSION,
        AWS_SPLIT_COST_SCHEMA_VERSION,
    }:
        raise ValueError(f"Unsupported AWS source schema: {resolved_source.schema_version!r}")
    if replace_existing_usage_dates and resolved_source.schema_version != AWS_SPLIT_COST_SCHEMA_VERSION:
        raise ValueError("usage-date replacement is only supported for AWS split-cost sources")
    if (
        resolved_source.available_from is not None
        and usage_start_date < resolved_source.available_from
    ):
        raise ValueError("usage_start_date is before the AWS source availability date")
    resolved_fetch_rows = fetch_rows or _default_fetch_rows(resolved_source.schema_version)
    job_name = source_job_name(JOB_NAME, vendor="aws", account_id=account_id)
    # AWS staging data is partitioned by billing month, so the default partition
    # window must expand a mid-month usage request to the first day of that month.
    resolved_export_start = export_partition_start or usage_start_date.replace(day=1)
    resolved_export_end = export_partition_end or usage_end_date.replace(day=1)
    watermark = _watermark(
        account_id=account_id,
        usage_start_date=usage_start_date,
        usage_end_date=usage_end_date,
        export_partition_start=resolved_export_start,
        export_partition_end=resolved_export_end,
    )
    if split_replacement_by_day and (not replace_existing_usage_dates or limit is not None):
        raise ValueError("Daily detail replacement requires a complete, unlimited split source")
    if allow_empty_replacement and (not resource_current.enabled() or not split_replacement_by_day
            or transaction_guard is None or usage_start_date != usage_end_date):
        raise ValueError('Empty detail replacement requires exact guarded current daily source evidence')
    if split_replacement_by_day:
        watermark["run_id"] = uuid4().hex
    with engine.begin() as connection:
        ensure_cost_source_enabled(
            connection,
            vendor="aws",
            account_id=account_id,
            dry_run=dry_run,
            display_name=account_id,
        )
        if not dry_run:
            state_store.mark_job_started(connection, job_name, watermark)

    detail_committed = False
    try:
        rows_seen = 0
        rows_written = 0
        source_billing_account_id: str | None = None
        if replace_existing_usage_dates:
            with tempfile.TemporaryFile("w+b") as row_spool:
                day_starts: list[tuple[date, int, int]] = []
                for source_row in _fetch_source_rows(
                    fetch_rows=resolved_fetch_rows,
                    source=resolved_source,
                    account_id=account_id,
                    export_partition_start=resolved_export_start,
                    export_partition_end=resolved_export_end,
                    usage_start_date=usage_start_date,
                    usage_end_date=usage_end_date,
                    page_size=settings.page_size,
                    limit=limit,
                    validate_guardrail=validate_guardrail,
                ):
                    normalized = _normalize_resource_row(source_row)
                    if split_replacement_by_day:
                        day = normalized["usage_date"]
                        # Split-cost BigQuery results are ordered by usage_date.
                        if (normalized["vendor"], normalized["account_id"]) != ("aws", account_id):
                            raise ValueError("AWS detail row belongs to another source")
                        if not usage_start_date <= day <= usage_end_date or (
                            day_starts and day < day_starts[-1][0]
                        ):
                            raise ValueError("replacement source dates out of order or scope")
                        if not day_starts or day != day_starts[-1][0]:
                            day_starts.append((day, row_spool.tell(), rows_seen))
                    rows_seen += 1
                    source_billing_account_id = source_billing_account_id or normalized[
                        "billing_account_id"
                    ]
                    _dump_spooled_row(row_spool, normalized)
                if rows_seen == 0:
                    if not allow_empty_replacement:
                        raise ValueError("usage-date replacement source returned no rows")
                    with engine.begin() as connection:
                        transaction_guard(connection)
                        count = connection.execute(text('SELECT COUNT(*) FROM cost_bq_export_summary_daily '
                            'WHERE vendor=:vendor AND account_id=:account_id AND usage_date=:day'),
                            {'vendor': 'aws', 'account_id': account_id, 'day': usage_start_date}).scalar_one()
                        if count:
                            raise resource_current.CurrentConflict('Empty D contradicts nonempty complete S')
                    day_starts = [(usage_start_date, 0, 0)]

                def replace(rows, count, start, end):
                    return replace_unmatched_resource_usage_dates(
                        engine, rows, row_count=count, vendor="aws", account_id=account_id,
                        usage_start_date=start, usage_end_date=end, dry_run=dry_run,
                        batch_size=settings.page_size,
                    )

                if not day_starts:
                    rows_written = replace(
                        _iter_spooled_rows(row_spool), rows_seen, usage_start_date, usage_end_date,
                    )
                elif not dry_run:
                    slices = {day: (offset, after - before)
                              for (day, offset, before), after in zip(
                                  day_starts, [n for _, _, n in day_starts[1:]] + [rows_seen], strict=True)}
                    day = usage_start_date
                    while day <= usage_end_date:
                        # A fully fetched nonempty range authoritatively replaces its empty days too.
                        offset, count = slices.get(day, (0, 0))
                        rows_written += _replace_split_detail_window(
                            engine, row_spool, offset=offset, count=count, job_name=job_name,
                            watermark=watermark, usage_start_date=day, usage_end_date=day,
                            batch_size=settings.page_size,
                        )
                        day += timedelta(days=1)
        else:
            batch: list[dict[str, Any]] = []
            for source_row in _fetch_source_rows(
                fetch_rows=resolved_fetch_rows,
                source=resolved_source,
                account_id=account_id,
                export_partition_start=resolved_export_start,
                export_partition_end=resolved_export_end,
                usage_start_date=usage_start_date,
                usage_end_date=usage_end_date,
                page_size=settings.page_size,
                limit=limit,
                validate_guardrail=validate_guardrail,
            ):
                rows_seen += 1
                normalized = _normalize_resource_row(source_row)
                source_billing_account_id = source_billing_account_id or normalized[
                    "billing_account_id"
                ]
                batch.append(normalized)
                if len(batch) >= settings.page_size:
                    rows_written += write_unmatched_resource_rows(engine, batch, dry_run=dry_run)
                    batch.clear()
            rows_written += write_unmatched_resource_rows(engine, batch, dry_run=dry_run)

        if not dry_run:
            def finish(connection):
                if split_replacement_by_day:
                    state = _detail_owner(connection, job_name, watermark, allow_succeeded=True)
                    if state.last_status == 'succeeded':
                        return  # Lost success ACK for this run; proceed to native publication.
                if source_billing_account_id and getattr(engine, 'selected', None) != set():
                    upsert_cost_source(
                        connection,
                        vendor="aws",
                        account_id=account_id,
                        billing_account_id=str(source_billing_account_id),
                        display_name=account_id,
                    )
                state_store.mark_job_succeeded(connection, job_name, watermark)

            if split_replacement_by_day:
                replay_safe_transaction(engine, finish)
            else:
                with engine.begin() as connection:
                    finish(connection)
            detail_committed = True
            run_materialize_resource_serving(
                engine,
                start_date=usage_start_date,
                end_date=usage_end_date,
                vendor="aws",
                account_id=account_id,
                defer_until_attribution=True,
                **({'transaction_guard': transaction_guard} if transaction_guard else {}),
            )

        return SyncAwsUnmatchedResourcesSummary(
            account_id=account_id,
            usage_start_date=usage_start_date,
            usage_end_date=usage_end_date,
            export_partition_start=resolved_export_start,
            export_partition_end=resolved_export_end,
            rows_seen=rows_seen,
            rows_written=rows_written,
            dry_run=dry_run,
        )
    except Exception as exc:
        LOG.exception("sync_aws_unmatched_resources failed")
        if not dry_run:
            try:
                with engine.begin() as connection:
                    if split_replacement_by_day:
                        _detail_owner(connection, job_name, watermark, allow_succeeded=detail_committed)
                    state_store.mark_job_failed(connection, job_name, watermark, repr(exc))
            except Exception:  # noqa: BLE001 - preserve the original failure and newer owner
                LOG.warning("Could not record resource detail failure for %s", account_id)
        raise


def _detail_owner(connection, name, watermark, *, allow_succeeded=False):
    state = state_store.get_job_state(connection, name, for_update=True)
    if (not state or state.watermark.get("run_id") != watermark["run_id"] or
            state.last_status not in (("running", "succeeded") if allow_succeeded else ("running",))):
        raise RuntimeError("AWS detail replacement was superseded")
    return state


def _replace_split_detail_window(engine, spool, *, offset, count, job_name, watermark,
                                 usage_start_date, usage_end_date, batch_size):
    params = {"vendor": "aws", "account_id": watermark["account_id"],
              "usage_start_date": usage_start_date, "usage_end_date": usage_end_date}
    end = usage_end_date.isoformat()

    def replace(connection):
        state = _detail_owner(connection, job_name, watermark)
        if state.watermark.get("detail_completed_through") == end:
            return count  # The previous COMMIT was accepted; do not invalidate newer publications.
        spool.seek(offset)
        rows = (pickle.load(spool) for _ in range(count))
        written = _replace_resource_scope(connection, rows, params, batch_size)
        if written != count:
            raise ValueError("Incomplete AWS detail replacement")
        state_store.checkpoint_job_watermark(connection, job_name, {**watermark, "detail_completed_through": end})
        return written

    result = replay_safe_transaction(engine, replace)
    watermark["detail_completed_through"] = end
    return result


def _default_fetch_rows(schema_version: str) -> RowFetcher:
    if schema_version == AWS_SPLIT_COST_SCHEMA_VERSION:
        return fetch_aws_split_cost_unmatched_resource_rows
    return fetch_aws_unmatched_resource_rows


def _fetch_source_rows(
    *,
    fetch_rows: RowFetcher,
    source: AwsBillingSource,
    account_id: str,
    export_partition_start: date,
    export_partition_end: date,
    usage_start_date: date,
    usage_end_date: date,
    page_size: int,
    limit: int | None,
    validate_guardrail: bool,
) -> Iterable[dict[str, Any]]:
    kwargs: dict[str, Any] = {
        "billing_table": source.billing_table,
        "account_id": account_id,
        "export_partition_start": export_partition_start,
        "export_partition_end": export_partition_end,
        "usage_start_date": usage_start_date,
        "usage_end_date": usage_end_date,
        "page_size": page_size,
        "limit": limit,
    }
    if source.schema_version == AWS_SPLIT_COST_SCHEMA_VERSION:
        kwargs["validate_guardrail"] = validate_guardrail
    return fetch_rows(**kwargs)


def _watermark(
    *,
    account_id: str,
    usage_start_date: date,
    usage_end_date: date,
    export_partition_start: date,
    export_partition_end: date,
) -> dict[str, Any]:
    payload = gcp_watermark(
        account_id=account_id,
        usage_start_date=usage_start_date,
        usage_end_date=usage_end_date,
        export_partition_start=export_partition_start,
        export_partition_end=export_partition_end,
    )
    payload["vendor"] = "aws"
    return payload
