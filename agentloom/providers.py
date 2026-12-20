"""Provider 适配层。

* ``type: module``：按配置加载本项目的 ``AgentProvider``（模块名或 ``.py`` 文件，
  相对 ``config.base_dir``；类无参构造；校验 ``name`` 与 ``complete``）；
* ``type: openai_compatible``：标准库 ``urllib`` 实现的 OpenAI Chat Completions
  适配器，支持 function/tool calling 往返（最多 8 轮）、JSON 信封解析、usage
  映射、超时/取消/截止时间、API key 脱敏；
* ``type: echo``：内置确定性 Provider，便于零配置联调/测试。

只依赖标准库 + contracts/errors/config 的冻结接口，不导入运行时核心。
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import os
import queue
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .contracts import (
    ENVELOPE_FIELDS,
    FRAMEWORK_NAME,
    FRAMEWORK_VERSION,
    AgentRequest,
    AgentResult,
)
from .errors import ConfigError, ProviderError

__all__ = [
    "EchoProvider",
    "OpenAICompatibleProvider",
    "clean_tool_name",
    "load_provider_registry",
    "load_provider",
    "parse_envelope_content",
]

#: OpenAI-compatible 工具调用循环最多允许的 chat 轮次（契约 §8）。
MAX_TOOL_ROUNDS = 8
#: 回填给模型的单个工具结果 JSON 上限（超出则压缩/截断，避免撑爆上下文）。
MAX_TOOL_RESULT_CHARS = 40000

_FENCE_BLOCK_RE = re.compile(r"```[A-Za-z0-9_+-]*[ \t]*\r?\n(.*?)```", re.DOTALL)
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=\-]+")
_KV_SECRET_RE = re.compile(
    r"""(?ix)("?(?:api[_-]?key|authorization|x-api-key|token|secret)"?\s*[:=]\s*"?)([^"\s,}]+)"""
)


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _now() -> float:
    return time.monotonic()


def _abort_reason(request: Any) -> str | None:
    cancel_event = getattr(request, "cancel_event", None)
    if cancel_event is not None and cancel_event.is_set():
        return "cancelled"
    deadline = getattr(request, "deadline_monotonic", None)
    if deadline is not None and _now() >= deadline:
        return "deadline"
    return None


def _raise_if_aborted(request: Any, provider_name: str) -> None:
    reason = _abort_reason(request)
    if reason == "cancelled":
        raise ProviderError(
            f"Provider '{provider_name}' 调用已取消（cancel_event 已置位）",
            details={"provider": provider_name, "reason": "cancelled"},
         retryable=False)
    if reason == "deadline":
        raise ProviderError(
            f"Provider '{provider_name}' 调用超时（已超过 deadline_monotonic）",
            details={"provider": provider_name, "reason": "deadline"},
         retryable=True)


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _stringify_tool_arguments(raw: Any) -> str:
    if isinstance(raw, str):
        return raw
    if raw is None:
        return "{}"
    try:
        return json.dumps(raw, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return "{}"


# ---------------------------------------------------------------------------
# EchoProvider（联调/测试用）
# ---------------------------------------------------------------------------


class EchoProvider:
    """确定性“回声”Provider：不联网、不调用工具，返回一个合法信封。

    便于验证 server → engine → provider → result 的完整链路，也可用
    ``providers.<name>.type: echo`` 零配置启动。
    """

    def __init__(self, name: str = "echo") -> None:
        self.name = name

    def complete(self, request: AgentRequest) -> AgentResult:
        _raise_if_aborted(request, self.name)
        node = request.node if isinstance(request.node, dict) else {}
        node_id = node.get("id") or "node"
        title = node.get("title") or ""
        instructions = node.get("instructions") or ""
        guidance = list(getattr(request, "guidance", None) or [])
        last_error = getattr(request, "last_error", None)
        data: dict[str, Any] = {
            "echo": {
                "node_id": node_id,
                "workflow": getattr(request, "workflow", ""),
                "run_id": getattr(request, "run_id", ""),
                "attempt": getattr(request, "attempt", 1),
                "visit": getattr(request, "visit", 1),
                "inputs": getattr(request, "inputs", {}),
                "has_guidance": bool(guidance),
                "last_error": last_error,
            }
        }
        summary = f"[echo] 节点 {node_id} 已受理" + (f"（{title}）" if title else "")
        if guidance:
            summary += f"，并收到 {len(guidance)} 条引导"
        prompt_text = f"{getattr(request, 'system_prompt', '')}\n{getattr(request, 'user_prompt', '')}"
        out_text = json.dumps(data, ensure_ascii=False)
        usage = {
            "input_tokens": _estimate_tokens(prompt_text),
            "output_tokens": _estimate_tokens(out_text),
        }
        _raise_if_aborted(request, self.name)
        return AgentResult(
            outcome="done",
            summary=summary,
            data=data,
            claims=[],
            claim_verdicts=[],
            artifacts=[],
            open_questions=[],
            state_patch={},
            usage=usage,
        )


# ---------------------------------------------------------------------------
# OpenAI-compatible
# ---------------------------------------------------------------------------


def clean_tool_name(capability_id: str, used: set[str] | None = None) -> str:
    """把 ``mcp:firmware/repo.read`` 清洗成 OpenAI 允许的 function 名。

    规则：非 ``[A-Za-z0-9_-]`` 字符 -> ``_``；首字符不是字母/下划线则加
    ``fn_`` 前缀；超过 64 字符截为 55 + ``_`` + sha1 前 8 位；同批次重名追加
    ``_2``/``_3``。结果在单次请求内稳定可由 ``clean_tool_name`` 复算。
    """

    raw = re.sub(r"[^A-Za-z0-9_-]", "_", str(capability_id))
    if not raw or not (raw[0].isalpha() or raw[0] == "_"):
        raw = "fn_" + raw
    if len(raw) > 64:
        digest = hashlib.sha1(str(capability_id).encode("utf-8")).hexdigest()[:8]
        raw = raw[:55] + "_" + digest
    base = raw
    taken = used if used is not None else set()
    if raw in taken:
        index = 2
        while True:
            suffix = f"_{index}"
            candidate = base[: 64 - len(suffix)] + suffix
            if candidate not in taken:
                raw = candidate
                break
            index += 1
    taken.add(raw)
    return raw


def _map_usage(usage: Any) -> dict[str, int]:
    """把 OpenAI usage 映射为 ``{input_tokens, output_tokens}``（也接受同名键）。"""

    if not isinstance(usage, dict):
        return {}
    mapped: dict[str, int] = {}
    inp = usage.get("prompt_tokens", usage.get("input_tokens"))
    out = usage.get("completion_tokens", usage.get("output_tokens"))
    if isinstance(inp, (int, float)) and not isinstance(inp, bool):
        mapped["input_tokens"] = int(inp)
    if isinstance(out, (int, float)) and not isinstance(out, bool):
        mapped["output_tokens"] = int(out)
    return mapped


def _content_to_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                if isinstance(part.get("text"), str):
                    parts.append(part["text"])
                elif isinstance(part.get("content"), str):
                    parts.append(part["content"])
        return "\n".join(parts)
    if isinstance(content, dict) and isinstance(content.get("text"), str):
        return content["text"]
    return str(content)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """从模型输出中抽取 JSON object：整体 → ``` 围栏 → raw_decode 扫描。"""

    raw = text.strip().lstrip("\ufeff")
    if not raw:
        return None

    def _loads(candidate: str) -> Any | None:
        try:
            return json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            return None

    parsed = _loads(raw)
    if isinstance(parsed, dict):
        return parsed
    for match in _FENCE_BLOCK_RE.finditer(raw):
        parsed = _loads(match.group(1).strip())
        if isinstance(parsed, dict):
            return parsed
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(raw):
        if ch != "{":
            continue
        try:
            value, _end = decoder.raw_decode(raw[idx:])
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(value, dict):
            return value
    return None


def _envelope_repair_hint() -> str:
    return (
        "修复提示：只输出一个 JSON 对象（可以放在 ```json 围栏中，不要额外解释文字），"
        "必须包含输出信封字段，例如 "
        '{"outcome":"done","summary":"一句话结论","data":{...},"claims":[...],"artifacts":[...],"open_questions":[],"state_patch":{},"usage":{...}}。'
        "finding 类 claim 必须附真实 artifact_id + quote；不确定的内容写 hypothesis/assumption。"
    )


def _validate_envelope_shape(envelope: dict[str, Any]) -> None:
    """Provider 侧的基础信封形状检查（更细的校验由引擎完成）。

    失败抛 ProviderError（可重试），消息带修复提示与问题字段。
    """

    problems: list[str] = []

    def _is_str(v: Any) -> bool:
        return isinstance(v, str)

    if "outcome" in envelope:
        outcome = envelope.get("outcome")
        if not _is_str(outcome) or not outcome.strip():
            problems.append("outcome 必须是非空字符串")
    if "summary" in envelope and envelope.get("summary") is not None and not _is_str(envelope.get("summary")):
        problems.append("summary 必须是字符串")
    for key in ("claims", "claim_verdicts", "artifacts", "open_questions"):
        if key in envelope and envelope.get(key) is not None and not isinstance(envelope.get(key), list):
            problems.append(f"{key} 必须是数组（list）")
    for key in ("state_patch", "usage"):
        if key in envelope and envelope.get(key) is not None and not isinstance(envelope.get(key), dict):
            problems.append(f"{key} 必须是对象（dict）")
    if "claims" in envelope and isinstance(envelope.get("claims"), list):
        for i, claim in enumerate(envelope["claims"]):
            if not isinstance(claim, dict):
                problems.append(f"claims[{i}] 必须是对象")
                continue
            if "evidence" in claim and claim.get("evidence") is not None and not isinstance(claim.get("evidence"), list):
                problems.append(f"claims[{i}].evidence 必须是数组")
    if problems:
        raise ProviderError(
            "模型输出信封字段不合法：" + "；".join(problems) + "。" + _envelope_repair_hint(),
            details={"problems": problems},
         retryable=True)


def parse_envelope_content(content: Any) -> dict[str, Any]:
    """把模型最终 content 解析为输出信封 dict；失败抛可重试 ProviderError。"""

    text = _content_to_text(content)
    if not text.strip():
        raise ProviderError("模型最终 content 为空，未返回 JSON 信封。" + _envelope_repair_hint(), retryable=True)
    envelope = _extract_json_object(text)
    if envelope is None:
        preview = text.strip()[:400]
        raise ProviderError(
            "模型最终 content 不是合法 JSON 对象，无法解析为输出信封。"
            + _envelope_repair_hint()
            + f" 实际输出预览：{preview!r}",
            details={"preview": preview},
         retryable=True)
    if not any(key in envelope for key in ENVELOPE_FIELDS):
        present = sorted(str(k) for k in envelope.keys())[:20]
        raise ProviderError(
            "模型输出 JSON 缺少输出信封字段（outcome/summary/data/claims/claim_verdicts/"
            "artifacts/open_questions/state_patch/usage 至少其一）。"
            + _envelope_repair_hint()
            + f" 实际顶层键：{present}",
            details={"keys": present},
         retryable=True)
    _validate_envelope_shape(envelope)
    return envelope


def _shrink_tool_payload(value: Any, *, max_str: int = 4000, depth: int = 0) -> Any:
    """递归截断过长字符串，保证回填给模型的工具结果可控。"""

    if depth > 8:
        return "[truncated]"
    if isinstance(value, str):
        if len(value) > max_str:
            return value[:max_str] + "…[truncated]"
        return value
    if isinstance(value, list):
        return [_shrink_tool_payload(v, max_str=max_str, depth=depth + 1) for v in value[:200]]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in list(value.items())[:100]:
            out[str(k)] = _shrink_tool_payload(v, max_str=max_str, depth=depth + 1)
        return out
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:max_str]


def _tool_result_to_json(payload: dict[str, Any], limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    try:
        text = json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = json.dumps({"result": str(payload)}, ensure_ascii=False)
    if len(text) <= limit:
        return text
    shrunk = _shrink_tool_payload(payload, max_str=4000)
    try:
        text2 = json.dumps(shrunk, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text2 = ""
    if text2 and len(text2) <= limit:
        return text2
    fallback: dict[str, Any] = {
        "is_error": bool(payload.get("is_error")),
        "truncated": True,
        "summary": payload.get("summary"),
        "capability": payload.get("capability"),
        "artifacts": payload.get("artifacts"),
        "preview": text[: max(0, limit - 1200)],
    }
    return json.dumps(fallback, ensure_ascii=False, default=str)


class OpenAICompatibleProvider:
    """OpenAI Chat Completions 兼容的 AgentProvider。

    配置字段（``providers.<name>``）：
      ``type: openai_compatible``；``base_url`` 或显式 ``url``；``model``；
      ``api_key_env``（或字面量 ``api_key``，不推荐）；``timeout_s``（默认 120）；
      可选 ``response_format``、``temperature``、``max_tokens``、``extra_body``、
      ``headers``。
    """

    name: str

    def __init__(self, name: str, spec: dict[str, Any], base_dir: str | Path | None = None) -> None:
        self.name = name
        self.spec = dict(spec or {})
        self.base_dir = Path(base_dir).resolve() if base_dir is not None else Path.cwd()

        model = self.spec.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ConfigError(f"providers.{name}.model 必填（OpenAI-compatible 需要模型名）")
        self.model = model.strip()

        self.url = self._resolve_url(name, self.spec)

        api_key_env = self.spec.get("api_key_env")
        self.api_key_env: str | None = None
        if api_key_env is not None:
            if not isinstance(api_key_env, str) or not api_key_env.strip():
                raise ConfigError(f"providers.{name}.api_key_env 必须是非空字符串（环境变量名）")
            self.api_key_env = api_key_env.strip()
        literal_key = self.spec.get("api_key")
        self._literal_api_key: str | None = literal_key.strip() if isinstance(literal_key, str) and literal_key.strip() else None

        timeout_raw = self.spec.get("timeout_s", 120)
        try:
            timeout_s = float(timeout_raw)
        except (TypeError, ValueError):
            raise ConfigError(f"providers.{name}.timeout_s 必须是正数") from None
        if not (timeout_s > 0):
            raise ConfigError(f"providers.{name}.timeout_s 必须大于 0")
        self.timeout_s = timeout_s

        self.temperature = self.spec.get("temperature")
        self.max_tokens = self.spec.get("max_tokens")
        self.response_format = self.spec.get("response_format")
        extra = self.spec.get("extra_body")
        self.extra_body: dict[str, Any] = dict(extra) if isinstance(extra, dict) else {}
        headers = self.spec.get("headers")
        self.extra_headers: dict[str, str] = (
            {str(k): str(v) for k, v in headers.items()} if isinstance(headers, dict) else {}
        )

    # -- 配置解析 -----------------------------------------------------------

    @staticmethod
    def _resolve_url(name: str, spec: dict[str, Any]) -> str:
        url = spec.get("url")
        if isinstance(url, str) and url.strip():
            return url.strip()
        base_url = spec.get("base_url")
        if not isinstance(base_url, str) or not base_url.strip():
            raise ConfigError(
                f"providers.{name}: openai_compatible 需要 base_url（如 https://host/v1）或显式 url"
            )
        base = base_url.strip().rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"

    def _get_api_key(self) -> str:
        if self._literal_api_key:
            return self._literal_api_key
        if self.api_key_env:
            value = os.environ.get(self.api_key_env, "")
            if not value.strip():
                raise ProviderError(
                    f"Provider '{self.name}' 未配置 API key：环境变量 {self.api_key_env} 未设置或为空"
                    f"（providers.{self.name}.api_key_env）。请设置后重试。",
                    details={"provider": self.name, "api_key_env": self.api_key_env},
                 retryable=True)
            return value.strip()
        return ""

    @staticmethod
    def _redact(text: str, *secrets: str) -> str:
        out = str(text)
        for secret in secrets:
            if secret and len(secret) >= 3:
                out = out.replace(secret, "***")
        out = _BEARER_RE.sub(r"\1***", out)
        out = _KV_SECRET_RE.sub(r"\1***", out)
        return out

    def _redact_many(self, text: str, api_key: str) -> str:
        extra: list[str] = []
        if self._literal_api_key:
            extra.append(self._literal_api_key)
        for env_name in (self.api_key_env,):
            if env_name:
                val = os.environ.get(env_name)
                if val:
                    extra.append(val)
        return self._redact(text, api_key, *extra)

    # -- 工具转换 -----------------------------------------------------------

    @staticmethod
    def _convert_tools(tools: Any) -> tuple[list[dict[str, Any]], dict[str, str]]:
        functions: list[dict[str, Any]] = []
        name_to_cap: dict[str, str] = {}
        used: set[str] = set()
        if not isinstance(tools, list):
            return functions, name_to_cap
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            cap_id = tool.get("id") or tool.get("capability_id") or tool.get("capability")
            if not isinstance(cap_id, str) or not cap_id.strip():
                continue
            cap_id = cap_id.strip()
            schema = tool.get("input_schema") or tool.get("inputSchema") or tool.get("parameters")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            else:
                schema = dict(schema)
                if "type" not in schema:
                    schema["type"] = "object"
            fname = clean_tool_name(cap_id, used)
            name_to_cap[fname] = cap_id
            description = str(tool.get("description") or "").strip()
            suffix = f"[capability: {cap_id}]"
            if cap_id not in description:
                description = f"{description} {suffix}".strip() if description else suffix
            functions.append(
                {
                    "type": "function",
                    "function": {
                        "name": fname,
                        "description": description[:1024],
                        "parameters": schema,
                    },
                }
            )
        return functions, name_to_cap

    def _build_payload(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        payload: dict[str, Any] = {"model": self.model, "messages": messages}
        if tools:
            payload["tools"] = tools
        if self.response_format is not None:
            rf = self.response_format
            if isinstance(rf, str):
                payload["response_format"] = {"type": rf}
            elif isinstance(rf, dict):
                payload["response_format"] = rf
        if isinstance(self.temperature, (int, float)) and not isinstance(self.temperature, bool):
            payload["temperature"] = self.temperature
        if isinstance(self.max_tokens, int) and not isinstance(self.max_tokens, bool) and self.max_tokens > 0:
            payload["max_tokens"] = self.max_tokens
        for key, value in self.extra_body.items():
            payload.setdefault(key, value)
        return payload

    # -- HTTP ---------------------------------------------------------------

    def _post_json(self, payload: dict[str, Any], api_key: str, request: AgentRequest) -> dict[str, Any]:
        _raise_if_aborted(request, self.name)
        deadline = getattr(request, "deadline_monotonic", None)
        cancel_event = getattr(request, "cancel_event", None)
        timeout = self.timeout_s
        if deadline is not None:
            remaining = deadline - _now()
            if remaining <= 0:
                raise ProviderError(
                    f"Provider '{self.name}' 调用超时（已超过 deadline_monotonic）",
                    details={"provider": self.name, "reason": "deadline"},
                 retryable=True)
            timeout = max(0.05, min(timeout, remaining))

        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "User-Agent": f"{FRAMEWORK_NAME}/{FRAMEWORK_VERSION}",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        headers.update(self.extra_headers)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")

        box: dict[str, Any] = {}

        def _worker() -> None:
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    box["status"] = getattr(resp, "status", 200)
                    box["raw"] = resp.read()
            except urllib.error.HTTPError as exc:
                try:
                    raw = exc.read()
                except Exception:
                    raw = b""
                box["http_error"] = exc
                box["status"] = exc.code
                box["raw"] = raw
            except BaseException as exc:  # noqa: BLE001 - 传回主线程统一转换
                box["error"] = exc

        worker = threading.Thread(target=_worker, name=f"llm-http-{self.name}", daemon=True)
        worker.start()
        while worker.is_alive():
            worker.join(timeout=0.05)
            if cancel_event is not None and cancel_event.is_set():
                raise ProviderError(
                    f"Provider '{self.name}' 调用已取消（等待 LLM 响应期间 cancel_event 置位）",
                    details={"provider": self.name, "reason": "cancelled"},
                 retryable=False)
            if deadline is not None and _now() >= deadline:
                raise ProviderError(
                    f"Provider '{self.name}' 调用超时（等待 LLM 响应期间超过 deadline_monotonic）",
                    details={"provider": self.name, "reason": "deadline"},
                 retryable=True)
        # 线程已结束：读取结果（GIL 保证可见性）
        worker.join()
        safe_url = self._redact_many(self.url, api_key)

        if "http_error" in box:
            status = box.get("status")
            raw = box.get("raw") or b""
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            detail = self._extract_error_message(text)
            detail = self._redact_many(detail or text[:300], api_key)
            raise ProviderError(
                f"LLM 接口返回 HTTP {status}：{detail or '(空响应)'}（{safe_url}）",
                details={
                    "provider": self.name,
                    "status": status,
                    "url": safe_url,
                    "body_preview": self._redact_many(text[:800], api_key),
                },
             retryable=True)
        if "error" in box:
            exc = box["error"]
            reason = getattr(exc, "reason", None)
            is_timeout = isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(
                reason, (TimeoutError, socket.timeout)
            )
            label = "请求超时" if is_timeout else "无法连接 LLM 接口"
            message = self._redact_many(str(exc), api_key)
            raise ProviderError(
                f"Provider '{self.name}' {label}（timeout_s={self.timeout_s:g}）："
                f"{exc.__class__.__name__}: {message}（{safe_url}）",
                details={
                    "provider": self.name,
                    "url": safe_url,
                    "timeout_s": timeout,
                    "kind": "timeout" if is_timeout else "connection",
                },
             retryable=True)

        raw = box.get("raw") or b""
        if isinstance(raw, (bytes, bytearray)):
            text = raw.decode("utf-8", errors="replace")
        else:
            text = str(raw)
        if not text.strip():
            raise ProviderError(
                f"LLM 接口返回空响应（HTTP {box.get('status')}，{safe_url}）",
                details={"provider": self.name, "status": box.get("status")},
             retryable=True)
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError) as exc:
            preview = self._redact_many(text[:400], api_key)
            raise ProviderError(
                f"LLM 响应不是合法 JSON：{exc}（响应预览：{preview!r}）",
                details={"provider": self.name, "body_preview": preview},
             retryable=True) from exc
        if not isinstance(data, dict):
            raise ProviderError(
                f"LLM 响应 JSON 顶层必须是对象，收到 {type(data).__name__}",
                details={"provider": self.name},
             retryable=True)
        return data

    @staticmethod
    def _extract_error_message(text: str) -> str:
        raw = (text or "").strip()
        if not raw:
            return ""
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            data = None
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or err.get("msg") or err.get("type")
                if isinstance(msg, str) and msg.strip():
                    return msg.strip()[:500]
            elif isinstance(err, str) and err.strip():
                return err.strip()[:500]
            for key in ("message", "detail", "msg"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()[:500]
        return re.sub(r"\s+", " ", raw)[:400]

    # -- 工具调用 -----------------------------------------------------------

    def _execute_tool_call(
        self,
        call: dict[str, Any],
        name_to_cap: dict[str, str],
        request: AgentRequest,
    ) -> dict[str, Any]:
        """执行一个 OpenAI tool call，返回 role=tool 的消息；任何失败都 JSON 化回填。"""

        call_id = str(call.get("id") or "")
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        fname = str(function.get("name") or "")
        raw_args = function.get("arguments")

        def _error_content(code: str, message: str, capability: str | None = None) -> str:
            payload: dict[str, Any] = {
                "is_error": True,
                "error": {"code": code, "message": message},
            }
            if capability:
                payload["capability"] = capability
            return json.dumps(payload, ensure_ascii=False)

        # 1) 参数解析
        if isinstance(raw_args, dict):
            args: Any = raw_args
        elif raw_args is None or (isinstance(raw_args, str) and not raw_args.strip()):
            args = {}
        elif isinstance(raw_args, str):
            try:
                args = json.loads(raw_args)
            except (json.JSONDecodeError, ValueError) as exc:
                return {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": _error_content(
                        "INVALID_TOOL_ARGUMENTS",
                        f"工具 {fname!r} 的 arguments 不是合法 JSON：{exc}。请传入 JSON 对象字符串。",
                    ),
                }
        else:
            args = raw_args
        if not isinstance(args, dict):
            return {
                "role": "tool",
                "tool_call_id": call_id,
                "content": _error_content(
                    "INVALID_TOOL_ARGUMENTS",
                    f"工具 {fname!r} 的 arguments 必须是 JSON 对象，收到 {type(args).__name__}。",
                ),
            }

        # 2) 函数名 -> capability id
        cap_id = name_to_cap.get(fname)
        if cap_id is None:
            return {
                "role": "tool",
                "tool_call_id": call_id,
                "content": _error_content(
                    "UNKNOWN_TOOL",
                    f"模型请求了不存在的工具函数 {fname!r}。可用函数：{sorted(name_to_cap)}。"
                    "请只调用 tools 中列出的函数。",
                ),
            }

        # 3) 调用能力（异常也作为工具错误回填，让模型有机会修正/继续）
        try:
            result = request.call_capability(cap_id, args)
            if not isinstance(result, dict):
                result = {"result": result}
            payload = dict(result)
            payload.setdefault("capability", cap_id)
            content = _tool_result_to_json(payload)
        except Exception as exc:  # noqa: BLE001 - 能力失败交给模型/引擎处理
            code = getattr(exc, "code", None) or "CAPABILITY_ERROR"
            message = str(exc) or exc.__class__.__name__
            details = getattr(exc, "details", None)
            err_payload: dict[str, Any] = {
                "is_error": True,
                "capability": cap_id,
                "error": {"code": str(code), "message": message},
            }
            if details is not None:
                err_payload["error"]["details"] = details
            err_payload["error"]["retryable"] = bool(getattr(exc, "retryable", True))
            content = _tool_result_to_json(err_payload)

        return {"role": "tool", "tool_call_id": call_id, "content": content}

    @staticmethod
    def _normalize_tool_calls(tool_calls: Any, round_index: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not isinstance(tool_calls, list):
            return out
        for idx, call in enumerate(tool_calls):
            if not isinstance(call, dict):
                continue
            function = call.get("function")
            if not isinstance(function, dict):
                continue
            fname = function.get("name")
            if not isinstance(fname, str) or not fname.strip():
                continue
            call_id = call.get("id")
            if not isinstance(call_id, str) or not call_id:
                call_id = f"call_{round_index}_{idx}"
            out.append(
                {
                    "id": call_id,
                    "type": "function" if call.get("type") in (None, "", "function") else str(call.get("type")),
                    "function": {
                        "name": fname,
                        "arguments": _stringify_tool_arguments(function.get("arguments")),
                    },
                }
            )
        return out

    # -- 主入口 -------------------------------------------------------------

    def complete(self, request: AgentRequest) -> dict[str, Any]:
        """执行一次（可能含多轮 tool calling 的）推理，返回输出信封 dict。"""

        _raise_if_aborted(request, self.name)
        api_key = self._get_api_key()

        tools_payload, name_to_cap = self._convert_tools(getattr(request, "tools", None) or [])
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": getattr(request, "system_prompt", "") or ""},
            {"role": "user", "content": getattr(request, "user_prompt", "") or ""},
        ]
        usage_total: dict[str, int] = {}
        saw_usage = False
        round_index = 0

        while True:
            round_index += 1
            _raise_if_aborted(request, self.name)
            payload = self._build_payload(messages, tools_payload)
            response = self._post_json(payload, api_key, request)

            mapped = _map_usage(response.get("usage"))
            if mapped:
                saw_usage = True
                for key, value in mapped.items():
                    usage_total[key] = usage_total.get(key, 0) + value

            choices = response.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                preview = self._redact_many(json.dumps(response, ensure_ascii=False)[:400], api_key)
                raise ProviderError(
                    f"LLM 响应缺少 choices[0]（响应预览：{preview!r}）",
                    details={"provider": self.name},
                 retryable=True)
            message = choices[0].get("message")
            if not isinstance(message, dict):
                raise ProviderError(
                    "LLM 响应 choices[0].message 缺失或不是对象",
                    details={"provider": self.name},
                 retryable=True)

            tool_calls = message.get("tool_calls")
            normalized_calls = self._normalize_tool_calls(tool_calls, round_index) if tool_calls else []
            if normalized_calls:
                if round_index >= MAX_TOOL_ROUNDS:
                    raise ProviderError(
                        f"模型连续 {MAX_TOOL_ROUNDS} 轮要求调用工具，仍未给出最终 JSON 信封；"
                        "请减少工具调用轮数，并在最后一轮直接输出最终信封 JSON。" + _envelope_repair_hint(),
                        details={"provider": self.name, "rounds": round_index},
                     retryable=True)
                messages.append(
                    {
                        "role": "assistant",
                        "content": message.get("content"),
                        "tool_calls": normalized_calls,
                    }
                )
                for call in normalized_calls:
                    _raise_if_aborted(request, self.name)
                    messages.append(self._execute_tool_call(call, name_to_cap, request))
                continue

            # 最终回答
            envelope = parse_envelope_content(message.get("content"))
            if saw_usage:
                existing = envelope.get("usage")
                merged: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
                merged.update(
                    {
                        "input_tokens": usage_total.get("input_tokens", 0),
                        "output_tokens": usage_total.get("output_tokens", 0),
                    }
                )
                envelope["usage"] = merged
            _raise_if_aborted(request, self.name)
            return envelope


# ---------------------------------------------------------------------------
# 模块加载
# ---------------------------------------------------------------------------


def _load_module_from_file(provider_name: str, module_ref: str, path: Path, base_dir: Path) -> Any:
    path = path.resolve()
    digest = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:10]
    safe_name = re.sub(r"[^A-Za-z0-9_]", "_", provider_name)
    module_name = f"_agentloom_provider_{safe_name}_{digest}"
    for p in (str(path.parent), str(base_dir)):
        if p not in sys.path:
            sys.path.insert(0, p)
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise ConfigError(f"providers.{provider_name}: 无法按文件路径加载模块 {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001
        sys.modules.pop(module_name, None)
        raise ConfigError(
            f"providers.{provider_name}: 执行模块文件 {path} 失败：{exc.__class__.__name__}: {exc}"
        ) from exc
    return module


def _import_provider_module(provider_name: str, module_ref: str, base_dir: Path) -> Any:
    base = base_dir.resolve()
    if str(base) not in sys.path:
        sys.path.insert(0, str(base))
    looks_like_path = module_ref.endswith(".py") or "/" in module_ref or "\\" in module_ref
    import_exc: Exception | None = None

    if not looks_like_path:
        try:
            return importlib.import_module(module_ref)
        except ModuleNotFoundError as exc:
            import_exc = exc
            missing = getattr(exc, "name", None) or ""
            root = module_ref.split(".")[0]
            # 只有“找不到的正是请求的模块/其父包”时才回退到文件路径；
            # 模块自身依赖缺失（如 yaml）应明确报错，而不是误报找不到模块。
            requested_missing = (
                missing == module_ref
                or missing == root
                or module_ref.startswith(missing + ".")
                or missing.startswith(module_ref + ".")
            )
            if not requested_missing:
                raise ConfigError(
                    f"providers.{provider_name}: 导入模块 {module_ref!r} 失败：缺少依赖模块 {missing!r}（{exc}）"
                ) from exc
        except Exception as exc:  # noqa: BLE001
            raise ConfigError(
                f"providers.{provider_name}: 导入模块 {module_ref!r} 失败：{exc.__class__.__name__}: {exc}"
            ) from exc

    candidates: list[Path] = []
    if looks_like_path:
        ref_path = Path(module_ref)
        candidates.append(ref_path if ref_path.is_absolute() else base / ref_path)
        # 容忍把包路径写成 pkg.sub.mod.py（无路径分隔符）的文件路径形式
        if module_ref.endswith(".py") and "/" not in module_ref and "\\" not in module_ref:
            dotted = module_ref[:-3].replace(".", os.sep) + ".py"
            if dotted != module_ref:
                candidates.append(base / dotted)
    else:
        candidates.append(base / (module_ref.replace(".", os.sep) + ".py"))
        candidates.append(base / module_ref)
    for candidate in candidates:
        try:
            if candidate.is_file():
                return _load_module_from_file(provider_name, module_ref, candidate, base)
        except OSError:
            continue
    detail = f"（import 错误：{import_exc}）" if import_exc is not None else ""
    raise ConfigError(
        f"providers.{provider_name}: 找不到模块 {module_ref!r}（相对配置目录 {base}）{detail}"
    )


def _load_module_provider(name: str, spec: dict[str, Any], base_dir: Path) -> Any:
    module_ref = spec.get("module")
    if not isinstance(module_ref, str) or not module_ref.strip():
        raise ConfigError(f"providers.{name}.module 必填（模块名或相对 .py 路径）")
    module_ref = module_ref.strip()
    class_name = spec.get("class")
    if not isinstance(class_name, str) or not class_name.strip():
        raise ConfigError(f"providers.{name}.class 必填（模块中的 Provider 实现类名）")
    class_name = class_name.strip()

    module = _import_provider_module(name, module_ref, base_dir)
    cls = getattr(module, class_name, None)
    if cls is None or not callable(cls):
        available = [n for n in dir(module) if not n.startswith("_")]
        raise ConfigError(
            f"providers.{name}: 模块 {module_ref!r} 中没有可调用的类 {class_name!r}（可用名字：{available[:30]}）"
        )
    try:
        instance = cls()
    except Exception as exc:  # noqa: BLE001
        raise ConfigError(
            f"providers.{name}: 实例化 {class_name}() 失败（需无参构造）：{exc.__class__.__name__}: {exc}"
        ) from exc

    pname = getattr(instance, "name", None)
    if not isinstance(pname, str) or not pname.strip():
        raise ConfigError(
            f"providers.{name}: {class_name} 实例缺少非空字符串 name 属性（必须与配置键 {name!r} 一致）"
        )
    if pname != name:
        raise ConfigError(
            f"providers.{name}: Provider 实例 name={pname!r} 必须与配置键 {name!r} 一致"
        )
    complete = getattr(instance, "complete", None)
    if not callable(complete):
        raise ConfigError(f"providers.{name}: {class_name} 实例未实现可调用的 complete(request) 方法")
    return instance


def load_provider(config: Any, name: str) -> Any:
    """加载单个 provider（便于测试/诊断）。"""

    specs = getattr(config, "providers", None) or {}
    if not isinstance(specs, dict) or name not in specs:
        raise ConfigError(f"未配置 provider：{name!r}")
    base_dir = Path(getattr(config, "base_dir", Path.cwd())).resolve()
    return _build_provider(name, specs[name], base_dir)


def _build_provider(name: str, spec: Any, base_dir: Path) -> Any:
    if not isinstance(spec, dict):
        raise ConfigError(f"providers.{name} 必须是含 type 的映射")
    ptype = spec.get("type")
    if ptype == "echo":
        return EchoProvider(name)
    if ptype == "openai_compatible":
        return OpenAICompatibleProvider(name, spec, base_dir)
    if ptype == "module":
        return _load_module_provider(name, spec, base_dir)
    raise ConfigError(
        f"providers.{name}.type={ptype!r} 不受支持（支持：module / openai_compatible / echo）"
    )


def load_provider_registry(config: Any) -> tuple[dict[str, Any], str | None]:
    """加载配置中的全部 Provider。

    返回 ``(providers, default_name)``；任何配置/导入/校验错误抛 :class:`ConfigError`。
    """

    specs = getattr(config, "providers", None) or {}
    if not isinstance(specs, dict):
        raise ConfigError("providers 必须是映射")
    base_dir = Path(getattr(config, "base_dir", Path.cwd())).resolve()
    registry: dict[str, Any] = {}
    for raw_name, spec in specs.items():
        name = str(raw_name)
        registry[name] = _build_provider(name, spec, base_dir)

    default = getattr(config, "default_provider", None)
    if default is None and registry:
        default = "mock" if "mock" in registry else next(iter(registry))
    if default is not None and default not in registry:
        raise ConfigError(
            f"default_provider={default!r} 不在 providers 中（已加载：{sorted(registry)}）"
        )
    return registry, default
