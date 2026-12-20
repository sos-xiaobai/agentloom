"""共享能力层：Skill 注册表 + MCP stdio 客户端。

职责：
* 扫描 ``<skills_dir>/<name>/SKILL.md``（YAML front matter + Markdown 正文），
  无效 skill 记入 ``catalog().errors``，绝不让服务崩溃；
* 按需启动 ``mcp_servers`` 中 enabled 的 stdio 进程，完成
  ``initialize -> notifications/initialized -> tools/list`` 握手，按
  ``mcp:<server>/<tool>`` 暴露工具，并把 ``tools/call`` 结果归一化为运行时
  可直接消费的形状：``{is_error, content, text, structured, artifacts, ...}``；
* 进程/线程安全：每个 MCP 连接一把可重入锁，串行化请求；读取线程把响应按
  JSON-RPC id 分发给等待者，stderr 单独排空，避免管道写满死锁。

只依赖标准库 + PyYAML；不导入运行时核心模块。
"""
from __future__ import annotations

import atexit
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .contracts import FRAMEWORK_NAME, FRAMEWORK_VERSION
from .errors import CapabilityError

__all__ = [
    "SKILL_NAME_RE",
    "MCPStdioClient",
    "SkillRegistry",
    "CapabilityRegistryImpl",
    "build_capability_registry",
    "capability_allowed",
    "normalize_mcp_tool_result",
    "parse_json_text",
]

#: Skill 名称规范（与契约 §8 一致）。
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_FRONT_MATTER_RE = re.compile(r"^---[ \t]*\n(.*?)\n(?:---|\.\.\.)[ \t]*(?:\n|$)", re.DOTALL)
_FENCE_RE = re.compile(r"```(?:json|JSON)?[ \t]*\r?\n(.*?)\r?\n?```", re.DOTALL)

MCP_PROTOCOL_VERSION = "2024-11-05"
DEFAULT_MCP_TIMEOUT_S = 30.0
#: 发现失败后，再次尝试的最小间隔（秒），避免慢/挂起的 server 反复拖慢 API。
DISCOVERY_RETRY_BACKOFF_S = 3.0


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _rel_path(path: Path, base_dir: Path | None) -> str:
    """把路径尽量表示为相对 base_dir 的 POSIX 形式（便于 UI/日志展示）。"""

    try:
        if base_dir is not None:
            return path.resolve().relative_to(Path(base_dir).resolve()).as_posix()
    except (ValueError, OSError):
        pass
    return str(path)


def parse_json_text(text: str) -> Any | None:
    """尽力从文本中解析 JSON：整体 -> ```json 围栏 -> 首个 JSON 值。

    解析失败返回 ``None``；空文本同样返回 ``None``。只接受 ``dict``/``list``
    作为“结构化”结果（裸标量意义不大，交给调用方按文本处理）。
    """

    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None

    def _json_loads(candidate: str) -> Any | None:
        try:
            return json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            return None

    parsed = _json_loads(raw)
    if isinstance(parsed, (dict, list)):
        return parsed
    if parsed is not None:
        return None

    for match in _FENCE_RE.finditer(raw):
        inner = match.group(1).strip()
        parsed = _json_loads(inner)
        if isinstance(parsed, (dict, list)):
            return parsed

    # 前后可能有说明文字：从每个 '{' / '[' 起点尝试 raw_decode。
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(raw):
        if ch not in "{[":
            continue
        try:
            value, _end = decoder.raw_decode(raw[idx:])
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(value, (dict, list)):
            return value
    return None


def _normalize_artifacts(raw: Any) -> list[dict[str, Any]]:
    """从工具结果里抽取 artifacts；只保留带字符串 content 的项。"""

    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, str):
            continue
        kind = item.get("kind")
        title = item.get("title")
        media_type = item.get("media_type") or item.get("mediaType") or "text/plain"
        art: dict[str, Any] = {
            "kind": str(kind) if kind is not None and str(kind) else "note",
            "title": str(title) if title is not None else "",
            "content": content,
            "media_type": str(media_type) if media_type else "text/plain",
        }
        # 保留少量无害的扩展字段（如 source/url），运行时忽略未知键即可。
        for extra_key in ("source", "url", "metadata"):
            if extra_key in item and extra_key not in art:
                art[extra_key] = item[extra_key]
        out.append(art)
    return out


def normalize_mcp_tool_result(
    raw: Any, *, capability: str, server: str, tool: str
) -> dict[str, Any]:
    """把 MCP ``tools/call`` 的 result 归一化为运行时/引擎可消费的字典。

    兼容 ``structuredContent``、``content[].text``（可能是 JSON 文本，容忍
    ```json 围栏）、``isError``。``is_error=True`` 时返回明确错误信息（不抛），
    协议/传输层失败才由调用方抛 :class:`CapabilityError`。
    """

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raw = {"content": [{"type": "text", "text": str(raw)}]}

    is_error = bool(raw.get("isError") or raw.get("is_error"))

    # ---- content blocks ----
    blocks_in = raw.get("content")
    blocks: list[dict[str, Any]] = []
    if isinstance(blocks_in, str):
        blocks.append({"type": "text", "text": blocks_in})
    elif isinstance(blocks_in, list):
        for block in blocks_in:
            if isinstance(block, dict):
                blocks.append(dict(block))
            elif isinstance(block, str):
                blocks.append({"type": "text", "text": block})
            else:
                blocks.append({"type": "text", "text": str(block)})
    elif blocks_in is not None:
        blocks.append({"type": "text", "text": str(blocks_in)})

    text_parts: list[str] = []
    for block in blocks:
        if isinstance(block.get("text"), str) and block.get("type", "text") == "text":
            text_parts.append(block["text"])
    text = "\n".join(text_parts)

    # ---- structuredContent（否则从文本 JSON 回退解析） ----
    structured: Any = None
    if "structuredContent" in raw and raw.get("structuredContent") is not None:
        structured = raw.get("structuredContent")
    elif "structured_content" in raw and raw.get("structured_content") is not None:
        structured = raw.get("structured_content")
    else:
        structured = parse_json_text(text)
        if structured is None:
            for part in text_parts:
                structured = parse_json_text(part)
                if structured is not None:
                    break

    # ---- artifacts（顶层 artifacts，兼容 data.artifacts） ----
    artifacts: list[dict[str, Any]] = []
    if isinstance(structured, dict):
        artifacts = _normalize_artifacts(structured.get("artifacts"))
        if not artifacts and isinstance(structured.get("data"), dict):
            artifacts = _normalize_artifacts(structured["data"].get("artifacts"))

    summary: str | None = None
    outcome: str | None = None
    if isinstance(structured, dict):
        if isinstance(structured.get("summary"), str):
            summary = structured["summary"]
        if isinstance(structured.get("outcome"), str):
            outcome = structured["outcome"]

    error: dict[str, Any] | None = None
    if is_error:
        if isinstance(structured, dict):
            err = structured.get("error")
            if isinstance(err, dict):
                error = dict(err)
            elif isinstance(err, str):
                error = {"code": "MCP_TOOL_ERROR", "message": err}
            else:
                msg = None
                for key in ("message", "summary"):
                    if isinstance(structured.get(key), str) and structured[key].strip():
                        msg = structured[key]
                        break
                error = {"code": "MCP_TOOL_ERROR", "message": msg or text[:1000] or "MCP 工具返回 isError=true"}
        if error is None:
            error = {"code": "MCP_TOOL_ERROR", "message": text[:2000] or "MCP 工具返回 isError=true"}
        error.setdefault("code", "MCP_TOOL_ERROR")
        error.setdefault("message", text[:2000] or "MCP 工具返回 isError=true")

    return {
        "is_error": is_error,
        "content": blocks,
        "text": text,
        "structured": structured,
        "artifacts": artifacts,
        "summary": summary,
        "outcome": outcome,
        "error": error,
        "capability": capability,
        "server": server,
        "tool": tool,
    }


def capability_allowed(capability_id: str, allowed: list[str] | None) -> bool:
    """判断能力是否在节点白名单内。

    安全语义（契约 §8）：
      * ``allowed is None`` → 全部允许（仅目录/管理用途，例如 ``catalog()``）；
      * ``allowed == []`` → **无任何权限**（节点省略 capabilities 或显式空列表
        必须是“无 MCP 工具权限”，绝不能退化成全开放）；
      * 支持精确匹配、``mcp:server/*``、``mcp:*``、``*`` 以及通用 fnmatch 通配
        （``?`` / ``[...]``）。

    引擎对节点应始终传 ``node.get("capabilities") or []``，不要传 None。
    """

    if allowed is None:
        return True
    if isinstance(allowed, str):
        allowed = [allowed]
    if not isinstance(allowed, (list, tuple, set)):
        return False
    if not allowed:
        return False
    cap = str(capability_id)
    for raw in allowed:
        if not isinstance(raw, str):
            continue
        pat = raw.strip()
        if not pat:
            continue
        if pat == "*":
            return True
        if pat == cap:
            return True
        # `mcp:firmware`（无 /）视为该 server 下全部工具
        if pat.startswith("mcp:") and "/" not in pat[len("mcp:"):]:
            pat = pat + "/*"
        if any(ch in pat for ch in "*?["):
            if fnmatch.fnmatchcase(cap, pat):
                return True
    return False


# ---------------------------------------------------------------------------
# Skills
# ---------------------------------------------------------------------------


class SkillRegistry:
    """``<skills_dir>/<name>/SKILL.md`` 的只读注册表（首次访问时扫描）。"""

    def __init__(self, skills_dir: str | Path, base_dir: str | Path | None = None) -> None:
        self.skills_dir = Path(skills_dir)
        self.base_dir = Path(base_dir) if base_dir is not None else None
        self._lock = threading.RLock()
        self._loaded = False
        self._skills: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []
        self._errors: list[dict[str, Any]] = []

    # -- 扫描/校验 ---------------------------------------------------------

    def _add_error(self, name: str, message: str, path: str | None = None) -> None:
        entry: dict[str, Any] = {"scope": "skill", "name": name, "message": message}
        if path:
            entry["path"] = path
        self._errors.append(entry)

    def _parse_file(self, directory: Path, md_path: Path) -> dict[str, Any] | None:
        """解析并校验一个 SKILL.md；失败返回 None 并记录错误。"""

        dir_name = directory.name
        rel = _rel_path(md_path, self.base_dir)
        try:
            text = md_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            self._add_error(dir_name, f"无法读取 SKILL.md：{exc}", rel)
            return None
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        match = _FRONT_MATTER_RE.match(text)
        if not match:
            self._add_error(dir_name, "SKILL.md 缺少 YAML front matter（文件需以 --- 开始，并以 --- 结束元数据）", rel)
            return None
        try:
            meta = yaml.safe_load(match.group(1))
        except yaml.YAMLError as exc:
            self._add_error(dir_name, f"front matter 不是合法 YAML：{exc}", rel)
            return None
        if not isinstance(meta, dict):
            self._add_error(dir_name, "front matter 必须是 YAML 映射（name/description/when_to_use）", rel)
            return None

        name = meta.get("name")
        if not isinstance(name, str) or not name.strip():
            self._add_error(dir_name, "front matter 缺少非空字符串字段 name", rel)
            return None
        name = name.strip()
        if not SKILL_NAME_RE.match(name):
            self._add_error(dir_name, f"skill name 不合法：{name!r}（需匹配 ^[a-z0-9]+(?:-[a-z0-9]+)*$）", rel)
            return None

        description = meta.get("description")
        if not isinstance(description, str) or not description.strip():
            self._add_error(dir_name, f"skill {name!r} 缺少非空字符串字段 description", rel)
            return None
        description = description.strip()

        when_raw = meta.get("when_to_use")
        if when_raw is None:
            when_to_use = ""
        elif isinstance(when_raw, str):
            when_to_use = when_raw.strip()
        else:
            when_to_use = str(when_raw).strip()

        body = text[match.end():].strip()
        if not body:
            self._add_error(dir_name, f"skill {name!r} 正文为空", rel)
            return None

        summary: dict[str, Any] = {
            "id": f"skill:{name}",
            "name": name,
            "description": description,
            "when_to_use": when_to_use,
            "source": "skills",
            "path": rel,
        }
        # 额外无害元数据（便于 UI 展示；不参与校验）。
        tags = meta.get("tags")
        if isinstance(tags, list):
            summary["tags"] = [str(t) for t in tags]
        if meta.get("version") is not None:
            summary["version"] = meta.get("version")
        return {"summary": summary, "body": body, "dir_name": dir_name}

    def _scan(self) -> None:
        self._skills = {}
        self._order = []
        self._errors = []
        directory = self.skills_dir
        try:
            if not directory.exists():
                self._loaded = True
                return
            if not directory.is_dir():
                self._add_error(directory.name, f"skills_dir 不是目录：{directory}", str(directory))
                self._loaded = True
                return
            entries = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            self._add_error("skills", f"无法扫描 skills_dir：{exc}", str(directory))
            self._loaded = True
            return

        for entry in entries:
            if not entry.is_dir():
                continue
            if entry.name.startswith(".") or entry.name.startswith("_"):
                continue
            md_path = entry / "SKILL.md"
            if not md_path.is_file():
                # 目录里没有 SKILL.md：忽略（可能是文档/资源目录），不视为错误。
                continue
            parsed = self._parse_file(entry, md_path)
            if parsed is None:
                continue
            name = parsed["summary"]["name"]
            if name in self._skills:
                self._add_error(
                    entry.name,
                    f"skill 名称重复：{name!r}（已由 {self._skills[name]['summary']['path']} 定义，忽略 {parsed['summary']['path']}）",
                    parsed["summary"]["path"],
                )
                continue
            if parsed["dir_name"] != name:
                # 约定目录名与 name 一致；不一致不至于让 skill 失效，给出明确提示便于排查。
                self._errors.append(
                    {
                        "scope": "skill",
                        "name": name,
                        "message": f"目录名 {parsed['dir_name']!r} 与 front matter name {name!r} 不一致（已按 name 注册）",
                        "path": parsed["summary"]["path"],
                        "severity": "warning",
                    }
                )
            self._skills[name] = {"summary": parsed["summary"], "body": parsed["body"]}
            self._order.append(name)
        self._loaded = True

    def _ensure(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if not self._loaded:
                self._scan()

    def refresh(self) -> None:
        """强制重新扫描技能目录。"""

        with self._lock:
            self._loaded = False
            self._scan()

    # -- 查询 ---------------------------------------------------------------

    @property
    def errors(self) -> list[dict[str, Any]]:
        self._ensure()
        return [dict(e) for e in self._errors]

    def list_skills(self) -> list[dict[str, Any]]:
        self._ensure()
        return [dict(self._skills[name]["summary"]) for name in self._order]

    def get_skill(self, name: str) -> dict[str, Any] | None:
        """按 ``name`` 或 ``skill:name`` 取技能全文（摘要字段 + ``body``）。"""

        self._ensure()
        if not isinstance(name, str):
            return None
        key = name.strip()
        if key.lower().startswith("skill:"):
            key = key[len("skill:"):].strip()
        item = self._skills.get(key)
        if item is None:
            return None
        out = dict(item["summary"])
        out["body"] = item["body"]
        return out

    def load_skills(self, names: list[str] | None) -> list[dict[str, Any]]:
        """按节点 ``skills`` 列表载入正文；``"*"``（或 None）表示全部。

        保持请求顺序并去重；未知/无效名称被忽略（已记录在 errors 中）。
        """

        self._ensure()
        if names is None:
            return []
        if isinstance(names, str):
            names = [names]
        if any(isinstance(n, str) and n.strip() == "*" for n in names):
            return [self.get_skill(name) for name in self._order]  # type: ignore[misc]
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in names:
            if not isinstance(raw, str):
                continue
            key = raw.strip()
            if key.lower().startswith("skill:"):
                key = key[len("skill:"):].strip()
            if not key or key in seen:
                continue
            skill = self.get_skill(key)
            if skill is not None:
                out.append(skill)
                seen.add(key)
        return out

    def catalog(self) -> dict[str, Any]:
        return {"skills": self.list_skills(), "errors": self.errors}


# ---------------------------------------------------------------------------
# MCP stdio client
# ---------------------------------------------------------------------------


def _resolve_command(raw: Any, server: str) -> list[str]:
    """argv 归一化：字符串按 shell 规则拆分；``python``/``python3`` 指向当前解释器。"""

    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise CapabilityError(f"mcp_servers.{server}.command 不能为空", retryable=False)
        if os.name == "nt":
            parts = [p.strip('"') for p in shlex.split(text, posix=False)]
        else:
            parts = shlex.split(text)
    elif isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw if p is not None]
    else:
        raise CapabilityError(f"mcp_servers.{server}.command 必须是 argv 列表", retryable=False)
    parts = [p.strip() for p in parts]
    if not parts or not parts[0]:
        raise CapabilityError(f"mcp_servers.{server}.command 不能为空", retryable=False)
    exe = parts[0]
    if os.path.basename(exe).lower() in {"python", "python3", "python.exe", "python3.exe", "py", "py.exe"}:
        exe = sys.executable
    return [exe] + parts[1:]


class MCPStdioClient:
    """单个 MCP stdio server 的客户端（一行一条 JSON-RPC）。

    * 进程懒启动；首次 ``ensure_ready()`` 执行 initialize → initialized → tools/list；
    * 每个请求按 id 等待响应，带超时；stdout/stderr 分别由后台线程排空；
    * 所有 MCP 交互在同一把锁内串行化（MCP server 通常也是单线程的）；
    * ``close()``/atexit 负责 terminate → wait → kill，避免遗留孤儿进程。
    """

    def __init__(
        self,
        server: str,
        spec: dict[str, Any],
        base_dir: str | Path,
        default_timeout_s: float = DEFAULT_MCP_TIMEOUT_S,
    ) -> None:
        self.server = server
        self.spec = dict(spec or {})
        self.base_dir = Path(base_dir)
        self.command = _resolve_command(self.spec.get("command"), server)

        cwd_raw = self.spec.get("cwd") or "."
        cwd_path = Path(cwd_raw)
        self.cwd = cwd_path if cwd_path.is_absolute() else (self.base_dir / cwd_path)
        self.cwd = self.cwd.resolve()

        merged_env = os.environ.copy()
        extra_env = self.spec.get("env") or {}
        if isinstance(extra_env, dict):
            for key, value in extra_env.items():
                if value is None:
                    continue
                merged_env[str(key)] = str(value)
        # 让 Python 子进程按 UTF-8 读写 stdio 且不缓冲（本客户端用 UTF-8 字节管道）。
        if os.path.basename(self.command[0]).lower().startswith("python") or self.command[0] == sys.executable:
            merged_env.setdefault("PYTHONIOENCODING", "utf-8")
            merged_env.setdefault("PYTHONUTF8", "1")
            merged_env.setdefault("PYTHONUNBUFFERED", "1")
        self.env = merged_env

        try:
            timeout = float(self.spec.get("timeout_s", default_timeout_s))
        except (TypeError, ValueError):
            timeout = default_timeout_s
        if not (timeout > 0):
            timeout = default_timeout_s
        self.timeout_s = timeout

        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._cv = threading.Condition()
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._responses: dict[Any, dict[str, Any]] = {}
        self._next_id = 0
        self._initialized = False
        self._dead = False
        self._needs_restart = False
        self._closed = False
        self._tools: list[dict[str, Any]] = []
        self._stderr_tail: deque[str] = deque(maxlen=60)
        self._notifications: deque[dict[str, Any]] = deque(maxlen=30)

    # -- 状态 ---------------------------------------------------------------

    def is_alive(self) -> bool:
        proc = self._proc
        return bool(proc is not None and proc.poll() is None and not self._closed)

    def tools(self) -> list[dict[str, Any]]:
        return [dict(t) for t in self._tools]

    def stderr_tail(self, limit: int = 12) -> str:
        lines = list(self._stderr_tail)[-limit:]
        return "\n".join(lines)

    def _error_with_stderr(self, message: str) -> str:
        tail = self.stderr_tail()
        if tail:
            return f"{message}\n[mcp:{self.server} stderr]\n{tail[-1200:]}"
        return message

    def _append_stderr(self, line: str) -> None:
        line = line.rstrip("\r\n")
        if line:
            self._stderr_tail.append(line)

    # -- 进程与线程 ---------------------------------------------------------

    def _spawn_locked(self) -> subprocess.Popen[bytes]:
        if not self.cwd.is_dir():
            raise CapabilityError(f"MCP server '{self.server}' 的 cwd 不存在：{self.cwd}", retryable=False)
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                self.command,
                cwd=str(self.cwd),
                env=self.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **kwargs,
            )
        except FileNotFoundError as exc:
            raise CapabilityError(
                f"无法启动 MCP server '{self.server}'：找不到可执行文件 {self.command[0]!r}（{exc}）"
            , retryable=False) from exc
        except OSError as exc:
            raise CapabilityError(f"无法启动 MCP server '{self.server}'：{exc}", retryable=True) from exc
        return proc

    def _write_message(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise CapabilityError(f"MCP server '{self.server}' 尚未启动", retryable=True)
        payload = (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            with self._write_lock:
                proc.stdin.write(payload)
                proc.stdin.flush()
        except (BrokenPipeError, ConnectionResetError, OSError, ValueError) as exc:
            self._needs_restart = True
            raise CapabilityError(
                self._error_with_stderr(f"MCP server '{self.server}' 连接已断开：{exc}")
            , retryable=True) from exc

    def _reader_loop(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            while True:
                raw = proc.stdout.readline() if proc.stdout is not None else b""
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    self._append_stderr(f"[non-json stdout] {line[:400]}")
                    continue
                if not isinstance(message, dict):
                    continue
                with self._cv:
                    if "id" in message and ("result" in message or "error" in message):
                        self._responses[message["id"]] = message
                        self._cv.notify_all()
                        continue
                # server -> client 的请求或通知：在读取线程里处理（只做轻量写）。
                self._handle_incoming(message)
        except Exception as exc:  # pragma: no cover - 防御性
            self._append_stderr(f"[reader error] {exc}")
        finally:
            with self._cv:
                self._dead = True
                self._cv.notify_all()

    def _handle_incoming(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        if not isinstance(method, str):
            return
        if "id" not in message:
            # 通知（如 notifications/message、notifications/tools/list_changed）
            self._notifications.append(message)
            return
        req_id = message["id"]
        # 极少数 server 会反向请求 ping / roots/list；给一个最小响应避免对端等待。
        if method == "ping":
            reply: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "result": {}}
        elif method == "roots/list":
            reply = {"jsonrpc": "2.0", "id": req_id, "result": {"roots": []}}
        else:
            reply = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        try:
            self._write_message(reply)
        except CapabilityError:
            pass

    def _stderr_loop(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            if proc.stderr is None:
                return
            while True:
                raw = proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    continue
                self._append_stderr(line)
                if os.environ.get("AGENTLOOM_DEBUG"):
                    try:
                        print(f"[mcp:{self.server}] {line}", file=sys.stderr)
                    except Exception:
                        pass
        except Exception:  # pragma: no cover - 进程关闭时管道可能突断
            pass

    def _request_locked(self, method: str, params: Any = None, timeout: float | None = None) -> Any:
        """在持有 self._lock 的前提下发送请求并等待匹配 id 的响应。"""

        proc = self._proc
        if proc is None or proc.poll() is not None:
            self._needs_restart = True
            raise CapabilityError(
                self._error_with_stderr(
                    f"MCP server '{self.server}' 未运行（returncode={proc.poll() if proc is not None else 'N/A'}）"
                )
            , retryable=True)
        self._next_id += 1
        req_id = self._next_id
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            message["params"] = params
        wait_s = self.timeout_s if timeout is None else float(timeout)
        wait_s = max(0.05, wait_s)
        deadline = time.monotonic() + wait_s
        try:
            self._write_message(message)
        except CapabilityError:
            self._needs_restart = True
            raise
        with self._cv:
            while req_id not in self._responses:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._responses.pop(req_id, None)
                    self._needs_restart = True
                    raise CapabilityError(
                        self._error_with_stderr(
                            f"MCP server '{self.server}' 的 {method} 超时（{wait_s:.1f}s）"
                        ),
                        details={"server": self.server, "method": method, "timeout_s": wait_s},
                     retryable=True)
                if self._dead or proc.poll() is not None:
                    self._responses.pop(req_id, None)
                    self._needs_restart = True
                    rc = proc.poll()
                    raise CapabilityError(
                        self._error_with_stderr(
                            f"MCP server '{self.server}' 已退出（returncode={rc}），{method} 未完成"
                        ),
                        details={"server": self.server, "method": method, "returncode": rc},
                     retryable=True)
                self._cv.wait(min(remaining, 0.2))
            response = self._responses.pop(req_id)
        if "error" in response and response["error"] is not None:
            err = response["error"]
            if isinstance(err, dict):
                code = err.get("code")
                msg = err.get("message") or json.dumps(err, ensure_ascii=False)
                details = {"server": self.server, "method": method, "rpc_error": err}
            else:
                code = None
                msg = str(err)
                details = {"server": self.server, "method": method, "rpc_error": err}
            raise CapabilityError(
                f"MCP server '{self.server}' 的 {method} 返回 JSON-RPC 错误"
                + (f"（{code}）" if code is not None else "")
                + f"：{msg}",
                details=details,
             retryable=True)
        return response.get("result")

    def _terminate_locked(self) -> None:
        """终止进程并回收线程；幂等，不抛异常。"""

        proc = self._proc
        self._proc = None
        self._initialized = False
        self._needs_restart = False
        self._dead = True
        if proc is not None:
            try:
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
            # 关闭管道，避免 BufferedReader 资源泄漏/ResourceWarning（读取线程在 EOF 后退出）。
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream is not None and not stream.closed:
                        stream.close()
                except Exception:
                    pass
        reader, stderr_thread = self._reader_thread, self._stderr_thread
        self._reader_thread = None
        self._stderr_thread = None
        for thread in (reader, stderr_thread):
            if thread is not None and thread is not threading.current_thread() and thread.is_alive():
                try:
                    thread.join(timeout=1.0)
                except Exception:
                    pass
        with self._cv:
            self._responses.clear()
            self._dead = True
            self._cv.notify_all()

    # -- 握手/发现 ---------------------------------------------------------

    def _ensure_started_locked(self) -> None:
        if self._closed:
            raise CapabilityError(f"MCP server '{self.server}' 客户端已关闭", retryable=False)
        proc = self._proc
        if proc is not None and proc.poll() is None and self._initialized and not self._needs_restart:
            return
        if proc is not None or self._reader_thread is not None:
            self._terminate_locked()
        self._dead = False
        self._needs_restart = False
        with self._cv:
            self._responses.clear()
        proc = self._spawn_locked()
        self._proc = proc
        self._reader_thread = threading.Thread(
            target=self._reader_loop, args=(proc,), name=f"mcp-reader-{self.server}", daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._stderr_loop, args=(proc,), name=f"mcp-stderr-{self.server}", daemon=True
        )
        self._reader_thread.start()
        self._stderr_thread.start()
        try:
            self._request_locked(
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "agentloom", "version": FRAMEWORK_VERSION},
                },
            )
            # 通知：无 id，不等响应
            self._write_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
            tools: list[dict[str, Any]] = []
            cursor: str | None = None
            for _page in range(100):
                params: dict[str, Any] = {"cursor": cursor} if cursor else {}
                result = self._request_locked("tools/list", params)
                if isinstance(result, dict):
                    page_tools = result.get("tools")
                    if isinstance(page_tools, list):
                        tools.extend(page_tools)
                    next_cursor = result.get("nextCursor")
                    cursor = next_cursor if isinstance(next_cursor, str) and next_cursor else None
                else:
                    cursor = None
                if not cursor:
                    break
            self._tools = self._normalize_tools(tools)
            self._initialized = True
        except Exception:
            self._terminate_locked()
            raise

    @staticmethod
    def _normalize_tools(raw_tools: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        if not isinstance(raw_tools, list):
            return out
        for item in raw_tools:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            name = name.strip()
            if name in seen:
                continue
            seen.add(name)
            schema = item.get("inputSchema")
            if not isinstance(schema, dict):
                schema = item.get("input_schema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            normalized: dict[str, Any] = {
                "name": name,
                "description": str(item.get("description") or ""),
                "input_schema": schema,
            }
            output_schema = item.get("outputSchema") or item.get("output_schema")
            if isinstance(output_schema, dict):
                normalized["output_schema"] = output_schema
            out.append(normalized)
        return out

    def ensure_ready(self) -> None:
        """确保进程已启动并完成 tools/list 发现；失败抛 CapabilityError。"""

        with self._lock:
            self._ensure_started_locked()

    def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        """调用 MCP 工具，返回原始 result 字典（未归一化）。"""

        with self._lock:
            self._ensure_started_locked()
            args = arguments if isinstance(arguments, dict) else {}
            result = self._request_locked(
                "tools/call", {"name": tool_name, "arguments": args}, timeout=timeout
            )
            if isinstance(result, dict):
                return result
            return {"content": [{"type": "text", "text": "" if result is None else str(result)}]}

    def close(self) -> None:
        """关闭进程与线程；幂等、不抛异常（供 close()/atexit 使用）。"""

        self._closed = True
        try:
            with self._lock:
                self._terminate_locked()
        except Exception:  # pragma: no cover - atexit 期间尽量安静
            pass


# ---------------------------------------------------------------------------
# 统一注册表
# ---------------------------------------------------------------------------


class CapabilityRegistryImpl:
    """``CapabilityRegistry`` 的默认实现：SkillRegistry + 懒启动 MCP clients。"""

    def __init__(self, config: Any) -> None:
        self.config = config
        self.base_dir = Path(getattr(config, "base_dir", Path.cwd()))
        skills_dir = getattr(config, "skills_dir", None) or (self.base_dir / "skills")
        self.skills = SkillRegistry(Path(skills_dir), self.base_dir)
        raw_servers = getattr(config, "mcp_servers", None) or {}
        self._server_specs: dict[str, Any] = dict(raw_servers) if isinstance(raw_servers, dict) else {}
        self._clients: dict[str, MCPStdioClient] = {}
        self._server_state: dict[str, dict[str, Any]] = {}
        self._mcp_errors: dict[str, str] = {}
        self._discovery_lock = threading.RLock()
        self._closed = False
        self._init_servers()

    def _init_servers(self) -> None:
        for name, raw_spec in self._server_specs.items():
            spec = raw_spec if isinstance(raw_spec, dict) else {}
            enabled = spec.get("enabled", True) is not False
            transport = spec.get("transport", "stdio") or "stdio"
            state: dict[str, Any] = {
                "name": name,
                "enabled": bool(enabled),
                "transport": transport,
                "status": "disabled" if not enabled else "unknown",
                "error": None,
                "tools": [],
                "last_attempt": 0.0,
            }
            self._server_state[name] = state
            if not enabled:
                continue
            if transport != "stdio":
                message = f"不支持的 MCP transport：{transport!r}（仅支持 stdio）"
                state["status"] = "error"
                state["error"] = message
                self._mcp_errors[name] = message
                continue
            try:
                self._clients[name] = MCPStdioClient(name, spec, self.base_dir)
            except Exception as exc:  # 配置/命令错误：记录，不使整体崩溃
                message = str(exc) or exc.__class__.__name__
                state["status"] = "error"
                state["error"] = message
                self._mcp_errors[name] = message

    # -- 发现 ---------------------------------------------------------------

    def _discover_server(self, name: str, *, force: bool = False) -> None:
        state = self._server_state.get(name)
        if state is None or self._closed:
            return
        if not state["enabled"] or state["status"] == "error" and name not in self._clients:
            return
        client = self._clients.get(name)
        if client is None:
            return
        now = time.monotonic()
        if not force and state["status"] == "error" and (now - state["last_attempt"]) < DISCOVERY_RETRY_BACKOFF_S:
            return
        with self._discovery_lock:
            # double check under lock
            now = time.monotonic()
            if not force and state["status"] == "error" and (now - state["last_attempt"]) < DISCOVERY_RETRY_BACKOFF_S:
                return
            state["last_attempt"] = now
            try:
                client.ensure_ready()
                tools = client.tools()
                state["status"] = "ready"
                state["error"] = None
                state["tools"] = tools
                state["pid"] = getattr(client._proc, "pid", None)
                self._mcp_errors.pop(name, None)
            except Exception as exc:
                message = str(exc) or exc.__class__.__name__
                state["status"] = "error"
                state["error"] = message
                state["tools"] = []
                self._mcp_errors[name] = message

    def _discover_all(self) -> None:
        for name in self._server_specs:
            try:
                self._discover_server(name)
            except Exception as exc:  # 防御：任何发现异常都不应使 catalog/list_tools 崩溃
                state = self._server_state.get(name)
                if state is not None:
                    state["status"] = "error"
                    state["error"] = str(exc)
                    self._mcp_errors[name] = str(exc)

    # -- CapabilityRegistry 协议 -------------------------------------------

    def list_skills(self) -> list[dict[str, Any]]:
        return self.skills.list_skills()

    def get_skill(self, name: str) -> dict[str, Any] | None:
        return self.skills.get_skill(name)

    def load_skills(self, names: list[str] | None) -> list[dict[str, Any]]:
        """便捷方法：按节点 ``skills`` 载入全文（``"*"`` 载全）。"""

        return self.skills.load_skills(names)

    def list_tools(self, allowed: list[str] | None = None) -> list[dict[str, Any]]:
        """返回 MCP 工具目录。

        ``allowed is None`` → 全部（目录/管理用途）；``allowed == []`` → 无任何工具
        （节点未授权）。支持精确匹配与 ``mcp:server/*`` 等通配。
        """

        if not self._closed:
            self._discover_all()
        out: list[dict[str, Any]] = []
        for name in self._server_specs:
            state = self._server_state.get(name)
            if not state or state["status"] != "ready":
                continue
            for tool in state["tools"]:
                cap_id = f"mcp:{name}/{tool['name']}"
                if not capability_allowed(cap_id, allowed):
                    continue
                item: dict[str, Any] = {
                    "id": cap_id,
                    "server": name,
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "input_schema": tool.get("input_schema")
                    or {"type": "object", "properties": {}},
                }
                if tool.get("output_schema"):
                    item["output_schema"] = tool["output_schema"]
                out.append(item)
        return out

    def call_tool(self, capability_id: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        """调用 ``mcp:<server>/<tool>``。

        * 未知/未就绪/超时/进程死亡等协议层失败 → 抛 :class:`CapabilityError`；
        * MCP 工具自身返回 ``isError: true`` → 返回 ``is_error: True`` 的明确错误结果；
        * 成功 → ``{is_error, content, text, structured, artifacts, ...}``。
        """

        if self._closed:
            raise CapabilityError("能力注册表已关闭，无法调用工具", retryable=False)
        if not isinstance(capability_id, str) or not capability_id.strip():
            raise CapabilityError(f"无效的能力 ID：{capability_id!r}", retryable=False)
        cap = capability_id.strip()
        if not cap.startswith("mcp:"):
            raise CapabilityError(f"未知能力类型：{cap}（仅支持 mcp:<server>/<tool>）", retryable=False)
        rest = cap[len("mcp:"):]
        server, sep, tool = rest.partition("/")
        if not sep or not server or not tool:
            raise CapabilityError(f"能力 ID 格式应为 mcp:<server>/<tool>：{cap}", retryable=False)
        state = self._server_state.get(server)
        if state is None:
            raise CapabilityError(
                f"未知 MCP server：{server}",
                details={"capability": cap, "known_servers": sorted(self._server_specs)},
             retryable=False)
        if not state["enabled"]:
            raise CapabilityError(f"MCP server '{server}' 未启用（enabled: false）", retryable=False)
        client = self._clients.get(server)
        if client is None:
            raise CapabilityError(f"MCP server '{server}' 不可用：{state.get('error') or '未配置客户端'}", retryable=False)
        if not isinstance(arguments, dict):
            if arguments is None:
                arguments = {}
            else:
                raise CapabilityError(
                    f"调用 {cap} 的参数必须是 JSON 对象（dict），收到 {type(arguments).__name__}"
                , retryable=False)
        self._discover_server(server)
        state = self._server_state[server]
        if state["status"] != "ready":
            raise CapabilityError(
                f"MCP server '{server}' 未就绪：{state.get('error') or '未知错误'}",
                details={"capability": cap, "server": server},
             retryable=True)
        tool_names = [t["name"] for t in state["tools"]]
        if tool not in tool_names:
            raise CapabilityError(
                f"MCP server '{server}' 没有工具 {tool!r}（可用：{', '.join(tool_names) or '无'}）",
                details={"capability": cap, "server": server, "available": tool_names},
             retryable=False)
        try:
            raw = client.call_tool(tool, arguments)
        except CapabilityError:
            raise
        except Exception as exc:  # 归一化为能力层错误，交由引擎重试/阻塞
            raise CapabilityError(f"调用能力 {cap} 失败：{exc}", retryable=True) from exc
        return normalize_mcp_tool_result(raw, capability=cap, server=server, tool=tool)

    def catalog(self) -> dict[str, Any]:
        """可序列化目录：``{skills, mcp_servers, errors, tools, generated_at}``。"""

        if not self._closed:
            self._discover_all()
        skill_errors = self.skills.errors
        mcp_servers: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = [dict(e) for e in skill_errors]
        for name in self._server_specs:
            state = self._server_state.get(name)
            if state is None:
                continue
            entry: dict[str, Any] = {
                "name": name,
                "enabled": state["enabled"],
                "transport": state["transport"],
                "status": state["status"],
                "tool_count": len(state["tools"]),
                "tools": [
                    {"name": t["name"], "description": t.get("description", "")}
                    for t in state["tools"]
                ],
            }
            if state.get("error"):
                entry["error"] = state["error"]
            if state.get("pid") and state["status"] == "ready":
                entry["pid"] = state["pid"]
            mcp_servers.append(entry)
            if state.get("error"):
                errors.append(
                    {"scope": "mcp", "name": name, "message": state["error"]}
                )
        # 去重（同一 server 错误不重复出现在 errors 中）
        seen_err: set[tuple[str, str, str]] = set()
        unique_errors: list[dict[str, Any]] = []
        for err in errors:
            key = (str(err.get("scope")), str(err.get("name")), str(err.get("message")))
            if key in seen_err:
                continue
            seen_err.add(key)
            unique_errors.append(err)
        tools: list[dict[str, Any]] = []
        for name in self._server_specs:
            state = self._server_state.get(name)
            if state and state["status"] == "ready":
                for tool in state["tools"]:
                    tools.append(
                        {
                            "id": f"mcp:{name}/{tool['name']}",
                            "server": name,
                            "name": tool["name"],
                            "description": tool.get("description", ""),
                            "input_schema": tool.get("input_schema")
                            or {"type": "object", "properties": {}},
                        }
                    )
        return {
            "skills": self.skills.list_skills(),
            "mcp_servers": mcp_servers,
            "errors": unique_errors,
            "tools": tools,
            "generated_at": _now_iso(),
        }

    def close(self) -> None:
        """关闭所有 MCP 子进程；幂等、不抛异常。"""

        self._closed = True
        for name in list(self._clients):
            client = self._clients.get(name)
            if client is None:
                continue
            try:
                client.close()
            except Exception:
                pass
            state = self._server_state.get(name)
            if state is not None and state.get("status") == "ready":
                state["status"] = "closed"
                state["pid"] = None
        try:
            atexit.unregister(self.close)
        except Exception:
            pass


def build_capability_registry(config: Any) -> CapabilityRegistryImpl:
    """按配置构造能力注册表；MCP 进程在首次使用（list_tools/catalog/call_tool）时启动。

    注册 atexit 清理，保证解释器退出时终止所有 MCP 子进程。
    """

    registry = CapabilityRegistryImpl(config)
    try:
        atexit.register(registry.close)
    except Exception:  # pragma: no cover
        pass
    return registry
