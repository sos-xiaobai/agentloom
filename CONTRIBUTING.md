# 参与 AgentLoom

欢迎 issue、讨论与 PR。这是一个偏工程实践的参考实现：**证据完整性、可恢复性与可观测性优先于“更自主”**。改动前建议先读 [架构设计](docs/architecture.md) 与 [契约](docs/contracts.md)。

## 本地开发

环境：Python 3.11+，唯一运行时依赖为 PyYAML；Windows / Linux / macOS 均可。

```powershell
python -m pip install -r requirements.txt
python scripts/run_demo.py --scenario all          # 5 个真实场景（Mock Provider + fixture MCP，离线）
python scripts/verify_acceptance.py --quiet        # 全量独立验收（约 100s；UI 测试需要 Chrome + websockets）
python -m unittest discover -s tests -p 'test_spec_contract.py'   # 纯 DSL/JSON Schema 单测
```

截图与浏览器 UAT 额外需要 `websockets` 与本机 Chrome/Edge（`python -m pip install -r requirements-dev.txt`）：

```powershell
python -m agentloom serve --config agentloom.yaml   # 终端 A，打开 http://127.0.0.1:8765
python scripts/capture_ui.py --base-url http://127.0.0.1:8765 --uat
```

## 可以贡献什么

- **真实 Provider 适配**：公司内部模型网关、Agent SDK 或非 OpenAI 协议适配（实现 `AgentProvider`；参考 `agentloom/providers.py` 与 [移植指南](docs/porting-guide.md)）。
- **真实场景模板**：把一次任务沉淀为 `workflows/*.workflow.yaml` + 必要 `skills/`，并附带可复现的输入/证据案例；避免把演示用 `scenario` 开关带进生产模板。
- **上下文完整性**：更严格的证据标准、多 verifier/quorum、冲突解决、可验证的 artifact 类型、提示注入纵深防御。
- **可观测性与 UI**：更多真实控制动作、可访问性、性能与长任务列表；不引入构建链或外部 CDN。
- **生产化适配**：Postgres/对象存储/队列、多副本租约、OIDC/RBAC、OTel、审批网关等；参考实现保持单机可跑。

## PR 约定

1. 先开 issue 说明问题与边界；安全漏洞不要公开提 issue，见 [SECURITY.md](SECURITY.md)。
2. **不降低安全断言**：`verified` 只能来自独立 verifier；不得按 attempt 或便捷路径放宽自证/quote 核验/权限检查。
3. 行为变更需同步：契约（`docs/contracts.md`）→ 实现 → 验收测试 → 文档/验证数字（不要写未验证的“已实现”）。
4. 新测试优先黑盒（真实 HTTP/SSE/MCP/CLI），不要在测试里 mock 掉核心安全路径。
5. 提交保持小而聚焦，说明“为什么”和“怎么验证”；涉及 UI 的改动请附真实截图或重跑 `capture_ui.py`。
6. 不要提交真实密钥、内部地址、客户数据或未脱敏日志；demo 数据必须是虚构或已授权公开的。

## 代码风格

- 仅标准库 + PyYAML；核心包 `agentloom/` 不引入 Web 框架或运行时依赖。
- 保持模块边界：`contracts.py` / `errors.py` 是稳定边界；`spec.py` 纯校验；`engine.py` 不直接依赖 Web 层。
- 中文注释/文档与既有风格一致；用户可见错误用可读中文并带稳定 `code`。
- 大改动请先写清状态机与失败语义，再写代码；参考 [契约](docs/contracts.md) 的“不变量”。

## 报告问题

请附：期望行为 / 实际行为、最小工作流或复现命令、run 快照或事件片段（**脱敏**）、环境（OS、Python 版本、Provider 类型）。  
安全漏洞请走 [SECURITY.md](SECURITY.md) 的私密渠道。
