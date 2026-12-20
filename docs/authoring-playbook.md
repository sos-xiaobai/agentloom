# 从任务到可复用工作流：AgentLoom 编写手册

> 面向：工作流作者、领域专家、宿主“超级协作 Agent”的提示词/工具设计者。  
> 配套：`docs/workflow-spec.md`（字段与校验规则）、`docs/context-integrity.md`（证据与抗幻觉机制）、`docs/porting-guide.md`（平台接入与宿主编排）、`workflows/firmware-defect-triage.workflow.yaml`（完整示例）。

## 1. 先判断：这件事值得做成工作流吗

工作流的价值来自**结构约束**：显式输入、可验收产物、独立证据、验证权限分离、预算与人工闸门——不是“多 Agent 数量”。先问五个问题：

| 信号 | 值得工作流 | 更该用单 Agent / 普通脚本 |
|---|---|---|
| 重复性 | 同类问题反复出现，步骤稳定、可参数化 | 一次性探索、需求尚未澄清 |
| 可验收性 | 有明确交付物（根因报告、修复验证、回归结论） | 只有“帮我看看”，成功标准模糊 |
| 证据与验证 | 结论需要引用源码/日志/测试，且需独立复核 | 低风险、可即时验证的查询 |
| 并行/时长 | 多个独立证据源；需等待工具、上板、人审；需中断后继续 | 几十秒可完成的单步问答 |
| 人审/审计 | 不可逆动作、对外交付、合规要求、错误代价高 | 无副作用、可随手撤回 |

**建议路径**：先用单 Agent 或最小工作流（如 `workflows/minimal-review.workflow.yaml`）跑一次，确认真实步骤与证据缺口；当它稳定重复 2–3 次，再把“有效的步骤”固化为模板。不要一开始就设计 10 个节点的图。

## 2. 任务拆解：从一句话到一张图

以“分析 UART RX 溢出缺陷”为例，拆解经过七步，产物是一张**节点表 + 契约表**：

1. **定义验收物**。把“分析一下”改写为可判断的交付：`verified` 根因（含证据链）、修复建议、影响范围、未决问题；证据不足时明确走 `needs_bench`。验收物决定最后 end 与 gate 的位置。
2. **列输入与未知**。`bug_report`（必填字符串）、`board`、固件版本、日志来源；哪些是调用方提供、哪些由工具获取、哪些必须上板。输入只放任务参数，不放“已知答案”。
3. **盘点证据源与主张类型**。源码/配置（`repo.read`/`repo.search`）、日志（`log.timeline`）、勘误/手册；把结论拆成 claim，并给互斥结论分配相同 `key`（如 `root_cause`）。
4. **划分独立证据流**。代码取证与日志取证互不依赖 → 适合 fork；时间线抽取是两者的前置 → 先做 tool 节点；最终合成需要全部证据 → join 后再 synthesize。
5. **设计合成—验证回路**。谁提 claim（synthesize）、谁独立验证（verify_claims）、不通过是否回到 synthesize、回到 synthesize 时靠什么获得**新信息**。verifier 必须是**不同节点**（按 `author_node` 禁止自证）。
6. **放人工 gate**。在不可逆动作或最终报告之前；选项要有真实路由（批准 / 退回 / 要求上板），prompt 展示未验证项与冲突，而不是只写“是否继续”。
7. **设预算与护栏**。节点访问上限、环回上限、token/墙钟、并发、`max_attempts`；预算耗尽后走人工 retry。最后给每个节点写清 outcome 与失败路由。

拆解产物检查：□ 输入契约与默认值；□ 节点表（角色/能力/skill/输出）；□ claim keys 与证据标准；□ outcome 路由表（含 `error`/`default`）；□ 环与新信息出口；□ gate 位置与选项；□ 预算与重试；□ 验收清单。

**单步契约模板**（每个节点填一行）：

| 步骤 | 输入（读什么） | 输出（outcome / data / claims） | 证据标准 | 失败/回退 |
|---|---|---|---|---|
| code_scan | bug_report、tools、skill | `done`（至少一条代码类 claim 或 hypothesis） | 引用源码 artifact + quote + locator | 工具失败重试；无证据写 hypothesis + open_questions |
| synthesize | 全部 claim、artifact 预览、verifier 记录 | `done`；`root_cause` finding 或 `needs_bench` | finding 至少 1 条 grounded；代码证据不能单独“确认”根因 | `error` → failed_end；证据不足 → needs_bench |
| verify_claims | supported 待验证 claim、冲突、artifact | `verified` / `needs_rework`；verdicts + reason | 逐条核对 quote 上下文、反证、证据类型；默认拒绝 | 驳回 → synthesize 补证；不产出业务 finding |

## 3. 角色与能力矩阵

| 角色 | 职责 | 典型 skills | 能力（最小化） | verify_claims | 产出 |
|---|---|---|---|---|---|
| intake_analyst | 受理问题、澄清范围、拆出输入 | firmware-evidence | 无（或只读问题单） | false | `data`：问题摘要；可选 hypothesis |
| code_analyst | 读源码/配置/头文件，提出代码级线索 | uart-triage + firmware-evidence | 只读 repo 工具 | false | finding（带源码 quote）/hypothesis |
| log_analyst | 读串口/抓包日志，抽取时间线 | uart-triage + firmware-evidence | 只读日志工具 | false | finding（带日志 quote）/hypothesis |
| synthesizer | 汇总多源证据，形成候选根因 | uart-triage + firmware-evidence | 只读，用于回查原文 | false | `root_cause` 等 finding / hypothesis |
| evidence_verifier | 独立复核 claim、证据、反证与冲突 | evidence-review + 领域 | 只读；独立 provider（若可） | **true** | 仅 verdicts + reason（+ open_questions） |
| reporter | 基于 verified 事实生成报告 | firmware-evidence | 通常无工具 | false | `report` artifact / data；不新增 finding |
| human（gate） | 决定路由、承担批准责任 | — | UI / 审批 | — | decision + comment/data |

**职责分离原则**：① 提出 claim 的节点不验证自己的 claim（引擎按 `author_node` 强制，环回换 attempt 也不行）；② verifier 只做验证，不兼写业务 finding；③ 分析节点不授予写/部署能力；④ 可能时 verifier 用不同模型/Provider；⑤ gate 是人的决定，不是第 6 个 Agent。

**非法 verdict 的失败语义**（写 verifier 提示词与排查 `node_error` 时必须知道）：非 `verify_claims` 节点提交非空 `claim_verdicts`（`VERDICT_NOT_AUTHORIZED`）、验证本节点 `author_node` 的 claim（`VERDICT_SELF_VERIFICATION`，环回换 attempt 也不行）、verdict 结构非法 / `claim_id` 不存在 / 同一 claim 重复 verdict / 缺非空 `reason`（`VERDICT_INVALID`），都会让**整次 attempt `OUTPUT_INVALID` 失败且不提交该次输出的 claims/verdicts**，按 `max_attempts` 重试后走 `error` 或阻塞——不是“忽略那条 verdict”。唯一会降级而不失败的是：verifier 对非 `supported` 的 claim 提交 `verified`，该 verdict 被引擎降级为 rejected 并记录原因。因此 verifier 只能引用上下文中真实存在的 `claim_id`、只对 `supported` 投 `verified`、每条 verdict 写清具体理由。

## 4. 每一步的输入/输出契约与证据标准

- **一个节点只做一件事**。outcome 用小而明确的词（`done`、`needs_rework`、`needs_bench`、`verified`），并让 `next` 完整映射；不要用自由文本表达路由。
- **finding vs hypothesis vs assumption**：能引用可回查原文的结论才写 `finding`；读代码得到的解释、缺少运行时验证的因果，写 `finding` 也只能到 `supported`，不能声称 confirmed；完全缺证据写 `hypothesis`/`assumption` 并进 `open_questions`。不要为了“看起来有结论”把 assumption 包装成 finding。
- **一个 claim 一个断言**。把“ISR 优先级反转导致 DMA 饥饿”与“修复应调整 NVIC 优先级”分开；否则 verifier 只能整条拒绝，报告无法引用部分结论。互斥结论共用 `key`；不相关结论不要共用。
- **`data` 用 `output_schema` 约束**：如 `synthesize` 的 data 含 `candidate_root_cause`、`requires_bench`；`verify_claims` 可用 `data` 放 `verdict_summary`。`output_schema` 只校验 `data`，不替代 claim 证据规则。
- **`state_patch` 只放流程状态**（如 `phase: verified`），不放结论；**`open_questions`** 写缺什么证据、需要谁做什么；**`artifacts`** 放报告/备忘（note 不是原始证据）。
- **证据标准**（详见 `docs/context-integrity.md` §4）：源码/配置要有原文；日志要有时间戳与条件；根因、修复有效、时序、勘误适用、回归必须由 bench/log/test 支撑；优先引用工具返回的原始工件，不能只引用自己写的 note。

## 5. 循环设计：每一步回环都必须带来新信息

**什么时候回环**：verifier 驳回且 reason 指向可补的证据或可换的假设；新工具/新数据可用；上一轮结论与反证冲突未解。**什么时候不回环**：同样的证据、同样的提示、同样的节点再跑一遍不会有新结果——应转 human gate、`needs_bench` 或结束。

- **新信息来自哪里**：verifier 的 verdict/reason 进入账本与上下文（rejected 带原因）；回环后的 synthesize 读这些原因与全部证据，提出新 claim（同 `key` 的新文本）或补新 artifact；也可由 `guidance`（人给的线索）或新工具结果带来。
- **环的出口**：`verified` → gate；`max_visits` 用尽、预算耗尽、`no_progress` → `blocked` → 人工 `retry`（可加 `extend` 与 `guidance`）；证据不可得 → `needs_bench`。
- **必须设上限**：给环上的节点设 `max_visits`（示例：`verify_claims: 4`，`synthesize` 用全局默认 3）与整 run 预算；`no_progress_limit` 是结构性的，可能被“新 claim/新 artifact”重置，不能当作唯一防线（`docs/context-integrity.md` §3.7）。示例 `stuck` 场景正是 synthesize 第 3 次访问触发 `loop_limit_exceeded`，靠 `retry`+guidance 放行第 4 次后通过。
- **反振荡**：不要把驳回直接路由回同一个 verifier；不要在没有新证据时让 synthesize 重复相同文本——新 claim 会被计为“进展”，`no_progress` 未必拦，最终靠 `max_visits`/预算兜底；verifier 驳回时 reason 要指出缺什么，便于下一轮形成新假设。
- **示例**：首轮 synthesize 提出 `root_cause=“RX FIFO 深度不足导致溢出”`，verifier 依据日志反证（idle_commit 时 FIFO 仅 2–4、`ore=3` 与 `idle_wait_tc_timeouts=3` 对应、`fe=0 ne=0`）拒绝；`needs_rework → synthesize` 重新检查 DMA/ISR 优先级，第二轮提出“USART1 ISR 忙等 epoch，DMA 中断被抢占，DMA 未重装导致 16B FIFO 溢出”，verifier 通过后进入 gate。环回 1 次，synthesize/verify 各访问 2 次。

## 6. Fork / join 设计

**适合 fork**：互不依赖的证据流（源码 vs 日志）、可并行读工具且无共享写入、延迟收益明显。**不适合**：一个分支的结论是另一个分支的输入（应串行）；共享同一可写资源；任务太小（fork/join 与上下文开销不划算）；分支会互相污染账本（claim 是全局的，不要在不同分支提交同 key 的互斥结论，否则直接冲突）。

- v1 是**平面结构**：分支内只能有 `agent`/`tool`；不允许嵌套 fork、`human_gate`、`end`；分支节点集合互斥；分支内节点的所有 `next`（含 `error`/`default`）只能落在本分支或 `join`；join 只属于一个 fork；`join.next` 不得回到自身或自己的分支（`JOIN_REENTERS_BRANCH`）；如需重新取证，回到 fork 之前的节点。
- **fork 后不要写 `next`**，join 节点用 `branch_results` 汇总分支结果；分支产生的 claim/artifact 已进入全局账本，join 不是“合并 claim”的操作，真正的合成在 join 之后的 synthesize 节点。
- 每个分支要有自己的 role/skills/只读能力与 `done`（及必要的 `error`）路由；`max_parallel` 限制整个 run 的在途 agent/tool 任务数，超出的排队。
- 示例：`parallel_scan(fork) → [code_scan ∥ log_scan] → merge_evidence(join)`；join 后 `synthesize` 读取全部 claim 与分支结果。

## 7. 人工 gate 放在哪里

- **不可逆动作或对外交付之前**：发布、写寄存器/烧录、发通知、提交最终报告；“先做再问”不可接受。
- **证据有冲突/未决/不足，需要人判断业务取舍时**：gate 选项可含“补证/上板”“带假设继续”“终止”。
- **成本或风险超过阈值时**：例如预算耗尽后的 retry 由人决定是否放宽；循环超限后由人给方向。
- **不要**每个节点都放 gate（审批疲劳、拖慢闭环）；也**不要**只在最后放一个无信息量的“批准？”。
- **写清 gate 的 prompt**：当前 verified / supported / 冲突 / 未验证项、关键证据与反证、选项及其后果。例：`approve: 按已验证事实生成报告`；`reject: 退回 synthesize，评论中写明哪条证据不足`；`needs_bench: 转上板验证，不生成最终结论`。`decisions` 的 id 就是转移 outcome，`next` 必须覆盖每个 decision；comment 会进入后续上下文。
- **记住**：批准只决定路由、不改变 claim 状态；未验证项不会因批准变成 verified。gate 后退回时，comment 是给 synthesize 的新信息。

## 8. 预算设定

| 预算 | 设定方法 | UART 示例实际值（可调） |
|---|---|---|
| `max_steps` | 计划节点访问总和（含 join/gate）+ 2–3 次重试/环回余量；fork/end 不计 | 30 |
| `max_visits_per_node` | 全局默认 2–3；环上节点显式 `max_visits` | 3；`verify_claims` 覆盖为 4 |
| `max_agent_calls` | Agent 尝试数 = 计划访问 + 重试；`max_attempts`、steer 重跑影响它 | 24 |
| `max_tokens` | 估算：attempt 数 ×（上下文预算 + 输出）+ 工具负载 + 余量；按模型成本校准 | 160000 |
| `max_wall_seconds` | 工具/模型/上板等待 + gate 等待（含暂停/阻塞）；超时走人工 retry | 600 |
| `max_parallel` | ≤ 分支数，且受模型/工具配额约束；限制整个 run 的在途任务 | 3 |
| `no_progress_limit` | 2 左右；配合 `max_visits` 使用 | 2 |
| `context_budget_tokens` | 足够放规则+指令+verified 证据+所需预览；太小会先裁预览/目录 | 8000 |
| `max_attempts` / `backoff_s` | LLM 节点 2–3 次；工具节点按幂等性 | 2 / 0.2 |

预算过紧会把正常工作流频繁阻塞；过松则失控。用 PoC 的实际用量校准，并在模板评审时更新。注意：超限是 `blocked`（可人工 `retry` 放宽），不是失败；放宽后要重新计入成本。`context_budget_tokens` 与 `max_tokens` 是两回事，前者是单次提示预算。

## 9. 可复用化、版本化与治理

- **参数化**：把任务变量放 `inputs`（`type`/`required`/`enum`/`default`/`description`）；不要把问题单文本、板卡、版本写死在 instructions/skills 里。但不要过度参数化：DSL 模板不能执行表达式/条件，复杂分支用 outcome 路由或拆工作流；按真实差异参数化。
- **版本化**：`name` 稳定、`version` 整数递增；保存新版本保留历史；不要覆盖已运行版本（`overwrite` 只用于草稿）；运行 pin 住版本。`schema_version: 1` 是 DSL 基线。
- **目录治理**：一个领域一个 `name`；`title`/`description`/`tags` 写清用途和输入；owner/评审人记录在目录或 PR；弃用用版本说明，不直接删除历史。
- **模板评审**：按 §11 清单；重点看 verifier 独立性、gate、环与预算、能力最小化、是否可参数化、是否把示例写死。
- **回归样例**：为每个工作流保留确定性的 fixture 与 Mock Provider 场景（正常、门阻塞、循环/阻塞恢复）；改动后用 `scripts/run_demo.py` 或测试回归；比对关键 claim 状态、环回次数与最终分组。回归失败不得发布新版本。
- **复用模板**：`minimal-review` 适合单点核查；`firmware-defect-triage` 适合多源取证→验证→人审的完整模式。新任务先找模板 → 读 `loom_get_workflow` → 复制改 `name`/`inputs`/指令/skills → `validate` → `save` 新版本 → 小流量试跑。

## 10. 反模式

| 反模式 | 症状 | 为什么坏 | 改法 |
|---|---|---|---|
| 把所有上下文丢给子 Agent | 一个巨大 prompt/单个大节点包办 | 上下文膨胀、未验证叙述污染事实、无法定位错误 | 拆证据流；ContextPacket 只带必要事实与证据 |
| 只靠 prompt 防幻觉 | “请勿编造”+无 verifier | 提示可被无视/注入；无权限约束 | 引擎证据规则 + 独立 verifier + gate + skill 硬规则 |
| 无界循环 / 无预算 | `needs_rework` 无限回环 | 成本失控、振荡 | `max_visits`、预算、`no_progress`、新信息出口 |
| 为并行而并行 | 两个分支互相依赖还 fork | 顺序错误、同 key 冲突、浪费预算 | 仅在证据流独立时 fork；否则串行 |
| 过度 gate / 无 gate | 每步都问人；或不可逆动作前不问 | 审批疲劳；风险无人兜底 | gate 放在决策点；prompt 给足信息与选项 |
| 把 MCP 工具当事实 | “工具返回了，所以是真的” | 工具输出只是 artifact 数据；可能错误/被注入 | 用 claim + artifact + quote + verifier；核对来源与条件 |
| verifier 放水 / 同节点自证 | verifier 与作者同节点；一律 verified；无 reason | 验证形同虚设 | 独立节点（引擎按 `author_node` 拒绝自证）；默认拒绝；写具体 reason；人工 gate |
| 一个 claim 塞多个断言 | 根因+责任+修复建议写一条 | 无法部分接受/拒绝 | 拆 claim；互斥结论用同 key |
| 断章取义 / 记忆引用 | quote 只取半句；凭记忆写地址/行号 | grounded 但误导 | 逐字 quote + locator；带条件/版本；verifier 读上下文 |
| 把 hypothesis 写进报告 | 报告里“已确认”但只有 hypothesis | 事实与猜测混淆 | 报告只基于 verified；未验证项列 open_questions |
| 用 state 传结论 | 关键结论只放 `state_patch` | state 不是事实区，不进 verified | 关键结论入 claim 账本并验证 |
| 预算拍脑袋 / 过紧 | 要么频繁 blocked，要么烧爆 | 成本或可用性 | 用 PoC 数据校准；预算分层 |
| 覆盖已运行版本 | `overwrite` 旧版本 | 历史不可复现 | 新版本；pin；回归 |
| 依赖 no_progress 防循环 | 以为“停滞”会自动挡住一切 | 新 claim/artifact 可重置；语义空转仍烧钱 | 预算+`max_visits`+人工 gate |
| 报告节点兼任验证 | reporter 自己加 finding 并声称确认 | 自证、绕过 verifier | reporter 只引用 verified；验证交给独立节点 |
| 没有 needs_bench 出口 | 缺上板数据仍要“完成” | 逼模型编造 | 显式 `needs_bench` 路由 + open_questions + gate |

## 11. 实例：把“UART 缺陷分析”改写为可复用工作流

**原始任务**：“帮我看下这个 UART RX 溢出问题，给个结论。”（无输入契约、无证据要求、无验证、无人工闸门——模型只能凭猜测写一篇“分析”。）

**改写后**（成品见 `workflows/firmware-defect-triage.workflow.yaml`，规则以文件为准）：

1. **验收**：给出经独立验证的根因、证据链与修复建议；缺证据时只保留 hypothesis / open_questions，不硬编结论。示例工作流没有单独的 `needs_bench` 路由：`report` 若发现 `facts.verified` 中没有 `root_cause` 则输出 `insufficient → failed_end`；需要显式上板分诊时可另加 `needs_bench` 分支。
2. **输入**（示例实际）：`bug_report`（string，**optional 且带 Issue #247 默认摘要**，便于演示）、`scenario`（enum `normal|stuck|steer`，默认 normal，控制 Mock Provider 行为）、`log_file`（默认 `logs/field_uart_overflow.log`）。生产模板可把 `bug_report` 改为 required 并去掉 `scenario`；`board`/固件版本目前体现在夹具与 skill 中，换芯片/外设需同时替换 `examples/firmware/`、MCP 工具与 `uart-triage`。
3. **证据流**：`intake` 受理 → `extract_timeline`（tool 节点调用 `mcp:firmware/log.timeline` 产出日志时间线 artifact）→ `parallel_scan`（`code_scan` ∥ `log_scan`，只读工具 + skills）→ `merge_evidence`（join）。
4. **合成与验证**：`synthesize` 基于全部 claim 提出候选根因；`verify_claims`（`verify_claims: true`，独立节点）逐条复核。首轮：错误假设“RX FIFO 深度不足（16B 在 2 Mbaud 下余量不足）”有真实 quote（`UART_RX_FIFO_BYTES 16U`、日志 `fifo_level=16`）所以是 `supported`，但 verifier 依据反证（idle_commit 时 FIFO 仅 2–4、`ore=3` 与 `idle_wait_tc_timeouts=3` 对应、`fe=0 ne=0`、BRR 计算波特率精确）把它 rejected，同时 rejected `fifo_depth` hypothesis、verified 7 条线索（`isr_priority`、`idle_busy_wait`、`dma_epoch`、`baud_integrity`、`drop_correlation`、`fifo_refuted`、`ore_clear_latency`）；`needs_rework → synthesize`。第二轮提出新的 `root_cause`（“USART1 ISR 高优先级忙等，DMA1_Stream0 中断被抢占、DMA 未重装导致 FIFO 溢出”）与放大因素 `contributing_ore`，verifier 通过，`verified → review_gate`；共环回 1 次（synthesize/verify 各访问 2 次）。一次实测：11 条 claim → 9 verified / 2 rejected / 0 unverified，124 事件、17 工件。
5. **人工 gate**：`review_gate` 在 `report` 之前；`approve` 才生成最终报告；`reject` 退回 synthesize。示例只提供 approve/reject 两个选项（prompt 展示 `state.candidate_root_cause` 与场景/轮次）；需要“要求上板”时可加 `needs_bench` decision 并映射到对应节点/end。决定与 comment 进入后续上下文，但不会把 unverified 变成 verified。
6. **失败路由**：`error` → `failed_end`（intake/extract_timeline/synthesize/verify_claims/report）；`report` 的 `insufficient` → `failed_end`；fork 分支 `code_scan`/`log_scan` 不设 `error` 路由——失败会 `blocked(node_error)` 并保留 token 供 retry；工具失败先按 `max_attempts` 重试；循环/预算超限 → blocked → 人工 steer/retry；证据缺口用 hypothesis + open_questions 表达。
7. **预算**（示例实际）：`max_steps: 30`、`max_visits_per_node: 3`、`max_agent_calls: 24`、`max_tokens: 160000`、`max_wall_seconds: 600`、`max_parallel: 3`、`no_progress_limit: 2`、`context_budget_tokens: 8000`；`verify_claims` 显式 `max_visits: 4`，`synthesize` 用默认 3。`scenario=stuck` 实测：synthesize 第 3 次访问时 `loop_limit_exceeded`（不是 no_progress），`retry` + guidance 后 synthesize/verify 各 4 次通过（171 事件、verified 9 / rejected 4）。
8. **可复用**：同一模板可换 `bug_report` 与 `log_file`；`scenario` 是演示开关，生产应移除。换板卡/固件需替换夹具、工具与领域 skill，并评估哪些 inputs 需要参数化；`normal` / `stuck` / `steer` 是固定回归场景。

**检查清单（发布前逐项）**：

- [ ] 输入契约完整：必填/类型/枚举/默认值/描述；验收物可判断；
- [ ] 每个 finding 都有 artifact + quote + locator；根因/修复/时序/回归有对应证据类型；
- [ ] verifier 是独立节点、`verify_claims: true`、只读能力、检查清单、默认拒绝；没有同节点自证；
- [ ] 回环有 `max_visits` 与预算；每次回环有新增证据/状态/引导；有 blocked 后的人工 retry 路径；
- [ ] gate 在不可逆/最终交付前，prompt 展示未验证项与冲突，选项有真实路由；
- [ ] 能力最小化；写工具在 gate 后或有独立授权；不把全部 skill 无差别载入；
- [ ] 不把 `state`/`guidance`/`branch_results`/自己写的 note 当作已验证事实；
- [ ] 缺证据有 `needs_bench`/`open_questions` 出口，不逼模型猜；
- [ ] 预算按实际用量校准；`max_attempts` 适合 LLM 节点；
- [ ] 版本号递增、未覆盖已运行版本；有回归样例与 `validate` 通过；
- [ ] 报告只基于 verified；最终交付区分 verified / unverified / rejected；
- [ ] 团队知道 grounded≠真实、verifier 会错、人工是最后防线。

## 12. Agent 如何调用框架（给宿主编排者）

宿主“超级协作 Agent”通过 MCP 工具使用 AgentLoom（完整提示词与工具表见 `docs/porting-guide.md` §6）：

1. **先复用模板**：`loom_list_workflows` → `loom_get_workflow` 读输入/节点/证据要求；匹配直接启动。
2. **不匹配再生成模板**：按本手册拆解 → 写 DSL → `loom_validate_workflow`（修到 `valid: true`）→ `loom_save_workflow`（新版本，不覆盖历史）。
3. **启动并等待**：`loom_start_run`（填 `inputs`，传 `idempotency_key`）→ `loom_wait_run`（终态或 `blocked` 即返回；超时继续等）。
4. **人机门**：`blocked` 且为 `human_gate` 时，把 prompt/证据摘要/选项交给用户，用户决定后再 `loom_decide_gate`（comment 用用户原话）。**不得替用户批准**。
5. **干预**：预算/循环/错误阻塞时解释原因，经用户同意后 `loom_retry_run` / `loom_steer_run`；等待时也可 steer；终止用 `loom_cancel_run`。
6. **取结果**：`loom_get_run` 读 `run.result`；`loom_get_artifact` 查证据；`loom_get_run_events` 解释过程。只按 verified / unverified / rejected 陈述。

**框架不替代编排模型的判断**：是否值得做工作流、如何拆步骤、哪两条证据流真正独立、verifier 应查什么、gate 放哪、预算多少、何时该问人——这些是编排者与工作流作者的责任。框架提供的是结构、约束、账本与闸门；把模型“管住”的不是提示词，而是引擎不变量 + 独立验证 + 人工决定。
