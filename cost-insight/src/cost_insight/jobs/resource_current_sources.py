"""Bind existing source jobs to current W input obligations without changing old mode.

Fetches are frozen in a private spool before registering their immutable manifest.
The connection facade executes real source SQL; it only adds same-transaction W
ownership/revision/confirmation checks. No success result or source EOF is mocked.
"""
from __future__ import annotations

import inspect
import json
import logging
import pickle
import sys
import tempfile
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from functools import wraps
from uuid import uuid4

from sqlalchemy import column, text

from cost_insight.jobs import resource_current as protocol
from cost_insight.jobs import state_store

TABLES = {'S':'cost_bq_export_summary_daily','A':'cost_attribution_daily','D':'cost_unmatched_resource_daily'}
LOG = logging.getLogger(__name__)
SUMMARY_AMOUNTS = ('list_cost', 'effective_cost', 'credit_amount', 'net_cost')
SUMMARY_TOLERANCE = Decimal('0.0001')


def _same_summary_amounts(candidate, previous):
    if len(candidate) != len(previous):
        return False
    seen = set()
    with localcontext() as context:
        totals = [Decimal(0) for _ in SUMMARY_AMOUNTS]
        for identity, (business, amounts) in previous:
            if identity in seen or identity not in candidate:
                return False
            seen.add(identity)
            new_business, new_amounts = candidate[identity][1]
            if business != new_business:
                return False
            for i, (old, new) in enumerate(zip(amounts, new_amounts)):
                if old is None or new is None:
                    if old is not new:
                        return False
                    continue
                if not old.is_finite() or not new.is_finite():
                    return False
                # Align all raw digits, including provider tails beyond SQL scale.
                values = (old, new, totals[i])
                context.prec = max(context.prec, max(v.adjusted() for v in values)
                                   - min(v.as_tuple().exponent for v in values) + 3)
                delta = new - old
                if abs(delta) > SUMMARY_TOLERANCE:
                    return False
                totals[i] += delta
        return all(abs(total) <= SUMMARY_TOLERANCE for total in totals)


def dates(start,end):
    day = date.fromisoformat(str(start))
    end = date.fromisoformat(str(end))
    while day <= end:
        yield day
        day += timedelta(days=1)


class SourceEngine:
    def __init__(self, engine, kind, *, owner=None):
        self.engine, self.kind = engine,kind
        self.owner = owner or uuid4().hex
        self.attempt = None
        self.name = None
        self.eof = False
        self.selected = None
        self.manifest = None
        self.replay = None
        self.followup = None
        self.transaction_guard = None
        # Opt-in producer guard returns its already locked/checked input slots.
        # The result is used only by this statement, never across transactions.
        self.transaction_input_guard = None
        self.on_complete = None
        self.rows_written = 0

    def __getattr__(self,name):
        return getattr(self.engine,name)

    @contextmanager
    def begin(self):
        try:
            with self.engine.begin() as c:
                if c.dialect.name!='sqlite':
                    c.execute(text("SET SESSION tidb_txn_mode='pessimistic'"))
                facade = SourceConnection(c, self)
                if self.transaction_input_guard is not None:
                    # Establish W -> job -> registry order before the writer's
                    # cutover/read checks; consume this proof on its first write.
                    facade.initial_owned = self.transaction_input_guard(c)
                yield facade
        except protocol.CurrentConflict:
            raise
        except Exception as exc:
            protocol.hide_statement_parameters(exc)
            if self.attempt is not None:
                # Preserve the original outcome; an unresolved token remains fenced.
                with suppress(Exception):
                    protocol.fail_input(self.engine,self.attempt,unknown=True)
            # Existing automatic replay cannot repeat an unresolved source COMMIT.
            # A full new same-scope attempt fences any old server transaction.
            raise protocol.UnknownCommit('Source transaction failed; original input scope requires recovery') from exc

    def connect(self):
        return self.engine.connect()

    def require_windows(self,windows):
        registered = ({protocol.canonical(w) for w in self.manifest} if self.manifest is not None
                      else set(self.attempt['tokens']) if self.attempt else set())
        if not {protocol.canonical(w) for w in windows}.issubset(registered):
            raise protocol.CurrentConflict('Source DELETE exceeds its fixed input manifest')

    def register(self, windows, scope, *, detail_profile=None, transaction_guard=None, connection=None):
        if self.attempt is not None:
            raise protocol.CurrentConflict('A source invocation may register only one immutable input scope')
        self.attempt = protocol.begin_input(self.engine,windows,self.kind,scope=scope,
            owner=self.owner,recover=True,detail_profile=detail_profile,transaction_guard=transaction_guard,
            connection=connection)

    def register_changed(self, windows, scope, rows, *, replacement=False, partitions=None, detail_profile=None,
                         month_boundary=None, ordinary_first=None, reprove_detail=False, connection=None,
                         before_takeover=None, summary_tolerance=False):
        """Freeze the effective source change under the same W locks as admission.

        Upserts compare returned keys only: absence is never deletion evidence.
        Replacement callers supply their actual authoritative deletion scope.
        """
        from sqlalchemy import inspect as inspect_db

        from cost_insight.jobs.billing_cutover import assert_legacy_scope
        columns = {col['name'] for col in inspect_db(self.engine).get_columns(TABLES[self.kind])}
        ignored = {'id', 'created_at', 'updated_at', 'source_export_time'}
        def fingerprint(row, keys, *, with_amounts=False):
            value = {k: row.get(k) for k in keys}
            for k, v in value.items():
                if v is None:
                    continue
                if k in ('list_cost', 'effective_cost', 'credit_amount', 'net_cost', 'usage_seconds'):
                    scale = Decimal('0.01' if k == 'usage_seconds' else '0.000000001')
                    value[k] = format(Decimal(str(v)).quantize(scale, rounding=ROUND_HALF_UP), 'f')
                elif k.endswith('_json') and isinstance(v, str):
                    value[k] = json.loads(v)
                elif isinstance(v, date):
                    value[k] = str(v)
            exact = protocol.digest(value)
            if not with_amounts:
                return exact
            amounts = tuple(None if row.get(k) is None else row[k] if isinstance(row[k], Decimal)
                            else Decimal(str(row[k])) for k in SUMMARY_AMOUNTS)
            return exact, (protocol.digest({k: v for k, v in value.items() if k not in SUMMARY_AMOUNTS}), amounts)
        # Retain row identity + full business fingerprint, not a second complete
        # billing payload in memory alongside the already frozen source spool.
        grouped = {protocol.canonical(w): {} for w in windows}
        keys = None
        for row in rows:
            key = protocol.canonical(protocol.window(row['vendor'], row['account_id'], row['usage_date']))
            if key not in grouped:
                raise protocol.CurrentConflict('Normalized source exceeds its frozen manifest')
            fields = row.keys() & (columns - ignored)
            if keys is None:
                keys = fields
            elif keys != fields:
                raise protocol.CurrentConflict('Normalized source business fields changed within one fetch')
            identity = (str(row['export_partition_date']), row['source_row_hash'])
            if identity in grouped[key]:
                raise protocol.CurrentConflict('Frozen source has duplicate persisted row identities')
            grouped[key][identity] = fingerprint(row, keys, with_amounts=summary_tolerance)
        keys = keys or columns - ignored
        self.manifest = windows
        selected = []
        with (self.engine.begin() if connection is None else nullcontext(connection)) as c:
            for w in sorted(windows, key=protocol.canonical):
                candidate = grouped[protocol.canonical(w)]
                # Extra old rows must not make missing month-end or ordinary
                # leading dates authoritative, nor create controls for them.
                if (month_boundary is not None and not candidate
                        and (w['usage_date'] < str(month_boundary) or ordinary_first is None
                             or w['usage_date'] < ordinary_first)):
                    continue
                state = protocol.lock(c, w, create_mode='live')
                if (month_boundary is not None and w['usage_date'] < str(month_boundary)
                        and (state['mode'] != 'live' or state['writer']['phase'] == 'protected')):
                    continue
                if self.transaction_guard:
                    self.transaction_guard(c)
                assert_legacy_scope(c, w['vendor'], w['account_id'], date.fromisoformat(w['usage_date']), date.fromisoformat(w['usage_date']))
                slot = state['inputs'].get(self.kind, {})
                # S completion alone must not relax an unfinished day's recovery.
                tolerate = (summary_tolerance and self.kind == 'S' and w['vendor'] == 'aws'
                    and state['mode'] == 'live' and slot.get('status') == 'complete'
                    and state['inputs'].get('D', {}).get('summary_generation') == slot.get('generation')
                    and (not slot.get('followup') or all(slot['followup'].get(stage) == 'complete'
                         for stage in ('parent', 'kubernetes', 'detail')))
                    and protocol.current_certificate(c, state) is not None and protocol.queue(c, w) is None)
                previous = []
                previous_observations = []
                stored = c.execute(text('SELECT * FROM '+TABLES[self.kind]+' WHERE '+protocol.where()), w).mappings()
                for row in stored:
                    if partitions is not None and not str(partitions[0]) <= str(row['export_partition_date']) <= str(partitions[1]):
                        continue
                    identity = (str(row['export_partition_date']), row['source_row_hash'])
                    if replacement or identity in candidate:
                        compared = fingerprint(row, keys, with_amounts=tolerate)
                        if tolerate:
                            previous_observations.append((identity, compared[1]))
                        else:
                            previous.append(compared)
                same = (_same_summary_amounts(candidate, previous_observations) if tolerate else
                        sorted(value[0] if summary_tolerance else value for value in candidate.values()) == sorted(previous))
                stale_detail = (reprove_detail and slot.get('status') == 'complete'
                    and slot.get('summary_generation') != state['inputs'].get('S', {}).get('generation'))
                if stale_detail and not protocol.scope_covers(slot.get('scope'), scope):
                    raise protocol.CurrentConflict('Detail reproof requires its complete previous scope')
                if same and not stale_detail and (slot.get('status') == 'complete' or (state['mode'] == 'snapshot_only'
                        and state['writer']['phase'] == 'protected' and protocol.queue(c, w) is None)):
                    if state['mode'] != 'live':
                        LOG.info('Unchanged input preserves protected baseline without takeover: %s', protocol.job_name(w))
                    continue
                if state['mode'] != 'live':
                    try:
                        if self.kind != 'S' or not replacement or partitions is not None:
                            raise protocol.CurrentConflict('Historical takeover requires a complete authoritative summary')
                        if before_takeover:
                            before_takeover(c, w)
                        from cost_insight.jobs.current_baseline import admit
                        admit(c, state)
                    except protocol.CurrentConflict as exc:
                        exc.current_window = protocol.job_name(w)
                        raise
                selected.append(w)
            self.selected = {w['usage_date'] for w in selected}
            if selected:
                self.register(selected, scope, detail_profile=detail_profile, connection=c,
                              transaction_guard=self.transaction_guard)
                for w in selected:
                    state = protocol.lock(c, w)
                    slot = state['inputs'][self.kind]
                    if self.replay is not None:
                        slot['replay'] = self.replay
                    # A replay guard may fence only one W, not prove S for its whole manifest.
                    if self.kind == 'D' and reprove_detail:
                        slot['summary_generation'] = state['inputs']['S']['generation']
                    if self.followup is not None:
                        slot['followup'] = self.followup
                    protocol.save(c, state)
            else:
                self.attempt = {'windows': [], 'tokens': {}, 'kind': self.kind, 'scope': scope, 'owner': self.owner}

    def selected_days(self, days):
        return [day for day in days if self.selected is None or str(day) in self.selected]


class SourceConnection:
    def __init__(self, connection, source):
        self.connection,self.source = connection,source
        self.initial_owned = None

    def __getattr__(self,name):
        return getattr(self.connection,name)

    def execute(self, statement, parameters=None, *args, **kwargs):
        sql = ' '.join(str(statement).replace('`','').upper().split())
        # Split-day ownership reads must take W before the generic job row,
        # just like the status/checkpoint guard below (never job -> W).
        if (sql.startswith('SELECT') and 'FROM COST_JOB_STATE' in sql
                and isinstance(parameters,dict) and parameters.get('job_name')==self.source.name
                and self.source.attempt is not None):
            for w in self.source.attempt['windows']:
                protocol.lock(self.connection,w)
        target = TABLES[self.source.kind].upper()
        changes = sql.startswith((f'INSERT INTO {target} ',f'DELETE FROM {target} ',f'UPDATE {target} '))
        if changes:
            if self.source.attempt is None:
                raise protocol.CurrentConflict('Source write before fixed manifest/full fetch')
            if self.source.selected is not None:
                if isinstance(parameters, (list, tuple)):
                    parameters = [row for row in parameters if str(row['usage_date']) in self.source.selected]
                    if not parameters:
                        return self.connection.execute(text('SELECT 1 WHERE 0'))
                elif isinstance(parameters, dict) and 'usage_date' in parameters:
                    if str(parameters['usage_date']) not in self.source.selected:
                        return self.connection.execute(text('SELECT 1 WHERE 0'))
                if not self.source.selected:
                    return self.connection.execute(text('SELECT 1 WHERE 0'))
                if sql.startswith(('DELETE ', 'UPDATE ')):
                    # Only canonical ISO dates enter these literals. Clone the
                    # TextClause to retain existing expanding bind parameters.
                    days = ','.join("'"+date.fromisoformat(d).isoformat()+"'" for d in sorted(self.source.selected))
                    if hasattr(statement, 'text'):
                        statement = statement.bindparams()
                        statement.text += ' AND usage_date IN ('+days+')'
                    else:
                        statement = statement.where(column('usage_date').in_(sorted(self.source.selected)))
            if self.source.transaction_input_guard is not None:
                owned, self.initial_owned = self.initial_owned, None
                if owned is None:
                    owned = self.source.transaction_input_guard(self.connection)
            else:
                if self.source.transaction_guard:
                    self.source.transaction_guard(self.connection)
                owned = [protocol.input_guard(self.connection,self.source.attempt,w)
                         for w in self.source.attempt['windows']]
        result = self.connection.execute(statement,parameters,*args,**kwargs)
        if changes and self.source.selected is not None and sql.startswith('INSERT '):
            self.source.rows_written += len(parameters) if isinstance(parameters, (list, tuple)) else 1
        if changes:
            lease_expires = protocol.database_now(self.connection)+protocol.LEASE_SECONDS
            for state,slot in owned:
                slot['lease_expires']=lease_expires
                protocol.revoke(self.connection,state)
                protocol.save(self.connection,state)
        return result

    def _owned_inputs(self):
        source=self.source
        owned=[]
        if source.attempt is not None:
            for w in source.attempt['windows']:
                state=protocol.lock(self.connection,w)
                slot=state['inputs'].get(source.kind,{})
                if (state['mode']!='live' or state['writer']['phase']=='rolled_back'
                        or slot.get('token')!=source.attempt['tokens'].get(protocol.canonical(w))
                        or slot.get('owner')!=source.attempt['owner']):
                    return None
                owned.append((state,slot))
        return owned

    def current_job_checkpoint(self,name,watermark):
        if name!=self.source.name:
            return True
        if self._owned_inputs() is None:
            return False
        watermark[state_store.CURRENT_SOURCE_OWNER]=self.source.owner
        return True

    def current_job_status(self,name,status,watermark=None):
        source = self.source
        if status == 'running' and source.name is None:
            source.name = name
        if name != source.name:
            return True
        owned=self._owned_inputs()
        if owned is None:
            return False  # Superseded failure cannot update the successor's generic row.
        if watermark is not None:
            watermark[state_store.CURRENT_SOURCE_OWNER]=source.owner
        if status == 'succeeded':
            if source.attempt is None or not source.eof:
                raise protocol.CurrentConflict('Source success before fixed manifest/full frozen input EOF')
            for state,slot in owned:
                if slot.get('status')=='complete':
                    continue
                if slot.get('status')!='running':
                    raise protocol.CurrentConflict('Source success without its running input attempt')
                slot.update(status='complete',completion_proof={'scope':source.attempt['scope'],
                    'owner':source.attempt['owner'],'EOF':True,'currency':getattr(source,'currency',None)})
                protocol.revoke(self.connection,state)
                protocol.save(self.connection,state)
            if source.on_complete:
                source.on_complete(self.connection)
        return True


def fetched(kind):
    """Decorate an existing fetch-driven job, preserving its parser/source/profile."""
    def decorate(function):
        signature = inspect.signature(function)
        @wraps(function)
        def run(engine,*args,**kwargs):
            if not protocol.enabled() or kwargs.get('dry_run',False):
                return function(engine,*args,**kwargs)
            bound = signature.bind(engine,*args,**kwargs)
            bound.apply_defaults()
            values = bound.arguments
            if values.get('limit') is not None:
                raise protocol.CurrentConflict('Limited source input cannot certify full EOF')
            original = values.get('fetch_rows')
            if original is None:
                module = sys.modules[function.__module__]
                configured = values.get('source')
                schema = configured.schema_version if configured else module.AWS_CUR_LEGACY_SCHEMA_VERSION
                original = module._default_fetch_rows(schema)
            configured = values.get('source')
            summary_tolerance = (kind == 'S' and function.__name__ == 'run_sync_aws_billing_summary'
                and configured is not None and configured.schema_version == 'aws_split_cost_v1'
                and values.get('queue_attribution') and values.get('daily_followup')
                and not values.get('replace_existing_partitions') and not values.get('replace_existing_usage_dates')
                and all(values.get(key) is None for key in ('export_partition_start', 'export_partition_end',
                    'earliest_usage_date', 'usage_start_date', 'usage_end_date', '_month_boundary_export_start_date')))
            source = SourceEngine(engine,kind)
            source.transaction_guard = values.get('transaction_guard')
            source.on_complete = values.get('on_complete')
            detail_scope = None
            if kind=='D':
                vendor='gcp' if 'gcp' in function.__name__ else 'aws'
                account=values.get('account_id') or values['settings'].account_id
                start,end=values['usage_start_date'],values['usage_end_date']
                export_start=values.get('export_partition_start') or (start if vendor=='gcp' else start.replace(day=1))
                export_end=values.get('export_partition_end') or (end+timedelta(days=values['settings'].unmatched_resource_lag_days) if vendor=='gcp' else end.replace(day=1))
                detail_scope = {'job':function.__name__,'usage_start':str(start),'usage_end':str(end),
                    'export_start':str(export_start),'export_end':str(export_end)}
                if vendor != 'aws':
                    source.register([protocol.window(vendor,account,d) for d in dates(start,end)], scope=detail_scope)
            with tempfile.TemporaryFile('w+b') as spool:
                def fetch(**fetch_kwargs):
                    windows = set()
                    currencies = set()
                    ordinary_first = None
                    month_boundary_start = getattr(source, 'month_boundary_export_start', None)
                    expected_vendor = values.get('vendor') or ('gcp' if 'gcp' in function.__name__ else 'aws' if 'aws' in function.__name__ else 'azure')
                    expected_account = fetch_kwargs.get('account_id') or values.get('account_id') or getattr(values.get('settings'),'account_id',None)
                    for row in original(**fetch_kwargs):
                        if not row.get('vendor') or not row.get('account_id') or not row.get('usage_date'):
                            raise ValueError('Source row lacks canonical W identity')
                        if row['vendor']!=expected_vendor or row['account_id']!=expected_account:
                            raise ValueError('Source row belongs to another vendor/account')
                        w = protocol.window(row['vendor'],row['account_id'],row['usage_date'])
                        if expected_vendor == 'aws':
                            lower = fetch_kwargs.get('usage_start_date') or fetch_kwargs.get('earliest_usage_date')
                            upper = fetch_kwargs.get('usage_end_date')
                            partition = date.fromisoformat(str(row.get('export_partition_date')))
                            if ((lower and w['usage_date'] < str(lower)) or (upper and w['usage_date'] > str(upper))
                                    or not fetch_kwargs['export_partition_start'] <= partition <= fetch_kwargs['export_partition_end']):
                                raise protocol.CurrentConflict('AWS source returned a row outside its frozen request')
                            if month_boundary_start is not None and partition >= month_boundary_start:
                                ordinary_first = min(ordinary_first, w['usage_date']) if ordinary_first else w['usage_date']
                            configured = values.get('source')
                            if configured and configured.schema_version == 'aws_split_cost_v1' and row.get('currency', 'USD') != 'USD':
                                raise protocol.CurrentConflict('AWS split source requires its USD currency profile')
                        lower,upper=values.get('replacement_usage_start_date'),values.get('replacement_usage_end_date')
                        if lower is None or str(lower)<=w['usage_date']<=str(upper):
                            windows.add(protocol.canonical(w))
                        currencies.add(str(row.get('currency') or '').upper())
                        pickle.dump(row,spool)
                    # AWS split's automatic replacement deletes the inclusive
                    # min/max returned usage range across ALL billing partitions.
                    # Freeze its holes too, before the first business statement.
                    if kind=='S' and function.__name__=='run_sync_aws_billing_summary':
                        module=sys.modules[function.__module__]
                        configured=values.get('source')
                        schema=configured.schema_version if configured else module.AWS_CUR_LEGACY_SCHEMA_VERSION
                        replacing=(values.get('replace_existing_usage_dates') or
                            (schema==module.AWS_SPLIT_COST_SCHEMA_VERSION and not values.get('replace_existing_partitions')))
                        if replacing and windows:
                            observed=[json.loads(w)['usage_date'] for w in windows]
                            first=values['usage_start_date'] if values.get('replace_existing_usage_dates') else min(observed)
                            last=values['usage_end_date'] if values.get('replace_existing_usage_dates') else max(observed)
                            windows.update(protocol.canonical(protocol.window(expected_vendor,expected_account,d)) for d in dates(first,last))
                    # Requests with explicit usage ranges include dates returning
                    # no rows. Summary partition deletion also includes prior W.
                    vendor = values.get('vendor') or ('gcp' if 'gcp' in function.__name__ else
                              'aws' if 'aws' in function.__name__ else 'azure' if 'azure' in function.__name__ else None)
                    account = fetch_kwargs.get('account_id') or values.get('account_id')
                    settings = values.get('settings')
                    account = account or getattr(settings,'account_id',None)
                    start = fetch_kwargs.get('usage_start_date') or values.get('usage_start_date') or values.get('replacement_usage_start_date')
                    end = fetch_kwargs.get('usage_end_date') or values.get('usage_end_date') or values.get('replacement_usage_end_date')
                    if start and end and vendor and account:
                        windows.update(protocol.canonical(protocol.window(vendor,account,d)) for d in dates(start,end))
                    if kind == 'S' and vendor and account and (vendor != 'aws' or values.get('replace_existing_partitions')):
                        with source.engine.connect() as c:
                            previous = c.execute(text('''SELECT DISTINCT usage_date FROM cost_bq_export_summary_daily
                                WHERE vendor=:vendor AND account_id=:account
                                  AND export_partition_date BETWEEN :start AND :end
                                  AND (:lower IS NULL OR usage_date BETWEEN :lower AND :upper)'''),
                                {'vendor': vendor,'account': account,'start': fetch_kwargs['export_partition_start'],
                                     'end': fetch_kwargs['export_partition_end'],'lower': values.get('replacement_usage_start_date'),
                                     'upper': values.get('replacement_usage_end_date')}).scalars()
                            windows.update(protocol.canonical(protocol.window(vendor,account,d)) for d in previous)
                    if not windows:
                        raise protocol.CurrentConflict('Empty source has no proven W manifest/currency')
                    manifest = [json.loads(w) for w in sorted(windows)]
                    profile_id={('run_sync_azure_billing_summary','azure'):'azure_native',
                                ('run_sync_billing_summary','alibaba'):'alibaba_native'}.get((function.__name__,vendor))
                    profile=({'profile':profile_id,'vendor':vendor,'account_id':account,
                              'evidence':{'entrypoint':function.__module__+'.'+function.__name__}}
                             if kind=='S' and profile_id else None)
                    if source.attempt is None:
                        scope = detail_scope or {'job':function.__name__,'request':{
                            k:str(v) for k,v in fetch_kwargs.items() if k not in ('client','bigquery_client','page_size','limit')}}
                        if vendor == 'aws':
                            configured = values.get('source')
                            source.replay = {'job': function.__name__,
                                'profile': configured.schema_version if configured else 'aws_cur_legacy_v1',
                                'available_from': str(configured.available_from) if configured and configured.available_from else None,
                                'arguments': {
                                k: str(values[k]) if isinstance(values[k], date) else values[k]
                                for k in ('export_partition_start', 'export_partition_end', 'earliest_usage_date',
                                          'usage_start_date', 'usage_end_date', 'replace_existing_partitions',
                                          'replace_existing_usage_dates', 'split_replacement_by_day', 'allow_empty_replacement', 'queue_attribution', 'daily_followup', 'validate_guardrail')
                                if k in values}, 'request': {
                                    k: str(v) if isinstance(v, date) else v for k, v in fetch_kwargs.items()
                                    if k not in ('client', 'bigquery_client', 'page_size', 'limit')}}
                            if month_boundary_start is not None:
                                source.replay['arguments']['_month_boundary_export_start_date'] = str(month_boundary_start)
                            if kind == 'S' and values.get('daily_followup'):
                                source.followup = {'parent': 'pending', 'kubernetes': 'pending', 'detail': 'pending',
                                    'export_start': str(fetch_kwargs['export_partition_start']),
                                    'export_end': str(fetch_kwargs['export_partition_end'])}
                            module = sys.modules[function.__module__]
                            configured = values.get('source')
                            replacing = (values.get('replace_existing_usage_dates') or values.get('replace_existing_partitions')
                                or (kind == 'S' and configured and configured.schema_version == 'aws_split_cost_v1'))
                            def normalized_rows():
                                spool.seek(0)
                                while True:
                                    try:
                                        raw = pickle.load(spool)
                                    except EOFError:
                                        return
                                    yield (module._normalize_aws_summary_row(raw, source=configured or module.AwsBillingSource(account, values['settings'].billing_table))
                                           if kind == 'S' else module._normalize_resource_row(raw))
                            source.register_changed(manifest, scope, normalized_rows(), replacement=bool(replacing),
                                partitions=((fetch_kwargs['export_partition_start'], fetch_kwargs['export_partition_end'])
                                            if values.get('replace_existing_partitions') else None), detail_profile=profile,
                                month_boundary=fetch_kwargs['export_partition_end'] if month_boundary_start is not None else None,
                                ordinary_first=ordinary_first, summary_tolerance=summary_tolerance,
                                reprove_detail=(kind == 'D' and configured is not None
                                    and configured.schema_version == 'aws_split_cost_v1'
                                    and source.transaction_guard is not None
                                    and values.get('replace_existing_usage_dates', False)
                                    and values.get('split_replacement_by_day', False)
                                    and values['usage_start_date'] == values['usage_end_date']))
                        else:
                            source.register(manifest, scope=scope, detail_profile=profile)
                    elif not set(windows).issubset(source.attempt['tokens']):
                        raise protocol.CurrentConflict('Detail source returned a W outside its fixed request manifest')
                    source.currency = next(iter(currencies)) if len(currencies)==1 else ('USD' if not currencies and vendor=='gcp' else None)
                    spool.seek(0)
                    while True:
                        try:
                            row = pickle.load(spool)
                        except EOFError:
                            source.eof = True
                            break
                        yield row
                bound.arguments['engine'] = source
                bound.arguments['fetch_rows'] = fetch
                try:
                    result = function(*bound.args,**bound.kwargs)
                    if source.selected is not None:
                        result = replace(result, rows_written=source.rows_written)
                        if hasattr(result, 'touched_usage_dates'):
                            result = replace(result, touched_usage_dates=tuple(source.selected_days(result.touched_usage_dates)))
                    return result
                except Exception:
                    if source.attempt:
                        protocol.fail_input(source.engine,source.attempt,unknown=True)
                    raise
        return run
    return decorate


def attribution(function):
    signature = inspect.signature(function)
    @wraps(function)
    def run(engine,*args,**kwargs):
        if not protocol.enabled() or kwargs.get('dry_run',False):
            return function(engine,*args,**kwargs)
        bound = signature.bind(engine,*args,**kwargs)
        bound.apply_defaults()
        values = bound.arguments
        source_arg = values.get('source')
        vendor = source_arg.vendor if source_arg else 'tencent'
        account = source_arg.account_id if source_arg else sys.modules[function.__module__].ACCOUNT_ID
        source = SourceEngine(engine,'A')
        if source_arg and source_arg.vendor == 'aws' and source_arg.schema_version == 'aws_split_cost_v1':
            source.transaction_guard = values.get('transaction_guard')
        source.register([protocol.window(vendor,account,d) for d in dates(values['start_date'],values['end_date'])],
                        scope={'job':function.__name__,'start':str(values['start_date']),'end':str(values['end_date'])},
                        transaction_guard=values.get('transaction_guard'))
        source.eof = True  # SQL INSERT SELECT/validated split spool is exhausted before job success.
        bound.arguments['engine'] = source
        try:
            return function(*bound.args,**bound.kwargs)
        except Exception:
            protocol.fail_input(engine,source.attempt,unknown=True)
            raise
    return run
