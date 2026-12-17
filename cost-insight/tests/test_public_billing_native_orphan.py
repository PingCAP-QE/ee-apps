"""Production SQL access-path contract with real SQLite existence checks, no event hooks."""
import re
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from cost_insight.jobs.sync_pub_ci_qa_billing import _stored_billing_rows
from cost_insight.sources.pub_ci_qa_billing_export import BillingScope
from test_pub_billing_sync import pub_engine as pub_engine  # noqa: PLC0414 -- fixture re-export

ACCOUNT = 'pingcap-testing-account'
DAY = date(2026, 12, 15)


class MysqlSQLOnSQLite:
    """Record MySQL index/lock SQL, stripping only unsupported syntax for SQLite."""
    dialect = SimpleNamespace(name='mysql')

    def __init__(self, connection):
        self.connection = connection
        self.statements = []

    def execute(self, statement, parameters=None):
        sql = str(statement)
        self.statements.append((sql, parameters))
        sql = re.sub(r' FORCE INDEX\([a-z_]+\)', '', sql).replace(' FOR UPDATE', '')
        return self.connection.execute(text(sql), parameters)


def insert_groups(c, groups):
    for group in groups:
        c.execute(text("INSERT INTO cost_resource_serving_daily "
            "(vendor,account_id,usage_date,basis_key,group_id) "
            "VALUES('gcp',:account,'2026-11-30','native',:group)"),
            {'account': ACCOUNT, 'group': group})


def test_empty_exact_gcp_native_day_uses_42_bounded_groups_and_only_target_locks(pub_engine):
    with pub_engine.begin() as c:
        insert_groups(c, [None, -1, 0, *range(1, 40)])
        proxy = MysqlSQLOnSQLite(c)
        result = _stored_billing_rows(proxy, BillingScope('gcp', ACCOUNT, DAY,
                                       (DAY.replace(day=1),)), for_update=True)
        assert not any(result.values())
        enum = [(sql, p) for sql, p in proxy.statements if sql.startswith('SELECT group_id')]
        checks = [(sql, p) for sql, p in proxy.statements
                  if sql.startswith('SELECT 1 FROM cost_resource_serving_daily')]
        assert len(enum) == 42 and len(checks) == 42
        assert all('FOR UPDATE' not in sql for sql, _ in enum)
        assert all('FORCE INDEX(idx_resource_serving_group_date)' in sql for sql, _ in checks)
        assert any('group_id IS NULL' in sql for sql, _ in checks)
        for sql, params in proxy.statements:
            if 'FOR UPDATE' in sql:
                assert 'vendor=:vendor' in sql and 'account_id=:account_id' in sql
                assert 'usage_date=:usage_date' in sql
                assert params['usage_date'] == DAY and params['account_id'] == ACCOUNT


@pytest.mark.parametrize('count', [0, 1, 41, 127, 128, 129])
def test_group_budget_reserves_null_and_fails_closed_at_128_non_null(pub_engine, count):
    with pub_engine.begin() as c:
        insert_groups(c, [None, *range(count)])
        proxy = MysqlSQLOnSQLite(c)
        billing_scope = BillingScope('gcp', ACCOUNT, DAY, (DAY.replace(day=1),))
        if count >= 128:
            with pytest.raises(ValueError, match='budget'):
                _stored_billing_rows(proxy, billing_scope, for_update=True)
        else:
            assert not any(_stored_billing_rows(proxy, billing_scope, for_update=True).values())
        checks = [sql for sql, _ in proxy.statements
                  if sql.startswith('SELECT 1 FROM cost_resource_serving_daily')]
        assert len(checks) <= 128
        if count < 128:
            assert len(checks) == count + 1
            assert 'group_id IS NULL' in checks[-1]


@pytest.mark.parametrize('group', [None, -5, 0, 42])
@pytest.mark.parametrize('version', ['old-inactive', 'another-version'])
def test_orphan_in_any_native_version_or_null_group_is_never_accepted(pub_engine, group, version):
    with pub_engine.begin() as c:
        insert_groups(c, [None, -5, 0, 42, 42])
        c.execute(text('INSERT INTO cost_resource_serving_daily '
            '(vendor,account_id,usage_date,basis_key,group_id,materialization_version) '
            "VALUES('gcp',:account,:day,'native',:group,:version)"),
            {'account': ACCOUNT, 'day': DAY, 'group': group, 'version': version})
        with pytest.raises(ValueError, match='Orphan'):
            _stored_billing_rows(MysqlSQLOnSQLite(c), BillingScope('gcp', ACCOUNT, DAY,
                                 (DAY.replace(day=1),)), for_update=True)


@pytest.mark.parametrize('vendor,account,day,basis', [
    ('gcp', 'qa-infra-dev', DAY, 'native'),
    ('aws', '676546228356', DAY, 'native'),
    ('gcp', ACCOUNT, date(2026, 11, 30), 'native'),
    ('gcp', ACCOUNT, DAY, 'amortized'),
    ('gcp', ACCOUNT, DAY, None),
])
def test_unrelated_scope_or_unproven_native_domain_keeps_original_path(pub_engine, vendor, account, day, basis):
    with pub_engine.begin() as c:
        c.execute(text('INSERT INTO cost_resource_serving_daily '
            '(vendor,account_id,usage_date,basis_key,group_id) '
            'VALUES(:vendor,:account,:day,:basis,999)'),
            {'vendor': vendor, 'account': account, 'day': '2026-11-29', 'basis': basis})
        proxy = MysqlSQLOnSQLite(c)
        _stored_billing_rows(proxy, BillingScope(vendor, account, day, (day.replace(day=1),)),
                             for_update=True)
        assert not any(sql.startswith('SELECT group_id') for sql, _ in proxy.statements)
        checks = [sql for sql, _ in proxy.statements
                  if sql.startswith('SELECT 1 FROM cost_resource_serving_daily')]
        assert len(checks) == 1 and checks[0].endswith('FOR UPDATE')


def test_attribution_and_publication_orphans_still_rejected(pub_engine):
    for table in ('cost_attribution_daily', 'cost_resource_serving_publication'):
        with pub_engine.begin() as c:
            if table == 'cost_resource_serving_publication':
                insert_groups(c, [None, 7])
            c.execute(text(f'INSERT INTO {table}(vendor,account_id,usage_date) VALUES(:v,:a,:d)'),
                      {'v': 'gcp', 'a': ACCOUNT, 'd': DAY})
            with pytest.raises(ValueError, match='Orphan'):
                _stored_billing_rows(MysqlSQLOnSQLite(c), BillingScope('gcp', ACCOUNT, DAY,
                                     (DAY.replace(day=1),)), for_update=True)
            c.execute(text(f'DELETE FROM {table}'))
