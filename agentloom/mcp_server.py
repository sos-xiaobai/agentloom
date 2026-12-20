"""对宿主 Agent 暴露的 AgentLoom MCP stdio 服务（零依赖内置 JSON-RPC）。

启动：``python -m agentloom mcp``（或 ``python -m agentloom.mcp_server``）。

* 传输：stdin/stdout 一行一条 JSON-RPC 2.0；**stdout 只输出协议消息**，日志/诊断
  一律走 stderr；
* 协议：MCP ``2024-11-05`` 兼容：``initialize``、``notifications/initialized``、
  ``ping``、``tools/list``、``tools/call``；
* 工具名固定为契约 §8 的 17 个 ``loom_*``，全部经 :class:`LoomClient` 调用 HTTP
  控制面（``AGENTLOOM_URL``，默认 ``http://127.0.0.1:8765``；可选
  ``AGENTLOOM_TOKEN``）；本进程不持有任何运行状态；
* 成功结果同时给 ``content[0].text``（JSON 文本）与 ``structuredContent``；
  工具级错误返回 ``isError:true`` + 错误 JSON 文本/structuredContent；仅协议级
  错误（坏 JSON、未知 method 等）才用 JSON-RPC error。
"""
from __future__ import annotations

import copy
import json
import os
import sys
import traceback
from typing import Any, Callable, IO

import yaml

from .client import DEFAULT_BASE_URL, LoomAPIError, LoomClient
from .contracts import FRAMEWORK_NAME, FRAMEWORK_VERSION

__all__ = [
    "HOST_AGENT_GUIDE",
    "LoomMCPServer",
    "MAX_WAIT_TIMEOUT_S",
    "PROTOCOL_VERSION",
    "SERVER_NAME",
    "TOOL_DEFS",
    "serve_stdio",
]

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "agentloom"
DEFAULT_WAIT_TIMEOUT_S = 30.0
MAX_WAIT_TIMEOUT_S = 300.0
RUN_STATUSES = ("queued", "running", "paused", "blocked", "completed", "failed", "cancelled")

HOST_AGENT_GUIDE = """AgentLoom 是面向宿主 Agent 的多智能体工作流控制面。你通过 loom_* 工具完成：拆解 → 校验 → 保存 → 启动 → 等待 → 干预 → 取结果。

典型调用序列：
1. 探索：loom_list_workflows / loom_get_workflow；需要新工作流时先 loom_validate_workflow（返回 valid/errors/warnings，非法不是工具错误），修正后 loom_save_workflow。
2. 启动：loom_start_run（立即返回 202 快照，不阻塞）→ loom_wait_run（阻塞等待，默认 30s、最大 300s；run 达到 completed/failed/cancelled 或 blocked 即返回；超时返回 {snapshot, timed_out:true}，run 仍在后台运行，可再次 wait）。
3. 处理 blocked（不是完成！检查 snapshot.run.status 与 snapshot.blockers）：
   - kind == "human_gate"：用 blocker.options[].id 调 loom_decide_gate(run_id, blocker_id, decision, comment?)。
   - 其他（node_error / loop_limit_exceeded / budget_exhausted / no_progress / unhandled_outcome / engine_restart）：可 loom_retry_run（可带 guidance 与 extend 放宽预算）；human_gate 未决时必须先 loom_decide_gate。
   - 需要补充方向时随时 loom_steer_run；interrupt=true 会中断当前在途步骤并以同一 token + 新引导重跑。
4. 运行中控制：loom_pause_run / loom_resume_run / loom_cancel_run（协作式取消）。
5. 读结果：loom_get_run 看最终 result / claims / artifacts；loom_get_run_events 增量读事件（after_seq）；loom_get_artifact 读工件正文（claim 的 quote 必须能在正文逐字匹配）；loom_list_capabilities 看共享 skills 与 MCP 工具目录。
6. 失败处理：工具错误统一为 isError:true + 文本/structuredContent 里的 {"error":{code,message,details?,status?}}；按 code 修正参数后重试。服务未启动/网络错误请检查 AGENTLOOM_URL（默认 http://127.0.0.1:8765）。

证据纪律：只把 claims 中 status=="verified" 的条目当事实；supported 仍需独立验证；不得编造 artifact_id / quote。"""

# ---------------------------------------------------------------------------
# 工具 schema（JSON Schema，required 准确；租户/宿主可据此生成函数签名）
# ---------------------------------------------------------------------------

_P_RUN_ID = {
    "type": "string",
    "minLength": 1,
    "description": "运行 ID，形如 run_<12hex>（loom_start_run / loom_list_runs 返回）。",
}
_P_ARTIFACT_ID = {
    "type": "string",
    "minLength": 1,
    "description": "工件 ID，形如 art_<12hex>（RunSnapshot.artifacts / loom_get_run 返回）。",
}
_P_WORKFLOW_NAME = {
    "type": "string",
    "minLength": 1,
    "description": "工作流 name（稳定标识，^[a-z][a-z0-9-]*$），例如 firmware-defect-triage。",
}
_P_VERSION = {
    "type": "integer",
    "minimum": 1,
    "description": "工作流版本号（正整数）；省略表示 latest。",
}
_P_SPEC = {
    "type": "object",
    "description": (
        "工作流 DSL 对象（schema_version/name/version/title/description/tags/entry/inputs/state/"
        "policy/nodes，见 docs/contracts.md §3）。schema 以对象为主；实现也容忍 YAML 字符串"
        "（便利，不推荐）。"
    ),
}
_P_INPUTS = {
    "type": "object",
    "description": "工作流输入键值对象；必须满足该工作流 inputs 的 required/type/enum，未知键会被拒绝（422）。",
}
_P_METADATA = {"type": "object", "description": "随 run 保存的任意元数据（如 title、owner、来源链接）。"}
_P_AFTER_SEQ = {
    "type": "integer",
    "minimum": 0,
    "default": 0,
    "description": "只返回 seq 大于该值的事件（增量轮询/断线重连）；默认 0 表示从头。",
}
_P_EVENTS_LIMIT = {
    "type": "integer",
    "minimum": 1,
    "maximum": 5000,
    "default": 500,
    "description": "最多返回的事件条数（1..5000，默认 500）。",
}
_P_RUNS_LIMIT = {
    "type": "integer",
    "minimum": 1,
    "maximum": 200,
    "default": 50,
    "description": "最多返回的运行条数（1..200，默认 50）。",
}
_P_OFFSET = {"type": "integer", "minimum": 0, "default": 0, "description": "分页偏移（默认 0）。"}


def _tool(name: str, description: str, properties: dict[str, Any] | None = None, required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties or {}}
    if required:
        schema["required"] = list(required)
    return {"name": name, "description": description, "inputSchema": schema}


TOOL_DEFS: list[dict[str, Any]] = [
    _tool(
        "loom_list_workflows",
        "【只读】列出已保存的工作流模板摘要：{workflows:[{name, latest, versions, title, description, tags}]}。"
        "不启动 run、不阻塞。用于发现可用的工作流 name，再决定 loom_get_workflow 或 loom_start_run。",
    ),
    _tool(
        "loom_get_workflow",
        "【只读】按 name 与可选 version 读取工作流规格：{name, version, spec}（缺省 version=latest）。"
        "用来查看 entry/inputs/policy/nodes，决定启动时需要哪些 inputs。",
        {"name": _P_WORKFLOW_NAME, "version": _P_VERSION},
        ["name"],
    ),
    _tool(
        "loom_validate_workflow",
        "【只读/离线】校验工作流 DSL（不保存）。返回 {valid, errors:[{path,code,message}], warnings, normalized?, edges?}；"
        "即使工作流非法也以成功结果返回 valid:false（不是工具错误），请按 errors 修正 spec 后重新校验。"
        "保存或启动前建议先调用本工具。",
        {"spec": _P_SPEC},
        ["spec"],
    ),
    _tool(
        "loom_save_workflow",
        "【写入】校验并保存工作流为新版本（保留历史版本）：{name, version}。spec 为 DSL 对象；"
        "同名同版本已存在时需 overwrite=true，否则报 409 CONFLICT；非法 spec 报 422。"
        "保存成功后可用返回的 name/version 调 loom_start_run。",
        {
            "spec": _P_SPEC,
            "overwrite": {
                "type": "boolean",
                "default": False,
                "description": "是否覆盖同名同版本（默认 false，冲突 409）。",
            },
        },
        ["spec"],
    ),
    _tool(
        "loom_start_run",
        "【写入/启动】创建工作流 run 并立即返回 202 RunSnapshot（不阻塞等待执行）。"
        "可用 version 指定版本（缺省 latest），inputs 必须符合工作流 inputs 定义（非法 422 INPUT_INVALID），"
        "metadata 任意保存，idempotency_key 用于重复请求去重（同 key 返回已有 run）。"
        "启动后请用 loom_wait_run(run_id) 等待执行到终态或 blocked。",
        {
            "workflow": _P_WORKFLOW_NAME,
            "inputs": _P_INPUTS,
            "version": _P_VERSION,
            "metadata": _P_METADATA,
            "idempotency_key": {
                "type": "string",
                "description": "幂等键：相同 key 的重复 POST /runs 返回已有 run（200），避免重复启动。",
            },
        },
        ["workflow"],
    ),
    _tool(
        "loom_list_runs",
        "【只读】查询运行列表：{runs:[RunSummary], total}，按 updated_at 倒序。可按 status（queued/running/paused/"
        "blocked/completed/failed/cancelled）、workflow 过滤，limit 1..200（默认 50）、offset 分页。"
        "不阻塞；用于找回已有 run_id 或浏览历史。",
        {
            "status": {"type": "string", "enum": list(RUN_STATUSES), "description": "按运行状态过滤。"},
            "workflow": {"type": "string", "description": "按工作流 name 过滤。"},
            "limit": _P_RUNS_LIMIT,
            "offset": _P_OFFSET,
        },
    ),
    _tool(
        "loom_get_run",
        "【只读】读取完整 RunSnapshot：run（status/usage/result/error 等）、workflow、edges、nodes（含 attempts）、"
        "blockers、claims、artifacts、guidance、decisions、events（最近 100 条）。不阻塞；"
        "用于查看当前状态、最终 result、证据账本或阻塞原因。",
        {"run_id": _P_RUN_ID},
        ["run_id"],
    ),
    _tool(
        "loom_wait_run",
        "【阻塞等待】轮询 run 直到 status 为 completed / failed / cancelled，或到达 blocked 即返回（blocked 表示需要处理，"
        "不是完成）。timeout_s 默认 30、最大 300（超过按 300 处理；0 表示只查询一次）。"
        "正常返回 {snapshot}；等待超时返回 {snapshot, timed_out:true}，此时 run 仍在后台运行，可再次调用 loom_wait_run。"
        "拿到 snapshot 后请检查 snapshot.run.status 与 snapshot.blockers：blocked 时按 blocker 调 loom_decide_gate / "
        "loom_retry_run / loom_steer_run。",
        {
            "run_id": _P_RUN_ID,
            "timeout_s": {
                "type": "number",
                "minimum": 0,
                "maximum": 300,
                "default": 30,
                "description": "最长阻塞等待秒数（默认 30，最大 300；超时返回 timed_out:true 与当前快照）。",
            },
        },
        ["run_id"],
    ),
    _tool(
        "loom_pause_run",
        "【控制】请求暂停运行：仅 queued/running 合法；在途 attempt 允许收尾，之后不再派发新节点，run→paused"
        "（中间态见 pause_requested）。返回最新快照。不会取消在途节点；要与取消区分。",
        {
            "run_id": _P_RUN_ID,
            "reason": {"type": "string", "description": "可选：暂停原因（记录到事件日志）。"},
        },
        ["run_id"],
    ),
    _tool(
        "loom_resume_run",
        "【控制】恢复被暂停的 run：仅 paused 合法；重新调度并派发待执行节点。可附带 guidance（追加到后续上下文）。"
        "不会解除 blocked 的 blocker（human_gate 用 loom_decide_gate，其他 blocker 用 loom_retry_run）。返回最新快照。",
        {
            "run_id": _P_RUN_ID,
            "guidance": {"type": "string", "description": "可选：恢复时追加给后续 Agent 上下文的引导。"},
        },
        ["run_id"],
    ),
    _tool(
        "loom_cancel_run",
        "【控制】协作式取消运行：非终态合法；取消在途 attempt、丢弃待执行 token，run→cancelled。幂等"
        "（已取消/终态时返回快照或按服务端语义处理）。返回最新快照。取消后不能再 pause/resume/steer。",
        {
            "run_id": _P_RUN_ID,
            "reason": {"type": "string", "description": "可选：取消原因（记录到 run.cancel_reason 与事件）。"},
        },
        ["run_id"],
    ),
    _tool(
        "loom_steer_run",
        "【控制/引导】向运行追加开发者引导（guidance），立即落事件并在后续 Agent 上下文中可见；非终态（含 blocked/paused）可用。"
        "interrupt=true 时取消当前在途 agent/tool attempt，并以同一 token + 新引导重新入队（不消耗重试/访问额度）；"
        "若无在途任务则等价于排队。返回最新快照。不会改写历史 claims 的验证状态。",
        {
            "run_id": _P_RUN_ID,
            "message": {"type": "string", "minLength": 1, "description": "给后续 Agent 的引导/纠正/补充要求。"},
            "author": {"type": "string", "default": "developer", "description": "引导作者标识（默认 developer）。"},
            "interrupt": {
                "type": "boolean",
                "default": False,
                "description": "true=中断当前在途步骤并用新引导重跑；false=仅排队给后续上下文。",
            },
        },
        ["run_id", "message"],
    ),
    _tool(
        "loom_retry_run",
        "【控制/恢复】重试被阻塞的 run：仅 blocked 且没有 open human_gate 时合法（human_gate 未决会 409 HUMAN_GATE_OPEN，"
        "请改用 loom_decide_gate）。清除可重试 blocker（node_error/loop_limit_exceeded/budget_exhausted/no_progress/"
        "unhandled_outcome/engine_restart 等）并继续执行。可带 guidance、blocker_id，以及 extend 放宽额度"
        "（steps/visits/agent_calls/tokens/wall_seconds；缺省用服务端默认增量）。返回最新快照，之后可 loom_wait_run。",
        {
            "run_id": _P_RUN_ID,
            "guidance": {"type": "string", "description": "可选：重试前追加的引导。"},
            "blocker_id": {"type": "string", "description": "可选：只处理该 blocker；省略则处理阻塞该 run 的 blocker。"},
            "extend": {
                "type": "object",
                "description": "可选：放宽预算的增量（未给字段按服务端默认增量）。",
                "properties": {
                    "steps": {"type": "integer", "minimum": 0, "description": "max_steps 增量。"},
                    "visits": {"type": "integer", "minimum": 0, "description": "max_visits_per_node 增量。"},
                    "agent_calls": {"type": "integer", "minimum": 0, "description": "max_agent_calls 增量。"},
                    "tokens": {"type": "integer", "minimum": 0, "description": "max_tokens 增量。"},
                    "wall_seconds": {"type": "integer", "minimum": 0, "description": "max_wall_seconds 增量。"},
                },
            },
        },
        ["run_id"],
    ),
    _tool(
        "loom_decide_gate",
        "【控制/人工决定】对 open 的 human_gate blocker 做出决定：decision 必须属于该 gate 的 options 中的 id"
        "（见 snapshot.blockers[].options），comment 作为决策 summary，data 作为人工附加数据（任意 JSON）。"
        "决定后 gate 节点完成并继续执行；重复决策/非法 decision 会报 4xx。返回最新快照。",
        {
            "run_id": _P_RUN_ID,
            "blocker_id": {"type": "string", "minLength": 1, "description": "open 的 human_gate blocker id（形如 blk_...）。"},
            "decision": {"type": "string", "minLength": 1, "description": "决策 id，必须是该 gate 的 options[].id 之一（如 approve/reject）。"},
            "comment": {"type": "string", "description": "可选：人工意见/审批说明（进入后续上下文 summary）。"},
            "data": {"description": "可选：任意 JSON 人工附加数据（对象/数组/标量均可）。"},
        },
        ["run_id", "blocker_id", "decision"],
    ),
    _tool(
        "loom_list_capabilities",
        "【只读】读取共享能力目录：{skills:[...], mcp_servers:[{name,status,tools,...}], tools:[...], errors:[...]}。"
        "用于了解可用的 skills 与 MCP 工具/服务状态（不改变 run；首次访问可能触发 MCP 工具发现）。",
    ),
    _tool(
        "loom_get_artifact",
        "【只读】读取工件元数据与完整正文：{id, kind, title, media_type, sha256, size, content, encoding}。"
        "用于核对证据：claim 的 quote 必须能在 content 中逐字（归一化空白后）匹配；找不到返回 404。",
        {"artifact_id": _P_ARTIFACT_ID},
        ["artifact_id"],
    ),
    _tool(
        "loom_get_run_events",
        "【只读】读取 run 的只增事件日志：{events:[{seq,ts,type,message,payload}], last_seq}。"
        "after_seq 只返回 seq 更大的事件（增量轮询/断线重连），limit 1..5000（默认 500）。"
        "用于追踪执行过程、控制动作与审计；不阻塞。",
        {
            "run_id": _P_RUN_ID,
            "after_seq": _P_AFTER_SEQ,
            "limit": _P_EVENTS_LIMIT,
        },
        ["run_id"],
    ),
]

_TOOL_NAMES = frozenset(t["name"] for t in TOOL_DEFS)


# ---------------------------------------------------------------------------
# 参数校验辅助
# ---------------------------------------------------------------------------


class _ArgError(Exception):
    def __init__(self, message: str, code: str = "INVALID_ARGUMENT", details: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.details = details


def _require_str(args: dict[str, Any], key: str) -> str:
    if key not in args or args.get(key) is None:
        raise _ArgError(f"缺少必填参数 {key}（string）")
    value = args[key]
    if not isinstance(value, str):
        raise _ArgError(f"参数 {key} 必须是字符串，收到 {type(value).__name__}")
    if not value.strip():
        raise _ArgError(f"参数 {key} 不能为空字符串")
    return value


def _opt_str(args: dict[str, Any], key: str, default: str | None = None) -> str | None:
    value = args.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise _ArgError(f"参数 {key} 必须是字符串，收到 {type(value).__name__}")
    return value


def _opt_bool(args: dict[str, Any], key: str, default: bool = False) -> bool:
    value = args.get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise _ArgError(f"参数 {key} 必须是布尔值（true/false），收到 {type(value).__name__}")


def _to_int(value: Any, key: str) -> int:
    if isinstance(value, bool):
        raise _ArgError(f"参数 {key} 必须是整数，收到布尔值")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise _ArgError(f"参数 {key} 必须是整数，收到 {value}")
    if isinstance(value, str):
        try:
            return int(value.strip())
        except (TypeError, ValueError):
            raise _ArgError(f"参数 {key} 必须是整数，收到 {value!r}") from None
    raise _ArgError(f"参数 {key} 必须是整数，收到 {type(value).__name__}")


def _opt_int(
    args: dict[str, Any],
    key: str,
    default: int | None = None,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int | None:
    value = args.get(key)
    if value is None:
        return default
    number = _to_int(value, key)
    if minimum is not None and number < minimum:
        raise _ArgError(f"参数 {key} 不能小于 {minimum}（收到 {number}）")
    if maximum is not None and number > maximum:
        raise _ArgError(f"参数 {key} 不能大于 {maximum}（收到 {number}）")
    return number


def _opt_timeout(args: dict[str, Any], key: str, default: float, maximum: float) -> float:
    value = args.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        if isinstance(value, str):
            try:
                value = float(value.strip())
            except (TypeError, ValueError):
                raise _ArgError(f"参数 {key} 必须是数字（秒），收到 {args.get(key)!r}") from None
        else:
            raise _ArgError(f"参数 {key} 必须是数字（秒），收到 {type(value).__name__}")
    if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
        raise _ArgError(f"参数 {key} 必须是有限数字")
    if value < 0:
        raise _ArgError(f"参数 {key} 不能为负数（收到 {value}）")
    return float(min(value, maximum))


def _opt_obj(args: dict[str, Any], key: str) -> dict[str, Any] | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _ArgError(f"参数 {key} 必须是 JSON 对象，收到 {type(value).__name__}")
    return value


def _spec_from_args(args: dict[str, Any]) -> dict[str, Any]:
    if "spec" not in args or args.get("spec") is None:
        raise _ArgError("缺少必填参数 spec（工作流 DSL 对象）")
    spec = args["spec"]
    if isinstance(spec, str):
        try:
            spec = yaml.safe_load(spec)
        except yaml.YAMLError as exc:
            raise _ArgError(f"spec 作为 YAML 解析失败：{exc}", code="SPEC_INVALID") from None
    if not isinstance(spec, dict):
        raise _ArgError(f"参数 spec 必须是工作流 DSL 对象（或 YAML 字符串），收到 {type(spec).__name__}")
    return spec


def _extend_from_args(args: dict[str, Any]) -> dict[str, int] | None:
    value = args.get("extend")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _ArgError(f"参数 extend 必须是对象，收到 {type(value).__name__}")
    allowed = ("steps", "visits", "agent_calls", "tokens", "wall_seconds")
    out: dict[str, int] = {}
    for key, raw in value.items():
        if key not in allowed:
            raise _ArgError(f"参数 extend 含未知字段 {key!r}（允许：{', '.join(allowed)}）")
        number = _to_int(raw, f"extend.{key}")
        if number < 0:
            raise _ArgError(f"extend.{key} 不能为负数（收到 {number}）")
        out[key] = number
    return out


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------


def _json_default(value: Any) -> Any:
    return str(value)


class LoomMCPServer:
    """无状态 MCP stdio 服务：每个工具调用都转成对控制面的 HTTP 请求。"""

    def __init__(
        self,
        client: LoomClient | None = None,
        *,
        url: str | None = None,
        token: str | None = None,
    ) -> None:
        if client is not None:
            self.client = client
        else:
            resolved_url = url or os.environ.get("AGENTLOOM_URL") or DEFAULT_BASE_URL
            if token is None:
                token = os.environ.get("AGENTLOOM_TOKEN") or None
            self.client = LoomClient(resolved_url, token=token or None, timeout=30)
        self._handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            "loom_list_workflows": self._h_list_workflows,
            "loom_get_workflow": self._h_get_workflow,
            "loom_validate_workflow": self._h_validate_workflow,
            "loom_save_workflow": self._h_save_workflow,
            "loom_start_run": self._h_start_run,
            "loom_list_runs": self._h_list_runs,
            "loom_get_run": self._h_get_run,
            "loom_wait_run": self._h_wait_run,
            "loom_pause_run": self._h_pause_run,
            "loom_resume_run": self._h_resume_run,
            "loom_cancel_run": self._h_cancel_run,
            "loom_steer_run": self._h_steer_run,
            "loom_retry_run": self._h_retry_run,
            "loom_decide_gate": self._h_decide_gate,
            "loom_list_capabilities": self._h_list_capabilities,
            "loom_get_artifact": self._h_get_artifact,
            "loom_get_run_events": self._h_get_run_events,
        }

    # -- 工具定义 -----------------------------------------------------------

    @staticmethod
    def tools() -> list[dict[str, Any]]:
        return copy.deepcopy(TOOL_DEFS)

    # -- 各工具 handler -----------------------------------------------------

    def _h_list_workflows(self, args: dict[str, Any]) -> Any:
        return self.client.list_workflows()

    def _h_get_workflow(self, args: dict[str, Any]) -> Any:
        name = _require_str(args, "name")
        version = _opt_int(args, "version", None, minimum=1)
        return self.client.get_workflow(name, version=version)

    def _h_validate_workflow(self, args: dict[str, Any]) -> Any:
        return self.client.validate_workflow(_spec_from_args(args))

    def _h_save_workflow(self, args: dict[str, Any]) -> Any:
        spec = _spec_from_args(args)
        overwrite = _opt_bool(args, "overwrite", False)
        return self.client.save_workflow(spec, overwrite=overwrite)

    def _h_start_run(self, args: dict[str, Any]) -> Any:
        workflow = _require_str(args, "workflow")
        inputs = _opt_obj(args, "inputs")
        version = _opt_int(args, "version", None, minimum=1)
        metadata = _opt_obj(args, "metadata")
        idempotency_key = _opt_str(args, "idempotency_key")
        return self.client.start_run(
            workflow,
            inputs=inputs,
            version=version,
            metadata=metadata,
            idempotency_key=idempotency_key,
        )

    def _h_list_runs(self, args: dict[str, Any]) -> Any:
        status = _opt_str(args, "status")
        if status is not None and status not in RUN_STATUSES:
            raise _ArgError(f"参数 status 必须是 {list(RUN_STATUSES)} 之一，收到 {status!r}")
        workflow = _opt_str(args, "workflow")
        limit = _opt_int(args, "limit", None, minimum=1, maximum=200)
        offset = _opt_int(args, "offset", None, minimum=0)
        return self.client.list_runs(status=status, workflow=workflow, limit=limit, offset=offset)

    def _h_get_run(self, args: dict[str, Any]) -> Any:
        return self.client.get_run(_require_str(args, "run_id"))

    def _h_wait_run(self, args: dict[str, Any]) -> Any:
        run_id = _require_str(args, "run_id")
        timeout_s = _opt_timeout(args, "timeout_s", DEFAULT_WAIT_TIMEOUT_S, MAX_WAIT_TIMEOUT_S)
        snapshot = self.client.wait_run(run_id, timeout_s=timeout_s, poll_interval=0.25)
        timed_out = False
        if isinstance(snapshot, dict) and "timed_out" in snapshot:
            timed_out = bool(snapshot.get("timed_out"))
            snapshot = {k: v for k, v in snapshot.items() if k != "timed_out"}
        payload: dict[str, Any] = {"snapshot": snapshot}
        if timed_out:
            payload["timed_out"] = True
        return payload

    def _h_pause_run(self, args: dict[str, Any]) -> Any:
        run_id = _require_str(args, "run_id")
        reason = _opt_str(args, "reason")
        return self.client.pause_run(run_id, reason=reason)

    def _h_resume_run(self, args: dict[str, Any]) -> Any:
        run_id = _require_str(args, "run_id")
        guidance = _opt_str(args, "guidance")
        return self.client.resume_run(run_id, guidance=guidance)

    def _h_cancel_run(self, args: dict[str, Any]) -> Any:
        run_id = _require_str(args, "run_id")
        reason = _opt_str(args, "reason")
        return self.client.cancel_run(run_id, reason=reason)

    def _h_steer_run(self, args: dict[str, Any]) -> Any:
        run_id = _require_str(args, "run_id")
        message = _require_str(args, "message")
        author = _opt_str(args, "author", "developer")
        interrupt = _opt_bool(args, "interrupt", False)
        return self.client.steer_run(run_id, message, author=author or "developer", interrupt=interrupt)

    def _h_retry_run(self, args: dict[str, Any]) -> Any:
        run_id = _require_str(args, "run_id")
        guidance = _opt_str(args, "guidance")
        blocker_id = _opt_str(args, "blocker_id")
        extend = _extend_from_args(args)
        return self.client.retry_run(run_id, guidance=guidance, blocker_id=blocker_id, extend=extend)

    def _h_decide_gate(self, args: dict[str, Any]) -> Any:
        run_id = _require_str(args, "run_id")
        blocker_id = _require_str(args, "blocker_id")
        decision = _require_str(args, "decision")
        comment = _opt_str(args, "comment")
        data = args.get("data") if "data" in args else None
        return self.client.decide_gate(
            run_id, blocker_id, decision, comment=comment, data=data
        )

    def _h_list_capabilities(self, args: dict[str, Any]) -> Any:
        return self.client.get_capabilities()

    def _h_get_artifact(self, args: dict[str, Any]) -> Any:
        return self.client.get_artifact(_require_str(args, "artifact_id"))

    def _h_get_run_events(self, args: dict[str, Any]) -> Any:
        run_id = _require_str(args, "run_id")
        after_seq = _opt_int(args, "after_seq", None, minimum=0)
        limit = _opt_int(args, "limit", None, minimum=1, maximum=5000)
        return self.client.get_run_events(run_id, after_seq=after_seq, limit=limit)

    # -- tools/call 包装 ----------------------------------------------------

    @staticmethod
    def _tool_success(payload: Any) -> dict[str, Any]:
        text = json.dumps(payload, ensure_ascii=False, default=_json_default)
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": payload,
            "isError": False,
        }

    @staticmethod
    def _tool_error_from_dict(err: dict[str, Any]) -> dict[str, Any]:
        payload = {"error": err}
        text = json.dumps(payload, ensure_ascii=False, default=_json_default)
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": payload,
            "isError": True,
        }

    def _tool_error(self, code: str, message: str, details: Any = None, **extra: Any) -> dict[str, Any]:
        err: dict[str, Any] = {"code": code, "message": message}
        if details is not None:
            err["details"] = details
        err.update({k: v for k, v in extra.items() if v is not None})
        return self._tool_error_from_dict(err)

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            return self._tool_error("INVALID_ARGUMENT", "tools/call 需要非空字符串参数 name")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return self._tool_error(
                "INVALID_ARGUMENT",
                f"tools/call 的 arguments 必须是 JSON 对象，收到 {type(args).__name__}",
            )
        handler = self._handlers.get(name)
        if handler is None:
            return self._tool_error(
                "UNKNOWN_TOOL",
                f"未知工具：{name}。可用工具：{', '.join(t['name'] for t in TOOL_DEFS)}",
            )
        try:
            payload = handler(args)
            return self._tool_success(payload)
        except _ArgError as exc:
            return self._tool_error(exc.code, exc.message, exc.details)
        except LoomAPIError as exc:
            err: dict[str, Any] = {"code": exc.code, "message": exc.message}
            if exc.details is not None:
                err["details"] = exc.details
            if exc.status is not None:
                err["status"] = exc.status
            if exc.retryable:
                err["retryable"] = True
            return self._tool_error_from_dict(err)
        except Exception as exc:  # noqa: BLE001 - 任何异常都不应打断 stdio 循环
            _log(f"tool {name} 内部错误：{exc.__class__.__name__}: {exc}")
            traceback.print_exc(file=sys.stderr)
            return self._tool_error("INTERNAL_ERROR", f"{exc.__class__.__name__}: {exc}")

    # -- JSON-RPC 分发 ------------------------------------------------------

    @staticmethod
    def _rpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
        err: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": req_id, "error": err}

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": FRAMEWORK_VERSION},
            "instructions": HOST_AGENT_GUIDE,
        }

    def handle_message(self, message: Any) -> dict[str, Any] | None:
        """处理一条 JSON-RPC 消息；通知返回 None，请求返回响应 dict。"""

        if not isinstance(message, dict):
            return self._rpc_error(None, -32600, "Invalid Request: 消息必须是 JSON 对象")
        has_id = "id" in message
        req_id = message.get("id")
        method = message.get("method")
        if not isinstance(method, str) or not method:
            if has_id:
                return self._rpc_error(req_id, -32600, "Invalid Request: 缺少字符串 method")
            return None
        if method.startswith("notifications/"):
            # initialized 及任意通知：无需响应；未知通知也按 JSON-RPC 忽略。
            return None
        if not has_id:
            # 未带 id 的普通调用按通知处理（JSON-RPC 2.0）；MCP 客户端请求都应带 id。
            return None
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return self._rpc_error(req_id, -32602, "Invalid params: params 必须是对象")
        try:
            if method == "initialize":
                result = self._initialize(params)
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.tools()}
            elif method == "tools/call":
                result = self._call_tool(params)
            else:
                return self._rpc_error(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:  # noqa: BLE001
            _log(f"处理 {method} 时内部错误：{exc.__class__.__name__}: {exc}")
            traceback.print_exc(file=sys.stderr)
            return self._rpc_error(req_id, -32603, f"Internal error: {exc.__class__.__name__}: {exc}")
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    # -- stdio 主循环 -------------------------------------------------------

    @staticmethod
    def _write_message(stream: Any, payload: Any) -> None:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=_json_default)
        try:
            stream.write((text + "\n").encode("utf-8"))
        except TypeError:
            stream.write(text + "\n")
        try:
            stream.flush()
        except Exception:
            pass

    def serve(self, stdin: Any = None, stdout: Any = None, stderr: Any = None) -> int:
        """读取 stdin 上的 JSON-RPC 行并写入 stdout，直到 EOF；返回进程退出码。"""

        in_stream = stdin if stdin is not None else getattr(sys.stdin, "buffer", sys.stdin)
        out_stream = stdout if stdout is not None else getattr(sys.stdout, "buffer", sys.stdout)
        while True:
            try:
                raw = in_stream.readline()
            except KeyboardInterrupt:  # pragma: no cover
                break
            except Exception as exc:  # noqa: BLE001
                _log(f"读取 stdin 失败：{exc}")
                break
            if raw is None or raw == b"" or raw == "":
                break  # EOF：宿主关闭了管道
            if isinstance(raw, (bytes, bytearray)):
                line = raw.decode("utf-8", errors="replace")
            else:
                line = str(raw)
            line = line.strip()
            if not line:
                continue
            if os.environ.get("AGENTLOOM_DEBUG"):
                _log(f"<- {line[:500]}")
            try:
                message = json.loads(line)
            except (json.JSONDecodeError, ValueError) as exc:
                self._write_message(
                    out_stream,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                )
                continue

            if isinstance(message, list):
                # JSON-RPC 批量请求：逐个处理，仅返回有 id 的响应（MCP 2024-11-05 常规不用批量）。
                if not message:
                    self._write_message(out_stream, self._rpc_error(None, -32600, "Invalid Request: 空批量"))
                    continue
                responses: list[dict[str, Any]] = []
                for item in message:
                    response = self.handle_message(item)
                    if response is not None:
                        responses.append(response)
                if responses:
                    self._write_message(out_stream, responses)
                continue

            response = self.handle_message(message)
            if response is not None:
                self._write_message(out_stream, response)
                if os.environ.get("AGENTLOOM_DEBUG"):
                    _log(f"-> {json.dumps(response, ensure_ascii=False)[:300]}")
        return 0


def _log(message: str) -> None:
    """日志只写 stderr，绝不污染 stdout 的 JSON-RPC。"""

    try:
        sys.stderr.write(f"[agentloom-mcp] {message}\n")
        sys.stderr.flush()
    except Exception:
        pass


def serve_stdio(client: LoomClient | None = None, *, url: str | None = None, token: str | None = None) -> int:
    """启动 stdio MCP 服务（供 CLI ``mcp`` 子命令调用）。"""

    server = LoomMCPServer(client=client, url=url, token=token)
    if os.environ.get("AGENTLOOM_DEBUG"):
        _log(f"listening on stdio; AGENTLOOM_URL={server.client.api_base}")
    return server.serve()


def main(argv: list[str] | None = None) -> int:
    """独立运行入口：``python -m agentloom.mcp_server [--url URL] [--token TOKEN]``。"""

    import argparse

    parser = argparse.ArgumentParser(prog="python -m agentloom.mcp_server", description="AgentLoom MCP stdio server")
    parser.add_argument("--url", default=None, help="AgentLoom 服务地址（默认取 AGENTLOOM_URL 或 http://127.0.0.1:8765）")
    parser.add_argument("--token", default=None, help="API token（默认取 AGENTLOOM_TOKEN）")
    ns = parser.parse_args(argv)
    return serve_stdio(url=ns.url, token=ns.token)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
