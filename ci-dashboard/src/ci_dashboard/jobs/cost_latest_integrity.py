"""Scheduled account/day presence and actual Dashboard current-detail checks (read only)."""
from __future__ import annotations

import signal
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from threading import current_thread, main_thread

from sqlalchemy import text

from ci_dashboard.common.config import CostFreshnessSettings
from ci_dashboard.common.cost_serving import ESSD_SOURCE, ESSD_TABLES

PUBLIC_PROFILE = 'pub_ci_qa_usd_v1'
SHANGHAI = timezone(timedelta(hours=8))
TOLERANCE = Decimal('0.01')
SCOPE = 'vendor IN (:vendor,:upper_vendor) AND account_id=:account'


@dataclass
class LatestCostResult:
    vendor: str
    account_id: str
    latest_day: date | None = None
    cp1: str = '无法确认：检查未完成'
    cp2: str | None = None
    cp3: str = '无法确认：检查未完成'
    error: str | None = None
    excluded: bool = False
    overview: dict = field(default_factory=dict)
    source: dict = field(default_factory=dict, repr=False)

    @property
    def passed(self) -> bool | None:
        if self.excluded:
            return None
        return all(value == '正常' for value in (self.cp1, self.cp2, self.cp3) if value is not None)

    def brief(self) -> str:
        return f"{self.latest_day or '日期未知'}：" + '；'.join(
            f'CP{index} {value}' for index, value in enumerate((self.cp1, self.cp2, self.cp3), 1)
            if value is not None and value != '正常'
        )


class CostDataUnknown(ValueError):
    """Safe, user-facing reason why monetary comparison is unavailable."""


def amount(value) -> Decimal:
    if value is None:
        raise CostDataUnknown('金额缺失(NULL)')
    try:
        if isinstance(value, bool):
            raise ValueError('Boolean amount')
        number = Decimal(str(value))
        if not number.is_finite():
            raise ValueError('Nonfinite amount')
    except (ValueError, TypeError, InvalidOperation) as exc:
        raise CostDataUnknown('金额无效') from exc
    return number


@contextmanager
def time_budget(seconds):
    """Bound SDK/SQL/credential waits too; the CronJob CLI runs on the main thread."""
    if seconds <= 0:
        raise TimeoutError('Check budget exhausted')
    if current_thread() is not main_thread():
        raise RuntimeError('Bounded freshness checks require the CLI main thread')
    def expired(signum, frame):
        raise TimeoutError('Check deadline exceeded')
    handler = signal.getsignal(signal.SIGALRM)
    old_seconds, old_interval = signal.getitimer(signal.ITIMER_REAL)
    started = time.monotonic()
    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, min(seconds, old_seconds) if old_seconds else seconds)
    try:
        yield
        if time.monotonic() - started >= seconds:
            raise TimeoutError('Check deadline exceeded')
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, handler)
        if old_seconds:
            signal.setitimer(signal.ITIMER_REAL, max(.001, old_seconds - (time.monotonic() - started)), old_interval)


def target_days(source, today):
    lag = 4 if source.get('source_schema_version') == PUBLIC_PROFILE or source['vendor'].lower() == 'tencent' else 2
    return tuple(today - timedelta(days=lag + n) for n in range(3))


def read_sources(engine):
    with engine.connect() as c:
        return [dict(row) for row in c.execute(text(
            'SELECT * FROM cost_sources WHERE is_active=1 ORDER BY vendor,account_id'
        )).mappings()]


def metrics(source):
    # Public has no net price. Resource details expose list price, and Tencent net price.
    return ('list_cost',) if source.get('source_schema_version') == PUBLIC_PROFILE else ('list_cost', 'net_cost')


def totals(c, relation, params, names, *, list_expression='list_cost'):
    expressions = {name: list_expression if name == 'list_cost' else name for name in names}
    rows = c.execute(text(f'''SELECT currency,COUNT(*) AS n,
        {','.join(f'SUM({expr}) AS {name},COUNT({expr}) AS {name}_n' for name, expr in expressions.items())}
        FROM {relation} WHERE {SCOPE} AND usage_date=:day GROUP BY currency'''), params).mappings()
    result = {}
    for row in rows:
        currency = row['currency']
        if (not isinstance(currency, str) or len(currency) != 3 or not currency.isalpha()
                or currency != currency.upper() or currency in result):
            raise CostDataUnknown('币种无效')
        if any(row[name + '_n'] != row['n'] for name in names):
            raise CostDataUnknown('金额缺失(NULL)')
        result[currency] = {name: amount(row[name]) for name in names}
    if not result:
        raise CostDataUnknown('目标日无可比金额数据')
    return result


def compare(expected, actual, *, expected_label='总览', actual_label='明细'):
    if expected.keys() != actual.keys():
        return '无法确认：币种不一致'
    differences = []
    for currency, values in expected.items():
        for name, value in values.items():
            if name not in actual[currency]:
                return '无法确认：可比金额缺失'
            delta = value - actual[currency][name]
            if abs(delta) > TOLERANCE:
                differences.append(
                    f'{name} {expected_label}={value:f}，{actual_label}={actual[currency][name]:f}，'
                    f'差额({expected_label}-{actual_label})={delta:+f} {currency}'
                )
    return '，'.join(differences) or '正常'


def _current_totals(c, source, params, names):
    result = {}
    if (source['vendor'].lower(), source['account_id']) == ESSD_SOURCE:
        # One vector total per fingerprint, then join disks: never disks x members.
        columns = ','.join(f'SUM({name}) AS {name},COUNT({name}) AS {name}_n' for name in names)
        # Preserve NULL members instead of letting SUM silently discard them.
        member_amounts = ','.join(
            f'CASE WHEN a.{name}_n=a.n THEN a.{name} ELSE NULL END AS {name}' for name in names)
        relation = f'''(SELECT currency,{','.join(names)} FROM cost_resource_serving_current_daily
            WHERE {SCOPE} AND usage_date=:day
            UNION ALL
            SELECT d.currency,{member_amounts}
            FROM {ESSD_TABLES[0]} d LEFT JOIN (
                SELECT vendor,account_id,usage_date,allocation_fingerprint,currency,COUNT(*) AS n,{columns}
                FROM {ESSD_TABLES[1]} WHERE {SCOPE} AND usage_date=:day
                GROUP BY vendor,account_id,usage_date,allocation_fingerprint,currency
            ) a ON a.vendor=d.vendor AND a.account_id=d.account_id AND a.usage_date=d.usage_date
                AND a.allocation_fingerprint=d.allocation_fingerprint AND a.currency=d.currency
            WHERE d.vendor IN (:vendor,:upper_vendor) AND d.account_id=:account AND d.usage_date=:day
        )'''
        rows = c.execute(text(f'''SELECT currency,COUNT(*) AS n,
            {','.join(f'SUM({name}) AS {name},COUNT({name}) AS {name}_n' for name in names)}
            FROM {relation} detail GROUP BY currency'''), params).mappings()
        for row in rows:
            currency = row['currency']
            if currency != 'CNY' or any(row[name + '_n'] != row['n'] for name in names):
                raise CostDataUnknown('ESSD 币种无效或分配成员缺失(NULL)')
            result[currency] = {name: amount(row[name]) for name in names}
        if not result:
            raise CostDataUnknown('目标日资源明细缺失')
        return result
    return totals(c, 'cost_resource_serving_current_daily', params, names)


def run_latest_cost_checks(engine, settings: CostFreshnessSettings, *, now=None, deadline=None):
    """CP1 target day exists; CP3 actual overview vs actual current resources, no run metadata."""
    if not settings.enabled:
        return []
    now = now or datetime.now(UTC)
    today = now.astimezone(SHANGHAI).date()
    deadline = deadline if deadline is not None else time.monotonic() + 900
    try:
        with time_budget(min(60, deadline - time.monotonic())):
            sources = read_sources(engine)
    except Exception as exc:
        return [LatestCostResult('registry', '*', error=str(exc))]
    if not sources:
        return [LatestCostResult('registry', '*', cp1='无法确认：没有启用的数据源')]
    results = []
    for source in sources:
        vendor, account = source['vendor'].lower(), source['account_id']
        if f'{vendor}/{account}' in settings.excluded_sources:
            results.append(LatestCostResult(vendor, account, excluded=True, source=source))
            continue
        for day in target_days(source, today):
            result = LatestCostResult(vendor, account, day, source=source)
            results.append(result)
            params = dict(vendor=vendor, upper_vendor=vendor.upper(), account=account, day=day)
            try:
                with time_budget(min(60, deadline - time.monotonic())):
                    with engine.connect() as c:
                        exists = c.execute(text(f'''SELECT 1 FROM cost_attribution_daily
                            WHERE {SCOPE} AND usage_date=:day LIMIT 1'''), params).first()
                        result.cp1 = '正常' if exists else '目标日数据缺失'
                        names = metrics(source)
                        expr = 'c.list_cost'
                        if vendor == 'gcp':
                            from ci_dashboard.api.queries.cost import _billing_report_list_cost_expr
                            expr = _billing_report_list_cost_expr('c')
                        result.overview = totals(c, 'cost_attribution_daily c', params, names,
                                                 list_expression=expr)
                        if vendor == 'gcp' and set(result.overview) != {'USD'}:
                            result.overview = {}
                            raise CostDataUnknown('GCP 总览币种不是 USD，无法同币比较')
                        detail = _current_totals(c, source, params, names)
                        result.cp3 = compare(result.overview, detail)
            except CostDataUnknown as exc:
                result.cp3 = f'无法确认：{exc}'
                result.error = str(exc)
            except TimeoutError as exc:
                result.cp3 = '无法确认：总览或资源明细查询超时'
                result.error = str(exc)
            except Exception as exc:
                result.cp3 = '无法确认：总览或资源明细查询失败'
                result.error = str(exc)
    return results
