# Dashboard API Key Design Review

## 结论

**PASS（仅设计文档审查）**。两路初审、一次修订和独立复核后，无遗留文档缺陷。这不等于负责人批准设计取舍，也不是实现、探针或部署授权。

受审文档：[API Key 最小设计](api-key-auth-design.md)，192 行；SHA-256：

```text
adc50fdb29352c3527a09bc4a243407fddeb02eea3434029ab62b2dd9212ec5e
```

基线：`ee-apps` HEAD `34ca9a8b0ec5f26062faafca90144ad9ba51873c`，设计为未提交的新文件。部署契约对照 `ee-ops` worktree `ordinary-aws-refresh-20261204`，HEAD `3c5ea37bb91f5315eba098830182e77a88b17374`；不是线上状态证明。

## 审查方式

- 两个全新 DeepSeek 会话分别检查认证/授权正确性，以及运维可执行性/最小改动；均只读，以实际代码、部署文件和仓库检查脚本为依据。
- 作者去重、核实发现后修订设计。
- DeepSeek 最终复核因 `402 insufficient_balance_error` 失败，**没有产出复核结论**。改由全新、独立的 Codex 会话复核全文、逐项确认修正并查漏，未继承作者对话。
- 独立复核确认全部 9 项修正，无新增实质问题。最终 PASS 来自独立替代复核，不能表述为 DeepSeek 最终 PASS。

## 发现与修正

| # | 问题 | 修订结果 |
| --- | --- | --- |
| 1 | 新 route 无 SecurityPolicy，会触发认证覆盖 CI；与现有 Gateway 认证原则存在例外 | 明确 API/Gateway 负责人批准、route 上的 reviewed exempt 声明及规范文档更新；不是匿名放行。 |
| 2 | 最小文件范围遗漏 ESO 清单、认证矩阵及凭据运维文档 | 纳入既有 inventory 生成流程和轮换目录，避免 CI 失败与契约漂移。 |
| 3 | Key 配置错误若导致共享 readiness 失败，会影响浏览器 Dashboard | 不修改共享 readiness，不读取 Key 配置的 Google 分支保持独立；Key 分支 fail closed，轮换必须实测。单独披露必需 Secret 缺失导致 Pod 启动失败。 |
| 4 | 十几次请求不能证明容量，且探针范围混入业务 DB | 探针收紧为不超过 20 次请求、30 分钟、固定非敏感响应的认证验证；无强制限流是需批准的剩余风险，不声称容量安全。 |
| 5 | Secret 更新/路由删除的生效机制不够具体 | 复用 ESO force-sync、确认同步、Deployment rollout restart/status；GitOps reconcile 才是持久移除 route，且不替代直连权限撤销。 |
| 6 | 上游路径转发静态事实与线上未知项混淆 | 明确已有 GKE catch-all；实际数据平面收敛仍需批准后的隔离验证。 |
| 7 | 新入口/Secret 配置缺少现有防护脚本的约束 | 扩展现有 `check_ci_dashboard_auth_config.sh`，不建立新检查平台。 |
| 8 | 新分支缓存头沿用关系含糊 | 所有 API Key 分支精确要求 `private, no-store`，不顺手改变 Google 分支。 |
| 9 | 审计 client ID 未规定格式 | 限制为唯一的 1–64 字符受控标识，非法配置 fail closed。 |

上述修正均经独立复核确认在受审文档中存在；不是对尚未实现代码的通过结论。

## Independent Verification

**独立检查：PASS；运行时测试：NOT_APPLICABLE；覆盖率：not measured（纯文档变更）。**

独立审查者实际执行并报告成功：

- 对两个仓库执行 `git rev-parse HEAD` / `git status --short`，确认上述基线、设计的新文件状态，以及对照的 `ee-ops` worktree 干净。
- `git diff --check`，退出码 0；该命令本身不覆盖 untracked 文件。
- 独立 Python 标准库检查，退出码 0：受审文件哈希/行数、文件结尾、尾随空白、代码围栏、相对链接、JSON 示例语法。占位符示例不被当作可部署配置。
- 本地 SecurityPolicy 静态目标扫描，退出码 0：相关目录九个字面策略均指向 HTTPRoute；不是 rendered/live inventory。
- 结束时重新计算文件 SHA-256，退出码 0，与受审版本一致。

独立阅读核对了现有 `auth.py`、`main.py`、Utilization 权限、认证测试断言、chart 环境变量/探针，以及 `ee-ops` 的路由、OIDC、ExternalSecret、认证/CSRF/ESO CI 防护和凭据轮换约定。未运行未来实现测试，未访问凭据或服务。

作者另运行文档检查脚本和 `git diff --check`，均通过；这些结果仅为补充，不冒充独立检查。

本次执行证据存于本机 `~/workspace/worktrees/ee-apps/_artifacts/dashboard-api-key-design/`：`review-auth.md`、`review-ops.md`、`fix-report.md`、`verify.err`、`independent-verification.md`、`document-checks-latest.json`。独立复核会话 ID：`01a2590a-e8c9-70eb-8a2e-e76f98320b99`。临时审查产物不加入仓库。

## 保留的批准门槛

设计文档 §8 列出的接口/数据范围、有效期与 Secret 职责、撤销窗口、无服务端强制限流的风险、Gateway 策略局部例外及隔离探针权限，仍需负责人批准。之后先执行批准的最小探针，提交证据并获得完整实现批准；Secret 创建、发布与生产验证分别授权。

没有修改产品代码、查询、数据库、前端、Helm chart 或 `ee-ops`；没有生成真实 Key、创建 Secret、提交或部署。
