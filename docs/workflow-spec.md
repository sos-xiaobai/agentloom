# AgentLoom 工作流 DSL 参考（schema_version: 1）

> 适用：v0.1 参考实现（`agentloom/spec.py`、`agentloom/json_schema.py`、`agentloom/engine.py`）。  
> 规范来源：`docs/contracts.md` §3、§4、§7、§8；本文是作者向参考，实现细节（字段允许值、错误码、警告）按最终代码校准，见 §12 与 §14。  
> 配套：`docs/authoring-playbook.md`（怎么拆任务、写工作流）、`docs/context-integrity.md`（claim 与证据规则）。

## 1. 总览

工作流是 **YAML 显式图**：`nodes`（节点）+ 每个节点的 `next`（outcome → 目标）。允许环；所有转移可静态校验；运行受预算、访问次数与无进展检测约束。Agent 节点调用 Provider，以**统一信封**返回 `outcome`、`claims` 等；Tool 节点调用 MCP 能力；`human_gate` 阻塞等待人工决定；`fork`/`join` 做平面结构化并发；`end` 结算 run。

- 文件约定：`*.workflow.yaml`（`workflows/` 下），经 `/api/v1/workflows` 保存为版本；也可用 `python -m agentloom validate <file>` 离线校验。
- 校验入口：`POST /api/v1/workflows/validate`，请求 `{spec}`，返回 `{valid, errors[], warnings[], normalized?, spec?, edges?}`（`normalized` 与 `spec` 是同一份规范化内容）；**非法也返回 200**（`valid:false`），不抛 500。保存非法 spec 返回 422。
- `errors[]`/`warnings[]`：`{path, code, message}`。`code` 是稳定大写字符串（如 `MISSING_FIELD`、`UNKNOWN_TARGET`、`BRANCH_ESCAPE`）。
- **字段是严格校验的**：未知顶层字段、未知节点字段、未知 policy/input 字段都会报 `UNKNOWN_FIELD`（或相应 `INVALID_FIELD`），不会静默忽略。`schema_version`、`version`、`title` 可省略（默认 1 / 1 / name）；节点 `type` 可省略（默认 `agent`），`title` 可省略（默认 id）。
- 最小骨架：

```yaml
schema_version: 1
name: my-review
version: 1
title: 最小审查
entry: intake
nodes:
  - id: intake
    type: agent
    title: 受理
    instructions: "阅读问题：{{ inputs.bug_report }}"
    next: {done: finish}
  - id: finish
    type: end
    summary: "完成：{{ inputs.bug_report }}"
inputs:
  bug_report: {type: string, required: true}
```

## 2. 顶层字段

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `schema_version` | integer | 否 | `1` | 仅支持 `1`；其他值报 `UNSUPPORTED_SCHEMA_VERSION` |
| `name` | string | 是 | — | `^[a-z][a-z0-9-]*$`；稳定标识；工作流版本按 name 聚合 |
| `version` | integer | 否 | 文件缺省 1；保存 API 省略则自动取 `next` | 正整数；历史版本保留 |
| `title` | string | 否 | `name` | 展示名；非空字符串 |
| `description` | string | 否 | — | 用途、适用条件、证据标准摘要 |
| `tags` | string[] | 否 | `[]` | 目录检索 |
| `entry` | string | 是 | — | 起始节点 id，必须存在 |
| `inputs` | map | 否 | `{}` | 输入声明，见 §6 |
| `state` | object | 否 | `{}` | 初始 run 状态（JSON 对象，浅层键值）；模型/工具可用 `state_patch` 更新 |
| `policy` | object | 否 | 见 §8 | 预算与护栏 |
| `nodes` | list | 是 | — | 非空节点数组；id 唯一 |

顶层不允许额外字段（`UNKNOWN_FIELD`）。`title` 缺省用 `name`；`description` 缺省空串。

## 3. 节点通用字段

| 字段 | 适用 | 说明 |
|---|---|---|
| `id` | 全部 | `^[a-z][a-z0-9_]*$`，≤64 字符；唯一；不得以下划线开头（保留给内部） |
| `type` | 全部 | `agent \| tool \| human_gate \| fork \| join \| end`；缺省 `agent` |
| `title` | 全部 | 展示用；缺省取节点 `id` |
| `description` | 全部 | 可选字符串；节点说明，仅元数据/展示，不进入上下文、不参与权限判断 |
| `role` | agent 等 | 仅展示/提示用，不参与权限判断 |
| `provider` | agent | 选用的 Provider 名；缺省用 `default_provider` |
| `instructions` | agent（gate 用 `prompt`） | 节点指令；支持模板；建议写清目标、证据标准、outcome、禁止事项与不确定时的出口 |
| `skills` | agent | 显式载入正文的 skill 名列表；`"*"` 表示全部；默认不载入 |
| `capabilities` | agent | 允许 tool-calling 的 MCP 能力；支持 `mcp:<server>/<tool>`、`mcp:<server>/*`、`mcp:*`、`*`；未列出则不可调用；重复项报错 |
| `output_schema` | agent | 约束信封 `data` 的 JSON Schema 子集（§11）；校验失败按 attempt 失败重试 |
| `timeout_s` | agent / tool | 单次尝试超时（秒），`(0, 86400]`；缺省 agent 120 / tool 60；超时记为 `timed_out`，可重试 |
| `max_attempts` | agent / tool | 单节点每次访问的总尝试次数（含首次），`1..10`；默认 1；LLM 节点建议 2–3 |
| `backoff_s` | agent / tool | 重试退避秒数，`0..60`；默认 0 |
| `context_artifact_chars` | agent | 每个工件注入上下文的预览字符数，`0..4000`；默认 500；超出截断并标 `…[truncated]`；0 表示不给预览 |
| `verify_claims` | agent | `true` 时允许本节点提交 `claim_verdicts`（仍不得验证本节点 `author_node` 产生的 claim）；默认 `false` |
| `max_visits` | agent / tool | 节点级访问上限（≥1），覆盖 `policy.max_visits_per_node`；gate/join/fork/end 不允许设置 |
| `next` | 非 fork/end | outcome → 目标节点映射；必须有 `next`（除 fork/end） |
| `status` | end | `completed`（默认）或 `failed` |
| `summary` | end | 结算摘要；支持模板；缺省取最近一个非 end 节点的 `summary` |
| `capability` | tool | 必填；`mcp:<server>/<tool>`（单工具，不支持通配） |
| `arguments` | tool | 参数映射；字符串值递归做模板替换；非字符串原样传递 |
| `prompt` | human_gate | 给审批者的说明；支持模板；应展示证据/未验证项/选项后果 |
| `decisions` | human_gate | `[{id, label, description?}]` 或字符串简写；id 唯一、匹配节点 id 规则、不能是保留 outcome；`next` 必须覆盖每个 id |
| `branches` | fork | 分支入口节点 id 数组；非空、不重复；各分支节点集互斥 |
| `join` | fork | 汇合节点 id，必须是 `join` 类型 |

**节点类型与允许字段**（`spec.py` 的 `NODE_ALLOWED`，严格校验，多写即 `UNKNOWN_FIELD`）：

- `agent`：`provider`、`instructions`、`skills`、`capabilities`、`output_schema`、`verify_claims` 等及通用字段；
- `tool`：`role`、`capability`、`arguments`、`output_schema`、`timeout_s`、`max_attempts`、`backoff_s`、`max_visits`、`verify_claims`、`next`；无 LLM 上下文；
- `human_gate`：`prompt`、`decisions`、`next`；无 `provider`/`capabilities`；
- `fork`：`branches`、`join`；**不得有 `next`**；
- `join`：`next`（通常 `{done: ...}`）；无 `branches`；`entry` 不能是 join，join 不能位于分支内；
- `end`：`status`、`summary`；**不得有 `next`**。

## 4. 节点类型

### 4.1 `agent`

调用 Provider，返回统一信封；`outcome` 决定转移；`data` 必须通过 `output_schema`（若给出）；`finding` 必须至少一条 evidence。`skills` 与 `capabilities` 是白名单：未载入的 skill 正文不会进入上下文，未授权的工具不可调用。

```yaml
- id: synthesize
  type: agent
  title: 汇总证据并提出候选根因
  role: synthesizer
  # provider: internal            # 省略用 default_provider；示例名按配置替换
  instructions: |
    基于当前 claim 账本与工件提出候选根因；finding 必须引用 artifact + quote。
    证据不足时写 hypothesis，并把缺口写入 open_questions；需要上板时 outcome 用 needs_bench。
  skills: [firmware-evidence, uart-triage]
  capabilities: [mcp:firmware/repo.read, mcp:firmware/log.timeline, mcp:firmware/repo.search]
  output_schema:
    type: object
    properties:
      phase: {type: string}
      needs_bench: {type: boolean}
    required: [phase]
    additionalProperties: true
  timeout_s: 90
  max_attempts: 2
  backoff_s: 0.5
  context_artifact_chars: 800
  max_visits: 2
  next:
    done: verify_claims
    needs_bench: bench_gate
    error: failed_end
```

### 4.2 `tool`

调用一个 MCP 能力；`arguments` 可为映射并支持递归字符串模板。MCP 返回值归一化为信封：`outcome` 默认 `done`，可由 `structuredContent.outcome` 给出；工具返回的 artifacts 由运行时落盘、分配 `art_...`；`isError`/异常按失败处理（重试 → `error`/blocked），不得伪造成功。工具节点没有 LLM 上下文；工具返回的文本只是数据/工件。

```yaml
- id: extract_timeline
  type: tool
  title: 抽取 UART 日志时间线
  capability: mcp:firmware/log.timeline
  arguments:
    log_path: "{{ inputs.log_path }}"
    window_ms: 500
  timeout_s: 30
  max_attempts: 2
  next:
    done: parallel_scan
    error: failed_end
```

### 4.3 `human_gate`

到达后 run → `blocked`，节点 `waiting`，创建 `human_gate` blocker（事件 `node.waiting_human` + `blocker.opened`；`node.blocked` 用于非 gate 阻塞）；期间不派发新节点（在途任务允许收尾）。`/api/v1/runs/{id}/decisions` 提交 `{blocker_id, decision, comment?, data?}` 后：以 decision id 为 outcome、comment 为 summary、data 为人工附加数据继续。`next` 必须覆盖每个 decision id；可额外包含 `error`/`default`；其他未知键报 `GATE_UNKNOWN_TRANSITION`，漏映射报 `GATE_DECISION_UNMAPPED`。`prompt` 必须非空；没有超时自动批准。

```yaml
- id: review_gate
  type: human_gate
  title: 人工审批：是否生成最终结论
  prompt: |
    请核对：verified / supported（待验证）/ 冲突 / open_questions。
    选择 approve 表示按已验证事实生成报告；reject 将退回 synthesize 并把你写的意见带入上下文；
    needs_bench 表示当前证据不足以确认根因，转上板/补充数据，不生成最终结论。
    verified 不会因批准而增加——批准只决定路由。
  decisions:
    - {id: approve, label: 批准继续, description: 只按 verified 事实生成报告}
    - {id: reject, label: 退回补证, description: 带着意见回到 synthesize}
    - {id: needs_bench, label: 要求上板, description: 记录待验证项并终止本轮}
  next:
    approve: report
    reject: synthesize
    needs_bench: bench_gate
```

### 4.4 `fork` 与 `join`（v1 平面结构）

`fork` 同时启动分支入口；分支各自执行，全部到达 `join` 后 join 执行一次；`join` 及其下游 Agent 的上下文可读取最近一次 join 的 `branch_results`（下一次 fork 重置；由 `context.branch_results`/user prompt 呈现）；`max_parallel` 限制整个 run 的在途 agent/tool 任务数（超出排队）。分支产生的 claims/artifacts 进入同一账本，join 不是“合并 claim”动作。**v1 约束**（违反报 error，阻止保存/启动）：

- 分支内只能有 `agent` / `tool`；不允许嵌套 `fork`（`NESTED_FORK_UNSUPPORTED`）、`human_gate`、`end`（`BRANCH_NODE_TYPE`）或经过其他 `join`（`BRANCH_JOIN_MISMATCH`）；
- 各分支节点集合必须互斥（`BRANCH_OVERLAP`；允许分支内部有自己的菱形）；分支入口不能重复（`BRANCH_DUPLICATE`）、不能是 join（`BRANCH_IS_JOIN`）、只能 agent/tool（`BRANCH_TYPE`）；
- 分支内节点所有 `next`（含 `error`/`default`）只能落在本分支内或 `join`（`BRANCH_ESCAPE`）；分支节点不得有来自分支外的入边（`BRANCH_EXTERNAL_ENTRY`）；`join` 只能由本 fork 的分支到达（`JOIN_EXTERNAL_ENTRY`）；`fork` 只能指向自己的分支入口；
- 每个分支至少有一条路径能到达 `join`（`BRANCH_JOIN_UNREACHABLE`）；`branches` 至少 1 个（`BRANCH_COUNT`），只有 1 个分支给 warning `SINGLE_BRANCH_FORK`；
- `join` 只属于一个 fork（`JOIN_REUSED`）；`join` 必须是 join 节点（`FORK_JOIN_NOT_JOIN`）；`join.next` 不能回到自身或自己的分支节点（`JOIN_REENTERS_BRANCH`）；无 fork 引用的 join 给 warning `JOIN_WITHOUT_FORK`；`entry` 不能位于分支内（`ENTRY_INSIDE_BRANCH`）。

```yaml
- id: parallel_scan
  type: fork
  title: 并行取证（源码 ∥ 日志）
  branches: [code_scan, log_scan]
  join: merge_evidence

- id: code_scan
  type: agent
  title: 源码与配置取证
  role: code_analyst
  skills: [uart-triage, firmware-evidence]
  capabilities: [mcp:firmware/repo.read, mcp:firmware/repo.search]
  next: {done: merge_evidence, error: merge_evidence}
- id: log_scan
  type: agent
  title: 日志取证
  role: log_analyst
  skills: [uart-triage, firmware-evidence]
  capabilities: [mcp:firmware/log.timeline, mcp:firmware/repo.read]
  next: {done: merge_evidence, error: merge_evidence}

- id: merge_evidence
  type: join
  title: 汇合分支结果
  next: {done: synthesize}
```

> **分支失败的运行时语义**：分支内节点重试耗尽后若**没有** `next.error` → run `blocked` + `node_error`（blocker.node_id 为失败分支节点），该分支 token 保留，`/retry` 后重跑；join 不执行。若 `next.error` 指向 `join` → 该分支以 `outcome="error"` 到达，join 仍等所有分支到达后执行，`branch_results[<分支入口>]` 记 `{status:"failed", outcome:"error", error:"…"}`（成功分支为 `status:"completed"`）；join 自身 outcome 恒为 `done`，后置节点可从 `branch_results` 判断失败。分支 `error` 指向本分支内部节点则按普通转移继续。join 运行时只认 `next.done`（缺省回退 `next.default`）；`join.next` 的 `error` 不参与运行时路由。`max_parallel` 是对整个 run 的在途 agent/tool 任务数限流，超过的分支 token 在 pending 队列排队。

> 同一违规形态可能命中多个校验码（例如“分支节点跳到 end”先由 `BRANCH_NODE_TYPE` 拦截，跳到其他 join 由 `BRANCH_JOIN_MISMATCH` 拦截；`BRANCH_ESCAPE` 用于分支节点跳到本分支/当前 join 之外且未命中前述规则的目标）。**具体以 `spec.py` 校验结果为准**；无论哪个码，保存/启动都会被阻止。

### 4.5 `end`

到达即结算 run：`status: completed` → `completed`；`status: failed` → `failed`（`run.error.code="WORKFLOW_FAILED"`，message 为 summary）。`summary` 支持模板，缺省取最近一个非 end 节点输出的 `summary`；`run.result.data` 取最近一个非 end 节点的 `data`。分支内禁止 end。`end` 节点不受预算/墙钟检查阻拦，即使超限也能结算。

```yaml
- id: finish
  type: end
  status: completed
  summary: "已完成证据闭环：{{ inputs.bug_report }}"
- id: failed_end
  type: end
  status: failed
  summary: "执行失败，请查看 blocker 与事件日志。"
```

## 5. 转移：`next` / outcome / `error` / `default`

- `next` 是 `outcome -> 目标节点 id` 的映射。业务 outcome 由节点决定：Agent 来自信封 `outcome`（缺省 `done`）；Tool 来自 `structuredContent.outcome` 或 `done`；Human gate 为 decision id；join 为 `done`。
- `error`：Agent/Tool 重试耗尽或执行异常后的路由；`default`：未匹配业务 outcome 的兜底。二者是保留名，不能作为业务 outcome（信封 `outcome` 为 `default`/`error` 校验失败；gate decision id 也不得使用）。
- 未匹配 outcome：有 `next.default` → 走 `default`；否则 `blocked` + `unhandled_outcome`（保留 token 供 retry/steer）。
- 执行失败：重试耗尽后若 `next.error` 存在 → 走 `error`；否则 `blocked` + `node_error`。
- 非 `end`/`fork` 节点必须有 `next`；`fork`/`end` 不得有 `next`。`next` 的目标（含 `error`/`default`）必须存在。`next` 键只允许字母、数字、下划线、点、冒号、连字符，且无首尾空白。gate 的 `next` 必须覆盖每个 decision id，可额外包含 `error`/`default`，其他键报错。

```yaml
next:
  done: verify_claims          # 业务 outcome
  needs_rework: synthesize     # 环回
  verified: review_gate
  default: verify_claims       # 未匹配业务 outcome
  error: failed_end            # 重试耗尽/异常
```

## 6. `inputs` 与运行输入

- `inputs.<name>` 字段：`type`（`string|integer|number|boolean|object|array`）、`required`（默认 false）、`enum`、`default`、`description`。
- 输入名须匹配 `^[a-z][a-z0-9_]*$`；`type` 必填；`default` 必须满足 `type` 与 `enum`（校验 spec 时报 `INVALID_INPUT_DEFAULT`）；未知声明字段报错。
- 启动 run 时：缺 `required`（`REQUIRED_INPUT_MISSING`）、类型不匹配（`INPUT_TYPE_MISMATCH`）、枚举不符（`INPUT_ENUM_MISMATCH`）、**未知输入键**（`UNKNOWN_INPUT`）→ 422 `INPUT_INVALID`（details.errors 列出逐项原因；不创建 run）；`default` 在启动前填入；未声明的输入不能传入。
- 例：`bug_report: {type: string, required: true}`；`board: {type: string, enum: [uart, i2c], default: uart}`；`retries: {type: integer, default: 2}`。
- 输入应只放任务参数（问题单、板卡、版本、路径等），不要把“期望答案”作为输入塞给模型。

## 7. 模板语法

支持 `{{ inputs.x }}`、`{{ state.x }}`、`{{ run_id }}`、`{{ visit }}`、`{{ attempt }}`（占位符内允许空白与多级点号路径，标识符 `[A-Za-z_][A-Za-z0-9_]*`）；缺失键替换为空串；嵌入在长文本中的非字符串值 JSON 序列化后插入；**不支持表达式、函数、条件、默认过滤器或代码**。可用于 `instructions`、gate `prompt`、tool `arguments`、`end.summary` 等；在运行/尝试时渲染（`visit`/`attempt` 为当前值）。

- **整值占位符保留类型**：tool `arguments` 的递归渲染使用 `spec.render_value()`：若整个字符串恰为 `{{ inputs.limit }}`，结果保留原值类型（如整数 `50`、布尔、对象）；缺键则得到空串。文本内嵌占位符总是得到字符串。`instructions`、gate `prompt`、`end.summary` 等文本字段用 `spec.render_template()` 按字符串渲染。

```yaml
instructions: |
  问题单：{{ inputs.bug_report }}
  板卡：{{ inputs.board }}；当前节点第 {{ visit }} 次访问、第 {{ attempt }} 次尝试。
  当前阶段：{{ state.phase }}；运行 ID：{{ run_id }}。
arguments:
  query: "{{ inputs.board }} overflow"
  limit: 50
```

- 模板不能访问 claims/artifacts/guidance：这些由引擎注入 ContextPacket 的固定分区，**不要**在 instructions 里伪造“事实”；需要引用证据时让模型阅读上下文。
- 需要“如果…则…”逻辑时，用不同 outcome + `next` 路由或拆节点，而不是在模板里写表达式。
- 若文本中需要字面量 `{{`，当前不支持转义；请改写措辞或通过工具/输入传递。

## 8. `policy` 与护栏

```yaml
policy:
  max_steps: 24                # 非 fork、非 end 节点的总访问次数（含重访）
  max_visits_per_node: 3       # 单节点默认访问上限；节点 max_visits 覆盖
  max_agent_calls: 16          # Agent 尝试总数（含重试）
  max_tokens: 200000           # 输入+输出 token 总量上限（上报或估算）
  max_wall_seconds: 1800       # 墙钟上限
  max_parallel: 3              # fork 分支并发上限
  no_progress_limit: 2         # 连续无进展重访阈值
  context_budget_tokens: 8000  # 单次 ContextPacket 预算（system+user 估算合计）
```

- 所有值有默认（上表）。`max_wall_seconds` 可为正数（含小数）；其余必须为 ≥1 的整数；非法值报 `INVALID_FIELD`；未知 policy 键报 `UNKNOWN_FIELD`；`context_budget_tokens < 500` 给 warning `SMALL_CONTEXT_BUDGET`（不拒绝）。
- 派发节点前检查访问上限、步数、Agent 调用数、token、墙钟；超限 → `blocked` + 对应 blocker（`loop_limit_exceeded` / `budget_exhausted`），保留待执行 token，供 `/retry` 放宽后继续。
- 无进展：同一节点在相同 outcome 下再次完成，且自上次完成以来没有新增/变更的 artifact、claim、state 或 guidance → 记一次停滞；达到 `no_progress_limit` → `blocked` + `no_progress`。新增引导/证据/状态变化会重置停滞。**不判断语义进展**。
- 重试：Agent/Tool 异常、超时、输出校验失败 → 未达 `max_attempts` 退避重试（下一次上下文含 `last_error`）；耗尽后 `next.error` 或 `blocked` + `node_error`。
- `/retry` 可带 `extend`（`steps/visits/agent_calls/tokens/wall_seconds` 增量）；未给时默认 `steps+8, visits+2, agent_calls+4, tokens+50000, wall_seconds+120`；传了 `extend` 就只应用给出的键（不叠加默认增量）；不绕过 human gate。
- 计数口径（`engine.py` 实测）：`steps` 计非 fork/end 节点访问，**包含 join 与 human_gate**；`visits` 按 node id 累计（fork/join/gate 也计）；`agent_calls` 为 Agent 尝试数；`tool_calls` 为 tool 节点尝试 + Agent 内工具调用；`tokens` 为上报或估算；`wall_ms` 为全墙钟，`max_wall_seconds` 检查包含 gate/暂停/阻塞等待，只在派发非 end 节点与每次 attempt 前检查（`end` 总能结算）。
- **无进展的真实行为**：新 claim（即使文本/key 与旧 claim 相同，新 claim_id）、verdict 变更（含重复拒绝写入历史）、新 artifact、state 实际变化、guidance、人工决策都会推进 `progress_version`；因此“verifier 每轮驳回 + synthesize 每轮重提”通常先撞 `max_visits`/预算，而非 `no_progress`。`/retry` 清空停滞计数与基线。
- **Steer interrupt**：重跑计入 `agent_calls` 与 tokens，不占 `max_attempts`、不增加 `visits`/`steps`；`max_agent_calls` 已耗尽 → `budget_exhausted`；`pause`/`cancel` 不退预算。
- 失败/阻塞的 attempt 错误码：`PROVIDER_ERROR`、`TIMEOUT`、`OUTPUT_INVALID`、`CAPABILITY_ERROR`、`CAPABILITY_NOT_ALLOWED`、`INTERRUPTED`/`CANCELLED`、`ENGINE_RESTART`；重试耗尽无 `error` 路由 → `NODE_ERROR`；未匹配 outcome → `UNHANDLED_OUTCOME`；预算 → `BUDGET_EXHAUSTED`；步数/访问 → `LOOP_LIMIT_EXCEEDED`；无进展 → `NO_PROGRESS`。
- 参考实现没有单独的“环警告”：默认策略总是有限的，环由预算/访问上限/no_progress 在运行时约束（静态校验只检查图结构、分支约束与可达性）。

## 9. 输出信封（Agent 返回 / Tool 归一化）

```json
{
  "outcome": "done",
  "summary": "一句话结果",
  "data": {},
  "claims": [{
    "id": "local-c1", "key": "root_cause", "kind": "finding",
    "text": "……", "confidence": 0.86,
    "evidence": [{"artifact_id": "art_ab12cd34", "locator": "src/uart.c:41-58", "quote": "……"}]
  }],
  "claim_verdicts": [{"claim_id": "clm_1234abcd", "verdict": "verified", "reason": "……"}],
  "artifacts": [{"kind": "note", "title": "根因备忘", "content": "……", "media_type": "text/markdown"}],
  "open_questions": ["……"],
  "state_patch": {"phase": "verified"},
  "usage": {"input_tokens": 1200, "output_tokens": 340}
}
```

- 字段均可选：`outcome` 缺省 `done`（非空、非保留名）；`summary` 缺省空串；`data` 缺省 `null`；列表缺省 `[]`；`state_patch` 缺省 `{}`；`usage` 缺省由引擎估算（`ceil(len/4)`）。
- `state_patch` 对 `run.state` **浅合并**：顶层键覆盖，值为 `null` 删除该键；`_` 开头的内部保留键不可覆盖——提交此类键会使整次 attempt `OUTPUT_INVALID`（不是静默丢弃）。
- `open_questions` 追加去重到运行级 `run.open_questions`，后续上下文可见。
- `artifacts`：`kind` 自由字符串（`note|source|log|build|test|report|json|...`）；`media_type` 默认 `text/plain`；`content` 必须是 UTF-8 字符串（v1 不支持二进制）。引擎内容寻址落盘、分配 `art_<12hex>`。
- **Claim**：`text` 非空；`kind` ∈ `finding|hypothesis|assumption`（默认 `finding`）；`evidence` 列表；可选 `key`（冲突检测）、`confidence`（0..1）、`id`（本地 id）。`finding` 至少一条 evidence，否则信封校验失败。证据核验：`artifact_id` 存在 + quote 空白折叠后大小写敏感命中 → `grounded`；无 quote → `unchecked`；不命中 → `quote_not_found`；artifact 不存在 → `artifact_missing`。`finding` 至少一条 grounded → `supported`，否则 `unsupported`；`hypothesis`/`assumption` 保持自身状态。
- **Verdict 校验**（仅 `verify_claims: true` 节点）：`{claim_id, verdict: verified|rejected, reason}`，`reason` 必须非空，同一 attempt 对同一 claim 只能一个 verdict。**以下使整次 attempt 输出校验失败（`OUTPUT_INVALID`；不提交该次输出的 claims/artifacts/verdicts/state_patch/open_questions；按重试/`error`/阻塞处理）**：非 verifier 提交非空 verdict（`VERDICT_NOT_AUTHORIZED`）；验证本节点（`claim.author_node`）产生的 claim（`VERDICT_SELF_VERIFICATION`，环回换 attempt 也不行）；verdict 字段非法 / `claim_id` 不存在 / 重复 verdict / 缺 reason（`VERDICT_INVALID`）。**唯一降级情形**：verifier 对非 `supported` 的 claim 提交 `verified` → 该 verdict 被降级为 rejected 并记录原因（不使 attempt 失败）。注意非 supported **包含已 `verified`**：对已 verified 再提交 `verified` 会按契约降级为 rejected（不是幂等重申）；对已 `rejected` 再提交 `rejected` 允许（历史记录）。`rejected` 可拒绝任意未拒绝 claim；已 `verified` 可被后续 verifier 推翻为 rejected。**冲突**：同 `key`、文本归一化后不同、均未 rejected → 活跃冲突。`facts.conflicts` 与上下文 claim 副本的 `conflicts_with` 只列活跃对象；一方 rejected 后上下文清空该对；但 **`RunSnapshot.claims[].conflicts_with` 保留历史冲突记录**（审计/退回解释）；首次发现发 `claim.conflict`。**失败 attempt 的保留物**：校验前已落盘的工具工件保留（`call_capability` 返回的 artifacts、Tool 节点 raw artifacts）；envelope 的 artifacts/claims/verdicts/state_patch 只有整次输出通过校验才落账。
- **校验顺序**（契约）：信封形状 → `outcome` → `output_schema(data)` → claims 声明 → 已授权 verdict；当前实现在 `_normalize_envelope` 内先校验 claims 声明形状，再校验 `output_schema`、再校验 verdict 权限——最终都归 `OUTPUT_INVALID` 并进入重试，错误进下一次 `last_error`。失败 attempt 不提交该次输出；但 Agent 在尝试中通过 `call_capability` 已落盘的工具工件保留。
- 详见 `docs/context-integrity.md` §3 与 `docs/contracts.md` §4。

## 10. Skill / 能力 / Provider 绑定

- **Skills**：`skills/<name>/SKILL.md`，YAML front matter：`name`、`description`、可选 `when_to_use`；正文 Markdown；名称 `^[a-z0-9]+(?:-[a-z0-9]+)*$`。节点 `skills` 显式列名或 `"*"`。Skill 是**上下文知识**（注入上下文），不是可执行工具；共享注册表，按节点载入正文；无效 skill 记入 `catalog.errors`，不使服务崩溃。
- **MCP 工具**：`agentloom.yaml` 的 `mcp_servers` 配置启动；工具 ID 固定 `mcp:<server>/<tool>`。Agent 节点用 `capabilities` 白名单（`mcp:<server>/<tool>`、`mcp:<server>/*`、`mcp:*`、`*`）；Tool 节点用 `capability` 指定单一工具（不支持通配）。未在 `capabilities` 中的工具不会出现在上下文与 `request.tools`，也不可调用。工具发现/启动失败记入 `catalog.errors`；调用失败按能力错误处理（重试/阻塞），不伪造成功。
- **Provider**：`providers.<name>.type: module`（`module` + `class`，无参构造，实例有 `name` 且 `complete(request)` 可调用）或 `openai_compatible`；节点 `provider` 缺省用 `default_provider`。
- 能力白名单在**静态校验**只校验格式（`mcp:` 前缀），不校验该 server/tool 当前是否存在；运行时发现/调用失败按错误路径处理。

## 11. JSON Schema 子集（`output_schema` 与 `inputs` 约束）

参考实现自带轻量校验器（`agentloom/json_schema.py`），不引入 `jsonschema` 依赖。**支持的关键字**：

| 类别 | 关键字 |
|---|---|
| 类型 | `type`：`string \| integer \| number \| boolean \| object \| array \| null`，可为类型名数组 |
| 对象 | `properties`、`required`、`additionalProperties`（布尔或 schema；**默认允许额外字段**）、`minProperties`、`maxProperties` |
| 数组 | `items`（单个 schema；不支持 tuple 形式）、`minItems`、`maxItems` |
| 字符串 | `minLength`、`maxLength`、`pattern`（Python `re.search`） |
| 数值 | `minimum`、`maximum`、`exclusiveMinimum`、`exclusiveMaximum` |
| 枚举/常量 | `enum`、`const` |
| 组合 | `anyOf`、`oneOf`、`allOf`、`not` |
| 注解（不参与校验） | `title`、`description`、`default`、`examples`、`$schema`、`$id`、`$comment`、`comment` |

**不支持**（schema 中出现即报错）：`$ref`、`definitions`/`$defs`、`format`、`patternProperties`、`propertyNames`、`dependentRequired`、`if/then/else`、`prefixItems`、`uniqueItems`、`multipleOf`、`contains` 等。`items` 只接受单个 schema。`additionalProperties` 默认 `true`（因此建议显式写 `false` 来收紧结构）。`output_schema` 只约束信封的 `data`；claims/verdicts 由引擎账本规则校验。`integer` 接受值为整数的 JSON number（如 `1.0`）；`bool` 不是 number。校验失败 → attempt 失败并带 `last_error` 重试。

## 12. 校验与错误码

- `POST /api/v1/workflows/validate` → 200 `{valid, errors, warnings, normalized?, spec?, edges?}`；`POST /api/v1/workflows` 非法 → 422，`error.details.errors` 为同一组校验错误；同名同版本未 `overwrite` → 409；成功 201 `{name, version}`；保存的 spec 规范化后落库，历史版本保留；`version` 省略自动取下一个整数（首次为 1）；`overwrite:true` 仅替换同版本；`validate` 永不因坏 spec 500。
- `errors[]`/`warnings[]` 每条 `{path, code, message}`；`path` 用点号定位：`nodes.<node_id>.next.<outcome>`、`nodes.<node_id>.output_schema`、`policy.<key>`、`inputs.<name>` 等；节点尚未通过 id 校验时用 `nodes[<i>]`。错误按 `(path, code, message)` 排序去重。
- `edges[]`：`{id, from, to, label, kind}`；`kind` 为 `outcome|error|default`，fork 到分支入口的边固定为 `label: "branch", kind: "fork"`（`id` 形如 `e_<fork>_fork_<branch>`）。

**校验错误码（`spec.py`）**：

| 类别 | code |
|---|---|
| 顶层/字段 | `INVALID_SPEC`、`INVALID_YAML`、`UNSUPPORTED_SCHEMA_VERSION`、`INVALID_NAME`、`INVALID_FIELD`、`UNKNOWN_FIELD`、`MISSING_FIELD`、`RESERVED_STATE_KEY`、`INVALID_INPUT_NAME`、`INVALID_INPUT_DEF`、`INVALID_INPUT_DEFAULT` |
| 节点/内容 | `INVALID_NODE`、`INVALID_NODE_ID`、`DUPLICATE_NODE_ID`、`INVALID_NODE_TYPE`、`INVALID_NEXT`、`MISSING_NEXT`、`UNEXPECTED_NEXT`、`UNEXPECTED_FIELD`、`INVALID_CAPABILITY`、`DUPLICATE_CAPABILITY`、`INVALID_SKILL`、`DUPLICATE_SKILL`、`INVALID_DECISIONS`、`GATE_UNKNOWN_TRANSITION`、`GATE_DECISION_UNMAPPED`、`INVALID_OUTPUT_SCHEMA` |
| 目标/入口 | `UNKNOWN_TARGET`、`UNKNOWN_ENTRY`、`INVALID_ENTRY`、`ENTRY_INSIDE_BRANCH`、`NO_END_REACHABLE` |
| Fork/Join | `BRANCH_COUNT`、`BRANCH_DUPLICATE`、`BRANCH_UNKNOWN`、`BRANCH_IS_JOIN`、`BRANCH_TYPE`、`BRANCH_REUSED`、`BRANCH_OVERLAP`、`BRANCH_ESCAPE`、`BRANCH_EXTERNAL_ENTRY`、`BRANCH_JOIN_MISSING`、`BRANCH_JOIN_UNREACHABLE`、`BRANCH_JOIN_MISMATCH`、`BRANCH_NODE_TYPE`、`NESTED_FORK_UNSUPPORTED`、`FORK_JOIN_NOT_JOIN`、`JOIN_REUSED`、`JOIN_EXTERNAL_ENTRY`、`JOIN_REENTERS_BRANCH` |
| 警告（不阻止保存） | `UNREACHABLE_NODE`、`JOIN_WITHOUT_FORK`、`SINGLE_BRANCH_FORK`、`SMALL_CONTEXT_BUDGET` |
| 运行输入（422 `INPUT_INVALID`） | `UNKNOWN_INPUT`、`REQUIRED_INPUT_MISSING`、`INPUT_TYPE_MISMATCH`、`INPUT_ENUM_MISMATCH`、`INVALID_INPUT` |
| 运行输出（attempt 失败） | `OUTPUT_INVALID`；verdict 细分：`VERDICT_NOT_AUTHORIZED`、`VERDICT_SELF_VERIFICATION`、`VERDICT_INVALID` |

```json
{
  "valid": false,
  "errors": [
    {"path": "nodes[0].next.done", "code": "UNKNOWN_TARGET", "message": "next.done 指向不存在的节点 'ghost'"}
  ],
  "warnings": []
}
```

> 上表来自 `agentloom/spec.py` 的最终实现；`OUTPUT_INVALID`/`VERDICT_*` 见 `docs/contracts.md` §4.2 与 §6 的 attempt 错误字段。若代码与本文不一致，以 `docs/contracts.md` 与源码为准并回报 Lead。

## 13. 完整示例

- **完整可运行示例**：`workflows/firmware-defect-triage.workflow.yaml`（intake → timeline → fork(code_scan ∥ log_scan) → join → synthesize → verify_claims → 回环/人审 → report → end；真实使用 tool / agent / fork / join / human_gate / end 与一次环回）。节点、证据与演示见 `docs/demo-walkthrough.md`。
- **最小示例**：`workflows/minimal-review.workflow.yaml`。
- 下面是覆盖六种节点类型的最小完整示例（保存前请以 `python -m agentloom validate` 校验）：

```yaml
schema_version: 1
name: uart-evidence-review
version: 1
title: UART 缺陷证据复核（最小完整示例）
description: 受理→并行取证→合成→独立验证→人审→报告；证据不足走 needs_bench。
tags: [embedded, uart, tutorial]
entry: intake
inputs:
  bug_report: {type: string, required: true, description: 缺陷现象与复现条件}
  board: {type: string, enum: [uart, i2c], default: uart}
  log_file: {type: string, default: logs/field_uart_overflow.log, description: 字段日志路径}
state: {phase: intake}
policy:
  max_steps: 20
  max_visits_per_node: 3
  max_agent_calls: 12
  max_tokens: 120000
  max_wall_seconds: 900
  max_parallel: 2
  no_progress_limit: 2
  context_budget_tokens: 8000
nodes:
  - id: intake
    type: agent
    title: 受理问题单
    role: intake_analyst
    instructions: |
      阅读问题单，给出范围与待核对项。问题单：{{ inputs.bug_report }}；板卡：{{ inputs.board }}。
    skills: [firmware-evidence]
    next: {done: extract_timeline, error: failed_end}
  - id: extract_timeline
    type: tool
    title: 抽取日志时间线
    capability: mcp:firmware/log.timeline
    arguments:
      file: "{{ inputs.log_file }}"
      focus: overflow
    timeout_s: 30
    max_attempts: 2
    next: {done: parallel_scan, error: failed_end}
  - id: parallel_scan
    type: fork
    branches: [code_scan, log_scan]
    join: merge_evidence
  - id: code_scan
    type: agent
    title: 源码与配置取证
    role: code_analyst
    instructions: "只引用工具返回的工件原文；证据不足写 hypothesis。"
    skills: [uart-triage, firmware-evidence]
    capabilities: [mcp:firmware/repo.read, mcp:firmware/repo.search]
    max_attempts: 2
    next: {done: merge_evidence, error: merge_evidence}
  - id: log_scan
    type: agent
    title: 日志取证
    role: log_analyst
    instructions: "核对时间线、计数与条件；只引用日志原文。"
    skills: [uart-triage, firmware-evidence]
    capabilities: [mcp:firmware/log.timeline, mcp:firmware/repo.read]
    max_attempts: 2
    next: {done: merge_evidence, error: merge_evidence}
  - id: merge_evidence
    type: join
    next: {done: synthesize}
  - id: synthesize
    type: agent
    title: 汇总候选根因
    role: synthesizer
    instructions: |
      基于全部 claim 与工件提出候选根因；finding 必须 artifact+quote；缺证据写 hypothesis/open_questions。
    skills: [uart-triage, firmware-evidence]
    capabilities: [mcp:firmware/repo.read, mcp:firmware/log.timeline]
    max_attempts: 2
    backoff_s: 0.5
    max_visits: 2
    output_schema:
      type: object
      properties: {phase: {type: string}}
      required: [phase]
      additionalProperties: true
    next: {done: verify_claims, needs_bench: bench_gate, error: failed_end}
  - id: verify_claims
    type: agent
    title: 独立证据复核
    role: evidence_verifier
    verify_claims: true
    instructions: |
      逐条核对 supported_unverified 的 quote 上下文、反证、条件与证据类型；不确定默认 rejected 并写明缺什么。
    skills: [evidence-review, uart-triage]
    capabilities: [mcp:firmware/repo.read, mcp:firmware/log.timeline]
    max_attempts: 2
    max_visits: 2
    next: {verified: review_gate, needs_rework: synthesize, error: failed_end}
  - id: review_gate
    type: human_gate
    title: 是否生成最终结论
    prompt: |
      请核对 verified / supported / 冲突 / open_questions 后决定。
      approve 只按 verified 事实生成报告；reject 带意见退回 synthesize；needs_bench 转上板。
    decisions:
      - {id: approve, label: 批准继续, description: 按已验证事实生成报告}
      - {id: reject, label: 退回补证, description: 带着意见回到 synthesize}
      - {id: needs_bench, label: 要求上板, description: 证据不足，记录待验证项}
    next: {approve: report, reject: synthesize, needs_bench: bench_gate}
  - id: report
    type: agent
    title: 生成最终报告
    role: reporter
    instructions: "只基于 verified claim 写报告；未验证项列入 open_questions，不得写成事实。"
    skills: [firmware-evidence]
    max_attempts: 2
    next: {done: finish, error: failed_end}
  - id: finish
    type: end
    status: completed
    summary: "证据复核完成：{{ inputs.bug_report }}"
  - id: bench_gate
    type: end
    status: failed
    summary: "证据不足，未确认根因；需上板或补充证据。"
  - id: failed_end
    type: end
    status: failed
    summary: "执行失败：请查看事件日志与 blocker。"
```

## 14. 限制与实现校准

**v1 有意不支持**：嵌套 fork / join；分支内 `human_gate`、`end` 或嵌套 fork；子工作流；并行 map；任意代码/脚本节点；模板表达式、条件、函数；动态扩权；二进制工件；跨 run 复用 artifact；`$ref`/`format` 等 JSON Schema 高级特性；`uniqueItems`；工作流删除 API。`version` 是整数；`state_patch` 仅浅合并；`findings` 的证据只校验字面回查，不校验语义。

**已按最终 `spec.py` 校准的要点**（v0.1.0）：字段严格校验（`UNKNOWN_FIELD`）；`schema_version`/`version`/`title` 可省略；节点 `type` 默认 `agent`、`title` 默认 id；agent 必须有 `instructions`，gate 必须有 `prompt`，tool 必须有合法 `capability`；gate 的 `next` 必须覆盖每个 decision，并允许额外的 `error`/`default`；`end` 不允许 `next`/`instructions`；分支可以只有一个（warning），空 branches 报错；`fork` 不能有 `next`；`join` 必须有 `next`；`entry` 不能是 join 或位于分支内；未知字段/未知 policy/input 字段均报错；`max_attempts` 1–10；模板整值占位符保留类型；`max_wall_seconds` 允许小数；无“环警告”（默认预算总是有限）。

**已按最终 `engine.py`/`context.py` 校准的运行时行为**（v0.1.0）：

- `steps` 计非 fork/end 节点访问（含 join、human_gate）；`visits` 对 fork/join/gate 也累计；`max_wall_seconds` 含 gate/暂停/阻塞等待，只在派发非 end 节点与每次 attempt 前检查，`end` 总能结算；`/retry` 的 `extend` 上调总限额并清空停滞基线。
- 分支失败：无 `error` 路由 → `blocked(node_error)`，保留分支 token，join 不执行；`error` 路由到 join → join 仍执行，`branch_results[branch].status="failed"`、`outcome="error"`、`error=…`；join 只按 `done`（缺省 `default`）路由。`max_parallel` 限制整个 run 的在途 agent/tool 任务数。
- 无进展：新 claim、verdict 变更、新 artifact、state 变化、guidance、人工决策都会推进 `progress_version`；循环振荡通常先撞 `max_visits`/预算。`no_progress` 不是语义裁判。
- 输出校验失败（含越权/自证/非法 verdict）→ 整次 attempt `OUTPUT_INVALID`、不提交该次 claims/artifacts/verdicts/state_patch/open_questions；`call_capability` 已落盘的工具工件保留；`last_error` 进入下一次 attempt。
- 重启恢复：仅 queued/running → `blocked(engine_restart)`；在途 attempt 记 failed(`ENGINE_RESTART`)，active token 重排；paused/blocked 原样。at-least-once。
- `decide` 记录的 `resolved_by` 固定为 `"developer"`，未绑定认证身份；`steer interrupt` 不增 visits/steps、不占 max_attempts，但计 `agent_calls`/tokens。
- 快照体积：`Attempt.data` 被截断为单字符串 ≤4000 字符 / 总 JSON ≤32768 字符并标注 `…[truncated]`；`run.result.data` 经 `_cap_result_data()` 保留完整（不截断）。大报告应同时落为 `kind=report` 工件：快照的 `nodes.report.attempts[].data` 只保留前 4000 字符，完整正文看 `run.result.data` 或 `GET /artifacts/{id}`。

验收结果：全量 172/172 通过、demo 5/5（211/211 checks），见 `docs/verification-report.md`；若你阅读的版本与代码不符，以 `docs/contracts.md` 与源码为准并回报 Lead。
