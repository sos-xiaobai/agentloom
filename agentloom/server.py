"""AgentLoom HTTP/SSE 服务：ThreadingHTTPServer + 静态控制台。

公开入口::

    srv = create_server(config, host=None, port=None)
    srv.base_url, srv.engine, srv.store, srv.capabilities, srv.providers
    srv.start() / srv.serve_forever() / srv.shutdown()

所有 API 在 ``/api/v1`` 下（health/meta/capabilities/workflows/runs/artifacts），
静态控制台在 ``/`` 与 ``/assets/*``。认证（可选）：``server.auth_token_env`` 指向的环境变量非空时，
``/api/v1/*`` 需要 ``Authorization: Bearer`` 或 ``X-AgentLoom-Token``；SSE 额外支持 ``?token=``。
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .config import LoomConfig, load_config
from .contracts import API_PREFIX, FRAMEWORK_NAME, FRAMEWORK_VERSION, SPEC_SCHEMA_VERSION, error_body
from .engine import TERMINAL, Engine
from .errors import (
    CapabilityError,
    ConflictError,
    LoomError,
    NotFoundError,
    SpecError,
    StateError,
    ValidationError,
)
from .spec import validate_spec
from .store import Store, now_iso

log = logging.getLogger("agentloom.server")

_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".map": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
}

_MAX_BODY_BYTES = 32 * 1024 * 1024


class _NullCapabilityRegistry:
    """能力层模块不可用时的兜底注册表：一切为空，工具调用明确失败（不伪造成功）。"""

    def __init__(self, error: str | None = None) -> None:
        self.error = error or "能力注册表不可用"

    def list_skills(self) -> list[dict[str, Any]]:
        return []

    def get_skill(self, name: str) -> dict[str, Any] | None:
        return None

    def list_tools(self, allowed: list[str] | None = None) -> list[dict[str, Any]]:
        return []

    def call_tool(self, capability_id: str, arguments: dict[str, Any]) -> dict[str, Any]:
        raise CapabilityError(self.error, code="CAPABILITY_UNAVAILABLE")

    def catalog(self) -> dict[str, Any]:
        return {"skills": [], "mcp_servers": [], "errors": [{"message": self.error}], "tools": []}

    def close(self) -> None:
        return None


class _LoomHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"AgentLoom/{FRAMEWORK_VERSION}"
    sys_version = ""

    # ------------------------------------------------------------------ 基础
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _loom(self) -> "LoomServer":
        return self.server.loom  # type: ignore[attr-defined]

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Allow", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _handle(self, method: str) -> None:
        loom = self._loom()
        try:
            split = urlsplit(self.path)
            path = unquote(split.path or "/")
            qs = parse_qs(split.query or "", keep_blank_values=True)
            if path == API_PREFIX or path.startswith(API_PREFIX + "/"):
                self._authorize(path, qs)
                self._api(method, path[len(API_PREFIX):] or "/", qs)
            elif path == "/health":
                self._send_json(200, self._health())
            else:
                if method != "GET":
                    raise LoomError("静态资源仅支持 GET", code="METHOD_NOT_ALLOWED", http_status=405)
                self._static(path)
        except LoomError as exc:
            self._send_error(exc)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001
            log.error("未处理异常 %s %s: %s\n%s", method, self.path, exc, traceback.format_exc())
            try:
                self._send_json(
                    500,
                    error_body("INTERNAL_ERROR", f"服务器内部错误：{type(exc).__name__}: {exc}"),
                )
            except Exception:
                self.close_connection = True

    # ------------------------------------------------------------------ 认证
    def _authorize(self, path: str, qs: dict[str, list[str]]) -> None:
        loom = self._loom()
        env_name = (loom.config.server or {}).get("auth_token_env")
        expected = os.environ.get(str(env_name), "") if env_name else ""
        if not expected:
            return
        supplied = ""
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
        if not supplied:
            supplied = (self.headers.get("X-AgentLoom-Token") or "").strip()
        if not supplied and path.endswith("/stream"):
            supplied = (qs.get("token") or [""])[0]
        if not supplied or not hmac.compare_digest(supplied, expected):
            raise LoomError(
                "认证失败：需要 Authorization: Bearer <token>、X-AgentLoom-Token 或 SSE ?token=",
                code="UNAUTHORIZED",
                http_status=401,
            )

    # ------------------------------------------------------------------ 响应
    def _send_json(self, status: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(data)
            self.wfile.flush()
        finally:
            self.close_connection = True

    def _send_error(self, exc: LoomError) -> None:
        status = int(getattr(exc, "http_status", 500) or 500)
        body = exc.to_dict()
        try:
            self._send_json(status, body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _send_bytes(self, status: int, content_type: str, data: bytes, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(data)
            self.wfile.flush()
        finally:
            self.close_connection = True

    @staticmethod
    def _health() -> dict[str, Any]:
        return {"ok": True, "framework": FRAMEWORK_NAME, "version": FRAMEWORK_VERSION, "time": now_iso()}

    # ------------------------------------------------------------------ 请求体/查询
    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len.strip() == "":
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise LoomError("Content-Length 非法", code="BAD_REQUEST", http_status=400) from exc
        if length <= 0:
            return {}
        if length > _MAX_BODY_BYTES:
            raise LoomError("请求体过大（>32MB）", code="PAYLOAD_TOO_LARGE", http_status=413)
        data = self.rfile.read(length)
        if not data.strip():
            return {}
        try:
            parsed = json.loads(data.decode("utf-8"))
        except Exception as exc:
            raise LoomError(f"请求体不是合法 JSON：{exc}", code="BAD_REQUEST", http_status=400) from exc
        if not isinstance(parsed, dict):
            raise LoomError("请求体必须是 JSON 对象", code="BAD_REQUEST", http_status=400)
        return parsed

    @staticmethod
    def _q_int(qs: dict[str, list[str]], name: str, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
        raw = (qs.get(name) or [None])[0]
        if raw is None or raw == "":
            value = default
        else:
            try:
                value = int(raw)
            except (TypeError, ValueError) as exc:
                raise LoomError(f"查询参数 {name} 必须是整数", code="BAD_REQUEST", http_status=400) from exc
        if minimum is not None and value < minimum:
            raise LoomError(f"查询参数 {name} 不能小于 {minimum}", code="BAD_REQUEST", http_status=400)
        if maximum is not None and value > maximum:
            value = maximum
        return value

    # ------------------------------------------------------------------ 路由
    def _api(self, method: str, sub: str, qs: dict[str, list[str]]) -> None:
        loom = self._loom()
        if sub != "/":
            sub = sub.rstrip("/") or "/"
        body: dict[str, Any] = {}
        if method == "POST":
            body = self._read_json_body()

        def allow(*methods: str) -> None:
            if method not in methods:
                raise LoomError(
                    f"方法 {method} 不支持；允许：{', '.join(methods)}",
                    code="METHOD_NOT_ALLOWED",
                    http_status=405,
                )

        # ---- health / meta / capabilities ----
        if sub == "/health":
            allow("GET")
            self._send_json(200, self._health())
            return
        if sub == "/meta":
            allow("GET")
            self._send_json(200, self._meta())
            return
        if sub == "/capabilities":
            allow("GET")
            self._send_json(200, self._capabilities(loom))
            return

        # ---- workflows ----
        if sub == "/workflows":
            if method == "GET":
                self._send_json(200, {"workflows": loom.store.list_workflows()})
                return
            if method == "POST":
                self._save_workflow(body)
                return
            allow("GET", "POST")
        if sub == "/workflows/validate":
            allow("POST")
            self._send_json(200, self._validate(body))
            return
        if sub.startswith("/workflows/"):
            allow("GET")
            name = sub[len("/workflows/"):]
            version = self._q_int(qs, "version", 0) if (qs.get("version") or [""])[0] != "" else None
            wf = loom.store.get_workflow(name, version)
            if wf is None:
                if version is not None:
                    raise NotFoundError(
                        f"工作流 {name} 的版本 {version} 不存在", code="WORKFLOW_VERSION_NOT_FOUND",
                        details={"name": name, "version": version},
                    )
                raise NotFoundError(f"工作流不存在：{name}", code="WORKFLOW_NOT_FOUND", details={"name": name})
            spec = wf["spec"]
            self._send_json(
                200,
                {
                    "name": wf["name"],
                    "version": wf["version"],
                    "spec": spec,
                    "title": spec.get("title", ""),
                    "description": spec.get("description", ""),
                    "tags": spec.get("tags", []),
                },
            )
            return

        # ---- runs ----
        if sub == "/runs":
            if method == "GET":
                self._list_runs(qs)
                return
            if method == "POST":
                self._create_run(body)
                return
            allow("GET", "POST")
        if sub.startswith("/runs/"):
            rest = sub[len("/runs/"):]
            parts = rest.split("/")
            run_id = parts[0]
            if len(parts) == 1:
                allow("GET")
                try:
                    snap = loom.engine.snapshot(run_id)
                except NotFoundError:
                    raise
                self._send_json(200, snap)
                return
            action = parts[1]
            if len(parts) == 2 and action == "events":
                allow("GET")
                after_seq = self._q_int(qs, "after_seq", 0, minimum=0)
                limit = self._q_int(qs, "limit", 500, minimum=1, maximum=5000)
                self._send_json(200, loom.engine.get_events(run_id, after_seq=after_seq, limit=limit))
                return
            if len(parts) == 2 and action == "stream":
                allow("GET")
                self._stream(run_id, qs)
                return
            if len(parts) == 2 and action in ("pause", "resume", "cancel", "steer", "decisions", "retry"):
                allow("POST")
                snap = self._control(action, run_id, body)
                self._send_json(200, snap)
                return
            raise NotFoundError(f"未知的 run 接口：{sub}", code="NOT_FOUND")

        # ---- artifacts ----
        if sub.startswith("/artifacts/"):
            allow("GET")
            art_id = sub[len("/artifacts/"):]
            if not art_id or "/" in art_id:
                raise NotFoundError("工件不存在", code="ARTIFACT_NOT_FOUND")
            self._send_json(200, loom.engine.get_artifact(art_id))
            return

        raise NotFoundError(f"未知 API 路径：{API_PREFIX}{sub}", code="NOT_FOUND")

    # ------------------------------------------------------------------ 业务处理
    def _validate(self, body: dict[str, Any]) -> dict[str, Any]:
        if "spec" not in body or body.get("spec") is None:
            return {
                "valid": False,
                "errors": [{"path": "spec", "code": "MISSING_FIELD", "message": "请求体缺少 spec 字段"}],
                "warnings": [],
            }
        try:
            result = validate_spec(body.get("spec"))
        except Exception as exc:  # noqa: BLE001 - validate 永不 500
            log.exception("validate_spec 异常")
            return {
                "valid": False,
                "errors": [{"path": "$", "code": "INTERNAL_VALIDATION_ERROR", "message": f"校验过程内部错误：{type(exc).__name__}: {exc}"}],
                "warnings": [],
            }
        if not isinstance(result, dict):
            return {
                "valid": False,
                "errors": [{"path": "$", "code": "INTERNAL_VALIDATION_ERROR", "message": "校验器返回了非对象结果"}],
                "warnings": [],
            }
        result.setdefault("valid", not result.get("errors"))
        result.setdefault("errors", [])
        result.setdefault("warnings", [])
        return result

    def _save_workflow(self, body: dict[str, Any]) -> None:
        loom = self._loom()
        raw_spec = body.get("spec")
        if raw_spec is None:
            raise ValidationError(
                "请求体缺少 spec", code="WORKFLOW_INVALID",
                details={"errors": [{"path": "spec", "code": "MISSING_FIELD", "message": "缺少 spec"}]},
            )
        overwrite = body.get("overwrite", False)
        if not isinstance(overwrite, bool):
            raise LoomError("overwrite 必须是布尔值", code="BAD_REQUEST", http_status=400)
        result = self._validate({"spec": raw_spec})
        if not result.get("valid"):
            err = SpecError("工作流校验失败", result.get("errors", []))
            err.details["warnings"] = result.get("warnings", [])
            raise err
        normalized = result.get("normalized") or result.get("spec")
        if not isinstance(normalized, dict):
            raise ValidationError("校验器未返回规范化 spec", code="WORKFLOW_INVALID")
        normalized = json.loads(json.dumps(normalized, ensure_ascii=False))  # 独立副本
        # 判断原始 spec 是否显式给出 version
        raw_obj: Any = raw_spec
        if isinstance(raw_spec, (str, bytes, bytearray)):
            try:
                import yaml

                raw_obj = yaml.safe_load(raw_spec)
            except Exception:
                raw_obj = None
        explicit_version = isinstance(raw_obj, dict) and raw_obj.get("version") is not None
        name = normalized["name"]
        if explicit_version:
            version = int(normalized["version"])
            existing = loom.store.get_workflow(name, version) is not None
            if existing and not overwrite:
                raise ConflictError(
                    f"工作流 {name} 的版本 {version} 已存在；如需覆盖请传 overwrite=true（会保留其他版本）",
                    code="WORKFLOW_VERSION_EXISTS",
                    details={"name": name, "version": version},
                )
            normalized["version"] = version
            loom.store.save_workflow(name, version, normalized, overwrite=overwrite and existing)
        else:
            version = loom.store.next_workflow_version(name)
            normalized["version"] = version
            loom.store.save_workflow(name, version, normalized, overwrite=False)
        self._send_json(201, {"name": name, "version": version})

    def _list_runs(self, qs: dict[str, list[str]]) -> None:
        loom = self._loom()
        status = (qs.get("status") or [None])[0] or None
        workflow = (qs.get("workflow") or [None])[0] or None
        limit = self._q_int(qs, "limit", 50, minimum=1, maximum=200)
        offset = self._q_int(qs, "offset", 0, minimum=0)
        result = loom.engine.list_runs(status=status, workflow=workflow, limit=limit, offset=offset)
        self._send_json(200, result)

    def _create_run(self, body: dict[str, Any]) -> None:
        loom = self._loom()
        workflow = body.get("workflow")
        if not isinstance(workflow, str) or not workflow.strip():
            raise ValidationError("workflow 必须是非空字符串", code="VALIDATION_ERROR", details={"field": "workflow"})
        version = body.get("version")
        if version is not None and (isinstance(version, bool) or not isinstance(version, int)):
            raise ValidationError("version 必须是整数", code="VALIDATION_ERROR", details={"field": "version"})
        inputs = body.get("inputs")
        if inputs is None:
            inputs = {}
        if not isinstance(inputs, dict):
            raise ValidationError(
                "inputs 必须是 JSON 对象", code="INPUT_INVALID",
                details={"errors": [{"path": "inputs", "code": "INVALID_INPUT", "message": "inputs 必须是 JSON 对象"}]},
            )
        metadata = body.get("metadata")
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, dict):
            raise ValidationError("metadata 必须是 JSON 对象", code="VALIDATION_ERROR", details={"field": "metadata"})
        idem = body.get("idempotency_key")
        if idem is not None:
            if not isinstance(idem, str) or not idem.strip() or len(idem) > 300:
                raise ValidationError("idempotency_key 必须是 1..300 字符的非空字符串", code="VALIDATION_ERROR")
            existing_id = loom.store.find_run_by_idempotency(idem)
            if existing_id:
                self._send_json(200, loom.engine.snapshot(existing_id), {"X-AgentLoom-Idempotent": "true"})
                return
        snap, created = loom.engine.create_run(
            workflow.strip(), version=version, inputs=inputs, metadata=metadata, idempotency_key=idem
        )
        status = 202 if created else 200
        headers = None if created else {"X-AgentLoom-Idempotent": "true"}
        self._send_json(status, snap, headers)

    def _control(self, action: str, run_id: str, body: dict[str, Any]) -> dict[str, Any]:
        loom = self._loom()
        eng = loom.engine
        if action == "pause":
            return eng.pause(run_id, body.get("reason"))
        if action == "resume":
            return eng.resume(run_id, body.get("guidance"))
        if action == "cancel":
            return eng.cancel(run_id, body.get("reason"))
        if action == "steer":
            if "message" not in body:
                raise ValidationError("缺少 message", code="VALIDATION_ERROR", details={"field": "message"})
            return eng.steer(run_id, body.get("message"), body.get("author", "developer"), body.get("interrupt", False))
        if action == "decisions":
            if "blocker_id" not in body or "decision" not in body:
                raise ValidationError("需要 blocker_id 与 decision", code="VALIDATION_ERROR")
            return eng.decide(
                run_id,
                body.get("blocker_id"),
                body.get("decision"),
                body.get("comment", ""),
                body.get("data"),
            )
        if action == "retry":
            return eng.retry(
                run_id,
                guidance=body.get("guidance"),
                blocker_id=body.get("blocker_id"),
                extend=body.get("extend"),
            )
        raise NotFoundError(f"未知控制动作：{action}", code="NOT_FOUND")

    def _meta(self) -> dict[str, Any]:
        loom = self._loom()
        counts: dict[str, Any] = {}
        try:
            counts["workflows"] = loom.store.count_workflows()
            run_counts = loom.store.count_runs()
            counts["runs"] = run_counts.get("total", 0)
            counts["runs_by_status"] = {k: v for k, v in run_counts.items() if k != "total"}
        except Exception as exc:  # noqa: BLE001
            counts["error"] = str(exc)
        env_name = (loom.config.server or {}).get("auth_token_env")
        return {
            "framework": FRAMEWORK_NAME,
            "version": FRAMEWORK_VERSION,
            "schema_version": SPEC_SCHEMA_VERSION,
            "time": now_iso(),
            "api_prefix": API_PREFIX,
            "config": loom.config.public_summary(),
            "counts": counts,
            "default_provider": loom.default_provider,
            "providers": sorted((loom.providers or {}).keys()),
            "control_actions": ["pause", "resume", "cancel", "steer", "decisions", "retry"],
            "auth_required": bool(env_name and os.environ.get(str(env_name), "")),
            "auth_header": "Authorization: Bearer <token> | X-AgentLoom-Token",
            "workflows_loaded_from_dir": loom.workflows_loaded,
            "workflow_load_errors": list(loom.workflow_load_errors),
            "capabilities_error": loom.capabilities_error,
            "providers_error": getattr(loom, "providers_error", None),
        }

    def _capabilities(self, loom: "LoomServer") -> dict[str, Any]:
        out: dict[str, Any] = {"skills": [], "mcp_servers": [], "errors": [], "tools": [], "providers": []}
        caps = loom.capabilities
        if caps is None:
            out["errors"] = [{"message": "能力注册表未初始化"}]
        else:
            try:
                cat = caps.catalog()
                if isinstance(cat, dict):
                    out["skills"] = cat.get("skills") or []
                    out["mcp_servers"] = cat.get("mcp_servers") or []
                    out["errors"] = self._norm_errors(cat.get("errors"))
                    if cat.get("tools") is not None:
                        out["tools"] = cat.get("tools") or []
                    out["generated_at"] = cat.get("generated_at")
            except Exception as exc:  # noqa: BLE001
                out["errors"].append({"message": f"catalog 失败：{type(exc).__name__}: {exc}"})
            if not out["skills"]:
                try:
                    out["skills"] = caps.list_skills() or []
                except Exception as exc:  # noqa: BLE001
                    out["errors"].append({"message": f"skills 列表失败：{type(exc).__name__}: {exc}"})
            if not out["tools"]:
                try:
                    out["tools"] = caps.list_tools(None) or []
                except Exception as exc:  # noqa: BLE001
                    out["errors"].append({"message": f"tools 发现失败：{type(exc).__name__}: {exc}"})
        out["providers"] = [
            {"name": n, "default": n == loom.default_provider} for n in sorted((loom.providers or {}).keys())
        ]
        return out

    @staticmethod
    def _norm_errors(errors: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if isinstance(errors, list):
            for e in errors:
                if isinstance(e, dict):
                    out.append(e)
                else:
                    out.append({"message": str(e)})
        elif errors:
            out.append({"message": str(errors)})
        return out

    # ------------------------------------------------------------------ SSE
    def _stream(self, run_id: str, qs: dict[str, list[str]]) -> None:
        loom = self._loom()
        snapshot = loom.engine.snapshot(run_id)  # 404 在发送响应头之前抛出
        after_seq = 0
        raw_q = (qs.get("after_seq") or [None])[0]
        if raw_q not in (None, ""):
            try:
                after_seq = max(0, int(raw_q))
            except (TypeError, ValueError):
                after_seq = 0
        raw_h = self.headers.get("Last-Event-ID")
        if raw_h:
            try:
                after_seq = max(after_seq, int(raw_h.strip()))
            except (TypeError, ValueError):
                pass

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def write(text: str) -> None:
            self.wfile.write(text.encode("utf-8"))
            self.wfile.flush()

        try:
            write(f"event: snapshot\ndata: {json.dumps(snapshot, ensure_ascii=False, separators=(',', ':'))}\n\n")
            last_seq = after_seq
            heartbeat = float(getattr(loom, "sse_heartbeat_s", 10.0) or 10.0)
            last_ping = time.monotonic()
            while True:
                if loom._stopping.is_set():
                    break
                events = loom.store.get_events(run_id, last_seq, 500)
                if events:
                    for ev in events:
                        write(
                            f"event: update\nid: {ev['seq']}\ndata: "
                            f"{json.dumps(ev, ensure_ascii=False, separators=(',', ':'))}\n\n"
                        )
                        last_seq = int(ev["seq"])
                    last_ping = time.monotonic()
                    continue
                status = loom.engine.run_status(run_id)
                if status in TERMINAL:
                    tail = loom.store.get_events(run_id, last_seq, 500)
                    if tail:
                        for ev in tail:
                            write(
                                f"event: update\nid: {ev['seq']}\ndata: "
                                f"{json.dumps(ev, ensure_ascii=False, separators=(',', ':'))}\n\n"
                            )
                            last_seq = int(ev["seq"])
                        continue
                    break
                now = time.monotonic()
                if now - last_ping >= heartbeat:
                    write(": ping\n\n")
                    last_ping = now
                time.sleep(0.12)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.close_connection = True

    # ------------------------------------------------------------------ 静态资源
    def _static(self, path: str) -> None:
        loom = self._loom()
        web_dir = Path(loom.config.web_dir)
        index = web_dir / "index.html"
        if not web_dir.is_dir() or not index.is_file():
            html = (
                "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\"><title>AgentLoom</title></head>"
                "<body style=\"font-family:system-ui,sans-serif;max-width:720px;margin:60px auto;line-height:1.6;color:#1f2937\">"
                "<h1>AgentLoom 控制台尚未就绪</h1>"
                "<p>后端 API 已可用（<code>/api/v1/health</code>），但未找到静态控制台文件 <code>web/index.html</code>。</p>"
                f"<p>期望目录：<code>{_html_escape(str(web_dir))}</code>。请构建或放置 <code>web/</code> 静态资源后刷新本页。</p>"
                "<p>API 文档：<code>GET /api/v1/meta</code>、<code>GET /api/v1/workflows</code>、<code>GET /api/v1/runs</code>。</p>"
                "</body></html>"
            )
            self._send_bytes(503, "text/html; charset=utf-8", html.encode("utf-8"), {"Retry-After": "5"})
            return
        if path == "/favicon.ico" and not (web_dir / "favicon.ico").is_file():
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        if path in ("/", ""):
            rel = "index.html"
        elif path.startswith("/assets/"):
            rel = path[len("/assets/"):]
        else:
            rel = path.lstrip("/")
        candidates: list[Path] = []
        if rel:
            candidates.append(web_dir / rel)
            if path.startswith("/assets/"):
                candidates.append(web_dir / "assets" / rel)
        base = web_dir.resolve()
        target: Path | None = None
        for cand in candidates:
            try:
                resolved = cand.resolve()
                if not resolved.is_relative_to(base):
                    continue
                if resolved.is_file():
                    target = resolved
                    break
            except Exception:
                continue
        if target is None:
            if path == "/" or not rel:
                # index 存在但读取异常
                self._send_bytes(500, "text/plain; charset=utf-8", "web/index.html 不可读".encode("utf-8"))
                return
            self._send_bytes(404, "text/plain; charset=utf-8", f"404 Not Found: {path}".encode("utf-8"))
            return
        try:
            data = target.read_bytes()
        except Exception as exc:  # noqa: BLE001
            self._send_bytes(500, "text/plain; charset=utf-8", f"读取静态文件失败：{exc}".encode("utf-8"))
            return
        ctype = _CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
        self._send_bytes(200, ctype, data, {"Cache-Control": "no-cache"})


def _html_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


class LoomServer:
    """AgentLoom HTTP 服务对象：``start()`` 后台线程 / ``serve_forever()`` 阻塞 / ``shutdown()`` 清理。"""

    def __init__(
        self,
        config: LoomConfig,
        host: str | None = None,
        port: int | None = None,
        *,
        providers: dict[str, Any] | None = None,
        default_provider: str | None = None,
        capabilities: Any = None,
    ) -> None:
        self.config = config
        self.host = host or str((config.server or {}).get("host", "127.0.0.1"))
        self.port = int(port if port is not None else (config.server or {}).get("port", 8765))
        self._life_lock = threading.RLock()
        self._closed = False
        self._cleaned = False
        self._stopping = threading.Event()
        self._started = False
        self._started_lock = threading.Lock()
        self._serving = False
        self._serve_ident: int | None = None
        self._serve_thread: threading.Thread | None = None
        try:
            self.sse_heartbeat_s = float((config.server or {}).get("sse_heartbeat_s", 10.0) or 10.0)
        except Exception:
            self.sse_heartbeat_s = 10.0
        self.workflows_loaded = 0
        self.workflow_load_errors: list[dict[str, Any]] = []
        self.capabilities_error: str | None = None
        self.providers_error: str | None = None

        self.store = Store(config.data_dir)

        # 能力注册表（延迟/容错导入）
        if capabilities is not None:
            self.capabilities = capabilities
        else:
            try:
                from .capabilities import build_capability_registry

                self.capabilities = build_capability_registry(config)
            except Exception as exc:  # noqa: BLE001
                self.capabilities_error = f"{type(exc).__name__}: {exc}"
                log.warning("能力层不可用，使用空能力注册表：%s", self.capabilities_error)
                self.capabilities = _NullCapabilityRegistry(self.capabilities_error)

        # Provider 注册表
        if providers is not None:
            self.providers: dict[str, Any] = dict(providers)
            if default_provider is not None:
                self.default_provider: str | None = default_provider
            elif config.default_provider in self.providers:
                self.default_provider = config.default_provider
            else:
                self.default_provider = next(iter(self.providers), None)
        else:
            try:
                from .providers import load_provider_registry

                loaded, dflt = load_provider_registry(config)
                self.providers = dict(loaded or {})
                self.default_provider = default_provider if default_provider is not None else dflt
            except Exception as exc:  # noqa: BLE001
                self.providers_error = f"{type(exc).__name__}: {exc}"
                log.warning("Provider 加载失败：%s", self.providers_error)
                self.providers = {}
                self.default_provider = default_provider or config.default_provider
                if self.providers_error:
                    self.workflow_load_errors.append({"path": "(providers)", "error": self.providers_error})

        self.engine = Engine(
            self.store,
            capabilities=self.capabilities,
            providers=self.providers,
            default_provider=self.default_provider,
            config=config,
            server=self,
        )

        handler = type("AgentLoomHandler", (_Handler,), {})
        self._httpd = _LoomHTTPServer((self.host, self.port), handler)
        self._httpd.loom = self  # type: ignore[attr-defined]
        self._httpd.daemon_threads = True
        self._httpd.allow_reuse_address = True
        self.port = int(self._httpd.server_address[1])
        display_host = "127.0.0.1" if self.host in ("0.0.0.0", "::", "") else self.host
        self.base_url = f"http://{display_host}:{self.port}"
        self.server_address = self._httpd.server_address

    # 兼容别名
    @property
    def httpd(self) -> Any:
        return self._httpd

    # ------------------------------------------------------------------ 生命周期
    def _startup(self) -> None:
        with self._started_lock:
            if self._started:
                return
            self._started = True
            try:
                self._load_workflows_from_dir()
            except Exception:  # noqa: BLE001
                log.exception("加载 workflows_dir 失败")
            try:
                self.engine.recover()
            except Exception:  # noqa: BLE001
                log.exception("引擎恢复失败")

    def _load_workflows_from_dir(self) -> None:
        wf_dir = Path(self.config.workflows_dir)
        if not wf_dir.is_dir():
            return
        files: list[Path] = []
        for pattern in ("*.yaml", "*.yml"):
            files.extend(sorted(wf_dir.glob(pattern)))
        files = sorted(set(files), key=lambda p: p.name)
        for file_path in files:
            try:
                raw_text = file_path.read_text(encoding="utf-8")
                result = validate_spec(raw_text)
                if not isinstance(result, dict) or not result.get("valid"):
                    errs = result.get("errors", []) if isinstance(result, dict) else []
                    self.workflow_load_errors.append({"path": str(file_path), "errors": errs})
                    log.warning("跳过非法工作流文件 %s：%s", file_path, errs[:2])
                    continue
                normalized = result.get("normalized") or result.get("spec")
                if not isinstance(normalized, dict):
                    continue
                name = normalized.get("name")
                try:
                    import yaml

                    raw_obj = yaml.safe_load(raw_text)
                except Exception:
                    raw_obj = None
                explicit = isinstance(raw_obj, dict) and raw_obj.get("version") is not None
                version = int(normalized.get("version", 1)) if explicit else 1
                if not isinstance(name, str) or not name:
                    continue
                if self.store.get_workflow(name, version) is not None:
                    continue  # DB 已有同名版本：不覆盖
                normalized = json.loads(json.dumps(normalized, ensure_ascii=False))
                normalized["version"] = version
                self.store.save_workflow(name, version, normalized, overwrite=False)
                self.workflows_loaded += 1
            except ConflictError:
                continue
            except Exception as exc:  # noqa: BLE001
                self.workflow_load_errors.append({"path": str(file_path), "error": f"{type(exc).__name__}: {exc}"})
                log.warning("加载工作流文件失败 %s：%s", file_path, exc)

    def start(self) -> "LoomServer":
        """在后台线程启动 HTTP 服务（非阻塞）。返回 self。"""

        with self._life_lock:
            if self._closed:
                raise RuntimeError("server 已关闭")
        self._startup()
        self._serving = True
        t = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.15}, name="loom-http", daemon=True
        )
        self._serve_thread = t
        t.start()
        self._serve_ident = t.ident
        return self

    def serve_forever(self, poll_interval: float = 0.2) -> None:
        """在当前线程阻塞运行 HTTP 服务，直至 shutdown()/KeyboardInterrupt。"""

        with self._life_lock:
            if self._closed:
                return
        self._startup()
        self._serving = True
        self._serve_ident = threading.get_ident()
        try:
            self._httpd.serve_forever(poll_interval=poll_interval)
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        """停止 HTTP 服务、调度线程，关闭能力层与存储；可从任意线程/重复调用。"""

        with self._life_lock:
            if self._closed:
                return
            self._closed = True
            self._stopping.set()
        cur = threading.get_ident()
        if self._httpd is not None and self._serving and cur != self._serve_ident:
            try:
                self._httpd.shutdown()
            except Exception:  # noqa: BLE001
                pass
        self._cleanup()

    # 兼容别名（CLI 会调用 shutdown/close/stop 与 server_close）
    def close(self) -> None:
        self.shutdown()

    def stop(self) -> None:
        self.shutdown()

    def server_close(self) -> None:
        self.shutdown()

    def _cleanup(self) -> None:
        with self._life_lock:
            if self._cleaned:
                return
            self._cleaned = True
        try:
            self.engine.shutdown()
        except Exception:  # noqa: BLE001
            log.exception("engine shutdown 失败")
        try:
            close = getattr(self.capabilities, "close", None)
            if callable(close):
                close()
        except Exception:  # noqa: BLE001
            log.warning("capabilities.close 失败", exc_info=True)
        try:
            self._httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.store.close()
        except Exception:  # noqa: BLE001
            pass


def create_server(
    config: LoomConfig | str | Path,
    host: str | None = None,
    port: int | None = None,
    *,
    providers: dict[str, Any] | None = None,
    default_provider: str | None = None,
    capabilities: Any = None,
) -> LoomServer:
    """构造 LoomServer（绑定端口、创建 store；不启动后台线程）。"""

    if not isinstance(config, LoomConfig):
        config = load_config(config)
    return LoomServer(
        config,
        host=host,
        port=port,
        providers=providers,
        default_provider=default_provider,
        capabilities=capabilities,
    )


def run_server(config: LoomConfig | str | Path, host: str | None = None, port: int | None = None) -> int:
    """便捷入口：阻塞运行直到中断（CLI 未找到 create_server 时的兜底）。"""

    srv = create_server(config, host=host, port=port)
    try:
        srv.serve_forever()
    finally:
        srv.shutdown()
    return 0
