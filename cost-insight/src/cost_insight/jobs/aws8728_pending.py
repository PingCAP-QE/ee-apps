"""Explicit one-day old-protocol handoff; never a scheduled or automatic recovery.

The operator supplies the original private FrozenBillingDay and an independently
approved full snapshot/permit. No source fetch, schema change or fact repair.
Writers must be quiesced externally: no protocol can fence an unguarded old binary.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import text

from cost_insight.common.db_retry import replay_safe_transaction
from cost_insight.jobs import resource_current as current
from cost_insight.jobs import sync_pub_ci_qa_billing as product
from cost_insight.jobs.refresh_attribution_daily import _table_exists
from cost_insight.sources.pub_ci_qa_billing_export import (
    FrozenBillingDay,
    canonical_json,
    freeze_billing_day,
)

ACCOUNT = '296171618728'
DAY = date(2026, 12, 7)
HANDOFF_ID = 'aws8728-2026-12-07-old-pending-v1'
AUDIT_NAME = 'pub_billing_handoff:aws:296171618728:2026-12-07'
# Exact approved identities, never inferred from a prefix or calculation time.
RETIRED_PREVIOUS_SHA = '71aea70e725b7cd2b514e999a7f2a0d96711485c990b37d7ff157a563573259d'
RETIRED_SERVING_COUNTS = {
    RETIRED_PREVIOUS_SHA: 6719,
    '53a4c77d55770ca9c9eb9405dc2ed492dbdc1a0ec73315742f823abd1736b345': 6718,
    '8f920ad92a1e2cdd464765806823bdeb52bd526f7f30993a61c417061a4580af': 6718,
    'f2e3d4ce68b15a357f841a9dee8213b7185d3965e7dec9267552c724488fa05d': 6718,
}
FACTS = (product.SUMMARY, product.DETAIL, product.ATTRIBUTION, product.SERVING, product.PUBLICATION)
_DETAIL_METADATA = {'source_schema_version', 'is_split_source', 'summary_resource_name',
    'summary_vendor_tags_json', 'cluster_name', 'cluster_location', 'kubernetes_cost_class',
    'kubernetes_residual_type', 'kubernetes_cost_component'}


def digest(value):
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def matches(frozen):
    return (frozen.scope.vendor, frozen.scope.account_id, frozen.scope.usage_date) == ('aws', ACCOUNT, DAY)


def _raw_state(c, name, *, lock=False):
    suffix = ' FOR UPDATE' if lock and c.dialect.name != 'sqlite' else ''
    row = c.execute(text('SELECT * FROM cost_job_state WHERE job_name=:name' + suffix),
                    {'name': name}).mappings().first()
    return json.loads(canonical_json(dict(row))) if row else None


def _watermark(row):
    value = row['watermark_json']
    return json.loads(value) if isinstance(value, str) else value


def _fact_scope(c, table):
    if table != product.SERVING or c.dialect.name == 'sqlite':
        return table, product.SCOPE
    indexed = table + ' FORCE INDEX(idx_resource_serving_owner_date)'
    edges = [c.execute(text('SELECT basis_key FROM ' + indexed + f' ORDER BY basis_key {order} LIMIT 1'))
             .scalar_one_or_none() for order in ('ASC', 'DESC')]
    _require(edges in (['native', 'native'], [None, None]), 'Unknown serving basis domain; candidate reconciliation required')
    return indexed, "basis_key='native' AND " + product.SCOPE


def _rows(c, table, frozen, *, lock=False):
    indexed, predicate = _fact_scope(c, table)
    suffix = ' FOR UPDATE' if lock and c.dialect.name != 'sqlite' else ''
    return c.execute(text(f'SELECT * FROM {indexed} WHERE {predicate}' + suffix).execution_options(yield_per=1000),
                     product._params(frozen))


def fact_digests(c, frozen, tables=FACTS):
    """Full-column multiset hashes only; neither source nor projected rows persist."""
    _require(matches(frozen), 'Exact AWS8728 2026-12-07 handoff scope required')
    result = {}
    for table in tables:
        with _rows(c, table, frozen) as rows:
            hashes = sorted(digest(dict(row)) for row in rows.mappings())
        result[table] = {'count': len(hashes), 'digest': digest(hashes)}
    return result


def _serving_inventory(c, frozen, *, successor=None, lock=False):
    groups, versions = {}, {}
    with _rows(c, product.SERVING, frozen, lock=lock) as rows:
        for row in rows.mappings():
            version = row['materialization_version']
            _require(row['basis_key'] == 'native' and isinstance(version, str) and bool(version),
                     'Unapproved serving candidate identity')
            if version == successor:
                continue
            sha = hashlib.sha256(version.encode()).hexdigest()
            groups.setdefault(sha, []).append(digest(dict(row)))
            versions[sha] = version
    all_hashes = sorted(h for hashes in groups.values() for h in hashes)
    return ({'count': len(all_hashes), 'digest': digest(all_hashes)},
            {sha: {'count': len(hashes), 'digest': digest(sorted(hashes))} for sha, hashes in groups.items()},
            versions)


def _approved_retired(snapshot):
    groups = snapshot.get('retired_serving_versions', {})
    if not snapshot['facts'][product.SERVING]['count']:
        _require(not groups, 'Empty serving snapshot has retired versions')
        return False
    _require({sha: group['count'] for sha, group in groups.items()} == RETIRED_SERVING_COUNTS
        and sum(group['count'] for group in groups.values()) == snapshot['facts'][product.SERVING]['count'],
        'Exact four approved retired serving versions/counts required')
    previous = _watermark(snapshot['state']).get('previous_publication_version')
    _require(isinstance(previous, str) and hashlib.sha256(previous.encode()).hexdigest() == RETIRED_PREVIOUS_SHA,
             'Approved retired previous publication changed')
    return True


def _verify_retired(c, frozen, binding, state, snapshot):
    # FOR UPDATE is a current read in TiDB, not the transaction's earlier RR image.
    facts, groups, versions = _serving_inventory(c, frozen,
        successor=binding['materialization_version'], lock=True)
    complete = state.watermark.get('stage') == 'complete'
    _require(state.watermark.get('previous_publication_version')
        == _watermark(snapshot['state'])['previous_publication_version'], 'Retired previous publication changed')
    _require((not groups if complete else groups == snapshot['retired_serving_versions']
        and facts == snapshot['facts'][product.SERVING]), 'Approved retired serving full facts changed')
    return versions


def cleanup_handoff_serving(c, frozen, binding, state):
    """After final publication checks only, inside the existing completion transaction."""
    if not matches(frozen) or not state.watermark.get('handoff_id'):
        return False
    record = _audit(c)['record']  # The completion guard already verified the audit link.
    snapshot = record['old_snapshot']
    if not _approved_retired(snapshot):
        return False
    _require(record['permit'].get('retired_serving_cleanup') == 'delete_on_complete',
             'Retired serving cleanup not authorized')
    versions = _verify_retired(c, frozen, binding, state, snapshot)
    for sha, version in versions.items():
        result = c.execute(text(f'DELETE FROM {product.SERVING} WHERE {product.SCOPE} '
            "AND basis_key='native' AND materialization_version=:retired_version"),
            {**product._params(frozen), 'retired_version': version})
        _require(result.rowcount == snapshot['retired_serving_versions'][sha]['count'],
                 'Retired serving cleanup row count changed')
    _require(not _serving_inventory(c, frozen, successor=binding['materialization_version'], lock=True)[1],
             'Retired serving cleanup incomplete')
    return True


def _old_protocol(c, frozen, *, lock=False):
    _require(matches(frozen) and not current.enabled(), 'Handoff requires exact old-protocol AWS8728 day')
    w = product._window(frozen)
    _require(_raw_state(c, current.job_name(w), lock=lock) is None,
             'Associated current control exists; separate protocol reconciliation required')
    suffix = ' FOR UPDATE' if lock and c.dialect.name != 'sqlite' else ''
    for table in (current.DAILY, current.PUBLICATION):
        # TiDB metadata reads can end AS OF snapshots; both deployed tables are required.
        if c.dialect.name != 'sqlite' or _table_exists(c, table):
            _require(c.execute(text(f'SELECT 1 FROM {table} WHERE ' + current.where() + ' LIMIT 1' + suffix),
                               w).first() is None, 'Associated current candidate/publication exists')


def inspect_aws8728_pending(c, frozen: FrozenBillingDay) -> dict:
    """Nonlocking SELECT-only evidence with original projection/full-fact checks.

    Caller owns the RR snapshot and approval. Each input table is read once;
    JSON formatting and deployed DATETIME(0) rounding are normalized only for
    projection comparison. Original precision stays bound by input_digest.
    """
    _old_protocol(c, frozen)
    _require(frozen.complete_result is True and bool(frozen.summaries),
             'Nonempty complete original input required')
    checked = freeze_billing_day(frozen.scope, (json.loads(row)['source'] for row in frozen._source_rows_json),
        complete_result=frozen.complete_result, revision=frozen.revision)
    _require(checked == frozen, 'Original frozen input or projection changed')
    serving, versions, _ = _serving_inventory(c, frozen)
    facts = {**_input_digests(c, frozen, verify_projection=True),
        **fact_digests(c, frozen, (product.ATTRIBUTION, product.PUBLICATION)), product.SERVING: serving}
    registry = c.execute(text('SELECT * FROM cost_sources WHERE vendor=:vendor AND account_id=:account_id'),
                         product._params(frozen)).mappings().one()
    return json.loads(canonical_json({'state': _raw_state(c, product._state_name(frozen)),
        'queue': _raw_state(c, product._queue_name(frozen)), 'registry': dict(registry), 'facts': facts,
        **({'retired_serving_versions': versions} if versions else {})}))


def _input_digests(c, frozen, *, verify_projection):
    digests = {}
    for table, projected in ((product.SUMMARY, frozen.summaries), (product.DETAIL, frozen.details)):
        expected = {row['source_row_hash']: row for row in projected} if verify_projection else {}
        _require(not verify_projection or len(expected) == len(projected), 'Original input duplicate lineage')
        hashes = []
        with _rows(c, table, frozen) as result:
            for stored in result.mappings():
                hashes.append(digest(dict(stored)))
                if not verify_projection:
                    continue
                original = expected.pop(stored['source_row_hash'], None)
                _require(original is not None, 'Written input lineage changed')
                for key, value in original.items():
                    if key == 'is_split_source' or (table == product.DETAIL and key in _DETAIL_METADATA):
                        _require(stored.get(key) is None, 'Adapter-only metadata unexpectedly persisted')
                        continue
                    _require(key in stored, 'Written input projection column missing')
                    actual = stored[key]
                    if key == 'source_export_time' and isinstance(value, datetime) and c.dialect.name == 'mysql':
                        value = value.replace(microsecond=0) + timedelta(seconds=value.microsecond >= 500000)
                    if isinstance(value, (Decimal, int, float)):
                        equal = actual is not None and Decimal(str(actual)) == Decimal(str(value))
                    elif key.endswith('_json') and value is not None:
                        equal = actual is not None and json.loads(actual) == json.loads(value)
                    else:
                        equal = canonical_json(actual) == canonical_json(value)
                    _require(equal, 'Written original input projection changed')
        _require(not expected, 'Written input coverage changed')
        digests[table] = {'count': len(hashes), 'digest': digest(sorted(hashes))}
    return digests


def _cas(c, old, watermark, status):
    # JSON equality uses TiDB's native NULL-safe comparison, not string formatting.
    predicates, params = [], {'wm': canonical_json(watermark), 'status': status}
    for key, value in old.items():
        bind = f'old_{key}'
        params[bind] = canonical_json(value) if isinstance(value, dict) else value
        rhs = f'CAST(:{bind} AS JSON)' if key == 'watermark_json' and c.dialect.name != 'sqlite' else f':{bind}'
        predicates.append(f'{key} {"IS" if c.dialect.name == "sqlite" else "<=>"} {rhs}')
    result = c.execute(text('UPDATE cost_job_state SET watermark_json=:wm,last_status=:status,'
        'updated_at=CURRENT_TIMESTAMP WHERE ' + ' AND '.join(predicates)), params)
    _require(result.rowcount == 1, 'Handoff full state/queue CAS lost')


def _audit(c):
    row = _raw_state(c, AUDIT_NAME, lock=True)
    if row is None:
        return None
    payload = _watermark(row)
    _require(row['last_status'] == 'succeeded' and set(payload) == {'record', 'record_digest'}
        and digest(payload['record']) == payload['record_digest'], 'Handoff audit damaged')
    return payload


def verify_handoff(c, frozen, binding, state, *, replacing_complete=False):
    """Called by the real public guard, including ordinary replay and completion."""
    if not matches(frozen):
        return
    audit = _audit(c)
    marked = state.watermark.get('handoff_id') or state.watermark.get('handoff_record_digest')
    if audit is None:
        _require(not marked, 'Handoff audit missing')
        return
    record = audit['record']
    if record['new_binding']['binding_digest'] != state.watermark.get('binding_digest') and not marked:
        _require(bool(state.watermark.get('binding_digest')), 'Handoff successor state missing')
        return  # A later normally authorized complete correction, not this handoff.
    _old_protocol(c, frozen, lock=True)
    _require(record['new_binding'] == binding and state.watermark.get('handoff_id') == HANDOFF_ID
        and state.watermark.get('handoff_record_digest') == audit['record_digest']
        and state.watermark.get('queue_stamp') == record['new_generation'], 'Handoff binding/audit/generation changed')
    _require(binding['input_digest'] == record['old_binding']['input_digest'], 'Handoff original input changed')
    if replacing_complete:
        _require(state.watermark.get('stage') == 'complete' and state.last_status == 'succeeded',
                 'Pending handoff cannot be replaced')
    else:
        _require(binding['input_digest'] == frozen.input_digest, 'Handoff original input changed')
    retired = _approved_retired(record['old_snapshot'])
    if retired:
        _require(record['permit'].get('retired_serving_cleanup') == 'delete_on_complete',
                 'Retired serving cleanup not authorized')
        _verify_retired(c, frozen, binding, state, record['old_snapshot'])
    for table, version_column in ((product.SERVING, 'materialization_version'),
                                  (product.PUBLICATION, 'active_materialization_version')):
        if retired and table == product.SERVING:
            continue
        indexed, predicate = _fact_scope(c, table)
        suffix = ' FOR UPDATE' if retired and c.dialect.name != 'sqlite' else ''
        _require(c.execute(text(f'SELECT 1 FROM {indexed} WHERE {predicate} AND '
            f"(basis_key IS NULL OR basis_key<>'native' OR {version_column} IS NULL OR "
            f'{version_column}<>:version) LIMIT 1' + suffix),
            {**product._params(frozen), 'version': binding['materialization_version']}).first() is None,
            'Unapproved successor output candidate exists')
    inputs = (product.SUMMARY, product.DETAIL)
    _require(_input_digests(c, frozen, verify_projection=not replacing_complete)
             == {t: record['old_snapshot']['facts'][t] for t in inputs},
             'Handoff original full input facts changed')
    # _guard also verifies exact queue generation/profile/binding or complete+pointer.
    # Ordinary reads protect the visible snapshot, not arbitrary concurrent writers.


def handoff_aws8728_pending(engine, frozen, *, old_binding, authority, lookup_digest,
                            approved_snapshot, permit):
    """Atomic state/queue CAS + append-only audit; no fact writes, no protocol switch."""
    _require(matches(frozen), 'Exact AWS8728 2026-12-07 handoff scope required')
    product._validate(frozen, authority)
    product._assert_target(engine, authority)
    _require(authority.revision == frozen.revision == old_binding.get('revision'), 'Original revision changed')
    new = product._binding(frozen, old_binding['owner'], old_binding['run_id'], lookup_digest,
                           authority, old_binding['tcms_allocation_table'])
    retired = _approved_retired(approved_snapshot)
    _require(permit == {'handoff_id': HANDOFF_ID, 'scope': ['aws', ACCOUNT, DAY.isoformat()],
        'old_binding': old_binding['binding_digest'], 'old_owner': old_binding['owner'],
        'old_run_id': old_binding['run_id'], 'input_digest': frozen.input_digest,
        'new_lookup': lookup_digest, 'new_authorization_id': authority.authorization_id,
        'old_snapshot_digest': digest(approved_snapshot), 'new_binding_digest': new['binding_digest'],
        'preserve_complete_days': ['2026-12-01', '2026-12-06'], 'writers_quiesced': True,
        **({'retired_serving_cleanup': 'delete_on_complete'} if retired else {})},
        'Explicit AWS8728 handoff permit mismatch')
    stable = set(new) - {'binding_digest', 'materialization_version', 'lookup_digest', 'authorization_id', 'predecessor'}
    _require(set(old_binding) == set(new) and all(old_binding[k] == new[k] for k in stable)
        and new['predecessor'] == old_binding['binding_digest']
        and new['authorization_id'] != old_binding['authorization_id']
        and new['lookup_digest'] != old_binding['lookup_digest'], 'Distinct new authority/lookup with original identity required')
    base = {k: v for k, v in old_binding.items() if k not in {'binding_digest', 'materialization_version'}}
    _require(digest(base) == old_binding['binding_digest']
        and old_binding['materialization_version'] == 'pub_' + digest(base)[:60], 'Old binding damaged')
    request = digest({'permit': permit, 'old_binding': old_binding, 'new_binding': new, 'snapshot': approved_snapshot})

    def apply(c):
        _old_protocol(c, frozen, lock=True)
        product._assert_registry(c, frozen)
        state = _raw_state(c, product._state_name(frozen), lock=True)
        queue = _raw_state(c, product._queue_name(frozen), lock=True)
        audit = _audit(c)
        if audit:
            _require(audit['record']['request_digest'] == request, 'Handoff replay request changed')
            current_state, _ = product._guard(c, frozen, new, allow_complete=True)
            return dict(current_state.watermark)
        _require(inspect_aws8728_pending(c, frozen) == approved_snapshot, 'Approved old snapshot changed')
        _require(state is not None and queue is not None, 'Old pending state/queue missing')
        wm = _watermark(state)
        _require(state['last_status'] in {'running', 'failed'} and wm.get('stage') == 'pending'
            and wm.get('serving_protocol', 'old') == 'old'
            and all(wm.get(k) == v for k, v in old_binding.items())
            and {'queue_stamp', 'previous_publication_version'} <= wm.keys(), 'Old owned protocol/binding/pending changed')
        product._assert_queue(product.state_store.get_job_state(c, product._queue_name(frozen)), wm, old_binding)
        _require(not approved_snapshot['facts'][product.PUBLICATION]['count']
            and (retired or not approved_snapshot['facts'][product.SERVING]['count']),
            'Unapproved publication/serving candidate exists')
        _require(product.reference_digest(c, frozen.scope, new['tcms_allocation_table']) == lookup_digest,
                 'New handoff lookup drifted')
        generation = uuid4().hex
        _require(generation != wm['queue_stamp'], 'Handoff generation did not advance')
        record = {'permit': permit, 'old_binding': old_binding, 'new_binding': new,
            'old_snapshot': approved_snapshot, 'new_generation': generation, 'request_digest': request}
        record_digest = digest(record)
        payload = canonical_json({'record': record, 'record_digest': record_digest})
        _require(len(payload.encode()) <= 64 * 1024, 'Handoff audit exceeds bounded state budget')
        _cas(c, queue, {'generation': generation, 'profile': product.PROFILE,
                       'binding_digest': new['binding_digest']}, 'pending')
        # Only INSERT is exposed for this deterministic audit key. Reentry verifies
        # it; no upsert/update/delete API can silently rewrite the approved baseline.
        c.execute(text('INSERT INTO cost_job_state(job_name,watermark_json,last_status) '
                       "VALUES(:name,:wm,'succeeded')"), {'name': AUDIT_NAME, 'wm': payload})
        successor = {**new, 'stage': 'pending', 'queue_stamp': generation,
            'previous_publication_version': wm['previous_publication_version'],
            'handoff_id': HANDOFF_ID, 'handoff_record_digest': record_digest}
        _cas(c, state, successor, 'running')
        product._guard(c, frozen, new)
        return successor

    try:
        return replay_safe_transaction(engine, apply)
    except Exception as error:
        current.hide_statement_parameters(error)
        raise


def resume_aws8728_pending(engine, frozen, **kwargs):
    """Explicit handoff/reentry through the existing refresh and publication chain."""
    state = handoff_aws8728_pending(engine, frozen, **kwargs)
    authority = kwargs['authority']
    return product.sync_billing_day(engine, frozen, owner=state['owner'], run_id=state['run_id'],
        lookup_digest=kwargs['lookup_digest'], authority=authority, enabled=True,
        tcms_allocation_table=state['tcms_allocation_table'])
