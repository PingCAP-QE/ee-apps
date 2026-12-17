"""Latest imported account-day integrity, independent of the provider's API/BQ route."""

from __future__ import annotations

import json

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from ci_dashboard.common.config import CostFreshnessSettings
from ci_dashboard.jobs.cost_job_activity import active_jobs, processing_job
from ci_dashboard.jobs.cost_source_freshness import (
    _date, _LOCAL_USAGE_MAX_AGE_DAYS, _PUB_PROFILE, _public_registry_valid,
)

_AMOUNTS = ("list_cost", "effective_cost", "credit_amount", "net_cost")
_QUANTUM = Decimal("0.000000001")  # Same native-currency conservation tolerance as the publisher.
_SCOPE = "vendor IN (:vendor,:upper_vendor) AND account_id=:account"


@dataclass
class LatestCostResult:
    vendor: str
    account_id: str
    latest_day: date | None = None
    status: str = "query_error"
    detail: str = ""
    error: str | None = None  # Diagnostics stay in structured results/logs, never brief().

    @property
    def passed(self) -> bool | None:
        if self.status in {"excluded", "waiting_import_lag", "processing"}:
            return None
        return self.status == "ok"

    def brief(self) -> str:
        if self.status == "query_error":
            return "最新账单日检查失败，详见任务日志"
        return f"{self.latest_day or '无账单日'}：{self.detail}"


def _utc(value: datetime | str) -> datetime:
    parsed = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(value.replace("Z", "+00:00"))
    )
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _amount(value: object) -> Decimal:
    result = Decimal(str(value or 0))
    if not result.is_finite():
        raise ValueError("Non-finite cost amount")
    return result


def _latest(c: Connection, table: str, params: dict) -> date | None:
    # Both identifiers are code constants, never registry/input identifiers.
    assert table in {"cost_bq_export_summary_daily", "cost_attribution_daily"}
    return _date(
        c.execute(
            text(f"SELECT MAX(usage_date) FROM {table} WHERE {_SCOPE} AND usage_date<=:today"),
            params,
        ).scalar_one()
    )


def _ledger(c: Connection, table: str, params: dict) -> dict[str, dict]:
    assert table in {"cost_bq_export_summary_daily", "cost_attribution_daily"}
    extras = ""
    if table == "cost_attribution_daily":
        extras = """,
          SUM(CASE WHEN LOWER(vendor)='gcp' AND sku_name LIKE 'Compute Flexible Committed Use Discounts%'
                   THEN 0 ELSE list_cost END) AS native_list_cost,
          SUM(CASE WHEN COALESCE(source_rows,0)=0 THEN 1 ELSE source_rows END) AS logical_rows"""
    rows = c.execute(
        text(f"""
        SELECT currency,COUNT(*) AS row_count,MAX(updated_at) AS updated_at,
          {",".join(f"COALESCE(SUM({name}),0) AS {name}" for name in _AMOUNTS)} {extras}
        FROM {table} WHERE {_SCOPE} AND usage_date=:day GROUP BY currency
    """),
        params,
    ).mappings()
    result = {}
    for raw in rows:
        currency = str(raw["currency"] or "").strip().upper()
        if len(currency) != 3 or not currency.isalpha() or currency in result:
            raise ValueError("Missing, invalid or duplicate ledger currency")
        result[currency] = dict(raw)
    return result


def _check_public(c: Connection, source: dict, now: datetime) -> LatestCostResult:
    vendor, account = source['vendor'].lower(), source['account_id']
    result = LatestCostResult(vendor, account)
    params = dict(vendor=vendor, upper_vendor=vendor.upper(), account=account, today=now.date())
    day = result.latest_day = _latest(c, 'cost_bq_export_summary_daily', params)
    if day is None or day < date(2026, 12, 1):
        result.status, result.detail = 'no_data_unknown', 'observed_empty after cutover; not zero spend'
        return result
    params['day'] = day
    problems = []
    if (now.date() - day).days > _LOCAL_USAGE_MAX_AGE_DAYS:
        problems.append('Public billing day is stale')
    from ci_dashboard.common.cost_serving import current_enabled, verify_completion
    name = f'pub_billing:{vendor}:{account}:{day.isoformat()}'
    raw = c.execute(text('SELECT watermark_json,last_status FROM cost_job_state WHERE job_name=:name'),
                    {'name': name}).mappings().one_or_none()
    wm = json.loads(raw['watermark_json']) if raw and isinstance(raw['watermark_json'], str) else (raw['watermark_json'] if raw else {})
    if current_enabled():
        pointer = verify_completion(c, vendor, account, day, public_watermark=wm)
        version = wm.get('materialization_version')
        serving = 'cost_resource_serving_current_daily'
    else:
        if wm.get('serving_protocol', 'old') != 'old':
            raise ValueError('Current public completion cannot be accepted in old mode')
        pointer = c.execute(text(f'SELECT * FROM cost_resource_serving_publication WHERE {_SCOPE} '
            "AND usage_date=:day AND basis_key='native'"), params).mappings().one_or_none()
        version = pointer['active_materialization_version'] if pointer else None
        serving = 'cost_resource_serving_daily'
    params['version'] = version
    totals = {}
    for table in ('cost_bq_export_summary_daily', 'cost_attribution_daily', serving):
        extra = " AND basis_key='native' AND materialization_version=:version" if table == 'cost_resource_serving_daily' else ''
        checks = ''
        if table == 'cost_bq_export_summary_daily':
            checks = (",SUM(CASE WHEN source_schema_version IS NULL "
                      "OR source_schema_version<>'pub_ci_qa_usd_v1' THEN 1 ELSE 0 END) AS mixed")
        elif table == 'cost_attribution_daily':
            checks = (',COUNT(DISTINCT source_summary_row_hash) AS source_count,'
                      'SUM(source_rows) AS logical_rows,'
                      'SUM(CASE WHEN NOT EXISTS (SELECT 1 FROM cost_bq_export_summary_daily s '
                      'WHERE s.vendor=a.vendor AND s.account_id=a.account_id AND s.usage_date=a.usage_date '
                      "AND s.source_row_hash=a.source_summary_row_hash AND s.source_schema_version='pub_ci_qa_usd_v1') "
                      'THEN 1 ELSE 0 END) AS orphan')
        row = c.execute(text(f'SELECT COUNT(*) AS n,SUM(list_cost) AS usd,'
            'SUM(CASE WHEN effective_cost IS NOT NULL OR credit_amount IS NOT NULL OR net_cost IS NOT NULL '
            'THEN 1 ELSE 0 END) AS polluted, '
            "SUM(CASE WHEN currency IS NULL OR currency<>'USD' OR list_cost IS NULL THEN 1 ELSE 0 END) AS bad_currency "
            f'{checks} FROM {table} a WHERE {_SCOPE} AND usage_date=:day'+extra), params).mappings().one()
        totals[table] = row
        if not row['n'] or row['polluted'] or row['bad_currency']:
            problems.append(table + ': missing USD list or non-NULL unavailable amount')
    summary = totals['cost_bq_export_summary_daily']
    for row in totals.values():
        if abs(_amount(row['usd']) - _amount(summary['usd'])) > _QUANTUM:
            problems.append('Public USD list is not conserved')
    attribution = totals['cost_attribution_daily']
    if summary['mixed'] or attribution['orphan']:
        problems.append('Mixed public profile or broken summary lineage')
    if attribution['source_count'] != summary['n'] or attribution['logical_rows'] != summary['n']:
        problems.append('Public summary source-row coverage differs')
    if (not pointer or pointer['currency'] != 'USD'
            or int(pointer['source_row_count']) != summary['n']
            or abs(_amount(pointer['total_list_cost']) - _amount(summary['usd'])) > _QUANTUM):
        problems.append('Public publication count/currency/list metadata differs')
    if (not raw or raw['last_status'] != 'succeeded' or wm.get('profile') != _PUB_PROFILE
            or wm.get('stage') != 'complete' or not wm.get('binding_digest') or not wm.get('input_digest')
            or wm.get('materialization_version') != version):
        problems.append('Public import/run/digest/publication binding is incomplete')
    queued = c.execute(text('SELECT 1 FROM cost_job_state WHERE job_name=:name'),
        {'name': f'daily_attribution:{vendor}:{account}:{day.isoformat()}'}).first()
    if queued:
        problems.append('Public attribution remains pending')
    if account == '380838443567':
        for raw_tags, in c.execute(text(f'SELECT vendor_tags_json FROM cost_bq_export_summary_daily '
                                       f'WHERE {_SCOPE} AND usage_date=:day'), params):
            tags = json.loads(raw_tags) if isinstance(raw_tags, str) else raw_tags
            values = [tags.get(k) for k in ('usedby','user_usedby','used_by','user:usedby','user_used_by')]
            if 'prod-us-west-2-f04' not in values or any(v not in (None,'','prod-us-west-2-f04') for v in values):
                problems.append('Mixed F04 account/tag scope')
                break
    result.status = 'inconsistent' if problems else 'ok'
    result.detail = '; '.join(problems) if problems else 'Public USD list, strict NULLs, lineage and run publication agree'
    return result


def _check(c: Connection, source: dict, now: datetime) -> LatestCostResult:
    if source.get('source_schema_version') == _PUB_PROFILE:
        return _check_public(c, source, now)
    vendor, account = source["vendor"].lower(), source["account_id"]
    result = LatestCostResult(vendor, account)
    params = dict(vendor=vendor, upper_vendor=vendor.upper(), account=account, today=now.date())
    day = result.latest_day = _latest(c, "cost_bq_export_summary_daily", params)
    if day is None:
        attr = _latest(c, "cost_attribution_daily", params)
        available = _date(source["source_available_from"])
        if (
            attr is None
            and available
            and (now.date() - available).days <= _LOCAL_USAGE_MAX_AGE_DAYS
        ):
            result.status, result.detail = "waiting_import_lag", "新数据源尚待首次导入"
        else:
            result.status, result.detail = "inconsistent", "缺少已导入账单数据"
        return result
    params["day"] = day
    summary = _ledger(c, "cost_bq_export_summary_daily", params)
    attribution = _ledger(c, "cost_attribution_daily", params)
    problems = []
    if not summary:
        raise ValueError("Latest imported day disappeared during observation")
    if (now.date() - day).days > _LOCAL_USAGE_MAX_AGE_DAYS:
        problems.append(f"最新账单超过 {_LOCAL_USAGE_MAX_AGE_DAYS} 天未更新")
    if not attribution:
        problems.append("缺少同日归因数据")
    if summary.keys() != attribution.keys():
        problems.append("账单与归因币种不一致")
    for currency in summary.keys() & attribution.keys():
        source_updated = summary[currency]["updated_at"]
        attr_updated = attribution[currency]["updated_at"]
        if not source_updated or not attr_updated:
            problems.append("账单或归因更新时间缺失")
        elif _utc(attr_updated) < _utc(source_updated):
            problems.append("归因落后于账单更新")
        for name in _AMOUNTS:
            delta = _amount(summary[currency][name]) - _amount(attribution[currency][name])
            if abs(delta) > _QUANTUM:
                problems.append(f"{currency} {name} 差额 {delta}")
    from ci_dashboard.common.cost_serving import current_enabled, verify_completion
    if current_enabled():
        publication = verify_completion(c,vendor,account,day)
        currency = publication['currency']
        if len(attribution)!=1 or currency not in attribution:
            problems.append('Current completion currency differs from attribution')
        else:
            attr = attribution[currency]
            if (abs(_amount(publication['total_list_cost'])-_amount(attr['native_list_cost']))>_QUANTUM
                    or int(publication['source_row_count'])!=int(attr['logical_rows'])):
                problems.append('Current completion amount/count differs from attribution')
        result.status = 'inconsistent' if problems else 'ok'
        result.detail = '；'.join(problems) if problems else '同日账单、归因及 current 完成证明一致'
        return result
    publication = (
        c.execute(
            text(f"""
        SELECT active_materialization_version,currency,source_row_count,total_list_cost,published_at
        FROM cost_resource_serving_publication
        WHERE {_SCOPE} AND usage_date=:day AND basis_key='native'
    """),
            params,
        )
        .mappings()
        .one_or_none()
    )
    if not publication:
        problems.append("明细未发布")
    else:
        currency = str(publication["currency"] or "").upper()
        if len(attribution) != 1 or currency not in attribution:
            problems.append("发布与归因币种不一致")
        else:
            attr = attribution[currency]
            if (
                abs(_amount(publication["total_list_cost"]) - _amount(attr["native_list_cost"]))
                > _QUANTUM
            ):
                problems.append("发布金额元数据与归因不一致")
            if int(publication["source_row_count"]) != int(attr["logical_rows"]):
                problems.append("发布来源行数与归因不一致")
            if not publication["published_at"] or not attr["updated_at"]:
                problems.append("发布或归因时间缺失")
            elif _utc(publication["published_at"]) < _utc(attr["updated_at"]):
                problems.append("发布版本落后于归因更新")
        present = c.execute(
            text(f"""
            SELECT 1 FROM cost_resource_serving_daily WHERE {_SCOPE} AND usage_date=:day
              AND basis_key='native' AND materialization_version=:version LIMIT 1
        """),
            {**params, "version": publication["active_materialization_version"]},
        ).first()
        if not present:
            problems.append("已发布版本没有明细数据")
    result.status = "inconsistent" if problems else "ok"
    result.detail = "；".join(problems) if problems else "同日账单、归因及明细发布一致"
    return result


def run_latest_cost_checks(
    engine: Engine,
    settings: CostFreshnessSettings,
    *,
    now: datetime | None = None,
    jobs_reader: Callable[[], list[dict]] | None = None,
) -> list[LatestCostResult]:
    """Check one actual imported date per active account, with no historical audit."""
    if not settings.enabled:
        return []
    fixed_clock = now is not None
    now = _utc(now or datetime.now(UTC))
    try:
        with engine.connect() as c:
            sources = [
                dict(row)
                for row in c.execute(
                    text("""
                SELECT * FROM cost_sources
                WHERE is_active=1 ORDER BY vendor,account_id
            """)
                ).mappings()
            ]
    except Exception as exc:  # Registry errors are evaluated failures, never an empty success.
        return [LatestCostResult("registry", "*", detail="数据源配置读取失败", error=str(exc))]
    if not sources:
        return [LatestCostResult("registry", "*", detail="No active cost sources")]
    jobs, activity_error = None, None
    results = []
    for source in sources:
        vendor, account = source["vendor"].lower(), source["account_id"]
        if source.get('source_schema_version') == _PUB_PROFILE and not _public_registry_valid(source):
            results.append(LatestCostResult(vendor, account, status='invalid_registry',
                                           detail='Invalid public billing registry contract'))
            continue
        if f"{vendor}/{account}" in settings.excluded_sources:
            results.append(
                LatestCostResult(vendor, account, status="excluded", detail="Explicit exclusion")
            )
            continue
        try:
            with engine.connect() as c:
                result = _check(c, source, now)
            if result.passed is False and result.status not in {'invalid_registry', 'no_data_unknown'}:
                if jobs is None and activity_error is None:
                    try:
                        jobs = (jobs_reader or active_jobs)()
                    except Exception as exc:
                        activity_error = str(exc)
                observed_at = now if fixed_clock else datetime.now(UTC)
                writer = processing_job(jobs or [], vendor, account, observed_at,
                    **({'usage_date': result.latest_day} if source.get('source_schema_version') == _PUB_PROFILE else {}))
                if writer:
                    result.status = "processing"
                    result.detail += f"；暂缓：任务 {writer} 仍在其运行时限内"
                else:
                    # A writer may have finished between the first DB snapshot
                    # and the Job observation. Recheck only this same latest-day seam.
                    with engine.connect() as c:
                        result = _check(c, source, now)
                    if result.passed is False and activity_error:
                        result.detail += "；无法确认写入任务状态"
                        result.error = activity_error
            results.append(result)
        except Exception as exc:  # One account cannot hide checks for its siblings.
            results.append(LatestCostResult(vendor, account, detail="检查查询失败", error=str(exc)))
    return results
