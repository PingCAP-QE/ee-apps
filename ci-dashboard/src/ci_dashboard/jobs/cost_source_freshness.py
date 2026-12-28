"""Authoritative read-only three-day cost reconciliation, isolated by account."""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import UTC, date, datetime

from sqlalchemy import text

from ci_dashboard.jobs.cost_latest_integrity import (
    PUBLIC_PROFILE, SHANGHAI, SCOPE, CostDataUnknown, amount, compare,
    metrics, run_latest_cost_checks, time_budget,
)

_PUB_DATASET = 'warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost'
_PUB_ACCOUNTS = {
    'gcp': {'pingcap-testing-account', 'qa-infra-dev', 'gcp-qa-system-testing-dev',
            'qa-kernel-test', 'gcp-qa-dbaas-dev'},
    'aws': {'131464424160', '296171618728', '380838443567', '676546228356', '986330900858'},
    'azure': {'aaa5414d-7537-4e24-99bd-a7a841221810', 'abd27163-b965-4217-8cba-2a4c799579fe'},
    'alibaba': {'5028760335873601'},
}
_SPLIT_TABLE = 'pingcap-testing-account.multicloud_cur.ods_aws_946646677266_split_cost'


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('Cost check budget exhausted')
    return remaining


def _public_registry_valid(source):
    vendor = source['vendor'].lower()
    return (source['account_id'] in _PUB_ACCOUNTS.get(vendor, set())
            and source.get('source_table') == f'{_PUB_DATASET}.{vendor}_resource_daily_cost'
            and str(source.get('billing_cutover_usage_date')) == '2026-12-01')


def _bq_rows(client, sql, parameters, location, settings, budget, deadline, *, reserve=False):
    from google.cloud import bigquery

    timeout = min(settings.timeout_seconds, _remaining(deadline))
    kwargs = dict(location=location, timeout=timeout, retry=None, job_retry=None)
    def config(dry, cap):
        return bigquery.QueryJobConfig(dry_run=dry, use_query_cache=True,
            job_timeout_ms=int(timeout * 1000), maximum_bytes_billed=cap, query_parameters=parameters)
    dry = client.query(sql, job_config=config(True, budget), **kwargs)
    _remaining(deadline)
    estimate = dry.total_bytes_processed
    if type(estimate) is not int or not 0 <= estimate <= budget:
        raise ValueError('Unknown/over-budget BigQuery estimate')
    mib = 1024**2
    cap = max(10 * mib, ((estimate + mib - 1) // mib) * mib) if reserve else budget
    if cap > budget:
        raise ValueError('Insufficient remaining BigQuery byte budget')
    job = client.query(sql, job_config=config(False, cap), **kwargs)
    try:
        rows = []
        for row in job.result(timeout=min(timeout, _remaining(deadline)), retry=None, job_retry=None):
            _remaining(deadline)
            rows.append(dict(row))
        _remaining(deadline)
        return rows, budget - cap
    except Exception:
        try:
            job.cancel(timeout=min(5, _remaining(deadline)), retry=None)
        except Exception:
            pass
        raise


def _bq_totals(source, days, settings, client, deadline):
    from google.cloud import bigquery

    vendor, account = source['vendor'].lower(), source['account_id']
    public = source.get('source_schema_version') == PUBLIC_PROFILE
    parameters = [bigquery.ScalarQueryParameter('account', 'STRING', account)]
    parameters.extend(bigquery.ScalarQueryParameter(name, 'DATE', value) for name, value in {
        'usage_start': min(days), 'usage_end': max(days),
    }.items())
    if public:
        if not _public_registry_valid(source) or min(days) < date(2026, 12, 1):
            raise ValueError('Invalid public source registration/cutover')
        project, location = settings.project, settings.location
        if not project or not re.fullmatch(r'[a-z][a-z0-9-]{4,61}[a-z0-9]', project) or location != 'us-west1':
            raise ValueError('Invalid public query project/location')
        f04 = "AND tag_used_by='prod-us-west-2-f04'" if vendor == 'aws' and account == '380838443567' else ''
        table = f'`{_PUB_DATASET}.{vendor}_resource_daily_cost`'
        scope = f'account_id=@account AND usage_date BETWEEN @usage_start AND @usage_end {f04}'
        # Usage and invoice months are independent: discover ALL visible billing periods.
        discovery = f'SELECT billing_period FROM {table} WHERE {scope} GROUP BY billing_period'
        # Match the importer: round EACH original USD amount half-away from zero to nine places.
        sql = f'''SELECT usage_date,'USD' AS currency,COUNT(*) AS n,
            SUM(ROUND(CAST(list_price_usd AS BIGNUMERIC),9)) AS list_cost,
            COUNT(list_price_usd) AS list_cost_n FROM {table}
            WHERE {scope} AND billing_period IN UNNEST(@billing_periods) GROUP BY usage_date'''
    elif (vendor == 'aws' and account == '946646677266'
          and source.get('source_schema_version') == 'aws_split_cost_v1'
          and source.get('source_table') == _SPLIT_TABLE):
        project, location = 'pingcap-testing-account', 'US'
        expr = "CASE WHEN line_item_line_item_type IN ('Usage','SavingsPlanCoveredUsage') THEN line_item_unblended_cost ELSE 0 END"
        sql = f'''SELECT DATE(line_item_usage_start_date) AS usage_date,'USD' AS currency,
            COUNT(*) AS n,SUM(CAST(({expr}) AS BIGNUMERIC)) AS list_cost,
            COUNT({expr}) AS list_cost_n,
            SUM(CAST(line_item_unblended_cost AS BIGNUMERIC)) AS net_cost,
            COUNT(line_item_unblended_cost) AS net_cost_n FROM `{_SPLIT_TABLE}`
            WHERE line_item_usage_account_id=@account
              AND DATE(line_item_usage_start_date) BETWEEN @usage_start AND @usage_end
              AND DATE(bill_billing_period_start_date) BETWEEN @month_start AND @month_end
            GROUP BY usage_date'''
        parameters.extend(bigquery.ScalarQueryParameter(name, 'DATE', value) for name, value in {
            'month_start': min(days).replace(day=1), 'month_end': max(days).replace(day=1),
        }.items())
    else:
        raise ValueError('Unverified source profile: no authoritative amount fallback')
    if settings.maximum_bytes_billed <= 0 or settings.timeout_seconds <= 0:
        raise ValueError('Nonpositive query limit')
    if client is None:
        client = bigquery.Client(project=project, location=location)
    budget = settings.maximum_bytes_billed
    if public:
        rows, budget = _bq_rows(client, discovery, parameters, location, settings, budget, deadline, reserve=True)
        periods = [row['billing_period'] for row in rows]
        if any(type(p) is not date or p.day != 1 for p in periods) or len(set(periods)) != len(periods):
            raise ValueError('Invalid public billing periods')
        if not periods:
            return {}, {}
        parameters.append(bigquery.ArrayQueryParameter('billing_periods', 'DATE', sorted(periods)))
    rows, _ = _bq_rows(client, sql, parameters, location, settings, budget, deadline, reserve=public)
    totals, errors = {}, {}
    for row in rows:
        day, currency = row['usage_date'], row['currency']
        if (type(day) is not date or day not in days or currency != 'USD'
                or day in totals or day in errors or type(row['n']) is not int or row['n'] <= 0):
            raise ValueError('Invalid source day/currency scope')
        try:
            names = metrics(source)
            if any(row[name + '_n'] != row['n'] for name in names):
                raise CostDataUnknown('权威源金额缺失(NULL)')
            totals[day] = {'USD': {name: amount(row[name]) for name in names}}
        except CostDataUnknown as exc:
            errors[day] = str(exc)
    return totals, errors


def _tencent_client(settings):
    from tencentcloud.billing.v20180709.billing_client import BillingClient
    from tencentcloud.common.credential import EnvironmentVariableCredential
    from tencentcloud.common.profile.client_profile import ClientProfile
    from tencentcloud.common.profile.http_profile import HttpProfile

    credential = EnvironmentVariableCredential().get_credential()
    if credential is None:
        raise ValueError('Missing Tencent billing credentials')
    profile = ClientProfile(httpProfile=HttpProfile(reqTimeout=settings.timeout_seconds), retryer=None)
    return BillingClient(credential, '', profile)


def _tencent_totals(source, days, settings, client, deadline):
    from tencentcloud.billing.v20180709.models import DescribeBillDetailForOrganizationRequest

    client = client or _tencent_client(settings)
    totals, errors, next_request = {}, {}, 0
    for bill_day in sorted(days):
        offset, expected, context = 0, None, None
        seen_pages = set()
        for _ in range(10000):
            _remaining(deadline)
            # Organization billing allows 2 requests/s. Include network time in the interval.
            delay = max(0, next_request - time.monotonic())
            if delay:
                time.sleep(min(delay, _remaining(deadline)))
            _remaining(deadline)
            request = DescribeBillDetailForOrganizationRequest()
            request.BeginTime = f'{bill_day} 00:00:00'
            request.EndTime = f'{bill_day} 23:59:59'
            request.Offset, request.Limit, request.NeedRecordNum = offset, 100, 1
            if context:
                request.Context = context
            next_request = time.monotonic() + .5
            response = client.DescribeBillDetailForOrganization(request)
            _remaining(deadline)  # SDKs may catch a SIGALRM; never continue paging on that basis.
            payload = json.loads(response.to_json_string())
            total, details = payload.get('Total'), payload.get('DetailSet')
            if (type(total) is not int or total < 0 or not isinstance(details, list)
                    or len(details) > 100 or offset + len(details) > total
                    or (expected is not None and total != expected)):
                raise ValueError('Invalid/changed Tencent pagination total')
            expected = total
            if not details and offset < total:
                raise ValueError('Incomplete Tencent pagination')
            signature = hashlib.sha256(json.dumps(details, sort_keys=True).encode()).digest()
            if details and signature in seen_pages:
                raise ValueError('Repeated Tencent page')
            seen_pages.add(signature)
            for detail in details:
                _remaining(deadline)
                if date.fromisoformat(str(detail.get('BillDay'))[:10]) != bill_day:
                    raise ValueError('Tencent response outside requested BillDay')
                if str(detail.get('OwnerUin')) != source['account_id']:
                    raise ValueError('Tencent response outside account scope')
                day = datetime.fromisoformat(detail['FeeBeginTime'].replace('Z', '+00:00')).date()
                if day not in days:
                    continue
                try:
                    components = detail.get('ComponentSet')
                    if not isinstance(components, list) or not components:
                        raise CostDataUnknown('权威源计费组件缺失')
                    values = totals.setdefault(day, {'CNY': {'list_cost': amount(0), 'net_cost': amount(0)}})['CNY']
                    for component in components:
                        values['list_cost'] += amount(component.get('Cost'))
                        values['net_cost'] += amount(component.get('RealCost'))
                except CostDataUnknown as exc:
                    errors[day] = str(exc)
            offset += len(details)
            if offset == total:
                break
            context = payload.get('Context') or context
        else:
            raise ValueError('Tencent page budget exhausted before EOF')
    return totals, errors


def run_cost_source_checks(engine, settings, *, client=None, tencent_client=None, today=None, deadline=None):
    """CP1/CP3 survive source failures; a bounded account failure cannot stop its siblings."""
    if not settings.enabled:
        return []
    now = datetime.combine(today, datetime.min.time(), SHANGHAI) if today else datetime.now(UTC)
    # Five minutes inside the 3600s Job remain for disposal, reporting and Lark timeouts.
    deadline = deadline if deadline is not None else time.monotonic() + 3300
    results = run_latest_cost_checks(engine, settings, now=now, deadline=min(deadline, time.monotonic() + 900))
    groups = {}
    for result in results:
        if not result.excluded:
            groups.setdefault((result.vendor, result.account_id), []).append(result)
    # Slow Tencent pages run last, preserving all other accounts' observed results.
    for key in sorted(groups, key=lambda key: (key[0] == 'tencent', key)):
        group = groups[key]
        source, days = group[0].source, {r.latest_day for r in group}
        if not source or None in days:
            for result in group:
                result.cp2 = '无法确认：数据源配置读取失败'
            continue
        try:
            account_deadline = min(deadline, time.monotonic() + (1800 if key[0] == 'tencent' else 120))
            with time_budget(_remaining(account_deadline)):
                if key[0] == 'tencent':
                    totals, errors = _tencent_totals(source, days, settings, tencent_client, account_deadline)
                else:
                    totals, errors = _bq_totals(source, days, settings, client, account_deadline)
                for result in group:
                    _remaining(account_deadline)
                    if key[0] == 'tencent':
                        params = dict(vendor=key[0], upper_vendor=key[0].upper(), account=key[1],
                                      day=result.latest_day, start=min(days), end=max(days))
                        with engine.connect() as c:
                            outside = c.execute(text(f'''SELECT 1 FROM cost_bq_export_summary_daily
                                WHERE {SCOPE} AND usage_date=:day AND (export_partition_date IS NULL
                                  OR export_partition_date NOT BETWEEN :start AND :end) LIMIT 1'''), params).first()
                        if outside:
                            result.cp2 = '无法确认：目标使用日含窗口外账单日，来源范围不可确认'
                            continue
                    if result.latest_day in errors:
                        result.cp2 = '无法确认：' + errors[result.latest_day]
                    elif result.latest_day not in totals:
                        result.cp2 = '无法确认：权威源目标使用日无数据，不代表零消费'
                    elif not result.overview:
                        result.cp2 = '无法确认：Dashboard 总览缺失或金额不可用'
                    else:
                        result.cp2 = compare(totals[result.latest_day], result.overview,
                                             expected_label='源值', actual_label='Dashboard')
        except Exception as exc:
            reason = '权威源查询超时' if isinstance(exc, TimeoutError) else '权威源查询失败或范围未验证'
            for result in group:
                if result.cp2 is None:
                    result.cp2 = '无法确认：' + reason
                    result.error = '; '.join(filter(None, (result.error, str(exc))))
    return results
