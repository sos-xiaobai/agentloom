"""Acceptance: AgentLoom stdio MCP server — protocol handshake, tools/list,
tool error semantics, and the full loom_* chain over a real HTTP control plane.

Covers docs/contracts.md §8 (MCP server), §10 MCP bullets.  The MCP server is
stateless: each test spawns `python -m agentloom mcp` and talks newline-delimited
JSON-RPC to it while it proxies to the real server subprocess.
"""
from __future__ import annotations

import json
import time
import unittest

import helpers
from helpers import AcceptanceCase, agent, end, gate, open_blockers, snapshot_summary, tool_node, wf

EXPECTED_TOOLS = {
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
}

REQUIRED_ARGS = {
    "loom_get_workflow": ["name"],
    "loom_validate_workflow": ["spec"],
    "loom_save_workflow": ["spec"],
    "loom_start_run": ["workflow"],
    "loom_get_run": ["run_id"],
    "loom_wait_run": ["run_id"],
    "loom_pause_run": ["run_id"],
    "loom_resume_run": ["run_id"],
    "loom_cancel_run": ["run_id"],
    "loom_steer_run": ["run_id", "message"],
    "loom_retry_run": ["run_id"],
    "loom_decide_gate": ["run_id", "blocker_id", "decision"],
    "loom_get_artifact": ["artifact_id"],
    "loom_get_run_events": ["run_id"],
}


def resp(outcome="done", **extra):
    body = {"outcome": outcome}
    body.update(extra)
    return {"action": "respond", "response": body}


def mcp_call(mcp, name, arguments=None, timeout=60.0):
    msg = mcp.call_tool(name, arguments or {}, timeout=timeout)
    res = helpers.parse_tool_call(msg)
    return res


def payload(res):
    return res.get("json")


class McpProtocolTests(AcceptanceCase):
    def setUp(self):
        self.env = self.make_env()
        self.env.start()
        self.mcp = self.env.mcp()

    def tearDown(self):
        try:
            self.mcp.close()
        except Exception:
            pass

    def test_initialize_tools_list_and_protocol_errors(self):
        init = self.mcp.initialize()
        self.assertIn("result", init, f"initialize failed: {init!r}")
        result = init["result"]
        self.assertEqual(result.get("protocolVersion"), "2024-11-05", f"protocolVersion: {result.get('protocolVersion')!r}")
        self.assertIn("capabilities", result)
        self.assertIn("tools", result.get("capabilities") or {}, f"server capabilities should advertise tools: {result.get('capabilities')!r}")
        info = result.get("serverInfo") or {}
        self.assertTrue(info.get("name"), "serverInfo.name missing")
        self.assertTrue(info.get("version"), "serverInfo.version missing")

        pong = self.mcp.request("ping", {})
        self.assertEqual(pong.get("result"), {}, f"ping: {pong!r}")

        tools = self.mcp.list_tools()
        names = {t.get("name") for t in tools}
        self.assertEqual(names, EXPECTED_TOOLS, f"tools/list mismatch: missing={EXPECTED_TOOLS - names}, extra={names - EXPECTED_TOOLS}")
        by_name = {t["name"]: t for t in tools}
        for name, t in by_name.items():
            self.assertTrue(str(t.get("description", "")).strip(), f"tool {name} needs a clear description")
            schema = t.get("inputSchema")
            self.assertIsInstance(schema, dict, f"tool {name} missing inputSchema")
            self.assertEqual(schema.get("type"), "object", f"tool {name} inputSchema should be an object schema")
        for name, required in REQUIRED_ARGS.items():
            req = by_name[name]["inputSchema"].get("required") or []
            for field in required:
                self.assertIn(field, req, f"{name} schema should require {field!r}: {req!r}")
        # read-only + write tools both documented; wait_run has a bounded timeout_s
        wait_schema = by_name["loom_wait_run"]["inputSchema"]
        self.assertIn("timeout_s", (wait_schema.get("properties") or {}), "loom_wait_run should accept timeout_s")

        # unknown JSON-RPC method -> protocol error -32601
        unknown = self.mcp.request("no/such/method", {})
        self.assertIn("error", unknown, f"unknown method should be a JSON-RPC error: {unknown!r}")
        self.assertEqual(unknown["error"].get("code"), -32601)

        # unknown tool -> isError result (not a JSON-RPC error, not a crash)
        unk = mcp_call(self.mcp, "loom_does_not_exist", {})
        self.assertTrue(unk["is_error"], f"unknown tool must return isError:true: {unk['raw']!r}")
        p = payload(unk)
        self.assertIsInstance(p, dict)
        self.assertIn("error", p, f"unknown tool error payload: {p!r}")

        # missing required argument -> isError
        missing = mcp_call(self.mcp, "loom_get_run", {})
        self.assertTrue(missing["is_error"], f"missing run_id must be isError:true: {missing['raw']!r}")
        self.assertIn("error", payload(missing) or {})

        # the process stayed healthy through errors and stdout had no log pollution
        self.assertEqual(self.mcp.bad_stdout, [], f"stdout contained non-JSON lines: {self.mcp.bad_stdout!r}")
        self.assertIsNone(self.mcp.proc.poll(), "MCP server must keep running after tool errors")
        self.assertEqual(self.mcp.request("ping", {}).get("result"), {})

    def test_bad_json_line_and_unknown_id_handling(self):
        self.mcp.initialize()
        assert self.mcp.proc.stdin is not None
        self.mcp.proc.stdin.write("{this is not json\n")
        self.mcp.proc.stdin.flush()
        # next valid request must still get its own correlated response
        pong = self.mcp.request("ping", {})
        self.assertEqual(pong.get("result"), {})
        self.assertEqual(self.mcp.bad_stdout, [], "server output must remain valid JSON-RPC lines")
        self.assertIsNone(self.mcp.proc.poll())


class McpFullChainTests(AcceptanceCase):
    def test_loom_full_chain_validate_save_start_wait_retry_steer_decide_complete(self):
        env = self.make_env()
        env.start()
        mcp = env.mcp()
        try:
            mcp.initialize()
            name = "mcp-e2e"
            spec = wf(
                name,
                [
                    tool_node("seed", "mcp:test/read", next={"done": "start"}),
                    agent("start", next={"done": "work"}),
                    agent("work", next={"done": "review"}, max_attempts=1, backoff_s=0, timeout_s=10),
                    gate(
                        "review",
                        [{"id": "approve", "label": "批准"}, {"id": "reject", "label": "退回"}],
                        next={"approve": "report", "reject": "work"},
                    ),
                    agent("report", next={"done": "finish"}),
                    end("finish"),
                ],
                entry="seed",
                inputs={"bug_report": {"type": "string", "required": True}},
                state={"phase": "mcp"},
            )
            env.set_scenario(
                {
                    "nodes": {
                        "start": {"default": {"action": "sleep", "seconds": 0.12, "response": {"outcome": "done", "summary": "start ok"}}},
                        "work": {
                            "steps": [
                                {"action": "raise", "exception": "ProviderError", "message": "MCP transient failure"},
                                {"action": "respond", "response": {"outcome": "done", "summary": "work recovered", "state_patch": {"work_done": True}}},
                            ]
                        },
                        "report": {"default": resp("done", summary="report done", data={"report": "from mcp"})},
                    }
                }
            )

            # 1) validate (valid + invalid) via MCP
            val = mcp_call(mcp, "loom_validate_workflow", {"spec": spec})
            self.assertFalse(val["is_error"], f"loom_validate_workflow failed: {val['raw']!r}")
            vp = payload(val)
            self.assertEqual(vp.get("valid"), True, f"validate payload: {vp!r}")
            bad_spec = json.loads(json.dumps(spec))
            bad_spec["entry"] = "ghost_entry"
            bad_val = mcp_call(mcp, "loom_validate_workflow", {"spec": bad_spec})
            self.assertFalse(bad_val["is_error"], "invalid workflow validation is still a successful tool call (valid=false)")
            self.assertEqual(payload(bad_val).get("valid"), False)
            self.assertTrue(payload(bad_val).get("errors"))

            # 2) save (valid) + invalid save -> isError
            saved = mcp_call(mcp, "loom_save_workflow", {"spec": spec})
            self.assertFalse(saved["is_error"], f"loom_save_workflow failed: {saved['raw']!r}")
            sp = payload(saved)
            self.assertEqual(sp.get("name"), name)
            self.assertEqual(sp.get("version"), 1)
            bad_save = mcp_call(mcp, "loom_save_workflow", {"spec": bad_spec})
            self.assertTrue(bad_save["is_error"], "saving an invalid workflow must be isError:true")
            self.assertIn("error", payload(bad_save) or {})

            listed = mcp_call(mcp, "loom_list_workflows")
            self.assertFalse(listed["is_error"])
            wfs = payload(listed).get("workflows") or []
            self.assertIn(name, [w.get("name") for w in wfs])
            got_wf = mcp_call(mcp, "loom_get_workflow", {"name": name})
            self.assertFalse(got_wf["is_error"])
            self.assertEqual(payload(got_wf).get("version"), 1)

            # 3) start (missing required input -> isError; then valid)
            no_input = mcp_call(mcp, "loom_start_run", {"workflow": name})
            self.assertTrue(no_input["is_error"], "missing required input must be isError:true")
            err = (payload(no_input) or {}).get("error") or {}
            self.assertEqual(err.get("code"), "INPUT_INVALID", f"error payload: {err!r}")

            started = mcp_call(mcp, "loom_start_run", {"workflow": name, "inputs": {"bug_report": "BUG-MCP"}, "idempotency_key": "mcp-e2e-key"})
            self.assertFalse(started["is_error"], f"loom_start_run failed: {started['raw']!r}")
            start_payload = payload(started)
            run_id = start_payload["run"]["id"]
            dup = mcp_call(mcp, "loom_start_run", {"workflow": name, "inputs": {"bug_report": "BUG-MCP"}, "idempotency_key": "mcp-e2e-key"})
            self.assertFalse(dup["is_error"])
            self.assertEqual(payload(dup)["run"]["id"], run_id, "same idempotency_key via MCP must return the same run")

            # 4) wait -> blocked with node_error (work failed its only attempt)
            waited = mcp_call(mcp, "loom_wait_run", {"run_id": run_id, "timeout_s": 20})
            self.assertFalse(waited["is_error"], f"loom_wait_run failed: {waited['raw']!r}")
            wp = payload(waited)
            self.assertIn("snapshot", wp, f"loom_wait_run payload shape: {list(wp)}")
            self.assertFalse(wp.get("timed_out"), "wait_run should return as soon as the run blocks")
            snap = wp["snapshot"]
            self.assertEqual(snap["run"]["status"], "blocked")
            blk = helpers.blocker_of(snap, "node_error")
            self.assertIsNotNone(blk, f"expected node_error blocker from failed work node: {snapshot_summary(snap)}")
            self.assertEqual(len(env.requests("work")), 1)

            # 5) retry with guidance -> wait -> blocked at human_gate
            retried = mcp_call(mcp, "loom_retry_run", {"run_id": run_id, "guidance": "MCP: provider is healthy; continue"})
            self.assertFalse(retried["is_error"], f"loom_retry_run failed: {retried['raw']!r}")
            self.assertEqual(payload(retried)["run"]["status"], "running")
            waited2 = mcp_call(mcp, "loom_wait_run", {"run_id": run_id, "timeout_s": 20})
            self.assertFalse(waited2["is_error"])
            wp2 = payload(waited2)
            self.assertFalse(wp2.get("timed_out"))
            snap2 = wp2["snapshot"]
            self.assertEqual(snap2["run"]["status"], "blocked")
            gate_blk = helpers.blocker_of(snap2, "human_gate")
            self.assertIsNotNone(gate_blk, f"expected human_gate blocker after retry: {snapshot_summary(snap2)}")
            work_reqs = env.requests("work")
            self.assertEqual(len(work_reqs), 2, "retry must re-run the failed work node")
            self.assertIn("MCP: provider is healthy", " ".join(g.get("message", "") for g in (work_reqs[1]["guidance"] or [])))
            self.assertIn("MCP transient failure", work_reqs[1]["last_error"] or "", "retry must carry last_error")
            self.assertEqual(snap2["run"]["state"].get("work_done"), True)

            # 6) steer while blocked at gate -> queued guidance
            steered = mcp_call(mcp, "loom_steer_run", {"run_id": run_id, "message": "MCP-STEER: cite the uart.log overrun lines", "author": "mcp-host"})
            self.assertFalse(steered["is_error"], f"loom_steer_run failed: {steered['raw']!r}")
            ssnap = payload(steered)
            self.assertTrue(any(g.get("message", "").startswith("MCP-STEER") for g in ssnap.get("guidance", [])), f"guidance not recorded: {ssnap.get('guidance')!r}")
            self.assertEqual(ssnap["run"]["status"], "blocked", "queue steer must not change the blocked gate status")

            # 7) events via MCP
            ev_res = mcp_call(mcp, "loom_get_run_events", {"run_id": run_id, "after_seq": 0, "limit": 5000})
            self.assertFalse(ev_res["is_error"], f"loom_get_run_events failed: {ev_res['raw']!r}")
            evp = payload(ev_res)
            events = evp["events"]
            self.assertContinuousSeq(events)
            self.assertEqual(evp.get("last_seq"), events[-1]["seq"])
            etypes = [e["type"] for e in events]
            for t in ("run.created", "run.retry_requested", "guidance.added", "node.waiting_human", "blocker.opened", "run.started"):
                self.assertIn(t, etypes, f"event {t} missing from loom_get_run_events: {etypes}")

            # 8) decide gate -> wait -> completed
            dec = mcp_call(
                mcp,
                "loom_decide_gate",
                {"run_id": run_id, "blocker_id": gate_blk["id"], "decision": "approve", "comment": "MCP approval comment", "data": {"ticket": "MCP-1"}},
            )
            self.assertFalse(dec["is_error"], f"loom_decide_gate failed: {dec['raw']!r}")
            self.assertEqual(payload(dec)["run"]["status"], "running")
            waited3 = mcp_call(mcp, "loom_wait_run", {"run_id": run_id, "timeout_s": 20})
            self.assertFalse(waited3["is_error"])
            wp3 = payload(waited3)
            self.assertFalse(wp3.get("timed_out"))
            final = wp3["snapshot"]
            self.assertEqual(final["run"]["status"], "completed", f"final snapshot: {snapshot_summary(final)}")
            self.assertEqual(final["run"]["result"]["data"], {"report": "from mcp"})
            report_reqs = env.requests("report")
            self.assertEqual(len(report_reqs), 1)
            self.assertIn("MCP-STEER", " ".join(g.get("message", "") for g in (report_reqs[0]["guidance"] or [])), "MCP steer guidance must reach downstream context")
            hd = report_reqs[0]["context"].get("human_decisions") or []
            self.assertTrue(any("MCP approval comment" in (d.get("comment") or "") for d in hd), f"decision comment must reach downstream context: {hd!r}")
            decisions = final.get("decisions") or []
            self.assertEqual(len(decisions), 1)
            self.assertEqual(decisions[0].get("comment"), "MCP approval comment")
            self.assertEqual(decisions[0].get("data"), {"ticket": "MCP-1"})
            self.assertFalse(open_blockers(final))

            # 9) read tools: get_run, list_runs, list_capabilities, get_artifact
            got_run = mcp_call(mcp, "loom_get_run", {"run_id": run_id})
            self.assertFalse(got_run["is_error"])
            self.assertEqual(payload(got_run)["run"]["status"], "completed")
            runs = mcp_call(mcp, "loom_list_runs", {"workflow": name, "limit": 50})
            self.assertFalse(runs["is_error"])
            rp = payload(runs)
            self.assertGreaterEqual(rp.get("total", 0), 1)
            self.assertIn(run_id, [r.get("id") for r in rp.get("runs", [])])
            caps = mcp_call(mcp, "loom_list_capabilities", {})
            self.assertFalse(caps["is_error"])
            cp = payload(caps)
            self.assertIn("skills", cp)
            self.assertIn("mcp_servers", cp)
            self.assertIn("tools", cp)
            self.assertTrue(any(t.get("id") == "mcp:test/read" for t in cp.get("tools", [])), f"MCP capabilities should include fixture tools: {cp.get('tools')!r}")
            artifacts = final.get("artifacts") or []
            self.assertTrue(artifacts, "seed tool should have produced an artifact")
            art_id = artifacts[0]["id"]
            got_art = mcp_call(mcp, "loom_get_artifact", {"artifact_id": art_id})
            self.assertFalse(got_art["is_error"], f"loom_get_artifact failed: {got_art['raw']!r}")
            ap = payload(got_art)
            self.assertEqual(ap.get("id"), art_id)
            self.assertIn("RXNE interrupt stays enabled", ap.get("content", ""))
            self.assertEqual(ap.get("encoding"), "utf-8")
            # unknown artifact -> isError
            nf = mcp_call(mcp, "loom_get_artifact", {"artifact_id": "art_000000000000"})
            self.assertTrue(nf["is_error"], "unknown artifact must be isError:true")
            self.assertEqual(self.mcp_stdout_clean(mcp), True)
        finally:
            mcp.close()

    @staticmethod
    def mcp_stdout_clean(mcp):
        return mcp.bad_stdout == [] and mcp.proc.poll() is None

    def test_loom_wait_run_timeout_and_error_semantics(self):
        env = self.make_env()
        env.start()
        mcp = env.mcp()
        try:
            mcp.initialize()
            name = "mcp-timeout"
            spec = wf(name, [agent("start", next={"done": "finish"}), end("finish")], entry="start")
            env.save_workflow_ok(spec)
            env.set_scenario({"nodes": {"start": {"default": {"action": "sleep", "seconds": 1.5, "response": {"outcome": "done", "summary": "slow"}}}}})
            started = mcp_call(mcp, "loom_start_run", {"workflow": name})
            self.assertFalse(started["is_error"])
            run_id = payload(started)["run"]["id"]

            # wait with a short timeout -> current snapshot + timed_out: true
            t0 = time.time()
            timed = mcp_call(mcp, "loom_wait_run", {"run_id": run_id, "timeout_s": 0.25})
            elapsed = time.time() - t0
            self.assertFalse(timed["is_error"], f"wait timeout is NOT a tool error: {timed['raw']!r}")
            tp = payload(timed)
            self.assertTrue(tp.get("timed_out"), f"short wait must report timed_out:true: {tp!r}")
            self.assertIn("snapshot", tp)
            self.assertIn(tp["snapshot"]["run"]["status"], ("running", "queued", "completed"))
            self.assertGreaterEqual(elapsed, 0.2, "wait_run must actually wait for timeout_s")
            self.assertLess(elapsed, 2.0, "wait_run must respect timeout_s instead of waiting for the run")

            # cancel via MCP (idempotent-style control) then wait -> cancelled
            cancelled = mcp_call(mcp, "loom_cancel_run", {"run_id": run_id, "reason": "MCP test cancel"})
            self.assertFalse(cancelled["is_error"], f"loom_cancel_run failed: {cancelled['raw']!r}")
            self.assertIn(payload(cancelled)["run"]["status"], ("running", "cancelled"))
            fin = mcp_call(mcp, "loom_wait_run", {"run_id": run_id, "timeout_s": 10})
            self.assertFalse(fin["is_error"])
            fp = payload(fin)
            self.assertFalse(fp.get("timed_out"))
            self.assertEqual(fp["snapshot"]["run"]["status"], "cancelled")
            self.assertIsNone(fp["snapshot"]["run"]["result"])
            self.assertIn("MCP test cancel", fp["snapshot"]["run"].get("cancel_reason") or "")

            # tool-level errors keep the server alive and stable
            unknown_run = mcp_call(mcp, "loom_get_run", {"run_id": "run_does_not_exist"})
            self.assertTrue(unknown_run["is_error"], f"unknown run must be isError:true: {unknown_run['raw']!r}")
            up = payload(unknown_run) or {}
            self.assertIn("error", up)
            self.assertTrue(up["error"].get("code"), f"error payload should carry a code: {up!r}")

            bad_resume = mcp_call(mcp, "loom_resume_run", {"run_id": run_id})
            self.assertTrue(bad_resume["is_error"], "resume on a cancelled run must be isError:true")
            bad_retry = mcp_call(mcp, "loom_retry_run", {"run_id": run_id})
            self.assertTrue(bad_retry["is_error"], "retry on a cancelled run must be isError:true")
            bad_decision = mcp_call(mcp, "loom_decide_gate", {"run_id": run_id, "blocker_id": "blk_nope", "decision": "approve"})
            self.assertTrue(bad_decision["is_error"], "decision on unknown blocker must be isError:true")
            unknown_wf = mcp_call(mcp, "loom_start_run", {"workflow": "no-such-wf"})
            self.assertTrue(unknown_wf["is_error"], "starting unknown workflow must be isError:true")

            self.assertEqual(mcp.bad_stdout, [], f"non-JSON stdout pollution: {mcp.bad_stdout!r}")
            self.assertIsNone(mcp.proc.poll(), "MCP server must survive tool errors")
            self.assertEqual(mcp.request("ping", {}).get("result"), {})
        finally:
            mcp.close()

    def test_mcp_server_is_stateless_across_restart(self):
        env = self.make_env()
        env.start()
        mcp1 = env.mcp()
        mcp2 = None
        try:
            mcp1.initialize()
            name = "mcp-stateless"
            spec = wf(name, [agent("start", next={"done": "finish"}), end("finish")], entry="start")
            env.save_workflow_ok(spec)
            env.set_scenario({"nodes": {"start": {"default": {"action": "sleep", "seconds": 0.6, "response": {"outcome": "done", "summary": "stateless ok", "data": {"ok": True}}}}}})
            started = mcp_call(mcp1, "loom_start_run", {"workflow": name})
            run_id = payload(started)["run"]["id"]
            # drop the MCP process entirely; another MCP process must still see/continue the run via HTTP
            mcp1.close()
            mcp2 = env.mcp()
            mcp2.initialize()
            got = mcp_call(mcp2, "loom_get_run", {"run_id": run_id})
            self.assertFalse(got["is_error"], f"new MCP process could not read the run: {got['raw']!r}")
            self.assertIn(payload(got)["run"]["status"], ("queued", "running", "completed"))
            waited = mcp_call(mcp2, "loom_wait_run", {"run_id": run_id, "timeout_s": 15})
            self.assertFalse(waited["is_error"])
            self.assertFalse(payload(waited).get("timed_out"))
            self.assertEqual(payload(waited)["snapshot"]["run"]["status"], "completed")
            self.assertEqual(payload(waited)["snapshot"]["run"]["result"]["data"], {"ok": True})
        finally:
            try:
                mcp1.close()
            except Exception:
                pass
            if mcp2 is not None:
                mcp2.close()


if __name__ == "__main__":
    unittest.main()
