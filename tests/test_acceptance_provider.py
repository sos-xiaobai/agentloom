"""Acceptance: OpenAI-compatible Provider adapter against a local fake HTTP server.

Verifies the tool-calling loop, message shapes, usage mapping, JSON-envelope
parsing/retry, 8-round limit, tool-error fed back to the model, HTTP error
handling and API-key redaction.  No real network / real LLM is used.

Covers docs/contracts.md §8 "OpenAI-compatible Provider" and §10.
"""
from __future__ import annotations

import http.server
import json
import re
import threading
import time
import unittest

import helpers
from helpers import AcceptanceCase, agent, end, wf


def resp(outcome="done", **extra):
    body = {"outcome": outcome}
    body.update(extra)
    return {"action": "respond", "response": body}


class OpenAIStub:
    """Tiny local OpenAI-compatible /chat/completions server with scripted replies."""

    def __init__(self, script=None, default=None):
        self.script = list(script or [])
        self.default = default
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:
                    body = None
                with stub.lock:
                    idx = len(stub.requests)
                    stub.requests.append(
                        {
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": body,
                            "raw": raw.decode("utf-8", "replace"),
                            "ts": time.time(),
                        }
                    )
                    item = stub.script[idx] if idx < len(stub.script) else stub.default
                if callable(item):
                    item = item(body, idx)
                if item is None:
                    item = {"status": 200, "body": chat(content='{"outcome":"done","summary":"default" }')}
                status = int(item.get("status", 200))
                payload = item.get("body")
                if isinstance(payload, (dict, list)):
                    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                elif isinstance(payload, str):
                    data = payload.encode("utf-8")
                else:
                    data = b""
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def log_message(self, fmt, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="openai-stub", daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass


def chat(content=None, tool_calls=None, usage=None, finish_reason=None):
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
        message["content"] = None
        finish_reason = "tool_calls"
    return {
        "id": "chatcmpl-stub",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": "fake-model",
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason or "stop"}],
        "usage": usage or {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }


def chat_response(content=None, tool_calls=None, usage=None):
    return {"status": 200, "body": chat(content=content, tool_calls=tool_calls, usage=usage)}


def tool_call_for(body, *, description_contains, arguments, call_id="call_1"):
    """Build a tool_call response for the sanitized function name exposed in the request."""
    tools = body.get("tools") or []
    chosen = None
    for t in tools:
        fn = t.get("function") or {}
        if description_contains.lower() in str(fn.get("description", "")).lower():
            chosen = fn.get("name")
            break
    if chosen is None and tools:
        chosen = (tools[0].get("function") or {}).get("name")
    assert chosen, f"no tools were sent in the OpenAI request: {body.get('tools')!r}"
    return chat(
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {"name": chosen, "arguments": json.dumps(arguments, ensure_ascii=False)},
            }
        ]
    )


def tool_roundtrip_callable(description_contains, arguments, call_id="call_1", usage=None):
    def _f(body, idx):
        return chat_response(tool_calls=tool_call_for(body, description_contains=description_contains, arguments=arguments, call_id=call_id)["choices"][0]["message"]["tool_calls"], usage=usage or {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18})

    return _f


class OpenAIProviderTests(AcceptanceCase):
    KEY = "super-secret-key-123"

    def _env(self, script=None, default=None, *, provider_spec=None, api_env="FAKE_OPENAI_KEY", api_key=None):
        stub = OpenAIStub(script=script, default=default)
        self.addCleanup(stub.close)
        env = self.make_env()
        env.extra_env["FAKE_OPENAI_KEY"] = api_key if api_key is not None else self.KEY
        providers = {
            "fake": {"type": "module", "module": "fake_provider", "class": "FakeProvider"},
            "oai": provider_spec
            or {
                "type": "openai_compatible",
                "base_url": stub.base_url,
                "api_key_env": api_env,
                "model": "fake-model",
                "timeout_s": 20,
            },
        }
        env.write_config(providers=providers, default_provider="fake")
        env.start()
        return env, stub

    def test_tool_calling_roundtrip_message_shapes_usage_and_key_redaction(self):
        env, stub = self._env(
            script=[
                tool_roundtrip_callable("Echo back text", {"text": "hi from openai"}),
                chat_response(
                    content=json.dumps({"outcome": "done", "summary": "openai tool roundtrip", "data": {"echo": "hi from openai"}}),
                    usage={"prompt_tokens": 20, "completion_tokens": 9, "total_tokens": 29},
                ),
            ]
        )
        name = "oai-tool"
        spec = wf(
            name,
            [
                agent("start", next={"done": "finish"}, provider="oai", capabilities=["mcp:test/*"], instructions="Call the echo tool, then finish."),
                end("finish"),
            ],
            entry="start",
        )
        env.save_workflow_ok(spec)
        run_id = env.start_run(name)
        snap = env.wait_completed(run_id, timeout=25)
        result = snap["run"]["result"]
        self.assertEqual(result["data"], {"echo": "hi from openai"})
        self.assertIn("openai tool roundtrip", helpers.node_of(snap, "start").get("last_summary") or "")

        # usage mapping: prompt_tokens/completion_tokens across rounds are accumulated
        usage = snap["run"]["usage"]
        self.assertEqual(usage["input_tokens"], 31, f"usage input should be 11+20: {usage}")
        self.assertEqual(usage["output_tokens"], 16, f"usage output should be 7+9: {usage}")
        self.assertEqual(usage["tokens"], 47, f"usage tokens: {usage}")
        self.assertEqual(usage["agent_calls"], 1)
        attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual(len(attempts), 1)
        tool_calls = attempts[0].get("tool_calls") or []
        self.assertTrue(any(tc.get("capability") == "mcp:test/echo" and tc.get("ok") for tc in tool_calls), f"attempt.tool_calls: {tool_calls!r}")

        # fixture MCP server really received the echo call
        self.assertIn("echo", [c.get("tool") for c in env.mcp_calls()])

        # HTTP request shapes
        self.assertEqual(len(stub.requests), 2, f"expected 2 chat rounds, got {len(stub.requests)}")
        for i, r in enumerate(stub.requests):
            self.assertTrue(r["path"].endswith("/chat/completions"), f"round {i} path: {r['path']}")
            self.assertEqual(r["path"], "/v1/chat/completions", f"base_url + /chat/completions expected, got {r['path']}")
            self.assertEqual(r["headers"].get("authorization"), f"Bearer {self.KEY}", f"round {i} Authorization header")
            self.assertEqual(r["body"].get("model"), "fake-model")
            roles = [m.get("role") for m in r["body"].get("messages", [])]
            self.assertEqual(roles[:2], ["system", "user"], f"round {i} messages should start with system+user: {roles}")
            tools = r["body"].get("tools")
            self.assertTrue(tools, f"round {i} should carry converted tools")
            for t in tools:
                fn = t.get("function") or {}
                self.assertEqual(t.get("type"), "function")
                self.assertRegex(fn.get("name", ""), r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$", f"tool function name must be sanitized: {fn.get('name')!r}")
                self.assertIn("parameters", fn)
                self.assertTrue(fn.get("description"))
        second = stub.requests[1]["body"]["messages"]
        roles2 = [m.get("role") for m in second]
        self.assertIn("assistant", roles2, f"second round must include the assistant tool_calls message: {roles2}")
        self.assertIn("tool", roles2, f"second round must include the tool result message: {roles2}")
        assistant = next(m for m in second if m.get("role") == "assistant")
        self.assertTrue(assistant.get("tool_calls"), "assistant message should echo tool_calls")
        tool_msg = next(m for m in second if m.get("role") == "tool")
        self.assertEqual(tool_msg.get("tool_call_id"), "call_1")
        self.assertIn("hi from openai", tool_msg.get("content", ""), f"tool message should be the result JSON: {tool_msg.get('content', '')[:500]}")
        self.assertTrue(tool_msg.get("content", "").strip().startswith("{"), "tool result content should be a JSON object string")

        # API key never leaks into API responses, snapshots, events or server logs
        blobs = {
            "snapshot": json.dumps(snap, ensure_ascii=False),
            "events": env.events(run_id, limit=5000).text,
            "meta": env.request("GET", "/api/v1/meta").text,
            "runs": env.request("GET", "/api/v1/runs").text,
            "logs": env.logs_tail(8000),
        }
        for where, blob in blobs.items():
            self.assertNotIn(self.KEY, blob, f"API key leaked into {where}")

    def test_invalid_content_is_retried_and_envelope_fields_required(self):
        env, stub = self._env(
            script=[
                chat_response(content="this is not JSON at all"),
                chat_response(content="[]"),
                chat_response(content='{"foo": "bar"}'),
                chat_response(content=json.dumps({"outcome": "done", "summary": "valid after retries", "data": {"ok": True}})),
            ]
        )
        name = "oai-retry"
        spec = wf(
            name,
            [agent("start", next={"done": "finish"}, provider="oai", max_attempts=4, backoff_s=0, timeout_s=20), end("finish")],
            entry="start",
        )
        env.save_workflow_ok(spec)
        run_id = env.start_run(name)
        snap = env.wait_completed(run_id, timeout=25)
        self.assertEqual(len(stub.requests), 4, f"invalid JSON / non-object / no-envelope content must each raise retryable ProviderError: requests={len(stub.requests)}")
        attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual(len(attempts), 4, f"attempts: {[a.get('status') for a in attempts]}")
        self.assertEqual([a["status"] for a in attempts], ["failed", "failed", "failed", "completed"])
        for a in attempts[:3]:
            err = json.dumps(a.get("error"), ensure_ascii=False).lower()
            self.assertTrue(any(tok in err for tok in ("provider", "json", "parse", "envelope", "修复", "invalid", "object")), f"error should explain the parse failure: {a.get('error')!r}")
            self.assertEqual((a.get("error") or {}).get("code"), "PROVIDER_ERROR", f"output parsing failures should surface as retryable PROVIDER_ERROR: {a.get('error')!r}")
        self.assertEqual(snap["run"]["result"]["data"], {"ok": True})
        # each provider call is a fresh system+user request (no leaked conversation between attempts)
        for r in stub.requests:
            self.assertEqual([m.get("role") for m in r["body"]["messages"]][:2], ["system", "user"])

    def test_http_500_is_retryable_and_error_body_key_is_redacted(self):
        env, stub = self._env(
            script=[
                {
                    "status": 500,
                    "body": {"error": {"message": f"upstream exploded with key {self.KEY} and Bearer {self.KEY}"}},
                },
                chat_response(content=json.dumps({"outcome": "done", "summary": "recovered after 500", "data": {"ok": True}})),
            ]
        )
        name = "oai-500"
        spec = wf(
            name,
            [agent("start", next={"done": "finish"}, provider="oai", max_attempts=2, backoff_s=0, timeout_s=20), end("finish")],
            entry="start",
        )
        env.save_workflow_ok(spec)
        run_id = env.start_run(name)
        snap = env.wait_completed(run_id, timeout=25)
        self.assertEqual(len(stub.requests), 2, "HTTP 500 must be retried")
        attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual([a["status"] for a in attempts], ["failed", "completed"])
        err = json.dumps(attempts[0].get("error"), ensure_ascii=False)
        self.assertTrue(any(tok in err.lower() for tok in ("500", "http", "upstream", "server")), f"attempt error should describe the HTTP failure: {err[:500]}")
        for where, blob in {
            "attempt": err,
            "snapshot": json.dumps(snap, ensure_ascii=False),
            "events": env.events(run_id, limit=5000).text,
            "logs": env.logs_tail(8000),
        }.items():
            self.assertNotIn(self.KEY, blob, f"API key leaked into {where} after an upstream error")
        self.assertEqual(snap["run"]["result"]["data"], {"ok": True})

    def test_tool_calling_loop_stops_after_eight_rounds(self):
        always_call = lambda body, idx: chat_response(
            tool_calls=tool_call_for(body, description_contains="Echo back text", arguments={"text": f"round {idx}"}, call_id=f"call_{idx}")["choices"][0]["message"]["tool_calls"]
        )
        env, stub = self._env(script=[always_call] * 10, default=chat_response(content='{"outcome":"done","summary":"unexpected default"}'))
        name = "oai-loop-limit"
        spec = wf(
            name,
            [
                agent("start", next={"done": "finish", "error": "recover"}, provider="oai", capabilities=["mcp:test/*"], max_attempts=1, backoff_s=0, timeout_s=30),
                agent("recover", next={"done": "finish"}),
                end("finish"),
            ],
            entry="start",
        )
        env.save_workflow_ok(spec)
        env.set_scenario({"nodes": {"recover": {"steps": [resp("done", summary="recovered after tool-loop limit", data={"recovered": True})]}}})
        run_id = env.start_run(name)
        snap = env.wait_completed(run_id, timeout=30)
        self.assertEqual(len(stub.requests), 8, f"provider must stop after at most 8 chat rounds, got {len(stub.requests)}")
        self.assertEqual(len(env.requests("recover")), 1, "exhausting the tool-calling loop must raise a retryable error -> next.error")
        attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual(len(attempts), 1)
        err = json.dumps(attempts[0].get("error"), ensure_ascii=False)
        self.assertTrue(any(tok in err.lower() for tok in ("8", "tool", "round", "loop", "轮")), f"error should mention the tool-calling limit: {err[:600]}")
        self.assertEqual(snap["run"]["result"]["data"], {"recovered": True})
        self.assertFalse(helpers.open_blockers(snap))

    def test_tool_error_result_is_fed_back_and_loop_continues(self):
        env, stub = self._env(
            script=[
                tool_roundtrip_callable("Always fail with isError", {"message": "simulated tool failure"}),
                chat_response(content=json.dumps({"outcome": "done", "summary": "handled tool failure", "data": {"continued": True}})),
            ]
        )
        name = "oai-tool-error"
        spec = wf(
            name,
            [agent("start", next={"done": "finish"}, provider="oai", capabilities=["mcp:test/*"], max_attempts=1, backoff_s=0, timeout_s=20), end("finish")],
            entry="start",
        )
        env.save_workflow_ok(spec)
        run_id = env.start_run(name)
        snap = env.wait_completed(run_id, timeout=25)
        self.assertEqual(len(stub.requests), 2, "a tool isError result must be fed back to the model as a tool message and the loop continues")
        msgs = stub.requests[1]["body"]["messages"]
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        content = tool_msgs[0].get("content", "")
        self.assertTrue(
            any(tok in content for tok in ("simulated tool failure", "TOOL_FAILED", "is_error")),
            f"tool error JSON should be fed back to the model: {content[:500]}",
        )
        self.assertIn("fail", [c.get("tool") for c in env.mcp_calls()])
        self.assertEqual(snap["run"]["result"]["data"], {"continued": True})
        self.assertEqual([a["status"] for a in helpers.node_of(snap, "start")["attempts"]], ["completed"])

    def test_missing_api_key_env_fails_cleanly(self):
        env, stub = self._env(
            script=[],
            provider_spec={
                "type": "openai_compatible",
                "base_url": "http://127.0.0.1:9/v1",
                "api_key_env": "VERIFY_OPENAI_KEY_NOT_SET_XYZ",
                "model": "fake-model",
                "timeout_s": 5,
            },
        )
        name = "oai-nokey"
        spec = wf(
            name,
            [
                agent("start", next={"done": "finish", "error": "recover"}, provider="oai", max_attempts=1, backoff_s=0, timeout_s=10),
                agent("recover", next={"done": "finish"}),
                end("finish"),
            ],
            entry="start",
        )
        env.save_workflow_ok(spec)
        env.set_scenario({"nodes": {"recover": {"steps": [resp("done", summary="no-key handled", data={"handled": True})]}}})
        run_id = env.start_run(name)
        snap = env.wait_completed(run_id, timeout=20)
        attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual(len(attempts), 1)
        err = json.dumps(attempts[0].get("error"), ensure_ascii=False)
        self.assertTrue(any(tok in err.lower() for tok in ("api", "key", "env", "VERIFY_OPENAI_KEY_NOT_SET_XYZ".lower())), f"missing api key env should give a clear error: {err[:500]}")
        self.assertEqual(len(stub.requests), 0, "no HTTP request may be sent when the API key is missing")
        self.assertEqual(snap["run"]["result"]["data"], {"handled": True})


if __name__ == "__main__":
    unittest.main()
