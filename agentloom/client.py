"""AgentLoom HTTP API 客户端（标准库 urllib）。

覆盖契约 §5 的全部控制面端点；所有失败统一抛 :class:`LoomAPIError`
（含 ``status`` / ``code`` / ``message`` / ``details``，业务错误另带
``retryable``）。``wait_run`` 轮询运行快照，直到终态或 ``blocked``（等待超时
时在返回的快照上附加 ``timed_out=True``）。

注意：所有 API 端点（含 ``health`` / ``meta`` / ``capabilities``）都在
``/api/v1`` 前缀下；``base_url`` 可传 ``http://host:port`` 或
``http://host:port/api/v1``。
"""
from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .contracts import API_PREFIX, FRAMEWORK_VERSION
from .errors import LoomError

__all__ = [
    "DEFAULT_BASE_URL",
    "LoomAPIError",
    "LoomClient",
    "TERMINAL_STATUSES",
    "WAIT_STATUSES",
]

DEFAULT_BASE_URL = "http://127.0.0.1:8765"
#: 运行终态。
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
#: wait_run 的停止条件：终态或 blocked（等待人工/重试）。
WAIT_STATUSES = frozenset({"completed", "failed", "cancelled", "blocked"})


class LoomAPIError(LoomError):
    """HTTP/网络层统一异常。

    属性：``status`` (int|None，网络错误为 None)、``code``、``message``、
    ``details``、``retryable``；同时保留 ``LoomError`` 的 ``http_status``。
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str = "HTTP_ERROR",
        details: Any = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(
            message,
            code=code,
            details=details,
            http_status=status if status is not None else 500,
            retryable=retryable,
        )
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        self.retryable = retryable
        self.http_status = status if status is not None else 500

    def to_dict(self) -> dict[str, Any]:
        body = super().to_dict()
        if self.status is not None:
            body["error"]["status"] = self.status
        return body

    def __str__(self) -> str:  # pragma: no cover - 便于日志
        prefix = f"HTTP {self.status} " if self.status is not None else ""
        return f"{prefix}[{self.code}] {self.message}"


def _normalize_base_url(base_url: str | None) -> str:
    raw = (base_url or DEFAULT_BASE_URL).strip()
    if not raw:
        raw = DEFAULT_BASE_URL
    if not raw.startswith(("http://", "https://")):
        raw = "http://" + raw
    return raw.rstrip("/")


def _url_quote(value: Any) -> str:
    return urllib.parse.quote(str(value), safe="")


def _query_value(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


class LoomClient:
    """AgentLoom 控制面 HTTP 客户端（无状态，可跨线程共享）。"""

    def __init__(self, base_url: str | None = DEFAULT_BASE_URL, token: str | None = None, timeout: float = 30) -> None:
        normalized = _normalize_base_url(base_url)
        if normalized.endswith(API_PREFIX):
            self.api_base = normalized
            self.root_url = normalized[: -len(API_PREFIX)] or normalized
        else:
            self.root_url = normalized
            self.api_base = normalized + API_PREFIX
        self.base_url = normalized
        self.token = token if isinstance(token, str) and token.strip() else None
        try:
            timeout_s = float(timeout)
        except (TypeError, ValueError):
            timeout_s = 30.0
        if timeout_s <= 0:
            timeout_s = 30.0
        self.timeout = timeout_s

    @classmethod
    def from_env(cls, base_url: str | None = None, timeout: float = 30) -> "LoomClient":
        """从 ``AGENTLOOM_URL`` / ``AGENTLOOM_TOKEN`` 环境变量构造。"""

        url = base_url or os.environ.get("AGENTLOOM_URL") or DEFAULT_BASE_URL
        token = os.environ.get("AGENTLOOM_TOKEN") or None
        return cls(url, token=token, timeout=timeout)

    def close(self) -> None:
        """无持久连接，无需释放（保持与上下文管理器兼容）。"""

    def __enter__(self) -> "LoomClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # -- 底层请求 -----------------------------------------------------------

    def _build_url(self, path: str, query: dict[str, Any] | None = None) -> str:
        if not path.startswith("/"):
            path = "/" + path
        url = self.api_base + path
        if query:
            items = {k: _query_value(v) for k, v in query.items() if v is not None}
            if items:
                url += "?" + urllib.parse.urlencode(items, doseq=True)
        return url

    def _headers(self, has_body: bool) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": f"AgentLoom/{FRAMEWORK_VERSION}",
        }
        if has_body:
            headers["Content-Type"] = "application/json; charset=utf-8"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
            headers["X-AgentLoom-Token"] = self.token
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        query: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        url = self._build_url(path, query)
        data: bytes | None = None
        if body is not None:
            try:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise LoomAPIError(
                    f"请求体无法序列化为 JSON：{exc}", code="CLIENT_ENCODE_ERROR", details={"path": path}
                ) from exc
        request = urllib.request.Request(url, data=data, headers=self._headers(data is not None), method=method)
        timeout_s = self.timeout if timeout is None else timeout
        try:
            timeout_s = float(timeout_s)
        except (TypeError, ValueError):
            timeout_s = self.timeout
        if timeout_s <= 0:
            timeout_s = self.timeout
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:
                raw = response.read()
                status = getattr(response, "status", None) or response.getcode()
                reason = getattr(response, "reason", "")
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read()
            except Exception:
                pass
            try:
                exc.close()
            except Exception:
                pass
            raise self._error_from_http(exc.code, getattr(exc, "reason", ""), raw, url) from None
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(reason, (TimeoutError, socket.timeout)):
                raise LoomAPIError(
                    f"请求 AgentLoom 服务超时（{timeout_s:g}s）：{url}",
                    status=None,
                    code="TIMEOUT",
                    details={"url": url, "timeout_s": timeout_s, "reason": str(reason)},
                    retryable=True,
                ) from None
            raise LoomAPIError(
                f"无法连接 AgentLoom 服务（{url}）：{reason}。请确认 serve 已启动且 URL 正确。",
                status=None,
                code="NETWORK_ERROR",
                details={"url": url, "reason": str(reason)},
                retryable=True,
            ) from None
        except (TimeoutError, socket.timeout) as exc:
            raise LoomAPIError(
                f"请求 AgentLoom 服务超时（{timeout_s:g}s）：{url}",
                status=None,
                code="TIMEOUT",
                details={"url": url, "timeout_s": timeout_s, "reason": str(exc)},
                retryable=True,
            ) from None
        except (ConnectionError, OSError) as exc:
            raise LoomAPIError(
                f"与 AgentLoom 服务的连接失败（{url}）：{exc}",
                status=None,
                code="NETWORK_ERROR",
                details={"url": url, "reason": str(exc)},
                retryable=True,
            ) from None

        if raw is None or not raw.strip():
            return None
        text = raw.decode("utf-8", errors="replace")
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, ValueError) as exc:
            preview = text[:400]
            raise LoomAPIError(
                f"AgentLoom 服务返回了非 JSON 响应（HTTP {status}）：{preview!r}",
                status=status if isinstance(status, int) else None,
                code="INVALID_RESPONSE",
                details={"body_preview": preview, "parse_error": str(exc), "url": url},
            ) from None
        return payload

    @staticmethod
    def _error_from_http(status: int, reason: str, raw: bytes, url: str) -> LoomAPIError:
        text = ""
        if raw:
            text = raw.decode("utf-8", errors="replace")
        parsed: Any = None
        if text.strip():
            try:
                parsed = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                parsed = None
        code: str | None = None
        message: str | None = None
        details: Any = None
        retryable = False
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
            err = parsed["error"]
            if isinstance(err.get("code"), str) and err["code"]:
                code = err["code"]
            if isinstance(err.get("message"), str) and err["message"]:
                message = err["message"]
            details = err.get("details")
            retryable = bool(err.get("retryable", False))
        if message is None:
            snippet = " ".join(text.split())[:300]
            if snippet:
                message = f"HTTP {status} {reason}: {snippet}" if reason else f"HTTP {status}: {snippet}"
            elif reason:
                message = f"HTTP {status} {reason}"
            else:
                message = f"HTTP {status}"
        if code is None:
            code = f"HTTP_{status}"
        if details is None and text and not (isinstance(parsed, dict) and "error" in parsed):
            details = {"body_preview": text[:1000], "url": url}
        return LoomAPIError(message, status=status, code=code, details=details, retryable=retryable)

    # -- 基础/目录 -----------------------------------------------------------

    def health(self, *, timeout: float | None = None) -> dict[str, Any]:
        """``GET /health``。"""

        return self._request("GET", "/health", timeout=timeout)

    def meta(self, *, timeout: float | None = None) -> dict[str, Any]:
        """``GET /meta``。"""

        return self._request("GET", "/meta", timeout=timeout)

    def get_capabilities(self, *, timeout: float | None = None) -> dict[str, Any]:
        """``GET /capabilities``：共享技能目录 + MCP servers/tools/状态。"""

        return self._request("GET", "/capabilities", timeout=timeout)

    def get_artifact(self, artifact_id: str, *, timeout: float | None = None) -> dict[str, Any]:
        """``GET /artifacts/{id}``：工件元数据 + 正文。"""

        return self._request("GET", f"/artifacts/{_url_quote(artifact_id)}", timeout=timeout)

    # -- 工作流 -------------------------------------------------------------

    def list_workflows(self, *, timeout: float | None = None) -> dict[str, Any]:
        """``GET /workflows`` -> ``{workflows:[...]}``。"""

        return self._request("GET", "/workflows", timeout=timeout)

    def get_workflow(self, name: str, version: int | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        """``GET /workflows/{name}?version=`` -> ``{name, version, spec}``。"""

        return self._request("GET", f"/workflows/{_url_quote(name)}", query={"version": version}, timeout=timeout)

    def validate_workflow(self, spec: Any, *, timeout: float | None = None) -> dict[str, Any]:
        """``POST /workflows/validate`` -> ``{valid, errors, warnings, ...}``（非法也 200）。"""

        return self._request("POST", "/workflows/validate", body={"spec": spec}, timeout=timeout)

    def save_workflow(self, spec: Any, overwrite: bool = False, *, timeout: float | None = None) -> dict[str, Any]:
        """``POST /workflows`` -> 201 ``{name, version}``；冲突 409 / 非法 422。"""

        return self._request(
            "POST", "/workflows", body={"spec": spec, "overwrite": bool(overwrite)}, timeout=timeout
        )

    # -- 运行 ---------------------------------------------------------------

    def start_run(
        self,
        workflow: str,
        inputs: dict[str, Any] | None = None,
        version: int | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """``POST /runs`` -> 202 ``RunSnapshot``（幂等键命中时 200 返回已有 run）。"""

        body: dict[str, Any] = {"workflow": workflow}
        if inputs is not None:
            body["inputs"] = inputs
        if version is not None:
            body["version"] = version
        if metadata is not None:
            body["metadata"] = metadata
        if idempotency_key is not None:
            body["idempotency_key"] = idempotency_key
        return self._request("POST", "/runs", body=body, timeout=timeout)

    def list_runs(
        self,
        status: str | None = None,
        workflow: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """``GET /runs`` -> ``{runs:[RunSummary], total}``。"""

        return self._request(
            "GET",
            "/runs",
            query={"status": status, "workflow": workflow, "limit": limit, "offset": offset},
            timeout=timeout,
        )

    def get_run(self, run_id: str, *, timeout: float | None = None) -> dict[str, Any]:
        """``GET /runs/{id}`` -> ``RunSnapshot``。"""

        return self._request("GET", f"/runs/{_url_quote(run_id)}", timeout=timeout)

    def get_run_events(
        self,
        run_id: str,
        after_seq: int | None = None,
        limit: int | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """``GET /runs/{id}/events`` -> ``{events:[Event], last_seq}``。"""

        return self._request(
            "GET",
            f"/runs/{_url_quote(run_id)}/events",
            query={"after_seq": after_seq, "limit": limit},
            timeout=timeout,
        )

    # -- 控制动作 -----------------------------------------------------------

    def pause_run(self, run_id: str, reason: str | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        """``POST /runs/{id}/pause``：在途节点收尾后 run -> paused。"""

        body: dict[str, Any] = {}
        if reason is not None:
            body["reason"] = reason
        return self._request("POST", f"/runs/{_url_quote(run_id)}/pause", body=body, timeout=timeout)

    def resume_run(self, run_id: str, guidance: str | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        """``POST /runs/{id}/resume``：仅 paused 合法；可附加 guidance。"""

        body: dict[str, Any] = {}
        if guidance is not None:
            body["guidance"] = guidance
        return self._request("POST", f"/runs/{_url_quote(run_id)}/resume", body=body, timeout=timeout)

    def cancel_run(self, run_id: str, reason: str | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        """``POST /runs/{id}/cancel``：协作式取消（幂等）。"""

        body: dict[str, Any] = {}
        if reason is not None:
            body["reason"] = reason
        return self._request("POST", f"/runs/{_url_quote(run_id)}/cancel", body=body, timeout=timeout)

    def steer_run(
        self,
        run_id: str,
        message: str,
        author: str = "developer",
        interrupt: bool = False,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """``POST /runs/{id}/steer``：追加 guidance；interrupt=true 中断在途步骤并以同 token 重跑。"""

        body: dict[str, Any] = {"message": message, "author": author, "interrupt": bool(interrupt)}
        return self._request("POST", f"/runs/{_url_quote(run_id)}/steer", body=body, timeout=timeout)

    def decide_gate(
        self,
        run_id: str,
        blocker_id: str,
        decision: str,
        comment: str | None = None,
        data: Any = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """``POST /runs/{id}/decisions``：对 open 的 human_gate blocker 做决定。"""

        body: dict[str, Any] = {"blocker_id": blocker_id, "decision": decision}
        if comment is not None:
            body["comment"] = comment
        if data is not None:
            body["data"] = data
        return self._request("POST", f"/runs/{_url_quote(run_id)}/decisions", body=body, timeout=timeout)

    def retry_run(
        self,
        run_id: str,
        guidance: str | None = None,
        blocker_id: str | None = None,
        extend: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """``POST /runs/{id}/retry``：解除可重试 blocker，可放宽额度/追加引导。"""

        body: dict[str, Any] = {}
        if guidance is not None:
            body["guidance"] = guidance
        if blocker_id is not None:
            body["blocker_id"] = blocker_id
        if extend is not None:
            body["extend"] = extend
        return self._request("POST", f"/runs/{_url_quote(run_id)}/retry", body=body, timeout=timeout)

    # -- 等待 ---------------------------------------------------------------

    def wait_run(self, run_id: str, timeout_s: float = 30, poll_interval: float = 0.5) -> dict[str, Any]:
        """轮询运行快照直到终态或 ``blocked``。

        * 正常到达停止条件：返回最新 ``RunSnapshot``（不含 ``timed_out``）；
        * 等待超过 ``timeout_s``：返回当前快照并附加 ``timed_out=True``（run 仍在
          后台运行，可继续 wait_run / 控制）；
        * HTTP/网络错误：抛 :class:`LoomAPIError`。
        """

        try:
            timeout = float(timeout_s)
        except (TypeError, ValueError):
            timeout = 30.0
        if timeout < 0:
            timeout = 0.0
        try:
            interval = float(poll_interval)
        except (TypeError, ValueError):
            interval = 0.5
        if interval < 0.02:
            interval = 0.02

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            request_timeout = self.timeout
            if timeout > 0:
                request_timeout = min(self.timeout, max(1.0, remaining + 1.0))
            snapshot = self.get_run(run_id, timeout=request_timeout)
            if not isinstance(snapshot, dict):
                raise LoomAPIError(
                    "GET /runs/{id} 返回的不是 JSON 对象",
                    status=200,
                    code="INVALID_RESPONSE",
                    details={"run_id": run_id},
                )
            run_info = snapshot.get("run")
            status = run_info.get("status") if isinstance(run_info, dict) else snapshot.get("status")
            if status is None:
                raise LoomAPIError(
                    "RunSnapshot 缺少 run.status 字段，无法判断运行状态",
                    status=200,
                    code="INVALID_RESPONSE",
                    details={"run_id": run_id, "keys": sorted(snapshot.keys())[:30]},
                )
            if status in WAIT_STATUSES:
                return snapshot
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                out = dict(snapshot)
                out["timed_out"] = True
                return out
            time.sleep(min(interval, remaining))

    # -- 便捷别名（与 REST 资源名一致） --------------------------------------

    def capabilities(self, *, timeout: float | None = None) -> dict[str, Any]:
        return self.get_capabilities(timeout=timeout)

    def workflows(self, *, timeout: float | None = None) -> dict[str, Any]:
        return self.list_workflows(timeout=timeout)

    def runs(
        self,
        status: str | None = None,
        workflow: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self.list_runs(status=status, workflow=workflow, limit=limit, offset=offset, timeout=timeout)

    def events(
        self,
        run_id: str,
        after_seq: int | None = None,
        limit: int | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self.get_run_events(run_id, after_seq=after_seq, limit=limit, timeout=timeout)

    create_run = start_run
    get_events = get_run_events
    decide = decide_gate
    pause = pause_run
    resume = resume_run
    cancel = cancel_run
    steer = steer_run
    retry = retry_run
