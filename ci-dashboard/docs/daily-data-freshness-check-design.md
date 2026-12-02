# Daily Data Freshness Check & Alert Design

## 目标

每天运行一次检查 Job，验证 ci-dashboard 和 cost-insight 各核心数据表的新鲜度是否在容忍范围内。超过阈值则通过飞书发送告警。

新增的可选 BigQuery → 本地成本水位对比，按 vendor/account 区分源延迟、导入延迟和归因延迟；
其有界查询、导入可摄入窗口、AWS 特殊 scope 限制及部署配置见
[Account-scoped BigQuery cost freshness](cost-source-freshness-design.md)。启用后沿用本 CronJob
及飞书接收人，只发送异常摘要，全部正常时不发送；详细 source diff 保留在任务日志中。
结构化结果仅存在于进程内的 `Report.cost_sources`，CLI 不持久化或对外提供，部署验证应查任务日志。
不执行导入、补数或自动修复。

## 检查范围

跳过 raw 表（如 `ci_l1_pod_events`），只检查汇总层和直接消费的表。上游外部表（`prow_jobs`、`github_tickets`）作为独立检查项纳入，因为它们的数据新鲜度直接影响下游所有表。

## 检查项总览

| # | 检查对象 | 数据来源 | 新鲜度指标 | 容忍 Lag | 告警级别 |
|---|---------|---------|-----------|---------|---------|
| 1 | `ci_l1_builds` | Kafka Jenkins CDEvents + prow_jobs sync | `MAX(start_time)` vs NOW | **4 小时** | HIGH |
| 2 | `ci_l1_pod_lifecycle` | K8s Watch + GCP Cloud Logging sync | `MAX(last_event_at)` vs NOW | **4 小时** | HIGH |
| 3 | Archive Error Logs 积压 | Jenkins API → GCS | 近 4 小时内未归档的失败 build 数量 | **4 小时** 窗口内积压 ≤ 动态阈值 | MEDIUM |
| 4 | `prow_jobs` | 外部 Prow Reporter（Prow SQL 同步） | `MAX(startTime)` vs NOW | **4 小时** | HIGH |
| 5 | `github_tickets` | 外部 GitHub 数据同步（tibuild） | `MAX(updated_at)` vs NOW | **30 小时** | MEDIUM |
| 6 | `ci_l1_flaky_issues` | GitHub Issues API (daily) | `ci_job_state` 中 `ci-sync-flaky-issues` 的 `last_succeeded_at` | **30 小时** | MEDIUM |
| 7 | `ci_l1_pr_events` | github_tickets → sync-pr-events | `MAX(event_time)` vs NOW | **4 小时** | MEDIUM |
| 8 | `problem_case_runs` | cloudevents-server CloudEvents | `MAX(report_time)` vs NOW | **4 小时** | MEDIUM |
| 9 | `ci_l1_builds` 派生列 | refresh-build-derived | `ci_job_state` 中 `ci-refresh-build-derived` 的 `last_succeeded_at` | **4 小时** | MEDIUM |
| 10 | `cost_bq_export_summary_daily` | GCP/AWS Billing Export（daily） | `MAX(usage_date)` vs UTC 当日（GCP 源） | **4 个日历日** | MEDIUM |
| 11 | `cost_attribution_daily` | cost_bq_export_summary_daily + roster（daily） | `MAX(usage_date)` vs UTC 当日 | **4 个日历日** | MEDIUM |
| 12 | `cost_unmatched_resource_daily` | GCP/AWS Unmatched Detection（weekly） | `MAX(usage_date)` vs UTC 当日 | **10 个日历日** | LOW |
| 13 | `sync-gcs-cache-last-seen` | BigQuery GCS Audit Logs → BigQuery last-seen 表 | `cost_job_state` 中 `sync-gcs-cache-last-seen` 的 `last_succeeded_at` | **30 小时** | LOW |
| 14 | `roster_employees` | Lark 飞书通讯录 API（daily） | `MAX(updated_at)` vs NOW | **30 小时** | MEDIUM |
| 15 | AWS F04 账单导入 | `cost_job_state.sync_aws_f04_warehouse_daily` | 最新 `last_status` 是否为 `failed` | **发现失败即在当次检查告警** | MEDIUM |

## 详细检查逻辑

### 1. `ci_l1_builds` — 最新 Build 时间

```sql
SELECT MAX(start_time) AS latest_build_time
FROM ci_l1_builds
WHERE start_time IS NOT NULL;
```

如果 `latest_build_time < NOW() - INTERVAL 4 HOUR` → 告警。

> **注意：** 夜间/周末可能没有 CI 活动，告警需要配合工作时段判断（例如只在 08:00-22:00 UTC+8 触发 HIGH 级别，其余时段降级为 LOW 或忽略）。先实现为全天 4 小时检查，后续根据误报频率调整。

### 2. `ci_l1_pod_lifecycle` — 最新 Pod 事件时间

```sql
SELECT MAX(last_event_at) AS latest_pod_event
FROM ci_l1_pod_lifecycle
WHERE last_event_at IS NOT NULL;
```

如果 `latest_pod_event < NOW() - INTERVAL 4 HOUR` → 告警。

> 注意：与 #1 相同，需要考虑夜间低活跃期。

### 3. Archive Error Logs — 积压检查

```sql
SELECT COUNT(*) AS pending_count
FROM ci_l1_builds
WHERE state IN ('failure', 'error', 'timeout', 'aborted')
  AND log_gcs_uri IS NULL
  AND completion_time > NOW() - INTERVAL 4 HOUR;
```

如果 `pending_count > 0`（近 4 小时内产生的失败 build 都还没有被归档）→ 告警。

> **阈值说明：** `archive-error-logs` 每小时跑一次，且只处理未归档的 build。正常情况下，失败 build 产生后最多 1 小时就会被归档。如果 4 小时窗口内积压大于 0，说明归档 job 可能停滞。

### 4. `prow_jobs` — 最新 Prow Job 时间

```sql
SELECT MAX(startTime) AS latest_prow_job
FROM prow_jobs
WHERE startTime IS NOT NULL;
```

如果 `latest_prow_job < NOW() - INTERVAL 4 HOUR` → 告警。

> `prow_jobs` 由外部 Prow Reporter 写入，是 `ci_l1_builds` 的上游数据源（通过 `sync-builds` job）。如果这个表停滞，`ci_l1_builds` 的 Prow 来源数据就会缺失。夜间/周末与 #1 相同的低活跃期问题。

### 5. `github_tickets` — 最新 GitHub Ticket 更新时间

```sql
SELECT MAX(updated_at) AS latest_ticket_update
FROM github_tickets;
```

如果 `latest_ticket_update < NOW() - INTERVAL 30 HOUR` → 告警。

> `github_tickets` 由外部 GitHub 同步服务（tibuild）写入，是 `ci_l1_pr_events` 和 `ci_l1_flaky_issues` 的源表。GitHub 上每天都有大量 PR/issue 活动，30 小时无更新说明同步可能断了。

### 6. `ci_l1_flaky_issues` — Flaky Issue 同步

```sql
SELECT last_succeeded_at
FROM ci_job_state
WHERE job_name = 'ci-sync-flaky-issues';
```

如果 `last_succeeded_at < NOW() - INTERVAL 30 HOUR` → 告警。

### 7. `ci_l1_pr_events` — 最新 PR Event 时间

```sql
SELECT MAX(event_time) AS latest_pr_event
FROM ci_l1_pr_events
WHERE event_time IS NOT NULL;
```

如果 `latest_pr_event < NOW() - INTERVAL 4 HOUR` → 告警。

> 注意：如果 PR 事件写入频率本身就不高（例如夜间），可能误报。后续可根据实际数据调整阈值或增加工作时段判断。

### 8. `problem_case_runs` — 最新 Test Case Run 时间

```sql
SELECT MAX(report_time) AS latest_report_time
FROM problem_case_runs
WHERE report_time IS NOT NULL;
```

如果 `latest_report_time < NOW() - INTERVAL 4 HOUR` → 告警。

### 9. `ci_l1_builds` 派生列刷新 — 通过 job_state

```sql
SELECT last_succeeded_at
FROM ci_job_state
WHERE job_name = 'ci-refresh-build-derived';
```

如果 `last_succeeded_at < NOW() - INTERVAL 4 HOUR` → 告警。

### 10. `cost_bq_export_summary_daily` — Billing 汇总最新日期

```sql
SELECT MAX(usage_date) AS latest_usage_date
FROM cost_bq_export_summary_daily
WHERE vendor = 'GCP';
```

如果 `latest_usage_date < CURDATE() - INTERVAL 4 DAY` → 告警。

> 当前检查在 09:10 Asia/Shanghai，早于 12:10 的 GCP 导入；导入按 export partition 延迟 3 天，
> 因此前一次导入对应 D−4 是正常水位。按 UTC 日历日比较，D−4 当天不告警，D−5 才告警；
> 不能把 DATE 的午夜当成精确更新时间，因多出的小时数误报。按账号的 BigQuery 比较仍使用
> importer-eligible 水位，允许导入差 1 天、归因差 0 天，不盲目放宽所有数据源阈值。

### 11. `cost_attribution_daily` — 成本归属最新日期

```sql
SELECT MAX(usage_date) AS latest_usage_date
FROM cost_attribution_daily;
```

如果 `latest_usage_date < CURDATE() - INTERVAL 4 DAY` → 告警。

> 依赖链路：GCP/AWS billing export → `cost_bq_export_summary_daily` → `cost_attribution_daily`。只要 `cost_bq_export_summary_daily` 是新鲜的，`cost_attribution_daily` 也应该新鲜。此项作为确认检查。

### 12. `cost_unmatched_resource_daily` — 未匹配资源最新日期

```sql
SELECT MAX(usage_date) AS latest_usage_date
FROM cost_unmatched_resource_daily;
```

如果 `latest_usage_date < CURDATE() - INTERVAL 10 DAY` → 告警。

> 这是周级 job，且数据本身不频繁变动。10 天容忍 1 次周级失败 + 缓冲。

### 13. `sync-gcs-cache-last-seen` — GCS Cache 访问日志同步

```sql
SELECT last_succeeded_at
FROM cost_job_state
WHERE job_name = 'sync-gcs-cache-last-seen';
```

如果 `last_succeeded_at < NOW() - INTERVAL 30 HOUR` → 告警。

> `sync-gcs-cache-last-seen` 将 GCS audit log 数据写入 BigQuery last-seen 表（不在 TiDB 中），每日运行。无法直接查询目标表的新鲜度，只能通过共享 TiDB database 中的 `cost_job_state` 间接检查。

### 14. `roster_employees` — 员工花名册最新更新时间

```sql
SELECT MAX(updated_at) AS latest_update
FROM roster_employees;
```

如果 `latest_update < NOW() - INTERVAL 30 HOUR` → 告警。

> `roster-sync` 每天 03:00 运行，30 小时容忍下一旦失败可以再等一天。

### 15. AWS F04 — 导入失败状态

```sql
SELECT COUNT(*)
FROM cost_job_state
WHERE job_name = 'sync_aws_f04_warehouse_daily' AND last_status = 'failed';
```

结果大于 0 就发送 MEDIUM 告警，即使本地汇总和归因水位仍然新鲜，也不等待超过 7 天。
沿用每日 09:10 Asia/Shanghai 检查；23:30 的 F04 导入失败会在次日上午检查时报告，
不是失败时实时推送。此项不依赖可选 BigQuery 水位对比，不改写失败状态或触发重试。
只报告已记录的失败；没有状态行或非 `failed` 状态不由此项告警，也不代表数据完整。
保留原有的本地水位陈旧、缺失及归因差距检查。完整错误原因仍查导入任务日志。

## 告警输出格式

仅在异常时发送；不列成功项、不重复附完整成本水位。示例：

```
⚠️ 数据新鲜度：2 项异常 · 2026-10-29 09:10 CST
🔴 ci_l1_builds: 6h 30m（允许 4 hours，超出 2h 30m）
🟡 aws/示例账号: 导入落后 3 天（允许 1 天，超出 2 天）
```

无法比较的 AWS split/F04 口径只留诊断记录，不算失败或成功；可确认的本地归因差距仍告警。
不支持的厂商属于配置错误，仍发送 LOW 告警并返回非零 CLI 退出码。
空源写明“差值未知”，不能直接断言导入故障或推断账号已停用。

## 实现计划

### 新增文件

| 文件 | 用途 |
|------|------|
| `ci-dashboard/src/ci_dashboard/jobs/check_data_freshness.py` | 检查逻辑实现 |
| `ci-dashboard/scripts/render_data_freshness_check_cronjob.sh` | CronJob YAML 渲染脚本 |

### CLI 注册

在 `ci_dashboard/jobs/cli.py` 中注册子命令：

```python
subparsers.add_parser("check-data-freshness", help="Daily data freshness check and alert")
```

### CronJob 调度

```
Schedule: 10 9 * * *  # 每天北京时间 09:10（UTC+8），timeZone: Asia/Shanghai
```

09:10 执行，早于 12:10 的 GCP 导入，检查前一次导入的水位。上述 D−4/D−5 口径要求检查在
北京时间 08:00（UTC 零点）或之后运行；07:00 时仍是前一个 UTC 日期，会使按北京时间计算的 D−5 被判为 D−4。

渲染脚本仍默认 `0 7 * * *`，使用时必须显式传入 `--schedule '10 9 * * *' --time-zone Asia/Shanghai`，
不要沿用其旧调度默认值。

### 环境变量

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `LARK_ALERT_CHAT_ID` | 告警发送目标飞书群 ID | 必填 |
| `FRESHNESS_DRY_RUN` | 只打印不发送 | `false` |
| `FRESHNESS_SKIP_WORK_HOUR_CHECK` | 跳过工作时段判断 | `false` |

## 数据库连接

ci-dashboard、Cost Insight 和 roster 使用同一个 TiDB database；检查 Job 只使用
`ci-dashboard` DB Secret，所有检查必须执行，不能因缺少 Cost 专用连接而跳过。

| 域 | 检查的表 |
|----|---------|
| CI Dashboard | `ci_l1_builds`, `ci_l1_pod_lifecycle`, `ci_job_state`, `ci_l1_flaky_issues`, `ci_l1_pr_events`, `problem_case_runs`, `prow_jobs`, `github_tickets` |
| Cost Insight | `cost_bq_export_summary_daily`, `cost_attribution_daily`, `cost_unmatched_resource_daily`, `cost_job_state` |
| Roster | `roster_employees` |

## 待确认项

1. **ee-ops 中的实际 CronJob 频率**：`sync-builds`、`sync-pr-events`、`refresh-build-derived`、所有 cost-insight job 的 CronJob 定义在 ee-ops 仓库。拿到实际频率后可微调容忍阈值。
2. **飞书群 chat_id**：需要确定告警发送到哪个群。
3. **夜间降级策略**：`ci_l1_builds`、`ci_l1_pod_lifecycle` 和 `prow_jobs` 在夜间（22:00-08:00）CI 不活跃时可能产生误报。是否需要按时间段降级告警级别？
5. **`github_tickets` 同步频率**：确认 tibuild/chatops-lark 写入 `github_tickets` 的实际频率（实时/定时），以校准 30h 容忍度是否合理。
