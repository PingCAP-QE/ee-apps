"""Explicit, frozen-input public billing replacement and native publication.

No scheduled discovery or automatic cutover. A day cannot be destructive merely
because a SELECT finished: complete scope/revision and predecessor authority are
separate operator inputs. The local-fixture authority cannot target production.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import partial
from itertools import islice

from sqlalchemy import inspect, text
from sqlalchemy.exc import StatementError

from cost_insight.common.db_retry import replay_safe_transaction
from cost_insight.jobs import resource_current as current
from cost_insight.jobs import state_store
from cost_insight.jobs.cost_sources import get_cost_source
from cost_insight.jobs.daily_attribution import enqueue_days
from cost_insight.jobs.refresh_attribution_daily import (
    _TCMS_ALLOCATION_VENDORS,
    CostAttributionSource,
    _quote_table_identifier,
    run_refresh_cost_attribution_from_summary,
)
from cost_insight.jobs.sync_gcp_billing_summary import _write_summary_rows
from cost_insight.jobs.sync_gcp_unmatched_resources import _write_unmatched_resource_rows
from cost_insight.sources.pub_ci_qa_billing_export import (
    CUTOVER,
    F04,
    F04_TAG,
    PROFILE,
    USEDBY_KEYS,
    FrozenBillingDay,
    canonical_json,
    freeze_billing_day,
    parse_labels,
    validate_billing_account,
)

SUMMARY = 'cost_bq_export_summary_daily'
DETAIL = 'cost_unmatched_resource_daily'
PUBLICATION = 'cost_resource_serving_publication'
SERVING = 'cost_resource_serving_daily'
ATTRIBUTION = 'cost_attribution_daily'
CURRENT_PROTOCOL = 'current_v1'


def _window(frozen):
    s = frozen.scope
    return current.window(s.vendor, s.account_id, s.usage_date)


def verify_current_publication(connection, scope, watermark):
    """Validate actual current output plus its exact public completion association."""
    w = current.window(scope.vendor, scope.account_id, scope.usage_date)
    control = current.load(connection, w)
    certificate = current.verify_certificate(connection, w)
    validate_current_receipt(w, watermark, control, certificate)
    if not current.complete(connection, control):
        raise current.CurrentConflict('Public current input dependencies changed')
    return certificate


def validate_current_receipt(w, watermark, control, certificate):
    """Metadata-only continuity check, also used by the bounded daily pre-read."""
    receipt = watermark.get('current_receipt')
    slots = control.get('inputs', {}) if isinstance(control, dict) else {}
    if (not isinstance(receipt, dict) or any(slots.get(kind, {}).get('status') != 'complete'
            for kind in ('S', 'A', 'D'))):
        raise current.CurrentConflict('Public current completion inputs/receipt are incomplete')
    if (not control or control.get('W') != w or not certificate
            or certificate['currency'] != 'USD' or certificate['output_row_count'] < 1
            or certificate['source_row_count'] != slots['S']['completion_proof'].get('row_count')
            or Decimal(str(certificate['total_list_cost'])) != Decimal(slots['S']['completion_proof']['list_cost'])
            or control['mode'] != 'live' or control['writer']['phase'] != 'succeeded'
            or certificate['source_revision'] != control['source_revision']
            or certificate['refresh_epoch'] != control['writer']['epoch']
            or receipt != current.ack_request(control, certificate)
            or receipt != control['ack_receipt']
            or control['queue_fulfilled'] != [receipt['q'], receipt['s']]
            or receipt['q'] != watermark.get('queue_stamp')
            or receipt['run'] != watermark['materialization_version']
            or any(control['inputs'].get(kind, {}).get('completion_proof', {}).get('binding_digest')
                   != watermark['binding_digest'] for kind in ('S', 'D'))
            or slots['A'].get('dependencies') != [receipt['s'], receipt['q']]):
        raise current.CurrentConflict('Public current completion receipt/certificate changed')


@dataclass(frozen=True)
class ReplacementAuthority:
    input_digest: str
    billing_periods: tuple[date, ...]
    revision: str
    authorization_id: str
    predecessor: str | None = None
    complete_day: bool = False
    local_test: bool = False
    legacy_snapshot: dict | None = None

    def __post_init__(self):
        if type(self.complete_day) is not bool or type(self.local_test) is not bool:
            raise ValueError('Replacement authority flags must be explicit booleans')
        if (not isinstance(self.revision, str) or not self.revision.strip()
                or self.revision.strip().lower() in {'unknown', 'none', 'null', 'no_data_unknown', 'observed_empty'}
                or (not self.local_test and self.revision == 'local-fixture')):
            raise ValueError('Replacement authority requires a known revision')

    @classmethod
    def local_fixture(cls, frozen, authorization_id, *, predecessor=None, legacy_snapshot=None):
        return cls(frozen.input_digest, frozen.scope.billing_periods, 'local-fixture',
                   authorization_id, predecessor, True, True, legacy_snapshot)


def _params(frozen):
    s = frozen.scope
    return {'vendor': s.vendor, 'account_id': s.account_id, 'usage_date': s.usage_date}


SCOPE = 'vendor=:vendor AND account_id=:account_id AND usage_date=:usage_date'


def _state_name(frozen):
    s = frozen.scope
    return f'pub_billing:{s.vendor}:{s.account_id}:{s.usage_date.isoformat()}'


def _queue_name(frozen):
    s = frozen.scope
    return f'daily_attribution:{s.vendor}:{s.account_id}:{s.usage_date.isoformat()}'


def _assert_target(engine, authority):
    if authority.local_test and not (
        engine.dialect.name == 'sqlite' or (
            engine.url.host == '127.0.0.1' and engine.url.port == 24085
            and str(engine.url.database).startswith('pubci_impl_')
        )
    ):
        raise ValueError('Local fixture authority requires the explicit isolated local test target')


def _validate(frozen, authority):
    validate_billing_account(frozen.scope.vendor, frozen.scope.account_id)
    if (authority is None or not authority.complete_day or not authority.authorization_id
            or authority.input_digest != frozen.input_digest
            or set(authority.billing_periods) != set(frozen.scope.billing_periods)
            or frozen.complete_result is not True or not frozen.summaries
            or (not authority.local_test and (
                not frozen.revision or frozen.revision != authority.revision))):
        raise ValueError('Complete nonempty day/revision replacement authority is required')
    if frozen.scope.usage_date < CUTOVER:
        raise ValueError('Public billing write is before the cutover usage date')
    # Rebuild from this call's private in-memory input, never from persisted facts.
    checked = freeze_billing_day(frozen.scope, (
        json.loads(row)['source'] for row in frozen._source_rows_json
    ), complete_result=frozen.complete_result, revision=frozen.revision)
    if checked != frozen:
        raise ValueError('Frozen public billing input or projection changed')


def reference_digest(connection, scope, tcms_allocation_table=None):
    """Freeze the actual roster/PVC/TCMS inputs used by attribution, not a label."""
    queries = {
        'roster_employees': 'SELECT id,email,github_id,en_name,group_id,manager_id FROM roster_employees',
        'roster_groups': 'SELECT id,is_active,manager_id FROM roster_groups',
        'pvc': 'SELECT vendor,account_id,persistent_volume_name,pod_uid,author,org,repo '
               'FROM cost_kubernetes_pvc_pod_mapping WHERE vendor=:vendor AND account_id=:account_id',
    }
    if tcms_allocation_table and scope.vendor in ('aws', 'azure'):
        table = _quote_table_identifier(tcms_allocation_table)
        queries[tcms_allocation_table] = (
            'SELECT id,vendor,account_id,vendor_tags_json,icost_owner_email,icost_service,'
            'icost_project,icost_service_exec_id,valid_from,valid_to '
            f'FROM {table} WHERE vendor=:vendor AND (account_id IS NULL OR account_id=:account_id)'
        )
    digest = hashlib.sha256()
    for name, query in sorted(queries.items()):
        rows = connection.execute(text(query), {'vendor': scope.vendor, 'account_id': scope.account_id}).mappings()
        digest.update(canonical_json([name, sorted(canonical_json(dict(row)) for row in rows)]).encode())
    return digest.hexdigest()


def _binding(frozen, owner, run_id, lookup_digest, authority, tcms_allocation_table):
    if any(not isinstance(v, str) or not v or v.strip() != v or len(v) > 128 for v in (owner, run_id, lookup_digest)):
        raise ValueError('Explicit owner/run/lookup binding is required')
    result = {
        'profile': PROFILE, **{k: str(v) for k, v in _params(frozen).items()},
        'billing_periods': sorted(p.isoformat() for p in frozen.scope.billing_periods),
        'input_digest': frozen.input_digest, 'owner': owner, 'run_id': run_id,
        'lookup_digest': lookup_digest, 'tcms_allocation_table': tcms_allocation_table,
        'revision': authority.revision,
        'authorization_id': authority.authorization_id, 'predecessor': authority.predecessor,
        'legacy_snapshot': json.loads(canonical_json(authority.legacy_snapshot)),
    }
    result['binding_digest'] = hashlib.sha256(canonical_json(result).encode()).hexdigest()
    result['materialization_version'] = 'pub_' + result['binding_digest'][:60]
    return result


def _assert_registry(connection, frozen):
    s = frozen.scope
    registered = get_cost_source(connection, vendor=s.vendor, account_id=s.account_id, for_update=True)
    if (not registered or not registered.is_active or registered.source_schema_version != PROFILE
            or registered.source_table != s.table or registered.billing_cutover_usage_date != CUTOVER):
        raise ValueError('Public source requires an explicitly activated exact registry profile/cutover')


def _locked_state(connection, frozen):
    return state_store.get_job_state(connection, _state_name(frozen), for_update=True)


def _guard(connection, frozen, binding, *, allow_complete=False):
    if current.enabled():
        current.lock(connection, _window(frozen))
    _assert_registry(connection, frozen)
    state = _locked_state(connection, frozen)
    if reference_digest(connection, frozen.scope, binding['tcms_allocation_table']) != binding['lookup_digest']:
        raise ValueError('Public billing attribution lookup input changed')
    if not state or state.watermark.get('binding_digest') != binding['binding_digest']:
        raise ValueError('Public billing run is superseded')
    if any(state.watermark.get(k) != v for k, v in binding.items()):
        raise ValueError('Public billing binding changed')
    if state.watermark.get('stage') == 'complete' and not allow_complete:
        raise ValueError('Public binding is already complete; refusing another write phase')
    if state.watermark.get('serving_protocol', 'old') != (CURRENT_PROTOCOL if current.enabled() else 'old'):
        raise ValueError('Public serving protocol cannot change on replay or recovery')
    from cost_insight.jobs.aws8728_pending import verify_handoff
    verify_handoff(connection, frozen, binding, state)
    queue = state_store.get_job_state(connection, _queue_name(frozen), for_update=True)
    if current.enabled():
        control = current.load(connection, _window(frozen))
        if any(control['inputs'].get(kind, {}).get('completion_proof', {}).get('binding_digest')
               != binding['binding_digest'] for kind in ('S', 'D')):
            raise ValueError('Public current input binding changed')
        if state.watermark.get('stage') == 'complete':
            if queue or state.last_status != 'succeeded':
                raise ValueError('Completed public binding has a new queue stamp or changed status')
            verify_current_publication(connection, frozen.scope, state.watermark)
            return state, None
        _assert_queue(queue, state.watermark, binding)
        return state, None
    lock = (' FOR UPDATE' if state.watermark.get('stage') == 'complete'
            and connection.dialect.name != 'sqlite' else '')
    active = connection.execute(text(f"SELECT active_materialization_version FROM {PUBLICATION} "
        f"WHERE {SCOPE} AND basis_key='native'" + lock), _params(frozen)).scalar_one_or_none()
    if active is not None and active != binding['materialization_version']:
        raise ValueError('Public billing publication is superseded')
    if state.watermark.get('stage') == 'complete':
        if queue or active != binding['materialization_version']:
            raise ValueError('Completed public binding has a new queue stamp or changed publication')
    else:
        _assert_queue(queue, state.watermark, binding)
    return state, active


def _assert_queue(queue, watermark, binding):
    generation = queue.watermark.get('generation') if queue else None
    if (not queue or queue.last_status != 'pending'
            or not isinstance(generation, str) or re.fullmatch('[0-9a-f]{32}', generation) is None
            or generation != watermark.get('queue_stamp')
            or queue.watermark.get('profile') != PROFILE
            or queue.watermark.get('binding_digest') != binding['binding_digest']):
        raise ValueError('Public billing queue stamp changed')


def _assert_no_native_orphans_by_group(connection, params, lock):
    """Exact large-GCP account/day only; at most 127 non-NULL groups plus NULL."""
    base = (f' FROM {SERVING} FORCE INDEX(idx_resource_serving_group_date) '
            "WHERE basis_key='native' AND vendor=:vendor AND account_id=:account_id AND group_id")
    last = None
    for index in range(128):
        # Enumeration must not lock historical rows. Registry/day fencing already
        # excludes another protocol writer; only exact target-day checks lock rows.
        after = ' IS NOT NULL' if last is None else '>:last'
        group = connection.execute(text('SELECT group_id' + base + after
            + ' ORDER BY group_id LIMIT 1'), {**params, 'last': last}).scalar_one_or_none()
        if group is None:
            if connection.execute(text('SELECT 1' + base
                    + ' IS NULL AND usage_date=:usage_date LIMIT 1' + lock), params).first():
                raise ValueError('Orphan billing output is not an empty legacy day')
            return
        if index == 127 or type(group) is not int or (last is not None and group <= last):
            raise ValueError('Native orphan group read budget or ordering exceeded')
        last = group
        if connection.execute(text('SELECT 1' + base
                + '=:group_id AND usage_date=:usage_date LIMIT 1' + lock),
                {**params, 'group_id': group}).first():
            raise ValueError('Orphan billing output is not an empty legacy day')


def _legacy_table_exists(connection, table):
    # Optional old outputs are not prerequisites for a fresh current-only deployment.
    return not current.enabled() or inspect(connection).has_table(table)


def _stored_billing_rows(connection, scope, *, for_update=False, legacy=True):
    params = {'vendor': scope.vendor, 'account_id': scope.account_id, 'usage_date': scope.usage_date}
    lock = ' FOR UPDATE' if for_update and connection.dialect.name != 'sqlite' else ''
    stored = {}
    for table in (SUMMARY, DETAIL):
        # Corrections need only predecessor period/profile/lineage.
        columns = '*' if legacy else ('export_partition_date,source_row_hash,source_schema_version'
            if table == SUMMARY else 'export_partition_date,source_summary_row_hash')
        if not legacy and scope.account_id == F04:
            columns += ',vendor_tags_json'
        stored[table] = [dict(row) for row in connection.execute(text(
            f'SELECT {columns} FROM {table} WHERE {SCOPE}' + lock), params).mappings()]
    if not any(stored.values()):
        for table in (ATTRIBUTION, SERVING, PUBLICATION):
            if table in (SERVING, PUBLICATION) and not _legacy_table_exists(connection, table):
                continue
            predicate, index = SCOPE, ''
            if table == SERVING:
                hint = (' FORCE INDEX(idx_resource_serving_owner_date)'
                        if connection.dialect.name != 'sqlite' else '')
                # Only a proven native-only domain permits narrowing the all-basis check.
                edges = [connection.execute(text(
                    f'SELECT basis_key FROM {table}{hint} '
                    f'ORDER BY basis_key {order} LIMIT 1'
                )).scalar_one_or_none() for order in ('ASC', 'DESC')]
                if edges == ['native', 'native']:
                    if (connection.dialect.name == 'mysql' and scope.vendor == 'gcp'
                            and scope.account_id == 'pingcap-testing-account'
                            and scope.usage_date >= CUTOVER):
                        _assert_no_native_orphans_by_group(connection, params, lock)
                        continue
                    predicate += " AND basis_key='native'"
                    index = hint
            if connection.execute(text(
                f'SELECT 1 FROM {table}{index} WHERE {predicate} LIMIT 1' + lock
            ), params).first():
                raise ValueError('Orphan billing output is not an empty legacy day')
    return stored


def _legacy_snapshot(scope, stored):
    allowed = {None, 'gke_cost_allocation_v1'} if scope.vendor == 'gcp' else {None}
    summaries = {(str(row['export_partition_date']), row['source_row_hash']): row
                 for row in stored[SUMMARY]}
    tables = {}
    for table, rows in stored.items():
        for row in rows:
            if (not row.get('export_partition_date') or not row.get('source_row_hash')
                    or (table == SUMMARY and row.get('source_schema_version') not in allowed)):
                raise ValueError('Unknown or mixed legacy billing source; cannot prove old ownership')
            # The real detail schema has no profile column; ownership is summary lineage.
            if table == DETAIL and (str(row['export_partition_date']), row.get('source_summary_row_hash')) not in summaries:
                raise ValueError('Unprovable legacy billing detail lineage')
        tables[table] = {
            'partitions': sorted({str(row['export_partition_date']) for row in rows}),
            'row_count': len(rows),
            'row_digest': hashlib.sha256(canonical_json(sorted(
                hashlib.sha256(canonical_json(row).encode()).hexdigest() for row in rows)).encode()).hexdigest(),
        }
    return {'vendor': scope.vendor, 'account_id': scope.account_id,
            'usage_date': scope.usage_date.isoformat(), 'tables': tables}


def inspect_legacy_billing_day(connection, scope):
    """SELECT-only evidence, NOT replacement approval. Freeze and approve separately.

    Hash every persisted column (including old amounts, keys and timestamps) in
    each exact account/day table. Capture in one approved consistent snapshot;
    no source query, registry activation or authority is created here.
    """
    validate_billing_account(scope.vendor, scope.account_id)
    if scope.usage_date < CUTOVER:
        raise ValueError('Legacy replacement evidence is before the cutover usage date')
    return _legacy_snapshot(scope, _stored_billing_rows(connection, scope))


def _assert_f04_labels(labels, *, inherited=False):
    tags = parse_labels(labels)
    if (not inherited and F04_TAG not in [tags.get(k) for k in USEDBY_KEYS]) or any(
        tags.get(k) not in (None, '', F04_TAG) for k in USEDBY_KEYS
    ):
        raise ValueError('Mixed or unprovable old F04 scope/lineage/tags')


def _assert_old_scope(connection, frozen, binding, previous, previous_version):
    params = _params(frozen)
    stored = _stored_billing_rows(connection, frozen.scope, for_update=True, legacy=not previous)
    if previous:
        if binding['legacy_snapshot'] is not None:
            raise ValueError('L4 correction requires its predecessor, not legacy snapshot authority')
        periods = set(frozen.scope.billing_periods)
        parents = {(str(row['export_partition_date']), row['source_row_hash']) for row in stored[SUMMARY]}
        for table, rows in stored.items():
            for row in rows:
                if ((table == SUMMARY and row.get('source_schema_version') != PROFILE)
                        or (table == DETAIL and (
                            str(row['export_partition_date']), row.get('source_summary_row_hash')) not in parents)):
                    raise ValueError('Unknown or mixed L4 billing source/lineage')
                if date.fromisoformat(str(row['export_partition_date'])) not in periods:
                    raise ValueError('Replacement authority omits an existing billing period')
    else:
        actual = _legacy_snapshot(frozen.scope, stored)
        if binding['legacy_snapshot'] is None:
            if any(stored.values()):
                raise ValueError('Approved legacy snapshot authority is required')
        elif binding['legacy_snapshot'] != actual:
            raise ValueError('Approved legacy snapshot changed or omits old partitions/rows/scope')
    if (_legacy_table_exists(connection, PUBLICATION) and connection.execute(text(
            f"SELECT 1 FROM {PUBLICATION} WHERE {SCOPE} AND basis_key<>'native' LIMIT 1"), params).first()):
        raise ValueError('Non-native publication dependency requires a separate replacement plan')
    # F04 has no whole-account deletion authority when any old lineage is mixed.
    if frozen.scope.account_id == F04:
        hashes = {row['source_row_hash'] for row in stored[SUMMARY]}
        for row in stored[SUMMARY]:
            _assert_f04_labels(row['vendor_tags_json'])
        attribution = connection.execute(text(
            f'SELECT source_summary_row_hash,vendor_tags_json FROM {ATTRIBUTION} WHERE {SCOPE}'
        ), params).mappings()
        for rows in (stored[DETAIL], attribution):
            for row in rows:
                if row['source_summary_row_hash'] not in hashes:
                    raise ValueError('Mixed or unprovable old F04 lineage/tags')
                _assert_f04_labels(row['vendor_tags_json'], inherited=True)
        active_serving = False
        serving = (connection.execute(text(
            f"SELECT materialization_version,representative_labels_json FROM {SERVING} WHERE {SCOPE} AND basis_key='native'"
        ), params).mappings() if _legacy_table_exists(connection, SERVING) else ())
        for row in serving:
            _assert_f04_labels(row['representative_labels_json'])
            active_serving |= row['materialization_version'] == previous_version
        if previous_version and (not active_serving or not hashes):
            raise ValueError('Unprovable old F04 publication')
    # Do not bypass failed/running legacy ownership by inventing a new job key.
    for row in connection.execute(text(
        "SELECT job_name,watermark_json FROM cost_job_state WHERE last_status IN ('running','failed')"
    )).mappings():
        if row['job_name'] == _state_name(frozen):
            continue
        base = row['job_name'].split(':', 1)[0]
        billing_writers = {
            'pub_billing', 'refresh_cost_attribution_from_summary',
            'sync_gcp_billing_summary', 'sync_gcp_unmatched_resources',
            'sync_aws_billing_summary', 'sync_aws_unmatched_resources',
            'sync_azure_billing_summary', 'sync_alibaba_billing_summary',
            'sync_aws_warehouse_daily', 'sync_aws_f04_warehouse_daily', 'sync_azure_warehouse_daily',
            'sync_gcp_kubernetes_workload_allocations', 'sync_aws_kubernetes_workload_allocations',
        }
        if base not in billing_writers:
            continue  # Utilization/GCS state does not own billing facts.
        wm = row['watermark_json']
        wm = json.loads(wm) if isinstance(wm, str) else wm
        vendor, account = frozen.scope.vendor, frozen.scope.account_id
        raw_accounts = wm.get('accounts') or []
        if isinstance(raw_accounts, str):
            raw_accounts = [raw_accounts]
        all_windows = wm.get('windows') or []
        accounts = {wm.get('account_id'), *raw_accounts,
                    *(w.get('account_id') for w in all_windows)}
        scoped_name = row['job_name'].endswith(f':{vendor}:{account}')
        if account not in accounts and not scoped_name:
            continue
        if wm.get('vendor') not in (None, vendor) and not scoped_name:
            continue
        day = frozen.scope.usage_date.isoformat()
        if wm.get('profile') == PROFILE and wm.get('usage_date') != day:
            continue  # A separately locked pending sibling day is not this day's legacy owner.
        windows = [w for w in all_windows if w.get('account_id') == account]
        bounds = windows or [wm]
        for window in bounds:
            start = window.get('start') or window.get('start_date') or window.get('usage_start_date') or window.get('usage_date')
            end = window.get('end') or window.get('end_date') or window.get('usage_end_date') or window.get('usage_date')
            if not start or not end or start <= day <= end:
                raise ValueError('Overlapping failed/running legacy owner requires reconciliation')


def _write_day(connection, frozen, binding, *, require_empty_first_day=False):
    use_current = current.enabled()
    w = _window(frozen)
    existing_control = None
    if use_current:
        existing_control = state_store.get_job_state(connection, current.job_name(w))
        current.lock(connection, w, create_mode='live')
        if binding['predecessor'] is not None or binding['legacy_snapshot'] is not None:
            raise ValueError('Current public imports authorize only new days, not corrections or history')
    _assert_registry(connection, frozen)
    if frozen.scope.vendor in _TCMS_ALLOCATION_VENDORS and not binding['tcms_allocation_table']:
        raise ValueError(f'tcms_allocation_table is required for {frozen.scope.vendor} attribution refresh')
    if reference_digest(connection, frozen.scope, binding['tcms_allocation_table']) != binding['lookup_digest']:
        raise ValueError('Public billing attribution lookup input changed')
    name = _state_name(frozen)
    conflict = ('ON CONFLICT(job_name) DO NOTHING' if connection.dialect.name == 'sqlite'
                else 'ON DUPLICATE KEY UPDATE job_name=VALUES(job_name)')
    connection.execute(text("INSERT INTO cost_job_state(job_name,watermark_json,last_status) "
                            "VALUES(:name,'{}','never') " + conflict), {'name': name})
    state = _locked_state(connection, frozen)
    from cost_insight.jobs.aws8728_pending import verify_handoff
    replacing_handoff = (state.watermark.get('handoff_id')
                         and state.watermark.get('binding_digest') != binding['binding_digest'])
    prior_binding = {k: state.watermark.get(k) for k in binding} if replacing_handoff else binding
    # A completed predecessor has different private input: verify its immutable
    # original fact hashes, never compare the correction's new projection to it.
    verify_handoff(connection, frozen, prior_binding, state, replacing_complete=bool(replacing_handoff))
    previous = state.watermark
    if ((require_empty_first_day or use_current) and not previous
            and state_store.get_job_state(connection, _queue_name(frozen), for_update=True)):
        raise ValueError('First daily import conflicts with an existing attribution queue')
    params = _params(frozen)
    queue = (state_store.get_job_state(connection, _queue_name(frozen), for_update=True)
             if previous.get('stage') == 'complete' else None)
    lock = ' FOR UPDATE' if connection.dialect.name != 'sqlite' else ''
    has_legacy_publication = _legacy_table_exists(connection, PUBLICATION)
    previous_version = (connection.execute(text(f'SELECT active_materialization_version FROM {PUBLICATION} '
        f"WHERE {SCOPE} AND basis_key='native'" + lock), params).scalar_one_or_none()
        if has_legacy_publication else None)
    if previous:
        if previous.get('serving_protocol', 'old') != (CURRENT_PROTOCOL if use_current else 'old'):
            raise ValueError('Public serving protocol cannot change on replay or recovery')
        if use_current and previous.get('binding_digest') != binding['binding_digest']:
            raise ValueError('Current public imports cannot overwrite an existing binding')
        keys = binding.keys() - {'binding_digest', 'materialization_version'}
        if not keys <= previous.keys():
            raise ValueError('Public billing predecessor binding is incomplete')
        digest = hashlib.sha256(canonical_json({k: previous[k] for k in keys}).encode()).hexdigest()
        if (previous.get('binding_digest') != digest
                or previous.get('materialization_version') != 'pub_' + digest[:60]
                or any(previous[k] != binding[k] for k in ('profile', 'vendor', 'account_id', 'usage_date'))):
            raise ValueError('Public billing predecessor binding is damaged')
        # A correction must still own the old publication, but may authorize new lookups.
        if previous.get('stage') == 'complete' and (
            state.last_status != 'succeeded' or queue
            or (not use_current and previous_version != previous['materialization_version'])
        ):
            raise ValueError('Public billing predecessor publication/status is superseded')
    if previous.get('binding_digest') == binding['binding_digest']:
        _guard(connection, frozen, binding, allow_complete=True)
        return previous
    if previous and (previous.get('stage') != 'complete' or not binding['predecessor']
                     or binding['predecessor'] != previous.get('binding_digest')):
        raise ValueError('Public billing predecessor is pending or superseded')
    if not previous and binding['predecessor'] is not None:
        raise ValueError('Public billing predecessor does not exist')
    _assert_old_scope(connection, frozen, binding, previous, previous_version)
    attempts, source_connections = [], {}
    if use_current:
        control = current.load(connection, w)
        if (existing_control or control != current.initial(w, 'live') or connection.execute(text(
                f'SELECT 1 FROM {current.DAILY} WHERE ' + current.where() + ' LIMIT 1'), w).first()
                or connection.execute(text(f'SELECT 1 FROM {current.PUBLICATION} WHERE '
                    + current.where() + ' LIMIT 1'), w).first()):
            raise current.CurrentConflict('Orphan current output/control is not a new public day')
        from cost_insight.jobs.resource_current_sources import SourceConnection, SourceEngine
        for kind in ('S', 'D'):
            source = SourceEngine(None, kind, owner=binding['binding_digest'])
            source.attempt = current.begin_input(None, [w], kind,
                scope={'public_binding': binding['binding_digest'], 'W': w},
                owner=binding['binding_digest'], connection=connection)
            attempts.append(source.attempt)
            source_connections[kind] = SourceConnection(connection, source)
    source_connections.get('D', connection).execute(text(f'DELETE FROM {DETAIL} WHERE {SCOPE}'), params)
    source_connections.get('S', connection).execute(text(f'DELETE FROM {SUMMARY} WHERE {SCOPE}'), params)
    for kind, rows, write in (
        ('S', frozen.summaries, lambda c, batch: _write_summary_rows(c, batch, cleanup_superseded=False, allow_public=True)),
        ('D', frozen.details, partial(_write_unmatched_resource_rows, target_table=DETAIL, allow_public=True)),
    ):
        iterator = iter(rows)
        while batch := list(islice(iterator, 500)):
            write(source_connections.get(kind, connection), batch)
    if has_legacy_publication:
        connection.execute(text(f"DELETE FROM {PUBLICATION} WHERE {SCOPE} AND basis_key='native'"), params)
    enqueue_days(connection, frozen.scope.vendor, frozen.scope.account_id, [frozen.scope.usage_date])
    queue = state_store.get_job_state(connection, _queue_name(frozen))
    watermark = {**binding, 'queue_stamp': queue.watermark['generation'], 'stage': 'pending',
                 'previous_publication_version': previous_version}
    if use_current:
        watermark['serving_protocol'] = CURRENT_PROTOCOL
        for attempt in attempts:
            current.finish_input(None, attempt, eof=True,
                proof={'binding_digest': binding['binding_digest'], 'currency': 'USD', 'EOF': True,
                       'row_count': len(frozen.summaries if attempt['kind'] == 'S' else frozen.details),
                       'list_cost': str(sum((r['list_cost'] for r in frozen.summaries), Decimal()))},
                connection=connection)
    state_store.mark_job_started(connection, name, watermark)
    # A generic legacy queue drain must not claim this bound publication.
    connection.execute(text('UPDATE cost_job_state SET watermark_json=:wm WHERE job_name=:name'),
        {'wm': canonical_json({**queue.watermark, 'profile': PROFILE,
                               'binding_digest': binding['binding_digest']}), 'name': _queue_name(frozen)})
    return watermark


def _complete(connection, frozen, binding):
    state, pointer = _guard(connection, frozen, binding, allow_complete=True)
    params = _params(frozen)
    serving = current.DAILY if current.enabled() else SERVING
    for table in (SUMMARY, ATTRIBUTION, serving):
        clause = " AND basis_key='native' AND materialization_version=:version" if table == SERVING else ''
        row = connection.execute(text(f'SELECT COUNT(*) AS n,SUM(list_cost) AS total,'
            "SUM(CASE WHEN currency IS NULL OR currency<>'USD' OR effective_cost IS NOT NULL OR credit_amount IS NOT NULL OR net_cost IS NOT NULL "
            f'THEN 1 ELSE 0 END) AS polluted FROM {table} WHERE {SCOPE}' + clause),
            {**params, 'version': binding['materialization_version']}).mappings().one()
        expected = sum((r['list_cost'] for r in frozen.summaries), Decimal())
        if not row['n'] or row['polluted'] or abs(Decimal(str(row['total'])) - expected) > Decimal('0.000000001'):
            raise ValueError('Public billing output does not conserve USD list/NULL contract')
        if table == SUMMARY and row['n'] != len(frozen.summaries):
            raise ValueError('Public billing summary row coverage changed')
    coverage = connection.execute(text(f'SELECT COUNT(DISTINCT source_summary_row_hash),SUM(source_rows) '
        f'FROM {ATTRIBUTION} WHERE {SCOPE}'), params).one()
    if coverage[0] != len(frozen.summaries) or coverage[1] != len(frozen.summaries):
        raise ValueError('Public billing attribution lineage coverage changed')
    detail_count = connection.execute(text(f'SELECT COUNT(*) FROM {DETAIL} WHERE {SCOPE}'), params).scalar_one()
    if detail_count != len(frozen.details):
        raise ValueError('Public billing detail row coverage changed')
    if current.enabled():
        w = _window(frozen)
        control = current.lock(connection, w)
        certificate = current.verify_certificate(connection, w)
        receipt = current.ack_request(control, certificate)
        if receipt['run'] != binding['materialization_version'] or receipt['q'] != state.watermark['queue_stamp']:
            raise current.CurrentConflict('Public completion writer/queue changed')
        current.acknowledge_connection(connection, w, receipt, state=control)
        state_store.mark_job_succeeded(connection, _state_name(frozen),
            {**state.watermark, 'stage': 'complete', 'current_receipt': receipt})
        return
    if pointer != binding['materialization_version']:
        raise ValueError('Public billing publication binding changed')
    if state.watermark.get('stage') != 'complete':
        connection.execute(text('DELETE FROM cost_job_state WHERE job_name=:name'), {'name': _queue_name(frozen)})
        state_store.mark_job_succeeded(connection, _state_name(frozen), {**state.watermark, 'stage': 'complete'})
        from cost_insight.jobs.aws8728_pending import cleanup_handoff_serving
        # The exact four-version handoff must not use the generic inactive cleanup.
        if not cleanup_handoff_serving(connection, frozen, binding, state):
            # Old net remains only in the separately required backup, not inactive online versions.
            connection.execute(text(f"DELETE FROM {SERVING} WHERE {SCOPE} AND basis_key='native' "
                                    'AND materialization_version<>:version'), {**params, 'version': pointer})


def sync_billing_day(engine, frozen: FrozenBillingDay, *, owner: str, run_id: str,
                     lookup_digest: str, authority: ReplacementAuthority | None = None,
                     enabled: bool = False, tcms_allocation_table: str | None = None,
                     require_empty_first_day: bool = False) -> dict:
    if not enabled:
        raise ValueError('Public billing requires explicit opt-in')
    _validate(frozen, authority)
    _assert_target(engine, authority)
    binding = _binding(frozen, owner, run_id, lookup_digest, authority, tcms_allocation_table)
    try:
        state = replay_safe_transaction(engine, lambda c: _write_day(
            c, frozen, binding, require_empty_first_day=require_empty_first_day))
    except StatementError as exc:
        exc.hide_parameters = True  # Frozen rows include resource and person labels.
        raise
    if state['stage'] != 'complete':
        run_refresh_cost_attribution_from_summary(
            engine, source=CostAttributionSource(frozen.scope.vendor, frozen.scope.account_id, PROFILE),
            start_date=frozen.scope.usage_date, end_date=frozen.scope.usage_date,
            tcms_allocation_table=tcms_allocation_table,
            transaction_guard=partial(_guard, frozen=frozen, binding=binding),
            publication_complete=partial(_complete, frozen=frozen, binding=binding),
            publication_guard=partial(_guard, frozen=frozen, binding=binding, allow_complete=True),
            materialization_version=binding['materialization_version'],
        )
    with engine.begin() as connection:
        state, _ = _guard(connection, frozen, binding, allow_complete=True)
        return dict(state.watermark)


def sync_frozen_manifest(engine, manifest_path, *, enabled=False, expected_identity=None):
    """An operator-selected immutable input and explicit day authority; no discovery."""
    from pathlib import Path

    from cost_insight.sources.pub_ci_qa_billing_export import BillingScope

    if not enabled:
        raise ValueError('Public billing requires explicit opt-in')
    manifest = json.loads(Path(manifest_path).read_text())
    if expected_identity is not None and expected_identity != (
        manifest['vendor'], manifest['account_id'], manifest['usage_date'],
    ):
        raise ValueError('CLI scope differs from frozen public billing manifest')
    scope = BillingScope(manifest['vendor'], manifest['account_id'],
                         date.fromisoformat(manifest['usage_date']),
                         tuple(date.fromisoformat(p) for p in manifest['billing_periods']))
    path = Path(manifest['input_path'])
    if not 0 < path.stat().st_size <= 256 * 1024**2:
        raise ValueError('Frozen public billing file exceeds the input bound')
    digest = hashlib.sha256()
    def frozen_rows():
        size = 0
        with path.open('rb') as handle:
            while line := handle.readline(256 * 1024**2 - size + 1):
                size += len(line)
                if size > 256 * 1024**2:
                    raise ValueError('Frozen public billing file exceeds the input bound')
                digest.update(line)
                yield json.loads(line)
    frozen = freeze_billing_day(scope, frozen_rows(), complete_result=manifest['complete_result'],
                                revision=manifest.get('revision'))
    if digest.hexdigest() != manifest['input_sha256']:
        raise ValueError('Frozen public billing file digest changed')
    raw = manifest['authority']
    authority = ReplacementAuthority(
        raw['input_digest'], tuple(date.fromisoformat(p) for p in raw['billing_periods']),
        raw['revision'], raw['authorization_id'], raw.get('predecessor'),
        raw.get('complete_day', False), raw.get('local_test', False), raw.get('legacy_snapshot'),
    )
    return sync_billing_day(engine, frozen, enabled=True, authority=authority,
        owner=manifest['owner'], run_id=manifest['run_id'], lookup_digest=manifest['lookup_digest'],
        tcms_allocation_table=manifest.get('tcms_allocation_table'))
