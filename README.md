# AgentLoom

[![CI](https://github.com/sos-xiaobai/agentloom/actions/workflows/ci.yml/badge.svg)](https://github.com/sos-xiaobai/agentloom/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)

> **把一次性的多 Agent 对话，织成可复用、可观测、可干预的工程流水线。**
>
> 面向嵌入式软件工程师与公司内部 Agent 平台的可移植「超级协作智能体」框架。
> 参考实现 v0.1 · Python 3.11 · 仅依赖 PyYAML · 单机可跑 · 无厂商锁定
>
> 公开仓库：[github.com/sos-xiaobai/agentloom](https://github.com/sos-xiaobai/agentloom)

<details>
<summary><b>English overview</b> (full documentation is primarily in Chinese)</summary>

**AgentLoom** is an observable, steerable, portable **multi-agent workflow control plane**. A host/Lead agent decomposes a task into a versioned, reusable workflow; AgentLoom executes it as an explicit cyclic graph with structured fork/join concurrency and human gates. Every sub-agent gets a deliberately assembled context packet instead of the parent transcript, and its claims only become facts after deterministic evidence grounding and independent verifier approval. Shared Skills and allowlisted MCP tools are exposed through one capability registry. Runs are durable (SQLite event log + snapshots + artifacts), live-projected over SSE, and fully controllable: pause, resume, cancel, steer (queue or interrupt-and-rerun), gate decisions and retry. The repo ships a working embedded-firmware evidence-loop demo, a zero-build Web console, 17 host-facing `loom_*` MCP tools, and an independent 172-test acceptance report. Runtime: Python 3.11 + PyYAML only. Start with `python scripts/run_demo.py --scenario all`; docs: [architecture](docs/architecture.md), [contracts](docs/contracts.md), [porting guide](docs/porting-guide.md), [verification report](docs/verification-report.md). Known limits: single-machine control plane, real LLM adapters not live-tested, prompt-injection mitigation is prompt/permission-level, at-least-once recovery. MIT licensed.

</details>

![AgentLoom 架构总览](docs/assets/architecture.png)

## 这是什么

AgentLoom 是一套**多智能体工作流控制面**：它把“拆解任务 → 编排子 Agent → 共享技能/工具 → 核验证据 → 人工审批 → 产出结论”做成可版本化、可恢复、可实时观察、可随时介入的工程系统。

它由两层组成：

- **Lead / 宿主 Agent**（你公司内部现有的 code agent 即可）：负责理解任务、拆解步骤、选择或生成工作流、处理阻塞、向人汇报；
- **AgentLoom**：负责执行与约束——调度图、构造上下文、核验证据、管理预算、记录事件、实时投影、提供暂停/取消/引导/审批/重试，并把工具集通过 MCP 暴露给 Lead。

它**不是**一个更大的 Agent，也不是另一个模型网关；它是让 Agent 之间的协作**可复用、可约束、看得见、能插手**的那层骨架。

## 它如何回应你的需求

| 你的诉求 | AgentLoom 的做法 |
|---|---|
| 拆解任务并构建**可复用工作流** | Lead 按方法论拆解 → 声明式 DSL → `loom_validate_workflow` → `loom_save_workflow` 版本化 → `loom_start_run`。先复用模板，不匹配再生成；工作流可评审、可回归。 |
| 管理多个子 Agent，**防上下文幻觉** | 每个 Agent 只拿到预算内构造的 `ContextPacket`（不继承父对话）；结论是 `claim`，必须带 `artifact + quote`；引擎做确定性证据复核；独立 verifier 才能把 `supported` 提升为 `verified`；只有 verified 能进入事实区。 |
| 所有 Agent 共享 **Skills / MCP 库** | 统一 `CapabilityRegistry`：Skills 渐进披露（目录常驻、正文按需），MCP 工具按节点白名单授权；调用产生工件、事件与来源；工具失败不伪造成功。 |
| **非线性、多方向、循环** 工作流 | 显式状态图 + outcome 转移 + fork/join 并发；环是合法的，但受访问上限、全局预算、无进展检测与人工出口约束；超限成为可处理的 blocker，不会无限循环。 |
| **实时看见**步骤、状态、耗时、阻塞 | 事件溯源 + SSE 实时投影：节点图、attempt 耗时、预算使用、阻塞卡片、证据账本、Context 构成、事件流；历史可回放。 |
| 方便**打断 / 给引导** | `pause`（在途收尾后暂停）、`cancel`（协作取消）、`steer`（排队到下一上下文，或中断当前步骤带引导重跑）、`decide`（人工审批）、`retry`（带引导/放宽预算继续）；全部持久、审计、状态机内生效。 |
| **移植到公司内部平台**，让 Agent 调用 | 只依赖适配点：`AgentProvider`（模型/内部 Agent）、`CapabilityRegistry`（工具/技能）、HTTP/MCP 入口。提供 MCP stdio `loom_*` 工具、REST API、CLI 与零构建 Web 控制台。DSH 只是设计灵感，不是运行时依赖。 |

## 核心特性

- **图执行**：`agent` / `tool` / `human_gate` / `fork` / `join` / `end`；outcome 转移、环、结构化并发；静态校验在保存/启动前拦截坏图。
- **证据完整性**：claim 入账 → quote 原文复核 → 独立 verifier 权限分离（禁止自证、仅 `supported` 可升级、可推翻）→ 冲突检测 → 事实区/待验证/假设/拒绝分区。
- **上下文防火墙**：`ContextPacket` + manifest；预算裁剪；Skill 渐进披露；不可信工件与指令隔离；缺失信息显式进入开放问题。
- **可靠运行**：事件日志 + 原子快照；暂停/恢复/取消/中断/重试；重启后未终态 run 明确阻塞并可从持久化状态继续；至少一次语义如实声明。
- **护栏**：`max_steps`、每节点访问上限、`max_agent_calls`、`max_tokens`、`max_wall_seconds`、并发上限、无进展检测。
- **实时控制台**：SVG 工作流图、节点耗时与回环、阻塞与审批、Steer、预算条、证据账本、工件预览、事件流、新建运行。
- **Agent 可调用**：面向宿主 Agent 的 MCP 工具（`loom_list_workflows`、`loom_validate_workflow`、`loom_save_workflow`、`loom_start_run`、`loom_wait_run`、`loom_steer_run`、`loom_decide_gate`、`loom_retry_run`、`loom_get_run_events` 等）。
- **可插拔**：OpenAI-compatible Provider（含 tool-calling 循环）、可加载的自定义 Provider 模块、真实 MCP stdio 客户端、Skills 目录、版本化模板库。

![证据与上下文完整性闭环](docs/assets/evidence-flow.png)

> 模型输出只是 `claim` 提议；系统用 artifact 哈希、quote 原文复核、独立 verifier 与人工 gate 决定什么能成为事实。详见 [抗幻觉设计](docs/context-integrity.md)。

## 3 分钟跑起来

环境：Python 3.11+。示例使用确定性 Mock Provider 与 fixture MCP 工具，**不需要模型 API key、不需要 Node、不需要联网**。

```powershell
# 1) 安装唯一第三方依赖
python -m pip install -r requirements.txt

# 2) 启动 AgentLoom 控制面（内含演示工作流、MCP 工具子进程）
python -m agentloom serve --config agentloom.yaml
# 打开 http://127.0.0.1:8765
```

```powershell
# 3) 另开终端：跑通「UART 缺陷定位与证据闭环」
#    自动经历：并行取证 → 一次回环 → 错误假设被拒 → 正确结论 verified → 人工审批 → 报告
python scripts/run_demo.py --scenario resolved

# 停在人工审批，并保持控制面运行（默认 8765），供你在控制台里操作/截图
python scripts/run_demo.py --scenario blocked-at-gate --keep-server
# 浏览器打开 http://127.0.0.1:8765/ ，处理完按 Ctrl+C 停止（运行数据保留在 data_dir）

# 循环护栏（synthesize 访问上限）触发阻塞 → 补充引导并放宽预算 → 恢复完成
python scripts/run_demo.py --scenario stuck-then-guide

# 一次跑完全部 5 个场景（resolved / blocked-at-gate / stuck-then-guide / steer / minimal）
python scripts/run_demo.py --scenario all
```

演示的完整讲解（看图、看证据、如何审批/Steer/打断/恢复）见 [demo-walkthrough.md](docs/demo-walkthrough.md)。  
无浏览器时也可以用 CLI：

```powershell
python -m agentloom validate workflows/firmware-defect-triage.workflow.yaml
python -m agentloom run firmware-defect-triage --input scenario=normal --wait
```

## 控制台：看得见，也能插手

![完成态控制台](docs/assets/dashboard-completed.png)

![Human gate 阻塞态](docs/assets/dashboard-blocked.png)

更多真实截图：[非 gate 阻塞（stuck）](docs/assets/dashboard-stuck.png) · [节点检查器](docs/assets/dashboard-inspector.png) · [新建运行](docs/assets/dashboard-newrun.png) · [工件预览](docs/assets/dashboard-artifact.png)。截图由 `scripts/capture_ui.py` 通过真实 Chrome/CDP 对真实运行生成，可重跑；只有截图/UAT 脚本需要额外的 `websockets` 与本机 Chrome/Edge（`pip install -r requirements-dev.txt`），控制面与示例运行不需要。

- 左侧选择 run；中间图显示节点状态、耗时、访问次数、回环；右侧看节点 attempts、Context 构成、证据账本与工件原文。
- 顶部实时显示运行状态、墙钟、steps / agent_calls / tokens 预算、SSE 连接状态，以及暂停/恢复/取消。
- 阻塞卡片直接说明卡在哪：人工审批给出决策与意见输入；预算/无进展/节点错误给出引导 + 重试 + 放宽额度。
- 运行中可发送 **Steer 引导**；勾选“中断当前步骤并用引导重跑”会取消当前在途 attempt 并以同一节点重新执行，不消耗重试额度。
- 所有操作走真实 API；UI 无构建、无 CDN、无外部字体，内网可用。

> 截图来自真实 demo 运行后的控制台；若图片未显示，请查看 [docs/assets](docs/assets/) 与 [验证报告](docs/verification-report.md)。

## 让宿主 Agent 调用它

注册 AgentLoom 的 stdio MCP 服务（任何支持 MCP 的 Agent 平台均可）：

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

Lead 的典型工作循环（先复用，再创作；遇阻塞就介入）：

```text
1. loom_list_workflows                         # 有可复用模板吗？
2. loom_start_run(workflow, inputs, idempotency_key)
3. loom_wait_run(run_id)                       # 结束或 blocked 立即返回，不干等
4. blocked?  human_gate → 交给用户决定 → loom_decide_gate
             预算/无进展/错误 → 说明原因 → loom_retry_run(guidance, extend)
             运行中想纠偏 → loom_steer_run(run_id, message, interrupt?)
5. loom_get_run(run_id) / loom_get_run_events / loom_get_artifact
6. 回答用户：verified 事实 + 证据引用；未验证假设与开放问题单独列出
```

没有合适模板时，Lead 负责拆解并用框架把工作流沉淀成可复用资产：

```text
loom_validate_workflow(spec) → 修正校验错误 → loom_save_workflow(spec) → loom_start_run(...)
```

- 给 Lead 的编排提示词、拆解方法、角色/证据/验收设计：见 [authoring-playbook.md](docs/authoring-playbook.md)。
- 完整工具清单与返回语义：见 [contracts.md](docs/contracts.md) §8。
- 接到公司内部 Agent 平台/模型/工具/鉴权/存储的具体做法：见 [porting-guide.md](docs/porting-guide.md)。

## 示例：UART 缺陷定位的证据闭环

`workflows/firmware-defect-triage.workflow.yaml` 是一条真实的非线性工作流：

```text
          ┌─ code_scan（源码/配置）─┐
intake ── fork                         join ── synthesize ── verify_claims ──(verified)── human_gate ── report ── end
          └─ log_scan（字段日志）──┘                  ▲               │
                                                      └── needs_rework ┘
```

- `code_scan` 与 `log_scan` 并行取证，通过真实 MCP 工具读取 fixture 文件并产出工件；
- `synthesize` 第一轮会提出一个**看起来合理但错误**的根因（引用真实但会被反证的原文）；`verify_claims` 独立核验后拒绝并退回；
- 第二轮带着 verifier 的拒绝理由与已有证据回到 `synthesize`，改为由正确证据支撑的结论，`verify_claims` 通过；
- `human_gate` 等待工程师批准；`report` **只基于 verified facts** 写最终报告，未验证假设与开放问题单独列出；
- `stuck-then-guide` 场景故意让模型重复提出相同假设：synthesize 第 3 次访问触发 `loop_limit_exceeded`（访问上限 3/3）阻塞；补充引导（如“优先核对 DMA 完成中断与 UART ISR 的优先级”）并 `retry` 后继续，第 4 轮采纳引导并通过；验证了“可见阻塞 + 人工引导 + 恢复”。（`no_progress` 由独立验收用“无新增进展的循环”覆盖——demo 中每次新 claim 都算进展，因此先撞访问上限。）

示例中的证据引用由 Mock Provider 实际调用 MCP 读取工件、动态构造 `artifact_id` 与原文 quote，不是硬编码结果；它用于稳定演示框架行为，不代表真实模型的推理质量。接真实模型只需替换 Provider（见移植指南）。

## 架构一页

![架构总览](docs/assets/architecture.png)

- **入口平面**：开发者控制台、宿主 Agent（MCP/REST）、CLI/CI，共用同一份状态；
- **控制面**：版本化工作流、图调度、策略护栏、Context Builder、证据账本、工件库、事件日志、SSE 投影、恢复；
- **执行与能力**：Agent Provider（内部模型/OpenAI-compatible/Mock）、MCP 工具与 Skills 目录；
- **可复用资产**：版本化模板、技能、验证样例与回归输入。

完整设计、与 DeepSeek Harness 的异同、关键取舍与路线图见 [docs/architecture.md](docs/architecture.md)。

## 仓库结构

```text
agentloom/          运行时核心与接入层（Python 包）
  spec.py           DSL 校验、规范化、图编译
  json_schema.py    轻量 JSON Schema 子集
  store.py           SQLite 事件日志 + 快照 + 工件 + 修复信息
  context.py        ContextPacket、证据核验、claim 状态机、verifier 规则
  engine.py         图调度、fork/join、环、预算、控制、恢复
  server.py         HTTP/API + SSE + 静态控制台
  providers.py      OpenAI-compatible / 模块化 Provider
  capabilities.py   Skills、MCP stdio 客户端、白名单调用
  client.py         LoomClient（urllib）
  mcp_server.py     面向宿主 Agent 的 MCP 控制服务
  cli.py / __main__.py
web/                无构建 Web 控制台（HTML/CSS/JS/SVG）
workflows/          版本化工作流模板
skills/             共享技能库
examples/firmware/  嵌入式 fixture、MCP 工具服务、确定性 Mock Provider
scripts/            demo、验收、架构图与 UI 截图脚本
tests/              独立验收与故障注入测试
docs/               架构、契约、抗幻觉、移植、DSL、演示与验证报告
```

## 验证

独立 verifier 采用**全黑盒**方式验证（临时目录 + 随机端口 + 真实子进程 + 独立 FakeProvider/MCP/假 OpenAI 服务 + 真实 Chrome CDP），验证期间不修改实现、不削弱安全断言：

- **自动化验收**：`python scripts/verify_acceptance.py` → **172 passed / 0 failed / 0 error / 0 skipped**（独立验收 102.5s；Lead 在最终代码上复跑 96.6s；14 组：spec 53、engine 28、loops 15、fork_gate 10、controls 12、evidence 11、context 9、events 8、mcp 5、provider 6、cli 6、adversarial 3、demo_ui 3、smoke 3）。
- **端到端 demo**：`python scripts/run_demo.py --scenario all` → **5/5 场景、211/211 场景内检查**（resolved 55、blocked-at-gate 11、stuck-then-guide 69、steer 66、minimal 10）。
  - resolved：synthesize/verify 各 2 次（真实环回 1 次）；9 verified / 2 rejected；124 事件、17 工件、约 70k tokens、report 14,597 字符。
  - stuck：`loop_limit_exceeded`（synthesize 3/3）→ `retry` + guidance → 第 4 次 synthesize 修订 → 9 verified / 4 rejected、171 事件。
  - steer：在途 queue-steer → 暂停/恢复 → 下一轮采纳 guidance；2 次 synthesize/verify、130 事件。
- **真实浏览器 UAT**（Chrome 158 headless CDP，1440×900，真实 demo 数据，无 mock）：页面加载、run 列表/切换、12 节点图、节点 inspector、证据账本、工件页签、gate 意见 + approve（进入 completed）、queue steer、新建运行、pause→resume→completed、cancel→cancelled；**console error/exception = 0**；11 张 UAT 截图在 `docs/assets/verification/`。
- **控制台交互自测**（ui-dev，Chrome CDP，真实 API）：**56/56** 检查通过，覆盖深链、节点/attempt、证据筛选与冲突提示、artifact 预览、新建→stuck→引导重试→gate reject/approve、queue steer 与中断重跑、暂停/恢复、取消、SSE 断线轮询兜底、token 登录、1440/1280 布局；console error/exception = 0；逐条证据见 `web/uat-report.json`。
- **缺陷闭环**：独立验收发现 2 个真实缺陷并完成修复/复测——D1（P0）重试时 `last_error` 未回填导致修复反馈丢失；D2（P1，对通用 fork→join→下游流程为 P0）join 后下游 Agent 拿不到 `branch_results`。无未解决 P0/P1。
- 完整验收矩阵、故障注入/对抗结果、修复记录、UI UAT 明细、未覆盖项与残余风险：见 [docs/verification-report.md](docs/verification-report.md)。
- 公开仓库的 GitHub Actions（[ci.yml](.github/workflows/ci.yml)）在 Ubuntu / Python 3.11 上运行非 UI 验收、5 个 demo 场景与 selfcheck；Chrome/websockets 驱动的 UI UAT 在本地运行（`scripts/capture_ui.py --uat` / `verify_acceptance.py --group demo_ui`）。

> 本 README 中的“已支持”均对应参考实现与验证报告；真实 LLM 未联调（仅 Mock + 假 OpenAI HTTP）、Prompt Injection 仅在提示词/权限边界内缓解、单机/无 RBAC 等未覆盖项，在 [architecture.md §10](docs/architecture.md#10-参考实现与验证)、[verification-report.md §9](docs/verification-report.md) 与 [porting-guide.md](docs/porting-guide.md) 中明确列出。

## 移植到公司内部平台：最小路径

1. **模型/Agent**：实现一个 `AgentProvider.complete(request)`，调用公司内部 LLM/Agent API（或先用 `openai_compatible` 类型验证）。处理 system/user prompt、结构化 JSON 信封、tool calling、usage、取消与超时。
2. **工具/技能**：把现有 skills 目录挂到 `skills_dir`；把内部工具包一层 MCP stdio（或接公司 MCP 网关），在节点 `capabilities` 里按最小权限声明。
3. **宿主入口**：在内部 Agent 平台注册 `python -m agentloom mcp`，或在平台流程中用 REST/CLI 启动；把 [authoring-playbook](docs/authoring-playbook.md) 的编排规则加入 Lead 的系统提示词。
4. **身份/存储/高可用**：PoC 用单机 + Bearer token；试点/生产化再接 OIDC/RBAC、Postgres、队列/Worker、对象存储、OTel、审批 IM 等——映射、代码骨架、部署拓扑与迁移验收见 [porting-guide.md](docs/porting-guide.md)。

## 边界与诚实声明

- **参考实现是单机控制面**：SQLite + 本地工件 + 单进程线程，不是高可用/多租户生产平台；多副本、OIDC/RBAC、队列、沙箱、OTel、IM 审批、Postgres 等属于移植工作，文档明确列为未覆盖。
- **抗幻觉不是“零幻觉保证”**：quote 复核只证明原文存在；独立 verifier 仍可能判断错误；人可能误批；提示词规则不能替代工具沙箱。AgentLoom 的价值在于让错误**更难进入事实、留下可审计痕迹、可被发现与纠正**。
- **恢复是至少一次语义**：崩溃时在途工具可能已产生外部副作用；有副作用的工具应使用幂等键。参考实现不会自动重跑未知副作用步骤，而是停下等待 `retry`/`cancel`。
- **v1 限制**：平面 fork/join（不支持嵌套/分支内人审）、无任意代码节点、无动态任务板/子图、stdin-stdio MCP、无二进制工件、无多 verifier/quorum、统一 token 估算、无线上真实 LLM 压测。详见架构与移植文档。
- **DSH 只是灵感来源**：AgentLoom 是独立实现，不复制 DSH 源码、不依赖 Cordis/Node；DSH 具体版本与机制事实见 [调研备忘录](docs/research/dsh-patterns.md)。

## 文档索引

| 文档 | 内容 |
|---|---|
| [架构设计](docs/architecture.md) | 需求→设计映射、总体架构、图运行时、抗幻觉、控制面、可移植性、取舍、路线图 |
| [契约与 API](docs/contracts.md) | 冻结 DSL/信封/Claim 规则、HTTP/SSE、Provider/Capability 接口、验收清单 |
| [抗幻觉设计](docs/context-integrity.md) | 威胁模型、Context/证据状态机、嵌入式证据清单、攻击 walkthrough、边界 |
| [移植指南](docs/porting-guide.md) | 最小接入、内部平台映射、部署拓扑、安全、迁移步骤、验收与风险 |
| [工作流 DSL](docs/workflow-spec.md) | 字段、节点、outcome、fork/join、环、预算、模板、schema、错误码 |
| [编写手册](docs/authoring-playbook.md) | 任务拆解方法、角色/证据/验收设计、复用与治理、反模式 |
| [演示手册](docs/demo-walkthrough.md) | 启动、5 个场景、控制台操作与预期结果 |
| [验证报告](docs/verification-report.md) | 测试矩阵、通过/失败记录、故障注入、UAT、未覆盖与残余风险 |
| [DSH 调研](docs/research/dsh-patterns.md) | DeepSeek Harness 0.3.0-rc.3 机制事实、边界与对 AgentLoom 的启示（参考公开上游） |
| [CHANGELOG](CHANGELOG.md) | v0.1.0 公开版本内容与验证摘要 |
| [CONTRIBUTING](CONTRIBUTING.md) / [SECURITY](SECURITY.md) | 参与方式、PR 约定与漏洞报告渠道 |

## 参与贡献与安全

- 欢迎 issue、讨论与 PR：先读 [CONTRIBUTING.md](CONTRIBUTING.md)；改动安全边界前请先读 [契约](docs/contracts.md) 与 [SECURITY.md](SECURITY.md)。
- 安全漏洞请使用 GitHub 的 **Security Advisories** 私密报告（`Security` → `Report a vulnerability`），不要公开提交可利用细节。
- 上游灵感：DeepSeek Harness（[deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness)，MIT）。AgentLoom 是独立实现，不包含其源码、不依赖其运行时；具体机制调研与版本见 [DSH 调研](docs/research/dsh-patterns.md)。

## License

[MIT](LICENSE) © 2026 AgentLoom contributors。第三方依赖与灵感来源的许可信息见 [LICENSE](LICENSE) / [NOTICE](NOTICE)。

---

**AgentLoom v0.1** · 为嵌入式与平台工程师打造：让多 Agent 协作像固件流水线一样可版本化、可观测、可回滚、可追责。
