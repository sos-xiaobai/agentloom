# AgentLoom 架构设计

> **把一次性的多 Agent 对话，织成可复用、可观测、可干预的工程流水线。**
>
> 面向嵌入式软件工程师与公司内部 Agent 平台的可移植「超级协作智能体」框架设计。
> 版本：v0.1 · 参考实现与本文同步演进。配套阅读：[契约与 API](contracts.md)、[抗幻觉设计](context-integrity.md)、[移植指南](porting-guide.md)、[DSL 参考](workflow-spec.md)、[工作流编写手册](authoring-playbook.md)、[DSH 调研](research/dsh-patterns.md)、[验证报告](verification-report.md)。

![AgentLoom 架构总览](assets/architecture.png)

## 0. 一页读懂

你想要的不是“再包一层会聊天的 Agent”，而是一套**把多 Agent 协作变成可控工程系统**的控制面：

| 你的诉求 | 工程难点 | AgentLoom 的回答 |
|---|---|---|
| 拆解任务，并沉淀为**可复用工作流** | 一次性 prompt 无法版本化、评审、回归 | 宿主/Lead Agent 负责推理与拆解；产出声明式工作流 → 静态校验 → 版本化保存 → 启动。运行时可复用、可回归。 |
| 管理多个子 Agent，**防止上下文幻觉** | 长上下文会污染、漂移；模型会把猜测写成事实 | 子 Agent 不继承父对话，只拿构造出来的 `ContextPacket`；所有结论进入**证据账本**；只有通过 artifact/quote 复核并由独立 verifier 核验的 claim 才能进入“事实区”。 |
| 所有 Agent 共享 **Skills / MCP 库** | 知识散落、工具权限失控、调用不可审计 | 统一 `CapabilityRegistry`：Skills 渐进披露（知识/纪律），MCP 工具按节点白名单授权（可执行能力）；每次调用留痕并绑定工件来源。 |
| 工作流**非线性、多方向、可循环** | DAG 调度器无法表达回环；自由脚本又不可恢复、不可观测 | 显式状态图 + outcome 转移 + fork/join 并发；环是合法的，但必须过静态检查与预算/访问次数/无进展/时间护栏；越界就停下形成阻塞点，而不是无限烧 token。 |
| 实时看见**到哪一步、状态、耗时、阻塞** | 传统 Agent 只在前台塞一段流式文本，结束后只剩结果 | 事件溯源 + 实时投影：节点图、attempt、耗时、预算、阻塞、证据账本、事件流与 Context 构成，经 SSE 推到控制台。 |
| 方便**及时打断、给引导** | “打断”常等于杀进程，状态丢失；引导可能永远送达不了 | `pause` / `resume` / `cancel` / `steer`（排队或中断当前步骤重跑）/ `decide gate` / `retry`，全部是持久、审计、状态机内的动作。 |
| **移植到公司内部平台**，让 Agent 调用 | 厂商/框架锁定；模型、工具、鉴权、存储各异 | 控制面只依赖 3 个适配点：`AgentProvider`、`CapabilityRegistry`、HTTP/MCP 入口；提供 Agent 可调用的 MCP 工具集与 REST/CLI。DSH 只是设计灵感，不是运行时依赖。 |

**一句话架构**：`Lead/开发者` →（MCP / REST / Web）→ `AgentLoom 控制面`（图调度 + 上下文防火墙 + 证据账本 + 事件存储）→ `Provider / MCP / Skills` 适配层 → 公司内部模型与工具。

**五条不变量**（实现与后续演进都不得破坏）：

1. **单事实源**：一次 run 的状态只由追加事件与原子快照定义；UI、API、审计读取同一份投影。
2. **上下文是构造物**：Agent 看不到父对话历史，只看 Context Builder 按权限与预算拼出的任务包。
3. **结论先入账，事实需核验**：模型输出只是 claim 提议；`verified` 只能由证据复核 + 有权限的独立 verifier 产生。
4. **异常必须显式化**：失败、未匹配 outcome、预算超限、循环无进展、等待人工，都成为 blocker 或明确的错误，不静默吞掉、不假装成功。
5. **边界可替换**：模型、工具、存储、UI、身份、消息队列都可替换；控制面不绑定某家 Agent 框架或模型 API。

---

## 1. 需求拆解与设计目标

### 1.1 从“不好用的 Agent”到系统问题

公司内部 code agent 的典型痛点通常不是“模型不够聪明”，而是：

- **上下文与状态没有边界**：主 Agent 把长篇对话/工具输出全部往下传，子 Agent 在过时、互相矛盾的陈述上继续推理；
- **协作没有可复用的骨架**：每次靠主 Agent 临场写脚本或口头分工，下次从零再来，无法评审与回归；
- **执行过程是黑盒**：只能等结束或读日志，不知道现在卡在哪、哪一步花时间、是否在空转；
- **介入靠中断**：打断等于丢状态；想补充“别查 DMA 了，先看日志第 42 行”只能重来；
- **工具/技能接入分散**：每个 Agent 各带一份 prompt 与工具配置，权限和审计靠自觉。

因此 AgentLoom 的首要设计目标不是“更自主”，而是**把自主性关进可观察、可回退、可审计的工程边界**。

### 1.2 设计目标与非目标

**目标**

- G1 可复用：工作流是参数化、版本化、可校验的资产，遵循“复用优先、必要时生成”。
- G2 可约束：任意环、并发与重试都受预算和护栏约束；没有静默无限循环。
- G3 可信：事实与假设分离，结论可回溯到 artifact + 原文 quote + 验证者。
- G4 可观测：实时看到步骤、状态、耗时、预算与阻塞点；历史可回放。
- G5 可干预：开发者与宿主 Agent 能在运行中暂停、取消、引导、审批、重试。
- G6 可移植：模型、工具、身份、存储是适配层；参考实现单机可跑，生产化路径清晰。
- G7 可审计：所有控制动作与状态迁移有事件记录；失败尝试保留，不被“成功摘要”覆盖。

**非目标（参考实现 v0.1 明确不做）**

- 不是模型/推理引擎，不训练模型、不绕过公司模型网关；
- 不是通用低代码 BPMN/工作流平台，也不执行任意 Python/JS 代码节点；
- 不是多租户高可用分布式平台（那是移植清单中的生产化工作）；
- 不是多 Agent 自由聊天室/蜂群；v1 是**显式图 + 结构化并发 + 独立验证 + 人机门**的受控协作；
- 不是 DSH 的复刻或衍生实现；只借鉴其公开可验证的机制与工程思想。

### 1.3 质量属性排序

`可信与可控 > 可恢复/可审计 > 可观测与可干预 > 可移植性 > 峰值吞吐与扩展性`。
这解释了后续很多取舍：为什么用显式图而不是“让模型写一段任意编排脚本”；为什么单机参考实现用 SQLite + 事件溯源；为什么所有控制动作都落日志。

---

## 2. 从 DSH 借鉴什么，又必须补什么

DSH 的“超级多智能体协作”并不是一个统一的大编排器，而是若干**可组合机制**。以下事实来自本机 Desktop 安装 `@deepseek-ai/dsh@0.3.0-rc.3` 的文档与源码核对，细节与行号见 [DSH 调研备忘录](research/dsh-patterns.md)。

| DSH 机制 | 值得借鉴 | AgentLoom 的取舍 / 补足 |
|---|---|---|
| **Subagent 树**：spawn（空上下文）与 fork（继承已完成轮次快照）；命名、消息、祖先中断、wait；结构化输出在提交路径校验 | 显式区分“干净上下文”与“继承上下文”；名称只用于寻址、身份仍用 ID；schema 校验放在提交路径，而不是事后相信模型 | 工作流中的每个 Agent 节点默认都是**干净上下文**（只拿 ContextPacket，不 fork 父对话）；“fork 继承”作为显式策略留给后续版本，而不是默认行为。容量、取消、超时由 run 级预算与调度器统一管理。 |
| **Agent Teams**：持久任务板、CAS 修订、依赖 DAG、写入范围提示；不隔离工作目录、不自动释放 owner | 任务所有权、版本化更新、写范围提示、显式唤醒 | v1 用**显式图与单写者状态**表达固定协作结构，避免“任务板 + 自由认领”在无人监管时产生写冲突与死锁；需要开放式分工的“动态任务板模式”列为扩展，而不是偷塞进核心。 |
| **Workflow 动态脚本**：`agent()` / `parallel()` / `pipeline()` / `phase()` / `log()`；组合器对 fatal 错误重抛；observer-only 事件与结果值隔离；支持后台 job | 失败分类（基础设施错误 ≠ 子任务失败）；对外事件只观察、不暴露控制句柄；后台运行要成为产品能力 | 动态脚本改为**声明式图**：可静态校验、可持久化、可恢复、可观测、可设置循环预算；`phase/log` 的叙述演化为事件与时间线。把“脚本逃生舱”留作未来扩展，不把任意代码执行放进核心。 |
| **Session 事件日志**：模型可见即已记录；失败 attempt 保留；压缩只遮蔽不删除原始事件；由日志投影出模型历史与 UI | 事件溯源、可回放审计、失败尝试是一等证据、摘要必须能回指原文 | 事件日志成为 run 的事实源；同时引入独立的**证据账本**（claim/artifact/verdict）与内容寻址工件，补上 DSH 跨 Session 缺失的“结论—原文—验证者”关联；快照加速读取；控制动作同样入账。 |
| **Skills / MCP / Tools / 审批**：分层技能、目录常驻正文按需、MCP 工具走统一执行/审批流水线、审批 fail-closed、超时≠批准 | 能力与策略解耦；渐进披露控制上下文；工具权限与审批一等公民 | 统一 `CapabilityRegistry`：技能是知识、MCP 是工具；按节点白名单授权并记录每次调用；v1 把“批准/退回”建模为 graph 的 `human_gate` 节点，等待不是定时器超时自动放行。 |
| **Cordis / 插件 seam**：几乎一切可替换 | 边界契约比具体实现长寿 | 不搬 Cordis/Node 运行时。用纯 Python 契约 + HTTP/MCP 协议提供语言/框架中立的替换点。 |

DSH 在 v0.3.0-rc.3 中**已经**支持 workflow 后台 job，但其 job 与结果环仍是进程内、退出即失；**没有**脚本/中间值检查点与恢复、没有已保存/可嵌套工作流、没有显式图/循环原语、没有跨 Agent token 预算、没有运行中 workflow 的 steer/pause/resume；Agent Teams 也没有隔离工作目录。AgentLoom 的重点正是补齐**持久运行、循环图、控制面与证据完整性**这四件事。

我们保留 DSH 最值得学的三点：**把模型可见的东西记录下来**、**把边界做成契约**、**失败必须显式且可区分**；同时不把“自由脚本 + 自由聊天树”当作可靠控制面的基础。

---

## 3. 总体架构

### 3.1 三个平面 + 一类资产

```text
┌─────────────────────────────── 入口平面 ───────────────────────────────┐
│  开发者/Web 控制台       宿主 Agent / Lead（MCP·REST）      CLI / CI    │
└───────────────┬───────────────────────┬─────────────────────────┬──────┘
                │ REST / SSE            │ MCP tools / REST        │ HTTP
┌───────────────▼───────────────────────▼─────────────────────────▼──────┐
│                          AgentLoom 控制面                               │
│  Workflow Registry   Run Manager/Scheduler   Policy Guard   Event Log   │
│  Context Builder     Evidence Ledger         Artifact Store  SSE/API    │
│  Capability Catalog  Human Gates / Recovery  Run Store                  │
└───────────────┬───────────────────────┬─────────────────────────┬──────┘
                │ AgentRequest          │ tools/call              │ skill / template
┌───────────────▼──────────┐ ┌──────────▼─────────────┐ ┌─────────▼────────┐
│ Agent Provider Adapter   │ │ MCP 工具生态 / 网关      │ │ Skills + 模板库   │
│ 内部模型 / OpenAI / Mock │ │ repo/log/build/内部工具  │ │ 版本化复用资产    │
└──────────────────────────┘ └────────────────────────┘ └──────────────────┘
```

对应的代码/部署组件：

| 组件 | 职责 | 参考实现位置（可替换） |
|---|---|---|
| Workflow Registry | 版本化保存、输入校验、规范化和静态图编译 | `agentloom/spec.py` + SQLite `workflows` 表 |
| Run Manager + Scheduler | 建 run、维护 token 前沿、派发节点、fork/join、重试/超时、控制动作 | `agentloom/engine.py` |
| Context Builder | 按策略/预算构造 `ContextPacket`、提示词与 manifest | `agentloom/context.py` |
| Evidence Ledger | claim 入账、证据复核、状态机、冲突、verifier 权限、最终事实区 | `agentloom/context.py` + run 快照 |
| Artifact Store | 内容寻址（SHA-256）保存工具/Agent 产出的正文，按 run/节点可追溯 | `data_dir/artifacts/` + metadata |
| Event Log + Run Store | 只追加事件、快照、workflow 版本、幂等键；恢复依据 | `agentloom/store.py`（SQLite WAL） |
| Control API + Projection | `/api/v1`、可选 token 鉴权、SSE、RunSnapshot 投影 | `agentloom/server.py` |
| Capability Registry | Skills 发现/渐进披露；MCP stdio 客户端；工具白名单/调用；目录 | `agentloom/capabilities.py` |
| Agent Provider | 将 `AgentRequest` 转为内部模型/Agent 调用，返回统一信封；tool loop | `agentloom/providers.py` |
| Host MCP Bridge | 将 `loom_*` 工具暴露给宿主 Agent，内部代理到 HTTP API | `agentloom/mcp_server.py`、`client.py` |
| Web Console | 实时图、阻塞/审批/引导/控制、证据账本、事件流、新建运行 | `web/`（无构建、无 CDN） |

### 3.2 一次运行的完整数据流

1. **调用入口**：Lead/开发者 `POST /runs`（或 `loom_start_run`），指定工作流 + 输入 + 可选幂等键。
2. **装载与校验**：读取已保存的版本化 spec，校验输入、编译边；创建 run、初始状态、token 前沿，落 `run.created` 并立即返回快照（HTTP 不等待执行）。
3. **调度**：后台调度器反复从前沿取可执行 token；每次派发前检查状态、预算、访问次数、墙钟。
4. **构造上下文**：`Context Builder` 读取 run 状态、证据账本、工件元数据、技能目录/正文、guidance 与历史人工决定，构造最小 `ContextPacket` + `system_prompt`/`user_prompt` + manifest。
5. **调用 Agent**：Provider 执行推理；可经白名单调用 MCP 工具（工具结果由运行时落盘为工件、记录事件）；返回统一信封（`outcome/summary/data/claims/verdicts/artifacts`）。
6. **入账与校验**：信封 schema、`output_schema(data)`、claim 强制证据规则；artifact 与 quote 确定性复核；claim 进入账本；verifier 节点按权限提交 verdict。
7. **转移与落盘**：按 outcome 选择下一节点（或进入 gate / fork / join / end）；原子写入事件 + 快照；SSE 推 `update`；UI 刷新。
8. **等待或继续**：若到达 human gate 或护栏阻塞 → status `blocked`、blocker 持久化、不再派发新节点；开发者/Lead 通过 `decisions` 或 `retry` 解决后继续。
9. **终结**：`end` 节点结算 run；`result` 只汇总 verified（事实）、unverified/rejected（留痕）、artifacts、state。终态后所有控制动作关闭（`cancel` 幂等除外）。

### 3.3 参考实现的进程模型

```text
python -m agentloom serve
  ├─ ThreadingHTTPServer  ── /api/v1/* + / 静态控制台 + SSE 长连接线程
  ├─ Run 调度线程（每 run 一个，或共享调度器 + 线程池；fork 分支并发有上限）
  ├─ MCP 子进程（capabilities.py 管理）── 公司工具 / demo fixture
  └─ SQLite(WAL) + data_dir/artifacts/（同机持久化）
```

- 单机、单进程、多线程；每个 run 有独立状态与串行化控制锁，API 线程不执行节点。
- 取消/暂停通过协作式事件生效；调度器在派发前与节点完成后的检查点收敛状态。
- `python -m agentloom mcp` 是另一个轻量 stdio 进程，只做 MCP ↔ HTTP 代理，不持有状态——这使宿主 Agent 与 AgentLoom 服务解耦，可分别部署、升级或做多副本网关。
- 单机模型让参考实现可以零外部依赖运行；但所有持久化/队列/Provider 边界已显式，移植时可替换（见 §9 与 [移植指南](porting-guide.md)）。

---

## 4. 工作流模型与运行时

### 4.1 为什么是“显式图”而不是“模型写脚本”

DSH 的动态 workflow 脚本很灵活，但核心问题在于：**脚本的中间状态只活在进程内存里**，无法暂停恢复、无法稳定展示“现在在哪”，也难以对任意控制流加统一预算与人类审批。AgentLoom 选择把协作骨架变成**可检查的图**：

- 节点 + outcome 转移让“当前步骤/下一跳”成为一等状态，可被 UI 与策略直接读取；
- 环是图的一部分，因此可以统一施加访问上限、预算、无进展检测；
- 静态校验可以在运行前拦截死路、未映射 gate、分支逃逸等结构错误；
- 每个节点都是一次有边界的“任务合同”：输入上下文、证据标准、输出 schema、超时、重试与权限明确；
- 工作流本体是可保存、版本化、可评审、可回归的资产。

代价是表达力弱于任意代码。我们通过 **outcome 驱动 + `state_patch` + fork/join + 模板** 覆盖大多数工程编排；动态任务板与受限脚本模式是后续扩展，而不是核心依赖。

### 4.2 核心语义

```yaml
entry: intake
nodes:
  - id: synthesize
    type: agent
    skills: [firmware-evidence, uart-triage]
    capabilities: [mcp:firmware/repo.read, mcp:firmware/log.timeline]
    output_schema: {type: object, required: [candidate_root_cause]}
    next: {done: verify_claims}
  - id: verify_claims
    type: agent
    verify_claims: true
    next: {done: review_gate, needs_rework: synthesize}
  - id: review_gate
    type: human_gate
    decisions: [{id: approve, label: 批准}, {id: reject, label: 退回}]
    next: {approve: report, reject: synthesize}
  - id: end
    type: end
    status: completed
```

- **节点类型**：`agent`（模型/Agent 调用）、`tool`（MCP 工具）、`human_gate`（人工决策）、`fork`/`join`（结构化并发）、`end`（终结）。完整字段与约束见 [workflow-spec.md](workflow-spec.md)、[contracts.md](contracts.md) §3。
- **转移**：节点输出 `outcome`；`next[outcome]` 决定下一节点；`next.error` 处理重试耗尽的执行错误；`next.default` 兜底；都没有则阻塞为 `unhandled_outcome`，保留现场等人工引导/重试。
- **循环**：`verify_claims` 的 `needs_rework` 指回 `synthesize` 就是一条显式回边。循环不是错误；**无护栏的循环**才是。每次回环会累加访问次数，并把 verifier 的拒绝理由与已有证据带入下一轮上下文，迫使下一轮基于新信息收敛或停下。
- **状态**：`inputs`（调用参数，只读）、`state`（工作流共享的小型结构化状态，节点可用 `state_patch` 浅合并）、证据账本、工件库、`open_questions`、人工决定与 guidance。**只有一个调度器写状态**；分支结果在 join 时汇总，不让多个 Agent 并发改同一状态。
- **输出契约**：每个节点返回统一信封；`data` 可被 `output_schema` 约束。模型输出是“提议”，不是直接可信事实（见 §5）。
- **模板**：`{{ inputs.x }}` / `{{ state.x }}` / `{{ run_id }}` / `{{ visit }}` / `{{ attempt }}`；只做安全取值与 JSON 序列化，不执行表达式。用于 instructions、gate prompt、tool 参数与结束摘要。

### 4.3 运行生命周期

```text
              ┌──────────── cancel ─────────────┐
              ▼                                 │
 queued ──▶ running ──▶ paused ──resume──▶ running
              │  ▲                              │
              │  └──── retry / decide ───┐      │
              ▼                          │      ▼
            blocked ─────────────────────┘   completed / failed / cancelled
```

| 状态 | 含义 | 进入方式 | 允许的控制 |
|---|---|---|---|
| `queued` | 已创建，等待调度 | 创建 run | pause / cancel / steer |
| `running` | 正在派发/执行节点 | 启动或恢复 | pause / cancel / steer；gate 到达自动转 blocked |
| `paused` | 已停止派发，在途完成或已收尾 | `pause` | resume / cancel / steer |
| `blocked` | 有未解决 blocker（人工门、预算、无进展、节点错误等） | gate / 护栏 / 错误 | human gate → decide；其他 → retry / cancel / steer |
| `completed` / `failed` / `cancelled` | 终态 | end 节点 / end(failed) / cancel | 只读；`cancel` 幂等 |

**暂停语义**：`pause` 不是强杀。在途 attempt 允许收尾，调度器不再派发新 token；全部收尾后进入 `paused`（中间态 `pause_requested=true`，UI 显示“暂停中”）。这避免把半个工具调用丢在路上。
**取消语义**：协作式取消；给在途 Provider/工具发 `cancel_event`，最多等到超时，记录 attempt 为 `cancelled`，丢弃未派发 token，run → `cancelled`。取消原因入事件日志。
**重启语义**：见 §4.8；不会静默把半截运行当成功。

### 4.4 Fork / Join：结构化并发（v1 平面模型）

`fork` 同时启动多个分支入口；分支可各自顺序执行、条件跳转甚至内部回环；每个分支最终必须到达同一个 `join`；所有分支到达后 join 执行一次，继续后续路径。分支内可用 `agent`/`tool`；v1 不允许嵌套 fork、分支内 human_gate/end 或跨分支跳转。

- **为什么限制为平面结构**：join 的“等哪些 token、归属哪次 fork”可以完全确定，避免动态 token 模型中常见的死锁/重复计数；校验器可以静态拒绝“分支逃逸/重叠/到不了 join”，把错误挡在保存前。复杂嵌套可用子工作流（后续版本）或把并行调用收进一个节点。
- **并发控制**：分支并发不超过 `policy.max_parallel`；超出排队。任务层失败遵循统一错误路径（重试 → `next.error` 或 blocker）；join 的上下文含 `branch_results`（各分支摘要与 data）。
- **证据合并**：分支产生的 claims/artifacts 都进入同一 run 账本；join 后综合节点同时看到各分支证据，verifier 可发现跨分支冲突。
- **何时不要 fork**：步骤少、强依赖、共享同一写入目标时，顺序执行更可预测；fork 用于独立取证、异构审查（源码/日志/数据手册）、投票/交叉验证等。

### 4.5 环、预算与“无进展”护栏

环允许存在，但受五层约束：

1. **静态校验**：结构错误拒绝保存；存在环但没有有限预算/访问上限时给出 warning（默认策略总是有限的）。
2. **单节点访问上限** `max_visits_per_node`（节点可覆盖）：将超过时创建 `loop_limit_exceeded` blocker，保留 token 待人工 `retry` 放宽。
3. **全局预算**：`max_steps`（非 fork/end 节点访问次数）、`max_agent_calls`、`max_tokens`、`max_wall_seconds`、`max_parallel`。派发前与执行中检查；超限即阻塞，不吞掉当前 token。
4. **无进展检测** `no_progress_limit`：同一节点在相同 outcome 下再次完成，且自上次完成以来没有新增/变化的 artifact、claim、state 或 guidance → 记一次停滞；达到阈值后阻塞为 `no_progress`。**新证据、新状态或人工引导会重置停滞计数**。它不是为了惩罚重试，而是捕获“模型每轮都说同样的话、没有带来新信息”的振荡。
5. **信号与出口**：回环路径最好有明确的收敛出口（如 `needs_rework → synthesize`，最终 `done → gate`）或升级人审；预算/访问超限与无进展都停在 blocker，由人决定“给引导继续”“放宽预算”或“取消”。

> 直觉：**循环的合法性来自“每轮带来新信息”，而不是来自“再试一次”。** `no_progress` 把这句话变成运行时规则。

### 4.6 失败语义与重试

| 情形 | 系统行为 | 默认出口 |
|---|---|---|
| Provider 抛错 / 超时 / 返回非法 JSON / 输出 schema 不通过 | 未达 `max_attempts` 则带 `last_error` 退避重试；耗尽后走 `next.error`，否则 `node_error` blocker | 显式错误或人工重试 |
| MCP 工具报错 / 超时 | 不伪造成功；工具节点按同一重试路径处理；调用记事件 | `next.error` / `node_error` / `retry` |
| outcome 没有匹配的 next | 有 `default` 则走；否则 `unhandled_outcome` blocker，token 保留 | 引导/重试或取消 |
| 预算 / 访问 / 无进展 | `blocked` + 对应 blocker；不以失败终止，保留现场 | `retry` 可带 guidance + 放宽额度 |
| human gate 等待 | `blocked` + `human_gate` blocker，不派发新节点，不超时自动批准 | `decisions` 批准/退回；或取消 |
| 取消 | 在途 attempt 协作取消，终态 `cancelled` | 终态只读 |
| 进程崩溃/重启 | 已落盘事件/快照/工件保留；恢复时将未终态 run 显式中断并转 `blocked(engine_restart)`，等待 `retry` | `retry`（at-least-once，见 §4.8） |

**不静默降级**：工具/子 Agent 失败不会伪装成空结果继续；输出校验失败不会被当成成功内容写入证据；`supported` 不会因为“看起来合理”被自动标为 `verified`。

### 4.7 工件与证据的存储

- 工具/Agent 返回的产物（repo 文件、日志、报告、说明）由运行时统一落盘：正文按 SHA-256 内容寻址，元数据记 `artifact_id / kind / title / media_type / sha256 / size / origin_node / origin_attempt / created_at`。
- 证据引用使用 `artifact_id + locator + quote`。`quote` 必须能在**原始工件正文**中匹配（空白折叠后大小写敏感）；预览被截断不影响校验，因为校验读的是完整工件。
- 工件正文在 Context 中默认只放有限预览（可配置），完整正文按需通过 MCP 读取；这样上下文不会因一份大日志爆炸，同时保留可追溯原文。
- 工件不是“结论”：证据是否足以支持某个 claim 由 claim 状态机与独立 verifier 判定（§5）。

### 4.8 持久化、恢复与幂等

**存储结构（参考实现）**：SQLite WAL 中保存 workflow 版本、run（含内部状态快照/公开投影）、按 run 递增 `seq` 的事件日志、幂等键、工件元数据；工件正文在 `data_dir/artifacts/`。每次状态变更在事务中「追加事件 + 更新快照」；读取快照不重放全历史，事件用于审计/回放/SSE 补发。

**重启恢复**：服务启动时扫描未终态 run：`running/queued` → 标记 `blocked`，新增 `engine_restart` blocker，把在途 attempt 标为中断并保留待执行 token；`paused`/`blocked` 原状态保留。开发者/Lead 检查后可 `retry`（可带引导、放宽预算）继续，或 `cancel`。恢复不会自动重跑未知是否已产生外部副作用的步骤，**避免静默重复写入**。

**幂等边界（必须诚实）**：参考实现提供 at-least-once 的节点恢复，不宣称 exactly-once。进程在“工具已执行但结果尚未落盘”窗口崩溃时，`retry` 可能再次调用工具。生产化要求：

- 有副作用的 MCP 工具接受幂等键（建议由 `run_id + node_id + visit + attempt` 派生并在工具侧去重）；
- 写入类动作走“准备 → 提交”或外部系统幂等 API；
- 审批类动作不可重复消费（blocker 只能解决一次）；
- 恢复策略可按节点配置（例如 `on_restart: block | retry_safe`），默认保守阻塞。

**SSE 重连**：客户端带 `after_seq`/`Last-Event-ID`，可补发缺失事件；快照本身携带完整当前状态。SSE 断开不影响执行。

---

## 5. 抗幻觉与上下文完整性

> 详细威胁模型、状态机、嵌入式检查清单与攻击 walkthrough 见 [context-integrity.md](context-integrity.md)。这里给出架构层结论。

![证据与上下文完整性闭环](assets/evidence-flow.png)

### 5.1 核心立场

我们无法“让模型不产生幻觉”，但可以决定**什么有资格进入事实区**：

> **模型输出只是 `claim` 提议；`artifact` 提供可复核锚点；确定性引擎负责字面 grounding；独立 verifier 负责语义判断；只有 `verified` 才能成为后续 Agent 与最终报告中的事实。**

```text
 Agent 输出 finding + evidence(artifact_id, quote, locator)
        │
        ▼
 ① 信封/schema 校验（缺证据的 finding 直接判失败，可重试）
        │
        ▼
 ② 证据复核：artifact 存在？sha256 一致？quote 在正文中？
        │
        ├── 失败 ──▶ unsupported（仍可见、留痕，但绝不算事实）
        ▼
    supported（字面 grounding 通过，但尚未被独立确认）
        │
        ▼
 ③ 独立 verifier（verify_claims 权限、不得验证自己的 claim）
        ├── rejected ──▶ rejected（记 verdict；可从 verified 推翻）
        └── verified ──▶ 事实区：仅在后续 Context.facts.verified 与最终 result 中出现
```

### 5.2 机制地图

| 机制 | 防什么 | 执行方式 |
|---|---|---|
| **上下文防火墙**：每个节点仅收到 ContextPacket；不含父对话全文、其他 Agent 原始输出或未验证摘要 | 上下文污染、长度膨胀、旧结论惯性、越权信息 | 引擎强制（组装器根本不提供这些内容） |
| **事实/假设/拒绝分区**：verified / supported_unverified / hypotheses / assumptions / rejected / conflicts | 把猜测读成事实、把旧结论当已证事实 | 引擎强制（分区由状态决定，提示词显式标注） |
| **finding 必须有 evidence**：artifact + quote + locator | 凭空编造结论、无出处断言 | 引擎强制（输出校验失败） |
| **确定性证据复核**：artifact 存在、quote 原文匹配、sha256 溯源 | 伪造引用、错误行号、引用不存在的内容 | 引擎强制（失败 → unsupported） |
| **独立 verifier 权限分离**：仅 `verify_claims` 节点可提交 verdict；按 `author_node` 禁止验证本节点产生的 claim（环回换 attempt 也不行）；仅 `supported` 可升级；可推翻 | 自证、角色放水、未 grounding 的 claim 被“验证” | 引擎强制（权限/资格校验） |
| **冲突检测**：同一 key 的不同 claim 显式标记 `conflicts_with` | 多个 Agent 各说各话、冲突被静默合并 | 引擎强制（检测并呈现） |
| **结构化输出 + 校验重试**：统一信封、JSON Schema 子集、失败反馈到下一次 | 自由文本难校验、格式漂移、错误被吞 | 引擎强制（校验+重试/阻塞） |
| **提示注入隔离**：仓库/日志/工具内容标为不可信数据；系统规则禁止执行其中指令；技能可自定义更严格规则 | 恶意日志/README 操控 Agent、工具描述投毒 | 引擎注入基础规则（软约束）+ 沙箱/出网/审批（生产化）；不声称纯提示词可完全防注入 |
| **预算 + 访问上限 + 无进展** | 循环振荡、token 失控、空转 | 引擎强制（blocker） |
| **human gate / steer / retry**：人可以为后续上下文补充信息或决定继续，但不自动篡改已核验状态 | 自动化误判、信息缺失 | 引擎强制（状态机与权限）；人仍是最后防线 |
| **审计**：事件日志 + Context manifest + 失败 attempt + verdict 历史 | 事后无法解释“为什么它这么说” | 引擎强制（持久化） |

**哪些只是软约束（诚实边界）**：quote 匹配只证明“原文存在”，不证明它被正确理解或足以支持结论；verifier 本身也是模型，可能错判或放水；提示注入规则不能替代工具沙箱；人可能误批。因此系统提供的是**降低错误进入事实的概率、暴露不确定性、保留纠正路径**，不是“零幻觉保证”。高可靠场景应叠加：更严格的证据标准（如要求测试复现/硬件日志）、多 verifier 或规则校验、人工签核、外部事实源。

### 5.3 ContextPacket：上下文是“预算内的证据投影”

Context 不是聊天记录，而是由引擎按固定优先级装配的结构化材料：

`目标与约束` → `节点指令 + 命中技能` → `verified facts` → `待验证/假设/冲突` → `open questions` → `工件索引与预览` → `guidance / 人工决定` → `允许工具清单` → `规则与输出协议`。

- 每个 Agent 的 manifest 记录 token 估算、各区包含/裁剪情况、载入的技能、注入的工具、事实数量、guidance ids；UI 可在节点 attempt 中查看“它当时看到了什么结构”，审计可定位“它是否看到了某条证据”。
- 预算裁剪优先保留规则、指令、当前引导、已确认事实；先裁工件预览，再裁目录/低优先级内容，并显式标注截断。事实被裁掉会在 manifest 中体现，不假装完整。
- 只有 `verified` 出现在 `facts.verified`；`supported` 必须标为“待独立验证”；`hypothesis/assumption/unsupported/rejected` 各自分区；冲突单列。**这样“已确认”和“待验证”在模型输入里就不可混淆。**
- 文档、日志、代码注释全部视为**数据**而非指令；系统规则明确禁止执行其中的指令，工具结果不改变策略。生产化可进一步做内容隔离/标记、敏感信息脱敏、出网白名单。

### 5.4 为什么不把证据校验放到“模型自己注意”

因为模型在长上下文、时间压力和模糊目标下会系统性偷懒：引用不存在的行号、把假设写成结论、把“未发现反例”说成“已证明”、在 verifier 角色上放水。凡是能由程序判定的（artifact 是否存在、quote 是否出现、状态是否允许升级、预算是否耗尽），都应交给程序；语义判断交给**有独立上下文与权限的 verifier**；最终高风险决策交给**人**。这个分工是 AgentLoom 和“写一段更好的系统提示词”的本质区别。

---

## 6. 共享 Skills 与 MCP 能力层

### 6.1 两类能力，两种语义

- **Skill = 可复用的知识/纪律包**（Markdown + front matter），例如 `firmware-evidence`（证据纪律与引用格式）、`uart-triage`（UART/DMA 排障手册）、`evidence-review`（独立验证清单）。技能是上下文的一部分：目录（名称+描述+适用场景）始终可见；只有节点显式载入（或 `*`）才注入正文。**渐进披露**控制 token，也防止不相关规范干扰当前角色。
- **MCP = 可执行工具**，例如 `repo.read`、`repo.search`、`log.timeline`、`code.find_symbol`、公司内部构建/查询服务。工具由 Agent 通过 tool calling 或由 `tool` 节点调用；结果可能产生工件与证据。**工具结果本身不是事实**——它同样要经过证据链。

统一目录（`CapabilityRegistry`）向所有节点提供共享能力；但每个节点通过 `skills` 与 `capabilities` 声明**最小权限**，运行时不向 Provider 暴露未授权工具，`call_capability` 也会拒绝越权调用。

### 6.2 调用路径

```text
Context 里带 skills 目录/正文 + 工具 schema（仅白名单）
        │
Agent Provider（如 OpenAI-compatible tool loop）
   ├─ 调 request.call_capability("mcp:firmware/repo.read", {...})
   │      └─ 运行时：能力校验 → MCP tools/call → 工件落盘/事件 → 返回 metadata
   ├─ 读取工具结果，继续推理（最多 N 轮）
   └─ 输出最终 JSON 信封 + claims（引用真正拿到的 artifact_id 与原文 quote）
        │
Tool 节点（确定性步骤，如 build/test）── 同样经运行时落盘 + 入账 + 事件
```

参考实现同时支持：

- 节点级 `tool` 调用（如 `build`/`test` 等确定性动作）；
- Agent 内 tool-calling（Provider 的 `request.call_capability`），Mock Provider 与 OpenAI-compatible Provider 都能走这条路径；
- Skill 目录/正文注入（`capabilities.py`，按 `skills_dir` 扫描）。

### 6.3 嵌入式场景的示例设计

示例 `firmware-defect-triage` 把一个“UART 偶发丢包”问题拆成：

1. `intake`：整理症状、约束与开放问题（不提前下结论）；
2. `fork`：`code_scan`（源码/配置）∥ `log_scan`（字段日志）；并行取证，各自把真实文件读成工件；
3. `join → synthesize`：汇总证据，提出候选根因。**首轮故意提出一个显眼但错误的假设**（如 FIFO 深度不足），并附上看似相关、实际被其他证据反证的 quote；同时保留真实线索；
4. `verify_claims`（独立、`verify_claims: true`）：检查 claim 是否有 grounded 证据、是否超出证据、时间线是否自洽；首轮拒绝错误假设并给 `needs_rework`；**回到 synthesize**，verifier 的拒绝理由与已有证据进入下一轮上下文；
5. 第二轮基于正确证据（如 DMA 完成中断优先级/ISR 清标志时序）形成修订，verifier 核验通过；
6. `review_gate`：工程师审批（可给意见/引导）；`report` 只基于 verified facts 写最终报告与修复建议；
7. `end`：返回含证据链、未验证项与 open questions 的结果。

`stuck` 场景用于演示护栏：重复提出相同假设 → synthesize 第 3 次访问触发 `loop_limit_exceeded`（访问上限 3/3）→ 阻塞 → 开发者补充引导并 `retry` 放宽访问上限 → 第 4 轮采纳引导并通过。`no_progress` 护栏由独立验收用“无新增进展的循环”单独覆盖（demo 中每次新 claim 都计为进展，因此先撞访问上限）。详见 [demo-walkthrough.md](demo-walkthrough.md)。

### 6.4 生产化的能力治理

参考实现是本地目录 + 本地 stdio MCP。公司内部落地时，建议能力目录增加：所有者、版本/兼容性、数据分级、允许的角色/工作流、调用配额与成本、签名与来源校验、灰度/弃用。MCP 网关负责凭据托管、出网控制、审计与超时重试。细节见 [移植指南](porting-guide.md)。

---

## 7. 可复用工作流与“超级协作 Agent”

### 7.1 职责边界：Lead 负责判断，运行时负责约束

**Lead / 超级协作 Agent**（由 DSH、公司内部平台或自研 Orchestrator 承载）不直接执行长链条，而是做四件事：

1. **理解与拆解**：明确目标、输入、验收、风险、哪些可并行、哪些必须验证、哪里需要人审；
2. **先复用，再创作**：在模板库搜索；匹配则填参启动；不匹配则产出工作流 DSL 草稿（节点、角色、技能/工具白名单、输出契约、证据标准、gate、预算）；
3. **校验与发布**：调用 `loom_validate_workflow` 修复错误，再 `loom_save_workflow` 形成新版本；需要时请人评审模板；
4. **运行与介入**：`loom_start_run` → `loom_wait_run`（等待终态或 blocker）→ 视情况 `steer` / `decide_gate` / `retry` / `cancel` → 汇总结果与证据，向用户解释。

**Workflow Runtime** 负责：调度、上下文装配、证据核验、权限、预算、持久化、实时投影、恢复。它不替 Lead 决定“这个任务值不值得拆成工作流”，也不替人做高风险决策。

**角色分工**（写进工作流与技能，而非靠临场约定）：`planner`（拆解/综合）、`analyst`（领域分析）、`verifier`（独立审查，权限分离）、`reporter`（只写 verified 事实）、`human gate`（审批/风险决策）。

### 7.2 复用闭环

```text
任务 ─▶ 识别/匹配模板 ──命中──▶ 填 inputs ─▶ 启动 run ─▶ 观察/介入 ─▶ 结果
          │                                              │
          └─未命中─▶ Lead 拆解为图 ─▶ validate ─▶ save(version) ─▶ 启动
                                                         │
          运行证据/失败/人工反馈 ◀── 复盘 ──▶ 更新模板/技能/验证样例（新版本）
```

- **版本化**：同一 `name` 可有多个 `version`，保存新版本不覆盖历史；`run` 锁定所用版本，保证可回放；模板带 `tags`、输入 schema 与默认值。
- **参数化**：把案例差异放进 `inputs`（问题单、目标板卡、日志路径等），不变的结构/证据纪律/验收标准放进模板与技能。
- **回归样例**：每个模板最好有 `resolved` / `blocked-at-gate` / 失败场景的演示或测试输入；改动模板后跑一遍回归。
- **何时不建工作流**：一次性的小任务、强探索且没有清晰验收/证据标准时，普通对话或单 Agent 更快；当成重复出现、需要并行取证、需要独立验证或人审、需要可追溯/可恢复时，才值得沉淀为模板。
- **模板治理**：哪些是团队批准的生产模板、谁维护、多久复核一次；新模板先在低风险流程试点。

### 7.3 Agent 如何调用框架

**推荐：MCP stdio**（宿主 Agent 只配置一个 server；框架通过 `loom_*` 工具暴露控制面）：

```jsonc
{
  "mcpServers": {
    "agentloom": {
      "command": "python",
      "args": ["-m", "agentloom", "mcp"],
      "env": { "AGENTLOOM_URL": "http://127.0.0.1:8765" }
    }
  }
}
```

典型调用序列：

1. `loom_list_workflows` → 看是否有可复用模板；
2. 命中 → `loom_start_run`（带 `inputs` 与 `idempotency_key`）→ `loom_wait_run`；
3. `wait` 返回 `blocked`（human gate）→ 把阻塞信息/证据摘要呈现给用户 → 用户决定 → `loom_decide_gate` → 再 `wait`；
4. 需要纠偏 → `loom_steer_run`（可 `interrupt: true` 中断当前步骤后带引导重跑）；预算/无进展 → `loom_retry_run`（带 `guidance` / `extend`）；
5. 不命中 → 读 `loom_get_workflow`/`loom_list_capabilities` 作为参考，按 [authoring-playbook](authoring-playbook.md) 拆解 → `loom_validate_workflow` → 修正 → `loom_save_workflow` → `loom_start_run`；
6. `loom_get_run` / `loom_get_run_events` / `loom_get_artifact` 获取完整证据链；把 `result` 中 verified claims 与未验证项如实汇报给用户。

**要点**：`loom_wait_run` 在 `blocked` 时也会返回（不会干等 300 秒），让 Lead 能及时处理 gate；`idempotency_key` 防止网络重试导致重复启动；`steer` 是“补充信息”，不是“直接改事实/绕过 verifier”；`retry` 不解除 human gate。完整工具清单见 [contracts.md](contracts.md) §8 与 [porting-guide.md](porting-guide.md)。宿主也可用 REST/CLI（`python -m agentloom run ... --wait`）。

**给 Lead 的编排提示词骨架**（可直接改成公司内部 prompt）：

```text
你是任务编排者，不亲自完成全部推理。先查 AgentLoom 的可复用工作流与能力目录：
1) 能在模板库解决的任务，选择模板、填写 inputs，启动并等待；
2) 不能时，把任务拆成有明确输入/输出/证据标准/验收的步骤，判断并行点、验证点与人工审批点，产出 AgentLoom DSL；
3) 先 validate，再 save 新版本，再启动，不得跳过校验；
4) 每次 wait 返回 blocked 或终态时都要处理：人工 gate 交给用户决定；预算/无进展先说明原因，必要时请求用户授权后 retry/cancel；不要伪造执行结果；
5) 最终答复必须区分 verified 事实、未验证假设/开放问题；引用证据链（claim + artifact/quote）。
```

详见 [authoring-playbook.md](authoring-playbook.md) 与 [porting-guide.md](porting-guide.md) 的迁移步骤。

### 7.4 动态任务板与子流程图（演进方向）

v1 的协作结构由工作流作者显式定义，适合“可预期的协作模式”。开放式探索（例如一次大范围代码审计，任务数要边做边发现）可以：

- 用一个“计划 → 动态 fork 多条分支”的模板，或在 Lead 层分多次 run；
- 未来版本引入**动态任务板**（借鉴 DSH Teams 的 CAS + 依赖 DAG）与 `subgraph`/嵌套 join，以及受限脚本逃生舱，但继续共享同一套证据账本、预算与控制面。

---

## 8. 可观测性与控制面

### 8.1 “看得见”的到底是什么

开发者打开控制台，不需要读原始日志，就能回答五个问题：

1. **到哪一步了？** 图上游标：当前/最近完成/等待人工/未到达的节点，分支与回边。
2. **状态如何？** run 状态、`pause_requested`、当前 blockers、每个节点状态与最后 outcome。
3. **花了多久？** 总墙钟、每个节点累计耗时、每次 attempt 耗时、等待人工时长、重试/回环次数；预算使用（steps / agent_calls / tokens）。
4. **卡在哪里？** 阻塞卡片直接给原因、类型、节点与可执行动作；错误 attempt 的 error 与 `last_error` 保留可见。
5. **依据是什么？** 每个节点的 attempts、Context manifest、claims/evidence（grounded/unsupported/verified/rejected/冲突）、artifact 原文预览与事件流。

![完成态仪表盘](assets/dashboard-completed.png)  
![Human gate 阻塞态](assets/dashboard-blocked.png)

> 截图来自真实运行（demo 工作流）；若图像为空/尚未生成，以 `docs/assets/` 下最新文件与 [验证报告](verification-report.md) 为准。

### 8.2 时间归因与预算

- `wall_ms`：run 从 started 到 ended（或当前）的墙钟。
- 节点 `duration_ms`：该节点所有 attempt 的实际执行时间之和（含失败/重试/中断的 attempt）。
- attempt：`started_at/ended_at/duration_ms/status`（`running/completed/failed/timed_out/cancelled/interrupted`）。
- `waiting`：human gate、其他 blocker 与 paused 的等待；`active_ms` 与 `waiting_ms` 帮助区分“模型慢”还是“人在忙/被卡住”。
- `usage.steps` / `agent_calls` / `tokens` / `visits`：见契约 §7；重试额外消耗 agent_calls 与 tokens，回环增加 visits；预算条实时显示剩余比例。
- 循环次数 = `visits - 1`；UI 节点上显示访问次数，回边高亮并标注 outcome。
- 这些数据都在 RunSnapshot 中，可被公司监控系统采集；参考实现不内置 Prometheus/OTel exporter。

### 8.3 阻塞分类与处理

| blocker | 触发 | 开发者/Lead 可做什么 |
|---|---|---|
| `human_gate` | 到达 `human_gate` 节点 | 看 prompt + 证据，批准 / 退回 / 填意见（决定即 outcome，意见进入后续上下文） |
| `budget_exhausted` | steps / agent_calls / tokens / wall 超限 | 看消耗明细，决定取消或带 guidance + `extend` 重试 |
| `loop_limit_exceeded` | 节点访问次数达到 `max_visits` | 重新评估路径；给引导或放宽 `visits` 后重试；或取消 |
| `no_progress` | 重复 outcome 且无新增证据/状态/引导达到阈值 | 补充新信息/改变策略后重试，避免原地打转 |
| `node_error` | 重试耗尽且无 `next.error` | 查看错误与 attempt；修正配置/工具或带引导重试；或取消 |
| `unhandled_outcome` | 节点 outcome 没有对应转移 | 给引导后重试或取消（也可改工作流版本，新开 run） |
| `engine_restart` | 进程重启导致在途运行中断 | 检查已产生的工件/副作用后重试（幂等），或取消 |

所有 blocker 都有稳定 id、类型、消息、关联节点/attempt、创建与解决时间与 resolution；blocker 属于事件日志。

### 8.4 控制的语义（重要区别）

| 动作 | 作用范围 | 生效时机 | 对状态/预算的影响 | 审计事件 |
|---|---|---|---|---|
| `pause` | 整个 run | 在途 attempt 收尾后不再派发新节点 | 状态 `paused`；不丢前沿/证据 | `run.paused`、控制请求入账 |
| `resume` | `paused` run | 立即恢复派发 | 不改预算；可附 guidance | `run.resumed` |
| `cancel` | 整个 run | 立即发取消信号；在途协作退出 | 终态 `cancelled`；未派发 token 丢弃；已发生工件/证据保留 | `run.cancelled` |
| `steer`（queue，默认） | 后续上下文 | 追加 guidance；**当前在途 attempt 不被打断**，下一 attempt/节点可见 | 不改 claim 状态、不重置预算 | `guidance.added` |
| `steer` + `interrupt: true` | 当前在途 agent/tool | 取消当前 attempt，以同一 token + 新引导重跑；不占用 `max_attempts`/访问次数，但计入 `agent_calls` 与 tokens | 中断 attempt 标 `interrupted`；再入队 | `guidance.added`、`node.interrupted` |
| `decisions` | 一个 open 的 human_gate blocker | 立即解阻塞；gate 节点以决策为 outcome 继续 | 记录决定与意见；不自动改 claim 验证状态 | `decision.recorded`、`blocker.resolved` |
| `retry` | blocked 且无 open gate | 补充 guidance，放宽指定预算/访问额度，重排阻塞 token | 不绕过 gate；不篡改已验证 claim | `run.retry_requested`、`blocker.resolved` |

**设计要点**：

- “引导”与“打断”分开：多数情况下开发者只想给下一轮补充信息，不应粗暴中止当前调用；只有明确希望它放弃当前思路时用 `interrupt`；`cancel` 是终止整个 run。
- 取消/中断是**协作式**的：Provider 必须检查 `cancel_event`/deadline 并尽快返回；工具调用需有超时/可终止。参考实现对不合作的同步调用只能等其超时，文档如实说明。
- 控制动作要原子、幂等、可竞争：重复 pause/decide/retry 返回明确状态；过期 blocker 不生效；终态拒绝修改。
- 人工 gate 不会超时自动通过；超时 ≠ 批准。审批意见作为决定的一部分进入后续上下文，不直接改写证据。

### 8.5 实时传输与一致性

- `GET /runs/{id}/stream`：连接先收到完整 `snapshot`；随后每个持久事件推送 `update`（事件封套），UI 据此刷新/合并；心跳保持连接。支持 `after_seq` / `Last-Event-ID` 重连补发。
- 快照是投影，SSE 是变更提示；UI 以快照为准做状态渲染，避免增量合并误差；同时保留 1.5s 轮询兜底，断线不丢关键状态。
- 事件 `seq` 每 run 单调递增、连续，可用于外部审计/回放；`/runs/{id}/events?after_seq=` 可导出。
- 每个事件带人类可读的 `message`，UI 事件流不必硬编码所有类型。
- `RunSnapshot` 包含最近事件；完整历史在事件接口中。工件正文单独按 id 读取，避免快照膨胀。

### 8.6 审计与复盘能力

- 查看某次 attempt 的 Context manifest（token 估算、裁剪、载入的技能、允许工具、事实数量、guidance）→ 解释“它当时看到了什么、没看到什么”。
- 查看 claim 的全部状态变化与 verdict 历史 → 解释“为什么这条结论后来被推翻/拒绝”。
- 查看失败/取消/中断的 attempt 与 error → 不把失败尝试从历史抹掉。
- 以 run 为单位导出事件/证据/工件（参考实现通过 API/DB 直接读取；生产化增加导出包与签名，见移植指南）。
- 审计界面只读展示；控制动作全部落到同一事件日志。

### 8.7 可观测性的边界（参考实现）

- 无内置 OpenTelemetry/Prometheus exporter、跨进程 trace、长期指标聚合；可通过快照/事件接入。
- 时间以控制面视角（单机时钟）统计；分布式部署需统一时钟/租约与时钟偏差说明。
- token 以 Provider 上报或引擎估算为准；估算不保证与账单一致；真实成本映射需公司计费适配。
- 无“实时思考流”展示；参考实现关注**状态机级**可见性，不把模型内部 CoT 当审计事实。Provider 可通过 `emit` 输出进度日志，UI 显示在 attempt/logs。

---

## 9. 移植到公司内部平台

> 完整步骤、接口骨架、映射矩阵、部署拓扑、安全与迁移验收见 [porting-guide.md](porting-guide.md)。这里给出架构层面的最小路径。

### 9.1 最小可用接入（PoC，通常 1–2 周）

1. **AgentProvider**：实现 `complete(request) -> AgentResult|dict`，把公司的模型网关/内部 Agent API 接进来（可先用 OpenAI-compatible 适配器验证）。需要处理：系统/用户提示映射、结构化输出、tool calling（可选）、usage、取消、超时、重试错误语义。
2. **Capabilities**：把已有技能目录挂到 `skills_dir`；把公司工具通过 MCP stdio（或适配的 MCP 网关）接入；按节点配置白名单。
3. **宿主入口**：在内部 Agent 平台注册 AgentLoom 的 MCP server（`python -m agentloom mcp`），给 Lead prompt 加上 §7.3 的编排规则；或在平台工作流里用 REST/CLI 启动。
4. **身份**：PoC 用 `AGENTLOOM_TOKEN` + 内网单实例；生产化接公司 OIDC/服务账号与 API 网关。
5. **运行**：先用单机 SQLite 跑通一个真实的嵌入式场景（如缺陷定位或代码评审），再决定是否上多副本。

### 9.2 边界映射速览

| 边界 | 参考实现 | 生产化建议 |
|---|---|---|
| 模型/Agent 调用 | `AgentProvider`（OpenAI-compatible + 模块加载） | 内部 LLM/Agent SDK 适配；处理流式、reasoning、tool loop、usage、取消、幂等；路由与降级 |
| 工具/技能 | 本地 skills + stdio MCP | 公司 MCP 网关 / tool registry；认证、审计、出网与沙箱；技能签名/版本/权限 |
| 运行与存储 | 单进程线程 + SQLite + 本地工件 | 控制面/Worker 分离；Postgres + 对象存储 + 队列（Redis/SQS/Kafka）；租约与心跳；工件加密 |
| API 与身份 | 可选 Bearer token；localhost | API 网关 + OIDC/SAML + RBAC/ABAC + 服务账号；审计导出；CORS/SSO 嵌入 |
| 控制与审批 | Web 控制台 + REST/MCP | 接入公司 IM/审批系统（通知、深链、移动审批）；权限与职责分离；SLA/escalation |
| 可观测 | SSE + 快照 + 事件 | OpenTelemetry trace/metrics/log；日志平台；告警（阻塞超时、预算耗尽、失败率） |
| 部署 | 单机 `python -m agentloom serve` | 控制面 Deployment + Worker Deployment；多租户命名空间；备份/灾备；灰度 |

**不要重写核心来适配平台**：优先实现/替换适配点；如果发现必须改核心协议，先形成契约版本升级方案（事件 schema 版本化、API 版本前缀 `/api/v1`、向后兼容迁移）。

### 9.3 生产化的关键补课（参考实现未覆盖）

- **多副本与租约**：run 调度需要租约/心跳与幂等认领，避免 worker 崩溃后悬挂；本轮参考实现单实例，重启时保守阻塞。
- **安全**：工具在受限容器/远端执行；出网控制；密钥托管；敏感工件脱敏/加密；多租户隔离；防 prompt injection 的纵深防御。
- **治理**：模板/技能评审与发布、能力目录所有者、配额与成本、审计留存、合规删除。
- **可观测**：指标聚合、告警、分布式 trace、运行对比与 SLA。
- **真实 LLM 的鲁棒性**：structured output 重试、token 计数对齐、长时工具调用取消、模型/工具版本变更记录。

---

## 10. 参考实现与验证

### 10.1 现在就能跑的东西

```powershell
# 1) 仅安装 PyYAML（Python 3.11+）
python -m pip install -r requirements.txt

# 2) 启动控制面 + 演示工作流（MCP 工具子进程会随服务启动）
python -m agentloom serve --config agentloom.yaml
# 打开 http://127.0.0.1:8765

# 3) 另一终端跑通证据闭环（自动经过一次环回与人工审批）
python scripts/run_demo.py --scenario resolved
```

- 运行 `scripts/run_demo.py --scenario all` 的 5 个场景（resolved / blocked-at-gate / stuck-then-guide / steer / minimal）可复现：并行取证、一次真实回环、错误 claim 被拒、正确 claim 被独立核验、human gate、报告仅引用 verified facts、护栏阻塞与引导恢复。本机实测 5/5 场景、211/211 场景内检查通过。
- MCP 接入：`python -m agentloom mcp`（stdio）；CLI：`python -m agentloom validate <file>`、`python -m agentloom run ...`。
- **独立验收结果（2026-12-20）**：`python scripts/verify_acceptance.py` → **172 passed / 0 failed / 0 error / 0 skipped**（102.5s，14 组）；覆盖 DSL/图与环、fork/join、控制面与并发、证据/verifier、上下文隔离/裁剪/注入、事件/SSE/重启恢复、MCP/CLI/Provider 全链路、对抗场景与真实 Chrome CDP UI UAT；仍发现并修复 2 个真实缺陷（D1 重试 `last_error` 未回填、D2 join 后下游 `branch_results` 丢失），无未解决 P0/P1。完整矩阵、修复闭环、未覆盖项与残余风险见 [verification-report.md](verification-report.md)；详细演示步骤见 [demo-walkthrough.md](demo-walkthrough.md)。

### 10.2 参考实现边界（如实声明）

**已实现（v0.1）**：显式图 + 环、平面 fork/join、human gate、访问/预算/无进展护栏、重试/超时、pause/resume/cancel/steer(interrupt)/decide/retry、事件日志+快照+重启恢复、证据账本与 verifier 权限、ContextPacket/manifest/裁剪、Skills/MCP stdio、OpenAI-compatible + 模块 Provider、MCP 控制服务、CLI、Web 控制台、demo 与验收测试（以验证报告为准）。

**未实现 / 生产化待办**：高可用与多副本、Postgres/队列、OIDC/RBAC、多租户、OTel/指标、工具沙箱/出网控制、技能签名与组织级能力治理、嵌套 fork/子图/动态任务板/脚本逃生舱、二进制工件、多 verifier/quorum、SLA 审批提醒、成本计费映射、真实 LLM 的线上压测。**请勿把参考实现直接暴露在不可信网络或用于无人值守的高风险写操作**；PoC 用只读工具或人工 gate 起步。

### 10.3 验收关注点

1. 证据链：错误假设被真实拒绝、升级后的 claim 才能进最终结果；伪造 quote 无法变成 verified。
2. 环：能收敛；相同无进展会阻塞；无界循环不会烧穿预算；人工引导可改变下一轮。
3. 控制面：暂停/恢复/取消/中断重跑/审批/重试在真实 HTTP 与浏览器上可用；状态、事件、耗时与阻塞和实际一致。
4. 共享能力：技能按节点载入、未授权工具不可调、MCP 失败不伪造结果。
5. 可移植性：仅替换 Provider/Capability 即可接不同模型/工具；宿主 Agent 能用 MCP 完成“拆解→校验→保存→启动→等待→介入→取结果”。
6. 诚实性：文档与实现一致；未覆盖项明确标注。

---

## 11. 关键取舍（ADR 摘要）

| 决策 | 备选 | 选择理由 | 代价 / 何时重审 |
|---|---|---|---|
| 显式图 + outcome 转移，而非任意编排脚本 | DSH 式 JS 脚本、BPMN 引擎 | 可静态检查、可持久化、可展示“当前步骤”、统一施加预算/审批；可复用资产 | 动态拓扑表达力弱；需要动态任务板/嵌套子图时扩展，而不是回到不可恢复脚本 |
| 环允许但强护栏（访问/预算/无进展/人审） | 禁止所有环（DAG）；或自由循环 | 真实排障/验证天然是迭代的；无环会逼用户手工重跑；自由循环不可控 | 护栏阈值需要按流程调参；对无意义重试可能过早阻塞，但可 `retry` 放宽 |
| 事实以证据账本 + 独立 verifier 为一等公民 | 仅靠系统提示词/模型自检；或直接把所有输出当事实 | 可程序判定的交给程序；角色分离降低自证与放水；可审计、可纠正 | 增加 verifier 节点延迟/token 与设计成本；低风险任务可精简（只用确定性证据复核与人工 gate） |
| 平面 fork/join（v1） | 通用 token 网/嵌套 join | 静态可验证、行为可预测、实现可靠；覆盖源码/日志并行取证等主场景 | 复杂嵌套需拆成多个 run/后续子图版本 |
| 单进程 Python + SQLite + 文件 + 线程 | Temporal/LangGraph + Postgres/Redis | 零重依赖，易嵌入公司环境/PoC；通过事件溯源与适配边界保留迁移路径 | 非高可用、单机吞吐有限；生产化需控制面/Worker 分离（见移植指南） |
| 事件溯源 + 周期快照 + 公开投影 | 纯内存、纯 DB 表状态 | 审计/回放/恢复/SSE 一致；快照让读取简单；控制动作天然入账 | 需要状态序列化与 schema 演进纪律；事件不能随手改 |
| Human gate 是图节点，不是外挂弹窗 | 工具审批/IM 提醒外部化 | 可等待、可恢复、可审计、可路由后续 outcome；超时≠批准 | 会阻塞整个 run（v1），高并发独立分支需后续按分支粒度 gate |
| 共享能力统一注册，但按节点白名单 | 全局工具全开放；或每个 Agent 各配一份 | 复用 + 最小权限 + 可审计；技能渐进披露省 token | 模板作者需维护技能/工具声明；能力目录生产化需治理 |
| MCP as host bridge / stdio | 只提供私有 SDK 或只 REST | MCP 是公司 Agent 平台较通用的接入方式；REST 覆盖其余 | MCP 传输 v1 仅 stdio；远程 MCP/HTTP 网关由基础设施补 |

---

## 12. 演进路线

- **P0（当前，已交付参考实现）**：单机控制面、显式图/环/fork-join、证据账本+verifier、共享 Skills/MCP、人机门、实时控制台与 MCP 入口、演示与验收测试。
- **P1（团队试点，建议 1–2 个季度）**：Postgres + 对象存储 + 队列/Worker、OIDC/RBAC 与多租户、工具沙箱/网关、OTel 指标与告警、嵌套子图/动态任务板、审批 IM 集成、审计导出/签名、真实 LLM 适配与压测。
- **P2（平台化）**：成本/配额治理、模板与能力目录市场、多 verifier/quorum、SLA/escalation、策略引擎（谁可运行哪些能力/节点）、replay-based 回归、证据包对外交付。
- **不建议的演进方向**：把任意脚本/任意工具全开放给模型而不加边界；把“已验证事实”交给模型自评；为了吞吐牺牲可恢复状态与审计；把参考实现直接当作生产高可用平台。

---

### 附：相关文档

- [contracts.md](contracts.md)：DSL、信封、Claim 状态机、HTTP API、SSE、Provider/Capability 接口与验收清单（接口冻结版）
- [context-integrity.md](context-integrity.md)：抗幻觉威胁模型、状态机与嵌入式证据清单
- [porting-guide.md](porting-guide.md)：公司内部平台适配、部署拓扑、安全、迁移步骤与验收
- [workflow-spec.md](workflow-spec.md) / [authoring-playbook.md](authoring-playbook.md)：DSL 参考与任务→工作流方法论
- [research/dsh-patterns.md](research/dsh-patterns.md)：DSH 本机版本机制与边界调研
- [demo-walkthrough.md](demo-walkthrough.md) / [verification-report.md](verification-report.md)：复现路径与真实验证记录
