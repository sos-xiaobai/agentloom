"""AgentLoom 工作流 DSL：加载、校验、规范化与图编译。

这个模块是纯函数/纯数据的，不依赖运行时或网络；保存、启动、CLI validate 与
独立测试都使用同一套规则。核心入口：

    validate_workflow(spec) -> {"valid", "errors", "warnings", "normalized"?, "edges"?}
    compile_workflow(spec)  -> CompiledWorkflow（非法时抛 SpecError）
    resolve_inputs(spec, provided) -> 填入默认值并校验后的 inputs（非法时抛 InputError）
    render_template(text, scope) / render_value(value, scope)
    load_workflow_file(path)
"""
from __future__ import annotations

import copy
import datetime as _dt
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .errors import SpecError, ValidationError
from .json_schema import validate_instance, validate_json_schema

SCHEMA_VERSION = 1
NODE_TYPES = ("agent", "tool", "human_gate", "fork", "join", "end")
RESERVED_OUTCOMES = ("default", "error")
DEFAULT_POLICY: dict[str, Any] = {
    "max_steps": 24,
    "max_visits_per_node": 3,
    "max_agent_calls": 16,
    "max_tokens": 200000,
    "max_wall_seconds": 1800,
    "max_parallel": 3,
    "no_progress_limit": 2,
    "context_budget_tokens": 8000,
}
NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")
NODE_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
INPUT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
CAPABILITY_RE = re.compile(r"^mcp:[a-z0-9][a-z0-9_-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
CAPABILITY_PATTERN_RE = re.compile(
    r"^(?:\*|mcp:\*|mcp:[a-z0-9][a-z0-9_-]*/\*|mcp:[a-z0-9][a-z0-9_-]*/[A-Za-z0-9][A-Za-z0-9_.-]*)$"
)
TEMPLATE_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*)\s*\}\}")
FULL_TEMPLATE_RE = re.compile(r"^\s*\{\{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*)\s*\}\}\s*$")

TOP_LEVEL_KEYS = {
    "schema_version", "name", "version", "title", "description", "tags",
    "entry", "inputs", "state", "policy", "nodes",
}
INPUT_KEYS = {"type", "required", "default", "enum", "description"}
INPUT_TYPES = ("string", "integer", "number", "boolean", "object", "array")
POLICY_KEYS = set(DEFAULT_POLICY)
COMMON_NODE_KEYS = {"id", "type", "title", "description"}

NODE_ALLOWED: dict[str, set[str]] = {
    "agent": COMMON_NODE_KEYS | {
        "role", "provider", "instructions", "skills", "capabilities", "output_schema",
        "timeout_s", "max_attempts", "backoff_s", "max_visits", "verify_claims",
        "context_artifact_chars", "next",
    },
    "tool": COMMON_NODE_KEYS | {
        "role", "capability", "arguments", "output_schema", "timeout_s",
        "max_attempts", "backoff_s", "max_visits", "verify_claims", "next",
    },
    "human_gate": COMMON_NODE_KEYS | {"prompt", "decisions", "next"},
    "fork": COMMON_NODE_KEYS | {"branches", "join"},
    "join": COMMON_NODE_KEYS | {"next"},
    "end": COMMON_NODE_KEYS | {"status", "summary"},
}


class InputError(ValidationError):
    """输入参数不符合工作流 inputs 定义（HTTP 422 / INPUT_INVALID）。"""

    code = "INPUT_INVALID"
    http_status = 422

    def __init__(self, message: str, errors: list[dict[str, Any]] | None = None) -> None:
        errs = errors or []
        super().__init__(message, code="INPUT_INVALID", details={"errors": errs}, http_status=422)
        self.errors = errs


@dataclass
class CompiledWorkflow:
    """校验通过后的规范化工作流与编译好的图。"""

    spec: dict[str, Any]
    nodes: dict[str, dict[str, Any]]
    node_list: list[dict[str, Any]]
    edges: list[dict[str, Any]]
    warnings: list[dict[str, Any]] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.spec["name"]

    @property
    def version(self) -> int:
        return self.spec["version"]

    @property
    def entry(self) -> str:
        return self.spec["entry"]

    @property
    def policy(self) -> dict[str, Any]:
        return self.spec["policy"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec": self.spec,
            "nodes": self.nodes,
            "edges": self.edges,
            "warnings": self.warnings,
        }


def _jsonable(value: Any) -> Any:
    """把 YAML 生成的时间等对象转成 JSON 类型；递归拷贝，避免共享可变对象。"""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("不支持 NaN/Infinity")
        return value
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(f"对象键必须是字符串（遇到 {type(k).__name__}）")
            out[k] = _jsonable(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    raise ValueError(f"不支持的 YAML/JSON 值类型：{type(value).__name__}")


def load_workflow_file(path: str | Path) -> Any:
    """加载 YAML/JSON 工作流文件为 JSON 兼容数据；格式错误抛 ``ValueError``。"""
    p = Path(path)
    raw_text = p.read_text(encoding="utf-8")
    try:
        if p.suffix.lower() == ".json":
            data = json.loads(raw_text)
        else:
            data = yaml.safe_load(raw_text)
    except (yaml.YAMLError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法解析工作流文件 {p.name}：{exc}") from exc
    try:
        return _jsonable(data)
    except ValueError as exc:
        raise ValueError(f"工作流文件 {p.name} 含不支持的值：{exc}") from exc


# ---------------------------------------------------------------------------
# template rendering
# ---------------------------------------------------------------------------


def _lookup(scope: Any, dotted: str) -> tuple[bool, Any]:
    cur = scope
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def render_template(text: str, scope: dict[str, Any] | None = None) -> str:
    """渲染 ``{{ dotted.path }}``；缺失替换为空串。不执行任何表达式/代码。"""
    if not isinstance(text, str) or "{{" not in text:
        return text if isinstance(text, str) else _stringify(text)

    def repl(match: re.Match[str]) -> str:
        found, value = _lookup(scope or {}, match.group(1))
        return _stringify(value) if found else ""

    return TEMPLATE_RE.sub(repl, text)


def render_value(value: Any, scope: dict[str, Any] | None = None) -> Any:
    """递归渲染 JSON 值；若整个字符串恰为一个占位符，保留原值类型（便于 tool 参数）。"""
    if isinstance(value, str):
        full = FULL_TEMPLATE_RE.match(value)
        if full:
            found, resolved = _lookup(scope or {}, full.group(1))
            return resolved if found else ""
        return render_template(value, scope)
    if isinstance(value, list):
        return [render_value(v, scope) for v in value]
    if isinstance(value, dict):
        return {k: render_value(v, scope) for k, v in value.items()}
    return value


# ---------------------------------------------------------------------------
# validation helpers
# ---------------------------------------------------------------------------


def _err(path: str, code: str, message: str) -> dict[str, str]:
    return {"path": path, "code": code, "message": message}


def _dedupe_errors(errors: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[tuple[str, str, str]] = set()
    out: list[dict[str, str]] = []
    for e in errors:
        key = (e.get("path", ""), e.get("code", ""), e.get("message", ""))
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def _unknown_keys(obj: dict[str, Any], allowed: set[str], path: str, errors: list[dict[str, str]]) -> None:
    for key in obj:
        if key not in allowed:
            errors.append(
                _err(f"{path}.{key}", "UNKNOWN_FIELD", f"未知字段 {key!r}；允许：{', '.join(sorted(allowed))}")
            )


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _is_pos_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 1


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _validate_output_schema(schema: Any, path: str, errors: list[dict[str, str]]) -> None:
    if not isinstance(schema, dict):
        errors.append(_err(path, "INVALID_OUTPUT_SCHEMA", "output_schema 必须是 JSON Schema 对象"))
        return
    for e in validate_json_schema(schema, path=path):
        errors.append(_err(e["path"], "INVALID_OUTPUT_SCHEMA", e["message"]))


def _validate_common_node_types(
    node: dict[str, Any], path: str, errors: list[dict[str, str]]
) -> None:
    for key in ("title", "description", "role"):
        if key in node and not isinstance(node[key], str):
            errors.append(_err(f"{path}.{key}", "INVALID_FIELD", f"{key} 必须是字符串"))
    for key in ("timeout_s",):
        if key in node and (not _is_number(node[key]) or node[key] <= 0 or node[key] > 86400):
            errors.append(_err(f"{path}.{key}", "INVALID_FIELD", "timeout_s 必须是 (0, 86400] 秒的数字"))
    if "max_attempts" in node and (not _is_int(node["max_attempts"]) or not (1 <= node["max_attempts"] <= 10)):
        errors.append(_err(f"{path}.max_attempts", "INVALID_FIELD", "max_attempts 必须是 1..10 的整数"))
    if "backoff_s" in node and (not _is_number(node["backoff_s"]) or not (0 <= node["backoff_s"] <= 60)):
        errors.append(_err(f"{path}.backoff_s", "INVALID_FIELD", "backoff_s 必须是 0..60 秒的数字"))
    if "max_visits" in node and not _is_pos_int(node["max_visits"]):
        errors.append(_err(f"{path}.max_visits", "INVALID_FIELD", "max_visits 必须是 >=1 的整数"))
    if "verify_claims" in node and not isinstance(node["verify_claims"], bool):
        errors.append(_err(f"{path}.verify_claims", "INVALID_FIELD", "verify_claims 必须是布尔值"))


def _validate_next_raw(node: dict[str, Any], path: str, errors: list[dict[str, str]]) -> dict[str, str] | None:
    """校验 next 的形状与保留 outcome；不检查目标存在性（后续统一检查）。"""
    nxt = node.get("next")
    if not isinstance(nxt, dict) or not nxt:
        errors.append(_err(f"{path}.next", "MISSING_NEXT", "非终结节点必须提供非空 next 映射（outcome -> 目标节点）"))
        return None
    out: dict[str, str] = {}
    for key, target in nxt.items():
        if not isinstance(key, str) or not key.strip() or key != key.strip():
            errors.append(_err(f"{path}.next", "INVALID_NEXT", "next 的 outcome 键必须是非空、无首尾空白的字符串"))
            continue
        if not re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.:-]*$", key):
            errors.append(_err(f"{path}.next.{key}", "INVALID_NEXT", "outcome 键只允许字母、数字、下划线、点、冒号、连字符"))
            continue
        if not isinstance(target, str) or not target:
            errors.append(_err(f"{path}.next.{key}", "INVALID_NEXT", "next 目标必须是节点 ID 字符串"))
            continue
        out[key] = target
    return out


def _validate_capabilities(node: dict[str, Any], path: str, errors: list[dict[str, str]]) -> list[str]:
    caps = node.get("capabilities", [])
    if caps is None:
        caps = []
    if not isinstance(caps, list) or any(not isinstance(c, str) for c in caps):
        errors.append(_err(f"{path}.capabilities", "INVALID_FIELD", "capabilities 必须是字符串数组"))
        return []
    out: list[str] = []
    for i, cap in enumerate(caps):
        if not CAPABILITY_PATTERN_RE.match(cap):
            errors.append(
                _err(
                    f"{path}.capabilities[{i}]",
                    "INVALID_CAPABILITY",
                    f"非法能力模式 {cap!r}；应为 mcp:<server>/<tool>、mcp:<server>/*、mcp:* 或 *",
                )
            )
            continue
        if cap in out:
            errors.append(_err(f"{path}.capabilities[{i}]", "DUPLICATE_CAPABILITY", f"重复的能力 {cap!r}"))
            continue
        out.append(cap)
    return out


def _validate_skills(node: dict[str, Any], path: str, errors: list[dict[str, str]]) -> list[str]:
    skills = node.get("skills", [])
    if skills is None:
        skills = []
    if not isinstance(skills, list) or any(not isinstance(s, str) for s in skills):
        errors.append(_err(f"{path}.skills", "INVALID_FIELD", "skills 必须是字符串数组"))
        return []
    out: list[str] = []
    for i, name in enumerate(skills):
        if name != "*" and not SKILL_NAME_RE.match(name):
            errors.append(_err(f"{path}.skills[{i}]", "INVALID_SKILL", f"非法技能名 {name!r}（应为 kebab-case 或 *）"))
            continue
        if name in out:
            errors.append(_err(f"{path}.skills[{i}]", "DUPLICATE_SKILL", f"重复的技能 {name!r}"))
            continue
        out.append(name)
    return out


def _normalize_decisions(raw: Any, path: str, errors: list[dict[str, str]]) -> list[dict[str, str]]:
    if not isinstance(raw, list) or not raw:
        errors.append(_err(path, "INVALID_DECISIONS", "decisions 必须是非空数组"))
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        p = f"{path}[{i}]"
        if isinstance(item, str):
            item = {"id": item, "label": item}
        if not isinstance(item, dict):
            errors.append(_err(p, "INVALID_DECISIONS", "decision 必须是 {id,label,description?} 或字符串"))
            continue
        _unknown_keys(item, {"id", "label", "description"}, p, errors)
        did = item.get("id")
        if not isinstance(did, str) or not re.match(r"^[a-z][a-z0-9_]*$", did):
            errors.append(_err(f"{p}.id", "INVALID_DECISIONS", "decision id 必须匹配 ^[a-z][a-z0-9_]*$"))
            continue
        if did in RESERVED_OUTCOMES:
            errors.append(_err(f"{p}.id", "INVALID_DECISIONS", f"decision id 不能是保留字 {did!r}"))
            continue
        if did in seen:
            errors.append(_err(f"{p}.id", "INVALID_DECISIONS", f"decision id 重复：{did}"))
            continue
        seen.add(did)
        label = item.get("label", did)
        if not isinstance(label, str) or not label.strip():
            errors.append(_err(f"{p}.label", "INVALID_DECISIONS", "decision label 必须是非空字符串"))
            continue
        desc = item.get("description", "")
        if not isinstance(desc, str):
            errors.append(_err(f"{p}.description", "INVALID_DECISIONS", "decision description 必须是字符串"))
            desc = ""
        out.append({"id": did, "label": label, "description": desc})
    return out


def _node_defaults(node: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    """给已通过字段校验的节点填入默认值（不修改原对象）。"""
    out = dict(node)
    out.setdefault("title", node["id"])
    out.setdefault("description", "")
    out.setdefault("type", "agent")
    ntype = out["type"]
    if ntype in ("agent", "tool"):
        out.setdefault("timeout_s", 120 if ntype == "agent" else 60)
        out.setdefault("max_attempts", 1)
        out.setdefault("backoff_s", 0)
        out.setdefault("max_visits", policy["max_visits_per_node"])
        out.setdefault("verify_claims", False)
        out.setdefault("next", {})
    if ntype == "agent":
        out.setdefault("role", "")
        out.setdefault("provider", None)
        out.setdefault("skills", [])
        out.setdefault("capabilities", [])
        out.setdefault("context_artifact_chars", 500)
    if ntype == "tool":
        out.setdefault("role", "tool")
        out.setdefault("arguments", {})
    if ntype == "human_gate":
        out.setdefault("prompt", "")
    if ntype == "fork":
        pass
    if ntype == "join":
        out.setdefault("next", {})
    if ntype == "end":
        out.setdefault("status", "completed")
        if "summary" not in out:
            out["summary"] = None
    return out


def _resolve_targets(
    nodes_by_id: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
    errors: list[dict[str, str]],
) -> None:
    for node in nodes_by_id.values():
        if node["type"] in ("fork", "end"):
            continue
        next_map = node.get("next") or {}
        for label, target in next_map.items():
            if target not in nodes_by_id:
                errors.append(
                    _err(
                        f"nodes.{node['id']}.next.{label}",
                        "UNKNOWN_TARGET",
                        f"next 目标节点不存在：{target!r}",
                    )
                )


def _compile_edges(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    edges: list[dict[str, Any]] = []
    known: set[str] = set()
    for node in nodes:
        nid = node["id"]
        if node["type"] == "fork":
            for branch in node.get("branches", []):
                eid = f"e_{nid}_fork_{branch}"
                # ``kind`` 区分边类别；``label`` 给 UI 展示。契约 / 运行时约定：fork 边 label="branch"。
                edges.append({"id": eid, "from": nid, "to": branch, "label": "branch", "kind": "fork"})
            continue
        nxt = node.get("next") or {}
        for label, target in nxt.items():
            kind = "error" if label == "error" else ("default" if label == "default" else "outcome")
            eid = f"e_{nid}_{label}_{target}"
            base = eid
            k = 2
            while eid in known:
                eid = f"{base}_{k}"
                k += 1
            known.add(eid)
            edges.append({"id": eid, "from": nid, "to": target, "label": label, "kind": kind})
    return edges


def _fork_join_validation(
    nodes_by_id: dict[str, dict[str, Any]],
    errors: list[dict[str, str]],
    warnings: list[dict[str, str]],
) -> None:
    """v1 平面 fork/join 静态约束。"""
    forks = [n for n in nodes_by_id.values() if n["type"] == "fork"]
    joins = {nid for nid, n in nodes_by_id.items() if n["type"] == "join"}
    join_owner: dict[str, str] = {}
    branch_owner: dict[str, str] = {}
    fork_regions: dict[str, dict[str, set[str]]] = {}

    def add_err(path: str, code: str, message: str) -> None:
        errors.append(_err(path, code, message))

    for f in forks:
        fid = f["id"]
        fp = f"nodes.{fid}"
        branches = f.get("branches", [])
        join = f.get("join")
        if not isinstance(branches, list) or len(branches) == 0:
            add_err(f"{fp}.branches", "BRANCH_COUNT", "fork.branches 必须是非空节点数组")
            continue
        if len(branches) < 2:
            warnings.append(_err(f"{fp}.branches", "SINGLE_BRANCH_FORK", "fork 只有一个分支，可以直接串行执行"))
        if len(set(branches)) != len(branches):
            add_err(f"{fp}.branches", "BRANCH_DUPLICATE", "fork 的分支入口节点不能重复")
        if not isinstance(join, str) or join not in nodes_by_id:
            add_err(f"{fp}.join", "BRANCH_JOIN_MISSING", f"fork.join 指向的节点不存在：{join!r}")
            continue
        if nodes_by_id[join]["type"] != "join":
            add_err(f"{fp}.join", "FORK_JOIN_NOT_JOIN", f"fork.join 必须指向 join 节点，实际 {nodes_by_id[join]['type']}")
            continue
        if join in join_owner:
            add_err(f"{fp}.join", "JOIN_REUSED", f"join 节点 {join!r} 已属于 fork {join_owner[join]!r}，v1 不支持复用")
            continue
        join_owner[join] = fid
        if join in branches:
            add_err(f"{fp}.branches", "BRANCH_IS_JOIN", "fork 的分支入口不能是 join 节点本身")
            continue

        regions: dict[str, set[str]] = {}
        for br in branches:
            bp = f"{fp}.branches.{br}"
            if not isinstance(br, str) or br not in nodes_by_id:
                add_err(bp, "BRANCH_UNKNOWN", f"分支入口节点不存在：{br!r}")
                continue
            if br in branch_owner:
                add_err(bp, "BRANCH_REUSED", f"分支入口 {br!r} 已属于 fork {branch_owner[br]!r}（分支必须互不重叠）")
                continue
            branch_owner[br] = fid
            start = nodes_by_id[br]
            if start["type"] not in ("agent", "tool"):
                add_err(bp, "BRANCH_TYPE", f"分支入口只能是 agent/tool，{br!r} 是 {start['type']}")
                regions[br] = set()
                continue

            region: set[str] = set()
            stack = [br]
            reached_join = False
            while stack:
                cur = stack.pop()
                if cur == join:
                    reached_join = True
                    continue
                if cur in region:
                    continue
                region.add(cur)
                cur_node = nodes_by_id[cur]
                ctype = cur_node["type"]
                if ctype not in ("agent", "tool"):
                    if ctype == "fork":
                        add_err(f"nodes.{cur}", "NESTED_FORK_UNSUPPORTED", f"v1 不支持嵌套 fork（分支内节点 {cur!r}）")
                    elif ctype == "human_gate":
                        add_err(f"nodes.{cur}", "BRANCH_NODE_TYPE", f"v1 不支持在 fork 分支内放 human_gate（{cur!r}）")
                    elif ctype == "end":
                        add_err(f"nodes.{cur}", "BRANCH_NODE_TYPE", f"fork 分支不能以 end 终结（{cur!r}）；必须到达 join")
                    elif ctype == "join":
                        add_err(f"nodes.{cur}", "BRANCH_JOIN_MISMATCH", f"分支内不能经过其他 join（{cur!r}）；当前 fork 的 join 是 {join!r}")
                    else:
                        add_err(f"nodes.{cur}", "BRANCH_NODE_TYPE", f"分支内不支持节点类型 {ctype!r}")
                    continue
                for label, target in (cur_node.get("next") or {}).items():
                    tgt_node = nodes_by_id.get(target)
                    if tgt_node is None:
                        continue  # 目标不存在已单独报错
                    if target == join:
                        reached_join = True
                        continue
                    if tgt_node["type"] == "join":
                        add_err(
                            f"nodes.{cur}.next.{label}",
                            "BRANCH_JOIN_MISMATCH",
                            f"分支只能到达当前 fork 的 join {join!r}，不能指向 {target!r}",
                        )
                        continue
                    if tgt_node["type"] == "fork":
                        stack.append(target)
                        continue
                    if target not in region:
                        stack.append(target)
            if not reached_join:
                add_err(bp, "BRANCH_JOIN_UNREACHABLE", f"从分支入口 {br!r} 出发无法到达 join {join!r}")
            regions[br] = region

        # overlap between branch regions
        branch_list = [b for b in branches if b in regions]
        for i in range(len(branch_list)):
            for j in range(i + 1, len(branch_list)):
                a, b = branch_list[i], branch_list[j]
                overlap = regions.get(a, set()) & regions.get(b, set())
                if overlap:
                    add_err(
                        f"{fp}.branches",
                        "BRANCH_OVERLAP",
                        f"分支 {a!r} 与 {b!r} 的节点集合重叠：{', '.join(sorted(overlap))}",
                    )
        fork_regions[fid] = regions

    # external entries / escapes / join-next constraints, evaluated across all forks
    all_branch_nodes: dict[str, str] = {}
    for fid, regions in fork_regions.items():
        for br, region in regions.items():
            for nid in region:
                all_branch_nodes[nid] = fid

    def succ(node: dict[str, Any]) -> list[tuple[str, str]]:
        if node["type"] == "fork":
            return [("fork", b) for b in node.get("branches", []) if isinstance(b, str)]
        return list((node.get("next") or {}).items())

    for fid, regions in fork_regions.items():
        f = nodes_by_id[fid]
        join = f.get("join")
        fp = f"nodes.{fid}"

        def branch_of(nid: str) -> str | None:
            for br, region in regions.items():
                if nid in region:
                    return br
            return None

        for nid, node in nodes_by_id.items():
            for label, target in succ(node):
                if target == join and nid != join:
                    if nid not in all_branch_nodes:
                        add_err(
                            f"nodes.{nid}.next.{label}",
                            "JOIN_EXTERNAL_ENTRY",
                            f"join {join!r} 只能由 fork {fid!r} 的分支到达；外部节点 {nid!r} 不能直接进入",
                        )
                    elif branch_of(nid) is None:
                        add_err(
                            f"nodes.{nid}.next.{label}",
                            "JOIN_EXTERNAL_ENTRY",
                            f"join {join!r} 只能由自己的分支到达；节点 {nid!r} 属于其他 fork",
                        )
                    continue
                if target in regions.get(branch_of(nid or ""), set()):  # type: ignore[arg-type]
                    continue
                if target in all_branch_nodes:
                    owner_fork = all_branch_nodes[target]
                    owner_branch = branch_of(target)
                    if owner_fork != fid:
                        add_err(
                            f"nodes.{nid}.next.{label}",
                            "BRANCH_EXTERNAL_ENTRY",
                            f"节点 {nid!r} 从 fork {fid!r} 外部进入 fork {owner_fork!r} 的分支节点 {target!r}",
                        )
                    elif node["id"] == fid:
                        # fork -> branch start is the only allowed external edge
                        if label != "fork" or target not in f.get("branches", []):
                            add_err(
                                f"{fp}.branches",
                                "BRANCH_ESCAPE",
                                f"fork 只能指向自己的分支入口；不能指向 {target!r}",
                            )
                    elif branch_of(nid) is None:
                        add_err(
                            f"nodes.{nid}.next.{label}",
                            "BRANCH_EXTERNAL_ENTRY",
                            f"节点 {nid!r} 不在分支内，不能直接进入分支节点 {target!r}（只能通过 fork {owner_fork!r}）",
                        )
                    elif branch_of(nid) != owner_branch:
                        add_err(
                            f"nodes.{nid}.next.{label}",
                            "BRANCH_ESCAPE",
                            f"节点 {nid!r} 跨分支跳转到 {target!r}（分支 {branch_of(nid)!r} -> {owner_branch!r}）",
                        )
                elif target == join:
                    continue
                elif branch_of(nid) is not None:
                    add_err(
                        f"nodes.{nid}.next.{label}",
                        "BRANCH_ESCAPE",
                        f"分支节点 {nid!r} 只能跳到本分支内部或 join {join!r}，不能跳到 {target!r}",
                    )

        # join's outgoing edges must not re-enter branches or itself
        jnode = nodes_by_id.get(join or "")
        if jnode is not None:
            for label, target in (jnode.get("next") or {}).items():
                if target == join or target in all_branch_nodes:
                    add_err(
                        f"nodes.{join}.next.{label}",
                        "JOIN_REENTERS_BRANCH",
                        f"join {join!r} 不能回到自身或自己的分支节点 {target!r}；如需重新取证，请回到 fork 之前的节点",
                    )

    # joins that no fork owns are structurally invalid: a join with no fork can never fire
    for jid in joins:
        if jid not in join_owner:
            add_err(f"nodes.{jid}", "JOIN_WITHOUT_FORK", f"join 节点 {jid!r} 没有被任何 fork 引用")


def _reachability(
    nodes_by_id: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
    entry: str,
    errors: list[dict[str, str]],
    warnings: list[dict[str, str]],
) -> None:
    if entry not in nodes_by_id:
        return
    adjacency: dict[str, list[str]] = {nid: [] for nid in nodes_by_id}
    for e in edges:
        adjacency.setdefault(e["from"], []).append(e["to"])
    seen: set[str] = set()
    stack = [entry]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        for nxt in adjacency.get(cur, []):
            if nxt in nodes_by_id and nxt not in seen:
                stack.append(nxt)
    if not any(nodes_by_id[nid]["type"] == "end" for nid in seen):
        errors.append(_err("entry", "NO_END_REACHABLE", f"从 entry={entry!r} 出发无法到达任何 end 节点"))
    for nid in nodes_by_id:
        if nid not in seen:
            warnings.append(_err(f"nodes.{nid}", "UNREACHABLE_NODE", f"节点 {nid!r} 从 entry 不可达"))


def _validate_and_normalize(spec: Any) -> tuple[dict[str, Any] | None, list[dict[str, str]], list[dict[str, str]], list[dict[str, Any]]]:
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    if not isinstance(spec, dict):
        return None, [_err("$", "INVALID_SPEC", "工作流顶层必须是映射（map）")], [], []

    try:
        spec = _jsonable(spec)
    except ValueError as exc:
        return None, [_err("$", "INVALID_SPEC", f"工作流包含不可序列化的值：{exc}")], [], []

    _unknown_keys(spec, TOP_LEVEL_KEYS, "$", errors)

    sv = spec.get("schema_version", SCHEMA_VERSION)
    if not _is_int(sv) or sv != SCHEMA_VERSION:
        errors.append(_err("schema_version", "UNSUPPORTED_SCHEMA_VERSION", f"仅支持 schema_version={SCHEMA_VERSION}"))

    name = spec.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name) or len(name) > 64:
        errors.append(_err("name", "INVALID_NAME", "name 必须是 kebab-case（^[a-z][a-z0-9-]*$，≤64 字符）"))

    version = spec.get("version", 1)
    if not _is_pos_int(version):
        errors.append(_err("version", "INVALID_FIELD", "version 必须是 >=1 的整数"))
        version = 1

    title = spec.get("title", name if isinstance(name, str) else "")
    if not isinstance(title, str) or not title.strip():
        errors.append(_err("title", "INVALID_FIELD", "title 必须是非空字符串"))
        title = name if isinstance(name, str) else ""

    description = spec.get("description", "")
    if not isinstance(description, str):
        errors.append(_err("description", "INVALID_FIELD", "description 必须是字符串"))
        description = ""

    tags = spec.get("tags", [])
    if not isinstance(tags, list) or any(not isinstance(t, str) for t in tags):
        errors.append(_err("tags", "INVALID_FIELD", "tags 必须是字符串数组"))
        tags = [t for t in tags if isinstance(t, str)] if isinstance(tags, list) else []

    # policy
    raw_policy = spec.get("policy", {})
    if raw_policy is None:
        raw_policy = {}
    if not isinstance(raw_policy, dict):
        errors.append(_err("policy", "INVALID_FIELD", "policy 必须是映射"))
        raw_policy = {}
    _unknown_keys(raw_policy, POLICY_KEYS, "policy", errors)
    policy = copy.deepcopy(DEFAULT_POLICY)
    for key in POLICY_KEYS:
        if key not in raw_policy:
            continue
        val = raw_policy[key]
        if key in ("max_wall_seconds",):
            if not _is_number(val) or val <= 0:
                errors.append(_err(f"policy.{key}", "INVALID_FIELD", f"{key} 必须是正数"))
            else:
                policy[key] = val
        else:
            if not _is_pos_int(val):
                errors.append(_err(f"policy.{key}", "INVALID_FIELD", f"{key} 必须是 >=1 的整数"))
            else:
                policy[key] = val
    # context budget 太小时提醒但不拒绝（仍可裁剪）
    if _is_pos_int(policy.get("context_budget_tokens")) and policy["context_budget_tokens"] < 500:
        warnings.append(_err("policy.context_budget_tokens", "SMALL_CONTEXT_BUDGET", "context_budget_tokens < 500，可能裁掉关键证据"))

    # inputs
    raw_inputs = spec.get("inputs", {})
    if raw_inputs is None:
        raw_inputs = {}
    if not isinstance(raw_inputs, dict):
        errors.append(_err("inputs", "INVALID_FIELD", "inputs 必须是映射"))
        raw_inputs = {}
    inputs: dict[str, dict[str, Any]] = {}
    for iname, ispec in raw_inputs.items():
        ip = f"inputs.{iname}"
        if not isinstance(iname, str) or not INPUT_NAME_RE.match(iname):
            errors.append(_err(ip, "INVALID_INPUT_NAME", "输入名必须匹配 ^[a-z][a-z0-9_]*$"))
        if not isinstance(ispec, dict):
            errors.append(_err(ip, "INVALID_INPUT_DEF", "输入定义必须是映射"))
            continue
        _unknown_keys(ispec, INPUT_KEYS, ip, errors)
        itype = ispec.get("type")
        if itype not in INPUT_TYPES:
            errors.append(_err(f"{ip}.type", "INVALID_INPUT_DEF", f"输入 type 必须属于 {', '.join(INPUT_TYPES)}"))
            continue
        req = ispec.get("required", False)
        if not isinstance(req, bool):
            errors.append(_err(f"{ip}.required", "INVALID_INPUT_DEF", "required 必须是布尔值"))
            req = False
        desc = ispec.get("description", "")
        if not isinstance(desc, str):
            errors.append(_err(f"{ip}.description", "INVALID_INPUT_DEF", "description 必须是字符串"))
            desc = ""
        norm: dict[str, Any] = {"type": itype, "required": req, "description": desc}
        if "enum" in ispec:
            enum = ispec["enum"]
            if not isinstance(enum, list) or not enum:
                errors.append(_err(f"{ip}.enum", "INVALID_INPUT_DEF", "enum 必须是非空数组"))
            else:
                norm["enum"] = copy.deepcopy(enum)
        if "default" in ispec:
            default = copy.deepcopy(ispec["default"])
            norm["default"] = default
            schema = {"type": itype}
            if "enum" in norm:
                schema["enum"] = norm["enum"]
            inst_errors = validate_instance(default, schema, path=f"{ip}.default")
            for e in inst_errors:
                errors.append(_err(e["path"], "INVALID_INPUT_DEFAULT", e["message"]))
        inputs[iname] = norm

    # initial state
    raw_state = spec.get("state", {})
    if raw_state is None:
        raw_state = {}
    if not isinstance(raw_state, dict):
        errors.append(_err("state", "INVALID_FIELD", "state 必须是 JSON 对象"))
        raw_state = {}
    for key in raw_state:
        if isinstance(key, str) and key.startswith("_"):
            errors.append(_err(f"state.{key}", "RESERVED_STATE_KEY", "state 顶层保留键不能以下划线开头"))

    # nodes
    raw_nodes = spec.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        errors.append(_err("nodes", "INVALID_FIELD", "nodes 必须是非空数组"))
        raw_nodes = []

    nodes_by_id: dict[str, dict[str, Any]] = {}
    node_paths: dict[str, str] = {}
    for i, raw_node in enumerate(raw_nodes):
        p = f"nodes[{i}]"
        if not isinstance(raw_node, dict):
            errors.append(_err(p, "INVALID_NODE", "节点必须是映射"))
            continue
        nid = raw_node.get("id")
        if not isinstance(nid, str) or not NODE_ID_RE.match(nid) or len(nid) > 64:
            errors.append(_err(f"{p}.id", "INVALID_NODE_ID", "节点 id 必须匹配 ^[a-z][a-z0-9_]*$（≤64 字符）"))
            continue
        p = f"nodes.{nid}"
        if nid in nodes_by_id:
            errors.append(_err(f"{p}.id", "DUPLICATE_NODE_ID", f"节点 id 重复：{nid!r}"))
            continue
        node_paths[nid] = p
        ntype = raw_node.get("type", "agent")
        if ntype not in NODE_TYPES:
            errors.append(_err(f"{p}.type", "INVALID_NODE_TYPE", f"未知节点类型 {ntype!r}；允许：{', '.join(NODE_TYPES)}"))
            continue
        node = copy.deepcopy(raw_node)
        node["type"] = ntype
        _unknown_keys(node, NODE_ALLOWED[ntype], p, errors)
        _validate_common_node_types(node, p, errors)

        if ntype in ("agent", "tool"):
            if "next" not in node:
                errors.append(_err(f"{p}.next", "MISSING_NEXT", "非终结节点必须提供 next"))
            nxt_norm = _validate_next_raw(node, p, errors)
            node["next"] = nxt_norm if nxt_norm is not None else {}

        if ntype == "agent":
            instr = node.get("instructions")
            if not isinstance(instr, str) or not instr.strip():
                errors.append(_err(f"{p}.instructions", "MISSING_FIELD", "agent 节点必须有非空 instructions"))
            if "provider" in node and node["provider"] is not None:
                if not isinstance(node["provider"], str) or not node["provider"].strip():
                    errors.append(_err(f"{p}.provider", "INVALID_FIELD", "provider 必须是非空字符串或省略"))
            node["skills"] = _validate_skills(node, p, errors)
            node["capabilities"] = _validate_capabilities(node, p, errors)
            if "context_artifact_chars" in node:
                v = node["context_artifact_chars"]
                if not _is_int(v) or not (0 <= v <= 4000):
                    errors.append(_err(f"{p}.context_artifact_chars", "INVALID_FIELD", "context_artifact_chars 必须是 0..4000 的整数"))
            if "output_schema" in node and node["output_schema"] is not None:
                _validate_output_schema(node["output_schema"], f"{p}.output_schema", errors)

        elif ntype == "tool":
            cap = node.get("capability")
            if not isinstance(cap, str) or not CAPABILITY_RE.match(cap):
                errors.append(_err(f"{p}.capability", "INVALID_CAPABILITY", "tool 节点必须提供 capability: mcp:<server>/<tool>"))
            args = node.get("arguments", {})
            if not isinstance(args, dict):
                errors.append(_err(f"{p}.arguments", "INVALID_FIELD", "arguments 必须是 JSON 对象"))
            if "output_schema" in node and node["output_schema"] is not None:
                _validate_output_schema(node["output_schema"], f"{p}.output_schema", errors)

        elif ntype == "human_gate":
            prompt = node.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                errors.append(_err(f"{p}.prompt", "MISSING_FIELD", "human_gate 必须有非空 prompt"))
            decisions = _normalize_decisions(node.get("decisions"), f"{p}.decisions", errors)
            node["decisions"] = decisions
            nxt = _validate_next_raw(node, p, errors)
            node["next"] = nxt if nxt is not None else {}
            if nxt is not None and decisions:
                dids = {d["id"] for d in decisions}
                for key in nxt:
                    if key not in dids and key not in ("error", "default"):
                        errors.append(
                            _err(f"{p}.next.{key}", "GATE_UNKNOWN_TRANSITION", f"next 键 {key!r} 不对应任何 decision")
                        )
                for did in dids:
                    if did not in nxt:
                        errors.append(
                            _err(f"{p}.next", "GATE_DECISION_UNMAPPED", f"decision {did!r} 没有对应的 next 目标")
                        )

        elif ntype == "fork":
            if "next" in node:
                errors.append(_err(f"{p}.next", "UNEXPECTED_NEXT", "fork 节点不能有 next；通过 branches/join 表达并发"))
            branches = node.get("branches")
            if not isinstance(branches, list) or any(not isinstance(b, str) for b in branches):
                errors.append(_err(f"{p}.branches", "INVALID_FIELD", "branches 必须是节点 ID 字符串数组"))
                node["branches"] = []
            join = node.get("join")
            if not isinstance(join, str) or not join:
                errors.append(_err(f"{p}.join", "MISSING_FIELD", "fork 节点必须提供 join 节点 ID"))
            node.setdefault("branches", [])
            node.setdefault("join", None)

        elif ntype == "join":
            if "next" not in node:
                errors.append(_err(f"{p}.next", "MISSING_NEXT", "join 节点必须提供 next"))
            nxt_norm = _validate_next_raw(node, p, errors)
            node["next"] = nxt_norm if nxt_norm is not None else {}

        elif ntype == "end":
            for forbidden in ("next", "instructions"):
                if forbidden in node:
                    errors.append(_err(f"{p}.{forbidden}", "UNEXPECTED_FIELD", f"end 节点不能有 {forbidden}"))
            status = node.get("status", "completed")
            if status not in ("completed", "failed"):
                errors.append(_err(f"{p}.status", "INVALID_FIELD", "end.status 只能是 completed 或 failed"))
            if "summary" in node and node["summary"] is not None and not isinstance(node["summary"], str):
                errors.append(_err(f"{p}.summary", "INVALID_FIELD", "end.summary 必须是字符串"))
            node.setdefault("status", "completed")

        if node.get("type") in ("fork", "end"):
            node.pop("next", None)
        nodes_by_id[nid] = node

    # entry
    entry = spec.get("entry")
    if not isinstance(entry, str) or not entry:
        errors.append(_err("entry", "MISSING_FIELD", "必须提供 entry 节点 ID"))
        entry = ""
    elif entry not in nodes_by_id:
        errors.append(_err("entry", "UNKNOWN_ENTRY", f"entry 指向不存在的节点：{entry!r}"))
    elif nodes_by_id[entry]["type"] == "join":
        errors.append(_err("entry", "INVALID_ENTRY", "entry 不能是 join 节点（join 只能等待 fork 分支到达）"))

    normalized_nodes = [
        _node_defaults(node, policy) for node in nodes_by_id.values()
    ]
    # keep original list order
    order = [raw.get("id") for raw in raw_nodes if isinstance(raw, dict) and isinstance(raw.get("id"), str)]
    order = [nid for nid in order if nid in nodes_by_id]
    normalized_by_id = {n["id"]: n for n in normalized_nodes}
    normalized_nodes = [normalized_by_id[nid] for nid in order]
    edges = _compile_edges(normalized_nodes)

    _resolve_targets(normalized_by_id, edges, errors)
    fork_nodes_present = any(n["type"] == "fork" for n in normalized_nodes)
    join_nodes_present = any(n["type"] == "join" for n in normalized_nodes)
    if fork_nodes_present or join_nodes_present:
        _fork_join_validation(normalized_by_id, errors, warnings)

    if entry in nodes_by_id:
        # entry inside a fork branch is never dispatchable through a fork token
        reachable_seed: set[str] = set()
        # recompute branch regions by simple reachability from fork branches is expensive;
        # the fork validation already reported branch escapes; entry-inside-branch check:
        for f in normalized_nodes:
            if f["type"] != "fork":
                continue
            # a branch starts at each branch; any path inside branch region that includes entry
            # is detectable by checking whether some branch start can reach entry without hitting join.
            for br in f.get("branches", []):
                if not isinstance(br, str) or br not in normalized_by_id:
                    continue
                stack = [br]
                seen: set[str] = set()
                while stack:
                    cur = stack.pop()
                    if cur == f.get("join") or cur in seen:
                        continue
                    seen.add(cur)
                    if cur == entry:
                        errors.append(
                            _err("entry", "ENTRY_INSIDE_BRANCH", f"entry {entry!r} 位于 fork {f['id']!r} 的分支内，无法作为根入口")
                        )
                        stack = []
                        break
                    node = normalized_by_id.get(cur)
                    if node and node["type"] in ("agent", "tool"):
                        for _, target in (node.get("next") or {}).items():
                            if isinstance(target, str) and target in normalized_by_id:
                                stack.append(target)

        _reachability(normalized_by_id, edges, entry, errors, warnings)

    errors = _dedupe_errors(errors)
    warnings = _dedupe_errors(warnings)
    if errors:
        return None, sorted(errors, key=lambda e: (e["path"], e["code"], e["message"])), sorted(warnings, key=lambda e: (e["path"], e["code"])), edges

    normalized: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "version": version,
        "title": title,
        "description": description,
        "tags": tags,
        "entry": entry,
        "inputs": inputs,
        "state": raw_state,
        "policy": policy,
        "nodes": normalized_nodes,
    }
    return normalized, [], sorted(warnings, key=lambda e: (e["path"], e["code"])), edges


def validate_workflow(spec: Any) -> dict[str, Any]:
    """校验并规范化工作流；永远不因坏 spec 抛异常（供 validate API/CLI）。"""
    try:
        normalized, errors, warnings, edges = _validate_and_normalize(spec)
    except Exception as exc:  # 防御性：校验器自身 bug 也不能 500 成谜
        return {
            "valid": False,
            "errors": [_err("$", "INTERNAL_VALIDATION_ERROR", f"校验过程内部错误：{type(exc).__name__}: {exc}")],
            "warnings": [],
        }
    result: dict[str, Any] = {"valid": not errors, "errors": errors, "warnings": warnings}
    if normalized is not None:
        result["normalized"] = normalized
        # 兼容运行时与外部调用方的命名：normalized 与 spec 指向同一份规范化内容。
        result["spec"] = normalized
        result["edges"] = edges
    return result


def validate_spec(spec: Any) -> dict[str, Any]:
    """兼容入口：接受 dict 或 YAML/JSON 文本，返回 ``{valid,errors,warnings,normalized?,spec?,edges?}``。

    永远不因坏输入抛异常。文本解析失败也会返回 ``valid: false`` 与 errors。
    """
    if isinstance(spec, (bytes, bytearray)):
        try:
            spec = spec.decode("utf-8")
        except UnicodeDecodeError as exc:
            return {
                "valid": False,
                "errors": [_err("$", "INVALID_YAML", f"工作流文本不是合法 UTF-8：{exc}")],
                "warnings": [],
            }
    if isinstance(spec, str):
        try:
            parsed = yaml.safe_load(spec)
        except yaml.YAMLError as exc:
            return {
                "valid": False,
                "errors": [_err("$", "INVALID_YAML", f"工作流文本不是合法 YAML/JSON：{exc}")],
                "warnings": [],
            }
        return validate_workflow(parsed)
    return validate_workflow(spec)


def normalize_spec(spec: Any) -> dict[str, Any]:
    """返回规范化后的 spec；非法时抛 :class:`SpecError`。"""
    return compile_workflow(spec).spec


def compile_edges(normalized: dict[str, Any] | list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从规范化 spec（或其 nodes 列表）编译边；供运行时重编/测试使用。"""
    if isinstance(normalized, dict):
        nodes = normalized.get("nodes", [])
    else:
        nodes = normalized
    if not isinstance(nodes, list):
        raise SpecError("compile_edges 需要规范化后的 nodes 列表", [])
    return _compile_edges(nodes)


def compile_workflow(spec: Any) -> CompiledWorkflow:
    """校验失败时抛 :class:`SpecError`；成功返回规范化 spec、节点表与边。"""
    normalized, errors, warnings, edges = _validate_and_normalize(spec)
    if normalized is None:
        first = errors[0]["message"] if errors else "未知校验错误"
        raise SpecError(f"工作流校验失败（{len(errors)} 项）：{first}", errors)
    nodes = {n["id"]: n for n in normalized["nodes"]}
    return CompiledWorkflow(
        spec=normalized,
        nodes=nodes,
        node_list=normalized["nodes"],
        edges=edges,
        warnings=warnings,
    )


def resolve_inputs(spec: dict[str, Any] | CompiledWorkflow, provided: dict[str, Any] | None = None) -> dict[str, Any]:
    """按规范化 spec 的 inputs 定义校验并填充默认值；返回新 dict。

    非法时抛 :class:`InputError`（code=INPUT_INVALID，details.errors 列表）。
    """
    if isinstance(spec, CompiledWorkflow):
        spec = spec.spec
    if not isinstance(spec, dict):
        raise InputError("工作流定义无效，无法校验输入")
    raw_spec = spec.get("inputs") if isinstance(spec.get("inputs"), dict) else {}
    if provided is None:
        provided = {}
    if not isinstance(provided, dict):
        raise InputError("inputs 必须是 JSON 对象", [_err("inputs", "INVALID_INPUT", "inputs 必须是 JSON 对象")])

    errors: list[dict[str, str]] = []
    resolved: dict[str, Any] = {}
    for key in provided:
        if key not in raw_spec:
            errors.append(_err(f"inputs.{key}", "UNKNOWN_INPUT", f"工作流未声明输入 {key!r}"))

    for name, definition in raw_spec.items():
        if not isinstance(definition, dict):
            continue
        if name in provided:
            value = provided[name]
        elif "default" in definition:
            value = copy.deepcopy(definition["default"])
        elif definition.get("required"):
            errors.append(_err(f"inputs.{name}", "REQUIRED_INPUT_MISSING", f"缺少必填输入 {name!r}"))
            continue
        else:
            continue
        schema: dict[str, Any] = {"type": definition.get("type", "string")}
        if "enum" in definition:
            schema["enum"] = definition["enum"]
        inst = validate_instance(value, schema, path=f"inputs.{name}")
        if inst:
            for e in inst:
                code = "INPUT_ENUM_MISMATCH" if "enum" in definition and "enum" in e["message"] else "INPUT_TYPE_MISMATCH"
                errors.append(_err(e["path"], code, e["message"]))
            continue
        resolved[name] = value

    if errors:
        first = errors[0]["message"]
        raise InputError(f"输入校验失败（{len(errors)} 项）：{first}", errors)
    return resolved


__all__ = [
    "SCHEMA_VERSION",
    "DEFAULT_POLICY",
    "CompiledWorkflow",
    "InputError",
    "validate_spec",
    "validate_workflow",
    "normalize_spec",
    "compile_edges",
    "compile_workflow",
    "resolve_inputs",
    "render_template",
    "render_value",
    "load_workflow_file",
]
