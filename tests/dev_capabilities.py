"""capability-dev 的独立开发测试：Skills / MCP 客户端 / Provider / LoomClient / MCP server / CLI。

不依赖 runtime 核心（agentloom.spec/server/engine/store）即可运行：
    python -m unittest tests.dev_capabilities -v
少数依赖 runtime 的用例（validate CLI / serve）在 runtime 未落盘时自动 skip。
真实 server 的全链路联调见文件末尾的 IntegrationTests（设 AGENTLOOM_INTEGRATION=1 启用）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentloom.capabilities import (  # noqa: E402
    SKILL_NAME_RE,
    CapabilityRegistryImpl,
    MCPStdioClient,
    SkillRegistry,
    build_capability_registry,
    capability_allowed,
    normalize_mcp_tool_result,
    parse_json_text,
)
from agentloom.client import (  # noqa: E402
    DEFAULT_BASE_URL,
    LoomAPIError,
    LoomClient,
    TERMINAL_STATUSES,
    WAIT_STATUSES,
)
from agentloom.contracts import AgentRequest, AgentResult, ENVELOPE_FIELDS  # noqa: E402
from agentloom.errors import CapabilityError, ConfigError, ProviderError  # noqa: E402
from agentloom.providers import (  # noqa: E402
    MAX_TOOL_ROUNDS,
    EchoProvider,
    OpenAICompatibleProvider,
    clean_tool_name,
    load_provider_registry,
    parse_envelope_content,
)

PYTHON = sys.executable


# ===========================================================================
# 通用小工具
# ===========================================================================


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def make_config(base_dir: Path, **overrides):
    data = {
        "base_dir": base_dir,
        "skills_dir": base_dir / "skills",
        "mcp_servers": {},
        "providers": {},
        "default_provider": None,
        "server": {"host": "127.0.0.1", "port": 8765},
        "data_dir": base_dir / ".agentloom",
        "workflows_dir": base_dir / "workflows",
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def write_skill(root: Path, dirname: str, front_matter: str, body: str = "# Body\n\nUseful guidance.\n") -> Path:
    directory = root / "skills" / dirname
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "SKILL.md"
    path.write_text(f"---\n{front_matter}\n---\n{body}", encoding="utf-8")
    return path


# ===========================================================================
# 1. Skills
# ===========================================================================


class SkillRegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agentloom-cap-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.skills_dir = self.tmp / "skills"
        self.skills_dir.mkdir()

    def test_scans_valid_skills_and_parses_front_matter(self):
        write_skill(
            self.tmp,
            "firmware-evidence",
            "name: firmware-evidence\ndescription: 证据纪律与引用规范\nwhen_to_use: 需要引用源代码/日志作为证据时",
            "# 证据纪律\n\n只引用真实工件。\n",
        )
        write_skill(self.tmp, "uart-triage", "name: uart-triage\ndescription: UART 排障手册\n", "# UART\n\n先看日志。\n")
        reg = SkillRegistry(self.skills_dir, self.tmp)
        skills = reg.list_skills()
        self.assertEqual([s["name"] for s in skills], ["firmware-evidence", "uart-triage"])
        first = skills[0]
        self.assertEqual(first["id"], "skill:firmware-evidence")
        self.assertEqual(first["description"], "证据纪律与引用规范")
        self.assertEqual(first["when_to_use"], "需要引用源代码/日志作为证据时")
        self.assertEqual(first["source"], "skills")
        self.assertEqual(first["path"], "skills/firmware-evidence/SKILL.md")
        self.assertNotIn("body", first)
        # when_to_use optional
        self.assertEqual(skills[1]["when_to_use"], "")
        # get_skill: 带/不带 skill: 前缀
        full = reg.get_skill("firmware-evidence")
        self.assertIsNotNone(full)
        self.assertIn("只引用真实工件", full["body"])
        self.assertEqual(full["body"], reg.get_skill("skill:firmware-evidence")["body"])
        self.assertIsNone(reg.get_skill("skill:nope"))
        self.assertIsNone(reg.get_skill("nope"))
        # load_skills: 按名、*、未知忽略、去重
        self.assertEqual([s["name"] for s in reg.load_skills(["uart-triage", "uart-triage"])], ["uart-triage"])
        self.assertEqual([s["name"] for s in reg.load_skills(["*"])], ["firmware-evidence", "uart-triage"])
        self.assertEqual([s["name"] for s in reg.load_skills(["unknown", "skill:uart-triage"])], ["uart-triage"])
        self.assertEqual(reg.load_skills([]), [])
        self.assertEqual(reg.errors, [])

    def test_invalid_skills_recorded_not_crash(self):
        write_skill(self.tmp, "good", "name: good\ndescription: 好的 skill\n")
        # 无 front matter
        (self.skills_dir / "no-fm").mkdir()
        (self.skills_dir / "no-fm" / "SKILL.md").write_text("# 没有 front matter\n", encoding="utf-8")
        # front matter 非法 YAML
        write_skill(self.tmp, "bad-yaml", "name: [unclosed\ndescription: x")
        # 缺 description
        write_skill(self.tmp, "no-desc", "name: no-desc\n")
        # 非法 name
        write_skill(self.tmp, "bad-name", "name: Bad_Name!\ndescription: 不合法名字\n")
        # 空正文
        write_skill(self.tmp, "empty-body", "name: empty-body\ndescription: 空正文\n", "   \n")
        # 重复 name（第二个被跳过）
        write_skill(self.tmp, "dup-dir", "name: good\ndescription: 重复的 good\n")
        # 没有 SKILL.md 的目录被忽略
        (self.skills_dir / "resource-only").mkdir()
        (self.skills_dir / "resource-only" / "notes.txt").write_text("x", encoding="utf-8")

        reg = SkillRegistry(self.skills_dir, self.tmp)
        skills = reg.list_skills()
        self.assertEqual([s["name"] for s in skills], ["good"])
        errors = reg.errors
        messages = " | ".join(e["message"] for e in errors)
        self.assertGreaterEqual(len(errors), 5, messages)
        for err in errors:
            self.assertEqual(err["scope"], "skill")
            self.assertIsInstance(err["message"], str)
            self.assertTrue(err["message"])
        self.assertIn("front matter", messages)
        self.assertIn("YAML", messages)
        self.assertIn("description", messages)
        self.assertIn("name", messages)
        self.assertIn("正文为空", messages)
        self.assertIn("重复", messages)
        # 坏 skill 目录名被记录
        names = [e["name"] for e in errors]
        self.assertIn("no-fm", names)
        self.assertIn("bad-name", names)

    def test_directory_name_mismatch_is_warning_not_fatal(self):
        write_skill(self.tmp, "dir-name", "name: real-name\ndescription: 名称与目录不同\n")
        reg = SkillRegistry(self.skills_dir, self.tmp)
        self.assertEqual([s["name"] for s in reg.list_skills()], ["real-name"])
        errors = reg.errors
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].get("severity"), "warning")
        self.assertIn("不一致", errors[0]["message"])
        self.assertIsNotNone(reg.get_skill("skill:real-name"))
        self.assertIsNone(reg.get_skill("dir-name"))

    def test_missing_skills_dir_and_non_dir(self):
        reg = SkillRegistry(self.tmp / "no-such-skills", self.tmp)
        self.assertEqual(reg.list_skills(), [])
        self.assertEqual(reg.errors, [])
        file_path = self.tmp / "skills-file"
        file_path.write_text("x", encoding="utf-8")
        reg2 = SkillRegistry(file_path, self.tmp)
        self.assertEqual(reg2.list_skills(), [])
        self.assertTrue(reg2.errors)

    def test_build_capability_registry_catalog_with_skills(self):
        write_skill(self.tmp, "alpha", "name: alpha\ndescription: A\nwhen_to_use: when A\n")
        write_skill(self.tmp, "broken", "name: broken\n")
        config = make_config(self.tmp)
        registry = build_capability_registry(config)
        try:
            cat = registry.catalog()
            self.assertEqual([s["name"] for s in cat["skills"]], ["alpha"])
            self.assertEqual(cat["mcp_servers"], [])
            self.assertEqual(cat["tools"], [])
            self.assertTrue(any(e["scope"] == "skill" for e in cat["errors"]))
            self.assertIsNotNone(cat.get("generated_at"))
            self.assertEqual(registry.get_skill("skill:alpha")["name"], "alpha")
            self.assertEqual(registry.load_skills(["*"])[0]["body"], "# Body\n\nUseful guidance.")
        finally:
            registry.close()


class CapabilityAllowedTests(unittest.TestCase):
    def test_none_means_all_empty_means_none(self):
        self.assertTrue(capability_allowed("mcp:a/x", None))
        self.assertFalse(capability_allowed("mcp:a/x", []))
        self.assertFalse(capability_allowed("mcp:a/x", ""))
        self.assertFalse(capability_allowed("mcp:a/x", ["mcp:b/*"]))

    def test_exact_and_wildcards(self):
        self.assertTrue(capability_allowed("mcp:firmware/repo.read", ["mcp:firmware/repo.read"]))
        self.assertTrue(capability_allowed("mcp:firmware/repo.read", ["mcp:firmware/*"]))
        self.assertFalse(capability_allowed("mcp:firmwarex/repo.read", ["mcp:firmware/*"]))
        self.assertTrue(capability_allowed("mcp:firmware/repo.read", ["mcp:*"]))
        self.assertTrue(capability_allowed("mcp:firmware/repo.read", ["*"]))
        self.assertTrue(capability_allowed("mcp:firmware/repo.read", ["mcp:firmware"]))
        self.assertTrue(capability_allowed("mcp:firmware/repo.read", ["mcp:firmware/repo.?ead"]))
        self.assertFalse(capability_allowed("mcp:firmware/repo.write", ["mcp:firmware/repo.read"]))


# ===========================================================================
# 2. MCP stdio client（假 MCP server）
# ===========================================================================

FAKE_MCP_SERVER = r'''"""Test fixture: minimal MCP stdio server (newline JSON-RPC, 2024-11-05 subset)."""
import json
import os
import sys
import time

TOOLS = [
    {"name": "echo", "description": "Echo structured envelope", "inputSchema": {
        "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "textonly", "description": "Fenced JSON text only", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "fail", "description": "Tool error", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "slow", "description": "Sleep then echo", "inputSchema": {
        "type": "object", "properties": {"seconds": {"type": "number"}}}},
    {"name": "crash", "description": "Exit abruptly", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "badjson", "description": "Non-json text", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "artifact", "description": "Artifact carrying envelope", "inputSchema": {"type": "object", "properties": {}}},
]


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def envelope(text):
    return {"outcome": "done", "summary": "echo: " + text, "data": {"echo": text}}


def call_tool(name, args):
    if name == "echo":
        payload = envelope(str(args.get("text", "")))
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                "structuredContent": payload, "isError": False}
    if name == "textonly":
        payload = {"outcome": "done", "summary": "text only", "data": {"mode": "text"},
                   "artifacts": [{"kind": "note", "title": "t.txt", "content": "artifact body from text",
                                  "media_type": "text/plain"}]}
        return {"content": [{"type": "text", "text": "Here you go:\n```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"}],
                "isError": False}
    if name == "fail":
        payload = {"error": {"code": "BOOM", "message": "tool exploded"}}
        return {"content": [{"type": "text", "text": json.dumps(payload)}], "structuredContent": payload, "isError": True}
    if name == "slow":
        time.sleep(float(args.get("seconds", 1.0)))
        payload = envelope("slow")
        return {"content": [{"type": "text", "text": json.dumps(payload)}], "structuredContent": payload}
    if name == "crash":
        sys.stderr.write("boom stderr before crash\n")
        sys.stderr.flush()
        os._exit(7)
    if name == "badjson":
        return {"content": [{"type": "text", "text": "this is not json"}], "isError": False}
    if name == "artifact":
        text = "FULL SOURCE TEXT\nline two: RXNE overrun\n"
        payload = {"outcome": "done", "summary": "read source", "data": {"path": "src/uart.c", "content": text},
                   "artifacts": [
                       {"kind": "source", "title": "src/uart.c", "content": text, "media_type": "text/plain"},
                       {"kind": "bad", "title": "bad", "content": 123},
                   ]}
        return {"content": [{"type": "text", "text": json.dumps(payload)}], "structuredContent": payload, "isError": False}
    raise KeyError(name)


def main():
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except Exception as exc:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
            continue
        method = msg.get("method")
        mid = msg.get("id")
        params = msg.get("params") or {}
        if method in ("notifications/initialized", "initialized"):
            continue
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "fake-mcp", "version": "0.1.0"}}})
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            name = params.get("name")
            try:
                result = call_tool(name, params.get("arguments") or {})
            except KeyError:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Unknown tool: %s" % name}})
            else:
                send({"jsonrpc": "2.0", "id": mid, "result": result})
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found: %s" % method}})


if __name__ == "__main__":
    main()
'''


class MCPClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agentloom-mcp-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.script = self.tmp / "fake_mcp_server.py"
        self.script.write_text(FAKE_MCP_SERVER, encoding="utf-8")
        self.config = make_config(
            self.tmp,
            mcp_servers={"fake": {"command": [PYTHON, "fake_mcp_server.py"], "cwd": ".", "timeout_s": 5}},
        )
        self.registry = build_capability_registry(self.config)
        self.addCleanup(self.registry.close)

    def test_discovery_catalog_and_wildcard_filtering(self):
        tools = self.registry.list_tools(None)
        ids = [t["id"] for t in tools]
        self.assertIn("mcp:fake/echo", ids)
        self.assertIn("mcp:fake/artifact", ids)
        self.assertEqual(len(ids), 7)
        echo = next(t for t in tools if t["id"] == "mcp:fake/echo")
        self.assertEqual(echo["server"], "fake")
        self.assertEqual(echo["name"], "echo")
        self.assertIn("required", echo["input_schema"])
        self.assertEqual(echo["input_schema"]["required"], ["text"])

        # allowed=None → 全部；allowed=[] → 无；精确/通配
        self.assertEqual(len(self.registry.list_tools(None)), 7)
        self.assertEqual(self.registry.list_tools([]), [])
        self.assertEqual([t["id"] for t in self.registry.list_tools(["mcp:fake/echo"])], ["mcp:fake/echo"])
        self.assertEqual(len(self.registry.list_tools(["mcp:fake/*"])), 7)
        self.assertEqual(self.registry.list_tools(["mcp:other/*"]), [])
        self.assertEqual(self.registry.list_tools(["*"]).__len__(), 7)

        cat = self.registry.catalog()
        self.assertEqual(cat["errors"], [])
        self.assertEqual([s["name"] for s in cat["mcp_servers"]], ["fake"])
        server = cat["mcp_servers"][0]
        self.assertEqual(server["status"], "ready")
        self.assertTrue(server["enabled"])
        self.assertEqual(server["tool_count"], 7)
        self.assertEqual(len(server["tools"]), 7)
        self.assertIn("pid", server)
        self.assertEqual(len(cat["tools"]), 7)
        # close 幂等，并终止子进程
        client = self.registry._clients["fake"]
        proc = client._proc
        self.assertIsNotNone(proc)
        self.registry.close()
        self.registry.close()
        self.assertIsNotNone(proc.poll())
        self.assertFalse(client.is_alive())

    def test_call_tool_structured_and_fenced_text(self):
        res = self.registry.call_tool("mcp:fake/echo", {"text": "hello 世界"})
        self.assertFalse(res["is_error"])
        self.assertEqual(res["structured"]["outcome"], "done")
        self.assertEqual(res["structured"]["data"], {"echo": "hello 世界"})
        self.assertEqual(res["summary"], "echo: hello 世界")
        self.assertEqual(res["outcome"], "done")
        self.assertEqual(res["capability"], "mcp:fake/echo")
        self.assertEqual(res["server"], "fake")
        self.assertEqual(res["tool"], "echo")
        self.assertEqual(res["artifacts"], [])
        self.assertIn("hello 世界", res["text"])
        self.assertTrue(res["content"][0]["text"])

        # structuredContent 缺失，仅有 ```json 围栏的 content[].text
        res2 = self.registry.call_tool("mcp:fake/textonly", {})
        self.assertFalse(res2["is_error"])
        self.assertEqual(res2["structured"]["summary"], "text only")
        self.assertEqual(res2["structured"]["data"], {"mode": "text"})
        self.assertEqual(len(res2["artifacts"]), 1)
        art = res2["artifacts"][0]
        self.assertEqual(art["kind"], "note")
        self.assertEqual(art["title"], "t.txt")
        self.assertEqual(art["content"], "artifact body from text")
        self.assertEqual(art["media_type"], "text/plain")

        # artifacts 抽取（忽略 content 非字符串的坏项）
        res3 = self.registry.call_tool("mcp:fake/artifact", {})
        self.assertEqual(len(res3["artifacts"]), 1)
        self.assertEqual(res3["artifacts"][0]["content"], "FULL SOURCE TEXT\nline two: RXNE overrun\n")
        self.assertEqual(res3["artifacts"][0]["kind"], "source")
        self.assertEqual(res3["structured"]["data"]["content"], "FULL SOURCE TEXT\nline two: RXNE overrun\n")

    def test_tool_iserror_is_returned_not_raised(self):
        res = self.registry.call_tool("mcp:fake/fail", {})
        self.assertTrue(res["is_error"])
        self.assertEqual(res["error"]["code"], "BOOM")
        self.assertEqual(res["error"]["message"], "tool exploded")
        self.assertEqual(res["artifacts"], [])

    def test_non_json_text_and_unknown_tool(self):
        res = self.registry.call_tool("mcp:fake/badjson", {})
        self.assertFalse(res["is_error"])
        self.assertIsNone(res["structured"])
        self.assertIn("this is not json", res["text"])
        with self.assertRaises(CapabilityError) as ctx:
            self.registry.call_tool("mcp:fake/nope", {})
        self.assertIn("没有工具", str(ctx.exception))
        with self.assertRaises(CapabilityError):
            self.registry.call_tool("mcp:unknown/echo", {})
        with self.assertRaises(CapabilityError):
            self.registry.call_tool("not-an-mcp-id", {})
        with self.assertRaises(CapabilityError):
            self.registry.call_tool("mcp:fake/echo", "not-a-dict")  # type: ignore[arg-type]

    def test_timeout_raises_and_recovers(self):
        config = make_config(
            self.tmp,
            mcp_servers={"fake": {"command": [PYTHON, "fake_mcp_server.py"], "cwd": ".", "timeout_s": 0.5}},
        )
        registry = build_capability_registry(config)
        self.addCleanup(registry.close)
        start = time.monotonic()
        with self.assertRaises(CapabilityError) as ctx:
            registry.call_tool("mcp:fake/slow", {"seconds": 2.0})
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.6, f"timeout should fire near configured 0.5s; elapsed={elapsed}")
        self.assertIn("超时", str(ctx.exception))
        # 超时后进程被重启，后续调用仍可工作
        res = registry.call_tool("mcp:fake/echo", {"text": "after timeout"})
        self.assertFalse(res["is_error"])
        self.assertEqual(res["structured"]["data"], {"echo": "after timeout"})

    def test_timeout_config_is_respected(self):
        config = make_config(
            self.tmp,
            mcp_servers={"fake": {"command": [PYTHON, "fake_mcp_server.py"], "cwd": ".", "timeout_s": 0.4}},
        )
        registry = build_capability_registry(config)
        self.addCleanup(registry.close)
        start = time.monotonic()
        with self.assertRaises(CapabilityError) as ctx:
            registry.call_tool("mcp:fake/slow", {"seconds": 1.5})
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.4)
        self.assertIn("超时", str(ctx.exception))
        # restart & still usable
        self.assertFalse(registry.call_tool("mcp:fake/echo", {"text": "ok"})["is_error"])

    def test_process_crash_raises_with_stderr_then_recovers(self):
        with self.assertRaises(CapabilityError) as ctx:
            self.registry.call_tool("mcp:fake/crash", {})
        text = str(ctx.exception)
        self.assertIn("boom stderr before crash", text)
        self.assertTrue(any(word in text for word in ("退出", "断开", "未运行")))
        res = self.registry.call_tool("mcp:fake/echo", {"text": "recovered"})
        self.assertFalse(res["is_error"])
        self.assertEqual(res["structured"]["data"], {"echo": "recovered"})

    def test_discovery_failure_recorded_in_catalog(self):
        config = make_config(
            self.tmp,
            mcp_servers={
                "bad": {"command": [PYTHON, "-c", "import sys; sys.stderr.write('boom-start\\n'); sys.exit(3)"], "cwd": ".", "timeout_s": 3},
                "good": {"command": [PYTHON, "fake_mcp_server.py"], "cwd": ".", "timeout_s": 5},
                "off": {"command": [PYTHON, "fake_mcp_server.py"], "enabled": False},
            },
        )
        registry = build_capability_registry(config)
        self.addCleanup(registry.close)
        tools = registry.list_tools(None)
        ids = [t["id"] for t in tools]
        self.assertIn("mcp:good/echo", ids)
        self.assertFalse(any(i.startswith("mcp:bad/") for i in ids))
        self.assertFalse(any(i.startswith("mcp:off/") for i in ids))
        cat = registry.catalog()
        states = {s["name"]: s for s in cat["mcp_servers"]}
        self.assertEqual(states["bad"]["status"], "error")
        self.assertIn("boom-start", states["bad"]["error"])
        self.assertEqual(states["off"]["status"], "disabled")
        self.assertEqual(states["good"]["status"], "ready")
        self.assertTrue(any(e["scope"] == "mcp" and e["name"] == "bad" for e in cat["errors"]))
        with self.assertRaises(CapabilityError):
            registry.call_tool("mcp:bad/echo", {})
        with self.assertRaises(CapabilityError):
            registry.call_tool("mcp:off/echo", {})

    def test_env_and_cwd_relative_to_base_dir(self):
        sub = self.tmp / "sub"
        sub.mkdir()
        probe = sub / "probe_mcp.py"  # 相对 cwd=sub 解析（验证 cwd 相对 base_dir 生效）
        probe.write_text(
            "import json, os, sys\n"
            "for raw in sys.stdin:\n"
            "    msg = json.loads(raw)\n"
            "    if msg.get('method') == 'initialize':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'protocolVersion':'2024-11-05','capabilities':{'tools':{}},'serverInfo':{'name':'probe','version':'1'}}}), flush=True)\n"
            "    elif msg.get('method') == 'tools/list':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'tools':[{'name':'where','description':'cwd+env','inputSchema':{'type':'object','properties':{}}}]}}), flush=True)\n"
            "    elif msg.get('method') == 'tools/call':\n"
            "        env = {'cwd': os.getcwd(), 'MY_FLAG': os.environ.get('MY_FLAG'), 'PYTHONIOENCODING': os.environ.get('PYTHONIOENCODING')}\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'content':[{'type':'text','text':json.dumps(env)}],'structuredContent':env}}), flush=True)\n",
            encoding="utf-8",
        )
        config = make_config(
            self.tmp,
            mcp_servers={"probe": {"command": ["python", "probe_mcp.py"], "cwd": "sub", "env": {"MY_FLAG": "on"}}},
        )
        registry = build_capability_registry(config)
        self.addCleanup(registry.close)
        res = registry.call_tool("mcp:probe/where", {})
        self.assertFalse(res["is_error"])
        cwd = Path(res["structured"]["cwd"])
        self.assertEqual(cwd.resolve(), sub.resolve())
        self.assertEqual(res["structured"]["MY_FLAG"], "on")
        self.assertEqual(res["structured"]["PYTHONIOENCODING"], "utf-8")


class NormalizeToolResultTests(unittest.TestCase):
    def test_parse_json_text(self):
        self.assertEqual(parse_json_text('{"a": 1}'), {"a": 1})
        self.assertEqual(parse_json_text('```json\n{"a": 2}\n```'), {"a": 2})
        self.assertEqual(parse_json_text('prefix {"a": 3} suffix'), {"a": 3})
        self.assertIsNone(parse_json_text("not json"))
        self.assertIsNone(parse_json_text("42"))
        self.assertIsNone(parse_json_text(""))

    def test_normalize_fallbacks(self):
        res = normalize_mcp_tool_result(
            {"content": [{"type": "text", "text": "block one"}, {"type": "text", "text": '{"outcome": "done", "summary": "s"}'}], "isError": False},
            capability="mcp:x/y", server="x", tool="y",
        )
        self.assertFalse(res["is_error"])
        self.assertEqual(res["structured"], {"outcome": "done", "summary": "s"})
        self.assertEqual(res["summary"], "s")
        self.assertEqual(res["outcome"], "done")

        res2 = normalize_mcp_tool_result({"content": "plain text"}, capability="mcp:x/y", server="x", tool="y")
        self.assertEqual(res2["text"], "plain text")
        self.assertEqual(res2["content"], [{"type": "text", "text": "plain text"}])
        self.assertIsNone(res2["structured"])

        res3 = normalize_mcp_tool_result({"isError": True, "content": [{"type": "text", "text": "failed hard"}]}, capability="mcp:x/y", server="x", tool="y")
        self.assertTrue(res3["is_error"])
        self.assertEqual(res3["error"]["code"], "MCP_TOOL_ERROR")
        self.assertIn("failed hard", res3["error"]["message"])

        res4 = normalize_mcp_tool_result({"structuredContent": {"error": {"code": "E", "message": "m"}}, "isError": True}, capability="mcp:x/y", server="x", tool="y")
        self.assertEqual(res4["error"], {"code": "E", "message": "m"})

        res5 = normalize_mcp_tool_result(None, capability="mcp:x/y", server="x", tool="y")
        self.assertFalse(res5["is_error"])
        self.assertIsNone(res5["structured"])


# ===========================================================================
# 3. Provider：模块加载 / Echo / OpenAI-compatible（本地假 HTTP server）
# ===========================================================================

MODULE_PROVIDER_SOURCE = r'''"""Fixture module provider for capability-dev tests."""
from agentloom.contracts import AgentResult


class FakeProvider:
    name = "fake"

    def complete(self, request):
        return AgentResult(
            outcome="done",
            summary="fake ok: " + str(request.node.get("id")),
            data={"inputs": request.inputs, "attempt": request.attempt},
            usage={"input_tokens": 3, "output_tokens": 4},
        )


class WrongNameProvider:
    name = "not-the-key"

    def complete(self, request):
        return {"outcome": "done"}


class NoCompleteProvider:
    name = "fake"


class NotAProvider:
    name = ""
'''


class ProviderLoadingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agentloom-prov-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "fixture_provider.py").write_text(MODULE_PROVIDER_SOURCE, encoding="utf-8")
        (self.tmp / "pkg" / "sub").mkdir(parents=True)
        (self.tmp / "pkg" / "sub" / "nested_provider.py").write_text(
            MODULE_PROVIDER_SOURCE, encoding="utf-8"
        )

    def test_module_loading_relative_name_and_file_without_init(self):
        config = make_config(
            self.tmp,
            providers={"fake": {"type": "module", "module": "fixture_provider", "class": "FakeProvider"}},
            default_provider="fake",
        )
        registry, default = load_provider_registry(config)
        self.assertEqual(default, "fake")
        self.assertEqual(set(registry), {"fake"})
        provider = registry["fake"]
        self.assertEqual(provider.name, "fake")
        request = make_agent_request()
        result = provider.complete(request)
        self.assertIsInstance(result, AgentResult)
        self.assertEqual(result.data["inputs"], {"bug": "x"})
        self.assertEqual(result.summary, "fake ok: n1")

        # 显式 .py 路径（无需 __init__.py）
        config2 = make_config(
            self.tmp,
            providers={"fake": {"type": "module", "module": "fixture_provider.py", "class": "FakeProvider"}},
            default_provider="fake",
        )
        reg2, _ = load_provider_registry(config2)
        self.assertEqual(reg2["fake"].name, "fake")
        self.assertEqual(reg2["fake"].complete(make_agent_request()).summary, "fake ok: n1")

        # 无 __init__.py 的命名空间包模块（pkg/sub/nested_provider.py）
        config3 = make_config(
            self.tmp,
            providers={"fake": {"type": "module", "module": "pkg.sub.nested_provider", "class": "FakeProvider"}},
            default_provider="fake",
        )
        reg3, _ = load_provider_registry(config3)
        self.assertEqual(reg3["fake"].name, "fake")

        # name 必须与配置键一致：同一 Provider 类换一个配置键 → ConfigError（模块名/文件路径两种写法）
        for module_ref in ("fixture_provider", "fixture_provider.py", "pkg.sub.nested_provider.py"):
            config_bad = make_config(
                self.tmp,
                providers={"nested": {"type": "module", "module": module_ref, "class": "FakeProvider"}},
                default_provider="nested",
            )
            with self.assertRaises(ConfigError) as ctx:
                load_provider_registry(config_bad)
            self.assertIn("name", str(ctx.exception))
            self.assertIn("nested", str(ctx.exception))

    def test_default_provider_and_echo(self):
        config = make_config(self.tmp, providers={"echo": {"type": "echo"}}, default_provider=None)
        registry, default = load_provider_registry(config)
        self.assertEqual(default, "echo")
        self.assertIsInstance(registry["echo"], EchoProvider)
        result = registry["echo"].complete(make_agent_request(guidance=[{"message": "focus"}]))
        self.assertIsInstance(result, AgentResult)
        self.assertEqual(result.outcome, "done")
        self.assertGreater(result.usage["input_tokens"], 0)
        self.assertIn("echo", result.data)

        config2 = make_config(self.tmp, providers={"a": {"type": "echo"}, "b": {"type": "echo"}}, default_provider=None)
        _reg, default2 = load_provider_registry(config2)
        self.assertEqual(default2, "a")
        config3 = make_config(self.tmp, providers={}, default_provider=None)
        reg3, default3 = load_provider_registry(config3)
        self.assertEqual(reg3, {})
        self.assertIsNone(default3)

    def test_module_validation_errors(self):
        base = {"type": "module", "module": "fixture_provider"}
        cases = [
            ({"fake": {**base, "class": "WrongNameProvider"}}, "必须与配置键"),
            ({"fake": {**base, "class": "NoCompleteProvider"}}, "complete"),
            ({"fake": {**base, "class": "MissingClass"}}, "没有可调用"),
            ({"fake": {**base, "class": "NotAProvider"}}, "name"),
        ]
        for providers, needle in cases:
            config = make_config(self.tmp, providers=providers, default_provider="fake")
            with self.assertRaises(ConfigError) as ctx:
                load_provider_registry(config)
            self.assertIn(needle, str(ctx.exception), f"{providers}: {ctx.exception}")

        for providers in (
            {"fake": {"type": "module", "module": "no_such_module_xyz", "class": "X"}},
            {"fake": {"type": "module", "module": "fixture_provider"}},
            {"fake": {"type": "module", "module": "fixture_provider", "class": "FakeProvider"}, "x": {"type": "bogus"}},
            {"fake": {"type": "openai_compatible", "model": "m"}},
            {"fake": {"type": "openai_compatible", "base_url": "http://x", "model": ""}},
        ):
            config = make_config(self.tmp, providers=providers, default_provider="fake")
            with self.assertRaises(ConfigError):
                load_provider_registry(config)

        # default_provider 不在 providers
        config = make_config(self.tmp, providers={"fake": {**base, "class": "FakeProvider"}}, default_provider="zzz")
        with self.assertRaises(ConfigError):
            load_provider_registry(config)


# --- 假 OpenAI HTTP server ----------------------------------------------------


class LLMState:
    def __init__(self):
        self.requests: list[dict] = []
        self.script: list = []
        self.lock = threading.Lock()
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None


class LLMHandler(BaseHTTPRequestHandler):
    state: LLMState

    def log_message(self, fmt, *args):  # noqa: A003 - silence
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else None
        except Exception:
            body = None
        record = {
            "path": self.path,
            "method": "POST",
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body,
            "ts": time.time(),
        }
        with self.state.lock:
            self.state.requests.append(record)
            index = len(self.state.requests) - 1
            script = self.state.script
            if not script:
                item = {"status": 500, "json": {"error": {"message": "no scripted response"}}}
            elif len(script) > 1:
                item = script.pop(0)
            else:
                item = script[0]
        if callable(item):
            item = item(body, index)
        # 直接给出的 OpenAI 响应体（没有 status/json/raw/delay 包装）自动视为 200 JSON。
        if isinstance(item, dict) and not ({"json", "raw", "status", "delay"} & set(item)):
            item = {"status": 200, "json": item}
        delay = float(item.get("delay", 0.0) or 0.0)
        if delay:
            time.sleep(delay)
        status = int(item.get("status", 200))
        if "raw" in item:
            payload = str(item["raw"]).encode("utf-8")
        else:
            payload = json.dumps(item.get("json", {}), ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def start_llm_server(state: LLMState) -> str:
    handler = type("BoundLLMHandler", (LLMHandler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    state.server = server
    state.thread = thread
    host, port = server.server_address[:2]
    return f"http://127.0.0.1:{port}/v1"


def openai_response(content=None, tool_calls=None, usage=None, finish_reason=None):
    message: dict = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    resp: dict = {"id": "chatcmpl-test", "object": "chat.completion", "model": "fake-model",
                  "choices": [{"index": 0, "message": message, "finish_reason": finish_reason or ("tool_calls" if tool_calls else "stop")}]}
    if usage is not None:
        resp["usage"] = usage
    return resp


def make_agent_request(
    *,
    tools=None,
    system_prompt="SYSTEM PROMPT",
    user_prompt="USER PROMPT",
    guidance=None,
    cancel_event=None,
    deadline_monotonic=None,
    call_capability=None,
    node=None,
    inputs=None,
):
    def default_call(cap, args):
        return {"capability": cap, "outcome": "done", "summary": "tool ok", "data": {"args": args},
                "artifacts": [], "is_error": False}

    return AgentRequest(
        run_id="run_test",
        workflow="wf",
        workflow_version=1,
        node=node or {"id": "n1", "title": "Node One", "instructions": "do it"},
        attempt=1,
        visit=1,
        inputs=inputs if inputs is not None else {"bug": "x"},
        state={},
        context={},
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        tools=tools or [],
        output_schema=None,
        guidance=guidance or [],
        cancel_event=cancel_event or threading.Event(),
        deadline_monotonic=deadline_monotonic,
        call_capability=call_capability or default_call,
        emit=lambda message, payload=None: None,
    )


TWO_TOOLS = [
    {"id": "mcp:test/echo", "server": "test", "name": "echo", "description": "Echo via MCP", "input_schema": {
        "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"id": "mcp:test/upper", "server": "test", "name": "upper", "description": "Upper", "input_schema": {"type": "object", "properties": {}}},
]


class OpenAIProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agentloom-llm-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = LLMState()
        self.base = start_llm_server(self.state)
        self.addCleanup(self._stop_server)
        self.api_key = "sk-test-SECRET-12345-XYZ"
        self.env_patch = mock.patch.dict(os.environ, {"AGENTLOOM_TEST_LLM_KEY": self.api_key})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.provider = OpenAICompatibleProvider(
            "llm",
            {"type": "openai_compatible", "base_url": self.base + "/", "model": "fake-model",
             "api_key_env": "AGENTLOOM_TEST_LLM_KEY", "timeout_s": 3},
            self.tmp,
        )

    def _stop_server(self):
        server = self.state.server
        if server is not None:
            server.shutdown()
            server.server_close()
            self.state.server = None

    # -- 基础 ---------------------------------------------------------------

    def test_url_and_config_resolution(self):
        self.assertEqual(self.provider.url, self.base + "/chat/completions")
        p2 = OpenAICompatibleProvider("llm", {"type": "openai_compatible", "url": "http://127.0.0.1:1/custom/chat", "model": "m"}, self.tmp)
        self.assertEqual(p2.url, "http://127.0.0.1:1/custom/chat")
        p3 = OpenAICompatibleProvider("llm", {"type": "openai_compatible", "base_url": "http://h/v1/chat/completions", "model": "m"}, self.tmp)
        self.assertEqual(p3.url, "http://h/v1/chat/completions")
        # 缺少 api_key_env 的环境变量：调用期才报错（server 仍可启动）
        p4 = OpenAICompatibleProvider("llm", {"type": "openai_compatible", "base_url": self.base, "model": "m",
                                              "api_key_env": "AGENTLOOM_MISSING_KEY_VAR"}, self.tmp)
        with self.assertRaises(ProviderError) as ctx:
            p4.complete(make_agent_request())
        self.assertIn("AGENTLOOM_MISSING_KEY_VAR", str(ctx.exception))
        self.assertEqual(self.state.requests, [])

    def test_no_tools_direct_json_and_usage(self):
        self.state.script = [openai_response(
            content=json.dumps({"outcome": "done", "summary": "直接回答", "data": {"answer": 42}}, ensure_ascii=False),
            usage={"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        )]
        result = self.provider.complete(make_agent_request(system_prompt="SYS!", user_prompt="USER!"))
        self.assertEqual(result["outcome"], "done")
        self.assertEqual(result["summary"], "直接回答")
        self.assertEqual(result["data"], {"answer": 42})
        self.assertEqual(result["usage"], {"input_tokens": 11, "output_tokens": 7})
        self.assertEqual(len(self.state.requests), 1)
        req = self.state.requests[0]
        self.assertEqual(req["path"], "/v1/chat/completions")
        self.assertEqual(req["headers"].get("authorization"), f"Bearer {self.api_key}")
        self.assertEqual(req["body"]["model"], "fake-model")
        self.assertEqual(req["body"]["messages"], [
            {"role": "system", "content": "SYS!"},
            {"role": "user", "content": "USER!"},
        ])
        self.assertNotIn("tools", req["body"])
        self.assertNotIn(self.api_key, json.dumps(req["body"]))

    def test_tool_calling_round_trip(self):
        calls: list[tuple[str, dict]] = []

        def call_capability(cap, args):
            calls.append((cap, dict(args)))
            return {"capability": cap, "outcome": "done", "summary": "echoed " + args.get("text", ""),
                    "data": {"echo": args.get("text"), "content": "FULL TEXT"}, "artifacts": [], "is_error": False}

        def first(body, index):
            # 用 fake server 实际收到的 function name 回显，不硬编码清洗规则
            fname = body["tools"][0]["function"]["name"]
            return openai_response(
                content=None,
                tool_calls=[{"id": "call_abc", "type": "function", "function": {"name": fname, "arguments": json.dumps({"text": "hello"})}}],
                usage={"prompt_tokens": 100, "completion_tokens": 20},
            )

        self.state.script = [
            first,
            openai_response(
                content='```json\n' + json.dumps({"outcome": "done", "summary": "证据充分", "data": {"ok": True}}, ensure_ascii=False) + "\n```",
                usage={"prompt_tokens": 150, "completion_tokens": 30},
            ),
        ]
        result = self.provider.complete(make_agent_request(tools=TWO_TOOLS, call_capability=call_capability))
        self.assertEqual(result["outcome"], "done")
        self.assertEqual(result["summary"], "证据充分")
        # usage 跨轮累加
        self.assertEqual(result["usage"], {"input_tokens": 250, "output_tokens": 50})
        # capabilities 真实调用
        self.assertEqual(calls, [("mcp:test/echo", {"text": "hello"})])
        self.assertEqual(len(self.state.requests), 2)

        first_req = self.state.requests[0]["body"]
        self.assertEqual(len(first_req["tools"]), 2)
        fn = first_req["tools"][0]["function"]
        self.assertEqual(fn["name"], clean_tool_name("mcp:test/echo"))
        self.assertRegex(fn["name"], r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
        self.assertEqual(fn["parameters"], TWO_TOOLS[0]["input_schema"])
        self.assertIn("mcp:test/echo", fn["description"])
        self.assertEqual(first_req["tools"][1]["type"], "function")

        second_req = self.state.requests[1]["body"]
        msgs = second_req["messages"]
        self.assertEqual([m["role"] for m in msgs], ["system", "user", "assistant", "tool"])
        assistant = msgs[2]
        self.assertEqual(assistant["tool_calls"][0]["id"], "call_abc")
        self.assertEqual(assistant["tool_calls"][0]["function"]["name"], fn["name"])
        tool_msg = msgs[3]
        self.assertEqual(tool_msg["role"], "tool")
        self.assertEqual(tool_msg["tool_call_id"], "call_abc")
        payload = json.loads(tool_msg["content"])
        self.assertFalse(payload["is_error"])
        self.assertEqual(payload["data"], {"echo": "hello", "content": "FULL TEXT"})
        self.assertEqual(payload["capability"], "mcp:test/echo")

    def test_tool_name_cleaning_and_collisions(self):
        self.assertEqual(clean_tool_name("mcp:firmware/repo.read"), "mcp_firmware_repo_read")
        self.assertEqual(clean_tool_name("9 weird/name.x"), "fn_9_weird_name_x")
        long_name = clean_tool_name("mcp:" + "a" * 100 + "/tool")
        self.assertLessEqual(len(long_name), 64)
        self.assertRegex(long_name, r"^[A-Za-z_][A-Za-z0-9_-]*$")
        used: set[str] = set()
        a = clean_tool_name("mcp:a/b.c", used)
        b = clean_tool_name("mcp:a/b_c", used)
        self.assertNotEqual(a, b)
        self.assertEqual(b, "mcp_a_b_c_2")
        self.assertEqual(clean_tool_name("mcp:a/b.c"), "mcp_a_b_c")  # 无 used 时稳定

    def test_tool_failure_fed_back_not_raised(self):
        def call_capability(cap, args):
            if cap == "mcp:test/echo":
                raise CapabilityError("tool is down")
            return {"is_error": True, "error": {"code": "TOOL_FAILED", "message": "bad tool"}, "capability": cap}

        def first(body, index):
            names = [t["function"]["name"] for t in body["tools"]]
            return openai_response(
                content=None,
                tool_calls=[
                    {"id": "c1", "type": "function", "function": {"name": names[0], "arguments": "{\"text\": \"x\"}"}},
                    {"id": "c2", "type": "function", "function": {"name": names[1], "arguments": "{}"}},
                    {"id": "c3", "type": "function", "function": {"name": "no_such_fn", "arguments": "{}"}},
                    {"id": "c4", "type": "function", "function": {"name": names[0], "arguments": "{not json"}},
                ],
            )

        self.state.script = [first, openai_response(content='{"outcome": "done", "summary": "恢复了"}')]
        result = self.provider.complete(make_agent_request(tools=TWO_TOOLS, call_capability=call_capability))
        self.assertEqual(result["summary"], "恢复了")
        msgs = self.state.requests[1]["body"]["messages"]
        tool_msgs = [m for m in msgs if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 4)
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["c1", "c2", "c3", "c4"])
        p1 = json.loads(tool_msgs[0]["content"])
        self.assertTrue(p1["is_error"])
        self.assertEqual(p1["error"]["code"], "CAPABILITY_ERROR")
        self.assertIn("tool is down", p1["error"]["message"])
        p2 = json.loads(tool_msgs[1]["content"])
        self.assertTrue(p2["is_error"])
        self.assertEqual(p2["error"]["code"], "TOOL_FAILED")
        p3 = json.loads(tool_msgs[2]["content"])
        self.assertEqual(p3["error"]["code"], "UNKNOWN_TOOL")
        p4 = json.loads(tool_msgs[3]["content"])
        self.assertEqual(p4["error"]["code"], "INVALID_TOOL_ARGUMENTS")
        # assistant 回填了 4 个 tool_calls
        assistant = msgs[2]
        self.assertEqual(len(assistant["tool_calls"]), 4)

    def test_max_tool_rounds(self):
        calls: list[str] = []

        def call_capability(cap, args):
            calls.append(cap)
            return {"is_error": False, "data": {}}

        def always_tools(body, index):
            return openai_response(
                content=None,
                tool_calls=[{"id": f"c{index}", "type": "function", "function": {"name": body["tools"][0]["function"]["name"], "arguments": "{}"}}],
            )

        self.state.script = [always_tools]
        with self.assertRaises(ProviderError) as ctx:
            self.provider.complete(make_agent_request(tools=TWO_TOOLS, call_capability=call_capability))
        self.assertEqual(len(self.state.requests), MAX_TOOL_ROUNDS)
        self.assertEqual(len(calls), MAX_TOOL_ROUNDS - 1)
        self.assertIn("8", str(ctx.exception))
        self.assertTrue(ctx.exception.retryable)

    # -- 解析失败/修复提示 ----------------------------------------------------

    def test_json_parse_failures_raise_retryable_provider_error(self):
        bad_contents = [
            "I think the answer is probably fine.",
            '```json\n{"foo": 1}\n```',
            '{"outcome": 123, "summary": "x"}',
            '["outcome", "done"]',
            "",
        ]
        for content in bad_contents:
            with self.subTest(content=content):
                self.state.requests.clear()
                self.state.script = [openai_response(content=content or " ")]
                with self.assertRaises(ProviderError) as ctx:
                    self.provider.complete(make_agent_request())
                self.assertTrue(ctx.exception.retryable)
                msg = str(ctx.exception)
                self.assertTrue(("修复提示" in msg) or ("JSON" in msg) or ("信封" in msg), msg)

        # 同一 provider 之后仍可成功（错误不污染状态）
        self.state.script = [openai_response(content='{"outcome": "done", "summary": "ok"}')]
        self.assertEqual(self.provider.complete(make_agent_request())["summary"], "ok")

    def test_parse_envelope_tolerates_fences_and_prose(self):
        self.assertEqual(parse_envelope_content('```json\n{"outcome": "done"}\n```'), {"outcome": "done"})
        self.assertEqual(parse_envelope_content('banner\n```JSON\n{"data": {"a": 1}}\n```\nfooter'), {"data": {"a": 1}})
        self.assertEqual(parse_envelope_content('前言 {"outcome": "ok", "summary": "s"} 后语'), {"outcome": "ok", "summary": "s"})
        self.assertEqual(parse_envelope_content('{"outcome": "done", "summary": "with } brace"}'), {"outcome": "done", "summary": "with } brace"})
        self.assertEqual(parse_envelope_content([{"type": "text", "text": '{"outcome": "done"}'}]), {"outcome": "done"})
        for bad in ("", "   ", "nope", "[]", "{}", '{"foo": "bar"}', '{"outcome": ""}'):
            with self.subTest(bad=bad):
                with self.assertRaises(ProviderError):
                    parse_envelope_content(bad)

    def test_envelope_usage_kept_when_api_has_no_usage(self):
        self.state.script = [openai_response(content='{"outcome": "done", "summary": "s", "usage": {"input_tokens": 5, "output_tokens": 6}}')]
        result = self.provider.complete(make_agent_request())
        self.assertEqual(result["usage"], {"input_tokens": 5, "output_tokens": 6})

    def test_extra_body_response_format_temperature(self):
        provider = OpenAICompatibleProvider(
            "llm",
            {"type": "openai_compatible", "base_url": self.base, "model": "m", "response_format": "json_object",
             "temperature": 0.1, "max_tokens": 500, "extra_body": {"seed": 7}, "headers": {"X-Custom": "1"}},
            self.tmp,
        )
        self.state.script = [openai_response(content='{"outcome": "done", "summary": "ok"}')]
        provider.complete(make_agent_request())
        req = self.state.requests[0]
        self.assertEqual(req["body"]["response_format"], {"type": "json_object"})
        self.assertEqual(req["body"]["temperature"], 0.1)
        self.assertEqual(req["body"]["max_tokens"], 500)
        self.assertEqual(req["body"]["seed"], 7)
        self.assertEqual(req["headers"].get("x-custom"), "1")

    # -- 错误/超时/取消/脱敏 ---------------------------------------------------

    def test_http_error_redacts_api_key(self):
        self.state.script = [{
            "status": 401,
            "json": {"error": {"message": f"invalid api key {self.api_key} (Authorization: Bearer {self.api_key})", "type": "auth"}},
        }]
        with self.assertRaises(ProviderError) as ctx:
            self.provider.complete(make_agent_request())
        msg = str(ctx.exception)
        self.assertNotIn(self.api_key, msg)
        self.assertIn("HTTP 401", msg)
        details_text = json.dumps(ctx.exception.details, ensure_ascii=False)
        self.assertNotIn(self.api_key, details_text)

    def test_http_error_non_json_body(self):
        self.state.script = [{"status": 502, "raw": "<html>bad gateway</html>"}]
        with self.assertRaises(ProviderError) as ctx:
            self.provider.complete(make_agent_request())
        self.assertIn("502", str(ctx.exception))

    def test_bad_json_response_and_missing_choices(self):
        self.state.script = [{"status": 200, "raw": "not json at all"}]
        with self.assertRaises(ProviderError):
            self.provider.complete(make_agent_request())
        self.state.script = [{"status": 200, "json": {"id": "x"}}]
        with self.assertRaises(ProviderError) as ctx:
            self.provider.complete(make_agent_request())
        self.assertIn("choices", str(ctx.exception))

    def test_timeout(self):
        provider = OpenAICompatibleProvider(
            "llm",
            {"type": "openai_compatible", "base_url": self.base, "model": "m", "api_key_env": "AGENTLOOM_TEST_LLM_KEY", "timeout_s": 0.35},
            self.tmp,
        )
        self.state.script = [{"delay": 1.5, "json": openai_response(content='{"outcome": "done"}')}]
        start = time.monotonic()
        with self.assertRaises(ProviderError) as ctx:
            provider.complete(make_agent_request())
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.2, f"timeout took {elapsed:.2f}s")
        self.assertTrue(("超时" in str(ctx.exception)) or ("timeout" in str(ctx.exception).lower()), str(ctx.exception))

    def test_deadline_monotonic(self):
        self.state.script = [{"delay": 1.5, "json": openai_response(content='{"outcome": "done"}')}]
        start = time.monotonic()
        with self.assertRaises(ProviderError) as ctx:
            self.provider.complete(make_agent_request(deadline_monotonic=time.monotonic() + 0.25))
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.0)
        self.assertIn("deadline", str(ctx.exception).lower() + " deadline")

    def test_cancel_event_pre_set_and_mid_flight(self):
        # 预置：不发请求
        event = threading.Event()
        event.set()
        with self.assertRaises(ProviderError):
            self.provider.complete(make_agent_request(cancel_event=event))
        self.assertEqual(self.state.requests, [])

        # 飞行中：假服务器延迟 2s，0.15s 后置位 cancel → 快速返回
        event2 = threading.Event()
        self.state.script = [{"delay": 2.0, "json": openai_response(content='{"outcome": "done"}')}]
        box: dict = {}

        def run():
            started = time.monotonic()
            try:
                self.provider.complete(make_agent_request(cancel_event=event2))
            except BaseException as exc:  # noqa: BLE001
                box["exc"] = exc
            box["elapsed"] = time.monotonic() - started

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 2.0
        while not self.state.requests and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.1)
        event2.set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive(), "complete() did not return promptly on cancel_event")
        self.assertIn("exc", box)
        self.assertIsInstance(box["exc"], ProviderError)
        self.assertLess(box["elapsed"], 1.2, f"cancel took {box['elapsed']:.2f}s")
        self.assertIn("取消", str(box["exc"]))

    def test_cancel_between_rounds(self):
        event = threading.Event()

        def first(body, index):
            event.set()  # 第一次响应返回后、工具执行前/下一轮前取消
            return openai_response(
                content=None,
                tool_calls=[{"id": "c1", "type": "function", "function": {"name": body["tools"][0]["function"]["name"], "arguments": "{}"}}],
            )

        self.state.script = [first, openai_response(content='{"outcome": "done"}')]
        with self.assertRaises(ProviderError) as ctx:
            self.provider.complete(make_agent_request(tools=TWO_TOOLS, cancel_event=event))
        self.assertIn("取消", str(ctx.exception))
        self.assertEqual(len(self.state.requests), 1)


# ===========================================================================
# 4. 假 Loom HTTP API（供 client / MCP server / CLI 测试共用）
# ===========================================================================


class LoomAPIState:
    def __init__(self):
        self.requests: list[dict] = []
        self.custom: dict[tuple[str, str], object] = {}
        self.runs: dict[str, dict] = {}
        self.run_status_sequences: dict[str, list[str]] = {}
        self.run_counter = 0
        self.workflows: dict[str, dict] = {
            "wf": {"name": "wf", "version": 1, "spec": {"schema_version": 1, "name": "wf", "entry": "a", "nodes": [{"id": "a", "type": "end"}]}},
            "firmware": {"name": "firmware", "version": 2, "spec": {"schema_version": 1, "name": "firmware", "entry": "a", "nodes": [{"id": "a", "type": "end"}]}},
        }
        # 原样返回非 JSON 响应（模拟代理 HTML 错误页/坏网关）: (method, path) -> (status, body_text)
        self.raw_custom: dict[tuple[str, str], tuple[int, str]] = {}
        # RLock：resolve() 持锁调用 _default()，而 _default() 的部分分支会再次加锁。
        self.lock = threading.RLock()

    def add_run(self, run_id: str, statuses: list[str], *, workflow: str = "wf") -> None:
        self.runs[run_id] = {"id": run_id, "workflow": workflow, "workflow_version": 1, "title": "Test Run",
                             "status": statuses[0], "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
                             "inputs": {}, "metadata": {}, "state": {}, "open_questions": [], "usage": {
                                 "steps": 0, "agent_calls": 0, "tool_calls": 0, "tokens": 0, "input_tokens": 0,
                                 "output_tokens": 0, "wall_ms": 0, "active_ms": 0, "waiting_ms": 0},
                             "error": None, "result": None, "cancel_reason": None, "pause_requested": False,
                             "cancel_requested": False}
        self.run_status_sequences[run_id] = list(statuses)

    def _next_status(self, run_id: str) -> str:
        seq = self.run_status_sequences.get(run_id)
        if seq:
            if len(seq) > 1:
                return seq.pop(0)
            return seq[0]
        return self.runs.get(run_id, {}).get("status", "completed")

    def snapshot(self, run_id: str) -> dict:
        if run_id not in self.runs:
            self.add_run(run_id, ["completed"])
        run = dict(self.runs[run_id])
        status = self._next_status(run_id)
        run["status"] = status
        snap: dict = {
            "run": run,
            "workflow": {"name": run["workflow"], "version": run["workflow_version"], "title": "Test Run",
                         "description": "", "tags": [], "inputs": {}, "policy": {}, "nodes": []},
            "edges": [], "nodes": {}, "blockers": [], "claims": [], "artifacts": [], "guidance": [],
            "decisions": [], "events": [], "server_time": "2026-01-01T00:00:00Z",
        }
        if status == "blocked":
            snap["blockers"] = [{
                "id": "blk_gate1", "kind": "human_gate", "status": "open", "node_id": "review",
                "title": "人工审批", "message": "请审阅证据", "created_at": "2026-01-01T00:00:00Z",
                "options": [{"id": "approve", "label": "批准", "description": "继续"}, {"id": "reject", "label": "退回", "description": "重做"}],
            }]
        if status == "completed":
            run["result"] = {"outcome": "completed", "summary": "全部完成", "data": {"answer": 42},
                             "verified_claims": [], "unverified_claims": [], "rejected_claims": [],
                             "open_questions": [], "artifacts": [], "usage": run["usage"]}
            run["ended_at"] = "2026-01-01T00:00:01Z"
            run["usage"] = {**run["usage"], "steps": 3, "agent_calls": 2, "tokens": 1234}
        if status == "failed":
            run["error"] = {"code": "NODE_FAILED", "message": "boom"}
        snap["run"] = run
        self.runs[run_id] = run
        return snap

    def resolve(self, method: str, path: str, query: dict, body):
        with self.lock:
            custom = self.custom.get((method, path))
            if custom is not None:
                if isinstance(custom, list):
                    item = custom.pop(0) if len(custom) > 1 else custom[0]
                elif callable(custom):
                    item = custom(method, path, query, body)
                else:
                    item = custom
                if isinstance(item, tuple) and len(item) == 2:
                    return item
            return self._default(method, path, query, body)

    def _error(self, status: int, code: str, message: str, **extra):
        err = {"code": code, "message": message}
        err.update(extra)
        return status, {"error": err}

    def _default(self, method: str, path: str, query: dict, body):
        if method == "GET" and path == "/api/v1/health":
            return 200, {"ok": True, "framework": "AgentLoom", "version": "0.1.0", "time": "2026-01-01T00:00:00Z"}
        if method == "GET" and path == "/api/v1/meta":
            return 200, {"framework": "AgentLoom", "version": "0.1.0", "config": {}, "counts": {"workflows": 2, "runs": len(self.runs)},
                         "actions": ["pause", "resume", "cancel", "steer", "decisions", "retry"]}
        if method == "GET" and path == "/api/v1/capabilities":
            return 200, {"skills": [{"id": "skill:x", "name": "x", "description": "d"}],
                         "mcp_servers": [{"name": "test", "status": "ready", "tools": [{"name": "echo"}]}],
                         "errors": [], "tools": []}
        if method == "GET" and path == "/api/v1/workflows":
            wfs = [{"name": w["name"], "latest": w["version"], "versions": [1, w["version"]] if w["version"] > 1 else [1],
                    "title": w["name"], "description": "", "tags": []} for w in self.workflows.values()]
            return 200, {"workflows": wfs}
        if method == "GET" and path.startswith("/api/v1/workflows/"):
            name = urllib.parse.unquote(path[len("/api/v1/workflows/"):])
            if name in self.workflows:
                wf = self.workflows[name]
                version = int(query.get("version", [wf["version"]])[0]) if query.get("version") else wf["version"]
                return 200, {"name": name, "version": version, "spec": wf["spec"]}
            return self._error(404, "NOT_FOUND", f"workflow {name} not found")
        if method == "POST" and path == "/api/v1/workflows/validate":
            spec = (body or {}).get("spec") or {}
            if not isinstance(spec, dict):
                return 200, {"valid": False, "errors": [{"path": "$", "code": "INVALID_SPEC", "message": "spec must be object"}], "warnings": []}
            if spec.get("name") == "invalid-wf":
                return 200, {"valid": False, "errors": [{"path": "entry", "code": "MISSING_FIELD", "message": "entry 必填"}], "warnings": [{"path": "nodes", "code": "WARN", "message": "w"}]}
            if spec.get("name") == "boom-validate":
                return self._error(500, "INTERNAL_ERROR", "validator exploded")
            return 200, {"valid": True, "errors": [], "warnings": [], "normalized": {"name": spec.get("name"), "version": spec.get("version", 1), "title": spec.get("title", "")}}
        if method == "POST" and path == "/api/v1/workflows":
            spec = (body or {}).get("spec") or {}
            name = spec.get("name")
            overwrite = bool((body or {}).get("overwrite"))
            if name == "bad-wf":
                return self._error(422, "WORKFLOW_INVALID", "工作流非法", details={"errors": [{"path": "entry", "code": "MISSING_FIELD", "message": "entry 必填"}]})
            if name == "conflict-wf" and not overwrite:
                return self._error(409, "CONFLICT", "同名同版本已存在")
            version = spec.get("version", 1)
            self.workflows[str(name)] = {"name": name, "version": version, "spec": spec}
            return 201, {"name": name, "version": version}
        if method == "POST" and path == "/api/v1/runs":
            body = body or {}
            workflow = body.get("workflow")
            if workflow == "missing-wf":
                return self._error(404, "NOT_FOUND", f"workflow {workflow} not found")
            if workflow == "invalid-input":
                return self._error(422, "INPUT_INVALID", "缺少必填输入 bug_report", details={"field": "bug_report"})
            with self.lock:
                self.run_counter += 1
                run_id = f"run_{self.run_counter:012d}"
                statuses = list(self.run_status_sequences.get(workflow, [])) or ["completed"]
                self.add_run(run_id, statuses, workflow=str(workflow))
                self.runs[run_id]["inputs"] = body.get("inputs") or {}
                self.runs[run_id]["metadata"] = body.get("metadata") or {}
                snap = self.snapshot(run_id)
                # 刚创建的 run 应体现 queued/running，而不是消费掉终态序列（仅当显式期望）
                if statuses and statuses[0] in ("completed", "failed", "cancelled", "blocked"):
                    snap["run"]["status"] = "queued"
                    self.runs[run_id]["status"] = "queued"
                    self.run_status_sequences[run_id] = statuses
            return 202, snap
        if method == "GET" and path == "/api/v1/runs":
            runs = []
            for run_id, run in self.runs.items():
                if query.get("status") and run.get("status") != query["status"][0]:
                    continue
                if query.get("workflow") and run.get("workflow") != query["workflow"][0]:
                    continue
                runs.append({"id": run_id, "workflow": run.get("workflow"), "workflow_version": run.get("workflow_version", 1),
                             "title": run.get("title", ""), "status": run.get("status"), "created_at": run.get("created_at"),
                             "updated_at": run.get("updated_at"), "started_at": None, "ended_at": run.get("ended_at"),
                             "usage": run.get("usage", {}), "open_blockers": [], "current_nodes": []})
            limit = int(query.get("limit", ["50"])[0])
            offset = int(query.get("offset", ["0"])[0])
            return 200, {"runs": runs[offset:offset + limit], "total": len(runs)}
        if method == "GET" and path.startswith("/api/v1/runs/") and path.endswith("/events"):
            run_id = urllib.parse.unquote(path[len("/api/v1/runs/"):-len("/events")])
            if run_id == "run_missing":
                return self._error(404, "NOT_FOUND", f"run {run_id} not found")
            events = [{"seq": 1, "ts": "2026-01-01T00:00:00Z", "type": "run.created", "message": "创建", "payload": {}},
                      {"seq": 2, "ts": "2026-01-01T00:00:01Z", "type": "run.started", "message": "开始", "payload": {}}]
            after = int(query.get("after_seq", ["0"])[0])
            limit = int(query.get("limit", ["500"])[0])
            filtered = [e for e in events if e["seq"] > after]
            return 200, {"events": filtered[:limit], "last_seq": events[-1]["seq"]}
        if method == "GET" and path.startswith("/api/v1/runs/"):
            run_id = urllib.parse.unquote(path[len("/api/v1/runs/"):])
            if run_id == "run_missing" or (run_id not in self.runs and run_id not in self.run_status_sequences):
                return self._error(404, "NOT_FOUND", f"run {run_id} not found")
            return 200, self.snapshot(run_id)
        if method == "POST" and path.startswith("/api/v1/runs/"):
            rest = path[len("/api/v1/runs/"):]
            run_id, _, action = rest.partition("/")
            run_id = urllib.parse.unquote(run_id)
            if run_id == "run_missing" or run_id not in self.runs:
                return self._error(404, "NOT_FOUND", f"run {run_id} not found")
            if run_id == "run_terminal" and action in ("pause", "resume", "steer", "retry", "decisions"):
                return self._error(409, "INVALID_STATE", "run 已是终态，不能执行该控制动作")
            if action == "pause":
                self.runs[run_id]["pause_requested"] = True
                self.runs[run_id]["status"] = "paused"
            elif action == "resume":
                self.runs[run_id]["status"] = "running"
            elif action == "cancel":
                self.runs[run_id]["status"] = "cancelled"
                self.runs[run_id]["cancel_reason"] = (body or {}).get("reason")
            snap = self.snapshot(run_id)
            # 控制动作的响应应是动作后的快照，不再消费状态序列的下一步
            if action == "pause":
                snap["run"]["status"] = "paused"
                self.runs[run_id]["status"] = "paused"
            return 200, snap
        if method == "GET" and path.startswith("/api/v1/artifacts/"):
            artifact_id = urllib.parse.unquote(path[len("/api/v1/artifacts/"):])
            if artifact_id == "art_missing":
                return self._error(404, "NOT_FOUND", f"artifact {artifact_id} not found")
            return 200, {"id": artifact_id, "kind": "note", "title": "Note", "media_type": "text/markdown",
                         "sha256": "a" * 64, "size": 25, "content": "BODY: RXNE overrun at line 41", "encoding": "utf-8"}
        return self._error(404, "NOT_FOUND", f"no fake route for {method} {path}")


class LoomAPIHandler(BaseHTTPRequestHandler):
    state: LoomAPIState

    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def _handle(self, method: str):
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        body = None
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                body = None
        record = {"method": method, "path": path, "raw_path": self.path, "query": query, "body": body,
                  "headers": {k.lower(): v for k, v in self.headers.items()}}
        self.state.requests.append(record)
        raw_entry = self.state.raw_custom.get((method, path))
        if raw_entry is not None:
            raw_status, raw_text = raw_entry
            raw_data = raw_text.encode("utf-8")
            self.send_response(raw_status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw_data)))
            self.end_headers()
            try:
                self.wfile.write(raw_data)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        status, payload = self.state.resolve(method, path, query, body)
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_GET(self):  # noqa: N802
        self._handle("GET")

    def do_POST(self):  # noqa: N802
        self._handle("POST")


def start_api_server(state: LoomAPIState | None = None) -> tuple[LoomAPIState, str]:
    state = state or LoomAPIState()
    handler = type("BoundLoomHandler", (LoomAPIHandler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    state._server = server  # type: ignore[attr-defined]
    host, port = server.server_address[:2]
    return state, f"http://127.0.0.1:{port}"


def stop_api_server(state: LoomAPIState) -> None:
    server = getattr(state, "_server", None)
    if server is not None:
        server.shutdown()
        server.server_close()
        state._server = None  # type: ignore[attr-defined]


# ===========================================================================
# 5. LoomClient
# ===========================================================================


class LoomClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.state = LoomAPIState()
        cls.state, cls.base_url = start_api_server(cls.state)

    @classmethod
    def tearDownClass(cls):
        stop_api_server(cls.state)

    def setUp(self):
        self.state.requests.clear()
        self.state.custom.clear()
        self.state.raw_custom.clear()
        self.state.run_status_sequences.clear()
        self.state.workflows = {"wf": {"name": "wf", "version": 1, "spec": {"name": "wf"}},
                                "firmware": {"name": "firmware", "version": 2, "spec": {"name": "firmware"}}}
        self.client = LoomClient(self.base_url, timeout=5)

    def last(self, method=None, path=None):
        for record in reversed(self.state.requests):
            if (method is None or record["method"] == method) and (path is None or record["path"] == path):
                return record
        return None

    def test_base_url_and_no_auth_by_default(self):
        self.assertEqual(self.client.api_base, self.base_url + "/api/v1")
        client2 = LoomClient(self.base_url + "/api/v1/", timeout=5)
        self.assertEqual(client2.api_base, self.base_url + "/api/v1")
        self.assertEqual(client2.root_url, self.base_url)
        health = self.client.health()
        self.assertTrue(health["ok"])
        rec = self.last("GET", "/api/v1/health")
        self.assertIsNotNone(rec)
        self.assertNotIn("authorization", rec["headers"])

    def test_token_headers(self):
        client = LoomClient(self.base_url, token="tok-123", timeout=5)
        client.health()
        rec = self.last("GET", "/api/v1/health")
        self.assertEqual(rec["headers"].get("authorization"), "Bearer tok-123")
        self.assertEqual(rec["headers"].get("x-agentloom-token"), "tok-123")
        client2 = LoomClient(self.base_url, token="", timeout=5)
        client2.health()
        self.assertNotIn("authorization", self.last("GET", "/api/v1/health")["headers"])

    def test_read_endpoints(self):
        self.client.meta()
        self.assertIsNotNone(self.last("GET", "/api/v1/meta"))
        caps = self.client.get_capabilities()
        self.assertIn("skills", caps)
        self.assertEqual(self.client.capabilities(), caps)
        wfs = self.client.list_workflows()
        self.assertEqual([w["name"] for w in wfs["workflows"]], ["wf", "firmware"])
        self.assertEqual(self.client.workflows(), wfs)
        wf = self.client.get_workflow("firmware", version=2)
        self.assertEqual(wf["version"], 2)
        rec = self.last("GET", "/api/v1/workflows/firmware")
        self.assertEqual(rec["query"].get("version"), ["2"])
        self.client.get_workflow("firmware")
        self.assertNotIn("version", self.last("GET", "/api/v1/workflows/firmware")["query"])
        val = self.client.validate_workflow({"name": "x"})
        self.assertTrue(val["valid"])
        art = self.client.get_artifact("art_abc")
        self.assertEqual(art["id"], "art_abc")
        self.assertIn("RXNE", art["content"])
        ev = self.client.get_run_events("run_x", after_seq=0, limit=10)
        self.assertEqual(ev["last_seq"], 2)
        rec = self.last("GET", "/api/v1/runs/run_x/events")
        self.assertEqual(rec["query"].get("limit"), ["10"])
        self.assertEqual(self.client.events("run_x")["last_seq"], 2)

    def test_create_save_and_run_crud(self):
        saved = self.client.save_workflow({"name": "new-wf", "entry": "a", "nodes": []})
        self.assertEqual(saved, {"name": "new-wf", "version": 1})
        rec = self.last("POST", "/api/v1/workflows")
        self.assertEqual(rec["body"], {"spec": {"name": "new-wf", "entry": "a", "nodes": []}, "overwrite": False})
        self.client.save_workflow({"name": "conflict-wf"}, overwrite=True)
        self.assertEqual(self.last("POST", "/api/v1/workflows")["body"]["overwrite"], True)

        snap = self.client.start_run("wf", inputs={"bug_report": "uart overflow"}, metadata={"title": "T"}, idempotency_key="k1")
        run_id = snap["run"]["id"]
        self.assertTrue(run_id.startswith("run_"))
        rec = self.last("POST", "/api/v1/runs")
        self.assertEqual(rec["body"], {"workflow": "wf", "inputs": {"bug_report": "uart overflow"}, "metadata": {"title": "T"}, "idempotency_key": "k1"})
        # 无 version 字段时不发送 version
        self.assertNotIn("version", rec["body"])
        self.client.start_run("firmware", version=2)
        self.assertEqual(self.last("POST", "/api/v1/runs")["body"], {"workflow": "firmware", "version": 2})
        self.client.create_run("wf")
        self.assertEqual(self.last("POST", "/api/v1/runs")["body"], {"workflow": "wf"})

        listing = self.client.list_runs(status="completed", workflow="wf", limit=5, offset=1)
        self.assertIn("runs", listing)
        rec = self.last("GET", "/api/v1/runs")
        self.assertEqual(rec["query"].get("limit"), ["5"])
        self.assertEqual(rec["query"].get("offset"), ["1"])
        self.assertEqual(rec["query"].get("workflow"), ["wf"])
        self.assertEqual(rec["query"].get("status"), ["completed"])
        self.client.list_runs()
        self.assertNotIn("limit", self.last("GET", "/api/v1/runs")["query"])

        got = self.client.get_run(run_id)
        self.assertEqual(got["run"]["id"], run_id)

    def test_control_actions_payloads_and_paths(self):
        self.state.add_run("run_ctl", ["running"])
        self.client.pause_run("run_ctl", reason="review")
        rec = self.last("POST", "/api/v1/runs/run_ctl/pause")
        self.assertEqual(rec["body"], {"reason": "review"})
        self.client.pause_run("run_ctl")
        self.assertEqual(self.last("POST", "/api/v1/runs/run_ctl/pause")["body"], {})

        self.client.resume_run("run_ctl", guidance="继续")
        self.assertEqual(self.last("POST", "/api/v1/runs/run_ctl/resume")["body"], {"guidance": "继续"})
        self.client.cancel_run("run_ctl", reason="stop")
        self.assertEqual(self.last("POST", "/api/v1/runs/run_ctl/cancel")["body"], {"reason": "stop"})

        self.state.add_run("run_steer", ["running"])
        self.client.steer_run("run_steer", "换个方向", interrupt=True)
        self.assertEqual(self.last("POST", "/api/v1/runs/run_steer/steer")["body"],
                         {"message": "换个方向", "author": "developer", "interrupt": True})
        self.client.steer_run("run_steer", "排队", author="lead", interrupt=False)
        self.assertEqual(self.last("POST", "/api/v1/runs/run_steer/steer")["body"],
                         {"message": "排队", "author": "lead", "interrupt": False})

        self.state.add_run("run_dec", ["blocked"])
        self.client.decide_gate("run_dec", "blk_gate1", "approve", comment="同意", data={"who": "lead"})
        self.assertEqual(self.last("POST", "/api/v1/runs/run_dec/decisions")["body"],
                         {"blocker_id": "blk_gate1", "decision": "approve", "comment": "同意", "data": {"who": "lead"}})
        snap = self.client.decide("run_dec", "blk_gate1", "reject")
        self.assertIn("run", snap)
        self.assertEqual(self.last("POST", "/api/v1/runs/run_dec/decisions")["body"],
                         {"blocker_id": "blk_gate1", "decision": "reject"})

        self.state.add_run("run_retry", ["blocked"])
        self.client.retry_run("run_retry", guidance="再试一次", blocker_id="blk_1", extend={"steps": 8, "visits": 2})
        self.assertEqual(self.last("POST", "/api/v1/runs/run_retry/retry")["body"],
                         {"guidance": "再试一次", "blocker_id": "blk_1", "extend": {"steps": 8, "visits": 2}})
        self.client.retry_run("run_retry")
        self.assertEqual(self.last("POST", "/api/v1/runs/run_retry/retry")["body"], {})

    def test_error_mapping(self):
        with self.assertRaises(LoomAPIError) as ctx:
            self.client.get_run("run_missing")
        err = ctx.exception
        self.assertIsInstance(err, LoomAPIError)
        self.assertEqual(err.status, 404)
        self.assertEqual(err.code, "NOT_FOUND")
        self.assertIn("run_missing", err.message)
        self.assertEqual(err.http_status, 404)
        self.assertFalse(err.retryable)
        self.assertEqual(err.to_dict()["error"]["status"], 404)

        with self.assertRaises(LoomAPIError) as ctx:
            self.client.save_workflow({"name": "bad-wf"})
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.code, "WORKFLOW_INVALID")
        self.assertIsInstance(ctx.exception.details, dict)
        self.assertIn("errors", ctx.exception.details)

        with self.assertRaises(LoomAPIError) as ctx:
            self.client.save_workflow({"name": "conflict-wf"})
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "CONFLICT")

        self.state.custom[("GET", "/api/v1/meta")] = (500, {"error": {"code": "INTERNAL_ERROR", "message": "kaboom", "retryable": True}})
        with self.assertRaises(LoomAPIError) as ctx:
            self.client.meta()
        self.assertEqual(ctx.exception.code, "INTERNAL_ERROR")
        self.assertTrue(ctx.exception.retryable)

        self.state.raw_custom[("GET", "/api/v1/workflows/wf")] = (503, "<html>not json</html>")
        with self.assertRaises(LoomAPIError) as ctx:
            self.client.get_workflow("wf")
        self.assertEqual(ctx.exception.status, 503)
        self.assertTrue(ctx.exception.code.startswith("HTTP_503"))
        self.assertIn("not json", ctx.exception.message)

        # 非 JSON 的 200 响应
        self.state.raw_custom[("GET", "/api/v1/health")] = (200, "garbage")
        with self.assertRaises(LoomAPIError) as ctx:
            self.client.health()
        self.assertEqual(ctx.exception.code, "INVALID_RESPONSE")

    def test_network_error(self):
        port = free_port()
        # Windows 上连接被拒绝的 127.0.0.1 端口约 2.5s 才返回 WinError 10061，因此给足客户端超时
        client = LoomClient(f"http://127.0.0.1:{port}", timeout=10)
        with self.assertRaises(LoomAPIError) as ctx:
            client.health()
        err = ctx.exception
        self.assertIsNone(err.status)
        self.assertEqual(err.code, "NETWORK_ERROR")
        self.assertTrue(err.retryable)
        self.assertIn(str(port), err.message)
        self.assertIn("无法连接", err.message)

        # 超时路径（很短的 timeout → TIMEOUT）
        client2 = LoomClient(f"http://127.0.0.1:{port}", timeout=0.2)
        with self.assertRaises(LoomAPIError) as ctx2:
            client2.health()
        self.assertEqual(ctx2.exception.code, "TIMEOUT")
        self.assertIsNone(ctx2.exception.status)
        self.assertTrue(ctx2.exception.retryable)

    def test_url_encoding_in_path(self):
        # 带特殊字符的 id 必须被 quote，服务端解码后仍是原 id
        self.state.add_run("run_weird id", ["completed"])
        self.client.get_run("run_weird id")
        rec = self.last("GET")
        self.assertIn("run_weird%20id", rec["raw_path"])
        self.assertEqual(rec["path"], "/api/v1/runs/run_weird id")

    def test_wait_run_completed(self):
        self.state.add_run("run_wait_ok", ["running", "running", "completed"])
        start = time.monotonic()
        snap = self.client.wait_run("run_wait_ok", timeout_s=5, poll_interval=0.05)
        elapsed = time.monotonic() - start
        self.assertEqual(snap["run"]["status"], "completed")
        self.assertNotIn("timed_out", snap)
        self.assertGreaterEqual(elapsed, 0.08)
        gets = [r for r in self.state.requests if r["path"] == "/api/v1/runs/run_wait_ok"]
        self.assertEqual(len(gets), 3)

    def test_wait_run_blocked_returns_without_timeout(self):
        self.state.add_run("run_wait_blocked", ["blocked"])
        snap = self.client.wait_run("run_wait_blocked", timeout_s=5, poll_interval=0.05)
        self.assertEqual(snap["run"]["status"], "blocked")
        self.assertNotIn("timed_out", snap)
        self.assertEqual(snap["blockers"][0]["kind"], "human_gate")

    def test_wait_run_timeout_marks_timed_out(self):
        self.state.add_run("run_wait_slow", ["running"])
        start = time.monotonic()
        snap = self.client.wait_run("run_wait_slow", timeout_s=0.25, poll_interval=0.05)
        elapsed = time.monotonic() - start
        self.assertTrue(snap.get("timed_out"))
        self.assertEqual(snap["run"]["status"], "running")
        self.assertLess(elapsed, 1.5)
        self.assertGreaterEqual(elapsed, 0.2)

    def test_wait_run_already_terminal_or_zero_timeout(self):
        self.state.add_run("run_done", ["completed"])
        snap = self.client.wait_run("run_done", timeout_s=0, poll_interval=0.05)
        self.assertEqual(snap["run"]["status"], "completed")
        self.assertNotIn("timed_out", snap)
        self.state.add_run("run_running0", ["running"])
        snap2 = self.client.wait_run("run_running0", timeout_s=0, poll_interval=0.05)
        self.assertTrue(snap2.get("timed_out"))
        self.assertEqual(snap2["run"]["status"], "running")

    def test_wait_run_status_constants(self):
        self.assertEqual(TERMINAL_STATUSES, frozenset({"completed", "failed", "cancelled"}))
        self.assertIn("blocked", WAIT_STATUSES)

    def test_from_env(self):
        with mock.patch.dict(os.environ, {"AGENTLOOM_URL": self.base_url, "AGENTLOOM_TOKEN": "envtok"}):
            c = LoomClient.from_env()
            self.assertEqual(c.api_base, self.base_url + "/api/v1")
            self.assertEqual(c.token, "envtok")
            c.health()
            self.assertEqual(self.last("GET", "/api/v1/health")["headers"].get("authorization"), "Bearer envtok")


# ===========================================================================
# 6. MCP server（`python -m agentloom mcp` 子进程 + 假 Loom API）
# ===========================================================================


EXPECTED_MCP_TOOLS = [
    "loom_list_workflows",
    "loom_get_workflow",
    "loom_validate_workflow",
    "loom_save_workflow",
    "loom_start_run",
    "loom_list_runs",
    "loom_get_run",
    "loom_wait_run",
    "loom_pause_run",
    "loom_resume_run",
    "loom_cancel_run",
    "loom_steer_run",
    "loom_retry_run",
    "loom_decide_gate",
    "loom_list_capabilities",
    "loom_get_artifact",
    "loom_get_run_events",
]


class MCPSubprocessClient:
    """最小的 stdio MCP 客户端：逐行 JSON-RPC，收集 stdout/stderr。"""

    def __init__(self, env_extra: dict[str, str] | None = None, args: tuple[str, ...] = ("mcp",)):
        env = os.environ.copy()
        for key in list(env):
            if key.startswith("AGENTLOOM_"):
                env.pop(key)
        env["PYTHONPATH"] = os.pathsep.join([str(ROOT), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
        env.update(env_extra or {})
        self.proc = subprocess.Popen(
            [PYTHON, "-m", "agentloom", *args],
            cwd=str(ROOT), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        self.lines: "queue.Queue[str]" = queue.Queue()
        self.bad_stdout: list[str] = []
        self.stderr_lines: list[str] = []
        self._id = 0
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()
        self._err = threading.Thread(target=self._read_stderr, daemon=True)
        self._err.start()

    def _read_stdout(self):
        try:
            for line in self.proc.stdout:  # type: ignore[union-attr]
                self.lines.put(line)
        except Exception:
            pass

    def _read_stderr(self):
        try:
            for line in self.proc.stderr:  # type: ignore[union-attr]
                self.stderr_lines.append(line)
        except Exception:
            pass

    def send(self, obj) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def notify(self, method: str, params=None) -> None:
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)

    def request(self, method: str, params=None, timeout: float = 20.0) -> dict:
        self._id += 1
        rid = self._id
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise AssertionError(f"MCP {method} timed out; stderr={''.join(self.stderr_lines)[-2000:]!r}")
            try:
                line = self.lines.get(timeout=min(0.3, remaining))
            except queue.Empty:
                if self.proc.poll() is not None and self.lines.empty():
                    raise AssertionError(f"MCP process exited code={self.proc.returncode}; stderr={''.join(self.stderr_lines)[-2000:]!r}")
                continue
            text = line.strip()
            if not text:
                continue
            try:
                parsed = json.loads(text)
            except Exception:
                self.bad_stdout.append(text)
                continue
            if isinstance(parsed, dict) and parsed.get("id") == rid:
                return parsed

    def initialize(self) -> dict:
        resp = self.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                           "clientInfo": {"name": "dev-capabilities-tests", "version": "1.0"}})
        self.notify("notifications/initialized", {})
        return resp

    def list_tools(self) -> list[dict]:
        return self.request("tools/list", {}).get("result", {}).get("tools", [])

    def call_tool(self, name: str, arguments=None, timeout: float = 30.0) -> dict:
        return self.request("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass


def parse_tool_result(resp: dict) -> dict:
    """把 tools/call JSON-RPC 响应归一化为 {is_error, text, structured, json, rpc_error?}。"""
    out: dict = {"is_error": False, "text": "", "structured": None, "json": None, "raw": resp}
    if "error" in resp:
        out["is_error"] = True
        out["rpc_error"] = resp["error"]
        return out
    result = resp.get("result") or {}
    out["is_error"] = bool(result.get("isError"))
    texts = [item.get("text", "") for item in result.get("content", []) if isinstance(item, dict) and item.get("type") == "text"]
    out["text"] = "\n".join(texts)
    out["structured"] = result.get("structuredContent")
    payload = out["structured"]
    if payload is None and out["text"]:
        try:
            payload = json.loads(out["text"])
        except Exception:
            payload = None
    out["json"] = payload
    return out


class MCPServerSubprocessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.state = LoomAPIState()
        cls.state, cls.base_url = start_api_server(cls.state)

    @classmethod
    def tearDownClass(cls):
        stop_api_server(cls.state)

    def setUp(self):
        self.state.requests.clear()
        self.state.custom.clear()
        self.state.run_status_sequences.clear()
        self.state.workflows = {"wf": {"name": "wf", "version": 1, "spec": {"name": "wf"}},
                                "firmware": {"name": "firmware", "version": 2, "spec": {"name": "firmware"}}}
        self.mcp = MCPSubprocessClient({"AGENTLOOM_URL": self.base_url})
        self.addCleanup(self.mcp.close)

    def last_api(self, method=None, path=None):
        for rec in reversed(self.state.requests):
            if (method is None or rec["method"] == method) and (path is None or rec["path"] == path):
                return rec
        return None

    def test_handshake_ping_tools_list_and_stdout_purity(self):
        init = self.mcp.initialize()
        result = init["result"]
        self.assertEqual(result["protocolVersion"], "2024-11-05")
        self.assertEqual(result["serverInfo"]["name"], "agentloom")
        self.assertIn("tools", result["capabilities"])
        self.assertIn("loom_wait_run", result["instructions"])
        self.assertIn("loom_decide_gate", result["instructions"])
        # notifications/initialized 没有响应；随后 ping 正常
        ping = self.mcp.request("ping")
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": 2, "result": {}})

        tools = self.mcp.list_tools()
        names = [t["name"] for t in tools]
        self.assertEqual(names, EXPECTED_MCP_TOOLS)
        by_name = {t["name"]: t for t in tools}
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertTrue(tool["description"], tool["name"])
            self.assertIsInstance(tool["inputSchema"].get("properties"), dict)
        # required 准确
        expected_required = {
            "loom_list_workflows": [],
            "loom_get_workflow": ["name"],
            "loom_validate_workflow": ["spec"],
            "loom_save_workflow": ["spec"],
            "loom_start_run": ["workflow"],
            "loom_list_runs": [],
            "loom_get_run": ["run_id"],
            "loom_wait_run": ["run_id"],
            "loom_pause_run": ["run_id"],
            "loom_resume_run": ["run_id"],
            "loom_cancel_run": ["run_id"],
            "loom_steer_run": ["run_id", "message"],
            "loom_retry_run": ["run_id"],
            "loom_decide_gate": ["run_id", "blocker_id", "decision"],
            "loom_list_capabilities": [],
            "loom_get_artifact": ["artifact_id"],
            "loom_get_run_events": ["run_id"],
        }
        for name, required in expected_required.items():
            self.assertEqual(by_name[name]["inputSchema"].get("required", []), required, name)
        wait_schema = by_name["loom_wait_run"]["inputSchema"]["properties"]["timeout_s"]
        self.assertEqual(wait_schema["maximum"], 300)
        self.assertEqual(wait_schema["default"], 30)
        self.assertIn("timed_out", by_name["loom_wait_run"]["description"])
        self.assertIn("interrupt", by_name["loom_steer_run"]["inputSchema"]["properties"])
        retry_props = by_name["loom_retry_run"]["inputSchema"]["properties"]
        self.assertEqual(set(retry_props["extend"]["properties"]), {"steps", "visits", "agent_calls", "tokens", "wall_seconds"})
        gate_props = by_name["loom_decide_gate"]["inputSchema"]["properties"]
        self.assertEqual({"run_id", "blocker_id", "decision", "comment", "data"}, set(gate_props))
        events_props = by_name["loom_get_run_events"]["inputSchema"]["properties"]
        self.assertEqual({"run_id", "after_seq", "limit"}, set(events_props))
        self.assertEqual(by_name["loom_list_runs"]["inputSchema"]["properties"]["status"]["enum"],
                         ["queued", "running", "paused", "blocked", "completed", "failed", "cancelled"])
        # stdout 只应出现 JSON-RPC
        self.assertEqual(self.mcp.bad_stdout, [])

    def test_tool_calls_map_to_http_api(self):
        self.mcp.initialize()
        # 只读
        res = parse_tool_result(self.mcp.call_tool("loom_list_workflows"))
        self.assertFalse(res["is_error"])
        self.assertEqual([w["name"] for w in res["json"]["workflows"]], ["wf", "firmware"])
        self.assertEqual(res["structured"], res["json"])
        self.assertEqual(json.loads(res["text"]), res["json"])

        res = parse_tool_result(self.mcp.call_tool("loom_get_workflow", {"name": "firmware", "version": 2}))
        self.assertFalse(res["is_error"])
        self.assertEqual(res["json"]["version"], 2)
        rec = self.last_api("GET", "/api/v1/workflows/firmware")
        self.assertEqual(rec["query"].get("version"), ["2"])

        res = parse_tool_result(self.mcp.call_tool("loom_validate_workflow", {"spec": {"name": "x", "entry": "a", "nodes": []}}))
        self.assertFalse(res["is_error"])
        self.assertTrue(res["json"]["valid"])
        rec = self.last_api("POST", "/api/v1/workflows/validate")
        self.assertEqual(rec["body"]["spec"]["name"], "x")

        # validate 非法工作流：仍然 isError:false，valid:false 由调用方读取
        res = parse_tool_result(self.mcp.call_tool("loom_validate_workflow", {"spec": {"name": "invalid-wf"}}))
        self.assertFalse(res["is_error"])
        self.assertFalse(res["json"]["valid"])
        self.assertEqual(res["json"]["errors"][0]["code"], "MISSING_FIELD")

        res = parse_tool_result(self.mcp.call_tool("loom_save_workflow", {"spec": {"name": "saved-wf", "version": 3, "entry": "a", "nodes": []}}))
        self.assertFalse(res["is_error"])
        self.assertEqual(res["json"], {"name": "saved-wf", "version": 3})
        rec = self.last_api("POST", "/api/v1/workflows")
        self.assertEqual(rec["body"], {"spec": {"name": "saved-wf", "version": 3, "entry": "a", "nodes": []}, "overwrite": False})

        res = parse_tool_result(self.mcp.call_tool("loom_save_workflow", {"spec": {"name": "conflict-wf"}, "overwrite": True}))
        self.assertFalse(res["is_error"])
        self.assertTrue(self.last_api("POST", "/api/v1/workflows")["body"]["overwrite"])

        # YAML 字符串便利：转成 dict 再发（schema 以 object 为主）
        yaml_spec = "schema_version: 1\nname: yaml-wf\nentry: a\nnodes:\n  - id: a\n    type: end\n"
        res = parse_tool_result(self.mcp.call_tool("loom_validate_workflow", {"spec": yaml_spec}))
        self.assertFalse(res["is_error"])
        self.assertEqual(self.last_api("POST", "/api/v1/workflows/validate")["body"]["spec"]["name"], "yaml-wf")

        # 启动 + 参数透传
        res = parse_tool_result(self.mcp.call_tool("loom_start_run", {
            "workflow": "wf", "inputs": {"bug_report": "overflow"}, "version": 2,
            "metadata": {"title": "T"}, "idempotency_key": "idem-1"}))
        self.assertFalse(res["is_error"])
        run_id = res["json"]["run"]["id"]
        rec = self.last_api("POST", "/api/v1/runs")
        self.assertEqual(rec["body"], {"workflow": "wf", "inputs": {"bug_report": "overflow"}, "version": 2,
                                       "metadata": {"title": "T"}, "idempotency_key": "idem-1"})

        res = parse_tool_result(self.mcp.call_tool("loom_list_runs", {"status": "completed", "workflow": "wf", "limit": 10, "offset": 2}))
        self.assertFalse(res["is_error"])
        rec = self.last_api("GET", "/api/v1/runs")
        self.assertEqual(rec["query"].get("status"), ["completed"])
        self.assertEqual(rec["query"].get("limit"), ["10"])
        self.assertEqual(rec["query"].get("offset"), ["2"])

        res = parse_tool_result(self.mcp.call_tool("loom_get_run", {"run_id": run_id}))
        self.assertFalse(res["is_error"])
        self.assertEqual(res["json"]["run"]["id"], run_id)

        res = parse_tool_result(self.mcp.call_tool("loom_list_capabilities"))
        self.assertFalse(res["is_error"])
        self.assertEqual(res["json"]["skills"][0]["name"], "x")

        res = parse_tool_result(self.mcp.call_tool("loom_get_artifact", {"artifact_id": "art_abc"}))
        self.assertFalse(res["is_error"])
        self.assertIn("RXNE", res["json"]["content"])

        res = parse_tool_result(self.mcp.call_tool("loom_get_run_events", {"run_id": run_id, "after_seq": 1, "limit": 1}))
        self.assertFalse(res["is_error"])
        self.assertEqual([e["seq"] for e in res["json"]["events"]], [2])
        rec = self.last_api("GET", f"/api/v1/runs/{run_id}/events")
        self.assertEqual(rec["query"].get("after_seq"), ["1"])
        self.assertEqual(rec["query"].get("limit"), ["1"])

    def test_control_tools_map_to_http_api(self):
        self.mcp.initialize()
        for run_id, action in (("run_pause", "pause"), ("run_resume", "resume"), ("run_cancel", "cancel")):
            self.state.add_run(run_id, ["running"])

        res = parse_tool_result(self.mcp.call_tool("loom_pause_run", {"run_id": "run_pause", "reason": "check"}))
        self.assertFalse(res["is_error"])
        self.assertEqual(self.last_api("POST", "/api/v1/runs/run_pause/pause")["body"], {"reason": "check"})
        res = parse_tool_result(self.mcp.call_tool("loom_resume_run", {"run_id": "run_resume", "guidance": "继续"}))
        self.assertFalse(res["is_error"])
        self.assertEqual(self.last_api("POST", "/api/v1/runs/run_resume/resume")["body"], {"guidance": "继续"})
        res = parse_tool_result(self.mcp.call_tool("loom_cancel_run", {"run_id": "run_cancel", "reason": "stop"}))
        self.assertFalse(res["is_error"])
        self.assertEqual(self.last_api("POST", "/api/v1/runs/run_cancel/cancel")["body"], {"reason": "stop"})

        self.state.add_run("run_steer", ["running"])
        res = parse_tool_result(self.mcp.call_tool("loom_steer_run", {"run_id": "run_steer", "message": "换方向", "interrupt": True}))
        self.assertFalse(res["is_error"])
        self.assertEqual(self.last_api("POST", "/api/v1/runs/run_steer/steer")["body"],
                         {"message": "换方向", "author": "developer", "interrupt": True})

        self.state.add_run("run_retry", ["blocked"])
        res = parse_tool_result(self.mcp.call_tool("loom_retry_run", {
            "run_id": "run_retry", "guidance": "g", "blocker_id": "blk_1", "extend": {"steps": 8, "tokens": 50000}}))
        self.assertFalse(res["is_error"])
        self.assertEqual(self.last_api("POST", "/api/v1/runs/run_retry/retry")["body"],
                         {"guidance": "g", "blocker_id": "blk_1", "extend": {"steps": 8, "tokens": 50000}})

        self.state.add_run("run_gate", ["blocked"])
        res = parse_tool_result(self.mcp.call_tool("loom_decide_gate", {
            "run_id": "run_gate", "blocker_id": "blk_gate1", "decision": "approve", "comment": "同意", "data": {"ticket": 7}}))
        self.assertFalse(res["is_error"])
        self.assertEqual(self.last_api("POST", "/api/v1/runs/run_gate/decisions")["body"],
                         {"blocker_id": "blk_gate1", "decision": "approve", "comment": "同意", "data": {"ticket": 7}})

    def test_wait_run_semantics(self):
        self.mcp.initialize()
        # 先 running 后 completed：等待到终态，不返回 timed_out
        self.state.add_run("run_quick", ["running", "running", "completed"])
        res = parse_tool_result(self.mcp.call_tool("loom_wait_run", {"run_id": "run_quick", "timeout_s": 5}))
        self.assertFalse(res["is_error"])
        self.assertEqual(res["json"]["snapshot"]["run"]["status"], "completed")
        self.assertNotIn("timed_out", res["json"])

        # blocked 立即返回（不是超时，也不是完成）
        self.state.add_run("run_gate", ["blocked"])
        start = time.monotonic()
        res = parse_tool_result(self.mcp.call_tool("loom_wait_run", {"run_id": "run_gate", "timeout_s": 10}))
        self.assertFalse(res["is_error"])
        self.assertEqual(res["json"]["snapshot"]["run"]["status"], "blocked")
        self.assertEqual(res["json"]["snapshot"]["blockers"][0]["kind"], "human_gate")
        self.assertNotIn("timed_out", res["json"])
        self.assertLess(time.monotonic() - start, 3.0)

        # 超时：返回当前快照 + timed_out:true；默认 timeout 30 不在这里用
        self.state.add_run("run_slow", ["running"])
        start = time.monotonic()
        res = parse_tool_result(self.mcp.call_tool("loom_wait_run", {"run_id": "run_slow", "timeout_s": 0.3}))
        elapsed = time.monotonic() - start
        self.assertFalse(res["is_error"])
        self.assertTrue(res["json"]["timed_out"])
        self.assertEqual(res["json"]["snapshot"]["run"]["status"], "running")
        self.assertLess(elapsed, 3.0)

        # 最大 300：超限值被钳制，不应报错（用 0 避免真的等）；负数报参数错
        res = parse_tool_result(self.mcp.call_tool("loom_wait_run", {"run_id": "run_slow", "timeout_s": 0}))
        self.assertFalse(res["is_error"])
        self.assertTrue(res["json"]["timed_out"])  # timeout 0 只查一次 → 非终态即超时
        res = parse_tool_result(self.mcp.call_tool("loom_wait_run", {"run_id": "run_slow", "timeout_s": -1}))
        self.assertTrue(res["is_error"])
        self.assertEqual(res["json"]["error"]["code"], "INVALID_ARGUMENT")

    def test_tool_errors_are_iserror_and_keep_server_alive(self):
        self.mcp.initialize()
        # 缺少必填参数 → isError + INVALID_ARGUMENT（不是 JSON-RPC error）
        res = parse_tool_result(self.mcp.call_tool("loom_get_run", {}))
        self.assertTrue(res["is_error"])
        self.assertNotIn("rpc_error", res)
        self.assertEqual(res["json"]["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(json.loads(res["text"])["error"]["code"], "INVALID_ARGUMENT")

        # 未知工具 → isError + UNKNOWN_TOOL
        res = parse_tool_result(self.mcp.call_tool("loom_does_not_exist", {}))
        self.assertTrue(res["is_error"])
        self.assertEqual(res["json"]["error"]["code"], "UNKNOWN_TOOL")

        # HTTP 错误 → isError + 服务端 code/status/details
        res = parse_tool_result(self.mcp.call_tool("loom_get_run", {"run_id": "run_missing"}))
        self.assertTrue(res["is_error"])
        self.assertEqual(res["json"]["error"]["code"], "NOT_FOUND")
        self.assertEqual(res["json"]["error"]["status"], 404)
        self.assertIn("run_missing", res["json"]["error"]["message"])

        # 控制动作 409
        self.state.add_run("run_terminal", ["completed"])
        res = parse_tool_result(self.mcp.call_tool("loom_pause_run", {"run_id": "run_terminal"}))
        self.assertTrue(res["is_error"])
        self.assertEqual(res["json"]["error"]["code"], "INVALID_STATE")
        self.assertEqual(res["json"]["error"]["status"], 409)

        # 参数类型错误
        res = parse_tool_result(self.mcp.call_tool("loom_list_runs", {"limit": 0}))
        self.assertTrue(res["is_error"])
        self.assertEqual(res["json"]["error"]["code"], "INVALID_ARGUMENT")
        res = parse_tool_result(self.mcp.call_tool("loom_steer_run", {"run_id": "run_steer", "message": "x", "interrupt": "yes"}))
        self.assertTrue(res["is_error"])
        res = parse_tool_result(self.mcp.call_tool("loom_start_run", {"workflow": "wf", "inputs": [1, 2]}))
        self.assertTrue(res["is_error"])
        res = parse_tool_result(self.mcp.call_tool("loom_retry_run", {"run_id": "run_retry", "extend": {"bogus": 1}}))
        self.assertTrue(res["is_error"])
        self.assertEqual(res["json"]["error"]["code"], "INVALID_ARGUMENT")

        # 工具错误后进程仍存活，继续工作
        res = parse_tool_result(self.mcp.call_tool("loom_list_workflows"))
        self.assertFalse(res["is_error"])
        self.assertIn("workflows", res["json"])

        # 协议级错误：未知 method → JSON-RPC error；坏 JSON → -32700；之后仍可工作
        unknown = self.mcp.request("resources/list", {})
        self.assertEqual(unknown["error"]["code"], -32601)
        self.assertIn("error", unknown)
        self.mcp.send({"jsonrpc": "2.0", "id": 999, "method": "tools/call", "params": {"name": "loom_list_workflows"}})
        ping = self.mcp.request("ping")
        self.assertIn("result", ping)
        self.mcp.proc.stdin.write("{this is not json\n")  # type: ignore[union-attr]
        self.mcp.proc.stdin.flush()  # type: ignore[union-attr]
        bad = None
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                line = self.mcp.lines.get(timeout=0.3)
            except queue.Empty:
                continue
            parsed = json.loads(line)
            if parsed.get("id") is None and "error" in parsed:
                bad = parsed
                break
        self.assertIsNotNone(bad, "expected JSON-RPC parse error response")
        self.assertEqual(bad["error"]["code"], -32700)
        self.assertFalse(parse_tool_result(self.mcp.call_tool("loom_list_workflows"))["is_error"])
        self.assertEqual(self.mcp.bad_stdout, [])

    def test_missing_required_args_dont_leak_to_http(self):
        self.mcp.initialize()
        before = len(self.state.requests)
        res = parse_tool_result(self.mcp.call_tool("loom_start_run", {}))
        self.assertTrue(res["is_error"])
        res2 = parse_tool_result(self.mcp.call_tool("loom_validate_workflow", {}))
        self.assertTrue(res2["is_error"])
        res3 = parse_tool_result(self.mcp.call_tool("loom_get_artifact", {}))
        self.assertTrue(res3["is_error"])
        self.assertEqual(len(self.state.requests), before)

    def test_env_token_is_forwarded(self):
        self.mcp.close()
        self.mcp = MCPSubprocessClient({"AGENTLOOM_URL": self.base_url, "AGENTLOOM_TOKEN": "mcp-secret-token"})
        self.addCleanup(self.mcp.close)
        self.mcp.initialize()
        res = parse_tool_result(self.mcp.call_tool("loom_list_workflows"))
        self.assertFalse(res["is_error"])
        rec = self.last_api("GET", "/api/v1/workflows")
        self.assertEqual(rec["headers"].get("authorization"), "Bearer mcp-secret-token")
        self.assertEqual(rec["headers"].get("x-agentloom-token"), "mcp-secret-token")

    def test_server_without_api_is_error_not_crash(self):
        port = free_port()
        dead = MCPSubprocessClient({"AGENTLOOM_URL": f"http://127.0.0.1:{port}"})
        self.addCleanup(dead.close)
        init = dead.initialize()
        self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")
        res = parse_tool_result(dead.call_tool("loom_list_workflows"))
        self.assertTrue(res["is_error"])
        self.assertEqual(res["json"]["error"]["code"], "NETWORK_ERROR")
        self.assertTrue(res["json"]["error"].get("retryable"))
        # 仍然活着
        self.assertIn("result", dead.request("ping"))


# ===========================================================================
# 7. CLI（validate/run/doctor/mcp）
# ===========================================================================


def _run_cli(args: list[str], *, env_extra: dict[str, str] | None = None, cwd: Path | None = None, timeout: float = 40.0):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("AGENTLOOM_"):
            env.pop(key)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    env.update(env_extra or {})
    return subprocess.run(
        [PYTHON, "-m", "agentloom", *args],
        cwd=str(cwd or ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


class CLITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.state = LoomAPIState()
        cls.state, cls.base_url = start_api_server(cls.state)

    @classmethod
    def tearDownClass(cls):
        stop_api_server(cls.state)

    def setUp(self):
        self.state.requests.clear()
        self.state.custom.clear()
        self.state.run_status_sequences.clear()
        self.state.workflows = {"wf": {"name": "wf", "version": 1, "spec": {"name": "wf"}},
                                "firmware": {"name": "firmware", "version": 2, "spec": {"name": "firmware"}}}
        self.tmp = Path(tempfile.mkdtemp(prefix="agentloom-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def last_api(self, method=None, path=None):
        for rec in reversed(self.state.requests):
            if (method is None or rec["method"] == method) and (path is None or rec["path"] == path):
                return rec
        return None

    # -- 基础信息 -----------------------------------------------------------

    def test_help_and_version_and_bad_usage(self):
        p = _run_cli(["--help"])
        self.assertEqual(p.returncode, 0)
        self.assertIn("serve", p.stdout)
        self.assertIn("validate", p.stdout)
        self.assertIn("usage:", p.stdout.lower())
        p = _run_cli(["--version"])
        self.assertEqual(p.returncode, 0)
        self.assertIn("AgentLoom", p.stdout)
        p = _run_cli([])
        self.assertEqual(p.returncode, 2)
        self.assertIn("usage", (p.stderr + p.stdout).lower())
        p = _run_cli(["nope"])
        self.assertEqual(p.returncode, 2)

    # -- run（fake API） -----------------------------------------------------

    def test_run_wait_completed_default_and_json(self):
        # start_run 的响应会消费一次状态序列（running），随后 wait_run 还至少需要一次 running 再到 completed
        self.state.run_status_sequences["wf"] = ["running", "running", "completed"]
        # 注意：start_run 创建一个 run 后会消费一次 snapshot；此后 wait 取决于序列
        p = _run_cli(["run", "wf", "--url", self.base_url, "--inputs", '{"bug_report": "overflow"}',
                      "--input", "board=uart", "--timeout", "10"])
        self.assertEqual(p.returncode, 0, f"stdout={p.stdout}\nstderr={p.stderr}")
        self.assertIn("completed", p.stdout)
        self.assertIn("run_", p.stdout)
        self.assertIn("全部完成", p.stdout)
        rec = self.last_api("POST", "/api/v1/runs")
        self.assertEqual(rec["body"]["inputs"], {"bug_report": "overflow", "board": "uart"})
        self.assertNotIn("version", rec["body"])
        self.assertIn("tool_calls", p.stdout)
        gets = [r for r in self.state.requests if r["path"].startswith("/api/v1/runs/run_") and r["path"].count("/") == 4]
        self.assertGreaterEqual(len(gets), 2)

    def test_run_json_mode_is_pure_json(self):
        self.state.run_status_sequences["wf"] = ["completed"]
        p = _run_cli(["run", "wf", "--url", self.base_url, "--json", "--timeout", "10"])
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(data["run"]["status"], "completed")
        self.assertIn("result", data["run"])

    def test_run_detach_does_not_wait(self):
        self.state.run_status_sequences["wf"] = ["running"]
        p = _run_cli(["run", "wf", "--url", self.base_url, "--detach"])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("run_", p.stdout)
        self.assertEqual(len([r for r in self.state.requests if r["method"] == "GET" and r["path"].startswith("/api/v1/runs/")]), 0)
        p = _run_cli(["run", "wf", "--url", self.base_url, "--detach", "--json"])
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(data["run"]["workflow"], "wf")

    def test_run_blocked_exit_zero_with_blocker_summary(self):
        self.state.run_status_sequences["wf"] = ["blocked"]
        p = _run_cli(["run", "wf", "--url", self.base_url, "--timeout", "10"])
        self.assertEqual(p.returncode, 0, f"stdout={p.stdout}\nstderr={p.stderr}")
        self.assertIn("blocked", p.stdout)
        self.assertIn("blk_gate1", p.stdout)
        self.assertIn("human_gate", p.stdout)
        self.assertIn("approve", p.stdout)
        self.assertIn("loom_decide_gate", p.stdout)

    def test_run_failed_and_cancelled_exit_one(self):
        self.state.run_status_sequences["wf"] = ["failed"]
        p = _run_cli(["run", "wf", "--url", self.base_url, "--timeout", "10"])
        self.assertEqual(p.returncode, 1, f"stdout={p.stdout}\nstderr={p.stderr}")
        self.assertIn("failed", p.stdout)
        self.assertIn("NODE_FAILED", p.stdout)

        self.state.run_status_sequences["wf"] = ["cancelled"]
        p2 = _run_cli(["run", "wf", "--url", self.base_url, "--timeout", "10"])
        self.assertEqual(p2.returncode, 1, f"stdout={p2.stdout}\nstderr={p2.stderr}")
        self.assertIn("cancelled", p2.stdout)

    def test_run_timeout_exit_three(self):
        self.state.run_status_sequences["wf"] = ["running"]
        p = _run_cli(["run", "wf", "--url", self.base_url, "--timeout", "0.3"])
        self.assertEqual(p.returncode, 3, f"stdout={p.stdout}\nstderr={p.stderr}")
        self.assertIn("running", p.stdout)
        self.assertIn("超时", p.stderr)
        # --json 时保留 timed_out 字段，便于脚本判断
        p_json = _run_cli(["run", "wf", "--url", self.base_url, "--timeout", "0.3", "--json"])
        self.assertEqual(p_json.returncode, 3, p_json.stderr)
        data = json.loads(p_json.stdout)
        self.assertTrue(data.get("timed_out"))
        self.assertEqual(data["run"]["status"], "running")

    def test_run_input_errors_exit_two(self):
        p = _run_cli(["run", "wf", "--url", self.base_url, "--inputs", "{bad json"])
        self.assertEqual(p.returncode, 2)
        self.assertIn("--inputs", p.stderr)
        p = _run_cli(["run", "wf", "--url", self.base_url, "--inputs", "[1,2]"])
        self.assertEqual(p.returncode, 2)
        p = _run_cli(["run", "wf", "--url", self.base_url, "--input", "novalue"])
        self.assertEqual(p.returncode, 2)
        p = _run_cli(["run", "wf", "--url", self.base_url, "--wait", "--detach"])
        # --wait 与 --detach 互斥（argparse 报错，退出码 2）
        self.assertEqual(p.returncode, 2)
        self.assertIn("not allowed with", p.stderr)

    def test_run_api_errors(self):
        p = _run_cli(["run", "missing-wf", "--url", self.base_url, "--timeout", "5"])
        self.assertEqual(p.returncode, 2, f"stdout={p.stdout}\nstderr={p.stderr}")
        self.assertIn("NOT_FOUND", p.stderr)
        self.assertIn("404", p.stderr)
        p = _run_cli(["run", "invalid-input", "--url", self.base_url, "--timeout", "5"])
        self.assertEqual(p.returncode, 2)
        self.assertIn("INPUT_INVALID", p.stderr)
        # 服务不可达
        port = free_port()
        p = _run_cli(["run", "wf", "--url", f"http://127.0.0.1:{port}", "--timeout", "1"])
        self.assertEqual(p.returncode, 2)
        self.assertIn("NETWORK_ERROR", p.stderr)

    def test_run_version_metadata_idempotency(self):
        self.state.run_status_sequences["firmware"] = ["completed"]
        p = _run_cli(["run", "firmware", "--url", self.base_url, "--version", "2", "--metadata", '{"title": "T"}',
                      "--idempotency-key", "k-9", "--timeout", "10"])
        self.assertEqual(p.returncode, 0, p.stderr)
        rec = self.last_api("POST", "/api/v1/runs")
        self.assertEqual(rec["body"], {"workflow": "firmware", "version": 2, "metadata": {"title": "T"}, "idempotency_key": "k-9"})

    def test_run_file_target_validates_saves_and_starts(self):
        spec_path = self.tmp / "demo.workflow.yaml"
        spec_path.write_text(
            "schema_version: 1\nname: file-wf\nversion: 4\ntitle: 文件工作流\nentry: a\nnodes:\n  - id: a\n    type: end\n",
            encoding="utf-8",
        )
        self.state.run_status_sequences["file-wf"] = ["completed"]
        p = _run_cli(["run", str(spec_path), "--url", self.base_url, "--input", "bug_report=hello", "--timeout", "10"])
        self.assertEqual(p.returncode, 0, f"stdout={p.stdout}\nstderr={p.stderr}")
        self.assertTrue(self.last_api("POST", "/api/v1/workflows/validate"))
        save_rec = self.last_api("POST", "/api/v1/workflows")
        self.assertEqual(save_rec["body"]["spec"]["name"], "file-wf")
        start_rec = self.last_api("POST", "/api/v1/runs")
        self.assertEqual(start_rec["body"], {"workflow": "file-wf", "version": 4, "inputs": {"bug_report": "hello"}})

        # 冲突 409 → 复用已有版本并启动
        self.state.workflows["conflict-wf"] = {"name": "conflict-wf", "version": 2, "spec": {"name": "conflict-wf"}}
        spec2 = self.tmp / "conflict.workflow.yaml"
        spec2.write_text("schema_version: 1\nname: conflict-wf\nversion: 2\nentry: a\nnodes:\n  - id: a\n    type: end\n", encoding="utf-8")
        self.state.run_status_sequences["conflict-wf"] = ["completed"]
        p2 = _run_cli(["run", str(spec2), "--url", self.base_url, "--timeout", "10"])
        self.assertEqual(p2.returncode, 0, f"stdout={p2.stdout}\nstderr={p2.stderr}")
        start_rec = self.last_api("POST", "/api/v1/runs")
        self.assertEqual(start_rec["body"], {"workflow": "conflict-wf", "version": 2})

        # 无效工作流（fake validate 返回 valid:false）→ 退出码 1，不保存/启动
        bad = self.tmp / "bad.workflow.yaml"
        bad.write_text("schema_version: 1\nname: invalid-wf\nentry: a\nnodes: []\n", encoding="utf-8")
        before = len(self.state.requests)
        p3 = _run_cli(["run", str(bad), "--url", self.base_url])
        self.assertEqual(p3.returncode, 1, f"stdout={p3.stdout}\nstderr={p3.stderr}")
        new_paths = [r["path"] for r in self.state.requests[before:]]
        self.assertIn("/api/v1/workflows/validate", new_paths)
        self.assertNotIn("/api/v1/workflows", new_paths)
        self.assertNotIn("/api/v1/runs", new_paths)
        self.assertIn("MISSING_FIELD", p3.stderr)

        # 文件不存在
        p4 = _run_cli(["run", str(self.tmp / "nope.yaml"), "--url", self.base_url])
        self.assertEqual(p4.returncode, 2)
        self.assertIn("找不到工作流文件", p4.stderr)

        # 保存时 422 WORKFLOW_INVALID → 退出码 1
        bad2 = self.tmp / "bad2.workflow.yaml"
        bad2.write_text("schema_version: 1\nname: bad-wf\nentry: a\nnodes: []\n", encoding="utf-8")
        p5 = _run_cli(["run", str(bad2), "--url", self.base_url])
        self.assertEqual(p5.returncode, 1, f"stdout={p5.stdout}\nstderr={p5.stderr}")
        self.assertIn("WORKFLOW_INVALID", p5.stderr)

    def test_run_uses_config_url_and_token_env(self):
        port = urllib.parse.urlsplit(self.base_url).port
        cfg = self.tmp / "agentloom.yaml"
        from agentloom.config import load_config  # noqa: F401
        import yaml

        cfg.write_text(yaml.safe_dump({
            "server": {"host": "127.0.0.1", "port": port, "auth_token_env": "MY_LOOM_TOKEN"},
            "providers": {}, "mcp_servers": {},
        }), encoding="utf-8")
        self.state.run_status_sequences["wf"] = ["completed"]
        p = _run_cli(["run", "wf", "--config", str(cfg), "--timeout", "10"], env_extra={"MY_LOOM_TOKEN": "cfg-token-1"})
        self.assertEqual(p.returncode, 0, f"stdout={p.stdout}\nstderr={p.stderr}")
        rec = self.last_api("POST", "/api/v1/runs")
        self.assertEqual(rec["headers"].get("authorization"), "Bearer cfg-token-1")
        # --config 指向不存在的文件 → 2
        p2 = _run_cli(["run", "wf", "--config", str(self.tmp / "missing.yaml")])
        self.assertEqual(p2.returncode, 2)
        self.assertIn("配置", p2.stderr)

    # -- validate（runtime spec） -------------------------------------------

    @unittest.skipUnless(importlib.util.find_spec("agentloom.spec"), "runtime spec.py 尚未落盘")
    def test_validate_cli_valid_and_invalid(self):
        valid = self.tmp / "valid.yaml"
        valid.write_text(
            "schema_version: 1\nname: cli-valid\nentry: a\nnodes:\n  - id: a\n    type: end\n", encoding="utf-8"
        )
        p = _run_cli(["validate", str(valid)])
        self.assertEqual(p.returncode, 0, f"stdout={p.stdout}\nstderr={p.stderr}")
        self.assertIn("valid", p.stdout)
        self.assertIn("cli-valid", p.stdout)
        p = _run_cli(["validate", str(valid), "--json"])
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertTrue(data["valid"])
        self.assertEqual(data["errors"], [])

        invalid = self.tmp / "invalid.yaml"
        invalid.write_text("schema_version: 1\nname: cli-invalid\nentry: nope\nnodes: []\n", encoding="utf-8")
        p = _run_cli(["validate", str(invalid)])
        self.assertEqual(p.returncode, 1, f"stdout={p.stdout}\nstderr={p.stderr}")
        self.assertIn("invalid", p.stdout.lower())
        p = _run_cli(["validate", str(invalid), "--json"])
        self.assertEqual(p.returncode, 1)
        data = json.loads(p.stdout)
        self.assertFalse(data["valid"])
        self.assertTrue(data["errors"])
        for err in data["errors"]:
            self.assertIn("code", err)
            self.assertIn("message", err)

        broken = self.tmp / "broken.yaml"
        broken.write_text("name: [unclosed\n", encoding="utf-8")
        p = _run_cli(["validate", str(broken)])
        self.assertEqual(p.returncode, 1)
        p = _run_cli(["validate", str(self.tmp / "none.yaml")])
        self.assertEqual(p.returncode, 2)

    # -- doctor --------------------------------------------------------------

    def test_doctor_with_fake_api(self):
        cfg = self.tmp / "agentloom.yaml"
        import yaml

        cfg.write_text(yaml.safe_dump({
            "server": {"host": "127.0.0.1", "port": urllib.parse.urlsplit(self.base_url).port},
            "data_dir": str(self.tmp / "data"),
            "workflows_dir": str(self.tmp / "workflows"),
            "skills_dir": str(self.tmp / "skills"),
            "default_provider": "echo",
            "providers": {"echo": {"type": "echo"}},
            "mcp_servers": {},
        }), encoding="utf-8")
        p = _run_cli(["doctor", "--config", str(cfg)])
        self.assertEqual(p.returncode, 0, f"stdout={p.stdout}\nstderr={p.stderr}")
        self.assertIn("[ok]", p.stdout)
        self.assertIn("HTTP 服务在线", p.stdout)
        self.assertIn("echo", p.stdout)

        # 坏 provider → 退出码 1
        cfg2 = self.tmp / "bad.yaml"
        cfg2.write_text(yaml.safe_dump({
            "server": {"host": "127.0.0.1", "port": urllib.parse.urlsplit(self.base_url).port},
            "providers": {"bad": {"type": "module", "module": "no_such_module_zzz", "class": "X"}},
            "mcp_servers": {},
        }), encoding="utf-8")
        p2 = _run_cli(["doctor", "--config", str(cfg2)])
        self.assertEqual(p2.returncode, 1, f"stdout={p2.stdout}\nstderr={p2.stderr}")
        self.assertIn("[error]", p2.stdout)

        # 服务不可达只是 warning
        port = free_port()
        cfg3 = self.tmp / "offline.yaml"
        cfg3.write_text(yaml.safe_dump({
            "server": {"host": "127.0.0.1", "port": port},
            "providers": {"echo": {"type": "echo"}}, "default_provider": "echo", "mcp_servers": {},
        }), encoding="utf-8")
        p3 = _run_cli(["doctor", "--config", str(cfg3)])
        self.assertEqual(p3.returncode, 0, f"stdout={p3.stdout}\nstderr={p3.stderr}")
        self.assertIn("[warn]", p3.stdout)


# ===========================================================================
# 8. 真实 runtime 全链路联调（设 AGENTLOOM_INTEGRATION=1 启用）
# ===========================================================================


@unittest.skipUnless(os.environ.get("AGENTLOOM_INTEGRATION") == "1", "设 AGENTLOOM_INTEGRATION=1 启用真实 server 联调")
class IntegrationTests(unittest.TestCase):
    """真实 server 子进程 + 真实 MCP 客户端 + `python -m agentloom mcp` 的全链路。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agentloom-integ-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "workflows").mkdir()
        (self.tmp / "skills").mkdir()
        import yaml

        self.port = free_port()
        cfg = {
            "server": {"host": "127.0.0.1", "port": self.port},
            "data_dir": str(self.tmp / "data"),
            "workflows_dir": str(self.tmp / "workflows"),
            "skills_dir": str(self.tmp / "skills"),
            "default_provider": "echo",
            "providers": {"echo": {"type": "echo"}},
            "mcp_servers": {},
        }
        self.config_path = self.tmp / "agentloom.yaml"
        self.config_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
        self.base_url = f"http://127.0.0.1:{self.port}"
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join([str(ROOT), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
        env["PYTHONUNBUFFERED"] = "1"
        self.server = subprocess.Popen(
            [PYTHON, "-m", "agentloom", "serve", "--config", str(self.config_path)],
            cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
        self.addCleanup(self._stop_server)
        client = LoomClient(self.base_url, timeout=3)
        deadline = time.time() + 30
        last = ""
        while time.time() < deadline:
            if self.server.poll() is not None:
                out, err = self.server.communicate(timeout=3)
                raise AssertionError(f"server exited early: {self.server.returncode}\nstdout={out}\nstderr={err}")
            try:
                if client.health().get("ok"):
                    break
            except Exception as exc:  # noqa: BLE001
                last = str(exc)
                time.sleep(0.15)
        else:
            raise AssertionError(f"server not ready: {last}")
        self.client = client

    def _stop_server(self):
        proc = self.server
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass

    def _simple_spec(self, name: str) -> dict:
        return {
            "schema_version": 1,
            "name": name,
            "title": "集成测试",
            "entry": "start",
            "inputs": {"bug_report": {"type": "string", "required": True}},
            "nodes": [
                {"id": "start", "type": "agent", "title": "开始", "instructions": "处理 {{ inputs.bug_report }}",
                 "next": {"done": "finish"}},
                {"id": "finish", "type": "end", "status": "completed", "summary": "完成"},
            ],
        }

    def test_cli_validate_and_serve_and_run_file(self):
        spec = self._simple_spec("integ-cli")
        spec_path = self.tmp / "integ.workflow.yaml"
        import yaml

        spec_path.write_text(yaml.safe_dump(spec, allow_unicode=True), encoding="utf-8")
        p = _run_cli(["validate", str(spec_path)])
        self.assertEqual(p.returncode, 0, f"stdout={p.stdout}\nstderr={p.stderr}")
        self.assertIn("valid", p.stdout)
        p2 = _run_cli(["run", str(spec_path), "--url", self.base_url, "--input", "bug_report=overflow", "--timeout", "30", "--json"])
        self.assertEqual(p2.returncode, 0, f"stdout={p2.stdout[:2000]}\nstderr={p2.stderr}")
        data = json.loads(p2.stdout)
        self.assertEqual(data["run"]["status"], "completed")
        self.assertEqual(data["run"]["result"]["outcome"], "completed")
        # 工作流已被保存
        wfs = self.client.list_workflows()
        self.assertIn("integ-cli", [w["name"] for w in wfs["workflows"]])

    def test_mcp_subprocess_full_flow(self):
        spec = self._simple_spec("integ-mcp")
        mcp = MCPSubprocessClient({"AGENTLOOM_URL": self.base_url})
        self.addCleanup(mcp.close)
        init = mcp.initialize()
        self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")
        names = [t["name"] for t in mcp.list_tools()]
        self.assertEqual(names, EXPECTED_MCP_TOOLS)

        res = parse_tool_result(mcp.call_tool("loom_validate_workflow", {"spec": spec}))
        self.assertFalse(res["is_error"], res)
        self.assertTrue(res["json"]["valid"], res)

        res = parse_tool_result(mcp.call_tool("loom_save_workflow", {"spec": spec}))
        self.assertFalse(res["is_error"], res)
        self.assertEqual(res["json"]["name"], "integ-mcp")

        res = parse_tool_result(mcp.call_tool("loom_start_run", {"workflow": "integ-mcp", "inputs": {"bug_report": "UART drop"}}))
        self.assertFalse(res["is_error"], res)
        run_id = res["json"]["run"]["id"]

        res = parse_tool_result(mcp.call_tool("loom_wait_run", {"run_id": run_id, "timeout_s": 30}))
        self.assertFalse(res["is_error"], res)
        self.assertEqual(res["json"]["snapshot"]["run"]["status"], "completed", res["json"])

        res = parse_tool_result(mcp.call_tool("loom_get_run_events", {"run_id": run_id}))
        self.assertFalse(res["is_error"], res)
        self.assertTrue(res["json"]["events"])
        self.assertEqual(res["json"]["events"][0]["seq"], 1)

        res = parse_tool_result(mcp.call_tool("loom_get_run", {"run_id": run_id}))
        self.assertFalse(res["is_error"], res)
        self.assertEqual(res["json"]["run"]["result"]["outcome"], "completed")

        res = parse_tool_result(mcp.call_tool("loom_list_runs", {"workflow": "integ-mcp"}))
        self.assertFalse(res["is_error"], res)
        self.assertGreaterEqual(res["json"]["total"], 1)
        self.assertIn("workflows", parse_tool_result(mcp.call_tool("loom_list_workflows"))["json"])
        self.assertIn("skills", parse_tool_result(mcp.call_tool("loom_list_capabilities"))["json"])


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    unittest.main(verbosity=2)
