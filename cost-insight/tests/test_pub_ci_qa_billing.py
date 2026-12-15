import hashlib
import json
from datetime import date
from decimal import Decimal

import pytest

from cost_insight.sources.pub_ci_qa_billing_export import (
    ACCOUNTS,
    BillingScope,
    QueryBudget,
    build_billing_query,
    canonical_json,
    canonical_utf8_size,
    fetch_billing_day,
    freeze_billing_day,
)

DAY = date(2026, 12, 11)
PERIOD = date(2026, 12, 1)


def scope(vendor='gcp', account='pingcap-testing-account', periods=(PERIOD,)):
    return BillingScope(vendor, account, DAY, periods)


def source_row(**changes):
    return {
        'provider': 'gcp', 'account_id': 'pingcap-testing-account',
        'billing_account_id': 'synthetic-billing', 'source_ledger': 'synthetic-ledger',
        'resource_daily_cost_key': 'full/source/key', 'usage_date': DAY,
        'billing_period': PERIOD, 'invoice_month': '202612', 'service': 'Compute',
        'service_code': 'compute', 'sku': 'sku-1', 'sku_description': 'CPU',
        'usage_type': 'hours', 'charge_type': 'Usage', 'resource_id': 'synthetic-id',
        'resource_name': 'synthetic-name', 'region': 'us-west1',
        'labels_json': '[{"key":"author","value":"synthetic-user"}]',
        'currency': 'CNY', 'list_price': '7.12345678901234567890123456789',
        'list_price_usd': '1.0000000005', 'usage_quantity': '0.123456789012345678901',
        'source_line_count': 2, 'billing_data_as_of': None, **changes,
    }


@pytest.mark.parametrize('standard', [None, 'conflicting-standard'])
def test_aws_original_resource_label_aliases_and_priority(standard):
    labels={'user_icost_owner_email':'resource@fixture.invalid','user_icost_project':'project',
        'user_icost_service':'service','user_icost_service_exec_id':'execution',
        'user_tenant':'tenant','user_shared_pool':'pool','user_cluster':'logical-cluster'}
    encoded=json.dumps([{'key':key,'value':value} for key,value in labels.items()])
    raw=source_row(provider='aws',account_id='296171618728',billing_account_id='',labels_json=encoded,
        tag_owner=standard,tag_project=standard,tag_tenant=standard,tag_shared_pool=standard,
        account_owner_email='governance@fixture.invalid',department_name='governance')
    row=freeze_billing_day(scope('aws','296171618728'),[raw]).summaries[0]
    assert {key:row[key] for key in ('owner','project','service','service_exec_id','org')}=={
        'owner':'resource@fixture.invalid','project':'project','service':'service',
        'service_exec_id':'execution','org':'tenant'}
    tags=json.loads(row['vendor_tags_json'])
    assert tags['shared_pool']=='pool' and tags['cluster']=='logical-cluster'
    assert tags.items() >= labels.items()
    assert 'source_payload_json' not in row


def test_aws_user_aliases_are_not_used_for_other_vendors_or_governance():
    raw=source_row(provider='azure',account_id=min(ACCOUNTS['azure']),
        labels_json=json.dumps({'user_icost_owner_email':'not-an-azure-alias',
                               'user_tenant':'not-an-azure-alias','user_shared_pool':'not-an-azure-alias'}),
        tag_owner=None,tag_project=None,tag_tenant=None,tag_shared_pool=None,
        account_owner_email='governance@fixture.invalid',department_name='governance')
    row=freeze_billing_day(scope('azure',raw['account_id']),[raw]).summaries[0]
    assert row['owner'] is None and row['org'] is None and row['project'] is None
    assert 'shared_pool' not in json.loads(row['vendor_tags_json'])


@pytest.mark.parametrize('labels,expected', [
    ({'k8s-label/prow.k8s.io/refs.base_ref':'legacy-primary',
      'prow.k8s.io/refs.base_ref':'legacy-secondary','k8s-label/branch':'generic'},'legacy-primary'),
    ({'prow.k8s.io/refs.base_ref':'legacy-secondary','branch':'generic'},'legacy-secondary'),
    ({'branch':'generic'},'generic'),({},'standard'),
])
def test_gcp_legacy_refs_branch_priority_before_additional_fallbacks(labels,expected):
    raw=source_row(labels_json=json.dumps(labels),tag_branch='standard')
    assert freeze_billing_day(scope(),[raw]).summaries[0]['target_branch']==expected


def test_source_usd_projects_once_with_original_precision_bound_only_by_digest():
    frozen = freeze_billing_day(scope(), [source_row()])
    row = frozen.summaries[0]
    assert row['list_cost'] == Decimal('1.000000001')
    assert row['currency'] == 'USD'
    assert [row[k] for k in ('effective_cost', 'credit_amount', 'net_cost')] == [None]*3
    assert 'source_payload_json' not in row
    for field, changed in (
        ('list_price', '7.12345678901234567890123456788'),
        ('usage_quantity', '0.123456789012345678902'),
        ('list_price_usd', '1.0000000006'),
    ):
        other = freeze_billing_day(scope(), [source_row(**{field: changed})])
        assert other.summaries == frozen.summaries  # No original-precision copy in facts.
        assert other.details == frozen.details
        assert other.input_digest != frozen.input_digest
    assert row['author'] == 'synthetic-user'
    assert frozen.details[0]['resource_id'] == 'synthetic-id'
    assert frozen.details[0]['resource_name'] == 'synthetic-name'
    assert frozen.details[0]['source_summary_row_hash'] == row['source_row_hash']
    from cost_insight.jobs.sync_pub_ci_qa_billing import sync_billing_day

    with pytest.raises(ValueError, match='replacement authority'):
        sync_billing_day(None, frozen, enabled=True, owner='fixture', run_id='fixture', lookup_digest='fixture')


def test_null_labels_preserve_missing_identity_and_all_charges():
    frozen = freeze_billing_day(scope(), [
        source_row(labels_json='null', resource_id=None, resource_name='',
                   list_price_usd='-0.25'),
        source_row(resource_daily_cost_key='another-sku', sku='sku-2',
                   labels_json='{}', resource_id=None, resource_name=None, list_price_usd='0'),
    ])
    assert len(frozen.summaries) == 2
    assert frozen.details == ()
    assert sum(r['list_cost'] for r in frozen.summaries) == Decimal('-0.250000000')
    assert frozen.summaries[0]['owner'] is None
    assert frozen.summaries[0]['is_split_source'] is False


APPROVED_ACCOUNTS = [
    ('gcp', 'pingcap-testing-account'), ('gcp', 'qa-infra-dev'),
    ('gcp', 'gcp-qa-system-testing-dev'), ('gcp', 'qa-kernel-test'),
    ('gcp', 'gcp-qa-dbaas-dev'), ('aws', '131464424160'), ('aws', '296171618728'),
    ('aws', '380838443567'), ('aws', '676546228356'), ('aws', '986330900858'),
    ('azure', 'aaa5414d-7537-4e24-99bd-a7a841221810'),
    ('azure', 'abd27163-b965-4217-8cba-2a4c799579fe'), ('alibaba', '5028760335873601'),
]


def test_public_allowlist_is_exactly_the_thirteen_approved_accounts():
    assert {(v, a) for v, accounts in ACCOUNTS.items() for a in accounts} == set(APPROVED_ACCOUNTS)
    with pytest.raises(ValueError, match='legacy split'):
        scope('aws', '946646677266')


@pytest.mark.parametrize('vendor,account', APPROVED_ACCOUNTS)
def test_only_four_dedicated_views_and_thirteen_approved_accounts(vendor, account):
    sql = build_billing_query(scope(vendor, account))
    assert f'pub_ci_qa_cloud_cost.{vendor}_resource_daily_cost' in sql
    assert 'account_id = @account_id' in sql and 'billing_period IN UNNEST' in sql
    assert 'net_cost' not in sql and 'effective' not in sql and 'raw_' not in sql
    assert ('tag_used_by = @used_by' in sql) == (account == '380838443567')


def test_stale_split_scope_rejects_query_and_input_before_reading():
    from unittest.mock import Mock

    stale = scope('aws', '296171618728')
    object.__setattr__(stale, 'account_id', '946646677266')
    client = Mock()
    with pytest.raises(ValueError, match='legacy split'):
        build_billing_query(stale)
    with pytest.raises(ValueError, match='legacy split'):
        fetch_billing_day(client, stale, budget=QueryBudget())
    client.query.assert_not_called()
    def unread_input():
        pytest.fail('Excluded split account must not read frozen input')
        yield
    with pytest.raises(ValueError, match='legacy split'):
        freeze_billing_day(stale, unread_input())


def test_query_server_cap_uses_remaining_total_before_starting_query():
    from types import SimpleNamespace
    from unittest.mock import Mock
    client = Mock()
    preview = SimpleNamespace(total_bytes_processed=19)
    job = SimpleNamespace(total_bytes_processed=19,
                          result=Mock(return_value=SimpleRows([source_row()])))
    client.query.side_effect = [preview, job]
    budget = QueryBudget(total_scan_bytes=20, per_query_scan_bytes=100)
    frozen = fetch_billing_day(client, scope(), budget=budget)
    assert len(frozen.summaries) == 1
    assert budget.scanned_bytes == 19
    assert all(c.kwargs['location'] == 'us-west1' for c in client.query.call_args_list)
    assert all(c.kwargs['job_config'].maximum_bytes_billed == 20
               for c in client.query.call_args_list)
    client.query.reset_mock()
    client.query.side_effect = [SimpleNamespace(total_bytes_processed=2)]
    with pytest.raises(ValueError, match='scan'):
        fetch_billing_day(client, scope(), budget=budget)
    assert client.query.call_count == 1
    assert budget.failed
    with pytest.raises(ValueError, match='stopped'):
        fetch_billing_day(client, scope(), budget=budget)
    assert client.query.call_count == 1


@pytest.mark.parametrize('changes', [
    {'provider': 'aws'}, {'account_id': ''}, {'source_ledger': ''}, {'net_cost': None},
    {'resource_daily_cost_key': ''}, {'usage_date': '2026-12-10'},
    {'billing_period': '2026-11-01'}, {'list_price_usd': 'NaN'},
    {'list_price_usd': '10000000'}, {'list_price_usd': 0.1},
    {'labels_json': '[{"key":"a","value":"x"},{"key":"a","value":"y"}]'},
    {'labels_json': '{"a":"x","a":"y"}'}, {'labels_json': '[1]'},
    {'labels_json': '{"a":12}'}, {'billing_account_id': 12},
])
def test_invalid_source_contract_rejected(changes):
    with pytest.raises((ValueError, TypeError)):
        freeze_billing_day(scope(), [source_row(**changes)])


@pytest.mark.parametrize('alias', ['usedby','user_usedby','used_by','user:usedby','user_used_by'])
@pytest.mark.parametrize('as_array', [True, False])
def test_f04_all_aliases_cannot_contradict_standard_tag(alias, as_array):
    labels=[{'key':alias,'value':'other-scope'}] if as_array else {alias:'other-scope'}
    row=source_row(provider='aws',account_id='380838443567',tag_used_by='prod-us-west-2-f04',
                   labels_json=json.dumps(labels))
    with pytest.raises(ValueError, match='F04'):
        freeze_billing_day(scope('aws','380838443567'),[row])


def test_full_key_and_cross_period_are_distinct_but_order_is_stable():
    long='雪'*4000
    s=scope(periods=(PERIOD,date(2026,11,1)))
    rows=[source_row(resource_daily_cost_key=long),
          source_row(resource_daily_cost_key=long,billing_period=date(2026,11,1))]
    first=freeze_billing_day(s,rows)
    assert first.input_digest==freeze_billing_day(s,reversed(rows)).input_digest
    assert len({r['source_row_hash'] for r in first.summaries})==2
    expected = hashlib.sha256(canonical_json([
        'pub_ci_qa_usd_v1', 'gcp', 'pingcap-testing-account', 'synthetic-ledger',
        '2026-12-01', '2026-12-11', long,
    ]).encode()).hexdigest()
    assert first.summaries[0]['source_row_hash'] == expected
    changed = freeze_billing_day(s, [source_row(resource_daily_cost_key=long[:-1]+'雨'), rows[1]])
    assert changed.input_digest != first.input_digest
    assert changed.summaries[0]['source_row_hash'] != expected
    assert long not in repr(first)
    with pytest.raises(ValueError, match='Duplicate'):
        freeze_billing_day(scope(),[source_row(),source_row()])
    with pytest.raises(ValueError, match='aggregate'):
        freeze_billing_day(scope(),[source_row(list_price_usd='5000000'),
            source_row(resource_daily_cost_key='other',list_price_usd='5000000')])


@pytest.mark.parametrize('value', [None,True,False,0,-123,'雪😀\\n\\t\\"\\\\', {'a':['雪',None,12]}, [], {}])
def test_encoding_guard_matches_independent_utf8_encoder(value):
    assert canonical_utf8_size(value)==len(canonical_json(value).encode('utf-8'))


@pytest.mark.parametrize('namespace,workload,service,sku,expected', [
    ('test','pod','Compute Engine','vCPU',('gke_direct','unclassified','cpu')),
    ('kube:unallocated',None,'Compute Engine','RAM',('gke_residual','idle','memory')),
    ('kube:system-overhead',None,'Compute Engine','disk',('gke_residual','system_overhead','storage')),
    (None,None,'Kubernetes Engine','control',('gke_residual','control_plane','control_plane')),
])
def test_gcp_consumes_existing_gke_classification_without_redistributing(namespace,workload,service,sku,expected):
    tags={'goog-k8s-cluster-name':'fixture-cluster'}
    if namespace is not None:tags['k8s-namespace']=namespace
    if workload is not None:tags['k8s-workload-name']=workload
    row=freeze_billing_day(scope(),[source_row(labels_json=json.dumps(tags),service=service,sku_description=sku)]).summaries[0]
    assert (row['source_allocation_scope'],row['kubernetes_residual_type'],row['kubernetes_cost_component'])==expected
    assert row['source_schema_version']=='pub_ci_qa_usd_v1'
    assert row['list_cost']==Decimal('1.000000001')


class SimpleRows(list):
    @property
    def total_rows(self):
        return len(self)
