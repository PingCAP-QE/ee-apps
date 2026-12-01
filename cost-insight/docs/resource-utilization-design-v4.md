# 腾讯云资源利用率 V4：机器粒度统一走 GetMonitorData

状态：**草案**。本文只记录设计结论与待验证项，未实现、未验收、未迁移、未部署，不改变 V3 的现行行为，也不授权任何生产操作。落地顺序与启用条件仍以[操作手册](resource-utilization-operations.md)为准。

> **2026-12-01 更新：§3 的核心前提已被只读 canary 证伪。** `GetMonitorData` 无法读取 `QCE/TKE2` 的原生节点指标（对任意维度值都返回同一条无关序列，且 `Msg: Success`）；`K8sNode*Metric` 只经 `DescribeStatisticData` 可读。同时发现 `K8sNodeCpuUsageMax` / `K8sNodeMemUsageMax` 可在 `Period=86400` 直接取到日峰值。修正后的方案见 [§10](#10-canary-结论2026-12-01)。证据是 2026-12-01 的只读探测（账号 `100050658403`，集群 `cls-9zpon9y1`），请求与返回值摘要已记在 §10，探测脚本未入库。

范围：腾讯云 CICD 账号 `100050658403` 的**机器粒度** CPU / 内存。Pod 粒度、账单、分摊、个人归因、普通成本页面均不变。

## 1. 结论

1. **机器清单只有账单一个入口。** `p_cvm`（CVM）与 `p_011691`（集群托管原生节点，资源 ID 形如 `cls-…_np-…`）产出的都是"账单机器"，写同一张 `machine_utilization_daily`、同一行结构、同一百分比口径。机器粒度不存在"TKE 机器"这一业务概念。
2. **所有机器类型的指标统一用 `GetMonitorData` 读取。** 不再按机器类别切换接口、统计方式、批量上限或回放口径。`resource_class` / `cluster_id` 只保留为身份与唯一键字段，不构成第二套读取语义。

这两条替换 V3 §4 中"CVM 用 `GetMonitorData`、原生节点用 `DescribeStatisticData`"的分叉。

## 2. 背景：V3 的分叉与代价

V3 机器日均按类别走两条路由（`src/cost_insight/utilization/tencent.py:645` `machine_daily`）：

| 维度 | CVM | 原生节点（V3） | V4 统一后 |
| --- | --- | --- | --- |
| 接口 | `GetMonitorData`（`:714`） | `DescribeStatisticData`（`:745`） | `GetMonitorData` |
| Namespace | `QCE/CVM` | `QCE/TKE2` | 静态映射 |
| 指标名 | `CpuUsage` / `MemUsage` | `K8sNodeCpuUsage` / `K8sNodeMemUsage` | 静态映射 |
| 选择维度 | `Instances=[{InstanceId}]` | `Conditions=[tke_cluster_instance_id, un_instance_id in …]` | `Instances`（多维组合） |
| 每请求指标数 | 单指标（CPU、内存各一次） | 一次取两个 | 单指标 |
| 批量上限 | 50 台 | 10 台 | 50 台 |
| 统计方式可选 | 是（`SpecifyStatistics`） | **否** | 是 |

分叉的原因不是资源类型不同，而是**历史证据不同**：原生节点这条链路当初只验证了 `DescribeStatisticData` 的 `un_instance_id in (…)` 选择器（见[历史验证](tencent-utilization-validation-and-cost-estimate.md#2-已验证的端到端链路)），CVM 侧验证的是 `GetMonitorData`。代价集中体现在三处：

- **峰值不可得**：`DescribeStatisticData` 没有统计方式参数，`Period=86400` 只回区间均值，所以原生节点只有日均（V3 因此写下 `sample_minutes=-1`、`peak_percent=NULL`，`src/cost_insight/utilization/store.py:439`）。CVM 侧其实同一次请求就能同时拿到 `AvgValues` 与 `MaxValues`，只是 `SpecifyStatistics=1` 主动没要。
- **批量与请求数不同**：10 台/请求 vs 50 台/请求，同一账号内两类机器的调用成本不可比。
- **回放闸门无法统一**：`DescribeStatisticData` 的存储时长按粒度分层（60s 15 天、300s 31 天、3600s 93 天、86400s 186 天，见 SDK 请求文档），CVM 侧未在仓库内验证同口径，因此日粒度路径目前**完全没有 horizon 校验**，`runner.py:51` 仍放行 364 天，超范围会静默写 N/A。

## 3. V4 决策：一个接口，一张静态映射表

### 3.1 唯一读取接口

```text
GetMonitorData
  Namespace         = QCE/CVM | QCE/TKE2                     # 静态映射
  MetricName        = CpuUsage | K8sNodeCpuUsage | MemUsage | K8sNodeMemUsage
  Period            = 86400 | 3600 | 300 | 60                 # 按回放档位选择
  StartTime/EndTime = 北京自然日 [00:00, 次日 00:00)
  SpecifyStatistics = 3                                       # avg(1) | max(2)
  Instances         = [{"Dimensions":[{"Name":"InstanceId","Value":"ins-…"}]}]
                    | [{"Dimensions":[{"Name":"tke_cluster_instance_id","Value":"cls-…"},
                                      {"Name":"un_instance_id","Value":"np-…"}]}]
```

- 每指标一次调用；`Instances` 承载批量，不再区分类别走不同接口。
- 日粒度下一次请求同时得到 `AvgValues`（日均）与 `MaxValues`（日峰值），两类机器一致。
- 单请求上限沿用文档口径：**50 个实例**、**7200 个数据点**（含右端点）。细粒度回放按 `min(50, 7200 // 单序列点数)` 收缩批量。

### 3.2 明确保留的映射（不是"区分 TKE"）

`resource_class → (Namespace, MetricName, dimension 名)` 是一张**云监控指标命名表**，因为原生节点在云监控里就叫 `QCE/TKE2` + `K8sNode*`，CVM 就叫 `QCE/CVM` + `*Usage`。它是标识符映射，不是业务分类：

- 不产生第二套读取语义、第二套批量规则或第二套回放闸门。
- 不作为报表筛选维度（沿用 V3 §7 口径：「监控来源和所属集群不作为报表筛选维度」）。
- `machine_daily` 收敛为单一循环：校验身份 → 按映射组装 `Instances` → 解析 `AvgValues`/`MaxValues` → 写同一行。

### 3.3 请求规模

以 2026-10-31 的实测清单（4 台 CVM + 851 个原生节点）估算，日粒度每使用日：

| 项 | V3（DescribeStatisticData） | V4（GetMonitorData） |
| --- | --- | --- |
| 原生节点批次 | 86 批（10 台/批） | 18 批（50 台/批） |
| 原生节点调用 | 86（一次取两指标） | 36（2 指标 × 18 批） |
| CVM 调用 | 2 | 2 |
| 合计监控调用 | 88 | 38 |

监控仍不是主要成本：账单分页约占 ~264 次/天（`p_011691` ~88 页 × 3 个 BillDay 分区）。单次进程预算 2000 次调用 → 每天约 5 天历史，回填需要分批。

## 4. 数据与口径

### 4.1 峰值

- 日粒度 `Period=86400` + `SpecifyStatistics=3`：`MaxValues` 是当天底层样本的最大值，与对 1440 个分钟点取 max 等价；不是"瞬时峰值"，不存峰值发生时间。
- `MaxValues` 缺失或为 null ≠ 0：保持 `peak_percent=NULL` 并让该行显示 N/A，**不回落到默认 `Values`**（CVM 的默认值就是 max，回落到它会在口径未确认时伪造统计方式）。

### 4.2 观测时长

日粒度点**没有**真实读数分钟数，这是数据源性质，不是实现遗漏。分档处理：

| 数据年龄 | 可读粒度 | 能得到的"时长" | 峰值口径 |
| --- | --- | --- | --- |
| ≤15 天 | 60s | 真实读数分钟 | 1 分钟均值峰值 |
| ≤31 天 | 300s | 5 × 有值桶数 | 5 分钟均值峰值 |
| ≤93 天 | 3600s | 60 × 有值桶数 | 小时均值峰值 |
| ≤186 天 | 86400s | 无（NULL） | 日 max |
| >186 天 | 不可读 | 无 | 无 |

- 桶均值峰值与 1 分钟峰值**不是同一口径**，必须分开命名，不得跨档位混算或与旧分钟事实混用。
- 账单覆盖分钟（`billing_candidates` 已算出的 `observed_from/observed_until`）是"应采/计费覆盖"，不是读数分钟；若需要，作为**独立字段**提供，不入 `sample_minutes`。

### 4.3 存储：停止叠加哨兵

现状是三套方言并存：AWS 用 `sample_minutes=0` + `peak_percent` 表示日度事实；腾讯 V3 用 `sample_minutes=-1` + `peak_percent=NULL`；工作区里的 `fix/tencent-native-peaks` 又引入 `-(n+1)`。任何直接查表的 SQL 都必须逐列猜语义。

建议在 V4 引入一次显式迁移（编号待定，沿用 031 之后的下一个空号），把它变成可查询的事实：

- `stat_basis`：`minute_observed` | `provider_daily`，NOT NULL，默认旧值以兼容存量。
- `observed_minutes`：可空，仅在 `minute_observed` 或细粒度桶回放时有值。
- 日均值与峰值仍复用 `percent_sum` / `peak_percent`，其含义由 `stat_basis` 决定；不再用负数表达"这是日均"。
- 迁移顺序：先上 reader（Dashboard 双读，`ci-dashboard/src/ci_dashboard/api/queries/utilization.py:146` 当前只识别 `count == -1`）→ 再上 writer → 最后回填。旧行保持默认 `stat_basis`，不需要重写。

该迁移是"零 DDL"目标的明确反转：V3 用哨兵换来的无迁移，代价是列语义不可判定（早期 `a8952784` 里被删除的 `sql/032_add_tencent_machine_daily_averages.sql` 就是同一诉求的第一次尝试）。

## 5. 回放与历史

- **档位即上限**：60s 15 天 / 300s 31 天 / 3600s 93 天 / 86400s 186 天。`GetMonitorData` 侧的存储时长需按同一口径在 canary 中确认，不得假设可回溯 365 天。
- **horizon 闸门**：日粒度超过 186 天必须**显式失败**（或记缺口后跳过），禁止写 `(0,0,NULL)` 的 N/A 行。当前的 364 天放行（`runner.py:51`）改为按档位校验，与分钟路径的 `verified_horizon_seconds` 检查保持一致。
- **回填顺序**（能力逐日衰减，先补最近）：
  1. ≤15 天：60s 或 300s，得到峰值与真实读数分钟；
  2. 16–93 天：3600s，得到小时均值峰值与观测小时；
  3. 94–186 天：86400s，只有日均（+ 日 max，若 canary 通过）；
  4. >186 天：不做，保留已有均值，明确记录不可补齐。
- **替换语义不变**：同一天重跑是替换不是累加；把 legacy 分钟行替换成日点会**永久丢失该日的分钟峰值**，所以顺序必须是"先取到峰值再替换"，避免先跑日点覆盖掉还能读的细粒度证据。

## 6. 不改变的部分

- 机器清单仍只来自账单 `DescribeBillDetailForOrganization`；不新增 LIST/Watcher/CloudTrail/Agent，也不从 Kubernetes 侧枚举机器。
- **Pod 粒度保持现状**：仍是 `DescribeStatisticData` + `un_instance_id` + `ci-dashboard` watcher 从 Node `providerID` 解析的实例 ID（`src/ci_dashboard/jobs/utilization_metadata.py:165`）。Pod 与机器的采集契约独立，Pod 不依赖账单清单。
- AWS EC2 不改：已经是 `Period=86400` 的 `Average` + `Maximum`。V4 的 `stat_basis` 只是把 AWS 现有的隐式约定显式化。
- 账单、分摊、个人归因、普通成本页面、`charts/` 均不变。

## 7. 验收（草案，未执行）

1. **canary 先决条件**：`DescribeBaseMetrics` 确认 `QCE/TKE2` 的 `K8sNodeCpuUsage` / `K8sNodeMemUsage` 在 `86400` 上提供 `max`；`GetMonitorData` 接受 `tke_cluster_instance_id` + `un_instance_id` 组合的 `Instances`；两类机器同日的 `AvgValues` 与 V3 逐台一致（差异 0 或可解释）。
2. 同日同机器：`peak ≥ avg`、`0 ≤ peak ≤ 100`；`MaxValues` 缺失时只写 NULL，不写 0，不回落到 `Values`。
3. 重复导入幂等（替换而非累加），与 legacy 任务的互斥规则沿用 V3。
4. 记录两类机器的请求数、响应字节、耗时，确认没有超过单次运行预算。
5. 超过 186 天：显式失败/记缺口，`machine_utilization_daily` 不新增 N/A 行。
6. Dashboard 对 `stat_basis` 两种取值、0% 与缺失分别渲染正确；混合区间不混用桶均值峰值与 1 分钟峰值。

## 8. 未决问题

- `QCE/TKE2` 是否支持通过 `GetMonitorData` 读取（本文的前提假设，必须先 canary；失败则 V4 只能统一"统计方式入口"而无法统一接口）。
- 观测时长是否入库，以及口径（真实读数分钟 / 细粒度桶推算 / 账单覆盖分钟 / 不入库）。
- 是否保留 60s 档（成本与口径收益是否值得）。
- 迁移编号、落地顺序，以及 V3 已导入日的重跑清单（哪些天还能读到细粒度证据）。

## 9. 决策记录（2026-12-01 评审输入）

本节是评审方对 §8 未决问题的答复，以及与 V3 实现对照后确定的改动范围；仍属草案，尚未实现。

约定：

- **P0-1 峰值：必须采集。** 不接受"只有日均"。
- **P0-2 回放 horizon：本期不处理。** 不补 200 天以前的历史，186 天闸门暂不实现，只作为待办保留。
- **P0-3 观测时长：优先用账单已有的存在时长**，不为它增加监控请求。
- **P1-1 单机失败隔离：必须改。** 一天一条事实不应被单台机器异常阻断。
- **P1-2 口径统一：必须改。** 同一列在不同云下必须是同一概念。
- **P1-3 幂等：重复导入同一天同一机器必须得到同样结果。**

### 9.1 采集：统一 `GetMonitorData` + 双统计量

1. `machine_daily`（`src/cost_insight/utilization/tencent.py:645`）收敛为单一循环：按映射组装 `Instances` → `Period=86400` → `SpecifyStatistics=3` → 同时解析 `AvgValues`、`MaxValues`。CVM 与原生节点不再分叉。
2. 元数据闸门改为校验**实际消费**的统计量：86400 上 `avg` 与 `max` 都必须出现在 `StatType` 中；旧代码（`:703`）校验 `max` 却消费 `AvgValues` 的不一致必须消除。
3. `MaxValues` 缺失或为 null → `peak_percent=NULL`，显示 N/A；不回落到 `Values`，不写 0。
4. 降级路径（仅当 canary 证明 `QCE/TKE2` 不支持 `GetMonitorData`）：原生节点保留 `DescribeStatisticData`，其 `peak_percent` 只能为 NULL，且必须在 `peak_basis` 中标注，不能冒充日 max。

### 9.2 观测时长：账单覆盖与读数分钟分离

- **账单覆盖分钟（本期采用）**：`billing_candidates`（`:397`）已解析 `FeeBeginTime`/`FeeEndTime`，`_sync_machine_day`（`runner.py:77`）也已按北京日做过交集判断，但 `billed[key] = row` 会让每台机器**只保留最后一条费用快照**，区间证据在建 `billed` 时就被覆盖，写库时（`store.py:430`）整列丢弃。需要：按机器累加全部费用区间 → 复用 `_merge_snapshots` 合并 → 与北京日求交 → 只计完整分钟 → 写独立列。
- **读数分钟（本期不采）**：日粒度点没有真实读数分钟，写 NULL。若以后需要，按 §4.2 档位回放，单独命名，**不得**与账单覆盖分钟共用一列，也不得与旧分钟事实混算。
- 迟到账单会改变覆盖分钟：替换语义是"用最新证据替换"，不是"字节不变"。

### 9.3 失败语义：契约面整天失败，数据面单机隔离

- **契约面**（响应结构、`Period`/统计方式、分页不完整、`NATIVE_COMPONENTS` 白名单之外的节点族）→ 整天失败，保持 fail-closed。
- **数据面**（单台机器缺 `AvgValues`、重复/错位时间戳、百分比越界、单序列身份异常）→ 该机器软失败：写 N/A 行 + 缺口记录，其余机器照常提交。
- 现状是两者都抛 `MachineDayError`（`:666` `daily_value`、`:726` 起的分支），`_sync_machine_day` 也没有逐机容错，所以一台机器异常 = 855 台整天失败 + D-4 再失败一次 = 永久缺口。
- 允许整天失败的条件收敛为：`bill_days` 扫描不完整、全部机器都软失败、写入后校验不一致。

### 9.4 编码：停止叠加哨兵

- 新增 `stat_basis`：`provider_daily` | `minute_observed`，NOT NULL，旧行按默认值兼容。
- 新增 `billed_minutes`（账单覆盖分钟，可空）与 `observed_minutes`（真实读数分钟，可空）。
- `percent_sum` / `peak_percent` 的含义由 `stat_basis` 决定；不再用 `sample_minutes=-1`（V3）或 `-(n+1)`（`fix/tencent-native-peaks` 分支）表达"这是日均"。
- 顺序：先上 reader（双读旧哨兵）→ 再上 writer → 最后回填；旧行不重写。

### 9.5 幂等

- 键：`(account_id, usage_date, region, cluster_id, machine_id)` 整行替换；同输入重复导入 → 同结果（现有 `replace_tencent_machine_day` 已满足：无变化的行不写，写后逐列校验）。
- **禁止降级**：已有非空 `peak_percent` / `billed_minutes` / `observed_minutes` 不能被后来的空值覆盖。分档过期后再跑，不能把峰值抹成 NULL。
- **删除策略待定**：DB 有、本次账单没有的机器目前会直接抛错阻断写入（`store.py:460`），导致迟到/修订账单无法收敛。需明确"保留并报告"还是"按账单对齐删除"，二者选一后写进验收。
- 验收用例：同日重跑、换档位重跑、迟到账单、单机软失败后重跑、被其他 writer 改过后的重跑。

### 9.6 落地顺序

1. canary（只读）：`QCE/TKE2` + `GetMonitorData` + `un_instance_id` + `SpecifyStatistics=3`；确认 `MaxValues@86400` 与分钟点 max 一致；确认 CVM `StatType@86400` 是否同时提供 avg/max。
2. reader 双读（`ci-dashboard/src/ci_dashboard/api/queries/utilization.py:146`）→ 迁移 `stat_basis` / `billed_minutes` / `observed_minutes`。
3. writer：统一 `GetMonitorData` + 峰值 + 账单覆盖分钟 + 单机隔离 + 不降级。
4. 回填（能力逐日衰减，先补最近）：≤15 天 60s、≤31 天 300s、≤93 天 3600s、≤186 天 86400s+`MaxValues`；>186 天不做（本期约定）。
5. 每个 V3 已导入日先取得峰值再替换，避免日点覆盖掉还能读到的细粒度证据。

### 9.7 本期不做

- 186 天 horizon 闸门（`runner.py:51` 的 364 天放行保持原样，只作为待办）。
- Pod 粒度、AWS EC2、账单/分摊/归因/普通成本页面。
- 真实读数分钟回采（`observed_minutes` 先随日粒度写 NULL）。

## 10. Canary 结论（2026-12-01）

只读探测，无写操作；账号 `100050658403`，集群 `cls-9zpon9y1`，区域 `ap-beijing`，样本日 `2026-11-28`（节点 `np-244kqxxd-j5swq`、`np-2727n44v-f8hxf`，CVM `ins-flno9ehb`）。

### 10.1 `GetMonitorData` + `QCE/TKE2` 不可用（§3 前提证伪）

| 探测 | 结果 |
| --- | --- |
| `GetMonitorData` + `K8sNodeCpuUsage` + `Instances=[cluster,un_instance_id]`，`Period=86400` | `Msg: Success`，`Timestamps/Values/AvgValues/MaxValues` 全空 |
| 同上，换成 `DescribeStatisticData` 返回的完整维度组合（`node_role`/`node`/`tke_cluster_instance_id`/`un_instance_id`） | 仍全空 |
| 同上，`Period=60`，窗口内 `DescribeStatisticData` 有 21 个分钟点 | 仍全空 |
| 同形状请求换 `QCE/CVM`（`ins-flno9ehb`） | 正常返回 `AvgValues` 与 `MaxValues` |
| `QCE/TKE2` classic 指标 `CpuUsage`/`MemUsage`（有 `max` 统计） | 能返回，但**忽略维度值**：真实节点、另一个节点、不存在的 `np-doesnotexist-00000`、`ins-flno9ehb`、`garbage` 全部返回同一序列 `[0.037]/[0.052]` |

结论：原生节点指标挂在“多维统计”存储上，只能通过 `DescribeStatisticData`（`Conditions` + `GroupBys`）查询；`GetMonitorData` 对该 namespace 既不按维度过滤也不报错，属于**静默错误数据**，比报错更危险。若按 §3 落地，851 个节点会被写成噪声值。

### 10.2 日峰值不需要细粒度回放

`QCE/TKE2` 每个节点指标都有配套的 `*Max` 指标，`StatType` 全档位为 `max`，并且能直接在 `Period=86400` 用同一次 `DescribeStatisticData` 读到：

| 节点 | `K8sNodeCpuUsage` | `K8sNodeCpuUsageMax` | `K8sNodeMemUsage` | `K8sNodeMemUsageMax` |
| --- | ---: | ---: | ---: | ---: |
| `np-244kqxxd-j5swq` | 1.388 | **7.859** | 20.936 | **21.282** |
| `np-2727n44v-f8hxf` | 8.017 | **50.234** | 6.325 | **25.138** |

一次请求带 4 个 `MetricNames`（两指标 × usage/max）已验证可用，请求数不变。

### 10.3 统计语义：峰值是真·分钟级 max，均值是**小时等权平均**

全日在线的机器（`np-244kqxxd-j5swq`，`2026-11-28`，1440 个分钟点）两者重合：

- `K8sNodeCpuUsageMax@86400` = `max(60s)` = 7.859（完全相等）；内存同理 21.282。
- `K8sNodeCpuUsage@86400` = `mean(60s)` = 1.388；内存 20.936。
- CVM（`ins-flno9ehb`）：`MaxValues@86400` = `max(60s)` = 1.100（差 0）；`AvgValues@86400` = `mean(60s)` = 0.522（差 3.8e-4，三位小数舍入）。

但**部分时段在线的机器（CI 节点池的常态）会暴露差异**。`np-2fnrnmlr-clzgm`（`2026-11-25`，10:44–23:29 在线，766 个分钟点）：

| 口径 | 均值 | 最大值 |
| --- | ---: | ---: |
| 60s 序列（766 点） | 11.368 | 49.785 |
| 300s 序列（154 点） | 11.310 | 39.173 |
| 3600s 序列（14 点） | **10.509** | 19.155 |
| `@86400` 日点 | **10.509** | **49.785** |

所以：

- **峰值**：`*UsageMax@86400` / CVM `MaxValues@86400` = 底层分钟样本的最大值，与粒度链无关（≠ 小时均值取 max）。口径确定且可直接用。
- **均值**：`*Usage@86400` / CVM `AvgValues@86400` = **24 个小时桶等权平均**（不按分钟数加权）。整日在线时等于分钟均值；部分时段在线时，观测不完整的小时也被给满权重（上例偏差 8%）。
- 因此日点“均值”不是 legacy 分钟口径的等价物；均值必须按 `stat_basis` 标注口径，或明确接受“小时等权”就是腾讯日粒度定义。

### 10.4 两个接口严格分区，没有“统一 API”

| 探测 | 结果 |
| --- | --- |
| `GetMonitorData` + `QCE/CVM` + 真实实例 | 正常返回 `AvgValues`/`MaxValues` |
| `GetMonitorData` + `QCE/CVM` + **不存在的实例** | `InvalidParameterValue` 报错（CVM 路径确实按维度过滤） |
| `GetMonitorData` + `QCE/TKE2` + classic `CpuUsage` + **伪造维度名** `totally_bogus_key` | 仍返回同一条序列 `[0.037]/[0.052]`（完全不看维度） |
| `GetMonitorData` + `QCE/TKE2` classic + 两个不同节点一次请求 | 返回 2 个 datapoint，值完全相同（只是回显） |
| `GetMonitorData` + `QCE/TKE2` + `K8sNodeCpuUsage` + 伪造维度名 | 0 个点（不过滤也不报错） |
| `DescribeStatisticData` + `QCE/CVM` | `InvalidParameter: Namespace=QCE/CVM is not supported` |

结论：CVM 只能走 `GetMonitorData`，原生节点只能走 `DescribeStatisticData`。单一 API 统一**不可能**；能统一的是契约与适配层。

### 10.5 规模验证（3 天 × 40 节点 × 一次请求 4 个 metric name）

`2026-11-22` / `11-25` / `11-28` 各取 40 个原生节点，每次请求带
`K8sNodeCpuUsage`、`K8sNodeCpuUsageMax`、`K8sNodeMemUsage`、`K8sNodeMemUsageMax`：

- 每天都 40/40 节点同时拿到 CPU / 内存的均值和峰值；
- `max ≥ avg` 无例外；`avg 有值而 max 缺失`、`max 有值而 avg 缺失` 均为 0；
- API 返回的 `K8sNodeCpuUsage` 与库里已存的 `cpu_percent_sum` **逐台完全相等**（0 mismatch）；
- CPU 日峰值中位数 23.4–42.8%，最高 96.5%，与均值差距明显（峰值不是摆设）。

### 10.6 定稿的抓取规范（一个契约、两个适配器）

```
每个账单机器 × 每个北京自然日 → 一行 (avg, peak, billed_minutes)
  provider = {cvm: GetMonitorData, tke_native: DescribeStatisticData}[resource_class]
  CVM   : GetMonitorData(QCE/CVM, CpuUsage|MemUsage, Period=86400, SpecifyStatistics=3)
          avg=AvgValues   peak=MaxValues
  Native: DescribeStatisticData(QCE/TKE2,
            [K8sNodeCpuUsage, K8sNodeCpuUsageMax, K8sNodeMemUsage, K8sNodeMemUsageMax],
            Period=86400, Conditions=[tke_cluster_instance_id=, un_instance_id in ...])
          avg=*Usage     peak=*UsageMax
  时长  : 账单费用区间并集 ∩ 北京日 → 完整分钟数（billed_minutes），与 resource_class 无关
```

- 请求数不变：CVM 每批仍 2 次（CPU/内存各一次），原生节点仍 1 次（metric name 从 2 个变 4 个）。
- 峰值口径两类机器一致：都是底层分钟样本的最大值；观测时长两类机器一致：都来自账单。
- 均值口径必须标注：腾讯日点是“小时等权平均”，不是分钟加权；如需分钟加权，只能在 15/31 天窗口内自行回放（不推荐作为主口径）。

### 10.7 由此产生的实现要点

1. `machine_daily` 的 TKE 分支把 `MetricNames` 从 2 个扩到 4 个，`by_name` 映射成 `{metric: (usage, max)}`；`_check_daily_response` 与截断检查保持不动。
2. CVM 分支 `SpecifyStatistics=1 → 3`，解析 `MaxValues`；`AvgValues` 为空仍按缺失处理，`MaxValues` 为空则只写 `peak_percent=NULL`。
3. 峰值 0 与缺失必须分开：`0.0` 是有效观测，`NULL` 才是缺失（沿用现有 `peak_percent` 语义）。
4. 元数据闸门改成按实际消费的统计量校验：CVM 86400 实测 `StatType` 只列 `max`，但 `AvgValues` 字段可用且语义为小时等权平均，闸门需放宽为“字段可用”而非“`StatType` 声明”；TKE 分别校验 `*Usage` 的 `avg` 与 `*UsageMax` 的 `max`。
5. 若 `*UsageMax` 在某个旧日期返回 null（保留期边缘），只写 `peak_percent=NULL`，不回落到 `*Usage`，也不禁止当天其余机器写入（配合 §9.3 的单机隔离）。
6. 均值口径已拍板（2026-12-01）：直接采腾讯日点的小时等权平均，误差可接受；不做分钟加权回放。

### 10.8 已实现（2026-12-01，待 review，未部署）

只改了采集侧，不新增列、不改 API、不改前端：

- `tencent.machine_daily`：CVM `SpecifyStatistics=3` 解析 `AvgValues`+`MaxValues`；原生节点一次请求 4 个 `MetricNames`；返回值增加 `*_peak`；`peak < mean`、峰值越界 fail closed。
- `runner._sync_machine_day`：把每台机器当天费用区间的并集与北京日求交，得到完整分钟数。
- `store.replace_tencent_machine_day`：`sample_minutes` 存该分钟数，`percent_sum` 存 `日均 × 分钟数`（仍是“一分钟百分比之和”），`peak_percent` 存日峰值；不足一个完整计费分钟或没有读数时写 `(0, 0, NULL)`。
- `_apply`：保留原 `-1` 守卫；新增“分钟数不得超过 1440”的日上限，防止旧任务把同一天重复计入。
- 生效方式（2026-12-01 拍板）：腾讯账号**全部日期**逐日重跑替换，不保留只有均值的旧行；
  当天不足一个完整计费分钟的机器视为无数据（保留名单行，写 `(0, 0, NULL)`）。
- 未做：单机隔离、回填执行、部署。

## 参考

- [V3 设计](resource-utilization-design-v3.md)、[操作手册](resource-utilization-operations.md)
- [AWS EC2 CPU 日粒度](aws-ec2-utilization.md)、[历史验证与成本估算](tencent-utilization-validation-and-cost-estimate.md)
- [腾讯云监控 GetMonitorData](https://cloud.tencent.com/document/api/248/31014)、[监控指标与统计方式](https://cloud.tencent.com/document/product/248/6843)
