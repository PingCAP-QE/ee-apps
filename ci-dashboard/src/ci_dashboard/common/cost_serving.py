"""Explicit, process-wide serving cutover; never infer mode from table existence."""
import hashlib
import json
import os
from datetime import date
from decimal import Decimal

from sqlalchemy import inspect, text

ESSD_SOURCE = ('tencent', '100050658403')
ESSD_TABLES = ('cost_resource_serving_current_essd_disk', 'cost_resource_serving_current_essd_member')
ESSD_FORMAT = 'essd_v2'


def essd_tables_available(connection, vendor, account):
    if (vendor, account) != ESSD_SOURCE:
        return False
    inspector = inspect(connection)
    present = [inspector.has_table(table) for table in ESSD_TABLES]
    if any(present) and not all(present):
        raise ValueError('Incomplete ESSD current schema')
    if all(present):
        columns = set(connection.execute(text(f'SELECT * FROM {ESSD_TABLES[1]} LIMIT 0')).keys())
        if columns != {'id', 'vendor', 'account_id', 'usage_date', 'allocation_fingerprint',
                       'member_index', 'currency', 'owner_key', 'owner', 'group_id',
                       'manager_id', 'project', 'list_cost', 'net_cost'}:
            raise ValueError('Incompatible ESSD member schema; expected narrow 035')
    return all(present)


def current_enabled():
    mode = os.environ.get('COST_RESOURCE_SERVING_MODE', 'old')
    if mode not in ('old', 'new'):
        raise ValueError('COST_RESOURCE_SERVING_MODE must be old or new')
    return mode == 'new'


def serving_tables():
    if current_enabled():
        return 'cost_resource_serving_current_daily', 'cost_resource_serving_current_publication'
    return 'cost_resource_serving_daily', 'cost_resource_serving_publication'


def verify_completion(connection, vendor, account, day, *, public_watermark=None):
    w={'basis_key':'native','vendor':vendor,'account_id':account,'usage_date':str(day)}
    def scalar(value):
        if isinstance(value,Decimal):
            return format(value,'f')
        if isinstance(value,date):
            return value.isoformat()
        raise TypeError(type(value).__name__)
    def encode(value):
        return json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),default=scalar)
    name='resource_current:'+hashlib.sha256(encode(w).encode()).hexdigest()
    raw=connection.execute(text('SELECT watermark_json FROM cost_job_state WHERE job_name=:name'),{'name':name}).scalar_one()
    state=json.loads(raw) if isinstance(raw,str) else raw
    clause=' AND '.join(f'{key}=:{key}' for key in ('vendor','account_id','usage_date'))
    cert=connection.execute(text('SELECT * FROM cost_resource_serving_current_publication WHERE '+clause),w).mappings().one()
    slots=state['inputs']
    if (state['W']!=w or state['mode']!='live' or state['writer']['phase']!='succeeded'
        or cert['refresh_epoch']!=state['writer']['epoch'] or cert['source_revision']!=state['source_revision']
        or any(slots.get(k,{}).get('status')!='complete' for k in ('S','A'))
        or slots.get('D',{}).get('status') not in ('complete','not_applicable')
        or slots['A'].get('dependencies')!=[slots['S']['generation'],state['queue_gen']]):
        raise ValueError('Current completion does not match live inputs/control')
    raw_queue=connection.execute(text('SELECT watermark_json FROM cost_job_state WHERE job_name=:name'),
        {'name':f'daily_attribution:{vendor}:{account}:{day}'}).scalar_one_or_none()
    q=(json.loads(raw_queue) if isinstance(raw_queue,str) else raw_queue)['generation'] if raw_queue else None
    if q is not None and q!=state['queue_gen']:
        raise ValueError('Current queue obligation differs')
    if q is None and state['queue_gen'] is not None and state['queue_fulfilled']!=[state['queue_gen'],slots['S']['generation']]:
        raise ValueError('Missing current queue fulfillment')
    rows=list(connection.execute(text('SELECT * FROM cost_resource_serving_current_daily WHERE '+clause),w).mappings())
    payload=[]
    for raw_row in rows:
        row={key:value for key,value in raw_row.items() if key not in ('id','materialization_version','calculated_at')}
        for key in ('detail_list_cost','fallback_list_cost','list_cost','effective_cost','credit_amount','net_cost'):
            if row.get(key) is not None:
                row[key]=Decimal(str(row[key])).quantize(Decimal('0.000000001'))
        if row.get('usage_seconds') is not None:
            row['usage_seconds']=Decimal(str(row['usage_seconds'])).quantize(Decimal('0.01'))
        row['usage_date']=str(row['usage_date'])
        if isinstance(row.get('representative_labels_json'),str):
            row['representative_labels_json']=json.loads(row['representative_labels_json'])
        payload.append(row)
    payload.sort(key=lambda row: row['row_identity'])
    actual=hashlib.sha256(encode(payload).encode()).hexdigest()
    count=len(rows)
    disks, members = [], []
    if essd_tables_available(connection, vendor, account):
        for table, destination in zip(ESSD_TABLES, (disks, members), strict=True):
            for raw_row in connection.execute(text(f'SELECT * FROM {table} WHERE '+clause),w).mappings():
                row={key:value for key,value in raw_row.items() if key!='id'}
                for key in ('detail_list_cost','fallback_list_cost','list_cost','effective_cost','credit_amount','net_cost'):
                    if row.get(key) is not None:
                        row[key]=Decimal(str(row[key])).quantize(Decimal('0.000000001'))
                row['usage_date']=str(row['usage_date'])
                if isinstance(row.get('representative_labels_json'),str):
                    row['representative_labels_json']=json.loads(row['representative_labels_json'])
                destination.append(row)
        counts={}
        for member in members:
            fingerprint=member['allocation_fingerprint']
            counts[fingerprint]=counts.get(fingerprint,0)+1
        if {disk['allocation_fingerprint'] for disk in disks} != set(counts):
            raise ValueError('Missing or orphaned ESSD allocation vector')
        count+=sum(counts[disk['allocation_fingerprint']] for disk in disks)
    if (state['writer'].get('output_format') not in (None,ESSD_FORMAT)
            or bool(disks)!=(state['writer'].get('output_format')==ESSD_FORMAT)):
        raise ValueError('Current completion representation differs')
    if disks:
        # Canonical contract shared with the independent cost-insight writer;
        # stream encoding so a certificate never creates a day-sized JSON string.
        content={'format':ESSD_FORMAT,'ordinary':payload,
            'disks':sorted(disks,key=lambda row:row['resource_group_key']),
            'members':sorted(members,key=lambda row:(row['allocation_fingerprint'],row['member_index']))}
        hasher=hashlib.sha256()
        encoder=json.JSONEncoder(default=scalar,sort_keys=True,ensure_ascii=False,separators=(',',':'))
        for part in encoder.iterencode(content):
            hasher.update(part.encode())
        actual=hasher.hexdigest()
    if count!=cert['output_row_count'] or actual!=cert['output_digest']:
        raise ValueError('Current completion differs from actual business set')
    if public_watermark is not None:
        wm = public_watermark
        keys = ('profile', 'vendor', 'account_id', 'usage_date', 'billing_periods', 'input_digest',
                'owner', 'run_id', 'lookup_digest', 'tcms_allocation_table', 'revision',
                'authorization_id', 'predecessor', 'legacy_snapshot')
        if not set(keys) <= wm.keys():
            raise ValueError('Public canonical binding is incomplete')
        binding_digest = hashlib.sha256(encode({key: wm[key] for key in keys}).encode()).hexdigest()
        if (wm.get('binding_digest') != binding_digest
                or wm.get('materialization_version') != 'pub_' + binding_digest[:60]
                or (wm['vendor'], wm['account_id'], wm['usage_date']) != (vendor, account, str(day))):
            raise ValueError('Public canonical binding changed')
        expected = dict(W=w, q=state['queue_gen'], s=slots['S']['generation'],
            run=state['writer']['run'], epoch=cert['refresh_epoch'], r=cert['source_revision'],
            output_digest=cert['output_digest'])
        if (wm.get('serving_protocol') != 'current_v1' or wm.get('stage') != 'complete'
                or wm.get('current_receipt') != expected or state.get('ack_receipt') != expected
                or wm.get('queue_stamp') != expected['q'] or q is not None
                or wm.get('materialization_version') != expected['run']
                or state.get('queue_fulfilled') != [expected['q'], expected['s']]
                or slots['D'].get('status') != 'complete'
                or any(slots[k].get('completion_proof', {}).get('binding_digest')
                       != wm.get('binding_digest') for k in ('S', 'D'))):
            raise ValueError('Public current receipt does not match exact completion/ACK')
    return cert
