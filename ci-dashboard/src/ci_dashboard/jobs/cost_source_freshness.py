"""Read-only, bounded account-level cost watermarks (not completeness checks)."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine

from ci_dashboard.common.config import CostFreshnessSettings

_LOCAL_USAGE_MAX_AGE_DAYS = 7
_PUB_PROFILE = 'pub_ci_qa_usd_v1'
_PUB_DATASET = 'warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost'
_PUB_ACCOUNTS = {
    'gcp': {'pingcap-testing-account', 'qa-infra-dev', 'gcp-qa-system-testing-dev',
            'qa-kernel-test', 'gcp-qa-dbaas-dev'},
    'aws': {'131464424160', '296171618728', '380838443567', '676546228356',
            '986330900858'},
    'azure': {'aaa5414d-7537-4e24-99bd-a7a841221810', 'abd27163-b965-4217-8cba-2a4c799579fe'},
    'alibaba': {'5028760335873601'},
}
# Keep this exact daily scope aligned with cost-insight's sync_public_billing_daily.
_PUB_DAILY_ACCOUNTS = {
    'gcp': {'pingcap-testing-account', 'qa-infra-dev', 'gcp-qa-system-testing-dev',
            'qa-kernel-test', 'gcp-qa-dbaas-dev'},
    'aws': {'131464424160', '296171618728', '380838443567', '676546228356',
            '986330900858'},
    'azure': {'aaa5414d-7537-4e24-99bd-a7a841221810'},
    'alibaba': {'5028760335873601'},
}
_SHANGHAI = timezone(timedelta(hours=8), 'Asia/Shanghai')


@dataclass
class CostSourceResult:
    vendor: str
    account_id: str
    source_latest: date | None = None
    eligible_latest: date | None = None
    summary_latest: date | None = None
    attribution_latest: date | None = None
    status: str = "query_error"
    detail: str = ""
    scope: str = "account"
    source_available_from: date | None = None
    expected_latest: date | None = None

    @property
    def passed(self) -> bool | None:
        if self.status in {"excluded", "non_bigquery", "waiting_import_lag"} or (
            self.status == "scope_unverified" and self.scope == "accountwide_diagnostic_only"
        ):
            return None
        return self.status in {"ok", "within_import_lag"}

    @property
    def level(self) -> str:
        return "LOW" if self.status == "scope_unverified" else "MEDIUM"

    @property
    def threshold_description(self) -> str:
        if self.expected_latest is not None:
            return (f"Shanghai previous-night T-3 target {self.expected_latest}; "
                    "import gap 0 days; attribution gap 0 days")
        if self.status in {"local_data_stale", "local_data_missing"}:
            return f"local summary usage age ≤{_LOCAL_USAGE_MAX_AGE_DAYS} days"
        return "eligible source gap ≤1 day; attribution gap 0 days"

    def brief(self) -> str:
        """Actionable alert text, without repeating account IDs or SQL diagnostics."""
        summary, attr = self.summary_latest, self.attribution_latest
        if self.status == "local_data_stale":
            return (
                f"本地账单停在 {summary}，超过 {_LOCAL_USAGE_MAX_AGE_DAYS} 天未更新；"
                "上游口径未验证，需确认导入/无消费"
            )
        if self.status == "local_data_missing":
            return "观察窗口内无本地汇总数据；上游口径未验证，需确认导入/无消费"
        if self.status == "ingestion_delay" and self.eligible_latest and summary:
            target = self.expected_latest or self.eligible_latest
            allowance = 0 if self.expected_latest is not None else 1
            gap = (target - summary).days
            prefix = f"计划目标 {target}，本地汇总 {summary}；" if self.expected_latest else ""
            message = prefix + f"导入落后 {gap} 天（允许 {allowance} 天，超出 {gap - allowance} 天）"
            if attr and attr < summary:
                message += f"；归因落后 {(summary - attr).days} 天（允许 0 天）"
            return message
        if self.status in {"attribution_delay", "attribution_ahead"} and summary and attr:
            direction = "落后" if attr < summary else "超前"
            return f"归因比汇总{direction} {abs((summary - attr).days)} 天（允许 0 天）"
        if self.status == "source_not_ready":
            return (f"源数据最新 {self.source_latest}，尚未达到计划目标 {self.expected_latest}；"
                    f"本地汇总 {summary}，不能确认导入延迟")
        if self.status == "local_ahead" and self.source_latest:
            latest = max(d for d in (summary, attr) if d is not None)
            return f"本地水位超前源数据 {(latest - self.source_latest).days} 天，需核对口径"
        if self.status in {"source_stale_or_no_recent_usage", "source_stale_with_import_gap"}:
            message = f"源数据停在 {self.source_latest}，超过 7 天未更新（或无消费）"
            if self.status == "source_stale_with_import_gap" and self.source_latest and summary:
                message += f"；导入落后 {(self.source_latest - summary).days} 天"
            return message
        if self.scope == "unknown_vendor":
            return "成本数据源厂商不受支持，需检查配置"
        return {
            "source_empty": "观察窗口内无源数据，差值未知（需确认是否无消费/停用）",
            "missing_summary": f"缺少导入数据，源最新 {self.source_latest}",
            "missing_attribution": f"缺少归因数据，汇总最新 {summary}",
            "invalid_registry": "公开账单源配置无效，需检查账号、表和切换日",
            "registry_empty": "没有启用的成本数据源，需检查配置",
            "registry_error": "成本数据源配置读取失败，详见任务日志",
            "local_query_error": "本地水位检查失败，详见任务日志",
            "client_error": "BigQuery 连接失败，详见任务日志",
            "query_error": "BigQuery 水位检查失败，详见任务日志",
        }.get(self.status, self.status)

    def describe(self) -> str:
        def diff(left: date | None, right: date | None) -> str:
            return f"{(left - right).days:+d}d" if left and right else "n/a"

        return (
            f"{self.vendor}/{self.account_id}: {self.status}; "
            f"BQ raw={self.source_latest}, eligible={self.eligible_latest}; "
            f"summary={self.summary_latest}, attr={self.attribution_latest}; "
            f"raw-summary={diff(self.source_latest, self.summary_latest)}, "
            f"eligible-summary={diff(self.eligible_latest, self.summary_latest)}, "
            f"summary-attr={diff(self.summary_latest, self.attribution_latest)}; "
            f"expected={self.expected_latest}; scope={self.scope}; {self.detail}"
        )


def _date(value: object) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def _public_registry_valid(source) -> bool:
    vendor = str(source['vendor']).lower()
    try:
        cutover = _date(source.get('billing_cutover_usage_date'))
    except (TypeError, ValueError):
        return False
    return (source['account_id'] in _PUB_ACCOUNTS.get(vendor, set())
            and source.get('source_table') == f'{_PUB_DATASET}.{vendor}_resource_daily_cost'
            and cutover == date(2026, 12, 1))


# Constant SQL only: account identifiers are bound, never table identifiers.
_SUMMARY = text("""
    SELECT account_id, MAX(usage_date) AS latest
    FROM cost_bq_export_summary_daily
    WHERE vendor IN (:vendor, :upper_vendor) AND account_id IN :accounts
      AND usage_date BETWEEN :start AND :end
    GROUP BY account_id
""").bindparams(bindparam("accounts", expanding=True))
_ATTRIBUTION = text("""
    SELECT account_id, MAX(usage_date) AS latest
    FROM cost_attribution_daily
    WHERE vendor IN (:vendor, :upper_vendor) AND account_id IN :accounts
      AND usage_date BETWEEN :start AND :end
    GROUP BY account_id
""").bindparams(bindparam("accounts", expanding=True))


def _source_sql(vendor: str, project: str, *, public: bool = False) -> str:
    if public:
        if vendor not in _PUB_ACCOUNTS:
            raise ValueError('Unsupported public billing vendor')
        f04 = (" AND (account_id != '380838443567' OR tag_used_by = 'prod-us-west-2-f04')"
               if vendor == 'aws' else '')
        return f"""SELECT account_id,MAX(usage_date) AS source_latest,
            MAX(usage_date) AS eligible_latest FROM `{_PUB_DATASET}.{vendor}_resource_daily_cost`
            WHERE account_id IN UNNEST(@accounts)
              AND usage_date BETWEEN @usage_start AND @usage_end
              AND usage_date >= DATE '2026-12-01'
              AND billing_period BETWEEN @month_start AND @month_end {f04}
            GROUP BY account_id"""
    if vendor == "aws":
        return f"""
            SELECT account_id, MAX(usage_date) AS source_latest,
                   MAX(usage_date) AS eligible_latest
            FROM `{project}.mart_cloud_cost.aws_member_daily_cost`
            WHERE billing_period BETWEEN @month_start AND @month_end
              AND usage_date BETWEEN @usage_start AND @usage_end
              AND account_id IN UNNEST(@accounts) AND currency = 'USD'
            GROUP BY account_id
        """
    if vendor == "gcp":
        return f"""
            SELECT project.id AS account_id, MAX(DATE(usage_start_time)) AS source_latest,
                   MAX(IF(_PARTITIONDATE <= @eligible_export_end,
                          DATE(usage_start_time), NULL)) AS eligible_latest
            FROM `{project}.raw_gcp_billing.gcp_billing_export_resource_v1_01D088_8F9CF2_8AF1C6`
            WHERE _PARTITIONDATE BETWEEN @export_start AND @export_end
              AND DATE(usage_start_time) BETWEEN @usage_start AND @usage_end
              AND project.id IN UNNEST(@accounts)
            GROUP BY account_id
        """
    if vendor == "azure":
        return f"""
            SELECT SubscriptionId AS account_id, MAX(date) AS source_latest,
                   MAX(IF(_TABLE_SUFFIX <= @eligible_month_suffix, date, NULL)) AS eligible_latest
            FROM `{project}.raw_azure_billing.azure_billing_cost_*`
            WHERE _TABLE_SUFFIX BETWEEN @month_start_suffix AND @month_end_suffix
              AND REGEXP_CONTAINS(_TABLE_SUFFIX, r'^[0-9]{{8}}$')
              AND date BETWEEN @usage_start AND @usage_end
              AND SubscriptionId IN UNNEST(@accounts)
            GROUP BY account_id
        """
    if vendor == "alibaba":
        return f"""
            SELECT CAST(owner_account_id AS STRING) AS account_id,
                   MAX(DATE(usage_start_time)) AS source_latest,
                   MAX(IF(partition_date <= @eligible_export_end,
                          DATE(usage_start_time), NULL)) AS eligible_latest
            FROM `{project}.raw_alibaba_billing.daily_en_*`
            WHERE _TABLE_SUFFIX BETWEEN @export_start_suffix AND @export_end_suffix
              AND REGEXP_CONTAINS(_TABLE_SUFFIX, r'^[0-9]{{8}}$')
              AND partition_date BETWEEN @export_start AND @export_end
              AND DATE(usage_start_time) BETWEEN @usage_start AND @usage_end
              AND CAST(owner_account_id AS STRING) IN UNNEST(@accounts)
            GROUP BY account_id
        """
    raise ValueError(f"Unknown BigQuery vendor: {vendor}")


def _query_source(client, vendor, accounts, settings, start, today, *, public=False):
    billing_months = (start.replace(day=1), today.replace(day=1))
    if not (public and vendor == 'aws'):
        rows, _ = _query_source_window(
            client, vendor, accounts, settings, start, today, public=public, budget=None,
            billing_months=billing_months,
        )
        return {
            str(row['account_id']): (_date(row['source_latest']), _date(row['eligible_latest']))
            for row in rows
        }
    recent_start = max(start, today - timedelta(days=2))
    pending, latest, remaining = accounts, {}, settings.maximum_bytes_billed
    for window_start, window_end in ((recent_start, today), (start, recent_start - timedelta(days=1))):
        if not pending or window_start > window_end:
            break
        rows, reserved = _query_source_window(
            client, vendor, pending, settings, window_start, window_end, public=True, budget=remaining,
            billing_months=billing_months,
        )
        remaining -= reserved  # Reserve the full server cap, even for a cache hit or unknown actual cost.
        for row in rows:
            account, source, eligible = row['account_id'], row['source_latest'], row['eligible_latest']
            if (not isinstance(account, str) or account not in pending or account in latest
                    or type(source) is not date or type(eligible) is not date or source != eligible
                    or not max(window_start, date(2026, 12, 1)) <= source <= window_end):
                raise ValueError('AWS public watermark row has invalid account/date scope')
            latest[account] = (source, eligible)
        # Any older date is below a recent MAX; only missing accounts need the remaining window.
        pending = [account for account in pending if account not in latest]
    return latest


def _query_source_window(client, vendor, accounts, settings, start, today, *, public, budget, billing_months):
    from google.cloud import bigquery

    if budget is not None and budget < 10 * 1024**2:
        raise ValueError('AWS public query has insufficient remaining byte budget')
    # Billing month and usage day are independent; keep the original monthly predicate in both windows.
    month_start, month_end = billing_months
    export_start = start
    if vendor == "alibaba":
        export_start = max(
            (month_start - timedelta(days=1)).replace(day=1), today - timedelta(days=61)
        )
    # 09:10 CST precedes today's daily importer. Lag applies to export dates,
    # or readable export months for Azure, NOT to the usage-date upper bound.
    eligible_end = today - timedelta(
        days=1 + {"aws": 0, "gcp": 3, "azure": 3, "alibaba": 5}[vendor]
    )
    values = {
        "usage_start": start,
        "usage_end": today,
        "month_start": month_start,
        "month_end": month_end,
        "export_start": export_start,
        "export_end": today,
        "eligible_export_end": eligible_end,
        "month_start_suffix": month_start.strftime("%Y%m%d"),
        "month_end_suffix": month_end.strftime("%Y%m%d"),
        "eligible_month_suffix": eligible_end.replace(day=1).strftime("%Y%m%d"),
        "export_start_suffix": export_start.strftime("%Y%m%d"),
        "export_end_suffix": today.strftime("%Y%m%d"),
    }
    if public and (settings.location != 'us-west1' or not set(accounts) <= _PUB_ACCOUNTS.get(vendor, set())):
        raise ValueError('Public freshness location/account scope is invalid')
    sql = _source_sql(vendor, settings.project, public=public)
    used = set(re.findall(r"@([A-Za-z0-9_]+)", sql))
    parameters = [bigquery.ArrayQueryParameter("accounts", "STRING", accounts)]
    parameters.extend(
        bigquery.ScalarQueryParameter(name, "DATE" if isinstance(value, date) else "STRING", value)
        for name, value in values.items()
        if name in used
    )
    cap = settings.maximum_bytes_billed if budget is None else budget
    kwargs = {
        "location": settings.location,
        "timeout": settings.timeout_seconds,
        "retry": None,
        "job_retry": None,
    }
    dry = client.query(
        sql,
        job_config=bigquery.QueryJobConfig(
            dry_run=True,
            use_query_cache=True,
            maximum_bytes_billed=cap,
            query_parameters=parameters,
        ),
        **kwargs,
    )
    estimate = dry.total_bytes_processed
    if budget is not None:
        if type(estimate) is not int or estimate < 0:
            raise ValueError('AWS public dry-run byte estimate is unknown or invalid')
        mib = 1024**2
        cap = max(10 * mib, ((estimate + mib - 1) // mib) * mib)
        if cap > budget:
            raise ValueError('AWS public dry-run reservation exceeds remaining byte budget')
    if estimate is None or estimate > cap:
        raise ValueError(f"dry-run estimate {estimate} exceeds/unknown cap {cap}")
    job = client.query(
        sql,
        job_config=bigquery.QueryJobConfig(
            use_query_cache=True,
            maximum_bytes_billed=cap,
            query_parameters=parameters,
        ),
        **kwargs,
    )
    return job.result(timeout=settings.timeout_seconds, retry=None, job_retry=None), cap


def _classify(result: CostSourceResult, today: date) -> None:
    source, eligible = result.source_latest, result.eligible_latest
    summary, attr = result.summary_latest, result.attribution_latest
    if result.scope != "account":
        # The upstream scope is unverified, but a local lineage gap is still real.
        if summary is not None and attr is None:
            result.status = "missing_attribution"
        elif summary is not None and attr is not None and attr != summary:
            result.status = "attribution_delay" if attr < summary else "attribution_ahead"
        elif summary is None:
            # Unknown upstream scope must not make an empty local window silent.
            # Only explicitly dated new sources get a bounded initial grace period.
            if (attr is None and result.source_available_from is not None
                    and (today - result.source_available_from).days <= _LOCAL_USAGE_MAX_AGE_DAYS):
                result.status = "waiting_import_lag"
            else:
                result.status = "local_data_missing"
        elif (today - summary).days > _LOCAL_USAGE_MAX_AGE_DAYS:
            result.status = "local_data_stale"
        else:
            result.status = "scope_unverified"
    elif source is None:
        result.status = "source_empty"
    elif any(local and local > source for local in (summary, attr)):
        result.status = "local_ahead"
    elif eligible is None and summary is None and attr is None:
        result.status = "waiting_import_lag"
    elif summary is None:
        result.status = "missing_summary"
    elif attr is None:
        result.status = "missing_attribution"
    elif attr > summary:
        result.status = "attribution_ahead"
    elif (
        result.expected_latest is not None and source >= result.expected_latest
        and summary < result.expected_latest
    ) or (
        result.expected_latest is None and eligible is not None and (eligible - summary).days > 1
    ):
        result.status = "ingestion_delay"
    elif attr < summary:
        result.status = "attribution_delay"
    elif (today - source).days > 7:
        result.status = (
            "source_stale_with_import_gap"
            if summary < source
            else "source_stale_or_no_recent_usage"
        )
    elif result.expected_latest is not None and source < result.expected_latest:
        result.status = "source_not_ready"
    elif eligible is None:
        result.status = "waiting_import_lag"
    elif source > eligible and summary < source:
        result.status = "within_import_lag"
    else:
        result.status = "ok"


def run_cost_source_checks(
    engine: Engine,
    settings: CostFreshnessSettings,
    *,
    client=None,
    today: date | None = None,
) -> list[CostSourceResult]:
    """Compare every active registry identity; failures never escape into legacy checks."""
    if not settings.enabled:
        return []
    if today is None:
        now = datetime.now(UTC)
        today, public_today = now.date(), now.astimezone(_SHANGHAI).date()
    else:
        public_today = today
    start = today - timedelta(days=settings.lookback_days - 1)
    results = []
    groups = defaultdict(list)
    try:
        with engine.connect() as conn:
            sources = (
                conn.execute(
                    text("""
                SELECT * FROM cost_sources WHERE is_active = 1 ORDER BY vendor, account_id
            """)
                )
                .mappings()
                .all()
            )
            for row in sources:
                vendor, account = str(row["vendor"]).lower(), str(row["account_id"])
                result = CostSourceResult(
                    vendor, account, source_available_from=_date(row["source_available_from"])
                )
                results.append(result)
                profile = row["source_schema_version"]
                result.detail = (
                    f"profile={profile or 'default'}; available_from={row['source_available_from']}; "
                    f"usage window={start}..{today}; "
                    "MAX watermarks only, not continuity/completeness"
                )
                if profile == _PUB_PROFILE and not _public_registry_valid(row):
                    result.status, result.detail = 'invalid_registry', 'Invalid public billing registry contract'
                    continue
                if f"{vendor}/{account}" in settings.excluded_sources:
                    result.status, result.detail = (
                        "excluded",
                        "Explicitly excluded by configuration",
                    )
                elif vendor == "tencent":
                    result.status, result.detail = (
                        "non_bigquery",
                        "Tencent uses an API, not BigQuery",
                    )
                elif vendor not in {"aws", "gcp", "azure", "alibaba"}:
                    result.status, result.scope = "scope_unverified", "unknown_vendor"
                else:
                    public = profile == _PUB_PROFILE
                    if public and account in _PUB_DAILY_ACCOUNTS.get(vendor, set()):
                        # The morning check observes the previous night's Shanghai T-3 run.
                        target = public_today - timedelta(days=4)
                        if target >= date(2026, 12, 1):
                            result.expected_latest = target
                    if not public and profile and not (vendor == "aws" and profile == "aws_cur_legacy_v1"):
                        result.scope = "accountwide_diagnostic_only"
                        result.detail += "; account-wide dates do not verify this profile's scope"
                    groups[(vendor, public)].append(result)
            for (vendor, public), group in groups.items():
                params = {
                    "vendor": vendor,
                    "upper_vendor": vendor.upper(),
                    "accounts": [r.account_id for r in group],
                    "start": start,
                    "end": today,
                }
                try:
                    for statement, field in (
                        (_SUMMARY, "summary_latest"),
                        (_ATTRIBUTION, "attribution_latest"),
                    ):
                        for row in conn.execute(statement, params).mappings():
                            for result in group:
                                if result.account_id == str(row["account_id"]):
                                    setattr(result, field, _date(row["latest"]))
                except Exception as exc:  # noqa: BLE001 - isolate each vendor's local SQL
                    for result in group:
                        result.status, result.detail = (
                            "local_query_error",
                            f"Local SQL failed: {exc}",
                        )
    except Exception as exc:  # noqa: BLE001 - legacy checks must survive registry failures
        return [
            CostSourceResult(
                "registry",
                "*",
                status="registry_error",
                detail=f"Active source registry failed: {exc}",
            )
        ]
    # No DB connection is held while ADC or BigQuery can block.
    pending = {
        vendor: group
        for vendor, group in groups.items()
        if all(r.status != "local_query_error" for r in group)
    }
    if not pending:
        return results or [
            CostSourceResult(
                "registry", "*", status="registry_empty", detail="No active cost sources"
            )
        ]
    try:
        if not settings.project or not re.fullmatch(
            r"[a-z][a-z0-9-]{4,61}[a-z0-9]", settings.project
        ):
            raise ValueError("An explicit valid GCP project ID is required")
        if not settings.location or not settings.location.strip():
            raise ValueError("An explicit BigQuery location is required")
        if (
            min(settings.lookback_days, settings.timeout_seconds, settings.maximum_bytes_billed)
            <= 0
        ):
            raise ValueError("Lookback, timeout and byte cap must be positive")
        if client is None:
            from google.cloud import bigquery

            client = bigquery.Client(project=settings.project, location=settings.location)
    except Exception as exc:  # noqa: BLE001 - ADC/config errors become report entries
        for group in pending.values():
            for result in group:
                result.status, result.detail = "client_error", f"BigQuery setup failed: {exc}"
        return results
    for (vendor, public), group in pending.items():
        try:
            latest = _query_source(
                client, vendor, [r.account_id for r in group], settings, start, today,
                **({'public': True} if public else {}),
            )
            for result in group:
                result.source_latest, result.eligible_latest = latest.get(
                    result.account_id, (None, None)
                )
                _classify(result, today)
                if public and result.status == 'source_empty':
                    result.status = 'no_data_unknown'
                    result.detail += '; observed_empty, not proof of zero spend or retirement'
        except Exception as exc:  # noqa: BLE001 - one vendor must not hide other results
            for result in group:
                result.status, result.detail = "query_error", f"BigQuery {vendor} failed: {exc}"
    return results
