from __future__ import annotations

import hashlib
import json
import logging
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, localcontext
from functools import partial
from itertools import groupby, islice, zip_longest
from typing import Any
from uuid import uuid4

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import StatementError

from cost_insight.common.config import TENCENT_CI_SOURCE
from cost_insight.common.db_retry import replay_safe_transaction
from cost_insight.jobs import resource_current, state_store
from cost_insight.jobs.billing_cutover import assert_legacy_scope
from cost_insight.jobs.job_keys import source_job_name
from cost_insight.jobs.materialize_resource_serving import run_materialize_resource_serving
from cost_insight.jobs.resource_current_sources import attribution
from cost_insight.jobs.sync_aws_billing_summary import AWS_SPLIT_COST_SCHEMA_VERSION
from cost_insight.jobs.sync_gcp_billing_summary import _dump_spooled_row, _iter_spooled_rows

LOG = logging.getLogger(__name__)

SUMMARY_JOB_NAME = "refresh_cost_attribution_from_summary"
_TENCENT_CI_SOURCE = TENCENT_CI_SOURCE
_TCMS_ALLOCATION_VENDORS = frozenset({"aws", "azure"})
_SPLIT_ATTRIBUTION_BATCH_SIZE = 100
# Amortize reading the matching metadata, without pinning a snapshot for a whole day.
_SPLIT_BATCHES_PER_SNAPSHOT = 10
# Guard an indivisible cross-partition SQL group, not a day's worth of inputs or output.
_SPLIT_MAX_HASH_GROUP_IDS = 1000
_SPLIT_INSERT_BYTES = 1024 * 1024


@dataclass(frozen=True)
class CostAttributionSource:
    vendor: str
    account_id: str
    schema_version: str | None = None


@dataclass(frozen=True)
class RefreshAttributionSummary:
    vendor: str
    account_id: str
    start_date: date
    end_date: date
    rows_deleted: int
    rows_inserted: int
    dry_run: bool
    summary_rows: int | None = None


@attribution
def run_refresh_cost_attribution_from_summary(
    engine: Engine,
    *,
    source: CostAttributionSource,
    start_date: date,
    end_date: date,
    dry_run: bool = False,
    tcms_allocation_table: str | None = None,
    transaction_guard=None,
    publication_complete=None,
    publication_guard=None,
    materialization_version: str | None = None,
) -> RefreshAttributionSummary:
    if start_date > end_date:
        raise ValueError("start_date must be before or equal to end_date")
    if (source.vendor, source.account_id) == _TENCENT_CI_SOURCE:
        raise ValueError("Tencent CI requires allocate-tencent-ci-cost")
    if source.vendor in _TCMS_ALLOCATION_VENDORS and not dry_run:
        if not tcms_allocation_table:
            raise ValueError(
                f"tcms_allocation_table is required for {source.vendor} attribution refresh"
            )
        _validate_tcms_allocation_table(engine, tcms_allocation_table)

    params = {
        "vendor": source.vendor,
        "account_id": source.account_id,
        "start_date": start_date,
        "end_date": end_date,
    }
    watermark = _watermark(vendor=source.vendor, account_id=source.account_id, start_date=start_date, end_date=end_date)
    job_name = source_job_name(SUMMARY_JOB_NAME, vendor=source.vendor, account_id=source.account_id)

    if dry_run:
        with engine.begin() as connection:
            summary_rows = connection.execute(_COUNT_SUMMARY_DETAILS, params).scalar_one()
        return RefreshAttributionSummary(
            vendor=source.vendor,
            account_id=source.account_id,
            start_date=start_date,
            end_date=end_date,
            rows_deleted=0,
            rows_inserted=0,
            dry_run=True,
            summary_rows=int(summary_rows),
        )

    split_day = (source.vendor == "aws" and source.schema_version == AWS_SPLIT_COST_SCHEMA_VERSION
                 and start_date == end_date)
    if split_day:
        watermark["run_id"] = uuid4().hex
    attribution_committed = False
    try:
        with engine.begin() as connection:
            if transaction_guard:
                transaction_guard(connection)
            else:
                assert_legacy_scope(connection, source.vendor, source.account_id, start_date, end_date)
            state_store.mark_job_started(connection, job_name, watermark)

        if split_day:
            quoted_table = _quote_table_identifier(tcms_allocation_table)
            with tempfile.TemporaryFile("w+b") as spool:
                inputs, count = _stage_split_day(engine, params, quoted_table, spool)
                rows_deleted, rows_inserted = _publish_split_day(
                    engine, params, quoted_table, inputs, spool, count, job_name, watermark,
                )
        else:
            candidate = None
            if transaction_guard and _aws8728_source(source) and start_date == end_date:
                def calculate(connection):
                    _consistent_reads(connection)
                    return calculate_aws8728_day(connection, source=source, usage_date=start_date,
                                                  tcms_allocation_table=tcms_allocation_table)
                candidate = replay_safe_transaction(engine, calculate)

            def refresh(connection):
                if candidate is not None:
                    _consistent_reads(connection)
                if transaction_guard:
                    transaction_guard(connection)
                else:
                    assert_legacy_scope(connection, source.vendor, source.account_id, start_date, end_date)
                if candidate is not None:
                    from cost_insight.jobs.sync_pub_ci_qa_billing import reference_digest
                    if (reference_digest(connection, source, tcms_allocation_table) != candidate.lookup_digest
                            or _aws8728_summaries(connection, params)[0] != candidate.summary_digest):
                        raise ValueError('AWS8728 calculation inputs changed before write')
                delete_result = connection.execute(_DELETE_ATTRIBUTION_DAILY, params)
                if candidate is not None:
                    rows_inserted = 0
                    for offset in range(0, len(candidate.rows), 500):
                        batch = list(candidate.rows[offset:offset + 500])
                        connection.execute(_INSERT_SPLIT_VALUES, batch)
                        rows_inserted += len(batch)
                else:
                    rows_inserted = sum(
                        _positive_rowcount(connection.execute(statement, params).rowcount)
                        for statement in _summary_insert_statements(
                            source=source, tcms_allocation_table=tcms_allocation_table,
                        )
                    )
                _invalidate_resource_serving_publications(connection, params)
                state_store.mark_job_succeeded(connection, job_name, watermark)
                return _positive_rowcount(delete_result.rowcount), rows_inserted

            rows_deleted, rows_inserted = replay_safe_transaction(engine, refresh)
        # The helper returns only after COMMIT is acknowledged, not when refresh()
        # returns. Keep this outside the callback: commit itself can fail/lose its ACK.
        # It distinguishes a later materialization failure from an unknown commit.
        attribution_committed = True
        run_materialize_resource_serving(
            engine,
            start_date=start_date,
            end_date=end_date,
            vendor=source.vendor,
            account_id=source.account_id,
            **({"transaction_guard": transaction_guard,
                "publication_complete": publication_complete,
                "publication_guard": publication_guard,
                "materialization_version": materialization_version} if transaction_guard else {}),
        )
        return RefreshAttributionSummary(
            vendor=source.vendor,
            account_id=source.account_id,
            start_date=start_date,
            end_date=end_date,
            rows_deleted=rows_deleted,
            rows_inserted=rows_inserted,
            dry_run=False,
        )
    except Exception as exc:
        if (split_day or transaction_guard) and isinstance(exc, StatementError):
            # Staged INSERT parameters can include employee identities and billing details.
            exc.hide_parameters = True
        if transaction_guard:
            LOG.error("Guarded attribution refresh failed (%s)", type(exc).__name__)
        else:
            LOG.exception("refresh_cost_attribution_from_summary failed")
        try:
            with engine.begin() as connection:
                if transaction_guard:
                    transaction_guard(connection)  # Do not poison a successor/completed binding.
                if split_day:
                    state = _owned_split_state(connection, job_name, watermark["run_id"])
                    mark_failure = state and (state.last_status == "running" or
                                              (state.last_status == "succeeded" and attribution_committed))
                else:
                    state = state_store.get_job_state(connection, job_name)
                    mark_failure = attribution_committed or (state and state.last_status == "running")
                if mark_failure:
                    state_store.mark_job_failed(connection, job_name, watermark,
                                                type(exc).__name__ if transaction_guard else repr(exc))
        except Exception:  # noqa: BLE001 - bookkeeping must not mask the original failure
            LOG.warning("Could not persist attribution failure state; preserving original error")
        raise


def _watermark(*, vendor: str, account_id: str, start_date: date, end_date: date) -> dict[str, Any]:
    return {
        "vendor": vendor,
        "account_id": account_id,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
    }


def _invalidate_resource_serving_publications(connection, params: dict[str, Any]) -> None:
    if not resource_current.enabled() and _table_exists(connection, "cost_resource_serving_publication"):
        connection.execute(_INVALIDATE_NATIVE_RESOURCE_SERVING_PUBLICATIONS, params)


def _table_exists(connection, table_name: str) -> bool:
    # Publication tables are optional during rolling schema upgrades; if absent,
    # there is no published data to invalidate.
    if connection.dialect.name == "sqlite":
        statement = text(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = :table_name
            """
        )
    else:
        statement = text(
            """
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = DATABASE() AND table_name = :table_name
            LIMIT 1
            """
        )
    return connection.execute(statement, {"table_name": table_name}).first() is not None


def _validate_tcms_allocation_table(engine: Engine, table_name: str) -> None:
    quoted_table = _quote_table_identifier(table_name)
    with engine.begin() as connection:
        connection.execute(text(f"SELECT 1 FROM {quoted_table} LIMIT 1")).first()


def _positive_rowcount(rowcount: int | None) -> int:
    if rowcount is None or rowcount < 0:
        return 0
    return rowcount


def _summary_insert_statements(
    *,
    source: CostAttributionSource,
    tcms_allocation_table: str | None,
):
    if source.vendor not in _TCMS_ALLOCATION_VENDORS or not tcms_allocation_table:
        return (_INSERT_ATTRIBUTION_DAILY_FROM_SUMMARY,)
    quoted_tcms_table = _quote_table_identifier(tcms_allocation_table)
    return (_build_insert_attribution_daily_from_summary_with_tcms(quoted_tcms_table),)


def _owned_split_state(connection, job_name, run_id):
    # A locking read and the success/failure update belong to the same transaction.
    if connection.dialect.name == "sqlite":
        connection.execute(text("UPDATE cost_job_state SET job_name=job_name WHERE job_name=:name"),
                           {"name": job_name})
    state = state_store.get_job_state(connection, job_name, for_update=True)
    return state if state and state.watermark.get("run_id") == run_id else None


def _consistent_reads(connection):
    # SQLite's legacy transaction control otherwise starts only at the first DML.
    sql = "BEGIN" if connection.dialect.name == "sqlite" else "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
    connection.execute(text(sql))


def _row_digest(row):
    # Raw SQL scalars (including Decimal/date/None). Tuple repr quotes and escapes
    # text, preserving field boundaries/types; never truncate or round amounts.
    return hashlib.sha256(repr(tuple(row)).encode("utf-8")).digest()


def _split_summaries(connection, params, ids=None):
    sql = """SELECT summary.*, MIN(id) OVER (PARTITION BY source_row_hash) AS hash_group
        FROM cost_bq_export_summary_daily summary
        WHERE vendor=:vendor AND account_id=:account_id AND usage_date=:start_date"""
    statement = text(sql + (" AND id IN :ids" if ids is not None else "") + " ORDER BY hash_group, id")
    if ids is not None:
        statement = statement.bindparams(bindparam("ids", expanding=True))
    return connection.execute(statement.execution_options(yield_per=16), {**params, "ids": ids})


def _summary_digest(connection, params, manifest=None):
    digest = hashlib.sha256()
    with _split_summaries(connection, params) as result:
        for _, group in groupby(result, key=lambda row: row.hash_group):
            entries = []
            for row in group:
                signature = _row_digest(row)
                digest.update(signature)
                if manifest is not None:
                    if len(entries) >= _SPLIT_MAX_HASH_GROUP_IDS:
                        raise RuntimeError("AWS split attribution hash group exceeds ID limit")
                    entries.append((row.id, signature))
            if manifest is not None:
                _dump_spooled_row(manifest, {"entries": entries})
    return digest.digest()


def _reference_digest(connection, params, quoted_table):
    # Exact SQL inputs, including the global normalized-identity fallback. An
    # apparently unrelated roster edit can introduce/remove an ambiguous match.
    signatures = []
    for sql in (
        f"""SELECT {_ALLOCATION_SOURCE_COLUMNS} FROM {quoted_table} allocation_raw
            WHERE vendor=:vendor AND (account_id IS NULL OR account_id=:account_id)
              AND :start_date BETWEEN COALESCE(valid_from, '1900-01-01') AND COALESCE(valid_to, '9999-12-31')
            ORDER BY id""",
        "SELECT id, email, github_id, en_name, group_id, manager_id FROM roster_employees ORDER BY id",
        "SELECT id, manager_id FROM roster_groups WHERE is_active=1 ORDER BY id",
    ):
        digest = hashlib.sha256()
        with connection.execute(text(sql).execution_options(yield_per=32), params) as result:
            for row in result:
                digest.update(_row_digest(row))
        signatures.append(digest.digest())
    return tuple(signatures)


def _split_id_batches(manifest):
    # Groups use the DB's collation, even when their IDs are far apart.
    batch = []
    for record in _iter_spooled_rows(manifest):
        entries = record["entries"]
        if batch and len(batch) + len(entries) > _SPLIT_ATTRIBUTION_BATCH_SIZE:
            yield batch
            batch = []
        batch.extend(entries)
    if batch:
        yield batch


def _split_totals(rows, *, output_spool=None):
    # Compare within lineage *and* currency/scope, not just a grand total (which
    # would miss two offsetting errors). Preserve SQL SUM's all-NULL result.
    staged = output_spool is not None
    count = 0
    totals = defaultdict(lambda: [0, None, None, None, None])
    with localcontext() as ctx:
        ctx.prec = 80  # MySQL DECIMAL supports up to 65 digits.
        for row in rows:
            if staged:
                _dump_spooled_row(output_spool, row)
            count += 1
            key = (row["vendor"], row["account_id"], row["usage_date"], row["currency"],
                   row["source_summary_row_hash" if staged else "source_row_hash"])
            total = totals[key]
            total[0] += row["source_rows"] if staged else 1
            for i, field in enumerate(("list_cost", "effective_cost", "credit_amount", "net_cost"), 1):
                if row[field] is not None:
                    total[i] = (total[i] or Decimal(0)) + Decimal(str(row[field]))
    return count, totals


def _verified_summary_rows(result, batch):
    for row, entry in zip_longest(result, batch):
        if row is None or entry != (row.id, _row_digest(row)):
            raise RuntimeError("AWS split attribution inputs changed during calculation")
        yield row._mapping


def _split_output_rows(connection, select, params):
    with connection.execute(select.execution_options(yield_per=16), params) as result:
        for row in result.mappings():
            yield dict(row)


def _stage_split_day(engine, params, quoted_table, spool):
    select = _build_tcms_select(quoted_table, batch_by_id=True)
    with tempfile.TemporaryFile("w+b") as manifest:
        def capture(connection):
            _consistent_reads(connection)
            manifest.seek(0)
            manifest.truncate()
            return _summary_digest(connection, params, manifest), _reference_digest(connection, params, quoted_table)

        inputs = replay_safe_transaction(engine, capture)

        def calculate(connection, segment, offset):
            _consistent_reads(connection)
            spool.seek(offset)
            spool.truncate()  # A lost read/COMMIT ACK must not append the segment twice.
            if _reference_digest(connection, params, quoted_table) != inputs[1]:
                raise RuntimeError("AWS split attribution inputs changed during calculation")
            # Close the unbuffered summary cursor before starting TCMS queries on
            # this same snapshot. Retain only fixed-size per-lineage controls.
            segment_ids = [row_id for batch in segment for row_id, _ in batch]
            with _split_summaries(connection, params, segment_ids) as result:
                controls = [
                    _split_totals(_verified_summary_rows(islice(result, len(batch)), batch))[1]
                    for batch in segment
                ]
            count = 0
            for batch, expected in zip(segment, controls, strict=True):
                ids = [row_id for row_id, _ in batch]
                output = _split_output_rows(connection, select, {**params, "summary_ids": ids})
                staged, actual = _split_totals(output, output_spool=spool)
                count += staged
                if actual != expected:
                    raise RuntimeError("AWS split attribution lineage, counts or costs do not reconcile")
            return count

        count = seen = 0
        processed = hashlib.sha256()
        batches = _split_id_batches(manifest)
        while segment := list(islice(batches, _SPLIT_BATCHES_PER_SNAPSHOT)):
            count += replay_safe_transaction(engine, partial(calculate, segment=segment, offset=spool.tell()))
            for batch in segment:
                seen += len(batch)
                for _, signature in batch:
                    processed.update(signature)
        if processed.digest() != inputs[0]:
            raise RuntimeError("AWS split attribution staged manifest does not cover captured inputs")
        LOG.info("AWS split attribution staged: summary_rows=%s staged_rows=%s spool_bytes=%s", seen, count, spool.tell())
    return inputs, count


def _publish_split_day(engine, params, quoted_table, inputs, spool, count, job_name, watermark):
    def publish(connection):
        _consistent_reads(connection)
        assert_legacy_scope(connection, params['vendor'], params['account_id'],
                            params['start_date'], params['end_date'])
        state = _owned_split_state(connection, job_name, watermark["run_id"])
        if state and state.last_status == "succeeded":  # The preceding COMMIT's ACK was lost.
            return state.watermark["rows_deleted"], count
        if not state or state.last_status != "running":
            raise RuntimeError("AWS split attribution run superseded")
        if (_summary_digest(connection, params), _reference_digest(connection, params, quoted_table)) != inputs:
            raise RuntimeError("AWS split attribution inputs changed before publication")
        deleted = connection.execute(_DELETE_ATTRIBUTION_DAILY, params)
        written = offset = 0
        batch = []
        for row in _iter_spooled_rows(spool):  # rewind inside each transaction attempt
            batch.append(row)
            if len(batch) >= 500 or spool.tell() - offset >= _SPLIT_INSERT_BYTES:
                connection.execute(_INSERT_SPLIT_VALUES, batch)
                written += len(batch)
                batch = []
                offset = spool.tell()
        if batch:
            connection.execute(_INSERT_SPLIT_VALUES, batch)
            written += len(batch)
        if written != count:
            raise RuntimeError("AWS split attribution staged row count changed")
        _invalidate_resource_serving_publications(connection, params)
        rows_deleted = _positive_rowcount(deleted.rowcount)
        state_store.mark_job_succeeded(connection, job_name, {**watermark, "rows_deleted": rows_deleted})
        return rows_deleted, written

    return replay_safe_transaction(engine, publish)


@dataclass(frozen=True, repr=False)
class Aws8728DayCalculation:
    """Private in-memory candidate; never serialize billing projections to disk."""

    source: CostAttributionSource
    usage_date: date
    summary_digest: str
    lookup_digest: str
    rows: tuple[dict, ...] = field(repr=False)


def _aws8728_source(source):
    return (source.vendor, source.account_id, source.schema_version) == (
        'aws', '296171618728', 'pub_ci_qa_usd_v1')


def _aws8728_summaries(connection, params):
    digest, summaries = hashlib.sha256(), []
    with connection.execute(text('SELECT * FROM cost_bq_export_summary_daily '
            'WHERE vendor=:vendor AND account_id=:account_id AND usage_date=:start_date '
            'ORDER BY id').execution_options(yield_per=1000), params) as result:
        for row in result:
            digest.update(_row_digest(row))
            summaries.append(dict(row._mapping))
    return digest.hexdigest(), summaries


def calculate_aws8728_day(connection, *, source: CostAttributionSource, usage_date: date,
                          tcms_allocation_table: str) -> Aws8728DayCalculation:
    """SELECT-only calculation in the caller's single RR snapshot; no guard/write/commit.

    Caller opens the consistent transaction before calling (also for read-only live
    verification). This function neither starts a transaction nor owns its lifetime.
    Candidate rows stay in RAM. A later write must independently guard and recheck
    both full summary facts and the public reference digest in its own transaction.
    """
    from cost_insight.jobs.sync_pub_ci_qa_billing import reference_digest

    if not _aws8728_source(source) or type(usage_date) is not date or not connection.in_transaction():
        raise ValueError('AWS8728 L4 single-day consistent transaction required')
    if connection.dialect.name != 'sqlite' and connection.get_isolation_level() != 'REPEATABLE READ':
        raise ValueError('AWS8728 calculation requires REPEATABLE READ')
    quoted = _quote_table_identifier(tcms_allocation_table)
    params = {'vendor': source.vendor, 'account_id': source.account_id,
              'start_date': usage_date, 'end_date': usage_date}
    lookup = reference_digest(connection, source, tcms_allocation_table)
    fingerprint, summaries = _aws8728_summaries(connection, params)
    expected, indexed = {}, []
    for row in summaries:
        lineage = row['source_row_hash']
        if (row['source_schema_version'] != source.schema_version or not lineage or lineage in expected
                or row['currency'] != 'USD' or row['list_cost'] is None
                or any(row[k] is not None for k in ('effective_cost', 'credit_amount', 'net_cost'))):
            raise ValueError('AWS8728 summary profile/lineage/USD/NULL contract changed')
        tags = json.loads(row['vendor_tags_json']) if row['vendor_tags_json'] else {}
        if not isinstance(tags, dict) or (tags.get('shared_pool') is not None
                                        and not isinstance(tags['shared_pool'], str)):
            raise ValueError('AWS8728 summary shared_pool is not canonical')
        indexed.append((tags.get('shared_pool'), row['id']))
        expected[lineage] = row
    if not expected:
        raise ValueError('AWS8728 calculation requires nonempty complete day')
    pools = defaultdict(list)
    rules = text(f'SELECT id,{_ALLOCATION_MATCH_TAGS_JSON} AS tags FROM {quoted} allocation_raw '
                 'WHERE vendor=:vendor AND (account_id IS NULL OR account_id=:account_id)')
    for row in connection.execute(rules, params):
        tags = json.loads(row.tags) if row.tags is not None else None
        key = tags.get('shared_pool') if isinstance(tags, dict) else None
        # Non-string/absent rule pools cannot safely be pruned.
        pools[key if isinstance(key, str) else None].append(row.id)
    indexed.sort(key=lambda pair: (pair[0] is not None, pair[0] or '', pair[1]))
    select = _build_tcms_select(quoted, batch_by_id=True, aws8728=True)
    output = []
    stable = ('usage_date', 'vendor', 'account_id', 'service_name', 'sku_name', 'usage_type',
              'cost_driver_key', 'region', 'org', 'repo', 'target_branch', 'resource_name',
              'vendor_tags_json', 'namespace', 'workload_name', 'workload_type', 'author')
    for offset in range(0, len(indexed), 1000):
        batch = indexed[offset:offset + 1000]
        keys = {key for key, _ in batch} | {None}
        rule_ids = sorted(rule for key in keys for rule in pools[key])
        rows = connection.execute(select, {**params, 'summary_ids': [i for _, i in batch],
                                           'rule_ids': rule_ids}).mappings()
        for row in rows:
            original = expected.pop(row['source_summary_row_hash'], None)
            if (original is None or row['source_rows'] != 1 or row['currency'] != 'USD'
                    or any(row[k] is not None for k in ('effective_cost', 'credit_amount', 'net_cost'))
                    or Decimal(str(row['list_cost'])) != Decimal(str(original['list_cost']))
                    or any(row[k] != original[k] for k in stable)
                    or row['source_allocation_scope'] != (original['source_allocation_scope'] or 'direct')):
                raise ValueError('AWS8728 output projection/lineage/q9/NULL mismatch')
            output.append(dict(row))
    if expected:
        raise ValueError('AWS8728 output omits summary lineage')
    return Aws8728DayCalculation(source, usage_date, fingerprint, lookup, tuple(output))


def _quote_table_identifier(table_name: str) -> str:
    parts = table_name.split(".")
    if len(parts) not in {1, 2}:
        raise ValueError("tcms allocation table must be table or database.table")
    for part in parts:
        if not part or not part.replace("_", "").isalnum() or part[0].isdigit():
            raise ValueError(f"Invalid tcms allocation table identifier: {table_name!r}")
    return ".".join(f"`{part}`" for part in parts)


def normalized_identity_sql(expression: str) -> str:
    base = f"SUBSTRING_INDEX(LOWER(COALESCE({expression}, '')), '@', 1)"
    return (
        "REPLACE("
        "REPLACE("
        "REPLACE("
        f"REPLACE({base}, '-', ''), "
        "'.', ''), "
        "'_', ''), "
        "' ', '')"
    )


def source_owner_email_sql(expression: str) -> str:
    """Decode the source label email form before roster matching."""
    return f"REPLACE({expression}, '_at_', '@')"


_COUNT_SUMMARY_DETAILS = text(
    """
    SELECT COUNT(*)
    FROM cost_bq_export_summary_daily
    WHERE usage_date BETWEEN :start_date AND :end_date
      AND vendor = :vendor
      AND account_id = :account_id
    """
)


_INVALIDATE_NATIVE_RESOURCE_SERVING_PUBLICATIONS = text(
    """
    DELETE FROM cost_resource_serving_publication
    WHERE basis_key = 'native'
      AND vendor = :vendor AND account_id = :account_id
      AND usage_date BETWEEN :start_date AND :end_date
    """
)
_DELETE_ATTRIBUTION_DAILY = text(
    """
    DELETE FROM cost_attribution_daily
    WHERE usage_date BETWEEN :start_date AND :end_date
      AND vendor = :vendor
      AND account_id = :account_id
    """
)


_SUMMARY_SOURCE_OWNER = source_owner_email_sql("summary.owner")
_SUMMARY_OWNER_IDENTITY = "NULLIF(TRIM(summary.owner), '')"
_PVC_MAPPING_AUTHOR_IDENTITY = "NULLIF(TRIM(pvc_mapping.author), '')"
_SUMMARY_AUTHOR_IDENTITY = (
    "COALESCE(NULLIF(TRIM(summary.author), ''), "
    f"{_PVC_MAPPING_AUTHOR_IDENTITY})"
)
_SUMMARY_AUTHOR_FROM_PVC = (
    f"NULLIF(TRIM(summary.author), '') IS NULL AND {_PVC_MAPPING_AUTHOR_IDENTITY} IS NOT NULL"
)
_SUMMARY_MATCH_IDENTITY = (
    "COALESCE(NULLIF(TRIM(summary.author), ''), "
    f"{_PVC_MAPPING_AUTHOR_IDENTITY}, {_SUMMARY_OWNER_IDENTITY})"
)
_SUMMARY_IDENTITY_IS_OWNER = (
    f"{_SUMMARY_AUTHOR_IDENTITY} IS NULL AND {_SUMMARY_OWNER_IDENTITY} IS NOT NULL"
)
_NORMALIZED_SUMMARY_IDENTITY = normalized_identity_sql(_SUMMARY_MATCH_IDENTITY)


def _roster_email_match_sql(employee: str, identity: str) -> str:
    return f"""
(
  LOWER({employee}.email) = LOWER({identity})
  OR LOWER(SUBSTRING_INDEX({employee}.email, '@', 1)) = LOWER({identity})
)
""".strip()


def _roster_normalized_match_sql(employee: str, identity: str) -> str:
    return f"""
(
  {identity} = {normalized_identity_sql(f'{employee}.github_id')}
  OR {identity} = {normalized_identity_sql(f"SUBSTRING_INDEX({employee}.email, '@', 1)")}
  OR {identity} = {normalized_identity_sql(f'{employee}.en_name')}
)
""".strip()


# TiDB does not allow subqueries in ON conditions. Materialize this roster-only
# lookup once, then join it by normalized match identity.
_UNIQUE_FALLBACK_EMPLOYEE = f"""
(
  SELECT candidates.match_identity, MIN(candidates.employee_id) AS employee_id
  FROM (
    SELECT {normalized_identity_sql('github_id')} AS match_identity, id AS employee_id
    FROM roster_employees
    UNION ALL
    SELECT {normalized_identity_sql("SUBSTRING_INDEX(email, '@', 1)")} AS match_identity, id AS employee_id
    FROM roster_employees
    UNION ALL
    SELECT {normalized_identity_sql('en_name')} AS match_identity, id AS employee_id
    FROM roster_employees
  ) candidates
  WHERE candidates.match_identity <> ''
  GROUP BY candidates.match_identity
  HAVING COUNT(DISTINCT candidates.employee_id) = 1
)
""".strip()
_SUMMARY_EMAIL_EMPLOYEE_MATCH = _roster_email_match_sql(
    "email_employee", _SUMMARY_MATCH_IDENTITY
)
_SUMMARY_NORMALIZED_EMPLOYEE_MATCH = _roster_normalized_match_sql(
    "normalized_employee", _NORMALIZED_SUMMARY_IDENTITY
)
_NORMALIZED_BASE_IDENTITY = normalized_identity_sql("base.match_identity")
_BASE_EMAIL_EMPLOYEE_MATCH = _roster_email_match_sql("email_employee", "base.match_identity")
_BASE_NORMALIZED_EMPLOYEE_MATCH = _roster_normalized_match_sql(
    "normalized_employee", _NORMALIZED_BASE_IDENTITY
)
_SUMMARY_AUTHOR_OVERRIDE_EMAIL = f"""
CASE LOWER({_SUMMARY_AUTHOR_IDENTITY})
  WHEN 'flaky-claw' THEN 'yinsu@pingcap.com'
  WHEN 'ti-chi-bot' THEN 'wei.zheng@pingcap.com'
  ELSE NULL
END
""".strip()
_BASE_IDENTITY_OVERRIDE_EMAIL = """
CASE LOWER(base.match_identity)
  WHEN 'flaky-claw' THEN 'yinsu@pingcap.com'
  WHEN 'ti-chi-bot' THEN 'wei.zheng@pingcap.com'
  ELSE NULL
END
""".strip()


def _json_tag_value_sql(expression: str, key: str) -> str:
    return f"JSON_UNQUOTE(JSON_EXTRACT({expression}, '$.{key}'))"


def _json_tag_is_json_null_sql(expression: str, key: str) -> str:
    return f"UPPER(JSON_TYPE(JSON_EXTRACT({expression}, '$.{key}'))) = 'NULL'"


def _allocation_tags_for_match_sql(expression: str) -> str:
    cluster_is_null = _json_tag_is_json_null_sql(expression, "cluster")
    canonical_shared_pool = f"""
COALESCE(
  NULLIF(JSON_UNQUOTE(JSON_EXTRACT({expression}, '$.shared_pool')), 'null'),
  NULLIF(JSON_UNQUOTE(JSON_EXTRACT({expression}, '$.\"shared-pool\"')), 'null')
)
""".strip()
    tags_with_canonical_shared_pool = f"""
CASE
  WHEN {canonical_shared_pool} IS NULL
    THEN JSON_REMOVE({expression}, '$.tenant', '$.shared_pool', '$.\"shared-pool\"')
  ELSE JSON_SET(
    JSON_REMOVE({expression}, '$.tenant', '$.shared_pool', '$.\"shared-pool\"'),
    '$.shared_pool', {canonical_shared_pool}
  )
END
""".strip()
    return f"""
CASE
  WHEN {cluster_is_null} THEN JSON_REMOVE(({tags_with_canonical_shared_pool}), '$.cluster')
  ELSE ({tags_with_canonical_shared_pool})
END
""".strip()


_SUMMARY_SHARED_POOL = _json_tag_value_sql("summary.vendor_tags_json", "shared_pool")
_SUMMARY_CLUSTER = _json_tag_value_sql("summary.vendor_tags_json", "cluster")
_SUMMARY_IS_SPLIT_SOURCE = "summary.source_schema_version IN ('aws_split_cost_v1', 'pub_ci_qa_usd_v1')"


def _summary_tags_for_match_sql(
    tags_expression: str = "summary.vendor_tags_json",
    author_expression: str = "summary.author",
    schema_expression: str = "summary.source_schema_version",
    owner_expression: str = "summary.owner",
) -> str:
    author = f"NULLIF(TRIM({author_expression}), '')"
    return f"""
CASE
  WHEN {author} IS NULL
    OR ({schema_expression} IN ('aws_split_cost_v1', 'pub_ci_qa_usd_v1') AND {owner_expression} IS NOT NULL)
    OR JSON_EXTRACT({tags_expression}, '$.usedby') IS NOT NULL
    THEN {tags_expression}
  ELSE JSON_SET(COALESCE({tags_expression}, JSON_OBJECT()), '$.usedby', {author})
END
""".strip()


_SUMMARY_MATCH_TAGS_JSON = _summary_tags_for_match_sql()
_ALLOCATION_MATCH_CLUSTER = _json_tag_value_sql(
    "allocation.match_tags_json", "cluster"
)
_ALLOCATION_MATCH_TAGS_JSON = _allocation_tags_for_match_sql(
    "allocation_raw.vendor_tags_json"
)
# AWS billing adapters normalize the vendor tenant tag into summary.org.
_ALLOCATION_MATCH_TENANT = f"""
CASE
  WHEN {_json_tag_is_json_null_sql('allocation_raw.vendor_tags_json', 'tenant')} THEN NULL
  ELSE {_json_tag_value_sql('allocation_raw.vendor_tags_json', 'tenant')}
END
""".strip()
_ALLOCATION_SOURCE_COLUMNS = """
allocation_raw.id,
allocation_raw.vendor,
allocation_raw.account_id,
allocation_raw.vendor_tags_json,
allocation_raw.icost_owner_email AS owner_email,
allocation_raw.icost_service AS service,
NULLIF(TRIM(allocation_raw.icost_project), '') AS project,
allocation_raw.icost_service_exec_id AS service_exec_id,
allocation_raw.valid_from,
allocation_raw.valid_to
""".strip()
_MATCHED_OWNER = """
COALESCE(
  override_employee.email,
  github_employee.email,
  email_employee.email,
  normalized_employee.email,
  override_employee.en_name,
  github_employee.en_name,
  email_employee.en_name,
  normalized_employee.en_name
)
""".strip()
_TCMS_OWNER = f"""
CASE
  WHEN base.identity_kind IN ('owner_email', 'source_label') THEN base.match_identity
  ELSE {_MATCHED_OWNER}
END
""".strip()


_INSERT_ATTRIBUTION_DAILY_FROM_SUMMARY = text(
    f"""
    INSERT INTO cost_attribution_daily (
      usage_date,
      vendor,
      account_id,
      service_name,
      sku_name,
      usage_type,
      cost_driver_key,
      region,
      org,
      repo,
      target_branch,
      resource_name,
      vendor_tags_json,
      source_allocation_scope,
      namespace,
      workload_name,
      workload_type,
      author,
      owner,
      service,
      project,
      service_exec_id,
      attribution_key,
      attribution_source,
      attribution_status,
      employee_id,
      group_id,
      manager_id,
      usage_seconds,
      list_cost,
      effective_cost,
      credit_amount,
      net_cost,
      currency,
      source_rows,
      dimension_hash,
      source_summary_row_hash
    )
    SELECT
      attributed.usage_date,
      attributed.vendor,
      attributed.account_id,
      attributed.service_name,
      attributed.sku_name,
      attributed.usage_type,
      attributed.cost_driver_key,
      attributed.region,
      attributed.org,
      attributed.repo,
      attributed.target_branch,
      attributed.resource_name,
      attributed.vendor_tags_json,
      attributed.source_allocation_scope,
      attributed.namespace,
      attributed.workload_name,
      attributed.workload_type,
      attributed.author,
      attributed.owner,
      attributed.service,
      attributed.project,
      attributed.service_exec_id,
      attributed.attribution_key,
      attributed.attribution_source,
      attributed.attribution_status,
      attributed.employee_id,
      attributed.group_id,
      attributed.manager_id,
      NULL AS usage_seconds,
      SUM(attributed.list_cost) AS list_cost,
      SUM(attributed.effective_cost) AS effective_cost,
      SUM(attributed.credit_amount) AS credit_amount,
      SUM(attributed.net_cost) AS net_cost,
      attributed.currency AS currency,
      COUNT(*) AS source_rows,
      SHA2(
        CONCAT_WS(
          '|',
          DATE_FORMAT(attributed.usage_date, '%Y-%m-%d'),
          COALESCE(attributed.vendor, ''),
          COALESCE(attributed.account_id, ''),
          COALESCE(attributed.service_name, ''),
          COALESCE(attributed.sku_name, ''),
          COALESCE(attributed.usage_type, ''),
          COALESCE(attributed.cost_driver_key, ''),
          COALESCE(attributed.region, ''),
          COALESCE(attributed.org, ''),
          COALESCE(attributed.repo, ''),
          COALESCE(attributed.target_branch, ''),
          COALESCE(attributed.resource_name, ''),
          COALESCE(attributed.vendor_tags_json, ''),
          COALESCE(attributed.source_allocation_scope, 'direct'),
          COALESCE(attributed.namespace, ''),
          COALESCE(attributed.workload_name, ''),
          COALESCE(attributed.workload_type, ''),
          COALESCE(attributed.author, ''),
          COALESCE(attributed.owner, ''),
          COALESCE(attributed.service, ''),
          COALESCE(attributed.project, ''),
          COALESCE(attributed.service_exec_id, ''),
          COALESCE(attributed.currency, 'USD'),
          COALESCE(attributed.attribution_key, ''),
          COALESCE(attributed.attribution_source, ''),
          COALESCE(attributed.attribution_status, ''),
          COALESCE(CAST(attributed.employee_id AS CHAR), ''),
          COALESCE(CAST(attributed.group_id AS CHAR), ''),
          COALESCE(CAST(attributed.manager_id AS CHAR), ''),
          COALESCE(attributed.source_summary_row_hash, '')
        ),
        256
      ) AS dimension_hash,
      attributed.source_summary_row_hash
    FROM (
      SELECT
        summary.usage_date,
        summary.vendor,
        summary.account_id,
        summary.service_name,
        summary.sku_name,
        summary.usage_type,
        summary.cost_driver_key,
        summary.region,
        COALESCE(summary.org, pvc_mapping.org) AS org,
        COALESCE(summary.repo, pvc_mapping.repo) AS repo,
        summary.target_branch,
        summary.resource_name,
        summary.vendor_tags_json,
        COALESCE(summary.source_allocation_scope, 'direct') AS source_allocation_scope,
        summary.namespace,
        summary.workload_name,
        summary.workload_type,
        {_SUMMARY_AUTHOR_IDENTITY} AS author,
        {_MATCHED_OWNER} AS owner,
        summary.service,
        summary.project,
        summary.service_exec_id,
        summary.source_row_hash AS source_summary_row_hash,
        CASE
          WHEN COALESCE(
            override_employee.id,
            github_employee.id,
            email_employee.id,
            normalized_employee.id
          ) IS NOT NULL THEN CONCAT(
            'employee:',
            CAST(COALESCE(
              override_employee.id,
              github_employee.id,
              email_employee.id,
              normalized_employee.id
            ) AS CHAR)
          )
          WHEN {_SUMMARY_MATCH_IDENTITY} IS NOT NULL THEN CONCAT(
            CASE WHEN {_SUMMARY_IDENTITY_IS_OWNER} THEN 'owner:' ELSE 'author:' END,
            LOWER({_SUMMARY_MATCH_IDENTITY})
          )
          ELSE 'unattributed'
        END AS attribution_key,
        CASE
          WHEN {_SUMMARY_IDENTITY_IS_OWNER} AND github_employee.id IS NOT NULL THEN 'owner_github'
          WHEN {_SUMMARY_IDENTITY_IS_OWNER} AND email_employee.id IS NOT NULL THEN 'owner_email'
          WHEN {_SUMMARY_IDENTITY_IS_OWNER} AND normalized_employee.id IS NOT NULL THEN 'owner_normalized'
          WHEN {_SUMMARY_IDENTITY_IS_OWNER} THEN 'owner_label'
          WHEN override_employee.id IS NOT NULL AND {_SUMMARY_AUTHOR_FROM_PVC} THEN 'pvc_pod_override'
          WHEN github_employee.id IS NOT NULL AND {_SUMMARY_AUTHOR_FROM_PVC} THEN 'pvc_pod_github'
          WHEN email_employee.id IS NOT NULL AND {_SUMMARY_AUTHOR_FROM_PVC} THEN 'pvc_pod_email'
          WHEN normalized_employee.id IS NOT NULL AND {_SUMMARY_AUTHOR_FROM_PVC} THEN 'pvc_pod_normalized'
          WHEN override_employee.id IS NOT NULL THEN 'author_override'
          WHEN github_employee.id IS NOT NULL THEN 'author_github'
          WHEN email_employee.id IS NOT NULL THEN 'author_email'
          WHEN normalized_employee.id IS NOT NULL THEN 'author_normalized'
          WHEN {_SUMMARY_AUTHOR_FROM_PVC} THEN 'pvc_pod_author'
          WHEN {_SUMMARY_AUTHOR_IDENTITY} IS NOT NULL THEN 'author_label'
          ELSE 'missing_author'
        END AS attribution_source,
        CASE
          WHEN COALESCE(
            override_employee.id,
            github_employee.id,
            email_employee.id,
            normalized_employee.id
          ) IS NOT NULL THEN 'matched'
          WHEN {_SUMMARY_MATCH_IDENTITY} IS NOT NULL THEN 'unmatched'
          ELSE 'unattributed'
        END AS attribution_status,
        COALESCE(
          override_employee.id,
          github_employee.id,
          email_employee.id,
          normalized_employee.id
        ) AS employee_id,
        COALESCE(
          override_employee.group_id,
          github_employee.group_id,
          email_employee.group_id,
          normalized_employee.group_id
        ) AS group_id,
        COALESCE(
          override_employee.manager_id,
          github_employee.manager_id,
          email_employee.manager_id,
          normalized_employee.manager_id,
          matched_group.manager_id
        ) AS manager_id,
        summary.list_cost,
        summary.effective_cost,
        summary.credit_amount,
        summary.net_cost,
        summary.currency
      FROM cost_bq_export_summary_daily summary
      LEFT JOIN (
        SELECT
          vendor,
          account_id,
          persistent_volume_name,
          MAX(author) AS author,
          MAX(org) AS org,
          MAX(repo) AS repo
        FROM cost_kubernetes_pvc_pod_mapping
        GROUP BY vendor, account_id, persistent_volume_name
        HAVING COUNT(DISTINCT pod_uid) = 1
           AND MAX(author) IS NOT NULL
           AND MAX(author) <> ''
      ) pvc_mapping
        ON summary.vendor = 'gcp'
       AND NULLIF(TRIM(summary.author), '') IS NULL
       AND summary.resource_name IS NOT NULL
       AND LOWER(summary.resource_name) LIKE 'pvc-%'
       AND pvc_mapping.vendor = summary.vendor
       AND pvc_mapping.account_id = summary.account_id
       AND pvc_mapping.persistent_volume_name = summary.resource_name
      LEFT JOIN roster_employees override_employee
        ON {_SUMMARY_AUTHOR_IDENTITY} IS NOT NULL
       AND override_employee.email IS NOT NULL
       AND LOWER(override_employee.email) = LOWER({_SUMMARY_AUTHOR_OVERRIDE_EMAIL})
      LEFT JOIN roster_employees github_employee
        ON override_employee.id IS NULL
       AND {_SUMMARY_MATCH_IDENTITY} IS NOT NULL
       AND github_employee.github_id IS NOT NULL
       AND LOWER(github_employee.github_id) = LOWER({_SUMMARY_MATCH_IDENTITY})
      LEFT JOIN ({_UNIQUE_FALLBACK_EMPLOYEE}) unique_fallback_employee
        ON github_employee.id IS NULL
       AND {_SUMMARY_MATCH_IDENTITY} IS NOT NULL
       AND {_NORMALIZED_SUMMARY_IDENTITY} <> ''
       AND unique_fallback_employee.match_identity = {_NORMALIZED_SUMMARY_IDENTITY}
      LEFT JOIN roster_employees email_employee
        ON unique_fallback_employee.employee_id = email_employee.id
       AND email_employee.email IS NOT NULL
       AND {_SUMMARY_EMAIL_EMPLOYEE_MATCH}
      LEFT JOIN roster_employees normalized_employee
        ON email_employee.id IS NULL
       AND unique_fallback_employee.employee_id = normalized_employee.id
       AND (
         normalized_employee.github_id IS NOT NULL
         OR normalized_employee.email IS NOT NULL
         OR normalized_employee.en_name IS NOT NULL
       )
       AND {_SUMMARY_NORMALIZED_EMPLOYEE_MATCH}
      LEFT JOIN roster_groups matched_group
        ON matched_group.is_active = 1
       AND matched_group.id = COALESCE(
         override_employee.group_id,
         github_employee.group_id,
         email_employee.group_id,
         normalized_employee.group_id
       )
      WHERE summary.usage_date BETWEEN :start_date AND :end_date
        AND summary.vendor = :vendor
        AND summary.account_id = :account_id
    ) attributed
    GROUP BY
      attributed.usage_date,
      attributed.vendor,
      attributed.account_id,
      attributed.service_name,
      attributed.sku_name,
      attributed.usage_type,
      attributed.cost_driver_key,
      attributed.region,
      attributed.org,
      attributed.repo,
      attributed.target_branch,
      attributed.resource_name,
      attributed.vendor_tags_json,
      attributed.source_allocation_scope,
      attributed.namespace,
      attributed.workload_name,
      attributed.workload_type,
      attributed.author,
      attributed.owner,
      attributed.service,
      attributed.project,
      attributed.service_exec_id,
      attributed.currency,
      attributed.attribution_key,
      attributed.attribution_source,
      attributed.attribution_status,
      attributed.employee_id,
      attributed.group_id,
      attributed.manager_id,
      attributed.source_summary_row_hash
    """
)


_TCMS_COLUMNS = (
    "usage_date", "vendor", "account_id", "service_name", "sku_name", "usage_type", "cost_driver_key",
    "region", "org", "repo", "target_branch", "resource_name", "vendor_tags_json", "source_allocation_scope",
    "namespace", "workload_name", "workload_type", "author", "owner", "service", "project", "service_exec_id",
    "attribution_key", "attribution_source", "attribution_status", "allocate_method", "employee_id",
    "group_id", "manager_id", "usage_seconds", "list_cost", "effective_cost", "credit_amount", "net_cost",
    "currency", "source_rows", "dimension_hash", "source_summary_row_hash",
)
_INSERT_TCMS = f"INSERT INTO cost_attribution_daily ({', '.join(_TCMS_COLUMNS)})"
_INSERT_SPLIT_VALUES = text(f"{_INSERT_TCMS} VALUES ({', '.join(':' + col for col in _TCMS_COLUMNS)})")


def _build_insert_attribution_daily_from_summary_with_tcms(tcms_table: str):
    return text(f"{_INSERT_TCMS}{_build_tcms_select(tcms_table).text}")


def _build_tcms_select(tcms_table: str, *, batch_by_id=False, aws8728=False):
    id_filter = "AND summary.id IN :summary_ids" if batch_by_id else ""
    rule_filter = "WHERE allocation_raw.id IN :rule_ids" if aws8728 else ""
    account_allocation = f"""
              SELECT DISTINCT summary.id AS summary_id
              FROM cost_bq_export_summary_daily summary
              JOIN {tcms_table} allocation_raw
                ON allocation_raw.vendor = summary.vendor
               AND allocation_raw.account_id = summary.account_id
               AND allocation_raw.icost_owner_email IS NOT NULL
               AND summary.usage_date >= COALESCE(allocation_raw.valid_from, '1900-01-01')
               AND summary.usage_date <= COALESCE(allocation_raw.valid_to, '9999-12-31')
              WHERE summary.usage_date BETWEEN :start_date AND :end_date
                AND summary.vendor = :vendor
                AND summary.account_id = :account_id
                {id_filter}
            ) account_allocation
              ON account_allocation.summary_id = summary.id"""
    if aws8728:
        # Only the exact single account/day caller may use this constant existence.
        # Do not prune this query: even a nonmatching pool disables author fallback.
        account_allocation = f"""
              SELECT 1 AS summary_id FROM {tcms_table} allocation_raw
              WHERE vendor=:vendor AND account_id=:account_id
                AND icost_owner_email IS NOT NULL
                AND :start_date BETWEEN COALESCE(valid_from, '1900-01-01')
                                    AND COALESCE(valid_to, '9999-12-31') LIMIT 1
            ) account_allocation ON 1=1"""
    statement = text(
        f"""
        SELECT
          attributed.usage_date,
          attributed.vendor,
          attributed.account_id,
          attributed.service_name,
          attributed.sku_name,
          attributed.usage_type,
          attributed.cost_driver_key,
          attributed.region,
          attributed.org,
          attributed.repo,
          attributed.target_branch,
          attributed.resource_name,
          attributed.vendor_tags_json,
          attributed.source_allocation_scope,
          attributed.namespace,
          attributed.workload_name,
          attributed.workload_type,
          attributed.author,
          attributed.owner,
          attributed.service,
          attributed.project,
          attributed.service_exec_id,
          attributed.attribution_key,
          attributed.attribution_source,
          attributed.attribution_status,
          attributed.allocate_method,
          attributed.employee_id,
          attributed.group_id,
          attributed.manager_id,
          NULL AS usage_seconds,
          SUM(attributed.list_cost) AS list_cost,
          SUM(attributed.effective_cost) AS effective_cost,
          SUM(attributed.credit_amount) AS credit_amount,
          SUM(attributed.net_cost) AS net_cost,
          attributed.currency AS currency,
          COUNT(*) AS source_rows,
          CASE
            WHEN attributed.source_allocation_scope <> 'direct'
              OR attributed.namespace IS NOT NULL
              OR attributed.workload_name IS NOT NULL
              OR attributed.workload_type IS NOT NULL
              THEN SHA2(CONCAT_WS(
              '|',
              DATE_FORMAT(attributed.usage_date, '%Y-%m-%d'),
              COALESCE(attributed.vendor, ''),
              COALESCE(attributed.account_id, ''),
              COALESCE(attributed.service_name, ''),
              COALESCE(attributed.sku_name, ''),
              COALESCE(attributed.usage_type, ''),
              COALESCE(attributed.cost_driver_key, ''),
              COALESCE(attributed.region, ''),
              COALESCE(attributed.org, ''),
              COALESCE(attributed.repo, ''),
              COALESCE(attributed.target_branch, ''),
              COALESCE(attributed.resource_name, ''),
              COALESCE(attributed.vendor_tags_json, ''),
              COALESCE(attributed.source_allocation_scope, 'direct'),
              COALESCE(attributed.namespace, ''),
              COALESCE(attributed.workload_name, ''),
              COALESCE(attributed.workload_type, ''),
              COALESCE(attributed.author, ''),
              COALESCE(attributed.owner, ''),
              COALESCE(attributed.service, ''),
              COALESCE(attributed.project, ''),
              COALESCE(attributed.service_exec_id, ''),
              COALESCE(attributed.currency, 'USD'),
              COALESCE(attributed.attribution_key, ''),
              COALESCE(attributed.attribution_source, ''),
              COALESCE(attributed.attribution_status, ''),
              COALESCE(attributed.allocate_method, ''),
              COALESCE(CAST(attributed.employee_id AS CHAR), ''),
              COALESCE(CAST(attributed.group_id AS CHAR), ''),
              COALESCE(CAST(attributed.manager_id AS CHAR), ''),
              COALESCE(attributed.source_summary_row_hash, '')
            ), 256)
            ELSE SHA2(CONCAT_WS(
              '|',
              DATE_FORMAT(attributed.usage_date, '%Y-%m-%d'),
              COALESCE(attributed.vendor, ''),
              COALESCE(attributed.account_id, ''),
              COALESCE(attributed.service_name, ''),
              COALESCE(attributed.sku_name, ''),
              COALESCE(attributed.usage_type, ''),
              COALESCE(attributed.cost_driver_key, ''),
              COALESCE(attributed.region, ''),
              COALESCE(attributed.org, ''),
              COALESCE(attributed.repo, ''),
              COALESCE(attributed.target_branch, ''),
              COALESCE(attributed.resource_name, ''),
              COALESCE(attributed.vendor_tags_json, ''),
              COALESCE(attributed.author, ''),
              COALESCE(attributed.owner, ''),
              COALESCE(attributed.service, ''),
              COALESCE(attributed.project, ''),
              COALESCE(attributed.service_exec_id, ''),
              COALESCE(attributed.currency, 'USD'),
              COALESCE(attributed.attribution_key, ''),
              COALESCE(attributed.attribution_source, ''),
              COALESCE(attributed.attribution_status, ''),
              COALESCE(attributed.allocate_method, ''),
              COALESCE(CAST(attributed.employee_id AS CHAR), ''),
              COALESCE(CAST(attributed.group_id AS CHAR), ''),
              COALESCE(CAST(attributed.manager_id AS CHAR), ''),
              COALESCE(attributed.source_summary_row_hash, '')
            ), 256)
          END AS dimension_hash,
          attributed.source_summary_row_hash
        FROM (
          SELECT
            base.usage_date,
            base.vendor,
            base.account_id,
            base.service_name,
            base.sku_name,
            base.usage_type,
            base.cost_driver_key,
            base.region,
            base.org,
            base.repo,
            base.target_branch,
            base.resource_name,
            base.vendor_tags_json,
            base.source_allocation_scope,
            base.namespace,
            base.workload_name,
            base.workload_type,
            base.author,
            {_TCMS_OWNER} AS owner,
            base.service,
            base.project,
            base.service_exec_id,
            base.source_summary_row_hash,
            CASE
              WHEN COALESCE(
                owner_email_employee.id,
                override_employee.id,
                github_employee.id,
                email_employee.id,
                normalized_employee.id
              ) IS NOT NULL THEN CONCAT(
                'employee:',
                CAST(COALESCE(
                  owner_email_employee.id,
                  override_employee.id,
                  github_employee.id,
                  email_employee.id,
                  normalized_employee.id
                ) AS CHAR)
              )
              WHEN base.identity_kind IN ('owner_email', 'source_label')
                AND base.match_identity IS NOT NULL
                THEN CONCAT('owner_email:', LOWER(base.match_identity))
              WHEN base.identity_kind = 'author' AND base.match_identity IS NOT NULL
                THEN CONCAT('author:', LOWER(base.match_identity))
              ELSE 'unattributed'
            END AS attribution_key,
            CASE
              WHEN base.identity_kind = 'source_label' THEN 'source_label'
              WHEN base.identity_kind = 'owner_email' THEN 'owner_email'
              WHEN override_employee.id IS NOT NULL THEN 'author_override'
              WHEN github_employee.id IS NOT NULL THEN 'author_github'
              WHEN email_employee.id IS NOT NULL THEN 'author_email'
              WHEN normalized_employee.id IS NOT NULL THEN 'author_normalized'
              WHEN base.identity_kind = 'author' THEN 'author_label'
              WHEN base.cluster IS NOT NULL THEN 'missing_label_allocation'
              ELSE 'missing_author'
            END AS attribution_source,
            CASE
              WHEN COALESCE(
                owner_email_employee.id,
                override_employee.id,
                github_employee.id,
                email_employee.id,
                normalized_employee.id
              ) IS NOT NULL THEN 'matched'
              WHEN base.match_identity IS NOT NULL THEN 'unmatched'
              ELSE 'unattributed'
            END AS attribution_status,
            base.allocate_method,
            COALESCE(
              owner_email_employee.id,
              override_employee.id,
              github_employee.id,
              email_employee.id,
              normalized_employee.id
            ) AS employee_id,
            COALESCE(
              owner_email_employee.group_id,
              override_employee.group_id,
              github_employee.group_id,
              email_employee.group_id,
              normalized_employee.group_id
            ) AS group_id,
            COALESCE(
              owner_email_employee.manager_id,
              override_employee.manager_id,
              github_employee.manager_id,
              email_employee.manager_id,
              normalized_employee.manager_id,
              matched_group.manager_id
            ) AS manager_id,
            base.list_cost,
            base.effective_cost,
            base.credit_amount,
            base.net_cost,
            base.currency
          FROM (
            SELECT
              summary.usage_date,
              summary.vendor,
              summary.account_id,
              summary.service_name,
              summary.sku_name,
              summary.usage_type,
              summary.cost_driver_key,
              summary.region,
              summary.org,
              summary.repo,
              summary.target_branch,
              summary.resource_name,
              summary.source_row_hash AS source_summary_row_hash,
              COALESCE(summary.source_allocation_scope, 'direct') AS source_allocation_scope,
              summary.namespace,
              summary.workload_name,
              summary.workload_type,
              CASE
                WHEN summary.source_schema_version = 'pub_ci_qa_usd_v1'
                  OR allocation.id IS NOT NULL OR summary.author IS NULL
                  THEN summary.vendor_tags_json
                ELSE NULL
              END AS vendor_tags_json,
              {_SUMMARY_CLUSTER} AS cluster,
              summary.author,
              CASE
                WHEN {_SUMMARY_IS_SPLIT_SOURCE} AND summary.owner IS NOT NULL THEN {_SUMMARY_SOURCE_OWNER}
                WHEN allocation.id IS NOT NULL THEN allocation.owner_email
                WHEN account_allocation.summary_id IS NULL AND summary.author IS NOT NULL
                  THEN summary.author
                ELSE NULL
              END AS owner,
              CASE
                WHEN {_SUMMARY_IS_SPLIT_SOURCE} AND summary.owner IS NOT NULL THEN {_SUMMARY_SOURCE_OWNER}
                WHEN allocation.id IS NOT NULL THEN allocation.owner_email
                WHEN account_allocation.summary_id IS NULL AND summary.author IS NOT NULL
                  THEN summary.author
                ELSE NULL
              END AS match_identity,
              CASE
                WHEN {_SUMMARY_IS_SPLIT_SOURCE} AND summary.owner IS NOT NULL THEN 'source_label'
                WHEN allocation.id IS NOT NULL THEN 'owner_email'
                WHEN account_allocation.summary_id IS NULL AND summary.author IS NOT NULL THEN 'author'
                ELSE NULL
              END AS identity_kind,
              CASE
                WHEN {_SUMMARY_IS_SPLIT_SOURCE} THEN COALESCE(summary.service, allocation.service)
                ELSE allocation.service
              END AS service,
              CASE
                WHEN {_SUMMARY_IS_SPLIT_SOURCE}
                  THEN COALESCE(summary.project, allocation.project, allocation.tenant_project)
                ELSE COALESCE(allocation.project, allocation.tenant_project)
              END AS project,
              CASE
                WHEN {_SUMMARY_IS_SPLIT_SOURCE} THEN COALESCE(summary.service_exec_id, allocation.service_exec_id)
                ELSE allocation.service_exec_id
              END AS service_exec_id,
              CASE
                WHEN {_SUMMARY_IS_SPLIT_SOURCE} AND summary.owner IS NOT NULL THEN 'direct_label'
                WHEN allocation.id IS NULL THEN NULL
                WHEN {_ALLOCATION_MATCH_CLUSTER} IS NOT NULL THEN 'logical'
                ELSE 'vendor_tag'
              END AS allocate_method,
              summary.list_cost,
              summary.effective_cost,
              summary.credit_amount,
              summary.net_cost,
              summary.currency
            FROM cost_bq_export_summary_daily summary
            LEFT JOIN (
              SELECT *
              FROM (
                SELECT
                  summary.id AS summary_id,
                  allocation.id,
                  allocation.owner_email,
                  allocation.service,
                  allocation.project,
                  allocation.service_exec_id,
                  allocation.match_tags_json,
                  FIRST_VALUE(
                    CASE
                      WHEN JSON_LENGTH(allocation.match_tags_json) = 0
                        AND allocation.match_tenant IS NOT NULL
                        THEN allocation.project
                      ELSE NULL
                    END
                  ) OVER (
                    PARTITION BY summary.id
                    ORDER BY
                      CASE
                        WHEN JSON_LENGTH(allocation.match_tags_json) = 0
                          AND allocation.match_tenant IS NOT NULL
                          THEN 0
                        ELSE 1
                      END,
                      CASE WHEN allocation.account_id = summary.account_id THEN 0 ELSE 1 END,
                      COALESCE(allocation.valid_from, '1900-01-01') DESC,
                      allocation.id DESC
                  ) AS tenant_project,
                  ROW_NUMBER() OVER (
                    PARTITION BY summary.id
                    ORDER BY
                      JSON_LENGTH(allocation.match_tags_json) DESC,
                      CASE WHEN allocation.match_tenant IS NULL THEN 0 ELSE 1 END DESC,
                      CASE WHEN allocation.account_id = summary.account_id THEN 0 ELSE 1 END,
                      COALESCE(allocation.valid_from, '1900-01-01') DESC,
                      allocation.id DESC
                  ) AS match_rank
                FROM cost_bq_export_summary_daily summary
                JOIN (
                  SELECT
                    {_ALLOCATION_SOURCE_COLUMNS},
                    {_ALLOCATION_MATCH_TAGS_JSON} AS match_tags_json,
                    {_ALLOCATION_MATCH_TENANT} AS match_tenant
                  FROM {tcms_table} allocation_raw
                  {rule_filter}
                ) allocation
                  ON allocation.vendor = summary.vendor
                 AND (allocation.account_id IS NULL OR allocation.account_id = summary.account_id)
                 AND allocation.match_tags_json IS NOT NULL
                 AND (
                   allocation.match_tenant IS NOT NULL
                   OR JSON_LENGTH(allocation.match_tags_json) > 0
                   OR (
                     allocation.account_id = summary.account_id
                     AND allocation.owner_email IS NOT NULL
                     AND UPPER(JSON_TYPE(allocation.vendor_tags_json)) = 'OBJECT'
                     AND JSON_LENGTH(allocation.vendor_tags_json) = 0
                   )
                 )
                 AND (allocation.match_tenant IS NULL OR allocation.match_tenant = summary.org)
                 AND (
                   JSON_LENGTH(allocation.match_tags_json) = 0
                   OR (
                     ({_SUMMARY_MATCH_TAGS_JSON}) IS NOT NULL
                     AND JSON_CONTAINS(
                       ({_SUMMARY_MATCH_TAGS_JSON}),
                       allocation.match_tags_json
                     )
                   )
                 )
                 AND summary.usage_date >= COALESCE(allocation.valid_from, '1900-01-01')
                 AND summary.usage_date <= COALESCE(allocation.valid_to, '9999-12-31')
                WHERE summary.usage_date BETWEEN :start_date AND :end_date
                  AND summary.vendor = :vendor
                  AND summary.account_id = :account_id
                  {id_filter}
              ) ranked_allocation
              WHERE match_rank = 1
            ) allocation
              ON allocation.summary_id = summary.id
            LEFT JOIN (
              {account_allocation}
            WHERE summary.usage_date BETWEEN :start_date AND :end_date
              AND summary.vendor = :vendor
              AND summary.account_id = :account_id
              {id_filter}
          ) base
          LEFT JOIN roster_employees owner_email_employee
            ON base.identity_kind IN ('owner_email', 'source_label')
           AND base.match_identity IS NOT NULL
           AND owner_email_employee.email IS NOT NULL
           AND LOWER(owner_email_employee.email) = LOWER(base.match_identity)
          LEFT JOIN roster_employees override_employee
            ON base.identity_kind = 'author'
           AND base.match_identity IS NOT NULL
           AND override_employee.email IS NOT NULL
           AND LOWER(override_employee.email) = LOWER({_BASE_IDENTITY_OVERRIDE_EMAIL})
          LEFT JOIN roster_employees github_employee
            ON override_employee.id IS NULL
           AND base.identity_kind = 'author'
           AND base.match_identity IS NOT NULL
           AND github_employee.github_id IS NOT NULL
           AND LOWER(github_employee.github_id) = LOWER(base.match_identity)
          LEFT JOIN ({_UNIQUE_FALLBACK_EMPLOYEE}) unique_fallback_employee
            ON github_employee.id IS NULL
           AND base.identity_kind = 'author'
           AND base.match_identity IS NOT NULL
           AND {_NORMALIZED_BASE_IDENTITY} <> ''
           AND unique_fallback_employee.match_identity = {_NORMALIZED_BASE_IDENTITY}
          LEFT JOIN roster_employees email_employee
            ON unique_fallback_employee.employee_id = email_employee.id
           AND email_employee.email IS NOT NULL
           AND {_BASE_EMAIL_EMPLOYEE_MATCH}
          LEFT JOIN roster_employees normalized_employee
            ON email_employee.id IS NULL
           AND unique_fallback_employee.employee_id = normalized_employee.id
           AND (
             normalized_employee.github_id IS NOT NULL
             OR normalized_employee.email IS NOT NULL
             OR normalized_employee.en_name IS NOT NULL
           )
           AND {_BASE_NORMALIZED_EMPLOYEE_MATCH}
          LEFT JOIN roster_groups matched_group
            ON matched_group.is_active = 1
           AND matched_group.id = COALESCE(
             owner_email_employee.group_id,
             override_employee.group_id,
             github_employee.group_id,
             email_employee.group_id,
             normalized_employee.group_id
           )
        ) attributed
        GROUP BY
          attributed.usage_date,
          attributed.vendor,
          attributed.account_id,
          attributed.service_name,
          attributed.sku_name,
          attributed.usage_type,
          attributed.cost_driver_key,
          attributed.region,
          attributed.org,
          attributed.repo,
          attributed.target_branch,
          attributed.resource_name,
          attributed.vendor_tags_json,
          attributed.source_allocation_scope,
          attributed.namespace,
          attributed.workload_name,
          attributed.workload_type,
          attributed.author,
          attributed.owner,
          attributed.service,
          attributed.project,
          attributed.service_exec_id,
          attributed.currency,
          attributed.attribution_key,
          attributed.attribution_source,
          attributed.attribution_status,
          attributed.allocate_method,
          attributed.employee_id,
          attributed.group_id,
          attributed.manager_id,
          attributed.source_summary_row_hash
        """
    )
    if aws8728:
        statement = statement.bindparams(bindparam("rule_ids", expanding=True))
    return statement.bindparams(bindparam("summary_ids", expanding=True)) if batch_by_id else statement
