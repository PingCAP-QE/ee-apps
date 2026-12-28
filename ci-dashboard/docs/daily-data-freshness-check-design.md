# Daily Data Freshness Check & Alert Design

每天 **09:10 Asia/Shanghai** 运行现有 `check-data-freshness` CronJob，使用共享
TiDB database；检查是只读的。只发送异常飞书私聊，全部已评估项正常时不发送。
`FRESHNESS_DRY_RUN=true` 只打印，不发送。失败或未知的已评估项使 CLI 返回非零。

## 保留的非 Cost 与周级检查

| 检查 | 指标 / 阈值 | 级别 |
|---|---|---|
| `ci_l1_builds` | 最新非空 `start_time`，4 小时 | HIGH |
| `ci_l1_pod_lifecycle` | 最新非空 `last_event_at`，4 小时 | HIGH |
| `archive_error_logs` | 近 4 小时失败 build 未归档数 ≤100 | MEDIUM |
| `prow_jobs` | 最新非空 `startTime`，4 小时 | HIGH |
| `github_tickets` | 最新 `updated_at`，30 小时 | MEDIUM |
| `ci_l1_flaky_issues` | `ci-sync-flaky-issues` 成功时间，30 小时 | MEDIUM |
| `ci_l1_pr_events` | 最新非空 `event_time`，30 小时 | MEDIUM |
| `problem_case_runs` | 最新非空 `report_time`，4 小时 | MEDIUM |
| `ci_l1_builds_derived` | `ci-refresh-build-derived` 成功时间，4 小时 | MEDIUM |
| `roster_employees` | 最新 `updated_at`，30 小时 | MEDIUM |
| `cost_unmatched_resource_daily` | 最新使用日，10 个 UTC 日历日 | LOW |

这些阈值不因本次 Cost 改造改变。时间戳按实际经过时间，周级 DATE 按 UTC 日历日判断；
NULL、空查询或 SQL 错误不是成功。每项独立执行并有界，不能因一个检查失败而跳过余项。

## Cost：按账号逐日 CP1 / CP2 / CP3

完整口径、数据源、边界和预算见
[Daily account/day cost checkpoints](cost-source-freshness-design.md)。

- Public/Tencent 检查上海日期 T−4、T−5、T−6；普通 AWS 检查 T−2、T−3、T−4。
- CP1：实际 Dashboard 总览存在目标日数据。
- CP2：权威源与总览，按同账号/使用日/币种核对可比金额。
- CP3：总览与实际 current 资源明细；Tencent ESSD 先聚合 fingerprint 成员再关联磁盘。
- 同币种 `Decimal` 绝对差 ≤0.01 为通过，未知、NULL、缺行和超时都不是零或金额差异。
- 腾讯按批准的三个 BillDay 抓全分页，以 `FeeBeginTime` 分组；本地目标使用日含窗口外
  BillDay 时明确报来源范围不可确认。不能宣称这个有界窗口证明全部账单日完整性。
- 保留 Azure Prod 显式排除和 unmatched 周级检查。

已移除：F04 旧任务状态、GCP 全局 summary、全局归因、旧模式/版本/发布/digest、
日常内部账本金额检查及运行任务自动定位。不得因为旧状态健康而代替实际展示数据核对。

## 告警

沿用 `LARK_APP_ID`、`LARK_APP_SECRET`、`FRESHNESS_NOTIFY_OPEN_ID` 发送私聊。
非 Cost 异常保留原摘要；Cost 异常按账号合并三天的失败检查点，只列错误，不列成功项。
金额差异必须有两侧值、币种、差额和方向；原始 SQL/SDK 错误仅留日志。

```text
⚠️ 数据新鲜度：2 项异常 · 2026-12-28 09:10 CST
🔴 ci_l1_builds: 6h 30m（允许 4 hours，超出 2h 30m）
🟡 aws/example: 2026-12-26：CP2 net_cost 源值=49.98，Dashboard=50，差额(源值-Dashboard)=-0.02 USD
```

## 调度与权限

现有单 CronJob：`10 9 * * *`、`timeZone: Asia/Shanghai`、`concurrencyPolicy: Forbid`、
`backoffLimit: 0`、`activeDeadlineSeconds: 3600`。内部总读取预算 3300 秒，预留告警时间；
BQ、腾讯和 SQL 都有更小的操作/账号预算，失败不得让其他来源不被报告。

只声明所需的现有 KSA 和 Secret 引用，不改 IAM、不新建其他任务、不写生产数据。
BQ 公共仓库 `us-west1` 与普通 AWS `pingcap-testing-account` 项目 `US` 的权限必须分别确认。
渲染脚本使用相同调度默认值；生产启用和镜像版本更新仍需独立授权。
