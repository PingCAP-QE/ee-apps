"""Lossless current-only deduplication of frozen Tencent shared ESSD results.

compact_rows consumes resource-group-contiguous builder output. It never retains
an entire day's resource x participant product. No allocation is recalculated.
"""
import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from itertools import groupby

from sqlalchemy import text

from cost_insight.common.config import TENCENT_CI_SOURCE
from cost_insight.jobs import resource_current as current

DISKS = 'cost_resource_serving_current_essd_disk'
MEMBERS = 'cost_resource_serving_current_essd_member'
FORMAT = 'essd_v2'
AMOUNTS = ('detail_list_cost', 'fallback_list_cost', 'list_cost', 'effective_cost', 'credit_amount', 'net_cost')
SCOPE = ('owner_key', 'owner', 'group_id', 'manager_id', 'project')
VALUE_FIELDS = (*SCOPE, 'list_cost', 'net_cost', 'currency')
META = ('resource_group_key', 'resource_id', 'resource_name', 'service_name', 'currency', 'representative_labels_json')
WINDOW = ('vendor', 'account_id', 'usage_date')


def project(row):
    row_identity = current.identity(row)
    if row.get('row_identity', row_identity) != row_identity:
        raise current.CurrentConflict('Original current row identity differs')
    return {**{k: v for k, v in row.items() if k not in (
        'id', 'basis_key', 'materialization_version', 'resource_identity_kind',
        'metadata_variant_count', 'source_row_count', 'calculated_at')},
        'row_identity': row_identity}


def tables_available(connection, w):
    if (w['vendor'], w['account_id']) != TENCENT_CI_SOURCE:
        return False
    from cost_insight.jobs.materialize_resource_serving import _table_exists
    found = [_table_exists(connection, table) for table in (DISKS, MEMBERS)]
    if any(found) and not all(found):
        raise current.CurrentConflict('Incomplete ESSD current schema')
    if all(found):
        columns = set(connection.execute(text(f'SELECT * FROM {MEMBERS} LIMIT 0')).keys())
        if columns != {'id', *WINDOW, 'allocation_fingerprint', 'member_index', *VALUE_FIELDS}:
            raise current.CurrentConflict('Incompatible ESSD member schema; expected narrow 035')
    return all(found)


def payload_digest(value):
    def scalar(item):
        if isinstance(item, Decimal):
            return format(item, 'f')
        if isinstance(item, date):
            return item.isoformat()
        raise TypeError(type(item).__name__)
    hasher = hashlib.sha256()
    encoder = json.JSONEncoder(default=scalar, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    for part in encoder.iterencode(value):
        hasher.update(part.encode())
    return hasher.hexdigest()


def normalize(rows, keys):
    # Same canonical scalar contract as current.business_rows, without requiring
    # row_identity on the two physical compact tables.
    result = []
    for raw in rows:
        row = {k: v for k, v in dict(raw).items() if k != 'id'}
        for name in AMOUNTS:
            if row.get(name) is not None:
                row[name] = Decimal(str(row[name])).quantize(Decimal('0.000000001'))
        row['usage_date'] = str(row['usage_date'])
        if isinstance(row.get('representative_labels_json'), str):
            row['representative_labels_json'] = json.loads(row['representative_labels_json'])
        result.append(row)
    return sorted(result, key=lambda row: tuple(row[k] for k in keys))


@dataclass
class CompactRows:
    ordinary: list = field(default_factory=list)
    disks: list = field(default_factory=list)
    members: list = field(default_factory=list)
    logical_count: int = 0
    totals: dict = field(default_factory=lambda: {k: Decimal() for k in AMOUNTS})

    def output_digest(self):
        if not self.disks and not self.members:
            return current.digest(current.business_rows(self.ordinary))
        return payload_digest({'format': FORMAT, 'ordinary': current.business_rows(self.ordinary),
            'disks': normalize(self.disks, ('resource_group_key',)),
            'members': normalize(self.members, ('allocation_fingerprint', 'member_index'))})


def restore_disk(disk, members):
    """Recover the original current business rows, including both identity keys."""
    from cost_insight.jobs.materialize_resource_serving import _hash_identity
    for member in members:
        row = {k: disk[k] for k in (*WINDOW, *META)}
        row.update({k: member[k] for k in (*SCOPE, 'list_cost', 'net_cost')})
        row.update(effective_cost=row['net_cost'], credit_amount=None,
            detail_list_cost=row['list_cost'], fallback_list_cost=Decimal(0),
            target_branch=None, usage_seconds=None)
        row['resource_key'] = _hash_identity((row['vendor'], row['account_id'], row['resource_id'],
            row['currency'], row['service_name'], row['group_id'], row['project']))
        row['row_identity'] = current.identity(row)
        yield row


def iter_restored_rows(bundle):
    """Offline comparison entry; expand only the requested disk at a time."""
    vectors = {}
    for row in bundle.members:
        vectors.setdefault(row['allocation_fingerprint'], []).append(row)
    yield from bundle.ordinary
    for disk in bundle.disks:
        yield from restore_disk(disk, vectors[disk['allocation_fingerprint']])


def compact_rows(rows, w):
    """Return CompactRows from resource-group-contiguous native frozen rows.

    Mixed/ineligible groups stay ordinary. Only the target Tencent CI source
    requires resource_group_key-contiguous input; other sources retain their
    original builder ordering without compaction.
    """
    from cost_insight.jobs.materialize_resource_serving import _hash_identity, _sha256
    bundle, seen_groups, seen_rows, vectors = CompactRows(), set(), set(), {}
    for group_key, group in groupby(rows, key=lambda row: row.get('resource_group_key')):
        if (w['vendor'], w['account_id']) == TENCENT_CI_SOURCE and group_key is not None:
            if group_key in seen_groups:
                raise current.CurrentConflict('ESSD input must be resource-group-contiguous')
            seen_groups.add(group_key)
        raw = list(group)
        projected = []
        for row in raw:
            if current.window(row['vendor'], row['account_id'], row['usage_date'], row.get('basis_key', 'native')) != w:
                raise current.CurrentConflict('Frozen output has a foreign W')
            if row.get('resource_id') is not None and len(row['resource_id']) > 1024:
                raise ValueError('resource_id must be at most 1024 characters')
            value = project(row)
            row_identity = bytes.fromhex(value['row_identity'])
            if row_identity in seen_rows:
                raise current.CurrentConflict('Duplicate or colliding current row identity')
            seen_rows.add(row_identity)
            projected.append(value)
            bundle.logical_count += 1
            for name in AMOUNTS:
                bundle.totals[name] += Decimal(str(value.get(name) or 0))
        eligible = (w['vendor'], w['account_id']) == TENCENT_CI_SOURCE and group_key is not None
        for row in raw:
            if not eligible:
                break
            labels = row.get('representative_labels_json')
            try:
                labels = json.loads(labels) if isinstance(labels, str) else labels
            except (TypeError, ValueError):
                eligible = False
                break
            eligible = (
                isinstance(labels, dict) and labels.get('__tencent_product_code') == 'sp_cbs_essd'
                and row.get('resource_identity_kind') == 'resource_detail'
                and row.get('metadata_variant_count') == 1 and bool(row.get('resource_id'))
                and bool(row.get('service_name')) and row.get('target_branch') is None
                and row.get('usage_seconds') is None)
        if not eligible:
            bundle.ordinary.extend(projected)
            continue
        normalized = current.business_rows(projected)
        if any(row['effective_cost'] != row['net_cost'] or row['credit_amount'] is not None
               or row['list_cost'] is None or row['detail_list_cost'] != row['list_cost']
               or row['fallback_list_cost'] != Decimal(0) for row in normalized):
            bundle.ordinary.extend(projected)
            continue
        first = projected[0]
        if any(current.canonical({k: row[k] for k in META}) != current.canonical({k: first[k] for k in META})
               for row in projected):
            bundle.ordinary.extend(projected)
            continue
        if (group_key != _hash_identity((w['vendor'], w['account_id'], first['resource_id'], first['currency']))
                or any(row['owner_key'] != _sha256(row['owner']) for row in projected)):
            raise current.CurrentConflict('ESSD original group/owner identity differs')
        vector = sorted(({k: row[k] for k in VALUE_FIELDS} for row in normalized),
                        key=current.canonical)
        fingerprint = current.digest(vector)
        if fingerprint in vectors:
            start, size = vectors[fingerprint]
            previous = [{k: member[k] for k in VALUE_FIELDS}
                        for member in bundle.members[start:start + size]]
            if previous != vector:
                raise current.CurrentConflict('Conflicting ESSD allocation fingerprint')
        disk = {**{k: first[k] for k in (*WINDOW, *META)}, 'allocation_fingerprint': fingerprint}
        members = [{**{k: w[k] for k in WINDOW}, 'allocation_fingerprint': fingerprint,
                    'member_index': index, **member} for index, member in enumerate(vector)]
        current.verify_rows(list(restore_disk(disk, members)), projected)
        bundle.disks.append(disk)
        if fingerprint not in vectors:
            vectors[fingerprint] = (len(bundle.members), len(members))
            bundle.members.extend(members)
    return bundle


def read_bundle(connection, w):
    ordinary = list(connection.execute(text(f'SELECT * FROM {current.DAILY} WHERE ' + current.where()), w).mappings())
    bundle = CompactRows(ordinary=ordinary, logical_count=len(ordinary))
    if tables_available(connection, w):
        bundle.disks = list(connection.execute(text(f'SELECT * FROM {DISKS} WHERE ' + current.where()), w).mappings())
        bundle.members = list(connection.execute(text(f'SELECT * FROM {MEMBERS} WHERE ' + current.where()), w).mappings())
        counts = {}
        for row in bundle.members:
            fp = row['allocation_fingerprint']
            counts[fp] = counts.get(fp, 0) + 1
        referenced = {row['allocation_fingerprint'] for row in bundle.disks}
        if referenced != set(counts):
            raise current.CurrentConflict('Missing or orphaned ESSD allocation vector')
        bundle.logical_count += sum(counts[row['allocation_fingerprint']] for row in bundle.disks)
    return bundle
