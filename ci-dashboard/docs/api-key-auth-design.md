# Dashboard API Key 最小设计

状态：现有 GCP 集群隔离探针及 Astra 独立证据核对已通过；用户选择“完整 Flaky 页面数据”，批准进入 17 个精确 GET 接口的完整实现。实现与 change review 进行中；未授权合并或上线。

范围：为 2–3 个服务端应用提供无人值守的 API 调用。本文只设计 API Key，不引入 SA、OAuth 服务或通用权限平台。

## 1. 目标与边界

- 调用方不依赖公司 Google 个人登录，也不依赖某个云平台。
- 每个应用独立凭据，只能读取明确授权的现有接口；原有查询、返回结构和参数校验不变。
- Dashboard 浏览器登录、公司身份验证及 Resource Utilization 的邮箱权限保持不变。
- 没有 Key、Key 无效或权限不足时，在路由执行、参数校验和 SQL 之前拒绝。直连 Service/Pod 不能跳过检查。
- 不做管理 UI、数据库表、发 Token 服务、SDK、业务 API 副本、动态权限引擎或写接口。

**授权粒度是完整接口，不是行级数据权限。** 获准调用某个接口，就可以在该接口原有参数范围内查询数据；若某调用方只能看某个团队/项目，必须另行设计，不能靠“调用方承诺不传其他参数”实现隔离。

## 2. 已核实的现状

| 位置 | 事实与影响 |
| --- | --- |
| `src/ci_dashboard/api/auth.py` | `CompanyIdentityMiddleware` 在业务路由前验证 `X-CI-Dashboard-ID-Token`；只接受公司 Google 用户，忽略普通 Authorization/API Key。仅精确 GET/HEAD 健康探针免认证。 |
| `src/ci_dashboard/api/main.py` | 全应用使用上述中间件；`readyz()` 检查 Google 认证配置和 DB。前端与 API 共用进程。 |
| `src/ci_dashboard/api/routes/utilization.py` | 依赖 `request.state.verified_company_email` 和邮箱白名单；不能给机器伪造员工邮箱。 |
| `charts/ci-dashboard/templates/deployment.yaml` | 已支持 `env.valueFrom.secretKeyRef`，不需要新增 chart 能力或 Secret Manager SDK。 |
| `ee-ops/apps/gcp/ci-dashboard/security-policy.yaml` | OIDC 绑定现有 Dashboard 和 flaky-read HTTPRoute，向后端转发 Google ID Token；浏览器路径为 `/dashboard/`。 |
| `ee-ops/apps/gcp/ci-dashboard/external-secret.yaml` | 已有 Secret Manager → ExternalSecret → Kubernetes Secret 模式。 |

部署依据取自本地 `ee-ops` 的 `ordinary-aws-refresh-20261204` worktree（`3c5ea37b`），不是较旧的主 checkout；声明的 Envoy Gateway 及单独管理的 CRD 都是 v1.9.3。本文没有核实线上 Flux 收敛、实际安装版本或网关行为。

## 3. 方案：新机器入口，认证只新增在现有后端

### 3.1 两个入口，共用一个应用

| 入口 | 认证 | 后端 |
| --- | --- | --- |
| 现有 `https://prow.tidb.net/dashboard/...` | 原有 Envoy OIDC + 后端 Google Token 校验 | 原有 Dashboard Service |
| 新 `https://prow.tidb.net/dashboard-api/v1/...` | 后端 API Key 校验；无 Google 重定向 | 同一个 Service、同一个业务路由 |

在 `ee-ops` 新增两个机器 HTTPRoute：`ci-dashboard-machine-api` 承载 8 个直接 flaky API，`ci-dashboard-machine-flaky-pages` 承载 9 个 JSON 聚合/分段 API。仅因 HTTPRoute CRD 每个资源最多 16 条 rules，17 个不同的精确重写不能放在一个合法资源里；此拆分不改变接口、身份、hostname、Gateway 或 Service。

每个接口使用 **Exact 路径 + GET 方法**匹配，外部路径精确重写到对应的 `/api/v1/...`；例如 `/dashboard-api/v1/pages/flaky/chart_sections` → `/api/v1/pages/flaky/chart_sections`。保留 query string。不是 `/dashboard/` 下的子路径，不与现有 flaky-read 路由重叠。不添加 catch-all、POST、HEAD 或 OPTIONS 匹配。

新 route 不绑定现有 OIDC/CSRF SecurityPolicy，不配置 `passThroughAuthHeader`，不复制现有 flaky-read 的自动重试。复用既有 HTTPS 入口和 Service。现有 Google route/policy 不变。静态配置已确认上游 GKE Gateway 的 `prow.tidb.net` `/` catch-all 会转发到 Envoy，相关配置未发现 Gateway 级 SecurityPolicy；有效数据平面是否符合配置仍需隔离探针验证。

这是对 `ee-ops/docs/gcp-gateway-auth.md` 中“Gateway 认证、机器使用 JWT”原则的**局部例外提案**，需 API 与 Gateway 负责人批准，并在该文档明确记录后端 API Key 是完整认证/授权边界，而不是匿名公开接口。新 route 必须携带仓库要求的 `authz.pingcap.net/exempt` 注解，理由为“backend independently verifies per-client API keys and exact GET permissions; no anonymous application access”。注解只声明控制所在位置，不能代替后端验证，也不能为通过 CI 把路由标记为无认证的公共白名单。

**不在 Envoy 再维护一份 API Key 白名单。** 当前后端本来就需要验证身份；把校验集中在那里可以只保存哈希，覆盖直连请求，避免网关存原始 Key、后端存哈希的双份配置及同步问题。Envoy 原生 API Key + OIDC 也不是直接的二选一认证。

新 route 只负责路由，不是身份信任边界。客户端自报的应用 ID、源 IP、Host、转发头和请求来自集群内，都不构成授权。

### 3.2 后端最小改动

在现有 `auth.py` 中增加小型 API Key 配置解析/校验函数和一个中间件分支，不重构 Google verifier，不改业务 handler，不新增认证服务。

生产请求处理顺序：

1. 原有精确 GET/HEAD 健康探针行为不变。
2. 存在 `X-CI-Dashboard-API-Key` 请求头时，进入 API Key 分支；头重复、空值、含空白/逗号或不符合格式均返回 401。不接受 URL 参数、Cookie 或其他头里的 Key。
3. 校验 Key；配置损坏返回 503，未知/过期 Key 返回 401。**失败不回退 Google 身份**，即使同时携带合法 Google Token。
4. 已验证 Key 只允许 `GET` 和其记录中的精确 `allowed_paths`；其他路径/方法返回 403。不得通过前缀、子串或外部转发头判定权限。对规范化歧义路径不授权；授权判断与实际路由使用同一 ASGI path，测试编码斜杠、重复斜杠、点段及末尾斜杠的差异，不能将拒绝的路径重定向为已授权路径。
5. 写入 `request.state.api_client_id`，并明确保持 `verified_company_email=None`。随后执行原有路由、参数校验和查询。
6. 没有 API Key 头时，完全走现有 Google 分支，不把机器入口做成匿名豁免。无凭据的机器请求在后端得到 401，而不是 Google 302。

Key 可用于批准的内部 `/api/v1/...` 路径；后端不依赖请求是否经过新 route。现有外部浏览器入口仍先经过 OIDC，单独携带 Key 不承诺能在旧入口免登录。

**第一版硬性排除 `/api/v1/utilization` 及其所有子路径**，不能通过 Secret 给它授权。该模块现有邮箱检查保持不动；将来若要开放，需另行批准机器权限语义。前端 HTML 页面、静态资源、OpenAPI/docs、未知路由和写操作同样不能通过 Key 获权。`/api/v1/pages/flaky` 及有限分段是明确批准的 JSON 业务接口，不属于上述前端页面排除项；不因此开放其他 `/pages/*`。

## 4. 凭据和配置

### 4.1 一个配置，不建数据库

新增环境变量 `CI_DASHBOARD_API_CLIENTS_JSON`。它只提供给 app Deployment，不注入 jobs。格式如下（占位符示意，不可直接部署）：

```json
[
  {
    "client_id": "flaky",
    "allowed_paths": ["/api/v1/flaky/trend"],
    "keys": [
      {
        "sha256": "<64 lowercase hex characters>",
        "expires_at": "<RFC3339 UTC time ending in Z>"
      }
    ]
  }
]
```

- 每个应用一条记录，`client_id` 唯一，符合 `[a-z0-9][a-z0-9_-]{0,63}`，仅作受控审计标识；Key 命中哪条记录，身份和权限就来自哪条记录。
- `allowed_paths` 必须是后端 `API_KEY_ALLOWED_PATHS` 中 17 个已批准 Flaky GET 路径的具体子集；清单见 [探针报告](api-key-auth-probe.md#6-首批权限范围)。有限 `FlakySection` 仅允许逐一列出的具体 URL，不允许模板或任意参数化路由。无通配符、query string 或额外行级限制语法；Cost、Utilization、filters、freshness 和其他页面接口不在范围内。新增接口需要源代码审查，而不是只改 Secret。
- 每个应用通常一把 Key，轮换时最多两把；哈希在全部应用间唯一。每把 Key 必须有 UTC 到期时间，当前时间达到该值即失效，无需等重启。
- 原始 Key 使用标准库 CSPRNG 生成 32 字节，编码为不带 padding 的 base64url（43 个字符）。服务端对收到的原始字符串算 SHA-256，使用标准库常量时间比较匹配已配置摘要；不自创签名协议，不做低熵人类密码。
- 在进程内一次解析缓存，不逐请求访问 Secret Manager/文件/数据库；每次请求重新检查到期时间。请求头大小严格限制为上述固定格式。
- 配置不在环境中时，API Key 功能关闭，收到 Key 返回 401；空数组表示撤销所有应用。配置存在却为空字符串、JSON 损坏、字段类型/必填项/UTC 时间不合法、重复 client/hash、空权限或禁用路径均 fail closed；未知字段也拒绝，不能静默放宽。
- **不改共享 `readyz()`**：仍只检查原有 Google 配置和 DB。API Key 配置损坏仅使 Key 分支返回 503，并每进程记录一次不含值的配置错误，不把机器凭据错误扩散成浏览器 Dashboard 的 readiness 故障。配置解析结果/错误在进程内缓存，Google 分支不读取它；发布及每次轮换必须用实际 Key 请求检查配置，不能只看 readiness。原有 liveness 不变。
- 生产入口不读取 `CI_DASHBOARD_AUTH_DISABLED`，不存在环境开关豁免。本地 `make api` 使用不打入镜像的独立 loopback 开发入口，仅省略浏览器身份；显式 API Key 请求仍校验原有权限。安全回归测试使用生产中间件。

### 4.2 Secret Manager 分工

- API owner 生成凭据，把**原始 Key**分别存入调用方获准读取的 Secret Manager Secret；调用方只获得自己的 Secret 读取权限。可沿用调用方现有 Secret 管理，不强制特定云 SDK。
- API owner 将所有应用的**哈希、到期时间和接口权限**放进一个服务端配置 Secret。原始 Key 不注入 Dashboard，也不进入 Git、工单、聊天或命令输出。
- 在 `ee-ops` 添加独立 ExternalSecret `ci-dashboard-api-clients`，用现有 `ee-gcp-sm` 同步服务端配置 Secret `ci-dashboard-api-clients`，其中 `clients.json` 键以必需的 `secretKeyRef` 注入上述环境变量。不要混入 OAuth Secret，也不复用 DB 凭据 Secret。缺少 Kubernetes Secret/键会阻止新 Pod 启动，部署前必须确认同步完成。
- 调用方负责自己的安全加载和请求头接入；只允许服务端持有凭据，不配置浏览器跨域调用/CORS。

## 5. 轮换、撤销与错误行为

### 5.1 手工操作足够

1. 新增：确认应用负责人和接口清单，生成 Key，写入调用方 Secret 与服务端哈希配置；确认 ExternalSecret 同步到指定配置版本，再滚动更新 app 并验证各副本使用新配置，最后交付调用。
2. 轮换：暂时保留同一应用的新旧两把 Key；同步配置并完成滚动更新，调用方切换并验证成功后删除旧哈希，再同步、滚动更新及验证。
3. 撤销/泄露：删除对应哈希（或整条应用记录），强制同步 ExternalSecret，确认 Kubernetes Secret 已更新，再替换**所有旧 app Pod**。在所有可接流量副本采用新配置、旧凭据实测拒绝之前，不能宣布撤销完成。

**Secret 改动不会热更新进程环境。** 生效时间包含同步及滚动更新，存在旧副本继续接受旧 Key 的窗口。复用现有凭据轮换约定：对 `apps/ci-dashboard-api-clients` ExternalSecret 写入 `force-sync` 注解，确认投影的是目标版本，再对 `apps/ci-dashboard` Deployment 执行 `rollout restart` 和 `rollout status`；不能只更新 Secret。确认版本只查看非敏感同步/资源元数据，不打印 Secret 内容。

泄露时可先通过经授权的 GitOps 移除 **`ci-dashboard-machine-api` 和 `ci-dashboard-machine-flaky-pages` 两个机器 HTTPRoute** 并 reconcile，确认数据平面两者均停止转发，再完成全副本撤销；只移除一个仍会留下另一组 API。这不是即时开关，手工删 route 会被 Flux 恢复，不能当作持久止血。移除两个 route 也不撤销内部直连权限，因此仍必须完成后端更新与旧 Key 拒绝验证。具体同步、重启与路由操作遵循配套 `ee-ops/docs/credential-rotation/dashboard-api-key.md`，需部署授权。

应用负责人管理到期日和手工轮换；第一版不做自动轮换、到期提醒或即时撤销服务。允许期限由负责人在发放前确定，不给永久 Key 默认值。

### 5.2 对外及审计

| 情况 | 结果 |
| --- | --- |
| 匹配机器 route，无凭据/假 Key/过期/重复或异常 Key 头 | 401，且不查业务 DB |
| Key 有效但接口或方法未授权（包括直连请求） | 403，且不查业务 DB |
| 机器 route 之外的路径/方法 | 不由该 route 提供服务；不得要求所有此类公网请求都返回 403 |
| API Key 配置损坏 | 仅 Key 分支 503，不放行；Google 分支和共享 readiness 不依赖它。必需 Secret 缺失导致 Pod 无法启动是另一个部署故障 |
| Key 有效且获权 | 原有业务响应及原有参数错误；认证成功不保证业务查询成功 |

所有 API Key 分支响应（成功、业务错误、401/403/503）统一设置精确值 `Cache-Control: private, no-store`，不能因没有 Google verifier 而漏掉缓存限制。现有 Google 分支行为不变（业务 API 为 `private, no-store`，中间件拒绝响应目前为 `no-store`）。

增加一条最小结构化认证审计记录：`auth_type=api_key`、验证后 `client_id`（失败时不猜身份）、方法、无 query 的路径、认证结果/拒绝原因。不要记录原始 Key、摘要、全部请求头、Google Token 或敏感 query；未知路径用固定占位值，不回显攻击者输入。使用标准日志 Filter 从 Uvicorn access log 中移除 query，保留方法/路径/状态，不靠关闭 access log 的测试掩盖真实行为。不建专用审计数据库或指标系统。上线前仍需核对网关/LB 日志不采集该凭据头或敏感 query。

### 5.3 容量边界

首批仅面向已知低频内部应用，调用约定为每应用最多一个在途请求、定时拉取间隔不短于一分钟；失败采用退避，不自动并发重试。复用现有日期/参数上限、连接池及 DB 超时，不取消它们，也不在新 route 自动重试昂贵查询。

这不是服务端强制限流。第一版不引入分布式限流存储或新的限流组件，接受持有合法 Key 的异常调用方可能影响共享 Dashboard 容量的风险；该取舍需要负责人明确批准。下面的探针只证明认证链路，不证明容量或抗滥用能力。如果不能接受这个边界，应在批准前调整为服务端限流设计，而不是上线后再补。

## 6. 最小文件范围

| 仓库/文件 | 必要修改 |
| --- | --- |
| `ee-apps/ci-dashboard/src/ci_dashboard/api/auth.py` | 配置解析、Key 验证、精确授权、中间件分支和缓存/审计处理。 |
| `ee-apps/ci-dashboard/src/ci_dashboard/api/main.py` | 复用 `configure_logging` 初始化 API 日志，并用标准 Filter 移除 Uvicorn access log 的 query，让真实进程输出脱敏审计及访问元数据；不改 readiness 或路由。 |
| `ee-apps/ci-dashboard/tests/api/test_auth.py`、`tests/test_api_main.py` | 扩展既有真实 app 认证/探针测试，覆盖新分支及 Google 回归。 |
| `ee-apps/ci-dashboard/docs/backend-auth.md`、`README.md` | 实现时更新“仅公司用户”契约、调用示例和轮换说明，避免旧文档误导。 |
| `ee-ops/apps/gcp/ci-dashboard/` | 新机器 HTTPRoute（含经过审查的后端认证边界 exempt 注解）、配置 ExternalSecret、release 中 app 环境项、kustomization 注册。 |
| `ee-ops/scripts/check_ci_dashboard_auth_config.sh` | 扩展现有静态防护：核对新 route 的 Exact GET/重写/边界注解、原有 Google policy 不变、配置环境变量只引用指定 Secret 键，以及新资源已注册。 |
| `ee-ops/docs/gcp-gateway-auth.md`、`docs/external-secrets-scope.md` | 记录上述局部策略例外和入口认证矩阵；用既有 ESO inventory 脚本更新生成的 Secret 范围清单。 |
| `ee-ops/docs/credential-rotation/` | 按既有目录约定补充 API Key 的来源、读取方、轮换和撤销说明并注册索引，复用本文 §5，不建新运维系统。 |

不改 SQL、前端、查询模块、Utilization 权限、共享 Gateway 配置、chart 模板或现有 OIDC policy；如实测证明必须修改这些边界，返回设计确认，不静默扩大范围。

## 7. 验收、探针与发布

### 7.1 本地认证回归（实现后执行，不是本文已执行）

- 合法 Key + 获准 GET：进入既有业务路由，响应/参数错误不变；两个应用不能借用对方的 Key 身份或权限。
- 无 Key、假 Key、到期边界、重复/畸形/超长头、仅 query/cookie 中携带 Key：401，不执行路由/SQL；错误 Key + 合法 Google Token 不回退。原有探针豁免除外。
- 合法 Key + 未授权路径/方法、docs/前端、Utilization、编码/重定向边界：不得获得数据；不执行受保护 handler/SQL。
- 不信任自报 client/email/转发头；机器身份不能触发 Utilization 邮箱白名单。
- 环境缺省、空数组、损坏配置、重复 client/hash、非法 client ID/路径/日期、轮换双 Key 和移除旧 Key 后新进程行为；Key 配置损坏时 Key 请求 503，但合法 Google 请求和共享 readiness 不因它失败。
- API Key 所有响应分支的缓存头及日志脱敏；直连 Service/Pod 的认证行为与网关后的行为一致。
- 原有 Google 用户、外部用户拒绝、配置失败、证书缓存及探针测试保持通过；本地开发模式不构成生产验收。

### 7.2 最小有界探针（需另行批准）

先批准本设计和探针范围，再做完整实现。探针使用 throwaway Key 和一个明确允许的固定非敏感响应路由，在私有隔离 canary 中验证同版本 Gateway 的新 route 不触发 OIDC、请求头与路径重写/query 保留正确、后端无 Key/假 Key 拒绝；在同一隔离网关上复制浏览器 OIDC 策略，验证浏览器入口无会话仍重定向 Google。不可暴露真实业务 handler，不读取真实业务数据，不修改/调用现有生产 route。

探针环境访问、canary/route 创建权限及一次不超过 30 分钟的实验窗口均须明确批准；使用新的本地哈希校验小切片，不提前实现完整权限/运维功能。记录镜像、Gateway/CRD 版本、脱敏的命令/状态码和配置版本，不保存 Key。**如果不能提供隔离 canary，则报告无法验证，不用本地 mock 替代网关证据。**

验收只判断：机器合法 Key 得到固定响应且不重定向；无/假 Key 得到 401；路径/query 与发送值符合预期；浏览器入口仍要求 OIDC；无凭据直连 canary 不得到数据。总计不超过 20 次 HTTP 请求、不做自动重试。探针不访问业务 DB，不称为容量测试。探针结果需负责人批准后才进入完整实现；生产真实数据、负载或 Google 真实登录验证另行授权。

### 7.3 完整实现后的上线顺序

1. 保持两个机器 route 均未注册/开放；先使独立 ExternalSecret 投影实际 provider 配置并确认目标版本，再发布兼容后端和必需环境项。只测 readiness 不够，需核对所有副本 Google 正常访问、合法 Key、拒绝路径和无凭据直连；完整顺序以配套 ops runbook 为准。
2. 上述测试通过后再单独授权开启两个只包含批准接口的 route，分别核对 Accepted/ResolvedRefs、有效数据平面策略和端到端 401/成功/无重定向行为；确认既有浏览器 OIDC/CSRF 未改变。
3. 先交付一个调用方，再交付其余调用方；核对日志无凭据及调用方遵守批准的频率/在途约定。低频试用不作为容量证明；服务端不强制约定的剩余风险按 §5.3 批准处理。
4. 回滚先通过 GitOps 移除上述两个机器 route，并确认两者在数据平面均已消失，再回到不支持 API Key 但仍强制 Google 身份的后端；不能恢复到曾允许匿名直连的旧版本，不能设置 `CI_DASHBOARD_AUTH_DISABLED=true`。回滚会中断机器调用，不影响预期 Google 用户授权。

## 8. 实现范围与部署门槛

1. 已确认调用方为 `flaky`，按用户选择开放完整 Flaky 数据的 17 个精确 GET JSON 端点；不含 Cost、Utilization、其他页面或写操作。
2. 发放期限、Secret 的管理/读取职责和实际负责人在部署前记录；手工同步/全副本更新才能撤销的窗口不可省略。
3. 本设计第一版不做服务端强制限流；部署时核对调用方遵守已展示的低频/在途约定，不能把它描述为强制保护或容量证明。
4. 隔离探针及其独立证据核对已经完成；Gateway 配套 PR 保留明确的后端认证局部例外，并经相应代码审查。实际凭据/镜像准备、生产激活与上线仍需分别授权。

设计编写阶段的授权仅为“编写设计并做 design review”。后续执行批准与验证状态如下；未知的实际调用方/接口清单不能由实现者猜测。

### 执行批准记录

- 用户后续明确要求按本文最小化实现，以 GPT‑6.2 Astra 做 change review 和验证，通过后提 PR；不包含合并或上线授权。
- 该批准覆盖已展示的技术方案，不构成对尚未执行的探针结果的批准。按 §7.2，仍先执行获准隔离探针，再提交证据获得完整实现批准。
- 首次前置检查时本机 Docker daemon 未运行，尚无获准隔离环境；后续用户明确授权直接使用现有 GCP 集群测试，调用方只有 `flaky`，正式 Key 在部署前生成。
- 已在现有 GCP 集群执行临时隔离探针：11 项请求检查通过，原有生产路由/policy spec 不变，临时 namespace 与独立数据平面均已清理。详见 [探针证据与首批权限提案](api-key-auth-probe.md)。
- 向用户提交探针通过结果及 8 个直接 API / 9 个 JSON 聚合与分段的选择后，用户明确回复“完整 Flaky 页面数据”。本轮据此进入 8+9 共 17 个精确 GET 路径的完整实现；不继承 UI 的 filters、全任务 freshness、Cost 或 Utilization 权限。
- 实现时发现 HTTPRoute 最多 16 条 rules，按最小合法配置拆为 8+9 两个机器 route；这是保持批准的 17 个端点语义不变的 CRD 兼容修正，不宣称用户另行批准了新的业务范围。
- `ee-apps.api` 分支 `api` 已 fast-forward 至上游 `d428991d`；相关 Dashboard 源码未变。配套 `ee-ops` worktree 为 `~/workspace/worktrees/ee-ops/dashboard-api-key`，基线 `7697c77c`。后端、既有真实 app 测试及配套 GitOps 修改进行中，使用本机 SQLite/隔离测试数据，不访问真实业务数据。
- 正式 Key/有效期与 Secret 在部署前准备；本轮不创建正式凭据，不发布 Dashboard、不合并 PR。完成后由 GPT‑6.2 Astra 对冻结源码独立 change review 和执行验证，PASS 后才提交 PR。

## 参考

- [现有后端认证契约](backend-auth.md)
- [Envoy Gateway v1.9 API Key](https://gateway.envoyproxy.io/v1.9/tasks/security/apikey-auth/)
- [v1.9.3 API Key 配置字段](https://github.com/envoyproxy/gateway/blob/v1.9.3/api/v1alpha1/api_key_auth_types.go)
- [v1.9.3 OIDC pass-through 的 JWT 约束](https://github.com/envoyproxy/gateway/blob/v1.9.3/internal/gatewayapi/securitypolicy.go#L884-L925)
