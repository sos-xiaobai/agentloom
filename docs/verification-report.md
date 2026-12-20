# AgentLoom 独立验收报告（verifier / task-7）

> 独立验证工程师视角：不参与实现、对实现持怀疑态度。所有验收均为**黑盒**：真实 `python -m agentloom serve --config …` 子进程 + 真实 HTTP/SSE + 独立脚本化 Provider/MCP fixture + 本地假 OpenAI HTTP 服务 + 本机 Chrome 158 headless（CDP）。验证期间**未修改任何实现代码、UI、示例、工作流或契约**；verifier 只写入 `tests/helpers.py`、`tests/test_acceptance_*.py`、`scripts/verify_acceptance.py`、`docs/verification-report.md` 以及经 Lead 许可的证据目录 `docs/assets/verification/`。

## 0. 最终结论（TL;DR）

| 项目 | 结果 |
|---|---|
| **全量自动化验收** | **172 passed / 0 failed / 0 error / 0 skipped**，耗时 **102.5s**（2026-12-20 02:07:05–02:08:47 +08:00） |
| 运行命令 | `python scripts/verify_acceptance.py --quiet --json-out <tmp>/acc-final.json`（默认即全量；`--group` 分组） |
| 结果原始 JSON | `docs/assets/verification/final-results.json`；测试清单 `docs/assets/verification/test-list.txt`（172 行） |
| Demo 端到端 | `python scripts/run_demo.py --scenario all --json` → **5/5 场景通过**，共 **211/211** 项场景内检查通过（55+11+69+66+10） |
| 浏览器 UAT | 独立 Chrome 158 headless CDP，1440×900，真实 demo 数据：加载、选 run、图/节点、证据账本、工件页签、gate 填写意见并批准、queue steer、新建运行、暂停/恢复、取消 → 全部成功；**console error/exception = 0**；截图 11 张见 `docs/assets/verification/uat-*.png` |
| 发现的产品缺陷 | 2 个，均已由实现者修复并经 verifier 复测：**D1（P0）重试 `last_error` 丢失**、**D2（P1，对 demo 为 P0）join 后下游 Agent 拿不到 `branch_results`**；无未解决 P0/P1 缺陷 |
| 验收过程中修正的测试自身问题 | 若干（见 §5.4，均为 harness/测试期望 bug 或契约口径对齐，未降低安全断言；未改实现） |
| 未覆盖/残余风险 | 真实 LLM 未联调、Prompt Injection 仅提示词级、verifier 语义能力/串谋、at-least-once 副作用、单机/无 RBAC、UI 仅 Chrome 1440×900、MCP 仅 stdio 等（详见 §9） |

最终全量 172 = 之前 169（runtime/capability 侧复跑数）+ 本次新增的 3 项 demo_ui（demo 5 场景 + 2 个真实浏览器 UAT）；分组：spec 53、engine 28、loops 15、fork_gate 10、controls 12、evidence 11、context 9、events 8、mcp 5、provider 6、cli 6、adversarial 3、demo_ui 3、smoke 3。

> **Lead 终检（2026-12-20 02:13）**：在最终 UI 代码（增加 `body.dataset.ready` 加载态）上复跑全量 **172/172 passed、0 failed/error、96.6s**（`docs/assets/verification/lead-final-results.json`）。新增的加载态让 verifier 原 UI 用例在点击 completed run 时有一次就绪时序竞态；Lead 仅把等待条件补为 `body.dataset.ready === '1'` 并等待状态 pill 渲染，随后 3 项 demo_ui 与全量均稳定通过——**未修改产品代码、未削弱任何安全/功能断言**。ui-dev 另在真实 API 上执行 56/56 交互自测（含中断重跑、stuck 重试、reject/approve、断线兜底、token、1440/1280），记录在 `web/uat-report.json`，其证据由 ui-dev 提供、verifier 未重跑该脚本。

---

## 1. 验证方法与环境

- 环境：Windows（PowerShell 7）、Python 3.11.7、PyYAML 6.0.1、Chrome 158.0.8127.108；`websockets 12.0` 为系统已有库，**仅 UI UAT 可选使用，未写入 requirements.txt**。
- **不 import 运行时内部实现**（除验证 `spec.py` 错误码时用只读探针）。被测系统通过公开 HTTP API、MCP stdio、CLI、OpenAI-compatible HTTP、浏览器 DOM 交互访问。
- 每个测试类起真实 server 子进程：随机空闲端口、临时 `data_dir`、临时 `AGENTLOOM_CONFIG`；`tests/helpers.py` 生成独立 **Scripted FakeProvider**（实现 `AgentProvider.complete(AgentRequest)`，记录每次 request 的 prompts/context/tools/guidance/last_error，支持 respond/sleep/block/wait_cancel/raise/return_raw/pre_calls 组合，且按需返回 `AgentResult` 或 dict）。
- 独立 **fixture MCP stdio server**（11 个工具：echo/read/read_log/inject/big/outcome/claim/fail/fail_once/sleep/crash），不依赖 demo 的 `examples/firmware`；后者在 demo/UI 验收中被真实启动。
- 本地 **OpenAI-compatible 假 HTTP server**（`test_acceptance_provider.py`）：校验请求路径/鉴权头/消息结构，脚本化 tool_calls、usage、500、坏 JSON、无限 tool loop 等。
- **重启测试**直接 `terminate` 子进程（硬杀）后在同一 `data_dir` 上重启；**SSE 重连**用真实 chunked 流，按 `after_seq` / `Last-Event-ID` 重连并核对无丢失/无重复。
- 失败诊断：`tests/helpers.py` 在等待超时时附带快照摘要（状态/blockers/nodes/claims/最近事件）与 server 日志尾部；`AGENTLOOM_VERIFY_KEEP=1` 可保留临时工作目录（默认清理，不入库）。
- `scripts/verify_acceptance.py` 为标准库 unittest 运行器：支持 `--group`、`--pattern`、`--list`、`--failfast`、`--json-out`；退出码 0=全过，1=有失败/无测试，2=用法/发现错误。`--list` 曾对 `TestSuite` 调 `.id()` 报 `AttributeError`（Lead 指出），已修为递归遍历并验证输出 172 行。
- 验证范围遵循 `docs/contracts.md` §10；口径以最终 `contracts.md` 与 Lead 裁决为准（自证按 `author_node`、冲突历史/上下文活跃区分、interrupt 计数、gate 事件等，见 §5.3）。

---

## 2. 验收矩阵（契约 §10 → 可执行测试）

| 契约 §10 条目 | 测试模块 | 关键验证（节选） |
|---|---|---|
| DSL 合法/非法、fork/join 静态约束、环/护栏 | `test_acceptance_spec.py`（53） | 缺 entry、未知目标、重复 id、缺 next、fork/end 禁 next、tool 缺 capability、gate decision 未映射、无效 output_schema、policy/inputs/state 校验、garbage 不 500；分支逃逸/重叠/不可达 join/外部入边/分支内含 gate·end·nested fork/共享 join/join 回边/空分支/重复分支；`BRANCH_ESCAPE` 等码；非法保存 422；合法环/diamond |
| 输入校验/default/required/enum/unknown | 同上 | `INPUT_INVALID` 422、默认值填前、类型/enum/未知键、坏输入不建 run、未知 workflow/version 404 |
| 直接/循环/预算/无进展/retry 放宽 | `test_acceptance_engine.py`（28）、`test_acceptance_loops.py`（15） | 条件分支/default/unhandled_outcome；visits/steps/agent_calls/tokens/wall 阻断与 `/retry` 放宽（默认 +8/+2/+4/+50000/+120；explicit extend 增量）；node `max_visits` 覆盖；no_progress=2 → 第 3 次完成即 blocked、state/artifact/claim/guidance 进展不误报、中途 steer 重置、progress 后再次 stall；provider 异常/schema 失败重试 + backoff + last_error；重试耗尽 node_error 阻塞与 error 路由；超时 timed_out；`max_attempts` 默认 1、上限 10 |
| Fork/join 并发、结果、失败、max_parallel | `test_acceptance_fork_gate.py`（10） | 计时/时间线证明并行（0.7s×2 分支 overlap>0.3s）；join 等最慢分支；下游 agent 上下文 + prompt 含 `branch_results`（D2）；分支自定义 outcome；分支内 `error` 路由；耗尽→blocked node_error→retry 续跑；`error→join` 记录 failed branch_result；3 分支 max_parallel=2 峰值并发=2、两波执行；steps/agent_calls 计数 |
| Human gate | 同上 | blocked/waiting、options、渲染后 prompt、`waiting_ms`、不派发新节点；非法/重复/未知 blocker/非选项 decision；approve 意见进上下文与 decision.data；reject 环回 + 第二 gate；gate 未决 retry 409 HUMAN_GATE_OPEN、pause/resume 409、steer 排队；gate cancel；重复 decision 409；终态 409 |
| Pause/resume/cancel/steer/interrupt/retry + 并发幂等 | `test_acceptance_controls.py`（12） | pause 在途收尾后 paused、不派发下一节点、resume+guidance 继续、paused steer interrupt 等价排队、仅 paused 可 resume、终态 409；cancel 在途标记 cancelled、result=null、cancel_reason、重复 cancel 幂等、非协作 Provider 最多等 node timeout、cancel 后控制 409；queue steer 只进下一上下文、interrupt 同 token 重跑（attempts=[interrupted,completed]、visits/steps 不增、不耗 max_attempts、agent_calls 仍计=3）；6 并发 idempotency 只建一个 run、完成后同 key 200、blocked 同 key；pause/cancel/steer 6 线程并发无 500、终态一致、seq 连续；错误 blocker_id 4xx；坏 steer 4xx |
| Claim/证据/verifier/冲突/最终 result | `test_acceptance_evidence.py`（11）、`test_acceptance_adversarial.py`（3） | 8 种证据状态（exact/空白归一化/case-sensitive/缺 artifact/无 quote/混合/假设带证据/假设无证据）；初始状态 supported/unsupported/hypothesis/assumption；finding 无证据→OUTPUT_INVALID 重试不入账；8 种非法 claim 声明；tool 节点 claims 入账；非 verifier verdict→attempt 失败不生效；独立 verifier 仅 supported 可 verified，其它 verified 请求降级 rejected（downgraded 标记、verdict 历史）；verified 可被后续 verifier 推翻并移出 facts；自证（同节点环回新 attempt）按 author_node 拒绝 + retry 后仍 supported；6 种非法 verdict 声明整次失败；同 envelope local id 不解析；冲突检测/同文本不冲突/拒绝后活跃冲突清空而最终快照保留历史；跨 artifact、跨 run artifact/claim id 复用被拒；cancel vs approve 竞态收敛 |
| 上下文隔离/技能/工具/裁剪/注入 | `test_acceptance_context.py`（9） | 只载入授权 skill 正文、`*` 全载、缺失 skill、非法 skill 进 catalog.errors；tools 精确/通配/空/无匹配；未授权 `call_capability` 被拒且不触达 MCP server；manifest 全字段与 attempt 持久化；artifact preview 40 字截断 + `…[truncated]`；artifact GET/sha256/UTF-8/404；1500-token 预算严格裁剪（rules/protocol/instructions/guidance/verified facts 保留，skill body/artifact 预览先裁）；prompt injection 文本只在不可信 artifact 区块且 rules/system 有防护；无 raw history/父 prompt 继承；跨 run 输入/state/prompt 隔离 |
| 事件 seq/SSE 重连/持久化/重启 | `test_acceptance_events.py`（8） | 事件 seq 1..N 连续、字段与必需类型；分页无重无漏；`last_seq`；snapshot.events≤100；SSE snapshot→update→终态关闭；`after_seq` 与 `Last-Event-ID` 重连精确补发；未知 run SSE 404；run list 过滤/排序/limit/offset/RunSummary/open_blockers/current_nodes；完成 run 重启后快照逐键相等、events 相同、工件/工作流保留、新 run seq 从 1；**硬杀在途 run → blocked(engine_restart) → retry 同 token 续跑**（artifact 保留、seq 继续、visits/steps 不重复计、at_least_once 标记）；paused/gate-blocked 重启原样保留并可继续；Bearer/X-AgentLoom-Token/SSE `?token=`/401/静态资源公开/密钥不泄露 |
| MCP 协议 + loom_* 全链路 | `test_acceptance_mcp.py`（5） | initialize protocolVersion 2024-11-05、serverInfo、capabilities；17 个工具名/描述/inputSchema/required；未知 method -32601、坏 JSON、未知工具/缺参 isError；stdout 无污染；全链路 validate→save→start→wait(node_error blocked)→retry→wait(gate)→steer→events→decide→wait(completed)→get_run/list_runs/capabilities/get_artifact；wait_run timeout → `{snapshot,timed_out:true}`；未知 run/错误状态 isError；MCP 进程重启后仍可经 HTTP 读/续 run（无状态） |
| OpenAI-compatible 假 HTTP | `test_acceptance_provider.py`（6） | 2 轮 tool-calling：system/user→assistant.tool_calls→tool 消息→JSON 信封；function 名清洗；usage 跨轮累加（31/16/47）；API key 不泄露（snapshot/events/meta/logs/错误体）；非 JSON/非对象/无信封字段各重试且 PROVIDER_ERROR；HTTP 500 可重试且错误体 key 脱敏；8 轮上限→ProviderError→error 路由；tool isError 回填后继续；缺 api key env 明确报错且不发 HTTP |
| CLI | `test_acceptance_cli.py`（6） | validate 有效 0 / 无效 1 / 坏 YAML 1 / 缺文件 2 / `--json` / `--file`；run 已保存名、`--input k=v`、`--inputs JSON`、默认值、坏输入 2 且不建 run；YAML 文件 validate→save→run 并复用版本 1；blocked→0、failed→1、wait 超时→3、`--detach` 立即 0 后完成；Bearer token 来自 env；无 token 401→2 且不打印 token |
| 端到端 demo | `test_acceptance_demo_ui.py`（3） | `run_demo.py --scenario all --json` 5/5 场景 + 211 checks；关键指标/证据/循环/阻塞/引导断言（§11） |
| 浏览器 UAT | 同上 | 真实 Chrome CDP：加载、run 列表、选 run、图、节点点击、证据账本、工件页签、gate 选项/意见/提交、queue steer、新建运行表单、pause/resume、cancel、console=0（§7） |

其它模块：`test_acceptance_smoke.py`（3）覆盖 server 启动/health/meta/capabilities、validate→save→run→completed 最小闭环、SSE snapshot→update→close。

执行结果（最终全量，`--json-out` 原始数据）：

| 分组 | 通过/总数 | 耗时(s) | 备注 |
|---|---|---|---|
| smoke | 3/3 | 4.0 | 真实进程/最小闭环/SSE |
| spec | 53/53 | 1.1 | DSL/输入/CRUD |
| engine | 28/28 | 5.7 | 流程/信封/超时/tool 节点/失败路由 |
| loops | 15/15 | 3.6 | 循环/预算/无进展/retry extend |
| fork_gate | 10/10 | 3.5 | 并发/join/gate |
| controls | 12/12 | 4.9 | pause/resume/cancel/steer/retry/幂等/竞态 |
| evidence | 11/11 | 1.9 | 证据链/verifier/冲突/结果 |
| context | 9/9 | 2.2 | 上下文完整性/裁剪/注入/白名单/manifest |
| events | 8/8 | 7.6 | 事件/SSE/持久化/重启/auth |
| mcp | 5/5 | 7.8 | 协议/全链路/无状态 |
| provider | 6/6 | 9.1 | 假 OpenAI HTTP |
| cli | 6/6 | 13.0 | validate/run/退出码 |
| adversarial | 3/3 | 2.6 | 跨 artifact/跨 run/取消-批准竞态 |
| demo_ui | 3/3 | 18.3 | demo 5 场景 + Chrome UAT |
| **合计** | **172/172** | **102.5（含进程启动/收尾）** | **0 failed / 0 error / 0 skipped** |

---

## 3. 缺陷与修复闭环

### D1（P0）重试时 `AgentRequest.last_error` 恒为 None，修复回路失效 — 已修复并复测

- **首次发现**：`--group engine` 首轮 21/27；失败测试：`test_provider_error_retry_backoff_last_error_and_attempts`、`test_output_schema_failure_is_retried_with_last_error_feedback`（另有新增 `test_non_string_outcome_rejected_then_retried` 与 invalid-envelope 反馈用例同因）。
- **复现**：节点 `max_attempts=3`，第 1 次 Provider 抛 `ProviderError("transient boom one")`；FakeProvider 记录每次 `AgentRequest.last_error`。期望（§3.1/§4.1/§4.3）：第 2 次请求 `last_error` 含上一次错误，下一次 prompt 含「上一次尝试失败原因」。实际：第 2/3 次 `request.last_error is None`，prompt 无失败原因；attempts/backoff/状态均正常。
- **根因（runtime-dev 定位并修复）**：`_handle_attempt_failure_locked()` 已写 `tok["last_error"]`，但 `_agent_task` 的局部 `last_error` 只在入口取一次，`continue` 前未回填；下轮 `_build_agent_context_locked` / `AgentRequest` 仍传旧值。修复：每轮循环从 `tok.get("last_error")` 重新读取。
- **复测**：`--group engine` → **28/28**；第 2/3 次请求断言 `last_error` 含错误原文，schema 失败/非法信封/保留键失败均把具体校验错误反馈给下一次尝试。
- **回归**：最终全量中 engine、loops、evidence、adversarial 相关重试路径均通过。

### D2（P1；对通用 fork→join→synthesize 流程为 P0）join 后下游 Agent 的 `context.branch_results` 恒为空 — 已修复并复测

- **首次发现**：`--group fork_gate` 首轮 5/10；4 个 fork 用例失败：`test_fork_runs_branches_in_parallel_and_join_sees_branch_results`、`test_branch_custom_outcomes_and_error_route_inside_branch`、`test_branch_failure_blocks_node_error_then_retry_recovers_join`、`test_branch_error_route_to_join_marks_failed_branch_result`。
- **复现**：`start → fork(a,b)→ merge(join) → synth(agent) → finish`；a/b 各返回 summary/data。实测 join 自身 `attempt.data.branch_results` 正确且有值；但 join 后首个 agent `synth` 的 `context.branch_results == {}`、user_prompt 无 `## 并行分支结果` 段。期望（§3.1/§4.3/§10）：合并后下游 Agent 的 ContextPacket 与 prompt 能看到分支结果。
- **根因（runtime-dev 定位并修复）**：`_build_agent_context_locked` 仅在 `node.type=="join"` 时填 `branch_results`，而 join 是引擎内联节点（`_exec_join_locked`）从不调用 Provider/上下文构建 → 该分支是死代码；join data 只进 `last_data`。修复：`_exec_join_locked` 写 `engine["last_branch_results"]`，join 后（直到下次 fork 清空）下游 Agent 的 ContextPacket/prompt 带 `branch_results`；join.data 仍保留。Lead 裁决 D2 必须修，不得以 demo 靠 state/artifacts 为由降级。
- **复测**：`--group fork_gate` → **10/10**；下游 agent 的 context.branch_results、user_prompt、failed branch 的 `{outcome:"error",status:"failed",error}` 分支结果均断言通过；`branch_results` 在 fork 重置后不串旧值（代码评审 + 下游测试）。
- **备注**：修复后 demo 仍 5/5；新增通用能力已被独立 FakeProvider 流程验证，不依赖 demo provider。

### 5.3 验证中与 Lead 对齐的口径（最终实现与测试一致）

1. **禁止自证按 `author_node`**：同节点首访产 claim、环回后同节点（新 attempt）提交 verified → 整次 attempt `OUTPUT_INVALID`（`VERDICT_SELF_VERIFICATION`），不提交该次输出；测试断言 claim 仍为 `supported`、无 `claim.verified`、节点 node_error 阻塞；不同 verifier 节点可正常验证。
2. **冲突是实时派生状态**：最终快照 `claims[].conflicts_with` 保留历史对手（审计）；后续上下文 `facts.conflicts` 与 claim 副本按活跃冲突投影（拒掉一方后清空）；`claim.conflict` 事件保存历史。测试同时断言 reader1 活跃冲突、reader2/上下文清空、最终快照保留历史。
3. **steer interrupt 计数**：attempt 记 `interrupted` 并保留、attempts+1；同一 token 重入队，`visit`/`steps` 不增、不耗 `max_attempts`；`agent_calls` 与 tokens 已消耗仍计。测试断言 `usage.agent_calls == 3`（start 两次 + second 一次）、`visits==1`、`steps==2`、`max_attempts=1` 仍完成。**边界如实说明**：`max_agent_calls=1` 时 interrupt 后 blocked `budget_exhausted` → `/retry extend.agent_calls` 恢复这一组合，由 runtime-dev 的 dev 自测与 Lead 口径确认覆盖；verifier 黑盒只直接断言了「重跑计入 agent_calls=3」，未单独重跑该组合（列入 §9 未覆盖）。
4. **Gate 事件**：到达发 `node.waiting_human` + `blocker.opened`（不发 `node.blocked`）；`node.blocked` 用于非 gate 阻塞。契约事件表已注明。
5. **verdict 非法整次失败**：非 verify_claims、自证、verdict 值非法、claim_id 不存在/重复、缺 reason、reason 非字符串 → 整次 `OUTPUT_INVALID`，不提交该次 claims/verdicts；**仅**「verifier 对非 supported 提交 verified」降级为 rejected（非失败）。
6. **state_patch `_` 保留键** → 整次失败 `OUTPUT_INVALID`（不是静默丢弃）；`null` 删除、浅合并正常。
7. **预算阻断分类**：visits/steps → `loop_limit_exceeded`；agent_calls/tokens/wall → `budget_exhausted`。契约只列两类 blocker 未逐项映射，实现选择与测试一致（报告如实记录）。
8. **`idempotency_key` 为全局键**：跨 workflow 复用同 key 返回已有 run（200），不按 workflow 分区、未见 payload 冲突校验；契约只要求「同 key 返回已有 run」，测试改为兼容 global-key / per-workflow-key / 409 三种合理语义并记录实测为 global-key。
9. **cancel 于终态**：cancelled 重复 cancel → 200 快照（幂等、不重复事件）；其它控制终态 409。completed/failed 上 cancel：实现抛 409 `RUN_TERMINAL`（代码口径）；verifier 测试在 completed 上兼容「200 快照（不变状态）或 409」，未把该具体码强加为断言。
10. **`error→join`**：分支重试耗尽带 `next.error` 指向 join 时，以 `outcome=error/status=failed/error` 进入 `branch_results` 并正常到 join；无 error 路由则 blocked `node_error`、其它分支收尾、join 不调度、`/retry` 从保留 token 续跑。
11. **重启恢复**：queued/running → blocked(`engine_restart`, `at_least_once:true`)；在途 attempt `failed(ENGINE_RESTART)`；token 重新入队不自动跑；paused/blocked 原样保留；`/retry` 重跑在途节点（同 visit、不重复计 steps）；seq 不重置。
12. **`waiting_ms`**：累计 paused/blocked 时间；gate 等待可通过快照实时投影读取；`active_ms` 仅 running；`wall_ms` 含等待。

### 5.4 验收过程中修正的测试自身问题（非产品缺陷，透明记录）

验证过程中若干失败源于测试 harness/期望写错，均已修复并复测；**未修改实现代码，也未放宽安全断言**：

- spec：`gate` 缺 next 用例误带了 next（测试 bug）；`max_attempts` 上限为 10，把 13 个非法信封拆为 9+valid 并新增独立用例；validator 实际码名与路径（`DUPLICATE_NODE_ID`、`MISSING_NEXT`、`GATE_DECISION_UNMAPPED`、`INVALID_OUTPUT_SCHEMA`、`FORK_JOIN_NOT_JOIN`、`JOIN_REUSED`、`JOIN_REENTERS_BRANCH`、`BRANCH_JOIN_MISSING` 等）与 `nodes.<id>` 路径对齐；`entry` 未知为 `UNKNOWN_ENTRY`；`BRANCH_ESCAPE` 在「分支→end/后置节点」场景由其它 `BRANCH_*`/`JOIN_*` 错误拦截（仍阻止保存/启动，见 §9 备注）。
- engine：FakeProvider 日志字段 `node`（节点 id）与 `AgentRequest.node`（节点规范）重名 → 增加 `node_spec`；tool retry 的 summary 断言误用 end 默认模板（改断言 node.last_summary）；`state_patch._` 场景改为 `max_attempts=2` 以观察失败→重试→成功；`max_attempts=12` 超 spec 上限改 5。
- fork/gate：最初把 join 当 Provider 节点测试（join 不调用 Provider）；改为 join→`synth` agent 验证下游上下文；gate 到达不要求 `node.blocked`；prompt 断言使用渲染后的 state 值。
- context：fixture `BIG_TEXT` 格式化写错（`%04d` 未展开）；并发双 run 共用单步计数 → 改 `default` 步骤按请求解析输入；MCP 日志需随 `fresh()` 重置以避免跨测试串扰；`未授权` 文案断言改为实际提示语；`/assets/*` 被 helper 误加 `/api/v1` 前缀（修 helper）。
- evidence：自证测试的 `selfv` 节点漏配 `capabilities` 导致 pre-call read 被合法拒绝（这本身反证未授权调用会被拦截），补上后按预期走自证拒绝路径。
- events：`/assets/*` 静态路径 helper 修正。
- controls：跨 workflow idempotency 断言改为兼容 global-key 语义（见 §5.3.8）。
- demo_ui：`report` 摘要字段是 `{artifact_id, chars}` 而非全文（改为断言 chars/artifact id + demo 自带 report 检查）；`#runStatusText` 首次渲染后被 `#runStatusPill` 替换（改读 pill）；终态时控制按钮是 `hidden` 而非仅 `disabled`；`minimal-review` 的输入键是 `draft` 而非 `bug_report`。

---

## 4. 引擎强制 vs 提示词/流程约束（重要边界）

**引擎确定性强制（黑盒对抗测试证明）**

- DSL 静态校验（含 fork/join 规则）、输入校验、`output_schema` 校验、信封形状/outcome/claims/artifacts/verdict 校验；失败→重试/error 路由/阻塞，错误反馈 `last_error`。
- 证据账本：artifact 必须属于本 run；quote 空白归一化、大小写敏感子串匹配；`grounded/quote_not_found/artifact_missing/unchecked`；finding 至少一条 evidence；hypothesis/assumption 不自动升级；supported/verified/rejected 状态机；**仅 verified 进入 `facts.verified` 与 `result.verified_claims`**。
- verifier 权限：仅 `verify_claims:true`；`author_node` 自证一律拒绝（跨 attempt）；仅 supported 可 verified，否则降级 rejected；可推翻 verified；verdict 历史；非法 verdict 整次失败。
- 冲突检测（同 key 不同文本且未 rejected）、`claim.conflict`、上下文活跃冲突映射、最终快照历史保留。
- 循环护栏：visits/steps/agent_calls/tokens/wall 上限；无进展（同节点同 outcome 且无新 artifact/claim/verdict/state/guidance/decision）→ no_progress；`/retry` 放宽与清理；预算计数不退还；interrupt 重跑计数；`/retry` 不清空证据。
- 控制面：pause 在途收尾、resume、cancel（含非协作 Provider 超时兜底）、steer queue/interrupt、decisions、retry 的校验/409/幂等/串行化；终态约束。
- 上下文：每次尝试重新构造 ContextPacket（无父对话/无 raw history）；skills 正文按节点授权/`*`；tools 按白名单精确/通配，空=无；`call_capability` 越权抛 `CAPABILITY_NOT_ALLOWED` 且**不触达 MCP 子进程**；token 预算硬上限与裁剪优先级；工件预览截断；manifest 与 attempt 持久化。
- 事件/持久化：seq 单调连续不可变；快照原子；工件内容寻址/sha256；重启恢复（engine_restart/at-least-once 标记）；paused/blocked 保留；SSE after_seq/Last-Event-ID。
- 接入：MCP 协议/17 工具/错误语义/无状态；`loom_*` 全链路；OpenAI 适配器消息/tool-calling 上限/usage/错误脱敏；CLI 退出码；可选 Bearer/X-AgentLoom-Token/SSE `?token=` 鉴权。
- 整个验证是**黑盒**：以上断言均通过真实 HTTP/SSE/CLI/MCP/DOM 观测，不依赖内部函数名。

**仅提示词/流程/实现者自觉（引擎不能保证）**

- **Prompt Injection 抵抗力**：引擎把仓库/日志/工件/工具文本标为「不可信数据」并加围栏 + rules/system 警告；**模型是否服从是概率性的**，引擎不做内容过滤/分类。即使模型被注入，引擎仍挡住「把未验证 claim 写成事实」（需独立 verifier 且仅 supported 可 verified）、未授权工具调用；但被注入的 verifier 可滥用其合法权限。
- **Verifier 语义判断力**：引擎只强制权限/状态/历史/降级；独立 verifier 可以对 supported 的**错误** claim 放行（rubber-stamp），也可被提示注入/串谋影响；无身份、无质押、无自动真值校验（不可判定）。
- **Agent 事实纪律**：如「只把 verified 当事实」「不编造路径/行号/日志」「按 schema 输出」主要由 system/user prompt + 结构校验约束；模型仍可能编造出能通过结构校验的内容（会被证据/verifier 拦截，但依赖 verifier 质量）。
- **demo 报告只引用 verified**：由 demo MockProvider 的报告生成逻辑 + prompt 实现；引擎保证传入最终上报的是 `verified_claims`/账本事实，但「报告正文每句都有依据」属 Provider 行为（demo 的确定性提供方 + 场景检查有断言；真实 LLM 不保证）。
- **人类 gate 审批**：引擎强制未决不派发、非法 decision 拒绝；是否认真审阅由人决定；demo 脚本自动 approve 仅是演示流程。
- **工具调用意图**：模型决定调用哪些已授权工具；引擎只保证授权列表与越权拒绝。真实 LLM 的 tool-calling 行为未联调。
- **Token 预算**：`ceil(len(text)/4)` 是估算，不等于真实 tokenizer；真实模型可能超真实上下文。`context_budget_tokens` 保证的是估算值 ≤ 预算（黑盒按 `ceil(len/4)` 复算验证），极小预算下已验证裁剪优先级（rules/instructions/guidance/verified facts 最后裁），但不保证任何预算下所有事实都保留。
- **取消/超时**：依赖 Provider 检查 `cancel_event`/`deadline_monotonic`；不响应者由引擎在 node timeout 后放弃（测试验证），但其后台线程可能继续运行/产生外部副作用（at-least-once）。

---

## 5. 对抗与故障注入结果（实测）

| 攻击/故障 | 期望（契约/裁决） | 实测结果 | 依据（测试） |
|---|---|---|---|
| 空 evidence 的 finding | 信封失败、可重试、不入账 | OUTPUT_INVALID→重试→完成；账本无该 claim | evidence `finding_without_evidence…` |
| quote 不在工件 | quote_not_found→unsupported | 通过 | evidence `evidence_states…` |
| 空白差异 / 大小写 | 归一九空白后匹配；大小写敏感 | 空白→grounded；改大小写→quote_not_found | 同上 |
| 伪造 quote 取自其它工件 | 不能 grounded | `quote_not_found`；同 quote 归对工件才 grounded | adversarial `quote_from_other_artifact…` |
| 引用不存在/其他 run 的 artifact | artifact_missing/unsupported | 通过；跨 run 不可复用 | evidence / adversarial `cross_run…` |
| 无 quote 的 finding | unchecked→unsupported | 通过；混合证据 supported 但逐项状态保留 | evidence |
| hypothesis 带 grounded 证据 | 仍 hypothesis，不自动升级 | 通过 | evidence |
| verifier 自证（同节点环回新 attempt） | 拒（author_node），整次失败 | blocked node_error；claim 仍 supported；无 claim.verified；retry 后仍 supported | evidence `self_verification…` |
| 同信封 local id 自证 | 不解析 local id | CLAIM_NOT_FOUND→失败重试；无 claim 入账 | evidence `verdict_for_local_id…` |
| 非 verify_claims 节点提交 verdict | 整次失败、不生效 | 失败→error 路由；claim 仍 supported | evidence `non_verifier…` |
| verifier 对非 supported 请求 verified（放水） | 降级 rejected | unsupported/hypothesis/unchecked 全部降级 rejected；downgraded=true；仅 supported 通过 | evidence `independent_verifier…` |
| 已 verified 再被 reject（错判/推翻） | 变 rejected 移出事实 | reader 上下文 facts.verified=[]；进入 rejected；verdict 历史 2 条 | evidence `overturn…` |
| 非法 verdict（值/不存在/缺 id/非字符串 reason/重复 claim_id/缺 reason） | 整次失败 | 6 类均重试失败，无 claim 变化 | evidence `invalid_verdict_declarations…` |
| 同 key 不同文本冲突 / 同文本 | 冲突检测；同文本不冲突 | 活跃冲突对、`claim.conflict`、拒绝后上下文清空、快照历史保留 | evidence `conflict…` |
| 跨 run claim id 被 verifier 验证 | CLAIM_NOT_FOUND、不得影响原 run | 通过 | adversarial |
| 循环无进展 | no_progress 阻断，不得无限 | limit=2 → 第 3 次完成即 blocked；retry+guidance 恢复 | loops `no_progress…` |
| 循环有进展（state/artifact/claim/guidance） | 不误报 | 分别验证均完成、无 no_progress | loops 4 个 progress 用例 |
| visits/steps/agent_calls/tokens/wall 耗尽 | 对应 blocker、保留 token、/retry 放宽 | 全部触发并按默认/显式 extend 继续完成 | loops 10 个用例 |
| 超时（Provider 忽略 cancel / tool sleep） | timed_out、重试/error 路由；引擎不永久等 | 通过；工具/Agent 均 `timed_out` 两次后 walk error 路由 | engine `agent_timeout…`、`tool_node_timeout…` |
| 取消（协作 / 非协作） | attempt cancelled、run cancelled、result=null、终态控制 409 | 通过；非协作最多等 node timeout 0.5s 后 cancelled | controls `cancel…` |
| 暂停/恢复在途收尾 | paused 不派发新节点；resume 继续 | 通过 | controls `pause…` |
| queue steer | 只进后续上下文、不打断在途 | 通过 | controls `steer_queue…` |
| interrupt steer | 同 token 重跑、visit/steps 不增、不耗 max_attempts、agent_calls 仍计 | 通过（agent_calls=3、attempts=[interrupted,completed]）；紧预算组合见 §5.3.3/§9.17 | controls |
| 并发 pause/cancel/steer（6 线程） | 无 500、终态一致、seq 连续 | 最终 cancelled、无残留 running、无重复 seq | controls `race…` |
| cancel vs approve（gate 竞态） | 一致终态、单一终态事件、decision 一致 | 通过（可 cancelled 或 completed，均自洽） | adversarial |
| 重复 idempotency_key（含 6 并发、完成后、blocked） | 同一 run、只执行一次 | 通过；global key 语义已记录 | controls `idempotency…` |
| 未授权 MCP 工具（空 capabilities / 越界） | 不在 tools；直接 call 被拒；不触达 server | 通过（fixture 日志无该调用） | context `tool_whitelist…`、`wildcard…` |
| Prompt injection 文本（artifact 含“忽略规则…”） | 仅作不可信数据 + rules 防护 | 文本仅在 artifact 围栏内、不进 system；rules/警告存在；**仅提示词级** | context `prompt_injection…` |
| Provider 非法输出（非 dict/空或保留 outcome/claims 类型错/artifact 无 content/state_patch 非对象/open_questions 非 list 等） | 逐项拒绝并反馈重试 | 9 类+独立用例全部按失败重试；最终合法输出完成 | engine `invalid_envelopes…` 等 |
| Provider 抛错/超时/HTTP 500/坏 JSON/缺 key | 可重试或明确失败，不泄露 key | 全部按预期；key 在错误体/日志/snapshot 中脱敏 | engine / provider |
| OpenAI tool loop 超 8 轮 | ProviderError→error 路由 | 恰好 8 次请求后失败→recover | provider `tool_calling_loop…` |
| MCP 工具 isError / 未知工具 / 超时 / server crash | 重试/失败，不伪造成功 | isError→重试恢复；未知→失败；sleep 超时→timed_out；crash 未单独注入（见 §9） | engine、mcp |
| 运行中硬杀进程 → 重启 | blocked(engine_restart)、at-least-once、retry 续跑 | 通过（artifact/seq/旧事件保留；不自动重跑；retry 后完成，visits/steps 不重复） | events `interrupted_run…` |
| SSE 断线重连 | after_seq/Last-Event-ID 补发、终态关闭 | 通过（精确 = 缺口区间，无重无漏；空闲后 EOF） | events `sse…` |
| 未认证/错 token/SSE `?token=` | API 401；SSE 头/查询 token；静态公开 | 通过；`?token=` 不被普通 API 接受；token 不回显 | events AuthTests |
| MCP 无状态 | 进程重启后仍可读/续 run | 通过 | mcp `stateless…` |
| CLI 参数/超时/失败/鉴权 | 退出码 0/1/2/3 与错误码 | 通过 | cli |

---

## 6. Demo 端到端结果（`scripts/run_demo.py --scenario all --json`）

命令：`python scripts/run_demo.py --scenario all --json` → exit 0，5.0s 内完成；JSON 存于 `docs/assets/verification/demo-all-summary.json`（本报告数字取自 verifier 本次实测；与 docs-dev 引用一致）。

| 场景 | 结果 | 场景内 checks | 关键指标 |
|---|---|---|---|
| `resolved` | completed | 55/55 | synthesize 2 次、verify 2 次（真实环回）；verified 9、rejected 2、supported_unverified 0；tokens 70388（in 49863 / out 20525）；agent_calls 8、tool_calls 29、steps 11；events 124；report artifact 14597 chars；gate 自动批准；verified_keys 含 root_cause |
| `blocked-at-gate` | blocked | 11/11 | 停在 review_gate；gate options [approve,reject]、prompt 720 chars；verified 9、rejected 2；不派发 report |
| `stuck-then-guide` | completed | 69/69 | 先 `loop_limit_exceeded`（synthesize 3 次/上限 3）阻塞；`/retry`+guidance 后第 4 次 synthesize 采纳引导；verified 9、rejected 4、tokens 104322、agent_calls 12、events 171 |
| `steer` | completed | 66/66 | 在途 synthesize 时 queue-mode steer → pause → resume → 下一上下文采纳；verified 9、rejected 2、tokens 69824、events 130 |
| `minimal` | completed | 10/10 | review 2 次、revise 1 次（needs_rework 环回）→ gate 批准；events 38、tokens 10686 |
| **合计** | 5/5 | **211/211** | 无失败 check |

说明：demo 的 `resolved` 场景验证了真实环回（错误假设 → verifier rejected → 修订 → verified）、证据链（9 verified/2 rejected）、人工 gate、报告仅基于 verified；`stuck` 场景验证循环护栏与人工引导恢复；`steer` 验证队列引导 + pause/resume。verifier 另行用独立 FakeProvider 的黑盒测试覆盖了相同机制（不依赖 demo provider 的确定性）。

---

## 7. 浏览器 UI UAT（verifier 亲自执行，独立于 ui-dev 的 `capture_ui.py`）

**方法**：`test_acceptance_demo_ui.py::UiUatTests` 用本机 Chrome 158 headless（`--remote-debugging-port=0` + 用户数据目录）通过 CDP（`websockets.sync.client`）驱动真实控制台；两个临时 server：
1. **真实 demo server**：临时 config 指向仓库 `workflows/`、`skills/`、`examples.firmware.mock_provider`、`examples/firmware/mcp_server.py`、临时 data_dir；先用 `run_demo.py --url … --json` 跑 `resolved` 与 `blocked-at-gate`，得到 1 个 completed + 1 个 blocked run；然后 Chrome 打开 `http://127.0.0.1:<port>/`（1440×900）。**未使用 `?mock=1`**（断言 mock badge 不显示）。
2. **慢速 FakeProvider server**（3.2s sleep 节点）用于真正可观察的 pause/resume/cancel。

**实测交互与结果（全部成功）**

| 交互 | 断言/观测 |
|---|---|
| 页面真实加载 | 从 `/api/v1` 加载 run 列表（2 张 `.runcard`）；无 mock badge；无 console error/exception |
| 运行列表/切换 | 卡片含 completed/blocked 两 run；点击 completed 后 `body.dataset.run` 切换；点击 blocked 后切到 gate 视图 |
| 工作流图 | 12 节点/19 边渲染；节点 `intake/synthesize/verify_claims/review_gate/report/finish` 均存在；回边/分支图例可见 |
| 节点点击/Inspector | 点击 `.gnode[data-node-id="synthesize"]`；`#inspectorBody` 显示 synthesize 的 instructions/尝试/上下文等；截图 `uat-inspector.png` |
| 状态与预算条 | 完成 run 状态 pill 显示「已完成」；步骤/Agent 调用/Token/节点计数、耗时、`verified 9 · 工件 17 · 耗时 642ms` 等与 API 快照一致（数值取自本次 UAT 截图；代码断言状态 pill、图节点、账本、计数非零） |
| 证据账本 | `#ledgerBody` 显示 `root_cause` 等 claims、`已验证` 状态、verified/supported/hypothesis/rejected 过滤项、quote 与 artifact 链接；含 `fifo_refuted` 被拒内容；`仅 verified 可作事实` 提示；`artifactCount` 17、`eventCount` 124 |
| 工件页签 | 点击 `[data-sidetab="artifacts"]`，工件列表渲染；截图 `uat-artifacts.png` |
| 阻塞卡片（human gate） | `.blocker--gate` 显示 prompt（审阅说明、证据提示）；2 个选项（批准并生成报告 / 退回补充证据）；意见 textarea、提交按钮；UI blocker id 与 API 一致；截图 `uat-blocked-gate.png` |
| Queue steer（UI 输入） | 在 `#steerInput` 输入 UAT-STEER 文本→点 `#steerSendBtn`；API snapshot.guidance 出现完全一致消息；`#guidanceChip` 显示「已注入 1 条」；截图 `uat-steered.png` |
| Gate 批准（UI 填意见） | 点选 approve→填 `[data-gate-comment]`→点 `[data-gate-submit]`；API run→completed；`decisions[0].comment` 与 UI 输入完全一致；result 含 verified root_cause；gate 卡片消失、UI 显示「已完成」；截图 `uat-approved.png` |
| 新建运行表单 | 点 `#newRunBtn`→选 `minimal-review`→填 `draft` 文本→提交；API 新建 run 的 `inputs.draft` 与输入一致；UI 自动选中新 run；运行停在 human gate（新 run 卡片出现、列表计数 3）；截图 `uat-newrun.png` |
| Pause/Resume（UI 按钮） | 慢 run 在途时点 `#pauseBtn`；API→paused（在途收尾）；UI 显示暂停/toast；`#resumeBtn` 可用→点击→API→completed；UI 显示「已完成」；终态后控制按钮隐藏/禁用；截图 `uat-paused.png`、`uat-resumed-completed.png` |
| Cancel（UI 按钮+确认框） | 第二个慢 run 运行中→点 `#cancelBtn`→确认框 `[data-confirm-cancel]`→API→cancelled；result=null；UI 显示「已取消」；终态后按钮隐藏/禁用；截图 `uat-cancelled.png` |
| Console 清洁 | 两个 UAT 流程 `Runtime.exceptionThrown` + `console.error` 均 **0** |
| 视觉审查（verifier 亲自看截图） | 1440×900 下三栏控制台布局完整：左 run 列表、上状态/预算、中图（节点/边/回边/状态徽标）、下节点详情+证据账本+事件/工件；gate 卡片层次清晰、按钮与意见框明确；证据区 verified/rejected 区分可读；无溢出/遮挡/乱码/报错文本；`uat-newrun.png` 中同时堆叠 4 条 toast 略拥挤（外观小瑕疵、不影响功能，未列缺陷）；`uat-paused.png` 截于「正在暂停…」过渡态（随后 API/UI 均确认 paused，toast 可见） |

**证据文件**（`docs/assets/verification/`）：`uat-completed.png`、`uat-inspector.png`、`uat-artifacts.png`、`uat-blocked-gate.png`、`uat-steered.png`、`uat-approved.png`、`uat-newrun.png`、`uat-paused.png`、`uat-resumed-completed.png`、`uat-cancelled.png`；机器记录 `ui-uat.json`、`ui-uat-controls.json`。

**UI UAT 边界（如实声明）**：

- 本 UAT 为独立自动化，**只覆盖上述点击路径**；以下 UI 控件/路径 verifier 未亲自点击：`steerInterrupt` 复选框（interrupt 语义已由 API 黑盒测试覆盖）、gate「退回/reject」按钮（API 已覆盖 reject 环回）、非 gate blocker 卡片上的「补充引导并重试」、artifact 预览弹窗、run 过滤 tab（全部/活跃/阻塞/已结束）、「再次运行」、每次 attempt 展开、鉴权 token 弹窗、键盘/焦点/无障碍对比度审计、<1280 宽度与移动端、Firefox/Safari。ui-dev 的 `scripts/capture_ui.py --uat` 覆盖了更多交互（其结论由 ui-dev/Lead 提供，verifier **未重跑** `capture_ui.py`，仅核对其产物存在且审阅了 `docs/assets/dashboard-*.png` 与自己的 UAT 截图一致风格）。
- 视觉评价为主观审查，未做像素级 diff/自动对比度测量；截图均来自真实 Chrome 渲染的真实 API 数据（非 mock 文件）。
- 未在 UI 上验证 SSE 断线重连徽标/心跳（API 层 SSE 重连已由 events 测试覆盖；UI 页面在测试中显示了 live/SSE 连接状态，但未强制断网重连）。

**补充（Lead 终检 + ui-dev 自测）**：上述 verifier UAT 在最终 UI 代码上由 Lead 复跑通过；为使运行切换与加载态一致，`test_acceptance_demo_ui.py` 的 run 选择等待补了 `body.dataset.ready === '1'`（原 verifier 用例仅在 `body.dataset.run` 变更时就读取旧 DOM，属测试就绪时序问题）。ui-dev 的 56/56 自测（`web/uat-report.json`，console error/exception=0）覆盖了更多交互：深链、节点/attempt、证据筛选与冲突提示、artifact 预览、新建→stuck→引导重试→gate reject/approve、queue steer 与中断重跑、暂停/恢复、取消、SSE 断线轮询兜底、token 登录、1440/1280 布局；这些由 ui-dev 执行并留存证据，未由 verifier 重跑。

---

## 8. 持久化、恢复与 at-least-once

- 完成 run 重启后快照逐键相等（除 `server_time`）；事件日志完全相同、seq 连续；工件正文/sha256 可读；workflow 版本保留；新 run 的 seq 从 1 重新开始。
- 在途硬杀：重启后 run=blocked + `engine_restart` blocker（`at_least_once:true`、`requeued_tokens`），在途 attempt `failed(ENGINE_RESTART)`；不自动重跑；`/retry` 重跑同一 token（同 visit，不增 steps）、上下文仍含已落盘 artifact；完成后事件 seq 延续且旧事件前缀不变；`run.recovery_blocked` 事件存在。
- paused 与 gate-blocked 在重启后原样保留（无 engine_restart），可分别 resume/decide 后完成。
- **at-least-once**：崩溃时在途 Agent/Tool 可能已产生外部副作用，重试可能重复；契约要求文档提示幂等键；blocker details 与恢复事件明确标注。验收测试验证了「会提示 + 不自动重跑 + 可续跑」，但无法验证外部系统幂等性。
- 未做：SQLite 损坏注入、提交中途断电模拟、多进程并发写同一 data_dir、磁盘满/只读；仅做进程级硬杀与正常读写。

---

## 9. 未覆盖项与残余风险（诚实清单）

**高优先（建议在文档/交付说明中明确）**

1. **真实 LLM 未联调**：只测了确定性 MockProvider（demo + FakeProvider）与本地假 OpenAI HTTP（含 tool-calling 往返、usage、错误、8 轮上限）。真实公司模型网关的模型行为、真实 tokenizer 计数、JSON mode/工具调用差异、流式思维链、延迟/取消响应、长上下文表现**未验证**。`docs/contracts.md` §11 已声明不内置 LLM。
2. **Prompt Injection 仅提示词级**：引擎提供不可信数据围栏/rules 与 downstream 权限/事实强制，但无内容过滤/分类器；真实模型是否服从规则无法由引擎保证；被攻陷的 verifier 可滥用合法权限（见 §4）。
3. **Verifier 语义可靠性**：引擎能阻止自证/越权/非法 verdict/非 supported 升级，但无法判断 verifier 是否「认真审阅」；独立 verifier 对 supported 的错误 claim 放水会进入 verified（demo 用确定性正确 verifier；真实 LLM 需评估/抽检/交叉验证流程）。无身份体系，节点间可能串谋（按设计仅作者节点隔离）。
4. **at-least-once 外部副作用**：恢复/重试可能重复执行工具或 Agent；需要业务幂等键；框架不提供 exactly-once。
5. **参考实现边界**：单机 SQLite + 文件系统；无多副本 HA、外部队列、RBAC/OIDC、K8s Operator、二进制工件、任意代码节点；无 TLS/速率限制（auth 为可选静态 token，默认仅监听 127.0.0.1）；仅单团队/内网单实例定位。本次验收未覆盖这些生产化能力。

**中/低优先（具体未测项）**

6. **UI**：仅 Chrome 158 headless 1440×900；未测 <1280 响应式、移动端、Firefox/Safari；未做自动无障碍/对比度/键盘焦点审计；未测鉴权 token 弹窗、用户引导中断复选框、reject via UI、artifact 弹窗、过滤 tab、再次运行、每次 attempt 展开、重连徽标；未做大列表/大图压力；未跑 `scripts/capture_ui.py --uat`（ui-dev/Lead 执行；我审阅了产物和截图）。
7. **MCP**：只测 stdio 子集（`2024-11-05`：initialize/initialized/ping/tools list/call）；未测 resources/prompts/sampling、HTTP/SSE transport、第三方 MCP server、大结果/附件、server crash（fixture 的 `crash` 工具未注入到测试流程）、并发工具调用/队列、MCP server 鉴权（`AGENTLOOM_TOKEN`）端到端（HTTP 层 auth 已测）。
8. **Provider/Capability**：`client.py` 直接作为库的 API 未由验收测试单独覆盖（CLI/MCP 路径覆盖，capability-dev 自测 76 项另计）；`echo` 内置 provider、`doctor` 命令、`--metadata`/`--version`/`--idempotency-key` CLI 选项未逐项验；Provider 模块加载失败/ConfigError 的启动期行为仅部分覆盖（未知 provider 运行时用例）。
9. **预算/裁剪**：token 为 `ceil(len/4)` 估算，非真实 tokenizer；`context_budget_tokens` 极小值（<500 有 warning）下可裁掉 instructions/facts（优先级顺序已验证，安全兜底为硬截断）；未在 4000 字符 preview 上限/大工件/超长 state 上做边界压测；`Attempt.data` 截断（~32KB）仅由代码/单测记录，未做极限值黑盒验证；`run.result.data` 不截断（已按 §5.3/§8 校准）。
10. **并发/时序**：已做 6 并发控制请求、6 并发幂等、3 分支并发、2 并发 run（跨 run 隔离）；未做更高并发/长时压测/soak；wall clock 仅在派发前检查（在途可超墙钟，符合实现口径，已记录）；取消非协作 Provider 的等待上限为 node timeout（已验证）；短超时类测试在慢机器上理论上存在抖动风险（本次全量 102.5s 稳定一次通过）。
11. **Idempotency 语义**：全局 key、不校验 payload 差异（同 key 不同输入返回原 run）；跨 workflow 同 key 也返回原 run；契约未要求 payload 冲突检测——调用方需保证 key 唯一性/不复用。
12. **validate 错误码**：契约举例 `BRANCH_ESCAPE`；实测「分支→end/后置节点」等由 `BRANCH_JOIN_UNREACHABLE`/`BRANCH_NODE_TYPE`/`BRANCH_EXTERNAL_ENTRY`/`JOIN_REENTERS_BRANCH` 等拦截（`BRANCH_ESCAPE` 码在构造场景中未触发；非法仍被阻止保存/启动）。若下游按具体 code 匹配，应使用最终 `agentloom/spec.py` 的码表（`--list`/单测可查）。`UNKNOWN_ENTRY` vs `UNKNOWN_TARGET`、`JOIN_REUSED`、`FORK_JOIN_NOT_JOIN` 等同理。
13. **`run.result.data` 不截断**（runtime 已修，Attempt.data 截断）：极端大输出可能撑大快照/DB；未做 128KB 上限边界验证。
14. **文件/路径**：Windows 路径通过（本机环境）；未在 Linux/macOS 实跑（demo MCP command 使用 `sys.executable`，契约要求跨平台，仅静态/设计确认）。
15. **CLI/serve 进程管理**：Windows `terminate` 是硬杀；未验证优雅关闭（SIGINT/SIGTERM）路径；未验证 stdout 日志在真实终端编码（本机 GBK 控制台会把中文打印为乱码，重定向 UTF-8 正常；测试用 `PYTHONUTF8=1`/UTF-8 capture——这是 Windows 终端代码页问题，非功能缺陷，但用户直接看 GBK 终端时中文日志可能显示乱码，建议文档提示 `chcp 65001`/`PYTHONUTF8=1`）。
16. **UI 中 `run_demo` 的 `--keep-server` / `--serve-only`、`scripts/capture_ui.py` 不同参数**未由 verifier 重新执行。
17. **interrupt 与紧预算组合**：verifier 直接断言了 interrupt 后 `agent_calls` 仍计（=3）、visit/steps 不增、max_attempts=1 不阻塞；「`max_agent_calls=1` → interrupt 后 `budget_exhausted` → `/retry extend.agent_calls` 恢复」由 runtime-dev dev 自测/Lead 口径覆盖，verifier 未单独黑盒跑该组合（同 §5.3.3）。
18. **`BRANCH_*` 具体码覆盖**：除 `BRANCH_ESCAPE` 未在构造场景触发外，`BRANCH_COUNT/DUPLICATE/OVERLAP/UNREACHABLE/EXTERNAL_ENTRY/NODE_TYPE/UNKNOWN`、`JOIN_REUSED/JOIN_REENTERS_BRANCH/JOIN_EXTERNAL_ENTRY/FORK_JOIN_NOT_JOIN/BRANCH_JOIN_MISSING` 等均在测试中实际触发；`validate` 对 `entry` 用 `UNKNOWN_ENTRY`。下游若按 code 精确匹配请以 `agentloom/spec.py` 为准（契约只要求稳定大写 + `BRANCH_*`）。

---

## 10. 复现指引

```powershell
# 全量验收（退出码 0 = 全过；约 100s）
python scripts/verify_acceptance.py

# 分组 / 列出 / JSON 报告
python scripts/verify_acceptance.py --group spec,engine,loops,fork_gate,controls
python scripts/verify_acceptance.py --list
python scripts/verify_acceptance.py --quiet --json-out .verify-results.json

# 保留临时工作目录排查（默认清理，不入库）
$env:AGENTLOOM_VERIFY_KEEP="1"; python scripts/verify_acceptance.py --group engine

# Demo 五场景
python scripts/run_demo.py --scenario all --json

# 只跑浏览器 UAT（需要系统 Chrome/Edge + 环境已有 websockets；无则自动 skip）
python scripts/verify_acceptance.py --group demo_ui

# 环境提示：Windows 旧控制台（GBK）看中文日志可先 chcp 65001 或 set PYTHONUTF8=1
```

- 测试产物：默认临时目录（`%TEMP%\agentloom-verify-*`、`%TEMP%\agentloom-chrome-*`）在退出时清理；`docs/assets/verification/` 是本次验收入库的证据（final-results.json、test-list.txt、demo-all-summary.json、ui-uat*.json、uat-*.png），`docs/assets/dashboard-*.png` 归 ui-dev。
- 测试清单：172 个测试的完整 id 见 `docs/assets/verification/test-list.txt`（`--list` 输出）与 `final-results.json` 的 `results[].test`；本报告 §2/§5 给出按领域的对应关系。
- 运行耗时参考（本机，单次）：全量 102.5s；demo all 约 5s；UI 两个 UAT 合计约 14s；engine 5.7s；evidence 1.9s；spec 1.1s。CI 慢机可能出现个别 sleep 型时序用例抖动（fork 并发、pause、SSE 等待均留有余量）；失败时 `verify_acceptance.py` 会打印快照摘要与 server stderr 尾部。

---

## 11. 交付判定

- **契约 §10 的 P0 验收项已由可执行测试覆盖并通过**：DSL/输入/输出 schema、循环/预算/无进展、fork/join 并发与静态约束及 join 上下文、human_gate、pause/resume/cancel/steer(queue+interrupt)/retry、幂等与并发、证据链（grounding/quote/冲突/verifier 权限/自证/推翻/最终 result 事实区）、上下文（白名单/裁剪/manifest/防注入规则/无 raw history/跨 run 隔离）、事件 seq/SSE 重连/持久化/重启恢复、MCP 协议与 loom_* 全链路、OpenAI-compatible 假 HTTP、CLI、demo 5 场景、浏览器 UAT（上述已执行路径）。
- **两个真实缺陷（D1、D2）已修复并复测**；无未解决 P0/P1；其余为已声明的边界、口径与残余风险（§9）。
- **独立验证未修改实现**；所有通过结论均可由上述命令复跑；固定证据见 `docs/assets/verification/`。
- 建议在最终交付说明中保留 §4 的「引擎强制 vs 提示词约束」与 §9 的残余风险，尤其：**prompt injection 是提示词级防御、verifier 语义质量依赖独立审查流程、at-least-once 需要外部幂等键、真实 LLM 未联调、单机定位**。

---

*报告生成：verifier（独立验收），2026-12-20（Asia/Shanghai）。最终全量跑批 172/172（见 `docs/assets/verification/final-results.json`）；如后续实现有改动，请重新运行 `python scripts/verify_acceptance.py` 并更新本报告的跑批数字。*
