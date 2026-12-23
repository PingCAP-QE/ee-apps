"""Validate the two released historical receipt formats before source takeover.

A W lock drains copying transactions; both historical workers require the exact
snapshot_only/protected control again before any later write. No lease/time or
operator-supplied release boolean can authorize this transition.
"""
from __future__ import annotations

import re
from decimal import Decimal

from sqlalchemy import text

from cost_insight.jobs import resource_current as p
from cost_insight.jobs import resource_essd, state_store


def admit(connection, state):
    w = state['W']
    proof = state.get('baseline_provenance', {})
    writer = state['writer']
    owner = proof.get('owner', {})
    frozen = proof.get('frozen', {})
    def require(condition):
        if not condition:
            raise p.CurrentConflict('Historical baseline is not an exact completed ordinary receipt')
    require(set(state) == {*p.initial(w, 'snapshot_only'), 'baseline_provenance'}
        and set(writer) == {'epoch', 'phase', 'last_seq'}
        and state.get('protocol_version') == 1 and state['mode'] == 'snapshot_only'
        and state['source_revision'] == 0 and state['inputs'] == {}
        and all(state.get(k) is None for k in ('queue_gen', 'queue_fulfilled', 'ack_receipt'))
        and writer.get('phase') == 'protected' and writer.get('epoch') == 1
        and type(writer.get('last_seq')) is int and type(owner.get('batch_size')) is int
        and 1 <= owner['batch_size'] <= 400
        and set(owner) == {'run_id', 'manifest_sha256', 'window_id', 'batch_size'}
        and all(isinstance(owner.get(k), str) and owner[k] for k in ('run_id', 'manifest_sha256', 'window_id'))
        and re.fullmatch('[0-9a-f]{64}', owner['manifest_sha256']) is not None)
    fields = {'kind', 'owner', 'frozen', 'registry_digest', 'progress', 'active_version',
              'pointer_digest', 'public_watermark_digest', 'output_digest'}
    require(set(proof) == fields | ({'last_chunk_digest'} if proof.get('kind') == 'history_snapshot_v1' else set()))
    require(proof.get('public_watermark_digest') is None
        and not str(proof.get('active_version', '')).startswith('pub_')
        and state_store.get_job_state(connection, f'pub_billing:{w["vendor"]}:{w["account_id"]}:{w["usage_date"]}', for_update=True) is None
        and p.queue(connection, w) is None)
    suffix = '' if connection.dialect.name == 'sqlite' else ' FOR UPDATE'
    pointer = connection.execute(text('SELECT * FROM cost_resource_serving_publication WHERE '+p.where()+
        " AND basis_key='native'"+suffix), w).mappings().one_or_none()
    registry = connection.execute(text('SELECT * FROM cost_sources WHERE vendor=:vendor AND account_id=:account_id'), w).mappings().one()
    require(pointer is not None and p.digest(dict(pointer)) == proof.get('pointer_digest')
        and pointer['active_materialization_version'] == proof.get('active_version')
        and p.digest(dict(registry)) == proof.get('registry_digest'))
    cert = connection.execute(text('SELECT * FROM '+p.PUBLICATION+' WHERE '+p.where()), w).mappings().one_or_none()
    require(cert is not None and cert['source_revision'] == 0 and cert['refresh_epoch'] == 0
        and cert['currency'] == pointer['currency'] and cert['source_row_count'] == pointer['source_row_count']
        and Decimal(str(cert['total_list_cost'])) == Decimal(str(pointer['total_list_cost']))
        and cert['output_digest'] == proof.get('output_digest'))
    actual = resource_essd.read_bundle(connection, w)
    require(actual.logical_count == cert['output_row_count'] and actual.output_digest() == cert['output_digest'])
    if proof.get('kind') == 'history_snapshot_v1':
        require(set(frozen) == {'rows', 'last_id', 'source_digest', 'totals', 'nulls'}
            and set(frozen['totals']) == set(resource_essd.AMOUNTS) and set(frozen['nulls']) == set(resource_essd.AMOUNTS)
            and proof.get('progress') == frozen and frozen.get('rows') == actual.logical_count
            and writer['last_seq'] == (frozen['rows']+owner['batch_size']-1)//owner['batch_size']
            and not actual.disks and not actual.members
            and Decimal(str(frozen.get('totals', {}).get('list_cost'))) == Decimal(str(cert['total_list_cost'])))
        require((frozen['rows'] == 0 and proof.get('last_chunk_digest') is None)
            or isinstance(proof.get('last_chunk_digest'), str) and re.fullmatch('[0-9a-f]{64}', proof['last_chunk_digest']) is not None)
        for key in resource_essd.AMOUNTS:
            require(sum(row[key] is None for row in actual.ordinary) == frozen['nulls'][key]
                and sum((Decimal(str(row[key])) for row in actual.ordinary if row[key] is not None), Decimal()) == Decimal(frozen['totals'][key]))
    elif proof.get('kind') == 'history_snapshot_essd_v2':
        output = frozen.get('output', {})
        progress = proof.get('progress', {})
        require((w['vendor'], w['account_id']) == resource_essd.TENCENT_CI_SOURCE and cert['currency'] == 'CNY'
            and output.get('format') == resource_essd.FORMAT
            and output.get('output_digest') == cert['output_digest']
            and output.get('logical_rows') == actual.logical_count
            and frozen.get('source', {}).get('rows') == actual.logical_count
            and output.get('physical_batches') == writer['last_seq']
            and output.get('physical_counts') == progress.get('counts')
            and progress.get('counts') == {p.DAILY: len(actual.ordinary), resource_essd.DISKS: len(actual.disks), resource_essd.MEMBERS: len(actual.members)}
            and frozen.get('active_version') == proof['active_version']
            and frozen.get('runtime', {}).get('source_commit') == 'd9af1f21918486df1753ae49dab104d02a7c4d10')
    else:
        raise p.CurrentConflict('Unrecognized historical baseline provenance')
    state['mode'] = 'live'
    state['writer'] = {'epoch': writer['epoch']+1, 'phase': 'idle'}
    p.revoke(connection, state)
    p.save(connection, state)
