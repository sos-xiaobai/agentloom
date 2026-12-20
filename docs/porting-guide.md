# 移植与生产化指南：从单机控制面到公司内部 Agent 平台

> 面向：平台架构师、Agent/工具平台工程师、安全与合规评审、运维。  
> 配套阅读：`docs/contracts.md`（接口冻结契约）、`docs/workflow-spec.md`（DSL）、`docs/authoring-playbook.md`（任务拆解与工作流编写）、`docs/context-integrity.md`（证据与抗幻觉机制）。  
> 诚实口径：本文中的“参考实现现状”严格对应 v0.1.0 单机参考实现；OIDC、RBAC、K8s、PostgreSQL、消息队列、OpenTelemetry、Vault、沙箱等**均未在参考实现中实现**，属于本文的移植/生产化建议。

## 1. 定位：参考实现是单机控制面

参考实现（本仓库）是一个可运行、可审计、可干预的**单机**多智能体工作流控制面，用来验证协议、DSL、证据账本、循环图与人工 gate 的设计：

| 维度 | 参考实现现状 |
|---|---|
| 运行时 | Python 3.11，标准库 + PyYAML；单进程；每 run 由后台线程/调度循环驱动，fork 分支并发受 `max_parallel` 限制 |
| 存储 | SQLite（WAL）+ 本地 `data_dir/artifacts/`；事件追加 + 快照事务 |
| 接入 | HTTP/SSE（`ThreadingHTTPServer`）；对宿主 Agent 的 stdio MCP server（`loom_*`）；OpenAI-compatible 与 `module` 两种 Provider；stdio MCP 工具子进程 |
| 认证 | 可选共享 Bearer token（`server.auth_token_env`）；无用户身份、无 RBAC、无多租户 |
| UI | 零构建静态控制台（`web/`），同源提供，无 CDN；无 SSO |
| 调度/恢复 | 单进程线程；重启时把未终态 run 标记为 `blocked` + `engine_restart`，人工 `/retry`；semantics 为 at-least-once |
| 可观测 | 事件日志、SSE、attempt manifest、usage；无 OTel/Prometheus、无告警 |
| 可扩展点 | `AgentProvider`、`CapabilityRegistry`、DSL/skills/workflows 目录、HTTP API；存储与调度没有独立接口 |
| 不提供 | 任意代码节点、二进制工件、子工作流、动态扩权、内置 LLM、MCP 沙箱/出网控制 |

**必须保持不变的协议层**（移植时不要重写语义）：工作流显式图与 outcome 转移；事件日志为事实源；`ContextPacket` 构造与事实分级；claim/evidence 账本与 verifier 权限分离；预算/无进展护栏；human gate 与 steer/retry 语义；`/api/v1` 与 `loom_*` 工具契约。

**三个迁移边界**：① 单机到多副本（调度、队列、租约、幂等）；② 信任边界（OIDC/RBAC、沙箱、出网、密钥、审计）；③ 数据边界（PostgreSQL/对象存储、保留与驻留）。参考实现可作为 PoC 与协议基线，不应直接作为生产高可用系统对外承诺。

## 2. 最小接入路径：两个适配点 + 一个宿主入口

目标：不改引擎、不改 DSL，把公司内部 LLM/Agent 平台与已有 MCP/Skill 源接进来，让宿主 Agent 通过 MCP 调用。整体链路：

```text
宿主 Agent（DSH/内部超级协作 Agent）
   │  stdio MCP：loom_* 工具
   ▼
python -m agentloom mcp  ──HTTP/SSE──▶  agentloom serve（单机控制面）
                                            ├─ Provider ──▶ 内部 LLM / Agent 网关
                                            ├─ CapabilityRegistry ──▶ MCP stdio / 内部 MCP 网关
                                            ├─ SQLite + artifacts
                                            └─ Web 控制台
```

### 2.1 适配点一：AgentProvider（内部 LLM/Agent API）

契约：`agentloom/contracts.py` 的 `AgentRequest` / `AgentResult` / `AgentProvider`。Provider 只需实现 `complete(request) -> AgentResult | dict`，必须是**无状态**的：不跨 attempt 保存对话历史；上下文只来自 `request`。`name` 属性与配置键一致。用 `providers.<name>.type: module` + `module` + `class` 加载，或用 `openai_compatible` 指向内部 OpenAI 兼容网关。

`AgentRequest` 已经包含：`system_prompt`、`user_prompt`、`context`（结构化 ContextPacket）、`tools`（按本节点 `capabilities` 过滤）、`output_schema`、`guidance`、`last_error`、`cancel_event`、`deadline_monotonic`、`call_capability`、`emit`、`prior_tool_results`。**不要重新拼上下文**：`system_prompt`/`user_prompt` 已经包含规则、事实、证据、引导与输出协议；`request.context` 可用于适配偏好结构化输入的内部 API，但不要绕过它自行读取历史。

```python
# myplatform/loom_provider.py —— 最小可用 Provider 骨架
from __future__ import annotations

import json
import time

from agentloom.errors import ProviderError

from myplatform.gateway import GatewayClient, GatewayCancelled, GatewayTimeout

SYSTEM_ENVELOPE_HINT = (
    "只输出一个 JSON 对象，字段：outcome, summary, data, claims, claim_verdicts, "
    "artifacts, open_questions, state_patch, usage。不要输出 Markdown 代码围栏或额外解释。"
)


class InternalAgentProvider:
    name = "internal"

    def __init__(self) -> None:
        # 凭据从环境/Vault 注入，不写进 agentloom.yaml；网关负责模型路由、配额与审计
        self.gw = GatewayClient.from_env()

    def complete(self, request) -> dict:
        messages = [
            {"role": "system", "content": request.system_prompt + "\n\n" + SYSTEM_ENVELOPE_HINT},
            {"role": "user", "content": request.user_prompt},
        ]
        # request.tools 是已按 capabilities 白名单过滤的工具描述；建立内部名 -> capability_id 映射
        tool_specs, name_to_cap = self._build_tools(request.tools)
        allowed = set(name_to_cap.values())
        usage = {"input_tokens": 0, "output_tokens": 0}

        for _round in range(8):  # tool-calling 循环上限，与 OpenAI-compatible 适配器一致
            self._check_cancel(request)
            try:
                resp = self.gw.chat(
                    messages=messages,
                    tools=tool_specs or None,
                    response_format={"type": "json_object"},  # 内部 API 不支持时退化为提示+解析
                    timeout=self._remaining(request),
                )
            except (GatewayCancelled, GatewayTimeout) as exc:
                raise ProviderError(f"internal gateway: {exc}") from exc  # 可重试

            usage["input_tokens"] += resp.usage.input_tokens
            usage["output_tokens"] += resp.usage.output_tokens

            if resp.tool_calls:
                messages.append({"role": "assistant", "content": None, "tool_calls": resp.raw_tool_calls})
                for call in resp.tool_calls:
                    cap_id = name_to_cap.get(call.name)
                    if cap_id is None or cap_id not in allowed:
                        payload = {"is_error": True, "error": f"capability not allowed: {call.name}"}
                    else:
                        try:
                            # 由引擎执行白名单校验、落盘 artifacts、记账、发 capability.called 事件
                            payload = request.call_capability(cap_id, call.arguments)
                        except Exception as exc:  # 工具失败绝不伪造成功
                            payload = {"is_error": True, "error": str(exc)[:500]}
                    request.emit("tool.called", {"capability": cap_id, "ok": not payload.get("is_error")})
                    messages.append({"role": "tool", "tool_call_id": call.id,
                                     "content": json.dumps(payload, ensure_ascii=False)})
                continue

            # 最终回答：只接受一个 JSON 信封；解析失败抛可重试 ProviderError，
            # 引擎会把错误写进下一次 request.last_error，并按 max_attempts/backoff_s 重试
            try:
                envelope = json.loads(self._strip_code_fence(resp.text))
            except (json.JSONDecodeError, TypeError) as exc:
                raise ProviderError(
                    f"输出不是合法 JSON（{exc}）。请只输出一个 JSON 对象，严格按信封协议。"
                ) from exc
            if not isinstance(envelope, dict):
                raise ProviderError("输出必须是 JSON 对象（信封），不能是数组或字符串。")
            envelope["usage"] = usage  # 累计所有 tool-calling 轮次；内部 API 无 usage 时不要瞎填
            return envelope

        raise ProviderError("tool-calling 超过 8 轮，请在证据足够时输出最终 JSON 信封。")

    @staticmethod
    def _check_cancel(request) -> None:
        if request.cancel_event.is_set():
            raise ProviderError("attempt cancelled by control plane")
        if request.deadline_monotonic is not None and time.monotonic() >= request.deadline_monotonic:
            raise ProviderError("attempt deadline exceeded")

    @staticmethod
    def _remaining(request) -> float | None:
        if request.deadline_monotonic is None:
            return None
        return max(0.1, request.deadline_monotonic - time.monotonic())

    @staticmethod
    def _strip_code_fence(text: str) -> str:
        text = (text or "").strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        return text

    @classmethod
    def _build_tools(cls, tools: list[dict]):
        # capability_id 形如 mcp:firmware/repo.read，内部函数名需清洗为 [A-Za-z0-9_-]{1,64}
        specs, mapping = [], {}
        for i, t in enumerate(tools):
            cap_id = t.get("capability_id") or t.get("id")
            if not cap_id:
                continue
            fname = f"loom_tool_{i}"  # 必须可逆映射回 cap_id；OpenAI-compatible 适配器做同样清洗
            mapping[fname] = cap_id
            specs.append({"name": fname, "description": t.get("description", ""),
                          "parameters": t.get("input_schema") or {"type": "object"}})
        return specs, mapping
```

**非 OpenAI 格式的映射要点**：

| 内部 API 形态 | 适配做法 | 注意 |
|---|---|---|
| Messages/Content Blocks（如 Anthropic 风格） | `system_prompt` → system/instruction block；`user_prompt` → user block；tool_use/tool_result 按内部块结构转换 | 不把 `context` 里未验证 claim 升格为“已知事实”；不要自行重组事实优先级 |
| 内部 Agent API（自带自主循环/工具） | 二选一：**A** 关闭内部自主工具循环，把 `request.tools` 暴露给模型，由 Provider 调 `request.call_capability`；**B** 让内部 Agent 自己用工具，但要求它把取到的原始材料作为 `artifacts` 返回 | 混合两种工具循环会重复调用与丢证据；若选 B，工具产生的工件不在本 run 账本里，需在信封 `artifacts` 中带回并由引擎落盘，否则无法引用 |
| 流式输出 / 思维链 | 只把最终答案解析为信封；思维链不写入 `summary`/`data`/`artifacts`，参考实现也没有 reasoning 字段 | 如需排障，写入内部网关的可观测系统（受权限控制），不要进入 AgentLoom 事件或最终结果 |
| usage 字段 | `input_tokens`/`output_tokens`；多轮 tool-calling 累加；只有 total 时尽量拆分，或无上报让引擎按 `ceil(len/4)` 估算 | 不要伪造精确数；成本口径应与内部计费对账 |
| 取消/超时 | 监听 `cancel_event` 与 `deadline_monotonic`；把内部取消异常映射为可重试 `ProviderError` 或尽快返回 | 引擎负责 attempt 状态；Provider 不要自行重试整个 attempt（引擎按 `max_attempts` 重试） |
| 结构化输出 | 优先内部 JSON mode / 强制工具调用返回 schema；否则在提示中给信封协议并严格解析 | 引擎负责校验 `data` 的 `output_schema`；解析失败由引擎重试并传 `last_error` |
| 工具 schema | 把 `input_schema` 转成内部 function schema；函数名清洗并保留映射 | 只暴露 `request.tools` 中的能力；不要自行增加内部工具（除非作为 `artifacts` 带回证据并说明） |

配置示例：

```yaml
default_provider: internal
providers:
  internal:
    type: module
    module: myplatform.loom_provider
    class: InternalAgentProvider
  openai_gateway:
    type: openai_compatible
    base_url: ${INTERNAL_LLM_BASE_URL}   # 是否以 /v1 结尾由配置负责
    api_key_env: INTERNAL_LLM_API_KEY
    model: ${INTERNAL_LLM_MODEL}
    timeout_s: 120
```

### 2.2 适配点二：MCP / Skill 源（CapabilityRegistry）

参考实现通过 `agentloom/capabilities.py` 的 `SkillRegistry` 与 stdio MCP client 提供能力：`mcp_servers` 配置 `command`、`cwd`、`env`、`enabled`；工具 ID 为 `mcp:<server>/<tool>`；节点用 `capabilities: ["mcp:firmware/repo.read", "mcp:firmware/*"]` 授权。**最小路径不需要写 CapabilityRegistry**：把已有 MCP server 配进 `mcp_servers`，或写一个薄的 stdio MCP shim 包装内部工具网关（工具描述从网关拉取，`tools/call` 转发并返回 `content`/`structuredContent` 与工件正文）。

若已有内部 MCP 网关或想以库方式嵌入引擎，再实现 `CapabilityRegistry`（协议见 `contracts.py`）：`list_skills`、`get_skill`、`list_tools(allowed)`、`call_tool(capability_id, arguments)`、`catalog`、`close`。`call_tool` 必须返回 `{is_error, content, structured, artifacts}`，其中 `artifacts` 携带原始正文，由运行时落盘、分配 `artifact_id` 并记 `artifact.created`；失败必须如实返回/抛 `CapabilityError`，不得伪造成功。

```python
# myplatform/loom_capabilities.py —— 适配内部工具网关的 CapabilityRegistry 骨架
from agentloom.contracts import CapabilityRegistry  # runtime_checkable Protocol，仅作类型参考


class InternalCapabilityRegistry:
    def __init__(self, gateway, skill_registry):  # 注入内部网关与 skill 读取器
        self.gw = gateway
        self.skills = skill_registry

    # ---- Skills：保持 SKILL.md / front matter 契约（name、description、when_to_use、body） ----
    def list_skills(self):
        return self.skills.list_summaries()       # [{id, name, description, when_to_use, source, path?}]

    def get_skill(self, name):
        return self.skills.get_full(name)          # 兼容 "skill:" 前缀；找不到返回 None

    # ---- Tools：allowed 支持 "mcp:server/tool" 与 "mcp:server/*" ----
    def list_tools(self, allowed=None):
        tools = self.gw.list_tools()               # 来自内部工具目录，含 input_schema
        # 参考实现工具 ID 规范：mcp:<server>/<tool>；server 通常用 "internal" 或工具域
        return [t for t in tools if _allowed(t["id"], allowed)]

    def call_tool(self, capability_id, arguments):
        # 认证、租户、超时、审计、幂等（写工具）由内部网关负责；
        # 建议传递 run_id/节点等上下文（若网关 API 支持），便于审计关联
        try:
            r = self.gw.invoke(capability_id, arguments)
        except Exception as exc:
            # 让引擎按重试/error 路由处理；不要吞错或返回伪成功
            return {"is_error": True, "content": f"tool failed: {exc}",
                    "structured": None, "artifacts": []}
        return {
            "is_error": bool(r.is_error),
            "content": r.text,                     # 文本结果；可进入 tool 返回信封
            "structured": r.json,                  # 可选；structuredContent 可带 outcome
            "artifacts": r.artifacts,              # [{kind,title,media_type,content}] 原始正文
        }

    def catalog(self):
        return {"skills": self.skills.list_summaries(), "mcp_servers": self.gw.status(),
                "errors": self.skills.errors + self.gw.errors}

    def close(self):
        self.gw.close()
```

**必须由接入层保证的四件事**：① 工具白名单不可被 Provider 绕过（`call_tool` 再校验一次）；② 工件的原始正文随调用结果回到运行时，而不是只留一段模型摘要；③ 工具失败、超时、`isError` 原样传入，不伪造结果；④ 认证、超时、审计、写操作幂等键在网关层实现（参考实现的 stdio MCP 只是本机子进程，没有这些）。

### 2.3 宿主入口：通过 MCP 调用 `loom_*`

启动控制面（示例）：

```powershell
pip install -e .
python -m agentloom serve --config agentloom.yaml     # 单机控制面 + Web 控制台
python -m agentloom validate workflows/minimal-review.workflow.yaml   # 离线校验
python -m agentloom doctor --config agentloom.yaml    # 自检配置/Provider/skills/MCP/连通性
python -m agentloom mcp                                 # 宿主 Agent 的 stdio MCP 入口
python scripts/run_demo.py --scenario all --json        # 临时 server 跑 resolved / gate / stuck / steer / minimal（不污染 .agentloom）
```

宿主侧注册 MCP server（任何支持 stdio MCP 的宿主均可；DSH 的 MCP/Skills 机制事实见 `docs/research/dsh-patterns.md`，AgentLoom 不依赖 DSH 内部 API）：

```json
{
  "mcpServers": {
    "agentloom": {
      "command": "python",
      "args": ["-m", "agentloom", "mcp"],
      "env": {
        "AGENTLOOM_URL": "http://127.0.0.1:8765",
        "AGENTLOOM_TOKEN": "${AGENTLOOM_TOKEN}"
      }
    }
  }
}
```

工具清单以 `docs/contracts.md` §8 为准：`loom_list_workflows`、`loom_get_workflow`、`loom_validate_workflow`、`loom_save_workflow`、`loom_start_run`、`loom_list_runs`、`loom_get_run`、`loom_wait_run`、`loom_pause_run`、`loom_resume_run`、`loom_cancel_run`、`loom_steer_run`、`loom_retry_run`、`loom_decide_gate`、`loom_list_capabilities`、`loom_get_artifact`、`loom_get_run_events`。写工具返回 `structuredContent` + 文本 JSON；错误返回 `isError: true` + 错误 JSON。宿主侧编排提示词与使用模式见 §6。

**最小接入验收**：① 用一个内部 Provider 跑通 `minimal-review` 或 mock 工作流；② 工具调用返回的原文落成 artifact，claim 的 quote 能通过引擎回查；③ 宿主 Agent 通过 `loom_start_run → loom_wait_run → loom_decide_gate` 完成一次含 gate 的运行；④ `GET /runs/{id}` 中 verified / unverified / rejected 分组正确；⑤ 重启进程后未终态 run 进入 `engine_restart`，`/retry` 可继续。参考实现的这些路径已由 `scripts/run_demo.py` 与 `scripts/verify_acceptance.py` 验证（全量 172/172、demo 5/5），记录见 `docs/demo-walkthrough.md`、`docs/verification-report.md`。

## 3. 映射矩阵：参考实现现状 → 生产建议

工作量按“熟悉内部平台的 2–3 名工程师”粗估：S ≤ 1 人周，M 1–3 人周，L 3–6 人周，XL 6 人周以上；风险指对正确性/安全/交付的影响。

| 领域 | 参考实现现状 | 生产建议 | 迁移工作量 / 风险 |
|---|---|---|---|
| 模型 / Agent 运行时 → Provider | `providers.py`：OpenAI-compatible（`chat/completions` + tool-calling 循环 ≤8 轮）与 `module` Provider；无流式 CoT；超时/重试在引擎；usage 可上报或估算 | 接入内部模型网关（统一鉴权、路由、配额、审计）；用 `module` Provider 适配非 OpenAI 协议；明确工具循环归属；透传取消/截止时间；usage 对账；按数据密级限制可路由模型 | M / 中高：信封合规、工具 schema 差异、上下文窗口、数据驻留 |
| 工具平台 → CapabilityRegistry / MCP 网关 | 本地 stdio MCP 子进程；节点级 `capabilities` 白名单；工具失败可重试；有 `capability.called` 事件与 attempt/tool_calls 记录，但无认证、无配额、无幂等键 | 统一 MCP 网关：服务身份/租户、按 run/节点签发短期令牌、per-tool ACL、超时与重试上限、写操作幂等键、调用审计、结果 schema 校验、原始工件回传；对高风险工具做沙箱与出网白名单 | L / 高：外部副作用、schema 漂移、供应链、延迟 |
| 身份 / RBAC / OIDC → API 网关与 run 权限 | 可选共享 Bearer token（`server.auth_token_env`）；`author` 为调用方自报；无逐用户身份、无租户隔离；`/api/v1/*` 全有或全无 | OIDC/OAuth2 放在反向代理/API 网关；按端点与资源授权（workflows 读写、runs 创建/控制、artifacts 读、verify/approve 分离）；run 归属与租户；宿主 Agent 用服务账号；人工审批绑定 `sub`；审计归属 | L / 高：越权审批、跨租户读证据、共享 token 泄露 |
| 持久化 → PostgreSQL + 对象存储 | SQLite WAL（`agentloom.db`）+ 本地 `artifacts/`；事件追加 + 快照事务；无迁移/保留策略 | 事件表、快照/投影、claims、decisions、guidance、workflow 版本、租户列；工件正文放对象存储（内容寻址、版本化/不可变）；事务 outbox 发事件；PITR 备份；保留与归档；查询索引（run 列表/SSE 重放） | L–XL / 高：事件与快照一致性、幂等、性能、迁移 |
| 调度 → K8s / 多副本 / 租约 | 单进程内每 run 线程 + 进程内调度；`max_parallel` 为单 run 并发；无共享队列、无租约；重启靠启动扫描 + `engine_restart` | 拆分控制面 API 与 Worker；每 run 一条队列消息/租约 + fencing token 防双跑；命令（pause/steer/decide/retry）走事件/队列；幂等派发与 at-least-once 工具；优雅停机与重排；死信、重试上限、全局并发配额；SSE 走事件存储/发布订阅 | XL / 极高：重复执行、信号丢失、脑裂、顺序错乱 |
| 秘钥 → Vault / KMS | `${VAR}` 环境变量插值；`api_key_env`；`/meta` 对敏感键打码；无轮换、无密文存储 | Vault/KMS 动态凭据 + 工作负载身份；短期 Provider/工具令牌；密钥不进工作流/提示词/工件；日志与事件脱敏；TLS；避免 SSE `?token=` 被代理日志记录（优先 Header） | M / 高：密钥泄漏、轮换失败、审计缺口 |
| UI → SSO 嵌入 / 复用静态前端 | `web/` 零构建静态页；无登录；token 由页面自行携带；事件流/证据/阻塞/steer 已具备 | 放 SSO 反向代理后供门户嵌入（iframe 或路径）；BFF 保存会话，不把长期 token 放 localStorage；CSP、XSS 转义（工件/日志是不可信文本）；只读角色与审批角色区分；UI 操作经 API 鉴权并审计 | M / 中：点击劫持、XSS、审批身份 |
| 可观测 → OpenTelemetry + 现有平台 | 事件日志、SSE、attempt manifest、usage、UI；无 OTel、无指标/告警/链路 | Run/Node/Attempt span（含 run_id、node_id、attempt_id、workflow/version）；指标：run 时长/状态、blocked 分类、环回、token/成本、队列延迟、gate 等待、verifier 结果；日志关联 run_id；trace 关联 Provider/工具网关；看板与告警；脱敏 | M / 中：埋点侵入、基数爆炸、PII |
| 审批 → 公司 IM/审批流 webhook | `human_gate` → `blocked` + `blocker.opened`；UI 决策 → `decision.recorded`；无通知、无 SLA、无多级审批 | 监听 `blocker.opened`/阻塞事件 → IM 卡片/审批流；签名深链；审批系统回写 `/decisions`（绑定审批人身份与 comment）；提醒、超时升级、多级/四眼；禁止自动批准；审计 | M / 高：审批绕过、超时卡死、身份错配 |
| 数据安全 / 合规 | 无脱敏、无保留策略、无加密（依赖宿主机）；工件/日志/证据原样落盘；无 DSR 流程 | 数据分级与 DLP；入模前/入库前脱敏；静态与传输加密；数据驻留（Provider、对象存储、备份区域）；保留/删除/法务保留；访问审计；导出审批 | L / 高：合规违规、删除与审计留痕冲突 |
| 沙箱 / 出网 | MCP 工具是宿主用户权限的子进程；无容器、无出网控制；无代码节点 | 每个 MCP 服务/工具独立容器或沙箱：非 root、只读根文件系统、最小挂载、seccomp/AppArmor、CPU/内存/时长限制、egress allowlist、DNS 控制；写工具独立部署；网络策略 | L / 高：容器逃逸、数据外传、SSRF |
| 配额 / 成本 | 每 run 的 `policy` 预算（steps/agent_calls/tokens/wall）；token 为上报或 `ceil(len/4)` 估算；无租户配额/计费 | token→成本映射（按模型）；租户/团队/项目预算与并发配额；速率限制；预算预警；超限 blocked 的运营流程；Provider usage 作为权威；成本看板；紧急止损（cancel/禁用 Provider） | M / 中：估算偏差、超卖、“借预算” |
| 审计 / 不可变 | 应用层事件不删除、seq 连续；SQLite 非 WORM、无签名、无 SIEM；无逐用户身份 | 追加式存储/WORM 或哈希链+签名；定期归档与 SIEM 导出；访问审计；审批身份；保留策略；运维操作也审计 | M–L / 高：证据完整性、追责 |
| 工作流 / Skill 供应链 | 本地 `workflows/`、`skills/` 目录与 API 版本（整数）；无签名/评审流 | 目录化模板库、GitOps/PR 评审、CI 中 `validate` + 回归样例、签名/摘要固定、发布与弃用、所有者与 tags；运行只引用已发布版本；技能与 MCP 来源 allowlist | M / 中：未评审模板带病上线、版本漂移 |
| 多租户 | 无租户概念；一个 `data_dir` 一个实例 | 全表 tenant_id；按租户隔离队列、配额、对象存储前缀、密钥；跨租户查询加护栏；独立部署作为更强隔离 | XL / 高：数据串租户 |

## 4. 部署拓扑：三个阶段

### 4.1 开发单机（参考实现原样）

```text
┌────────────────────────── 开发者机器 ──────────────────────────┐
│  Browser ──HTTP/SSE──▶ agentloom serve（单进程，127.0.0.1:8765）│
│                          ├─ HTTP/SSE 线程                      │
│                          ├─ Engine 调度线程（每 run + fork 分支）│
│                          ├─ SQLite: .agentloom/agentloom.db     │
│                          ├─ artifacts/（sha256 内容寻址）        │
│                          ├─ Provider ─▶ mock / 内部网关 / LLM   │
│                          └─ MCP stdio 子进程（firmware）         │
│  宿主 Agent ──stdio──▶ python -m agentloom mcp ──HTTP──▶ 上者   │
└────────────────────────────────────────────────────────────────┘
```

要点：绑定 `127.0.0.1`；默认无 token（如开放需设 `server.auth_token_env`）；`data_dir` 相对配置文件目录；MCP stdio 是本机子进程；SQLite 与 artifacts 一起备份（停进程或 SQLite backup API）。适合单人开发、CI、演示。

### 4.2 团队共享单实例（PoC 后试点）

```text
[团队成员 Browser] ─┐
[宿主 Agents/服务] ─┼─HTTPS──▶ [反向代理: TLS + SSO/网关鉴权]
                                      │
                                      ▼
                      [agentloom serve × 1]  ← 持久卷 data_dir
                       ├─ SQLite（单写者）+ artifacts/
                       ├─ Provider ─▶ 内部 LLM 网关
                       └─ MCP 工具（同机/内网，受控出网）
                      [备份任务: SQLite + artifacts 快照]
                      [日志/指标采集（可选 OTel sidecar）]
```

要点：**只跑一个副本**，不要让多个进程共享同一 SQLite 数据目录（参考实现没有跨进程调度/租约）；SSE 长连接需在反代关闭响应缓冲并放宽读超时；限制请求体大小；进程崩溃重启后，未终态 run 变 `blocked(engine_restart)`，按 runbook 人工 `/retry`；单点故障用重启 + 备份恢复兜底。适合单团队、低并发、可接受人工恢复的试点。

### 4.3 多租户高可用（平台化目标）

```mermaid
flowchart LR
  U[Web UI / SSO / 门户] --> GW[API Gateway: OIDC, RBAC, 限流]
  H[宿主 Agent] --> GW
  GW --> CP[Control Plane API 副本]
  CP --> PG[(PostgreSQL: events/snapshots/workflows/claims)]
  CP --> OBJ[(对象存储: artifacts, WORM/版本化)]
  CP --> MQ[[队列: 每 run 任务 / 命令]]
  MQ --> WK[Worker 池: 每 run 租约 + fencing]
  WK --> PG
  WK --> OBJ
  WK --> PGW[内部模型网关]
  WK --> CAP[Capability / MCP 网关 → 沙箱化工具]
  WK --> OTEL[OTel Collector → 指标/日志/Trace]
  CP --> OTEL
  CP --> EVT[事件发布/订阅] --> UI/SSE
  CP --> APV[审批/IM Webhook] --> APV2[审批系统 → /decisions 回调]
  CP --> VAULT[Vault/KMS]
  CAP --> VAULT
```

迁移要点：

1. **拆进程**：HTTP/SSE 控制面与 Worker 分离；两者只通过持久化事件/命令交互。`pause/resume/cancel/steer/retry/decide` 先写命令事件，再由持有租约的 Worker 消费；SSE 从事件存储轮询/订阅，而不是依赖进程内内存队列。
2. **每 run 单执行者**：任务队列 + 租约（lease/TTL 续租）+ fencing token；worker 崩溃后租约过期重派；写事件时校验 fencing token，防旧 worker 写回。恢复语义仍保持“重启/失联 → blocked(engine_restart) → 人工 retry”，不要静默自动重跑有副作用的在途任务。
3. **幂等**：`/runs` 的 `idempotency_key` 在网关/存储层唯一；工具调用（尤其写操作）传幂等键；事件写入按 `(run_id, seq)` 唯一约束；对外副作用按“至少一次 + 幂等键 + 去重表”设计；批准/决策也要防重复。
4. **一致性**：事件追加与快照/投影更新用同一事务或 outbox；投影可重建；SSE `after_seq` 重放不能丢事件；工件先写对象存储再写元数据（内容寻址天然幂等）。
5. **多租户**：租户列、RLS、独立密钥与配额、对象存储前缀、队列分区；日志/指标带 tenant 维度；跨租户管理操作单独授权。
6. **灾备**：PostgreSQL PITR、对象存储跨区复制、队列重放；明确 RPO/RTO；定期恢复演练；run 级导出/导入（事件 + 工件哈希校验）；保留策略与法务保留。
7. **扩缩容**：Worker 按队列深度扩缩；每 run 的 `max_parallel` 与全局并发分别限流；`max_wall_seconds` 由 Worker 强制；Provider 与工具网关限流。

> 以上 1–7 均**不在参考实现内**。在完成这些之前，不要宣称高可用、多副本安全或“恰好一次”。

## 5. 安全与合规

### 5.1 执行沙箱与工具权限

参考实现里 MCP server 是 `mcp_servers.command` 启动的宿主子进程，继承当前用户权限；节点 `capabilities` 白名单只限制“能调哪个工具”，不限制工具自身行为。生产要求：

- 每个 MCP server 或工具独立容器/沙箱：非 root、只读根文件系统、最小挂载、seccomp/AppArmor、资源与时长限制；
- 写操作（改代码、发版、发通知、清寄存器）与只读分析分离部署；写工具只能由特定节点在 gate 之后调用，或走单独审批；
- 工具入参/返回值在网关层 schema 校验；禁止把模型给的参数直接拼 shell/SQL；输出大小上限；
- 工具出网 allowlist（只允许内部代码库、日志平台、模型网关等），阻断元数据地址与任意域名（SSRF）。

### 5.2 出网、数据驻留与脱敏

- 参考实现无出网控制，数据流向完全取决于 Provider 与 MCP 工具。生产需按数据密级选择模型与区域：机密代码/日志不得发往未批准的外部模型端点；模型网关做路由与脱敏。
- 工件、日志、问题单、寄存器读数可能含 PII/专有信息：入库前分类与脱敏（可逆/不可逆策略），保留原始件的访问权限与审计；Prompt 中只放必要预览。
- 数据驻留：控制面数据库、对象存储、备份、Provider、可观测后端都要落在合规区域；跨区复制需审批。
- 保留与删除：按租户/项目配置保留期；事件日志与法务保留冲突时采用“逻辑删除 + 受限访问”而非直接抹除；导出与删除都要审计。

### 5.3 密钥

`${VAR}` 插值在配置加载时解析；`api_key_env` 从环境读；`/api/v1/meta` 对 `api_key/token/password/secret` 等键打码。但这只是最低限度：生产用 Vault/KMS + 工作负载身份 + 短时凭据与轮换；密钥不进 prompt、工件、事件、URL；SSE 优先 `Authorization` header，避免 `?token=` 落代理日志；TLS 终止后确保不记录敏感 Header。

### 5.4 审计与身份

事件日志记录了什么、谁触发（`author` 自报）、何时、结果；但参考实现认证只有共享 token。生产必须：OIDC 认证 + 审批身份绑定；写 API 操作归属到 `sub`；审批四眼/多级按风险；事件导出 SIEM、WORM/签名；运维操作纳入审计；数据访问审计。审计不可变是应用层承诺，不是合规级 WORM。

### 5.5 Prompt injection 与供应链

- 不可信文本（工件、日志、网页、工具返回、inputs）只当数据；能力白名单、工具沙箱、人工 gate 才是安全边界。不要把“system prompt 写了忽略注入”当作安全控制。
- MCP 工具描述本身可投毒；Skill 可包含恶意指令；工作流模板可带越权 `capabilities`。治理：来源 allowlist、版本/摘要固定、签名校验、评审、CI 扫描、最小授权；`skills/` 与 `workflows/` 的变更走 PR；MCP server 镜像与依赖做 SBOM/漏洞扫描。
- 参考实现无签名校验、无 skill/MCP registry；生产需补。

### 5.6 配额与成本

- 预算映射：`policy.max_tokens` 是整 run token 上限；`context_budget_tokens` 是单次上下文预算；`max_wall_seconds`、`max_agent_calls`、`max_visits_per_node` 限制循环与并发成本；超限 → `blocked`，人工 `retry` 可 `extend`，因此运营上要有租户级硬上限与审批。
- token 可能来自 Provider 上报或引擎估算（`ceil(len/4)`），必须与内部计费对账；按模型价格映射成本（input/output 分开）；按租户/项目/工作流聚合；预算预警 + 硬止损（cancel、禁用 Provider/工具）；记录每 run 成本用于模板定价。
- 注意：Provider 的 tool-calling 多轮与 verifier 复核都会放大 token；给 verifier 的上下文要小（只读必要证据），而不是把全部日志塞进去。

## 6. 宿主“超级协作 Agent”：编排提示词与使用模式

### 6.1 角色定位

宿主 Agent（DSH 或内部超级协作 Agent）是**编排者**：理解用户目标、选择/生成工作流、启动与观察 run、把阻塞与人审呈现给用户、汇总结论。它不替代 verifier 判证据，也不替代人批准 gate；它不应在未调用工具时声称“已启动/已完成”。AgentLoom 负责约束与记录，**不替代编排模型的判断**（拆什么步、要不要 fork、证据是否够、何时该问人，仍由编排者判断）。

### 6.2 可直接落地的系统提示词（中文）

```text
你是公司的“协作编排 Agent”。你可以通过 AgentLoom MCP 工具启动、观察和干预可审计的
多智能体工作流。你的目标是：用最小必要的工作流把任务做成可核对的结果，而不是自己猜答案。

【工作方式】
1. 先复用：调用 loom_list_workflows / loom_get_workflow 查看已有模板、输入与证据要求；
   模板匹配就直接用；不匹配再设计新工作流（遵循 docs/authoring-playbook.md 的原则）。
2. 设计工作流时必须：显式 inputs 与验收；独立 verifier 节点（verify_claims: true）复核；
   不可逆动作或最终交付前放 human_gate；环路设 max_visits 与总预算；缺证据时的出口
   （needs_bench/open_questions）明确；不要把所有材料堆给一个 Agent。
3. 新工作流先 loom_validate_workflow；修复所有 error（可参考 errors[].code/path）后再
   loom_save_workflow（新版本，不覆盖历史），然后 loom_start_run（传 idempotency_key）。
4. 启动后调用 loom_wait_run（timeout_s 建议 30–120）。返回 blocked 时读取快照与 blocker：
   - human_gate：向用户展示 gate prompt、verified/unverified/conflict 摘要与各选项后果，
     让用户选择；用户明确决定后调用 loom_decide_gate，并带上用户原话作为 comment。
     你不得替用户批准，也不得把“我建议批准”当成用户决定。
   - loop_limit_exceeded / budget_exhausted / no_progress / node_error / unhandled_outcome：
     读快照、事件与失败原因，向用户解释；经用户同意后 loom_retry_run（可带 guidance/
     extend）或 loom_steer_run（interrupt 仅在确实要中断当前步骤时使用）。
   - timed_out=true 不是失败：继续 wait 或向用户汇报当前进度，不要重复启动同一个 run。
5. 取结果：loom_get_run 读取 run.result；只按 verified / unverified / rejected 三组陈述，
   不把 unverified 说成事实；汇报 run_id、关键 claim 与 artifact 依据、未决问题与人工决定。
6. 未调用工具不得声称“已启动/已完成/已批准”；不要编造 run 状态、claim 或 artifact；
   用户问“为什么”时用 loom_get_run_events / loom_get_artifact 查证。
7. 用户要求终止时用 loom_cancel_run；运行中可 loom_steer_run 补充引导；不要绕过 gate。
```

### 6.3 工具使用模式（拆解 → 校验 → 保存 → 启动 → wait → 人审 → steer/retry → 取结果）

| 步骤 | 工具 | 要点 |
|---|---|---|
| 查模板 / 能力 | `loom_list_workflows`、`loom_get_workflow`、`loom_list_capabilities` | 先复用；确认所需 skill、MCP 工具、provider 是否存在 |
| 设计 / 修改 | 无（编排者思考） | 按 `docs/authoring-playbook.md` 拆步骤、选角色、定证据、环、gate、预算 |
| 校验 | `loom_validate_workflow` | 修到 `valid: true`；看 `warnings`（如环无护栏） |
| 保存 | `loom_save_workflow` | 升 `version`，保留历史；`overwrite` 仅用于尚未运行的草稿版本 |
| 启动 | `loom_start_run` | `inputs` 必须满足；`idempotency_key` 防重复提交；`metadata` 记录任务号/发起人 |
| 等待 | `loom_wait_run` | 终态或 `blocked` 即返回；超时返回当前快照 + `timed_out: true`；不要忙轮询 |
| 人审 | `loom_decide_gate` | 仅对 open 的 human_gate blocker；decision 必须在选项中；comment 记录用户原话 |
| 补充引导 | `loom_steer_run` | 下一次上下文可见；`interrupt=true` 取消当前 attempt 并以同一 token、带引导重跑：重跑计入 `agent_calls` 与 tokens，但不占 `max_attempts`、不增加 `visits`/`steps`；`max_agent_calls` 已耗尽则 `budget_exhausted`；`pause`/`cancel` 不退预算 |
| 放行阻塞 | `loom_retry_run` | 仅 blocked 且无 open gate；可带 `guidance`、`extend`；gate 未决时 409 |
| 取结果 | `loom_get_run`、`loom_get_artifact`、`loom_get_run_events` | 读 `run.result` 与证据；事件用于解释过程 |
| 终止 | `loom_cancel_run` | 协作式取消；终态后不可恢复 |

**阻塞路由速查**：`human_gate` → `decide_gate`（或 `steer` 补充意见）→ 等；`loop_limit_exceeded`/`no_progress`/`budget_exhausted` → 解释原因、建议缩减范围或补证 → 用户同意后 `retry_run`（`extend` 放宽）或 `steer_run`；`node_error` → 看 attempt error，必要时修工具/Provider 后 `retry_run`；`engine_restart` → 检查是否有重复副作用，再 `retry_run`。`paused` → `resume_run`。`running` 时也可 `steer`。

> `idempotency_key` 在参考实现中是**全局键**：同一 key 即使 workflow 不同也返回已有 run（契约未要求按 workflow 分区）。宿主生成 key 时把 workflow 名/版本或任务号编进去；需要严格分区时应由网关/存储层加 `(tenant, workflow, key)` 唯一约束。另：`max_steps`/`max_visits` 超限归 `loop_limit_exceeded`，`max_agent_calls`/`max_tokens`/`max_wall_seconds` 超限归 `budget_exhausted`。

> 验证相关失败语义：非 `verify_claims` 节点提交非空 verdict、同一节点自证（按 `author_node`，环回换 attempt 也不行）、verdict 结构/引用非法，都会让整次 attempt `OUTPUT_INVALID` 失败且不提交该次输出；只有 verifier 对非 `supported` claim 提交 `verified` 才是降级为 rejected。宿主看到这类 `node_error` 时应修工作流/提示词，而不是把它当作模型“已拒绝”。

### 6.4 从任务描述到 DSL 草稿：一个流程

以“分析 UART RX 溢出缺陷”为例（示例细节见 `docs/authoring-playbook.md`，成品见 `workflows/firmware-defect-triage.workflow.yaml`）：

1. **定验收**：目标不是“分析一下”，而是“给出有证据的根因、修复建议与风险报告”；明确输入 `bug_report`、`board`、固件版本、日志来源；明确“根因必须 verified、缺上板数据走 needs_bench”。
2. **列证据源**：源码/配置（`repo.read`/`repo.search`）、日志（`log.timeline`）、勘误（若有）；确定哪些可并行、哪些需串行。
3. **拆步骤**：intake（受理/澄清）→ fork(code_scan ∥ log_scan) → join → synthesize（候选 claim）→ verify（独立 verifier）→ 不通过则回 synth 补证（环路）→ human_gate → report → end。
4. **选角色与能力**：intake_analyst、code_analyst、log_analyst、synthesizer、evidence_verifier、reporter；只给各自需要的只读 `capabilities` 与 skills；verifier 开 `verify_claims`。
5. **设证据与验收**：finding 必须带 artifact+quote；claim key 用 `root_cause` 等互斥结论；verifier 默认拒绝；报告只基于 verified；未验证项列 open_questions。
6. **定循环与 gate**：若 verifier 返回 `needs_rework`，回 synthesize；`max_visits` 2–3；预算超限 → blocked；human gate 放在 report 之前，选项含 approve / reject（带回 synthesize）/ needs_bench。
7. **校验、保存、启动、等待、审批、取结果**：按 §6.3。

**发布与版本治理**：`version` 为整数，保存新版本保留历史；`schema_version: 1`；模板评审关注：inputs/验收、verifier 独立性、证据标准、gate 位置与选项、环与预算、能力最小化、可复用参数；CI 中 `validate` + 用 fixture/Mock Provider 跑回归；目录按领域与标签治理、标明 owner 与弃用版本；不在生产覆盖已运行过的版本；运行 pinned `workflow_version`，升级工作流不回溯改变历史 run 的语义。框架提供版本与校验机制，**是否发布、是否值得复用、是否该问人**仍由编排者与评审决定。

## 7. 迁移阶段、验收指标、回滚与版本

### 7.1 三阶段

| 阶段 | 范围与目标 | 关键动作 | 退出/验收（建议，按团队基线调整） | 回滚 |
|---|---|---|---|---|
| PoC（1–2 周） | 单机参考实现 + 内部 Provider + 1 个真实工作流 | 跑通 validate→save→start→wait→gate→decide→result；核对证据账本/循环/阻塞/恢复；数据流安全初审；记录基线 | 真实任务完成 ≥3 个；每条最终结论有 verified claim + 可回查证据；恢复/重试演练通过；无密钥入日志 | 保持本地验证环境；不影响现有流程 |
| 试点（3–6 周） | 单团队共享单实例；2–3 个工作流；SSO/反代前置、备份、runbook | 选低风险任务；培训 gate 审批者；采集指标；每周复盘错误/环回/人工介入；补齐脱敏与访问控制 | 团队任务成功率 ≥ 基线 + 目标；人工介入率可见且非失控；无未验证结论被当作事实交付；gate 时延可接受；备份恢复演练成功 | 回退到本地实例或停用模板；保留数据；旧版本模板继续可用 |
| 平台化（2–4 月） | 多租户、高可用、PostgreSQL/队列/K8s、网关、沙箱、OTel、审批集成、配额 | §3 映射逐项落地；压测与故障演练；安全评审；审批/审计接入；成本模型；发布治理 | 负载与故障演练达标；跨租户隔离测试；RPO/RTO 达标；审计可导出；成本在预算内；关键告警有效 | 影子流量/灰度；保留旧栈只读；双写过渡；按 run 导出迁移；开关降级 |

### 7.2 验收指标

| 指标 | 定义（建议口径） | 观察方向 |
|---|---|---|
| 任务成功率 | `completed` 且经用户/评审接受 ÷ 启动的 run | 升；同时看“虚假成功” |
| 逃逸缺陷率 | gate 后仍被发现结论错误/证据不足的 run ÷ 已交付 run | 降（最关键的质量指标） |
| 证据覆盖率 | 有 ≥1 grounded evidence 的 finding ÷ 全部 finding；verified 覆盖率另计 | 升；警惕“凑 quote” |
| 首次验证通过率 | 首次 verifier 即 verified 的 claim ÷ 送验 claim | 升；过高需抽查 verifier 放水 |
| 环回率 / 平均环回次数 | 发生回环的 run ÷ 总 run；环回总次数 ÷ 总 run | 稳定、可解释；持续升高说明前置证据不足 |
| 人工介入率 | 有 gate 决策、steer 或 retry 的 run ÷ 总 run | 合理区间；“零介入”可能意味着 gate 形同虚设 |
| 人工审批时延 | `blocker.opened` → `decision.recorded` | 降；设提醒与升级 |
| 预算耗尽/无进展阻塞率 | 因预算/loop/no_progress 阻塞的 run ÷ 总 run | 稳定；分析瓶颈 |
| 每 run token 与成本 | 按模型价格映射；P50/P95 | 可控、可预算 |
| 证据回查失败率 | `quote_not_found`+`artifact_missing` 证据 ÷ 总证据 | 降（提示模型证据纪律/工具质量问题） |
| MTTR | 缺陷从受理到闭环的中位时长；或平台故障恢复时长 | 降 |
| 恢复成功率 | 重启/故障后经 retry 恢复并完成的 run ÷ 受影响 run | 升 |
| Gate 拦截率 | 被 gate 退回/要求补证的 run ÷ 到 gate 的 run | 观察；过高说明 verifier 或上游不足 |

不要只盯“成功率”或“平均 token”：更少的环回可能只是 verifier 放水，更多人工介入可能是 gate 设计过频或证据标准不清。

### 7.3 回滚、兼容性与版本策略

- **工作流**：`version` 为整数，历史版本保留；运行固定 `workflow_version`。回滚 = 新 run 指定旧版本或发布修复版本；不要覆盖已运行版本。`schema_version: 1` 是 DSL 兼容基线。
- **协议**：`/api/v1` 前缀；事件类型与信封字段以增量为原则；消费方忽略未知字段；新增 blocker/event/outcome 视为加法变更；破坏性变更升主版本并保留旧版并行期。参考实现契约 v0.1 冻结；修改先改 `docs/contracts.md`。
- **存储**：SQLite → PostgreSQL 迁移需可回滚的导出/导入（run、events、artifacts、workflows）；迁移脚本先备份、可重放；数据格式版本字段；不要原地不可逆改 schema。
- **发布**：Provider/工具网关/工作流三层分别灰度；影子运行（只读、不影响生产）对比结论；feature flag 控制新调度/新审批；保留旧单机实例作只读逃生通道；紧急止损开关（暂停/取消/禁用工具）。
- **回滚步骤**：停止新 run → 等待/取消在途 → 导出当前事件与工件 → 切回上一版本（保持数据只读）→ 校验未终态 run 的恢复路径（`engine_restart` → retry）→ 复盘。外部副作用必须按幂等键核对，避免回滚重放造成重复动作。

### 7.4 风险清单

| 风险 | 影响 | 缓解 |
|---|---|---|
| 证据表演（quote 真实但断章取义、自写 note 自证） | 错误结论被 verified | verifier 清单、原始工件优先、人工 gate、抽样复核、逃逸缺陷率 |
| verifier 放水/同模型串谋 | 验证形同虚设 | 不同 Provider/模型、检查清单、默认拒绝、审计 reason、人工复核 |
| Prompt injection 进入工具动作 | 越权/数据外传 | 能力白名单、工具沙箱、出网控制、gate、只读工具分离 |
| MCP/Skill 供应链 | 恶意工具/指令 | allowlist、签名、镜像扫描、评审、最小权限 |
| 密钥/敏感数据进入 prompt/工件/事件 | 合规泄漏 | Vault、脱敏、保留策略、访问审计、数据驻留 |
| 循环/预算被“新信息”重置 | 成本失控 | 硬预算、租户配额、告警、取消开关、模板评审 |
| 崩溃/重复执行外部副作用 | 重复写、发布 | 幂等键、fencing、at-least-once 说明、人工确认 |
| SQLite 单点/单写者 | 中断、不可扩容 | 试点备份与 runbook；平台化替换 PG/队列 |
| 审批绕过或审批疲劳 | 风险动作被放行 | 强制 gate、身份、多级/四眼、展示未验证项、SLA |
| 版本/模板漂移 | 结论不可复现 | pinned version、回归样例、发布评审、弃用管理 |
| 指标被游戏化 | 表面健康 | 成对指标（成功率 vs 逃逸缺陷率）、抽样审计 |

### 7.5 参考实现未覆盖项（明确清单）

- 认证授权：OIDC/OAuth2、RBAC/ABAC、逐用户身份与审批归属、API 范围权限、多租户隔离；
- 高可用：多副本、PostgreSQL、对象存储、消息队列、租约/fencing、分布式调度、跨进程 SSE/事件分发、K8s Operator、自动扩缩容；
- 可观测：OpenTelemetry trace/metrics/log、Prometheus、告警、成本看板；
- 安全：工具沙箱、出网控制、Vault/KMS、密钥轮换、DLP/脱敏、WORM/签名审计、SIEM 导出；
- 能力：二进制工件、任意代码节点、子工作流、并行 map、流式 CoT、动态扩权、工作流删除/GC；
- 审批：IM/审批流 webhook、超时升级、多级/四眼；
- 治理：Skill/MCP 签名与注册中心、模板评审 CI、配额/计费、数据保留与 DSR、跨 run 证据复用；
- 语义保证：自动蕴含检查、证据新鲜度/时效、多 verifier 合议。不要把它们写成“已有”。
- 真实模型联调：参考实现只验证确定性 Mock Provider、本地假 OpenAI HTTP server 与 fixture MCP；真实内部 LLM/网关的工具调用、长上下文、取消/超时、usage 对账需在接入时实测（见 §2.1）。

## 8. 上线前验收清单

- [ ] 内部 Provider 无状态、正确映射 tools/usage/取消/超时；信封校验失败可重试并带 `last_error`；
- [ ] 工具网关做认证、租户、超时、审计、写操作幂等；高风险工具沙箱 + 出网 allowlist；
- [ ] 网关层 OIDC/RBAC；run 归属与审批身份；共享 token 仅限本地/过渡；
- [ ] 数据链路（inputs/artifacts/logs）分类、脱敏、驻留、保留与备份已验证；
- [ ] 单实例：反代 TLS、SSE 配置、进程守护、SQLite+artifacts 备份恢复演练；明确单点与人工恢复 runbook；
- [ ] 平台化：PostgreSQL/队列/租约/fencing/幂等/失败重放/DR 演练通过；
- [ ] OTel 指标与告警（阻塞率、预算、gate 时延、verify 拒绝率、成本）上线；
- [ ] 审批接入 IM/审批流，绑定身份与审计，不允许自动通过；
- [ ] 工作流模板经过评审与回归；版本 pinned；回滚路径演练；
- [ ] 指标基线、逃逸缺陷抽样复核机制、事件响应与止损开关就绪；
- [ ] 团队知道：grounded≠真实、verified 是流程结论、审批不是验证、参考实现不是生产 HA。
