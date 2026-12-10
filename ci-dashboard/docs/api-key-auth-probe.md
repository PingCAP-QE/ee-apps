# Dashboard API Key 网关可行性探针

状态：集群探针及 Astra 独立证据核对通过。用户在收到证据后选择“完整 Flaky 页面数据”，据此进入 17 个精确 GET 接口的产品实现；探针 PASS 仍不等于完整 change review PASS 或部署完成。

## 1. 授权与范围

用户已批准按 [最小设计](api-key-auth-design.md) 推进，并明确：使用现有 GCP 集群验证；调用方只有 `flaky`，需要 flaky 相关 API；正式 Key 在部署前生成。

本次只执行设计 §7.2 的隔离实验：新建临时 namespace、独立 ClusterIP Gateway 和固定响应后端，用 port-forward 验证。没有把 route 挂到生产 Gateway，没有使用生产域名或业务数据，没有修改 Dashboard 产品代码，也没有生成/交付正式 Key。

## 2. 实际环境与受测构件

- Context：`gke_pingcap-testing-account_us-central1-c_prow`，项目 `pingcap-testing-account`。
- 实测控制器：`docker.io/envoyproxy/gateway:v1.9.3`。
- 实测 Envoy：`distroless-v1.39.5`，镜像 digest `sha256:9d84a586119a27b50437dbb01eccd4722832741539b1ed53c8e9d6da6067a6e0`。
- 临时 namespace：`ci-dashboard-api-probe-20261209-0650`；后端在此 namespace；现有控制器自动把该 Gateway 的独立数据平面创建在 `infra`，不是修改既有 `eg-internal` 数据平面。
- Host：保留测试域 `dashboard-api-probe.invalid`，未建立 DNS/公网入口。
- 机器 route：Exact GET `/dashboard-api/v1/probe` → `/api/v1/probe`；无 OIDC。
- 浏览器 route：`/dashboard/`，复制 Google OIDC/CSRF 策略形状，使用明确无效的测试 OAuth client；不读取现有 OAuth Secret。
- 后端是 Python 标准库 throwaway HTTP server，仅验证临时 Key 哈希并返回固定测试 JSON；不是 Dashboard，也不连接 DB。
- Key 只在执行脚本内存中临时生成；后端只收到摘要。原始值不写入脚本、文件、日志或聊天，进程退出后丢弃。没有创建可用于业务的 Key。

受测后端 SHA-256：`608ac2f674b2a9f2901c38b196c16b9219b7dc118f35f514082b59a6e8df4bd6`。
最终执行脚本 SHA-256：`ee3c0d6c950e31cf2f46ee89dc8d6f9f432b75a65ea598392fcb472466c3f7d5`。

## 3. 实测结果

所有请求均为本机经 port-forward 发往上述临时资源，不跟随重定向、不重试应用请求。

| 检查 | 独立预期 | 实际 |
| --- | --- | --- |
| 机器入口无 Key | 401，无业务响应 | 401 |
| 机器入口假 Key | 401 | 401 |
| 机器入口有效临时 Key | 200，不重定向；路径为 `/api/v1/probe`，query 为 `probe=ok&repo=fixture` | 全部符合 |
| 浏览器入口无会话 | 302 到 Google | 302，目标 `https://accounts.google.com` |
| 浏览器入口只携带 API Key | 仍 302，不跳过 OIDC | 符合 |
| 直连后端无 Key | 401 | 401 |
| 直连后端假 Key | 401 | 401 |
| 直连后端有效临时 Key | 200，固定响应 | 符合 |
| 有效 Key 直连未授权路径 | 403 | 403 |
| 机器路径使用 POST | 不匹配 GET route，404 | 404 |
| 机器入口只伪造 email 头 | 401 | 401 |

临时后端的成功/拒绝响应均为 `Cache-Control: private, no-store`。全部 11 次应用请求通过；最终脚本退出码 0、运行 142.42 秒。连同前面未发出应用请求的排障尝试，共 11 次，低于 20 次预算；从首次创建临时资源到最终清理核对约 13 分钟（2026-12-09 06:50–07:03 UTC），低于 30 分钟窗口。

### 排障记录，不隐去失败

- 第一次尝试：资源和策略 Accepted/Programmed，但 port-forward 使用了错误的 Service namespace；控制器实际把数据平面放在 `infra`。0 次应用请求，namespace 已清理。
- 第二次尝试：跨 namespace 元数据读取超时。0 次应用请求，namespace 已删除；随后核对控制器托管资源也已清理。
- 第三次尝试：`kubectl rollout status` 的 30 秒 request deadline 触发超时。0 次应用请求，全部临时资源清理完成。
- 最终尝试改用精确 namespace 读取；长连接 wait/rollout 由各命令及子进程超时约束，对超时的只读元数据查询最多重试一次。没有重试应用请求，也没有通过修改生产配置解决问题。

## 4. 不变性和清理

对以下既有资源的 `spec` 做实验前后 SHA-256 对比，均未变化：

- `infra/Gateway/eg-internal`
- `infra/HTTPRoute/gke-to-envoy-route`
- `apps/HTTPRoute/ci-dashboard`
- `apps/HTTPRoute/ci-dashboard-flaky-read`
- `apps/SecurityPolicy/ci-dashboard-oidc`

最终删除临时 namespace 并等待完成；独立数据平面的 Deployment、Service、Pod 均按 owning-gateway-namespace 标签确认清空；所有本地 port-forward 已终止。后续只读检查再次确认无残留。

## 5. 证据与验证边界

本机证据目录：`~/workspace/worktrees/ee-apps/_artifacts/dashboard-api-key-probe/`。

实际执行命令（工作目录为 `ee-apps.api`，文件位于仓库外）：

```bash
python /Users/dillon/workspace/worktrees/ee-apps/_artifacts/dashboard-api-key-probe/run-probe.py
```

`run-probe.py` 记录具体 kubectl 命令/退出码和脱敏输出；`result.json` 保存版本、镜像、资源条件、请求预期/实际、生产 spec 指纹和清理结果；`run.stdout` 保存 11 项检查；`attempt-1/` 至 `attempt-3/` 保留失败尝试。所有临时实验构件都不进入 Git。

独立核对：GPT‑6.2 Astra（会话 `01a2599e-027a-70eb-8a2e-e7750a7d7533`）离线审查上述四次执行的原始记录，结论为 **探针证据 PASS**。它独立执行哈希校验、Python 断言和 `git diff --check`（均退出码 0），重算 25 个生产 spec 摘要、核对请求/预算/最终清理；没有重跑集群测试，也不把作者的执行当作自己的运行时验证。完整返回报告摘要保存在证据目录 `astra-evidence-audit.md`。这不是完整 change review PASS。

**本次证明的是网关方案可行，不是产品实现已正确：**

- 未验证真实用户 Google 登录、刷新或员工 Token 转发；测试 OAuth client 只用于确认匿名请求仍由 OIDC 重定向。
- port-forward 使用 HTTP；未验证生产公网 TLS、DNS 或负载均衡端到端链路。
- 未测试 Dashboard 的完整配置解析、过期/轮换、日志、异常路径和业务回归；这些属于完整实现后的测试与 GPT‑6.2 Astra change review。
- 未访问业务数据库，未测容量或抗滥用；不改变设计中需接受的无强制限流风险。

## 6. 首批权限范围

用户明确选择“完整 Flaky 页面数据”：`client_id=flaky` 首批范围为以下 **8 个直接 API 加 9 个 JSON 聚合/分段 API，共 17 个精确 GET 路径**，不是前缀授权。直接 API：

```text
/api/v1/flaky/trend
/api/v1/flaky/composition
/api/v1/flaky/distinct-case-counts
/api/v1/flaky/case-flow-v2
/api/v1/flaky/issue-weekly-rates
/api/v1/flaky/top-cases
/api/v1/flaky/top-jobs
/api/v1/flaky/period-comparison
```

来源：`src/ci_dashboard/api/routes/flaky.py`。这些接口不要求先调用 filters 或 freshness；参数、日期及查询边界保持现状。完整接口授权不产生额外 repo/team 行级隔离。

同时批准的 9 个 flaky JSON 聚合/分段路径：`/api/v1/pages/flaky`，以及它下面的 `distinct_flaky_case_counts`、`issue_sections`、`issue_case_rates`、`chart_sections`、`top_jobs`、`failure_category_share`、`failure_category_trend`、`period_comparison`。它们不是前端 HTML；当前 Flaky 页面主要使用这些分段 API，其中包含部分未分类失败的上下文数据。这些路径已纳入完整 Flaky 数据范围。

设计已经相应窄化“静态 GET 路由/页面排除”表述：允许枚举现有有限 `FlakySection` 的具体 URL，但仍禁止模板、通配符和前缀授权。不因此开放任意 `/pages/*`、filters、全任务 freshness、Cost 或 Utilization。

本轮执行完整实现、GPT‑6.2 Astra change review 与独立验证，通过后提配套 PR，不合并或部署。正式 Key 及有效期在部署前确认和生成，现在不创建正式 Secret、不激活调用方配置。
