# DSH 多智能体与工作流模式研究备忘录

> **版本与范围**：`@deepseek-ai/dsh@0.3.0-rc.3`（上游：[deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness)，MIT），Desktop ASAR 安装，profile `desktop`，Electron 44.11.5 / Node 24.22.3（`$DSH/package.json:4`；关键包已逐包核对为同一版本）。本机 profile 经 `dsh-base` 声明、`dsh-web-app` 的 preset（`standard`/`ptc`）挂载了 subagent 服务、spawn/fork provider、`subagent`/`subagent_fork`、子代理控制工具（`interrupt:false`）、Agent Teams 服务及四个任务工具、`workflow-ptc` 与 `tool-workflow`、`tool-jobs`、`tool-ask-user`、审批服务（默认策略随 `DSH_PERMISSION_MODE`）、skills 与 MCP 资源/管理器（MCP 服务器按配置/插件逐台启用）（`$PKG/dsh-base/cordis.patch.yml:278-281,308-309,328-335,384-436,535-536`；`$PKG/dsh-web-app/presets/standard.patch.yml:92-115`；`$PKG/dsh-web-app/cordis.patch.yml:171-172`）。**加载≠启用**：本机组合中 Team 模式对新会话默认关、`interrupt_agent` 默认关、workflow 后台默认开。
> **记法**：`$DSH` = 本机安装的 `@deepseek-ai/dsh` 包目录；`$PKG` = 其上级 `@deepseek-ai` 目录。行号均指本机安装的 0.3.0-rc.3 构建文件。**“→ AgentLoom/建议”是设计判断，其余为 DSH 事实。**
> **方法**：只读；文档与关键源码交叉核对；发现的文档漂移见 §4 末。

## 0. 一页结论

1. DSH 的“超级协作”不是统一编排器，而是四种可组合机制：**subagent 树**（spawn/fork + 名称/消息/中断/等待）、**Agent Teams**（持久任务板 + CAS + 依赖 DAG）、**workflow 动态脚本**（`agent/parallel/pipeline/phase/log`）、**Session 事件日志**（唯一真源 + 派生视图）。
2. 审计骨架是 event sourcing：“模型可见即已记录”；失败尝试保留 `assistant/attempt`；压缩是带 `shadowedSeqs` 引用的遮蔽，不删原始事件。
3. 强项是 seam 清晰（provider/engine/skill/tool/approval 可换）与失败纪律（fatal vs 逐项 `null`，不把部分输出报成功）；弱项是**运行时持久化与控制面**：无检查点/恢复、无显式图、无 token 预算、无中途 steer，Teams 无隔离目录。
4. AgentLoom 应继承日志骨架与契约化 seam，补上：可移植核心契约与适配器、声明式非线性/循环图、可恢复运行、可复用带审批的人机工作流、证据账本、实时观测/干预、集中治理的共享能力库。

## 1. 协作机制

### 1.1 Lead + subagent：显式树与显式上下文

- **spawn vs fork**：spawn 空对话启动，继承 cwd、谱系、模型路由/推理强度/输出 token 上限，以及父 preset 代际（除非显式 `agentPreset`）；工具与提示词来自继承或选定的 preset（`$PKG/dsh-subagent-spawn-in-process/README.zh.md:12,56,109,140`）。fork 取父级**已完成轮次**（截至最后一个 `turn/end`）的一次性快照，不含进行中轮次，不继承工具作用域/权限（`$PKG/dsh-subagent-fork-in-process/README.zh.md:12,32-36,72,142`）。内置 provider 中只有 fork 声明 `inheritsParentContext`；只有 spawn 支持独立 `agentPreset`（`$DSH/docs/subsystems/subagent.zh.md:148,335,352-357`）。
- **命名与寻址**：根 `lead`；子名 1–32 位小写字母/数字/连字符、父内唯一、默认 `agent-N`；完整名为斜杠路径（`reviewer/checker`）。路由/授权/持久化仍用 Session id；解析名称不授权（`$PKG/dsh-subagent/README.zh.md:70-72`；`subagent.zh.md:156`）。
- **消息/中断/等待**：`send_message` 限同树；运行中目标下一步收 Steer，空闲目标起轮，冷目标仅恢复自身；成功只表示入 inbox（`messageId`），不是回复（`$PKG/dsh-tool-subagent-control/README.zh.md:47`）。`interrupt_agent` 仅祖先/用户，只停当前轮，保留未认领消息与后代，立即返回（同 49–51）。`wait_agent` 等调用者“下一步 inbox”，默认 30s（10s–1h），仅返回 `{timedOut}`，不消费输入、不启动 Agent（同 53–56）。
- **容量/生命周期**：每棵树 `maxActiveSubagents=8`（进程内、根不占、不排队，满则 `ACTIVATION_LIMIT_REACHED`）；默认 `maxDepth=1`（`$PKG/dsh-subagent/README.zh.md:49,53,59`；`$PKG/dsh-tool-subagent/README.zh.md:54,64`）。委派工具立即返回名称，结果由完成通知或消息送达；本地可继续子级可冷恢复（需持久化+Session 查询），外部后端一次性（`$PKG/dsh-tool-subagent/README.zh.md:60-62`；`$PKG/dsh-subagent/README.zh.md:63`）。
- **结构化输出**：`outputSchema` 是对象根的受控 JSON Schema 子集（type/oneOf/properties/required/additionalProperties/items/enum/const；不支持的关键字直接拒绝）（`$PKG/dsh-tools/src/json-schema.ts:2-11,267`）。实现是子级作用域注册 `structured_output` 工具+指令+终止守卫，只有权威 `tools/result` 成功才提交；提交后输入关闭，失败提交丢弃并重开输入（`$PKG/dsh-subagent/src/structured.ts:1-10,19-30,76-80`）。`completed` 但缺 `structured` 按子失败处理；冷恢复不带 schema（`subagent.zh.md:123-127,255-283`；`$PKG/dsh-subagent/README.zh.md:135`）。

**→ AgentLoom**：继承“显式上下文策略、树内名称、仅祖先可中断、inbox 等待、schema+工具提交+失败可区分”；把容量/租约与结果契约（带证据引用的结构化输出）放到平台层。

### 1.2 Agent Teams：共享任务板，不共享工作区

- **持久任务板**：任务板是 Lead 根 Session 日志上的 `team/task` 事实，由 `agentTeam` 投影折叠；激活前要求 `sessionPersistence`（`$PKG/dsh-agent-team/README.zh.md:104-106,136-142`）。成员是普通 subagent，发现/消息/中断/等待沿用标准工具（同 61–69）。
- **CAS 状态机**：任务为完整快照（`status` pending/in_progress/completed/deleted、`ownerId/ownerName`、`blockedBy`、`writeScopes`、`revision`）；每次更新带 `expectedRevision`，不匹配即 `TEAM_TASK_STALE_REVISION`；`claim` 须 pending、blockers 全 completed 且未被他人持有；其余变更须 owner 或 Lead；`complete` 须 in_progress；仅 Lead 可 `reassign`；删除仍被依赖的任务被拒；`set_dependencies` 全图校验，拒自环/成环/缺失（`$PKG/dsh-agent-team/src/task-board.ts:118-233,244-279`；`src/task-graph.ts:1-64`；`README.zh.md:73-77`）。修改经 journal 串行并 flush；刷盘不明报 `TEAM_TASK_PERSISTENCE_UNCONFIRMED`（README:140）。
- **writeScopes 仅提示**：只接受工作区相对前缀，拒绝绝对路径/`..`；进行中任务的重叠只返回 warning，不阻止；Bash/生成器/外部写入不受约束（`$PKG/dsh-tool-agent-team/README.zh.md:59`；`$PKG/dsh-agent-team/README.zh.md:77,134,196`）。
- **无隔离/无自动释放/不唤醒**：Team **不创建工作目录**，成员共享同一检出目录与文件系统；无 worktree、跨进程协调、合并、文件锁（README:12,38,195-196）。成员退出/中断/失败都不释放 owner（README:201）。任务变化不会结束 `wait_agent`、不投 inbox、不启动空闲 Agent，需显式 `send_message`（README:81；`$PKG/dsh-tool-agent-team/README.zh.md:132`）。Team 模式按根 Session 持久（`team/mode`），默认关，后代继承根；`maxTasks=256`（README:28-32,57）。

**→ AgentLoom**：CAS+DAG+归属/权限+显式唤醒是正确骨架；需加工作区租约/分支隔离、可强制的写入范围、owner 过期回收、依赖满足自动唤醒、跨进程调度。

### 1.3 Workflow：模型写的动态脚本，不是图引擎

- **形态**：可选 seam，单实现、无命名多引擎注册表（`$DSH/docs/subsystems/workflow.zh.md:5`）。模型提交 `{meta, script, args?, run_in_background?}`；脚本为纯 JS 函数体，顶层 `await`，`return <JSON>`；`meta/args` 只作数据校验，绝不当代码求值（`workflow.zh.md:13,41`；`$PKG/dsh-workflow/README.zh.md:36,41,51`）。钩子只有 `agent(prompt,{label,phase,schema,provider,model})`、`parallel(thunks)`、`pipeline(items,...stages)`、`phase(title)`、`log(message)`（`$PKG/dsh-workflow-ptc/src/runtime.ts:33,78-82,229-280`）。
- **并发与上限**：`maxConcurrentAgents` 默认 0 → `min(16, max(1, CPU-2))`；`maxTotalAgents=1000`（`AGENT_CAP`）；`maxItemsPerCall=4096`（`ITEM_CAP`）；`syncTimeoutMs=5000`（仅初始同步片段）；**无整体时间截止**，取消即中止 PTC 进程（`$PKG/dsh-workflow-ptc/README.zh.md:42-45,61,154-156`；`src/index.ts:38-46,143-150`；`src/runtime.ts:140-158,166-170`）。上限是协作式，不是 Host 安全配额；需给 PTC `maxPendingCalls` 与 subagent 树 8 名额留余量（README:49,154）。
- **失败纪律**：`parallel/pipeline` 对 fatal `WorkflowError` 重抛；只有子运行失败/阶段内普通脚本异常才逐项 `null`。选项拼错、超上限、schema 越界必须终止脚本并带 `errorCode`（`AGENT_CAP`、`ITEM_CAP`、`UNSUPPORTED_SCHEMA`…）；非 `completed` 一律是工具错误，不把部分输出报成功（`workflow.zh.md:121`；`$PKG/dsh-workflow/src/index.ts:103-154`；`src/runtime.ts:282-340`）。
- **事件隔离**：`workflow/start|phase|log|agent-start|agent-end|end` 是只读 `emit`；payload 为身份快照（id+meta），`workflow/end` 不含结果值；监听器抛错只记日志、互不阻塞，每个监听器收独立克隆；订阅者拿不到 `cancel/dispose`（`workflow.zh.md:125`；`$PKG/dsh-workflow/src/index.ts:181-192`；`$PKG/dsh-workflow-ptc/src/index.ts:179-189`）。持久投影只记顶层 `tool-workflow/run-start|agent-start|agent-end|run-end`（log-only）；缺结束是“中断证据”；UI 折叠为 `workflow-run`（`workflow.zh.md:129-133`）。
- **后台**：0.3.0-rc.3 工具层 `run_in_background` 默认开；立即返回 `{kind:'background',jobId,runId}`，以 `ctx.jobs` 的 `workflow` job 运行；完成值随任务结果交付；`phase/log/成员生命周期` 镜像到 job 输出环（人类可见进度，`job_output` 不渲染 log 通道）；取消靠 `job_kill`/owner teardown（`$PKG/dsh-tool-workflow/README.zh.md:42,74,169`；`src/index.ts:265-318,421-434`；`src/record.ts:37-54`）。job 仅进程内，退出即失，仅 `job/registered|settled` 落日志（`$PKG/dsh-jobs-local/README.zh.md:12,32,61,142`）。
- **边界**：无检查点/恢复、无保存/嵌套 workflow、无跨子 agent token 预算、无图/循环原语（循环=JS 控制流；`phase()` 只作展示分组）；VM 非安全边界，文件策略不限制网络（`$PKG/dsh-workflow/README.zh.md:126-130`；`workflow.zh.md:41`；`$PKG/dsh-workflow-ptc/README.zh.md:59,154-158`）。

**→ AgentLoom**：动态脚本保留为逃生舱；核心用声明式图+持久状态机。保留 fatal/per-item 失败分类、observer-only 与结果值隔离，后台任务必须持久化。

### 1.4 组合关系（事实）

Lead 同一会话内：`subagent`/`subagent_fork` 起队友；`send_message`/`interrupt_agent`/`wait_agent`/`list_agents` 通信发现；Team 任务板分配与依赖；`workflow` 做一次性大批量扇出。workflow 的 `agent()` 也走 `startActivation`（`delivery:'caller'`），与 Team subagent 共享树容量池（`$PKG/dsh-workflow-ptc/src/host.ts:215-242`；`$PKG/dsh-subagent/README.zh.md:53,63`；`$DSH/docs/architecture.zh.md:142`）。

## 2. 上下文、持久化与审计

**Session 事件日志**：`Session` 是仅追加 `SessionEvent[]`，`seq=log.length`；LLM 历史由 `deriveMessages()` 从日志投影，不另存（`$DSH/docs/subsystems/session.zh.md:5,225-291,800-809`）。Surface 事件（`system/message`、`developer/message`、`user/message`、`assistant/message`、`tool/result`）带 `surfaceOp: 'append' | {op:'replace',startSeq,endSeq}`；replace 必须用 `sourceEventSeqs` 引用全部被遮蔽节点（同 297-357）。其余 log-only（turn/step 边界、`assistant/attempt`、压缩/审批审计、Team 任务等）不进模型历史但可回放。

**模型可见即已记录**：每个模型请求必须能从日志重建；新增模型可见输入必须写会话事件；改既有消息内容需注册纯消息投影（`$DSH/docs/architecture.zh.md:126-132`；`session.zh.md:363-397`）。`assistant/message` 内嵌精确紧凑 stream 与 usage；失败/重试/取消的 attempt 记 `assistant/attempt` 而不伪造历史；空内容 assistant 不进 transcript（`session.zh.md:76-100,804-809`）。未知事件默认要求“拒绝重建”，只有纯信息可 `ignorable:true`（同 273-283）。派生状态由 `ctx.sessionProjections` 以同步纯折叠从已提交事件求出，快照带 `asOfSeq`，可检查点冷读（`$PKG/dsh-session-projection/README.zh.md:12,36-58,100-102`）。

**fork 继承**：`data.fork(childId,{at})` 精确继承 `[0..at]`；`inheritedEventCount` 为权威切点、`isSeeded` 标记谱系；父前缀先持久化；`session/end-seed {inherited:true}` 分隔继承与自有生命周期（`session.zh.md:811-817,1048-1054`）。subagent fork 取截至最后一个 `turn/end` 的快照，非实时共享（`$PKG/dsh-subagent-fork-in-process/README.zh.md:36,72,142`）。崩溃尾部 `interrupted`、fork 打开轮次 `forked` 关闭（`session.zh.md:1004-1040`）。

**压缩/溢出/遮蔽**：`compaction/start/summary/end` 全为 log-only；摘要通过带 `surfaceOp.replace` 的 `user/message` 进入模型面；`compaction/summary` 记录 shadowed range（按 surface 位置，seq 可逆序）、`shadowedSeqs` 权威集合、估算 token、provider/model/usage（`$DSH/docs/subsystems/compaction.zh.md:9-21,44-73`）。未配对 `start` 是锁也是崩溃证据；`session/end-seed` 之前的是陈旧锁；触发 `pressure|context-overflow`，range 边界保持 tool call/result 配对，可选 tool-result pruner 先裁剪（同 19-21,77-103）。**原始事件不删，可引用回查**。

**对防幻觉与审计的启示**：审计不是另写“漂亮报告”，而是让模型所见、工具结果、失败尝试、摘要替换、审批决定都落在同一可回放日志，用 `seq`/引用自证来源；结论若不能落到账本条目或工具结果，只能标为推断。DSH 缺跨 Session 的 claim/证据图、外部来源哈希与导出——AgentLoom 要补（§5）。

## 3. 扩展点：哪些是可替换能力

- **一切皆插件**：Cordis 插件树；模型适配器、工具注册表、会话日志、agent loop 都是可替换插件，“无特权内核”；seam = Service Definition + Provider + Consumer（`$DSH/docs/architecture.zh.md:9-11,136-142`）。
- **Skills：分层 + 渐进披露**。`ctx.skills` 为宿主层 + 每 scope 层，最近层重名直接胜出；层内按 rank/provider/local 顺序；本地 rank 100–600（project-dsh → project-agents → custom → user-dsh → user-agents → bundled）（`$DSH/docs/subsystems/skills.zh.md:13-15,64-81`）。会话只注入排序后的 `name+description` 目录（≤500 字符、XML 转义，不含正文/路径/来源）；`skill({name})` 时才按 cwd 重读正文并按 `modelInvocable` 复核；资源按需解析（同 94,239-243）。
- **MCP**：外部服务器工具以稳定 `mcp__<server>__<tool>` 注册进 `ctx.tools`，走同一执行/审批流水线；`toolLoading:on-demand` 时仅目录常驻、按需 `mcp__<server>__load_tools`，加载集不继承给子级/fork；resources 按需读；MCP prompts 不支持；服务器指令进系统提示；带退避重连、OAuth、凭据模板（`$PKG/dsh-mcp-client/README.zh.md:12,28,56-74,86-104,109,272-280`）。
- **Tools**：`defineTool` 声明参数/输出 schema 与 guidance；scope 分层、可 `include`/`restrict`/`guard`；流水线 `tools/pre-execute → guards → approval → tools/execute → post-execute → finalize → tools/result`（`$PKG/dsh-tools/README.zh.md:35,67,72,92-96,120-149`；`$DSH/docs/tool-execution-pipeline.zh.md:8,66`）。`timeoutMs` 仅声明，需 timeout-policy；on-demand 加载的 MCP 工具不受 `restrict` 过滤（`dsh-tools/README.zh.md:210`；`dsh-mcp-client/README.zh.md:278`）。
- **审批 vs 提问**：审批问“这个具体操作能否继续”，闭集 `allowed-once|rejected|cancelled|unavailable`，只有 `allowed-once` 放行、其余 fail-closed；策略 `ask|never`；`approval/asked|decided` 是 log-only 审计对并须在开放 turn 内；答者经 `approval/request` waterfall，第一个应答占位；请求不复述参数、只带 `callId`（`$DSH/docs/subsystems/approval.zh.md:21-49,51-88`）。`ask_user_question` 用于确认/选择/缺失信息，默认阻塞，`timed` 到期返回 `pending`，之后回答作为 user 消息到达；**超时绝不等于批准**；存活子 agent 不能调用（`$PKG/dsh-tool-ask-user/README.zh.md:12,28-44,62-74`）。
- **其它可换点**：`ctx.workflowEngine`、`ctx.subagents` provider、`ctx.skills` provider、`ctx.tools` 根注册表、approval answerer、`ctx.compaction` 后端、`ctx.jobs` 后端、`ctx.llm` 适配器、fs/sandbox（`architecture.zh.md:148-169`；`workflow.zh.md:5`；`$PKG/dsh-jobs/README.zh.md:126`）。**核心**不是某个类，而是 SessionEvent 词汇、Agent 生命周期、ToolStep/流水线等契约；连 agent loop 都是插件（`architecture.zh.md:9`）。

**可替换 vs 核心**：Provider/Engine（subagent 后端、workflow 引擎、skill/MCP 提供方、compaction、jobs）可换；Consumer（`tool-subagent`、`tool-workflow`、`tool-skill` 等）拥有模型侧 schema 与结果包络；不变的是事件/结果词汇与版本化协议。

## 4. 当前边界（0.3.0-rc.3）

| 问题 | 事实 | 依据 |
|---|---|---|
| workflow 持久化/恢复 | 无脚本/中间值/子 agent 检查点，重启不可续跑；仅展示记录与 job 生命周期 log-only 可回溯 | `dsh-workflow/README.zh.md:127`；`dsh-tool-workflow/README.zh.md:78`；`dsh-jobs-local/README.zh.md:61,142` |
| 可保存/复用 | 无已保存或嵌套 workflow；`meta.name` 称 persistence key 但无定义库；Ralph 是实验性固定循环消费者 | `dsh-workflow/README.zh.md:128`；`dsh-workflow-ptc/README.zh.md:28`；`workflow.zh.md:52-53` |
| 后台 | 有（工具层 `run_in_background` 默认 true，经 `ctx.jobs`），但 job/输出环仅进程内，退出即失 | `dsh-tool-workflow/src/index.ts:64`；`dsh-jobs-local/README.zh.md:142` |
| 循环图/显式图 | 无图 IR、无节点/边/条件边/循环原语/子图；编排=命令式 JS；循环=JS 控制流；`phase()` 仅展示；不能嵌套 workflow | `workflow.zh.md:41`；`dsh-workflow/README.zh.md:126-128`；`dsh-workflow-ptc/src/runtime.ts:33,78-82` |
| token 预算 | 无跨子 agent token 预算/统计；`tokenMeter` 仅会话级 surface 定价与压力；只有并发/总 agent/条目/同步超时及单次 `maxTokens` | `dsh-workflow/README.zh.md:129`；`dsh-workflow-ptc/README.zh.md:154`；`$DSH/docs/subsystems/token-meter.zh.md:13-29` |
| 实时控制台/中途 steer | 仅 observer-only `workflow/*` 与进程内 job 进度环；无运行中 workflow 的 steer/pause/resume/注入 API；前台阻塞父轮、靠 abort 取消；后台靠 `job_kill`；结算前 `job_output` 只有状态 | `workflow.zh.md:125`；`dsh-tool-workflow/README.zh.md:38,42,169`；`src/record.ts:2-8` |
| Teams 隔离目录 | 否；共享同一检出目录/文件系统；无 worktree、锁、合并、跨进程；`write_scopes` 仅提示；owner 不自动释放 | `dsh-agent-team/README.zh.md:12,38,195-196,201` |
| 其它 | 单进程：Teams、LocalJobRegistry、subagent 容量；容量 8/树且不排队；workflow 无整体超时；VM 非安全边界、网络不受文件策略限制 | `dsh-subagent/README.zh.md:53,59`；`dsh-workflow-ptc/README.zh.md:59,155`；`dsh-agent-team/README.zh.md:195` |

**文档漂移（核对时须以源码/当前 README 为准）**：`dsh-workflow/README:126` 仍写“仅支持前台收集”，但 0.3.0-rc.3 的 `tool-workflow` 已支持后台；`docs/subsystems/agent-team.zh.md` 被多处链接但本版本缺失；`dsh-workflow-ptc/README:53` 称工作流子级不进父目录，与同文件 71 行、`dsh-subagent/README:147` 及 `src/host.ts:218-233` 的 `delivery:'caller'` 本地创建语义冲突（需实测 `list_agents` 是否可见）。

## 5. 对 AgentLoom 的设计建议

> 写作期间仓库已冻结 `docs/contracts.md` v0.1。其方向（显式图含环 + 预算/无进展护栏、事件日志 + SQLite 快照、构造式 `ContextPacket` 而非继承对话、证据账本与独立 verifier、`human_gate`、控制面、MCP 宿主接口）与本备忘录的 DSH 结论一致；以下给出 DSH 依据与仍建议强化的点，字段级以该契约为准。

### 5.1 机制 → 可借鉴点 → AgentLoom 决策（速查）

| DSH 机制（上文） | 可借鉴点 | AgentLoom 决策 |
|---|---|---|
| 仅追加 Session 日志 + 派生视图 + `surfaceOp.replace` 引用遮蔽（§2） | “模型可见即已记录”；失败 attempt 保留；压缩可回查；未知事件拒绝重建 | 事件账本为唯一源；surface/log-only 双面；任务板、UI、审计都从日志派生；事件 schema 版本化+迁移 |
| spawn/fork + 名称/消息/中断/wait + 结构化提交（§1.1） | 显式上下文策略；树内寻址与权限；容量/深度；schema 校验在提交路径 | 每个 run 的子 agent 记录 context 策略；名称→id；仅祖先/授权者中断；inbox 等待；结果契约带证据引用 |
| Team 任务板 CAS + DAG + 归属 + 显式唤醒（§1.2） | 修订号防覆盖；依赖校验；显式权限；不把“任务变化”当唤醒 | 复用 CAS/DAG；另加 TTL 租约、心跳、自动回收、依赖满足自动唤醒、目录/分支隔离 |
| workflow 脚本 + fatal/逐项失败 + observer-only 事件（§1.3） | 动态扇出逃生舱；错误分类；事件隔离；结果值不广播；后台 job | 图/循环为主、脚本为逃生舱；统一错误码；事件与 run 句柄分离；后台可持久化 |
| skills/MCP/tools 分层 + 渐进披露 + 审批 fail-closed（§3） | 目录常驻/正文按需；工具流水线；审批一次性、超时≠批准 | 统一 Capability Registry + 版本/签名/权限/成本；审批与提问节点一等公民；单次授权绑定动作摘要与策略版本 |

### 5.2 必须补足/改造（对照 AgentLoom 目标）

| 目标 | DSH 缺口 | AgentLoom 决策 |
|---|---|---|
| 可移植到内部平台 | 深绑 Cordis/Node/ASAR profile；Team/Jobs 单进程；seam 在 TS 进程内 | 定义语言/框架中立的 Core Contract：`Run/Node/Task/Event/Evidence/Capability/Approval/Policy`。用适配器接内部模型网关、鉴权、存储、沙箱、可观测；事件 schema 版本化+迁移；借 seam 思想，不搬 Cordis 运行时 |
| 非线性/循环图 | workflow 是 JS 脚本+两个组合器，无图/循环/检查点 | 声明式 Graph IR：节点（agent/tool/approval/ask/human/subgraph/join/loop）、条件边、loop/foreach（maxIterations+预算+退出条件）、all/any/quorum join；静态校验（死锁/不可达/非法环）；编译为持久状态机；每节点/边 checkpoint、幂等键、重放；脚本降为动态逃生舱（受限、计时、审计） |
| 可复用人机工作流 | 无保存 workflow/版本库；审批与提问只是工具级调用；无人工任务节点 | 版本化 Workflow/Task 定义库；人工节点一等公民（审批、表单、选择、签核、提醒、升级、SLA）；暂停/恢复/转交/委托；决定绑定动作摘要、角色权限、策略版本；单次批准、失败闭合、超时≠批准；区分提问与授权 |
| 证据账本 | Session 内有 `seq`/引用，但限单 Session；无 claim 图、外部哈希、跨 Session 关联、签名/导出 | 独立证据层：每条 claim/artifact/decision 记录来源（URI、hash、事件 seq、tool call、时间、actor、模型路由、策略版本）与验证态（verified/unverified/contradicted/stale）；保留原始流/失败 attempt；可审计导出、重放与差异；敏感字段可审计脱敏（留指针/哈希） |
| 实时观测与干预 | 无运行中控制 API；workflow 前台阻塞、后台仅进程内且无 steer；订阅者只能看 | Run 为一等资源、与父轮解耦：持久 Run Store + 快照/增量流（SSE/WS）；每 run 控制台（节点图状态、token/成本、日志、等待中审批）；控制面 `pause/resume/cancel/steer/inject/approve/answer/retry` 分权并入账；中断语义明确；超时/重试/死信/恢复 |
| 共享能力库 | skills 文件系统分层、MCP 配置、tool 注册；无组织级目录、成本治理、配额；无 token 预算 | 组织/项目/个人 scope 的 Capability Registry：skill/tool/workflow/MCP connector 统一 manifest（版本、owner、权限、数据边界、成本模型、兼容性）；渐进披露；签名校验+灰度+弃用；run/node/task 三层预算（token/费用/时长）强执行，而非只数并发 |
| 平台治理 | 单用户单机；团队/任务/容量单进程 | 多租户、RBAC/ABAC、审批角色、配额、审计导出、凭据托管、跨进程租约与调度 |

### 5.3 建议的最小核心契约
8 个一等对象：`Run`、`Node`、`Task`、`Event`、`Evidence`、`Approval/Decision`、`Capability`、`Policy`。三条铁律：(1) 任何模型可见/人类可见结论可溯源到账本 seq+来源；(2) 外部副作用必须有幂等键并可重放；(3) 运行可 checkpoint/恢复，控制面操作全审计。执行器用 durable workflow（事件历史+幂等 activity）或事件驱动状态机；图模式与脚本模式共用 capability 调用与证据层。
**上下文**：DSH 走 fork/继承；AgentLoom 契约选构造式 `ContextPacket`（目标/约束/已验证事实/假设/工件索引/引导/按需 skill），比继承更利于防幻觉。建议保持“默认不继承父对话”；若需继承则做成显式节点选项并记录 manifest；每次 attempt 的 `context manifest`（裁剪、加载的 skill/工具）入账。
落地顺序：**P0** 账本+Run/Node 状态机+审批/提问节点+查询/取消；**P1** Graph IR、循环/子图、恢复/重放、实时控制台/steer、能力目录；**P2** 预算/配额、多审批/quorum/SLA、证据包导出/签名、多租户治理。

### 5.4 待实测
workflow 子级是否出现在 `list_agents`（README 矛盾）；父能否借标准 subagent 工具影响它们；`run_in_background` 在 Desktop 组合下实际可用性；中断/压缩边界的真实时序。
