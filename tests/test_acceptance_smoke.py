"""Smoke tests: the harness works against a real server process.

These are the first tests to run once the runtime lands; every other module
assumes this basic loop (start server -> validate -> save -> run -> completed)
works.  If these fail, report the harness/environment failure before blaming
individual features.
"""
from __future__ import annotations

import json
import time
import unittest

import helpers
from helpers import AcceptanceCase, agent, end, simple_flow, wf


class SmokeTests(AcceptanceCase):
    def test_health_meta_and_capabilities(self):
        env = self.make_env()
        env.start()
        health = env.request("GET", env.health_path or "/api/v1/health")
        self.assertEqual(health.status, 200, f"health: {health!r}")
        data = health.json()
        self.assertIsInstance(data, dict)
        self.assertEqual(data.get("ok"), True, f"health payload: {data!r}")
        self.assertIn("framework", data)
        self.assertIn("version", data)
        self.assertIn("time", data)

        meta = env.request("GET", "/api/v1/meta")
        self.assertEqual(meta.status, 200, f"meta: {meta!r}")
        mdata = meta.json()
        self.assertIsInstance(mdata, dict)
        self.assertTrue(mdata, "meta must not be empty")

        caps = env.request("GET", "/api/v1/capabilities")
        self.assertEqual(caps.status, 200, f"capabilities: {caps!r}")
        cdata = caps.json()
        self.assertIsInstance(cdata, dict)
        # the fixture MCP server is configured; skills may be empty
        self.assertTrue("skills" in cdata or "mcp_servers" in cdata or "mcp" in cdata, f"capabilities shape: {cdata!r}")

    def test_minimal_validate_save_run_complete(self):
        env = self.make_env()
        env.start()
        env.set_scenario(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {
                                "action": "respond",
                                "response": {
                                    "outcome": "done",
                                    "summary": "smoke complete",
                                    "data": {"answer": 42},
                                },
                            }
                        ]
                    }
                }
            }
        )
        spec = simple_flow("smoke-flow")
        v = env.validate(spec)
        self.assertEqual(v.status, 200, f"validate: {v!r}")
        vdata = v.json()
        self.assertEqual(vdata.get("valid"), True, f"validate payload: {vdata!r}")

        saved = env.save_workflow(spec)
        self.assertIn(saved.status, (200, 201), f"save: {saved!r}")
        self.assertEqual(saved.json().get("name"), "smoke-flow")

        resp = env.create_run("smoke-flow")
        self.assertIn(resp.status, (200, 202), f"create run: {resp!r}")
        run_id = resp.json()["run"]["id"]
        self.assertTrue(run_id.startswith("run_"), f"unexpected run id: {run_id!r}")

        snap = env.wait_completed(run_id, timeout=25)
        run = snap["run"]
        self.assertEqual(run["status"], "completed", helpers.snapshot_summary(snap))
        self.assertIsNotNone(run["result"], "completed run must have result")
        self.assertEqual(run["result"].get("outcome"), "completed")
        self.assertEqual(run["result"].get("data"), {"answer": 42}, f"result.data: {run['result']!r}")
        self.assertEqual(run["usage"]["steps"], 1)
        self.assertGreaterEqual(run["usage"]["agent_calls"], 1)

        # events must be strictly contiguous from 1
        ev = env.events(run_id)
        self.assertEqual(ev.status, 200, f"events: {ev!r}")
        events = ev.json()["events"]
        self.assertContinuousSeq(events)
        types = [e["type"] for e in events]
        for required in ("run.created", "run.started", "node.started", "node.completed", "run.completed"):
            self.assertIn(required, types, f"missing event type {required}: {types}")
        self.assertEqual(ev.json().get("last_seq"), events[-1]["seq"])

        # fake provider recorded exactly one request with the expected bits
        reqs = env.requests("start")
        self.assertEqual(len(reqs), 1, f"expected 1 provider call, got {reqs!r}")
        self.assertEqual(reqs[0]["attempt"], 1)
        self.assertEqual(reqs[0]["visit"], 1)
        self.assertIn("system_prompt", reqs[0])
        self.assertIn("user_prompt", reqs[0])

    def test_sse_snapshot_then_updates_then_close(self):
        env = self.make_env()
        env.start()
        env.set_scenario(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {"action": "sleep", "seconds": 0.25, "response": {"outcome": "done", "summary": "slow ok"}}
                        ]
                    }
                }
            }
        )
        env.save_workflow_ok(simple_flow("sse-smoke"))
        run_id = env.start_run("sse-smoke")
        stream = env.sse(run_id, after_seq=0)
        try:
            self.assertEqual(stream.status, 200, f"SSE connect failed: {stream.error}")
            self.assertIn("text/event-stream", stream.headers.get("content-type", ""), f"SSE headers: {stream.headers}")
            first = stream.wait_for(lambda e: e["event"] == "snapshot", timeout=8)
            snap = first["data"]
            self.assertIsInstance(snap, dict)
            self.assertIn("run", snap, f"snapshot event must carry RunSnapshot: {str(snap)[:300]}")
            terminal = stream.wait_for(
                lambda e: e["event"] == "update" and isinstance(e["data"], dict) and e["data"].get("type") == "run.completed",
                timeout=12,
            )
            self.assertGreater(terminal["data"]["seq"], 0)
            closed = stream.wait_eof(timeout=3.0)
            self.assertTrue(closed, "SSE stream should close after the run reaches a terminal state")
        finally:
            stream.close()


if __name__ == "__main__":
    unittest.main()
