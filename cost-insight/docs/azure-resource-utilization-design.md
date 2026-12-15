# Azure 资源利用率设计底单：复用账单发现与机器日采集

> **历史设计记录，不是当前执行配方。** 当前采集改为完整 Kafka 消息驱动，
> Azure 不再使用任务状态表、执行轮次或 GKE 日期协调器。当前 UTC 修复将候选与指标
> 统一到 UTC 同日，并改用已批准 public view；本文原北京日 / raw source 说明仅为历史证据。
> 指标公式不变；来源、日界线、命令、重试、重算及切换边界以
> [当前采集说明](azure-utilization-backfill.md) 为准。

状态（以下为 2026-12-09 原始设计/验收记录）：**三口径、已呈交证据下的保守最小实现及 review→验证→PR 均已获明确授权；实现与隔离验证见 §12，生产未启用**。2026-12-09 用户明确选择 D1 的方案 A：账单时长近似、不读取分钟数据；D2 沿用 AWS 套路、使用北京时间，不能可靠归属的时长保持未知；D3 采用 Azure available 补集，保留合法极值、缺测或已确认不支持时显示 N/A。在阅读 §10/§11 的探测结果及限制后，用户再次明确要求继续到实现、review 验证及 PR，不再等待重复确认。来源日期归属和生产 Azure 身份仍未验证；默认配置故障关闭、未知时长 N/A，不把实现批准当作来源契约已通过。没有生产 DDL、写库、部署、启用或合并授权。

2026-12-10 后续实装扩展见 [Azure Dev historical backfill](azure-utilization-backfill.md)：`westus3` / `japaneast` 的 24 个精确组件、操作方选定 UTC 来源日期解释、未知时长 N/A、Azure-only 窄连接恢复及 GKE 持久进度。来源时区选择不是上游独立证明；已完成的迁移033/身份交付不代表生产导入已启用。下文四组件、单区域和未验证身份等描述保留为原始阶段证据，不是当前实现边界。

## 1. 目标与最小解

用户要回答：**账单里每天有哪些机器，这些机器当天 CPU / Memory 的均值、峰值及观测时长是多少？**

沿用现有原则：**账单定候选，云监控定读数，一台机器 × 一个北京时间自然日一行。** Azure 不能提供的证据保留为未知，不为了接口整齐伪造时长或完整率。

建议只增加 Azure 读取与身份路由，复用 BigQuery 账单读取、`utilization_task`、现有 dispatcher / worker / Kafka、租约与机器日表、现有利用率鉴权和展示入口。**不建 Azure 专用事实表、分钟表、消息队列、采样器或 Agent；不做跨云框架重构。**

本期提案范围：已验证的 `azure-testing-infra-dev` 订阅 `aaa5414d-7537-4e24-99bd-a7a841221810`，AzureCloud，机器 CPU / Memory。VMSS 也是机器来源，不能静默漏掉；已验证一个 Uniform 实例的身份和日指标路由，见 §10，不能推广到未知模式。另一个 Prod 订阅和用户此前所称“COS 账号”均未验证、未纳入本底单。Pod、磁盘、网络、个人/Job 分摊、成本导入、原有 AWS/腾讯统计与低利用率阈值均不改。

## 2. 已有能力与证据

### 2.1 代码是复用依据，历史草案不是已实现能力

| 已有位置 | 实际能力 / 不能照搬的部分 |
| --- | --- |
| [`common/bigquery.py`](../src/cost_insight/common/bigquery.py)、[`sources/warehouse_billing_export.py`](../src/cost_insight/sources/warehouse_billing_export.py) | 既有账单身份、实体月表、查询预算与源快照检查；现有 Azure 成本汇总丢弃 quantity / additionalInfo，不能反向充当机器发现源 |
| [`utilization/aws.py`](../src/cost_insight/utilization/aws.py)、[`store.py`](../src/cost_insight/utilization/store.py) 的 `plan_ec2_day` | 账单发现历史机器、日任务、事实与任务同事务、重规划只增不减；EC2 的固定账号、CUR 时间区间和 CPU-only 契约不能原封不动套 Azure |
| [`runner.py`](../src/cost_insight/utilization/runner.py)、[`transport.py`](../src/cost_insight/utilization/transport.py) | 日任务执行、批查、租约、Kafka 只传 task_id、指定日期直接 worker；不新建协调器 |
| [`schema.py`](../src/cost_insight/utilization/schema.py)、[SQL 031](../sql/031_create_utilization.sql) | 共用机器日表和任务表。当前 account_id 为 32 字符，放不下 36 字符 Azure Subscription ID |
| [Dashboard 查询](../../ci-dashboard/src/ci_dashboard/api/queries/utilization.py) | 已有 daily / machine-report / status；目前仅识别 AWS/腾讯及其统计公式，不能只加下拉选项就完成 Azure 接入 |

AWS 当前将原生日均直接存入 `percent_sum`，时长是 CUR 计费分钟近似；腾讯当前以原生日均 × 账单覆盖分钟编码，时长也主要来自账单。本文**不改写这两云的历史语义**，也不采用腾讯 V4 草案中尚未落实的全局新字段 / 统一接口设计。

当前内存路径也不同：腾讯 CVM 直接使用 `MemUsage` 的原生日均/峰值，原生节点直接使用 `K8sNodeMemUsage` / `K8sNodeMemUsageMax`，采集端不做 available 补集换算；AWS 现有 EC2 接入仅采 CPU，内存为 N/A。Azure 之所以显式 `100−available`，是源指标选择不同，不是新增一套分钟聚合算法，也不证明三云对缓存/可回收内存的底层定义完全相同。

### 2.2 2026-12-09 只读探测

源表为 `warehouse-f80fbbe8e8.raw_azure_billing.azure_billing_cost_20261201`，BigQuery location=`us-west1`，按 DATE 类型的 `date` 分区。实际字段有 ResourceId、quantity、unitOfMeasure、additionalInfo；servicePeriodStartDate / EndDate 为月级价格期间，不是机器启停时间。

| 源账单日期 | ResourceId 数 | 独立 VM / VMSS 父资源 | VMSS 实例候选 | 机器候选数 |
| --- | ---: | ---: | ---: | ---: |
| 2026-12-07 | 976 | 973 / 3 | 7 | 980 |
| 2026-12-08 | 439 | 437 / 2 | 6 | 443 |

这不是两个北京时间日的准确机器数。探针读取 Usage、正 quantity、Virtual Machines 计算记录，所有 2,449 条样本的单位均为 `1 Hour`；仅按 ResourceId 去重会合并 VMSS 多个实例。两个长驻 VM 的 12/7 quantity=24 小时、12/8 当前仅 11 小时，不能据此证明 12/8 账单已齐全。

历史探测监控窗口为北京 2026-12-08，即 UTC `[2026-12-07T16:00:00Z, 2026-12-08T16:00:00Z)`。下表分钟数仅保留为历史验证证据，**方案 A 不在生产读取或计算分钟桶覆盖**：

| 账单 VM | CPU 日均 / 峰值 % | Memory 补集日均 / 峰值 % | CPU / Memory 有效分钟桶 |
| --- | ---: | ---: | ---: |
| `aks-w3vms1-42208203-vms1` | 4.808983 / 9.76 | 47.846875 / 48 | 1440 / 1440 |
| `aks-w3vms1-42208203-vms307` | 3.593257 / 6.86 | 18.678819 / 19 | 1363 / 1360 |
| `aks-e192s-v7-perf-6ch9q` | 18.150218 / 36.26 | 5.939320 / 100 | 206 / 206 |

三台、两指标的原生日均、最小、最大、Count 均与既有分钟聚合对照一致。第三台 ARM 单资源查询返回 ResourceNotFound，**区域 Metrics Batch 仍返回历史数据**；这不单独证明资源已删除，也不保证所有删除/重建场景可查。Memory 峰值 100% 来自首个有效分钟 available=0，是否启动期遥测异常未知，不据此断言 OOM 或自动删点。

首两台 Count 都为 2880，第三台为 412；Count 不是分钟数，不能除以某个猜测采样频率当时长。

本地证据（非仓库交付依赖）：`~/workspace/worktrees/ee-apps/_artifacts/azure-utilization-probe-20261209/` 下的 `REPORT.md`、`billing-inventory.json`、`vmss-identity-candidates.json`、`batch-results.json`、`batch-minutes-summary.json`。查询 Job 为 `a4be8b76-2599-40b7-a734-cfb14f169d1c`、`a0e5c086-6fdd-4d57-a431-841372402010`；各自先 dry-run、禁缓存、2 GiB 硬上限，实际共处理 15,943,391 bytes、计费 20 MiB；无业务表写入。探针脚本不是可直接发布的采集器。

## 3. 已确认的口径与验证边界

| 决策 | 状态 | 口径与约束 |
| --- | --- | --- |
| D1 时长近似 | **已确认 A** | 用户原话：“直接选 A，用近似的就可以了，不需要分钟级的采样了”。复用账单机器发现时取得的计费用量作为时长近似，不增加分钟查询、有效桶计数或日/分钟对账；不是 uptime 或真实监控覆盖 |
| D2 日界线与机器分母 | **已确认：北京时间 / AWS 保守套路** | 用户原话：“复用 AWS 的套路，用北京时间”。API 与日事实保持北京自然日；账单相邻来源日形成**候选集**，明确候选与有观测机器，不称精确存活全量。只有已核验的区间证据满足 AWS 跨日拆分条件时才按交集计算，不能可靠归属时长就 N/A；不改 UTC、不按 8/16 比例猜测部分用量，也不为此增加分钟查询或新数据源 |
| D3 内存定义 | **已确认：最简 available 补集口径** | 用户确认“这个最简口径我同意”。均值为 `100 − Available Memory Percentage.Average`，峰值为 `100 − Minimum`；标明 Azure available 补集，不保证等于 Linux free/top 的 used、进程 RSS 或 Pod 利用率。保留正常受支持指标的合法 0/100，不平滑/猜测删点；缺测及已确认不支持（如 confidential VM 平台限制）显示 N/A，不将其零值直接换算成 100% |

D1/D2/D3 的选择不等于 Azure 来源契约已验证；后续明确的实施授权仅覆盖上述证据下默认关闭、未知不猜测的最小范围。已核验为单实例基础计算且单位为 `1 Hour` 的记录，在**能可靠归属的北京日范围**内先合计 quantity，再用 `floor(小时合计 × 60)` 得到近似分钟；跨日拆分沿用 AWS 的证据条件，不凭源日累计小时猜测具体发生时段。不得混加软件小时、父 VMSS 多台实例或重复费用组件。未知单位、身份/重复冲突、无法归属或单机日结果超过 1440 分钟时保持未知并报告，不强制截顶或补 1440。来源 date 时区/可归属证据未验证前，不启用相应时长写入，也不把原始源日 quantity 宣称为已对齐的北京日时长。

三个口径及上述最小实施范围均已确认；新增来源、语义或范围仍须对应审批，生产操作另行授权。不重复要求批准既有口径和范围，也不把小样本 PASS 升格为上线准入。

低利用率 / Focus 规则没有 Azure 实测依据，本期仅展示读数和缺口，不把腾讯规则默认套到 Azure，不改变 AWS/腾讯按钮和阈值。

## 4. 采集链路：只扩展必要 seam

### 4.1 账单 planner

1. 用现有 BigQuery reader 和既有账单只读身份读取原始实体月表，按订阅、日分区、已验证的基础 VM compute meter / Usage / 正 quantity 限定；不从成本汇总表或当前 VM 清单发现历史机器。零金额的正常 Usage 不能被 cost>0 条件丢弃；不混入 Purchase、Refund、软件/磁盘小时或 Actual/Amortized 两份数据。
2. 保持北京时间半开窗口，依据已确认的账单来源时区选择相交日分区，跨月时显式 UNION 所需实体表。**原生 MCA date 文档没有在本次证据中直接承诺时区**；当前相邻日扫描只是经探测的候选方法，来源时区/转换须在后续只读验证中确认，不能硬编码成已验收事实。
3. 独立 VM 使用完整规范 ARM ID；VMSS 根据账单 ResourceId + additionalInfo.VMName 解析实例候选。探针见 `<set>_0/1/2`，不是对所有 VMSS 模式的保证。解析不唯一、同身份冲突、缺地域、超长 ID 或未知 meter 时停止该次规划并报告，不能降成父组或静默跳过。
4. 完整读取并验证源表快照后，复用现有账号 guard、稳定任务 ID 和事务，一次登记该日候选事实及任务。候选种子的日均为 0、峰值 NULL，表示尚未测得；来源时区与计量归属经验证后，已知账单近似分钟可同时填入两项分钟列，未知则用现有 0 编码并由 API 显示 N/A。重规划允许新候选，拒绝静默删除/替换旧身份；不改变已完成 CPU/Memory 原生日值，但可复用 AWS 的账单刷新方式更新已知近似分钟，不用未知覆盖已知值。分钟刷新与 worker 提交共用账号 guard，worker 不得用旧任务 payload 恢复旧分钟。不对 mutable 账单做随意 DISTINCT 去重。

**同订阅、同使用日的 planner 还须从读源前到提交做所有权保护，不能只串行化最后写入。** 在既有 `cost_job_state` 的 Azure 账号状态中，以使用日记录 planner token 与固定 lease 截止；先在账号 guard 内领取，再读取源快照/用量。提交时在同一 guard 事务中检查 token 仍属本轮且 lease 未过期，随后写事实、任务及账单进度；释放也必须匹配本轮 token。前一轮未过期不启动同日另一轮；崩溃后可在固定 lease 到期后接手，旧轮即使迟到返回也不能提交或清除新轮所有权。只复用现有状态表和 fencing 方式，不新建锁表/调度框架。来源 date 不是修订序号，也不能用 `max(分钟)` 代替版本保护：较新、已核验的账单修订仍可合法降低近似分钟。

候选身份：`account_id=完整 Subscription ID`，`region=Azure 正式 region 名`，`cluster_id=''`，`machine_id=完整小写 ARM 实例 ID`；resource_class 分别为 `azure_vm` / `azure_vmss`。cluster_id 不借用 AKS 集群，也不从节点继承 Pod 标签。通过显式 region 映射将账单 `US West 3` 对应到 `westus3`，不能简单删空格推断所有地域。

### 4.2 Azure reader

主入口选官方区域 **Metrics Batch**，而非依赖当前资源仍存在的 ARM 查询：

```text
POST https://{region}.metrics.monitor.azure.com/subscriptions/{subscription}/metrics:getBatch
api-version=2023-10-01
starttime=<北京日开始对应 UTC>  endtime=<次日开始对应 UTC>
metricnamespace=Microsoft.Compute/virtualMachines
metricnames=Percentage CPU,Available Memory Percentage
body={"resourceids":["<小写 ARM ID>", ...]}
```

这是只读查询 POST，不是修改资源。独立 VM namespace 为 `Microsoft.Compute/virtualMachines`；§10 已验证本订阅 westus3 一个 Uniform VMSS 子实例使用 `microsoft.compute/virtualmachinescalesets/virtualmachines`，完整子实例 ARM ID 可直接经 Batch 读取，不需要退回父组均值。按资源类型分批使用映射；不将单样本结论推广到未知模式、名字或 namespace。

每批仅合并同订阅、region、资源类型、契约和使用日的已领取任务，官方最多 50 个唯一 ID；**50 是请求上限，不是已验证的生产批量**。同批只发一次 `interval=FULL` 日聚合查询，请求 Average / Minimum / Maximum，CPU、Memory 两指标一起读取：

- CPU 均值直接取 `Percentage CPU.Average`，峰值直接取 `Maximum`。
- Memory 均值取 `100 − Available Memory Percentage.Average`，峰值取 `100 − Minimum`。

不请求 PT1M，不取分钟序列、不自己加和或平均使用率、不用 Count 换算时长。先前方案 B 的“FULL / PT1M 两次结果一致性校验”随分钟路径一起移除，不作为方案 A 的生产前置条件；历史已完成的分钟对照保留为证据，不再重跑。账单近似时长与 API 日值本来就是不同来源的事实，不把两者包装成同一批监控样本。

响应须覆盖请求 ID，逐资源/指标验证状态、namespace、单位、窗口、序列数和值域，HTTP 200 不等于整批成功。完整空序列与缺失资源返回、权限错误、限流或截断分别处理。Azure 目前只实测 3 ID 批次；扩批必须另测响应体、内存、耗时与费用，不能从最多 50 推断已可全量上线。

### 4.3 任务、事务与失败

复用既有 dispatcher / worker 和 Kafka，仅增加 Azure 账号/类别路由与 reader；不为 Azure 复制整套任务系统，不将探针里的 `az rest` 子进程搬进生产。

- 一次日值读取结束、身份和契约校验成功后，按同一机器租约提交 CPU/Memory 日值；完整指标结果与任务 done 同事务，保留账号 guard 下最新的账单近似分钟。重复投递不加总，旧租约不能覆盖新结果，提交成功后才 ack。
- 任何请求错误、截断、错身份、非法单位/窗口/日值等，不把任务标成 done，不用缺失覆盖已有非空结果。复用 retry / 租约过期恢复 / 截止机制；上线前验证 Azure 截止不晚于已确认的日指标回放期限，不能照搬 EC2 的 365 天截止。
- 某项确实无有效日点：该项保持 N/A；另一项的完整日均/峰值对可先保存，但事实更新与任务转 retry 必须在同一租约保护事务中，不能因 CPU 有值就把整机任务标 done。受支持的指标日均/峰值对均齐全即可完成任务；已确认不支持的内存保持 N/A，不为这一永久缺口无意义重试。账单分钟未知不抹掉日值，也不触发监控重试；done 不证明两指标都有观测、时长已知或账单已齐全。监控缺测仍有界 retry，到截止后 expired，保留已有有效项和缺口。合法空序列无法区分候选不在当天与指标缺测，必须按 D2 呈现。
- API/任务面报告候选、已完成、缺测及未结算数；查询完成和事实有值、账单完整是三个不同状态。历史事实不随短期 task 回收消失；日状态从保留事实和现有账号状态提供，不建设永久逐次调用流水。
- 重规划补新增候选并可刷新已知账单分钟，不自动刷新已完成监控测量；迟到监控需要有界、显式的缺测重试。强制重测/修复已完成历史指标日值须另有批准，不借普通重规划强制重测或降级。

## 5. 存储和读端：不为“统一”改写历史

### 5.1 必要的 DDL 仅为订阅 ID 长度

建议将 `machine_utilization_daily.account_id` 和 `utilization_task.account_id` 从 VARCHAR(32) 扩至 VARCHAR(36)，同步两处 ORM。完整保留 GUID 的连字符，不截断、不移除字符或引入短 ID 映射。Azure 不写 Pod/workload，故不为本期扩它们的列，也不重写成本源账号。

沿用表、唯一键和索引，不新增分钟列、stat_basis 列、Azure 表或独立 billed_minutes 列。探针机器完整 ARM ID 最大 193 字符，当前 machine_id=255 可容纳本次样本；这是样本证据而非 Azure 全域长度保证，入库前必须严格校验，未来超长合法 ID 先调整设计，禁止截断/哈希后丢失可查身份。

实现时增加独立、forward-only 迁移，核定未用且未退役的编号，**不修改已部署 SQL 031，也不复活退役的 032**。DDL 与写入分开授权；目标 TiDB 版本 staging 验证列宽、字符集和唯一索引预算。失败先查 SHOW CREATE TABLE / SHOW INDEX，不盲重跑；回滚应用不缩窄已扩字段、不删 Azure 历史。

### 5.2 六个统计列复用，但显式区分来源口径

| Azure 字段 | 约定 |
| --- | --- |
| `cpu_percent_sum` / `memory_percent_sum` | 直接存该指标原生日均，借用现有 AWS 日点读取方式；不乘/除账单近似分钟 |
| `cpu_peak_percent` / `memory_peak_percent` | 原生日峰 / available 补集峰；NULL 表示该项未测得 |
| `cpu_sample_minutes` / `memory_sample_minutes` | 复用同一机器的账单近似分钟，两列同值，整数 0…1440；不是两个指标各自的有效监控分钟，也不是多日均值的权重 |

日指标是否有效只由该项日均/峰值对决定，不能强制依赖正分钟数。真实零是日均=0、峰值=0，即使分钟未知仍为有效 0%；未测是日均=0、峰值=NULL，与是否已有账单分钟无关。近似分钟未知或正用量不足一个完整分钟时沿用 0 编码，API 保守显示时长 N/A，而不是宣称真实运行 0 分钟；不为此新增哨兵或列。两指标读数独立缺失，但同一台机器的账单分钟可复用到两列，不声称各自监控覆盖。异常/缺失不能清空已有有效日值或已知账单分钟；planner 分钟刷新与 worker 日值提交共用 guard，不能相互回写旧值。

Azure reader 使用已登记的 resource_class / 账号契约解码，不能按“非 AWS 就是腾讯”的 else 分支。API 对 Azure 返回 `statistic_basis=provider_daily`、`duration_basis=billed_compute_approx`、`population_basis=billing_candidates` 元信息；不是新增 DB 状态列，也不解释/改写 AWS/腾讯旧行。

日详情展示原生日值和“账单时长（近似）”，不标成有效监控覆盖或 uptime。若开放区间摘要，沿用 AWS **有效日均等权**（扩展到两指标）、跨日峰取 max；时长仅按经验证的北京日归属求和，含未知日不能把部分已知合计冒充完整时长。两列复制的是同一机器时长，不能把 CPU 与 Memory 分钟相加变成两倍机器时长。舰队再按有值机器等权，日趋势按有值机器等权；不以计费时长给 provider 日均加权后声称是真实区间样本均值。分母按 D2 标为候选，不把只有有值机器的集合当全量。

## 6. 最小文件改动面（后续实施提案）

| 必要位置 | 最小职责 |
| --- | --- |
| 新增 `utilization/azure.py`；既有 BigQuery helper | Azure 原始账单身份提取、Batch 读取与日结果规范化；只增一个来源 module，不做 provider 插件框架 |
| `jobs/cli.py`、`utilization/runner.py` / `store.py` | 一个 Azure 账单 planner 入口；在已有任务、guard、路由、完成/重试/维护分支增加 Azure，复用 dispatcher、直接日期 worker；默认不启用 |
| `utilization/schema.py`、新迁移 | 仅机器 / 任务两个 account_id 扩宽；不触碰 Pod 契约 |
| `common/config.py`、`pyproject.toml` | 显式订阅 / tenant / cloud 与 Azure 短期凭据；建议只新增 azure-identity，HTTP 复用标准库，避免叠加完整 compute/monitor 管理 SDK |
| Dashboard `routes/utilization.py`、`queries/utilization.py`、现有利用率页面/账号解析 | daily / machine-report / status 接受完整 GUID，daily 接受 Azure 类别；显式两指标日点解码、账号白名单、口径和候选分母提示；关闭未定义的 Azure Focus/筛查与 metadata 入口，不把 Azure 落入腾讯 else 分支 |
| 相关现有 tests、README/runbook | 增加 Azure 契约及跨云回归，不顺手重构 AWS/腾讯、不升级无关依赖 |

采集和读端均需接入：只写表不改 reader，当前共享页面会套错公式。[HTTP 路由](../../ci-dashboard/src/ci_dashboard/api/routes/utilization.py)的 daily / machine-report / status 还把 account_id 限为 32，daily 的 resource_class 也只接受现有三类；需将这三个端点的长度上限扩至 36，并为 daily 显式加入 Azure 两类，仍由既有鉴权和账号/类别白名单拒绝非法组合，不能只改查询层。

UI 复用现有组件，不新开 Azure 页面、不设计新图表、不加入 Azure monitoring 深链接或额外机器标签功能。Azure 机器 ID 先按普通文本显示，不触发现有 machine-metadata 弹窗/请求；该端点及原两云交互保持原状，不为未纳入范围的标签功能扩大改动面。

## 7. 权限、预算与运行边界

- 本地探测使用 Azure CLI 已登录用户；生产不依赖个人 session。建议 azure-identity 使用明确的 workload identity / 联邦短期凭据，绑定专用采集身份、目标订阅 Monitoring Reader；本机 reader 可使用 AzureCliCredential。已有 BigQuery Workload Identity 不能自动访问 Azure。
- Azure Identity token scope 为 `https://metrics.monitor.azure.com/.default`，对应资源/audience 为 `https://metrics.monitor.azure.com`；region endpoint 与订阅、资源类型必须匹配。生产 tenant、联邦信任和读取权限未验证，另行审批配置；不为了读监控授予 Contributor、Owner、写配置或密钥权限。不把 token 打入日志/事实/任务。
- 账单每次查询 dry-run + 禁缓存 + 2 GiB 硬上限，物理月表只读、前后快照一致、完整结果后规划。初始候选上限建议复用 EC2 的 5,000 台；满上限疑似截断或源表变化则不发布部分计划。该上限不是扩大订阅/日期的授权。
- 每批只读取一次 FULL 日值，时长随原账单发现读取，不新增分钟查询或单独的时长查询。请求受超时、响应字节、并发、429/529 和总调用预算限制；批次失败不伪造空结果。具体生产批量/超时/字节上限须由 §8 的小规模实验实测后批准，不把 3 台探针扩大为现成吞吐结论。Batch 读取可能计费，必须记录调用数与字节，不能称免费。
- 首次运行只允许明确日期和订阅、一个日窗，不自动回填/定时化。可复用腾讯 D-3 初采 / D-4 补新候选的节奏，但这只是待测提案，不是账单齐全保证；不能仅凭“最新 date 存在”推进完整水位。未来常规启用要先确认账单延迟和重复读取预算。
- 指标定义声明 P93D 保留，但只实测一天。Azure 不继承既有 365 天回放范围，不为时长回采或降采样分钟序列；生产日指标可回放上限须实测确认。已存日事实可按既有保留期查询，查询保留与源可重算期限分开。

## 8. 验证、启用与停止条件

### 8.1 当前允许做的事

用户在 §10/§11 证据报告后已明确要求持续推进到实现、GPT-6.2 Astra review、验证及 PR；不再重复索取相同范围的确认。已实现本地采集/读端及隔离测试，没有生产变更。作者真实源探测、作者本地测试与 reviewer 独立执行的证据分开记录；不能把 fixture 的成功路径或本地 TiDB 升格为生产日期/身份契约已验证。

### 8.2 获得有界实验批准后，先验证剩余来源风险再实施

该有界探测已按用户授权执行：同一 Dev 订阅、北京 12 月 7 日、相邻源日 12 月 6–7 日、最多 3 个对象；预算及结果见 §10。已覆盖一个 VMSS 实例、两台短命账单候选及无值响应；没有实测 confidential VM 平台例外。不能自动扩样、改源或扩大为全账号指标回放，尚未证实的来源契约保留门禁。

必须补足的源契约：

1. 原始 date 的时区、跨月/跨北京日候选规则，日输入迟到和修订；候选集与实际当日有观测机器分别计数。D2 已确认使用北京时间和候选口径，但来源字段与可拆分证据仍须验证；不能把口径批准当作精确机器分母或时长已经可算的证明。
2. VMSS 已验证一个 Uniform 子实例的账单身份、实际 namespace 和 Batch/ARM 日值一致；未知模式仍不猜测。同父组多实例不能混成一台；resource ID 重建/复用不能自动承诺为同一生命周期，发现歧义阻断对应写入。
3. CPU/Memory 原生日聚合与已留存的 FULL 样本、同一窗口的 Azure 原生展示或独立日聚合读取对照，不要求新读分钟数据。正确区分 0、null、整批错误、缺资源和单项缺测；测试 available=0、confidential VM 不支持等平台例外，不擅自滤掉极端值。验证同一实例基础 compute 用量的单位、费用组件与去重规则及 D2 归属，不能将父组/软件小时充当单机近似时长。
4. 生产运行环境的短期身份、网络到区域 endpoint、指定范围读取和拒绝越界；授权后验证可信身份及已有角色，不用创建/修改资源测试“只读”。
5. 1 日的实际候选量、请求数、响应体、峰值内存、耗时和费用，再确定批量与固定截止/有界 retry；迟到不覆盖已有有效日值，超过回放期明确失败。

### 8.3 实施批准后的本地回归和隔离验收

| 验收项 | 预期结果 |
| --- | --- |
| 36 字符订阅、193 字符已知 ID、未知超长 ID、错订阅/地域 | 前两项可往返，后两项 fail-closed；不截断、不串账号 |
| VMSS 同父多实例、meter 多组件/零金额、跨月和源快照变化 | 身份不合并，不重复加计量；不完整发现不落部分计划 |
| 时长来自账单；两指标一次 FULL 批查 | 不请求分钟序列、不按 Count 换算时长、不自行重算日均/峰值；同一账单近似分钟复用到两列，不翻倍求和 |
| 日值有效但账单分钟未知；时长单位/归属错误；单机日量超过 1440 分钟 | 保留有效日值，未知时长显示 N/A，不以分钟数作均值分母、不截顶掩盖异常；来源时区/归属证据未验证不启用相应时长写入 |
| 迟到账单刷新已完成任务的分钟，与在途 worker 并发 | 在账号 guard 内只修已知账单分钟、不重采日指标；旧 worker 不恢复旧时长，未知不覆盖已知 |
| 两个同日 planner 乱序返回或 lease 交接后旧轮返回 | 未过期所有权阻止第二轮读源；过期接手后的新轮提交 720 分钟，旧轮即使持有 660 的源结果也被 token/lease 检查拒绝，最终仍为 720；旧轮不能释放新 token，较新合法下调则正常接受 |
| 缺测、0%、单项缺失、异常时间戳/单位/截断 | 保留 0 与 N/A 区别；未知不变零，失败不擦掉有效结果 |
| 重投、旧 lease、提交后 ack 前退出、同日重规划、迟到候选 | 不重复累计、不回写旧数据、不删除已确认身份；缺测重试有固定截止 |
| Azure HTTP daily/report/status、类别、候选分母/来源提示、禁用未定义筛查 | 路由层测试完整 36 字符 GUID / 合法 Azure 类别可达查询，非法账号/类别仍拒绝；两指标公式正确，不落腾讯分支、不触发未支持 metadata；原 AWS/腾讯鉴权和返回值不回归 |
| 共享组混版、已排队引用、在途 lease、冻结与恢复 | 全消费者兼容后才 dispatch；仅停 planner/dispatcher 不算排空，冻结后的在途结果被 guard 拒绝；DB 任务和固定截止保留，不影响其他账号 |
| 迁移及应用回退 | 在目标 TiDB staging 验证列宽/索引；按 §8.4 排空或冻结 Azure，不缩列、不删事实、不破坏其他账号任务 |

### 8.4 共享消费者启用与停止顺序

复用 [AWS 操作约束](aws-ec2-utilization.md#plan-dispatch-measure)：首个日期 canary 优先使用指定日期直接 worker，不投共享 Kafka。首次 Azure dispatch 前，必须升级并验证同一 consumer group 的**全部消费者**都能识别、领取和结算 Azure 引用，不能只升级 planner 或一个 worker；当前旧 `task_hints` 不识别 Azure，会 ignored 后提交 Kafka offset，DB 中有任务不代表本次投递已执行。

回退先停 Azure planner / dispatcher，但这不会撤回队列里的 task_id 或撤销运行中的租约。继续由兼容 worker 在固定边界内排空并核对已派发/在途任务；若选择立即冻结，则复用 Azure 账号 guard 在 claim / 提交处拒绝新领取及在途结果，保留 DB 断点、既有事实与固定截止，不能靠停 dispatcher 假装冻结已生效。不要停止整个共享 group 或影响 AWS/腾讯。恢复另行授权，核对 DB 状态后仅重新派发可恢复的 Azure 任务；已过截止的任务不自动复活，回退旧消费者前必须隔离 Azure 投递并处理仍在途/可重发的引用。

先批准设计/补充实验，再基于真实结果批准有限实现；随后在隔离 DB 验证写入和读取。生产 DDL、部署、首个日期 canary、回填、常规定时启用分别需要明确授权。全量验收既要核对账单候选集合、逐实例读数和缺口，也要独立验证共享表/DB 预算与 AWS/腾讯不受影响；不是看一天有几行或所有 HTTP 都 200。

## 9. 官方契约参考

- [Metrics Batch REST 2023-10-01](https://learn.microsoft.com/en-us/rest/api/monitor/metrics-batch/batch?view=rest-monitor-2023-10-01)：区域入口、FULL、body、scope。
- [迁移到 Batch API](https://learn.microsoft.com/en-us/azure/azure-monitor/metrics/migrate-to-batch-api)：小写 ID、同订阅/region/type、50 ID 上限、权限与读取计费。
- [VM 指标定义](https://learn.microsoft.com/en-us/azure/azure-monitor/reference/supported-metrics/microsoft-compute-virtualmachines-metrics)、[聚合语义](https://learn.microsoft.com/en-us/azure/azure-monitor/metrics/metrics-aggregation-explained)：available、原生极值、Count 与 null。
- [MCA 账单字段](https://learn.microsoft.com/en-us/azure/cost-management-billing/dataset-schema/cost-usage-details-mca)、[FOCUS 转换](https://learn.microsoft.com/en-us/cloud-computing/finops/focus/convert)：date / quantity / unit、Date 转 ChargePeriod 的日粒度限制。
- [VM 状态与计费](https://learn.microsoft.com/en-us/azure/virtual-machines/states-billing)：Stopped allocated 仍计费，计费小时不是 guest 在线时间。
- [Confidential VM FAQ](https://learn.microsoft.com/en-us/azure/confidential-computing/confidential-vm-faq#can-i-use-memory-based-autoscale-rules-for-confidential-vm-scale-sets)：平台内存指标零值限制。

## 10. 补充只读探测与实施前交接（2026-12-09）

授权依据：用户“可以继续验证和实施”，要求最小必要改动、GPT-6.2 Astra review loop、验证 PASS 后提 PR。按既定两道门流程，本轮先完成有界探测，完整实现前呈交该证据确认范围；未取得合并、生产 DDL/写库/部署/定时启用授权。

探测范围：Dev 订阅不变，北京 2026-12-07 = UTC `[2026-12-06T16:00:00Z, 2026-12-07T16:00:00Z)`，源账单 12/6–7 日，3 个对象。预算为最多 2 次 SELECT、每次独立 dry-run/禁缓存/2 GiB 上限，最多 15 次 Azure 只读资源/指标请求；实际用了 2 次 SELECT、5 次 Azure GET/只读 Batch POST、**零分钟请求**，无业务数据或云配置写入。

| 核验项 | 本轮事实与结论 |
| --- | --- |
| VMSS 身份 | 父组 `aks-w3syspool-36264746-vmss` 的账单 VMName `_0` 对应真实子实例 `/virtualmachines/0`；ARM 返回的 name、完整 ID 与 region 均一致 |
| VMSS 日指标 | 子实例 namespace=`microsoft.compute/virtualmachinescalesets/virtualmachines`；Batch 与独立 ARM 同窗口查询的全部六个原生统计值一致。CPU 日均 2.2132847222%、峰值 3.5%，Memory 补集日均/峰值均 14% |
| 两台短命候选 | 源日 12/7 计费 quantity 分别 0.250004 / 0.050001 Hour；目标北京日指标返回 timestamp-only 或空序列。不是数值零；不能由此区分“只在相邻时段存在”和监控缺测 |
| 账单扫描 | 1,946 条正计算 Usage、1,078 个父组或独立 ResourceId；不是精确北京日机器数。稳定源快照下两次 SELECT 各处理 6,654,502 bytes、各计费 10 MiB |
| 时间证据 | 源表/字段描述没有时区；新读到的 VMProperties 值为 `Microsoft.AKS.Compute.AKS.Linux.Billing`，不含启停区间。原生 MCA date 的 UTC 日界线未取得直接证据，FOCUS UTC 映射仅是间接材料，不能升级为已验证。即使某实例两源日各计费 24 小时，也不自动等于 AWS 的精确区间证据；北京日时长继续未知/N/A |
| 运行身份 | 用显式 prow context 只读核查现有 CronJob/SA：当前账单 reader 使用 GCP Workload Identity，未验证可给 Azure worker 使用的生产联邦身份。本机 CLI 成功不等于集群已获 Azure 访问；没有申请或更改任何权限 |

第一条 SELECT 成功读取，但本地选择“不到一分钟”的样本失败；同预算内第二次改选实际最短候选，未发布部分计划。两个查询 Job 为 `8a2c379d-2b46-4bed-abdc-dd443c1d3480`、`b1b7427d-1957-42f8-9ee8-3c5f19bd4d7b`，均 DONE 无查询错误。代码型探针和独立 endpoint 对比由作者执行；离线 JSON 断言 PASS，不冒充独立 reviewer 云实测，更不是产品运行时验收。

完整命令、exit、源快照、脚本 SHA256、原生响应、时长未知原因及权限观察见本地 `~/workspace/worktrees/ee-apps/_artifacts/azure-utilization-followup-20261209/REPORT.md` 与 `verification-summary.json`。这不是可直接发布的采集器；不保留 token/凭据。当前工作树 `azure-utilization`，HEAD=`34ca9a8b0ec5f26062faafca90144ad9ba51873c`，仅本设计和 README 未提交；upstream/main 已领先，开始实现前须重新核对基线及相关调用方，旧 design PASS 不覆盖未来代码。

**有限实现范围（后续明确授权已接续，见 §12）**：既有底单中的来源 reader/planner、共享任务/worker/日表、两列账号长度的未应用迁移、原有 HTTP/UI 与隔离测试，默认不启用 Azure 生产任务；未知归属保留 N/A，未验证的源契约故障关闭，不猜 UTC、不添分钟采集。测试 seam 为来源 reader/账单发现的公开 interface（原生 fixture/受控时钟）、CLI planner/指定日期 worker 到隔离 DB、公开 daily/report/status HTTP 及既有前端交互。真实源日期契约、生产身份和启用仍须相应证据/授权。在该范围实现后做 GPT-6.2 Astra correctness/reuse/caller/change review、独立本地执行与修复复核，PASS 后创建英文 PR；不自动合并或上线。

## 11. 历史运行时长 API 调研与阻塞项澄清（2026-12-09）

用户追加授权：只读调查是否有 describeVM 类接口可取得某日运行时长；最多抽查 3 个对象，不读取分钟序列、不更改资源或权限。本轮完成 13 次只读请求（12 GET、1 Metrics Batch 查询 POST），**零分钟请求**；目标为北京 2026-12-08，仍是 Dev 订阅，样本为现存 VM、已删除 perf VM、VMSS 子实例各一个。另由只读研究者核对官方契约；其文档研究不是独立云实测。

| 来源 | 官方契约与实测边界 |
| --- | --- |
| VM Get / InstanceView | 模型创建时间与最后已知状态，不返回历史日期的累计运行时长。两个现存对象的 PowerState/running 均无 time；已删 VM 两接口均 404。不能把 provisioning/agent 时间或 timeCreated 当每日启停区间 |
| Activity Log | 能查控制面创建/更新/启停/删除事件，但不是现成的每日 running minutes。已删样本初始关联操作 Accepted 的 subStatus=Created/201，创建操作 Succeeded 为北京时间 10:51:23，删除 Succeeded 为 14:17:18，相隔约 206 分钟；这是操作生命周期跨度，不是已证明的 guest uptime 或计费时长。该 VM 当日有 23 次 VM write 操作，不能把更新当重启。现存 VM 和 VMSS 子实例当日均无事件；无事件不能推出全天运行，重建还需要日初状态、成功/失败关联、90 天保留期及实例级映射，且控制面不能覆盖全部 guest/健康变化 |
| VM Availability Metric | 可取 FULL 日聚合，但停机可停止发数，null 表示 unknown，原生平均忽略 null。现存 VM Average=1、样本数 1382；上述短命 VM Average=0.985781990521327、样本数 211，不能将其乘 1440 得出约 1420 分钟的运行时长。Count 是测量记录数，不是已验证的分钟契约；没有读取分钟来补算 |
| Resource Graph | 除配置变更外，也确有 Flash availability change tracking；官方当前写明滚动 14 天，含 Unknown，不是完整 power/billing/guest-uptime 台账。本轮仅核对公开文档，未调用 ARG 云接口 |

**阻塞项澄清**：当前没有新增业务口径或本地只读权限需要用户拍板。验证使用现有 CLI 登录；生产联邦身份在上线前绑定并验证即可，不应阻塞默认关闭的本地实现/PR 准备。无法可靠归属的时长已获准 N/A，同样不是必须重新选择口径的 blocker；但不把这一点包装成来源 date 时区已证实，也不因此启用未验证的候选发现/时长写入。上述替代 API 不自动加入首期，不把生命周期或可用性样本时长静默替换账单近似 A。研究结论不构成新的生产授权；既有实施审批流程和上线前独立准入仍保留。

证据：`~/workspace/worktrees/ee-apps/_artifacts/azure-vm-runtime-api-probe-20261209/REPORT.md`、`evidence.json`；官方参考：[VM 状态与计费](https://learn.microsoft.com/en-us/azure/virtual-machines/states-billing)、[Activity Log schema](https://learn.microsoft.com/en-us/azure/azure-monitor/essentials/activity-log-schema)、[Availability 1/0/null 定义](https://learn.microsoft.com/en-us/azure/virtual-machines/monitor-vm-reference#vm-availability-metric)、[Flash / ARG 历史](https://learn.microsoft.com/en-us/azure/virtual-machines/flash-azure-resource-graph)。

## 12. 实现范围、隔离验收与操作入口

§11 报告后用户明确要求：“如果没有，那你就继续啊，一直到实现、review 验证、到 PR”。这接续了已展示证据和保守范围的实施批准，不批准生产操作或新的事件/可用性时长来源。实现基线已快进到 `upstream/main` 的 `d428991d`，保留原设计/README 改动，无 unrelated rebase 或代码清理。

- 新 `azure.py` 复用实体月表生成器、BigQuery 身份、2 GiB dry-run/禁缓存/源快照检查；地域按既有账单源/探针的 `COALESCE(NULLIF(location,''),NULLIF(resourceLocation,''),meterRegion)` 投影，仍只接受已验证 westus3 映射与数字 Uniform 实例身份。基础计算只接受保留探针中 **4 个完整 meterId / meterName / meterSubCategory / ServiceType tuple**：E192is v6、D4s v6、D2s v6、Standard_E192s_v7（其实际 subcategory 为 `Virtual Machines Esv7-series Linux`）。这是有限证据目录，不是全订阅 SKU 清单；未知或互相矛盾组件拒绝整日，不静默忽略或凭名字形状放行。D2ls/D16ls 后续样本没有保留完整 subcategory，Confidential 也没有完整实证 tuple，均不编造、不放行；扩目录前须完成相应来源验证。当前目录均为普通 SKU，来源输出 memory_supported=true；worker 仍保留显式已确认不支持时 N/A 的结算能力。源时区必须由证据明确为 UTC 或 Asia/Shanghai，默认 null 在查询前关闭；UTC 两来源日的 quantity 不分摊到北京日，时长 N/A。仅当源日本身已证实为北京日，且单实例基础计算组件无歧义时，先 Decimal 合计再 floor 成分钟。配置中的证据引用是操作员核验记录，不是程序自动证明契约为真。
- `utilization-configure --account-id <Dev GUID>` 复用既有 opt-in 入口；无 `--enable` 即关闭。启用仍要求 `--confirm-source-horizons`、已记录的来源证据。profile 保存进既有账号 guard，不存 token/secret；本地可选 `cli`，部署前选 `workload_identity` 并另行完成联邦信任和 Monitoring Reader。
- `plan-azure-utilization --usage-day <北京日> --profile <JSON>` 只规划一个显式日；读源前领取固定 20 分钟所有权，过期接手后旧 token 不能发布/释放新轮。worker 每次最多 3 个兼容 ID，一次 FULL 取两指标；任务/单项日值同事务，重试不覆盖已测项，未知分钟不覆盖已知分钟。相同 enabled 配置保留有效 planner 所有权；冻结在既有 guard 更换 worker lease epoch，使旧租约在解冻后也不能提交/重试写入，原任务及截止保留，原租约到期后可重新领取。任务日期读取用既有 deadline 索引收窄，账单只对真正变化的分钟做有界批量更新；DB 注册表读取在 provider 错误处理之外，DB 错误不得被当成云 API 重试而 ACK。
- 默认 `replay_days=2` 对应本次已验证的 D-2，不继承 EC2 的 365 天回放。任务截止固定为使用日开始后 `replay_days+1` 天；扩大参数须有对应回放实证，90 只是 93 天文档保留期留余量的配置上界，不是已通过的生产承诺。维护每次最多处理 1000 个过期/可清理任务，90 天以前的终态检查点可删除，日事实不删。
- `033_expand_utilization_account_id.sql` 仅将机器/任务账号扩为 36；031 不改、032 不复活、Pod/workload 不扩。已在私有 TiDB v8.5.3 从实际 031 应用 033，验证旧 AWS/腾讯行、索引、36 字符账号、193 字符完整 ARM、JSON 契约和真实 DB 时钟下的 source fixture→planner→reader→worker→done 事务。不是 serverless 生产验收；生产 ALTER 非原子，失败先检查 SHOW CREATE/INDEX，不盲重跑。

在**另获授权的隔离/预发布环境**，且迁移和来源/身份契约都已通过后，首日优先直接 worker，不投共享 Kafka：

```bash
# PROFILE/ DAY 由操作者显式指定；示例配置的 null timezone 不能被当作已经验证。
SUB=aaa5414d-7537-4e24-99bd-a7a841221810
cost-insight utilization-configure --account-id "$SUB" --profile "$PROFILE" --start-date "$DAY"
# 上一条只登记关闭状态；不是启用。启用需另获授权及上述证据，不在此自动执行。
cost-insight plan-azure-utilization --profile "$PROFILE" --usage-day "$DAY" --dry-run
# 明确 opt-in 后才可省略 --dry-run 规划，再逐个有界批次采集：
cost-insight utilization-worker --account-id "$SUB" --machine-usage-day "$DAY" --limit 100
cost-insight utilization-maintain --account-id "$SUB" --dry-run
```

沿用 `config/warehouse-billing.env.example` 的 BigQuery project/location/只读身份设置；数据集 location=`us-west1` 不是使用时区。`--dry-run` planner 不连接 TiDB，也不写事实；worker 的 dry-run 只检查已规划任务，并不证明监控已读到。

共享 Kafka 首次派发仍须满足 §8.4 的全消费者兼容和独立生产授权。读端只扩 daily/report/status，Azure metadata/Focus/腾讯筛查关闭；候选、原生日值、近似时长及内存补集口径均在现有页面说明，不改变 AWS/腾讯历史编码。

本地作者命令和完整输出放在 `~/workspace/worktrees/ee-apps/_artifacts/azure-utilization-implementation-20261209/`（来源、CLI/worker、全量测试及 TiDB 迁移）与 `azure-dashboard-read-ui-20261209/`（HTTP、UI、构建）；最终独立 review/执行记录另保存，不以作者测试报告代替 reviewer 的实际执行。
