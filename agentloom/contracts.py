"""AgentLoom 的稳定边界契约（Provider / Capability / 公共常量）。

这个模块只依赖标准库，是运行时、能力层与外部适配器共同遵守的“最小公分母”。
把公司内部平台接进来时，通常只需要实现 ``AgentProvider`` 与/或替换
``CapabilityRegistry``，不需要改引擎。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, runtime_checkable

API_PREFIX = "/api/v1"
FRAMEWORK_NAME = "AgentLoom"
FRAMEWORK_VERSION = "0.1.0"
SPEC_SCHEMA_VERSION = 1

#: ``next`` 中保留的 outcome 名；业务 outcome 不能使用它们。
RESERVED_OUTCOMES = ("default", "error")

#: Agent / Tool 输出的通用信封字段。
ENVELOPE_FIELDS = (
    "outcome",
    "summary",
    "data",
    "claims",
    "claim_verdicts",
    "artifacts",
    "open_questions",
    "state_patch",
    "usage",
)

#: 允许的 claim kind。
CLAIM_KINDS = ("finding", "hypothesis", "assumption")

#: Claim 的证据核验状态。
EVIDENCE_STATES = ("grounded", "artifact_missing", "quote_not_found", "unchecked")


@dataclass
class AgentRequest:
    """一次 Agent 节点尝试的完整输入。

    引擎负责构造 ``context`` / ``system_prompt`` / ``user_prompt``；Provider 只负责
    完成一次推理。Provider 可以返回 ``AgentResult`` 或符合通用信封的 ``dict``。
    """

    run_id: str
    workflow: str
    workflow_version: int
    node: dict[str, Any]
    attempt: int
    visit: int
    inputs: dict[str, Any]
    state: dict[str, Any]
    #: 结构化上下文包；具体字段见 docs/contracts.md。
    context: dict[str, Any]
    #: 已拼装好的系统提示（角色、防幻觉规则、输出协议）。
    system_prompt: str
    #: 已拼装好的用户提示（目标、证据、工件、技能、引导、节点指令）。
    user_prompt: str
    #: 当前节点可用于 tool calling 的 MCP 工具（已按 capabilities 白名单过滤）。
    tools: list[dict[str, Any]]
    #: 当前节点 output_schema（约束 ``data``；可以为 None）。
    output_schema: dict[str, Any] | None
    #: 当前 run 中所有仍生效的开发者引导（按时间升序）。
    guidance: list[dict[str, Any]]
    #: 协作式取消信号；长耗时 Provider 应定期检查。
    cancel_event: threading.Event
    #: 可选绝对截止时间（time.monotonic()），超时后应尽快返回或抛错。
    deadline_monotonic: float | None
    #: 调用一个已授权 MCP 工具。结果为 ``{capability, outcome, summary, data,
    #: artifacts:[metadata], is_error}``；artifacts 已由运行时落盘并分配 ID。
    call_capability: Callable[[str, dict[str, Any]], dict[str, Any]]
    #: 记录一条面向观察者的进度日志（可选）。
    emit: Callable[[str, dict[str, Any]], None]
    #: 上一次尝试失败的原因（用于修复输出 / 重试）；首次尝试为 None。
    last_error: str | None = None
    #: 最近一次工具调用结果（由引擎维护，供重试时参考）；初始为空列表。
    prior_tool_results: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class AgentResult:
    """Agent / Tool 的统一输出信封。"""

    outcome: str = "done"
    summary: str = ""
    data: Any = None
    claims: list[dict[str, Any]] = field(default_factory=list)
    claim_verdicts: list[dict[str, Any]] = field(default_factory=list)
    #: Provider 产生的工件，内容随结果返回，由运行时落盘并分配 artifact_id：
    #: ``{kind, title, content, media_type?}``。
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    state_patch: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)


@runtime_checkable
class AgentProvider(Protocol):
    """公司内部 Agent 平台的适配点。

    实现类可以是同步的；引擎在独立工作线程中调用它，并负责超时/取消。
    ``name`` 必须与配置中出现的一致。通过 ``providers.<name>.type: module`` 的
    配置加载，或由部署方在构造运行时时手工注入。
    """

    name: str

    def complete(self, request: AgentRequest) -> AgentResult | dict[str, Any]:
        """执行一次 Agent 推理并返回统一信封。"""
        ...


@runtime_checkable
class CapabilityRegistry(Protocol):
    """Skills + MCP 工具的统一目录与调用入口。"""

    def list_skills(self) -> list[dict[str, Any]]:
        """返回技能摘要：``{id, name, description, when_to_use, source, path?}``。"""
        ...

    def get_skill(self, name: str) -> dict[str, Any] | None:
        """返回技能全文：摘要字段 + ``body``。``name`` 可为 ``firmware-evidence``
        或 ``skill:firmware-evidence``。"""
        ...

    def list_tools(self, allowed: list[str] | None = None) -> list[dict[str, Any]]:
        """返回 MCP 工具描述：``{id, server, name, description, input_schema}``。

        ``allowed`` 为空/None 表示全部；支持 ``mcp:server/*`` 通配。
        """
        ...

    def call_tool(self, capability_id: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """调用 MCP 工具，返回 ``{is_error, content, structured, artifacts}``。

        ``artifacts`` 中的元素携带原始 ``content``，由运行时负责落盘与分配 ID。
        """
        ...

    def catalog(self) -> dict[str, Any]:
        """返回可序列化的目录：``{skills, mcp_servers, errors}``（供 UI/诊断）。"""
        ...

    def close(self) -> None:
        """关闭 MCP 子进程等资源。"""
        ...


class CapabilityInvoker(Protocol):
    """运行时向引擎/Provider 暴露的“已授权能力调用器”。"""

    def __call__(self, capability_id: str, arguments: dict[str, Any]) -> dict[str, Any]:
        ...


# ---------------------------------------------------------------------------
# 统一错误响应
# ---------------------------------------------------------------------------


def error_body(
    code: str, message: str, details: Any | None = None, *, retryable: bool = False
) -> dict[str, Any]:
    """HTTP/MCP 共用的错误包络。"""

    body: dict[str, Any] = {"error": {"code": code, "message": message}}
    if details is not None:
        body["error"]["details"] = details
    if retryable:
        body["error"]["retryable"] = True
    return body
