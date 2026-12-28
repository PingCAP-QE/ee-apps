# 数据同步管理 V1：与 Utilization 同权限的只读视图

状态：V1 设计，已选择共享 ServiceAccount 方案 A，不代表线上授权已变更。复核基线：2026-12-28，ee-apps `b50a5342`、ee-ops `088493f3`，GKE prow/apps，线上 API `b50a5342`（2 副本）。下列日期为当天上午样本，非实时健康声明。时间展示用 Asia/Shanghai，接口时间戳带时区，业务日期不做 UTC 换日。

## 1. 要解决的问题

能查看 Utilization 的用户需要判断「哪个账号或数据集的定时执行出了问题，数据实际推进到哪天，是否落后计划」。首页一行是一个业务对象，不是一条 CronJob。执行、数据进度、新鲜度独立；缺证据就显示未知。沿用现有 React DashboardLayout、FastAPI、TiDB 和 GKE。只做按需读取，不建设调度或运行历史系统。

**硬边界**：不改 schema、表、索引或数据，不建历史、快照、审计表；不建 CronJob、采集器、常驻刷新线程、Redis 或新服务。只缓存最新成功的短期查询结果，不累计运行记录。不改业务任务、新鲜度检查、通知及已有接口语义。不实现手动触发、重试、补数、修改计划、执行权限、写接口或相关配置；按钮原生 disabled，无事件、网络请求或隐藏开关。V2 另行设计。

## 2. 页面与业务对象

外部路径 `/dashboard/admin/data-sync`，沿用当前前端 base。标题「数据同步管理」；右上角为最近观测时间、刷新、运行时自动刷新提示。概览展示总数、最近定时成功、定时或步骤失败、执行中、暂停、不参与和未知。无完整历史不推断连续失败；无新鲜度结果时展示未评估，不用 0 个延迟替代。没有 Pod 证据不单列排队。

模块标签和数量、按名称/厂商/完整 ID 搜索、状态筛选、异常优先。概览计全量，筛选后另显命中数。按 Cloud Cost、CI、Cloud Utilization、Roster 依次分组，可折叠，各组显示对象数和失败数，默认组内异常优先；局部加载不显示虚假全绿。账号依次展示原始 display_name、可完整换行的 purpose（空则省略）、可复制 ID 和厂商。列表展示最近定时结果与时间、最近观测成功及来源、数据更新至（只显示日期或 —）、每步骤最多 14 根可证实的运行柱、最近耗时、下次执行、详情和灰色「立即同步」。旧到新方向只在表头标注；成功绿、失败红、执行中蓝斜纹、未知灰，手动标 M。悬停、键盘聚焦或点击查看运行证据。详情抽屉复用已加载数据，给出各阶段日期、最近可见记录、失败原因码、计划/时区；技术信息折叠，日志仅提供经验证的 GCP 控制台深链（固定项目、集群、命名空间、Job、时间窗，沿用用户自身 IAM），不可用则不显示，不代理日志。无手动记录页。

| 稳定键 | 发现来源与执行映射 | 默认展示进度 |
|---|---|---|
| `cost/{vendor}/{account_id}` | 复用 `api/queries/cost.py:list_cost_sources` 的 active 清单（ID 作字符串）。按已知命令、显式厂商/账号及作用域匹配生产模板，不能只按名字猜 | 同日可核对的汇总、归因、当前发布记录分别列出；列表取归因日期，详情标明阶段 |
| `utilization/{vendor}/{account_id}` | `api/queries/utilization.py:ACCOUNTS`。腾讯单任务，Azure Publish + Drain，AWS Plan + Work | 复用 `latest_machine_usage_date` 的厂商有效指标条件，限定窗口并注明范围 |
| `ci/builds`、`ci/pr-events`、`ci/flaky-issues`、`ci/error-analysis` | Builds + Derived、PR、Flaky、Archive + Analyze；按已知生产任务名映射 | `ci_job_state` 提供部分逻辑进度；没有可靠业务水位则只显示执行时间，不冒充数据日期 |
| `roster` | 仅 `roster-sync`，不含周报 | employees/groups 的 `last_seen_at` 分列，列表取两者较早值的上海日期，任一缺失则整体未知 |

快照核对：15 Cost + 3 Utilization + 4 CI + 1 Roster = **23**，不是常量。12 条 Public（日常 5 GCP、5 AWS、Azure Dev、Alibaba），AWS Split `946646677266` 单独匹配，Tencent `100050658403` 仅在已验证单账号命令契约下绑定。F04 `380838443567` 仅指 `prod-us-west-2-f04` 范围。Azure Prod `abd27163-b965-4217-8cba-2a4c799579fe` 已确认无日常计划、被排除，显示「不参与」，不是失败。AWS 利用率按现网暂停展示。新增 active 账号自动出现，未识别、冲突、共享而无分账号证据的映射显示「执行未知」，不复制共享成功。内部维护、unmatched、通知、检查、临时修复和退役任务均不独立展示。清单不可用时保留其他模块，明确数量不完整。

## 3. 证据和计算规则

- 执行：读取 `batch/v1` CronJob 的计划、时区、suspend、UID 及 Job。核对 CronJob 和 Job 各自模板的命令、参数与业务范围，按 `ownerReferences` 的 CronJob kind/name/UID 和 controller 关联，排除同名重建、历史模板漂移和游离 Job。`cronjob.kubernetes.io/instantiate=manual` 优先；有 `batch.kubernetes.io/cronjob-scheduled-timestamp` 且无手动标记才认定定时；缺证据为未知。以计划时间排序定时，以实际时间排序其他来源，UID 去重。不能用 `lastSuccessfulTime` 认定定时成功。仅以 `Complete=True` / `Failed=True` 判终态，不把重试 Pod 当失败；未终态有 active 显示「执行中（可能等待资源）」，其他待定。耗时 = startTime 至 completionTime 或失败终态 lastTransitionTime，缺失/负值为 `—`。失败仅返回白名单原因码及说明。
- 多步骤不根据相邻时间拼批次。能验证同一业务批次才汇总；无批次键时展示各必要步骤最近定时状态，任一步失败标「步骤失败」，有活动单独标记，全部最近成功标「各步骤最近成功」而非端到端成功；混合暂停、缺失或来源不明明确提示，不合成柱图、耗时或成功率。全部暂停才算暂停；暂停/不参与不判逾期。下一计划只取启用的入口计划（独立频率显示「下一步骤」），按实时 cron 和显式时区计算；无法可靠解析显示原计划和 `—`，不假定本地时区。
- 运行柱只展示当前可见记录，手动和未知单独标注，缺口留空并提示「历史保留有限」。只有可核实最新计划时点及相邻计划连续失败至少两次才标连续失败；漏调度、清理及来源不明不能补成失败。统计只取过去 30 天定时终态，成功率=成功/(成功+失败)，P50 取成功耗时。仅当能逐一核对窗口内计划、稳定配置与批次、无缺失/重复/非终态且样本非空才显示；无历史配置证据的 V1 默认 `—`，不引入补采。缺耗时不算 P50。仅显示可证实的「最近可见」结果，若更新计划已到而无对应记录，明确最新未知。
- Cost：读取 `cost_bq_export_summary_daily`、`cost_attribution_daily`、`cost_resource_serving_current_publication` 的账号日期；按线上 serving 模式区分，不能把三个 MAX 当成完整发布。列表取归因最新有记录日期，详情分别显示各阶段日期，空发布不能推高数据日期。`cost_job_state` 的 `pub_billing:{vendor}:{account}:{date}` 是业务日最终检查点，不是单次尝试；不解析全部历史键、不用它算成功率。Utilization 的 `never/configured` 不代表本次执行结果。
- 新鲜度：仅消费另一个主题未来提供的有权限、带对象键、预期日、实际日、Lag、检查时间、状态/原因及有效期的结果；口径或有效性不明、接口尚未就绪或过期时显示「未评估」或「结果过期」。不触发检查、不查询外部计费源、不从日志推断，不以今天减数据日。现有 `/api/v1/status/freshness` 只读 CI 逻辑状态，不能替代账号级检查。

## 4. 读取、权限和性能

整个页面与 Utilization 的可见范围完全一致，不新增角色、名单或授权接口。前端直接复用 `App.jsx` 的 `canViewUtilization` 控制菜单、路由与数据请求。后端复用 `api/auth.py` 验证后的 `verified_company_email` 和 `api/routes/utilization.py` 的 `utilization_allowed`（`CI_DASHBOARD_UTILIZATION_ALLOWED_EMAILS`），同时要求 `queries.is_enabled()`，与 Utilization access 判定一致。每个数据分段及缓存命中前都要校验；缺名单、功能关闭、仅有 API Key 或本地无验证身份均不可读取。未认证沿用 401，已认证但无权 403，认证不可用 503；浏览器响应 private/no-store。此权限仅适用于 V1 查看，不授予任何执行能力。

最小接口：沿用已有 `GET /api/v1/utilization/access`，不重复请求；`GET /api/v1/admin/data-sync?section=catalog|execution|progress` 按固定枚举独立请求，无自由 SQL/集群/账号选择。未来新鲜度结果在可用时独立加载，V1 不为未就绪依赖建空服务。每段返回按稳定键组织的有限字段、观测时间、有效性、部分失败说明；执行段含最近有限记录。先显示骨架，三段并发返回、按键合并，未获授权的内容不下发。仅接受当前请求代次，退出取消请求，授权失效清空旧数据。单段失败不阻塞其他段，失败不能覆盖为正常。

- SQL：沿用现有只读查询路径，批量取配置和状态；对大表用 `(vendor, account_id, usage_date, …)` 或 `(account_id, usage_date)` 有界索引读取，先 EXPLAIN，不做全表聚合或按行串行 HTTP。费用和利用率各用一条批量 UNION，分组失败不补查，保留其他组证据。维护开关打开时跳过费用清单与费用表。SQL 来源共用 4 秒预算，单条 SELECT 上限提示为剩余预算和 1800 ms 的较小值；连接建立和池等待沿用共享引擎超时，不能保证 4 秒硬截止。SQL 与集群访问分开限时、限制并发，不在等待集群时占用 DB 连接，不阻塞事件循环。
- GKE：只用集群内 CA 和轮换的 SA token，固定 `prow/apps`，CronJob 按 `app.kubernetes.io/part-of` 三个模块筛选，Job 用已匹配的模板 `app.kubernetes.io/name in (…)` 收窄后再验证归属。12 月 28 日下午实查：仅按 part-of 会返回 2,072 个 Job；按 16 个名称值仅返回 162 个，其中 159 个有 CronJob owner，覆盖 24 个有记录的相关计划（另 2 个 AWS 利用率计划暂停无记录）。模板标签不保证传播；缺标签、改名、分页超时或截断一律标未知/不完整，不回退全量扫描。建议每页 100，单轮最多 300 个 Job。只需命名空间 `batch/cronjobs`、`batch/jobs` 的 `list`，不取 Pods、日志、Secrets、exec、watch 或任何写权限。只返回必要字段，绝不缓存/返回原始模板或凭证。标签不是 RBAC 隔离。`kubectl auth can-i` 按 `system:serviceaccount:apps:ci-dashboard` 及所属组核验：`jobs/list` 允许，`cronjobs/list` 和指定 CronJob 的 `get` 拒绝。缺权时执行段显示不可用，不计为任务失败，不得宣称执行功能验收通过。
- **方案 A（用户已选择）**：在 `ee-ops/apps/gcp/ci-dashboard/` 通过 kustomization 引用独立的 namespace Role + RoleBinding，唯一主体 `apps/ci-dashboard`，仅新增 `apiGroups: [batch]`、`resources: [cronjobs]`、`verbs: [list]`，不增加 get、watch、写权限或集群级权限。沿用现有 `jobs/list`；不修改 `cost-insight-machine-daily-state`（还绑定 `cost-insight-ec2-reader`）。该身份由 3 个 Deployment 和 11 个 CronJob 共用，均将能列出 apps 全部 CronJob 模板，而非仅页面的 26 个。上线另行授权；验收渲染后的权限差异，生效后复查 can-i 及实际读取，回滚仅撤新增绑定和角色。
- 缓存：每进程每来源按需保留一份脱敏最新快照，权限在输出前再次裁剪。建议清单 10 分钟、进度 5 分钟、执行段（含计划和最近 Job）空闲 60 秒/活动 15 秒，避免拆开重复拉取。冷读发起者、并发等待者和手动刷新最多等 4 秒，超时不启动第二次读取，无可用快照返回 503；普通过期读取先返回带时间的旧值，同进程同来源合并一次刷新，前端短暂复取；失败限频，旧值明确标过期且不计健康，超过两倍 TTL 不再展示旧值。刷新按钮并发重取并请求受限重验证（每来源每进程最短 15 秒），不触发业务任务。可见且有活动时每 15 秒重取执行段，空闲每 60 秒重取，其他段按 TTL；隐藏/离开停止轮询，无人访问不启动新查询。两副本独立，拒绝以较旧时间戳覆盖较新值。

## 5. 验证进度与停止条件

2026-12-28 下午：既有清单 15 个费用账号 × 3 个阶段和 3 个利用率账号（12 月 1–28 日），单条批量查询合并有界倒序索引读取。首轮仅 EXPLAIN，因两个利用率指标需回表而停止，核对计划后第二轮 48 个倒序范围、2 个利用率按行 ID 回表，无大表全扫。连接 2.272 s、计划 0.230 s、执行 0.248 s、合计 2.750 s。48/48 有值，44 项与上午一致；AWS Split 三阶段由 12-26 到 12-27，腾讯仅汇总由 12-24 到 12-25，归因与发布仍为 12-24。不得把汇总推进视为已发布。非端到端性能验收；未重复上次超时的 GKE 数据读取。

1. 先验证风险，再决定开发。候选探针：只读真实来源、最多 3 轮，单并发，正常工作时段 5 分钟内；每轮最多一套 15 个 Cost、3 个利用率、CI/Roster 的有界读取及分页标签过滤的 GKE 清单，单 SQL 2 秒、单来源 4 秒总预算。先查计划，遇全扫大表、超时、限流、需扩权或影响服务即停。验证身份以实际工作负载授权为准，不用个人 kubectl 成功替代。无生产写、部署、真实触发或外部计费查询。提交脱敏证据与缺口，用户确认后才开发。
2. 对照样本：12 个 Public 账号 × 12 月 1–24 日共 288 个 complete 且有非空发布的账号日，不等于 288 次执行；AWS Split 定时超时但归因有推进；腾讯费用 12 月 24–27 日定时失败、后续手动成功不能洗掉失败；Azure Prod 空发布不能当新消费；Roster 两表 12 月 28 日 03:00 同步观测。历史已清理时使用脱敏样例，不要求生产保持原状。
3. 开发后验收：两个 Tab 对名单内外用户及功能关闭时可见性一致、越权直访、API Key、空白名单、缓存隔离、部分失败、超时、跨副本旧响应、未知来源、暂停、多步骤、缺历史、刷新合并、隐藏停止、按钮零请求；对照 Helix 信息层次与现有 Dashboard 风格。性能目标（非已测）：骨架 <500 ms、热段 <300 ms、清单 <1 s、冷主要状态 <3 s、完整 <5 s；区分冷/热及失败降级，不以占位符当成功。不达标先优化读取，不自动扩大为建表或采集项目。

依据：`ci-dashboard/src/ci_dashboard/{api/{auth.py,routes/utilization.py,queries/{cost,utilization,status}.py},jobs/{cost_source_freshness,check_data_freshness,cost_job_activity}.py}`、`ci-dashboard/web/src/App.jsx`、`cost-insight/src/cost_insight/jobs/sync_public_billing_daily.py`、`roster/src/roster/jobs/sync_roster.py`、`ee-ops/apps/gcp/{ci-dashboard,cost-insight,roster}`。上线、RBAC 和环境配置变更均不在本文授权内。
