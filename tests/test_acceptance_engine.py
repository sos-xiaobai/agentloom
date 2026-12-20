"""Acceptance: graph execution, outcomes, envelopes, state, retries, timeouts, tool nodes.

Covers docs/contracts.md §3.1 flow/outcome/end/template rules, §4.1 envelope
validation, §4.3 state/open_questions context basics, §7 retry/timeout, and
tool-node execution against the independent fixture MCP server.
"""
from __future__ import annotations

import json
import time
import unittest

import helpers
from helpers import (
    AcceptanceEnv,
    SharedEnvCase,
    agent,
    end,
    fork,
    gate,
    join,
    open_blockers,
    simple_flow,
    snapshot_summary,
    tool_node,
    wf,
)


def respond(outcome="done", **extra):
    body = {"outcome": outcome}
    body.update(extra)
    return {"action": "respond", "response": body}


class EngineFlowTests(SharedEnvCase):
    def test_conditional_outcome_branch_and_result_data(self):
        name = self.uniq("branch")
        spec = wf(
            name,
            [
                agent("start", next={"alt": "alt_node", "done": "finish"}),
                agent("alt_node", next={"done": "finish"}),
                end("finish"),
            ],
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [respond("alt", summary="chose alt", data={"branch": "alt"})]},
                    "alt_node": {"steps": [respond("done", summary="alt done", data={"final": "alt-data"})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        result = snap["run"]["result"]
        self.assertIsNotNone(result)
        self.assertEqual(result["outcome"], "completed")
        self.assertEqual(result["data"], {"final": "alt-data"}, "result.data must be the last non-end node's data")
        self.assertEqual(len(self.env.requests("start")), 1)
        self.assertEqual(len(self.env.requests("alt_node")), 1)
        self.assertEqual(helpers.node_of(snap, "start").get("last_outcome"), "alt")
        self.assertEqual(helpers.node_of(snap, "alt_node").get("last_outcome"), "done")
        self.assertEqual(helpers.node_of(snap, "finish").get("status"), "done")

    def test_default_outcome_fallback(self):
        name = self.uniq("fallback")
        spec = wf(
            name,
            [
                agent("start", next={"done": "finish", "default": "fallback"}),
                agent("fallback", next={"done": "finish"}),
                end("finish"),
            ],
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [respond("mystery", summary="unknown outcome")]},
                    "fallback": {"steps": [respond("done", summary="fallback handled", data={"fallback": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("fallback")), 1, "unmatched outcome with default must route to default target")
        self.assertEqual(snap["run"]["result"]["data"], {"fallback": True})

    def test_unhandled_outcome_blocks_and_retry_with_guidance_recovers(self):
        name = self.uniq("unhandled")
        spec = wf(name, [agent("start", next={"done": "finish"}), end("finish")])
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            respond("mystery", summary="I invented an outcome"),
                            respond("done", summary="fixed outcome", data={"fixed": True}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id)
        self.assertEqual(snap["run"]["status"], "blocked")
        blk = helpers.blocker_of(snap)
        self.assertIsNotNone(blk, f"blocked snapshot has no open blocker: {snapshot_summary(snap)}")
        self.assertEqual(blk["kind"], "unhandled_outcome", f"expected unhandled_outcome blocker: {blk!r}")
        self.assertEqual(len(self.env.requests("start")), 1)

        r = self.env.action(run_id, "retry", {"guidance": "Please use outcome 'done' next time."})
        self.assertIn(r.status, (200, 202), f"retry failed: {r!r}")
        snap = self.env.wait_completed(run_id)
        reqs = self.env.requests("start")
        self.assertEqual(len(reqs), 2, "retry after unhandled_outcome must re-execute the same token")
        self.assertIn("Please use outcome 'done'", " ".join(g.get("message", "") for g in (reqs[1]["guidance"] or [])))
        self.assertEqual(snap["run"]["result"]["data"], {"fixed": True})
        self.assertFalse(open_blockers(snap), "blocker must be resolved after successful retry")
        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertIn("run.retry_requested", types)

    def test_end_default_summary_uses_last_node_summary(self):
        name = self.uniq("end-summary")
        spec = wf(
            name,
            [agent("start", next={"done": "finish"}), {"id": "finish", "type": "end", "title": "finish"}],
        )
        self.env.save_workflow_ok(spec)
        self.fresh({"nodes": {"start": {"steps": [respond("done", summary="last node said this")]}}})
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        self.assertEqual(snap["run"]["result"]["summary"], "last node said this", "default end summary must reuse last node summary")

    def test_end_summary_templates_and_instructions_rendering(self):
        name = self.uniq("templates")
        instructions = (
            "Report={{ inputs.bug_report }} | Phase={{ state.phase }} | Nums={{ state.nums }} | "
            "Missing=[{{ inputs.nope }}] | Run={{ run_id }} | V={{ visit }} A={{ attempt }} | Math={{ 6*7 }}"
        )
        spec = wf(
            name,
            [
                agent(
                    "start",
                    next={"done": "finish"},
                    instructions=instructions,
                    output_schema={"type": "object"},
                ),
                end(
                    "finish",
                    summary="SUMMARY {{ inputs.bug_report }} {{ state.phase }} {{ state.obj }} {{ missing.x }} {{ run_id }} {{ visit }} {{ attempt }}",
                ),
            ],
            inputs={"bug_report": {"type": "string", "required": True}},
            state={"phase": "triage", "nums": [1, 2], "obj": {"a": 1}},
        )
        self.env.save_workflow_ok(spec)
        self.fresh({"nodes": {"start": {"steps": [respond("done", summary="templated", data={"ok": True})]}}})
        run_id = self.env.start_run(name, {"bug_report": "BUG-42"})
        snap = self.env.wait_completed(run_id)
        req = self.env.requests("start")[0]
        prompt = req["user_prompt"] or ""
        self.assertIn("Report=BUG-42", prompt, "{{ inputs.x }} must be rendered into the user prompt")
        self.assertIn("Phase=triage", prompt)
        self.assertIn("Nums=[1, 2]", prompt)
        self.assertIn("Missing=[]", prompt, "missing template paths must render as empty string")
        self.assertIn(f"Run={run_id}", prompt)
        self.assertIn("V=1 A=1", prompt)
        # No expression evaluation: the literal template or empty must appear, never 42.
        self.assertNotIn("Math=42", prompt, "template engine must not evaluate expressions")
        self.assertNotIn("{{ inputs.bug_report }}", prompt, "inputs template must not remain unrendered")
        summary = snap["run"]["result"]["summary"]
        self.assertIn("SUMMARY BUG-42 triage", summary)
        self.assertIn(run_id, summary)
        self.assertIn('"a"', summary, f"object state value should be JSON-serialized: {summary!r}")
        self.assertNotIn("missing.x", summary, "missing path should be empty, not literal")
        self.assertNotIn("{{", summary, "all template placeholders should be resolved in end.summary")

    def test_end_failed_sets_run_failed_with_error(self):
        name = self.uniq("failed-end")
        spec = wf(
            name,
            [agent("start", next={"done": "finish"}), end("finish", status="failed", summary="failed because {{ inputs.why }}")],
            inputs={"why": {"type": "string", "required": True}},
        )
        self.env.save_workflow_ok(spec)
        self.fresh({"nodes": {"start": {"steps": [respond("done", summary="prepared")]}}})
        run_id = self.env.start_run(name, {"why": "firmware panic"})
        snap = self.env.wait_status(run_id, "failed")
        run = snap["run"]
        self.assertEqual(run["status"], "failed")
        self.assertIsNotNone(run["error"], "failed run must carry an error")
        self.assertTrue(run["ended_at"], "failed run must have ended_at")
        self.assertIsNotNone(run["result"], "run.result must be written on failure")
        self.assertEqual(run["result"]["outcome"], "failed")
        self.assertIn("failed because firmware panic", run["result"]["summary"])
        # terminal run: controls must be rejected (cancel may idempotently return snapshot)
        for action in ("pause", "resume", "steer", "retry"):
            r = self.env.action(run_id, action, {"message": "x", "guidance": "x"})
            self.assertEqual(r.status, 409, f"{action} on failed run must be 409: {r!r}")

    def test_open_questions_append_dedup_and_context(self):
        name = self.uniq("oq")
        spec = wf(
            name,
            [agent("start", next={"done": "second"}), agent("second", next={"done": "finish"}), end("finish")],
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [respond("done", summary="first", open_questions=["Q1", "Q2", "Q1"])]},
                    "second": {"steps": [respond("done", summary="second", open_questions=["Q2", "Q3"])]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        req2 = self.env.requests("second")[0]
        self.assertEqual(req2["context"].get("open_questions"), ["Q1", "Q2"], "open questions must be shown in the next context, deduped")
        run = snap["run"]
        self.assertEqual(run.get("open_questions"), ["Q1", "Q2", "Q3"], "run.open_questions must append-dedup across nodes")
        self.assertEqual(run["result"].get("open_questions"), ["Q1", "Q2", "Q3"])

    def test_state_patch_shallow_merge_null_delete(self):
        name = self.uniq("state")
        spec = wf(
            name,
            [
                agent("start", next={"done": "second"}),
                agent("second", next={"done": "finish"}),
                end("finish"),
            ],
            state={"a": 1, "nested": {"x": 1}, "drop": "yes"},
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            respond(
                                "done",
                                summary="patched",
                                state_patch={"b": 2, "nested": {"y": 2}, "drop": None},
                            )
                        ]
                    },
                    "second": {"steps": [respond("done", summary="second", state_patch={"c": 3})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        expected_after_first = {"a": 1, "b": 2, "nested": {"y": 2}}
        self.assertEqual(self.env.requests("second")[0]["state"], expected_after_first, "state_patch must shallow-merge; null deletes a key")
        self.assertEqual(snap["run"]["state"], {"a": 1, "b": 2, "nested": {"y": 2}, "c": 3})
        self.assertEqual(snap["run"]["result"]["state"], snap["run"]["state"])

    def test_state_patch_reserved_keys_never_land_in_state(self):
        name = self.uniq("reserved-state")
        spec = wf(name, [agent("start", next={"done": "finish"}, max_attempts=2, backoff_s=0, timeout_s=10), end("finish")])
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            respond("done", summary="tried reserved", state_patch={"_internal": "hack", "ok": 1}),
                            respond("done", summary="clean retry", state_patch={"ok": 2}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        run = snap["run"]
        self.assertNotIn("_internal", run["state"], f"reserved '_' state key must never be writable: {run['state']!r}")
        self.assertEqual(run["state"].get("ok"), 2, f"run.state: {run['state']!r}")
        reqs = self.env.requests("start")
        self.assertEqual(len(reqs), 2, "state_patch with reserved '_' key must fail the attempt (OUTPUT_INVALID) and be retried")
        self.assertTrue(reqs[1]["last_error"], "the retry must receive the reserved-key validation error")
        self.assertIn("state_patch", reqs[1]["last_error"] or "")
        self.assertEqual([a["status"] for a in helpers.node_of(snap, "start")["attempts"]], ["failed", "completed"])
        # the rejected attempt's other state key must not have been applied either
        self.assertEqual(run["state"], {"ok": 2})

    def test_usage_reported_estimated_and_accumulated(self):
        # reported usage is honored and accumulated
        name = self.uniq("usage")
        spec = wf(name, [agent("start", next={"done": "second"}), agent("second", next={"done": "finish"}), end("finish")])
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [respond("done", summary="a", usage={"input_tokens": 10, "output_tokens": 5})]},
                    "second": {"steps": [respond("done", summary="b", usage={"input_tokens": 20, "output_tokens": 10})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        usage = snap["run"]["usage"]
        self.assertEqual(usage["input_tokens"], 30, usage)
        self.assertEqual(usage["output_tokens"], 15, usage)
        self.assertEqual(usage["tokens"], 45, usage)
        self.assertEqual(usage["agent_calls"], 2)
        self.assertEqual(usage["steps"], 2)
        self.assertEqual(snap["run"]["result"]["usage"]["tokens"], 45)

        # missing usage -> engine estimate (ceil(len/4)), tokens == input+output
        name2 = self.uniq("usage-est")
        spec2 = wf(name2, [agent("start", next={"done": "finish"}), end("finish")])
        self.env.save_workflow_ok(spec2)
        self.fresh({"nodes": {"start": {"steps": [respond("done", summary="estimated usage test summary")]}}})
        run2 = self.env.start_run(name2)
        snap2 = self.env.wait_completed(run2)
        u2 = snap2["run"]["usage"]
        self.assertGreater(u2["tokens"], 0, f"engine must estimate tokens when provider omits usage: {u2}")
        self.assertEqual(u2["tokens"], u2["input_tokens"] + u2["output_tokens"], u2)

    def test_agent_request_contract_fields(self):
        name = self.uniq("request")
        schema = {"type": "object", "properties": {"x": {"type": "string"}}}
        spec = wf(
            name,
            [
                agent(
                    "start",
                    next={"done": "finish"},
                    role="analyst",
                    instructions="Inspect {{ inputs.topic }} carefully.",
                    output_schema=schema,
                    skills=[],
                    capabilities=[],
                ),
                end("finish"),
            ],
            inputs={"topic": {"type": "string", "required": True}},
            state={"seed": 7},
        )
        self.env.save_workflow_ok(spec)
        self.fresh({"nodes": {"start": {"steps": [respond("done", summary="ok", data={"x": "y"})]}}})
        run_id = self.env.start_run(name, {"topic": "UART"})
        self.env.wait_completed(run_id)
        req = self.env.requests("start")[0]
        self.assertEqual(req["run_id"], run_id)
        self.assertEqual(req["workflow"], name)
        self.assertEqual(req["workflow_version"], 1)
        self.assertEqual(req["attempt"], 1)
        self.assertEqual(req["visit"], 1)
        self.assertEqual(req["inputs"].get("topic"), "UART")
        self.assertEqual(req["state"].get("seed"), 7)
        node = req["node_spec"]
        self.assertEqual(node.get("id"), "start")
        self.assertEqual(node.get("title"), "start")
        self.assertEqual(node.get("role"), "analyst")
        self.assertIsInstance(req["system_prompt"], str)
        self.assertTrue(req["system_prompt"].strip())
        self.assertIsInstance(req["user_prompt"], str)
        self.assertIn("Inspect UART carefully.", req["user_prompt"])
        self.assertEqual(req["tools"], [], "node without capabilities must receive no tools")
        self.assertEqual(req["guidance"], [])
        self.assertEqual(req["output_schema"], schema)
        self.assertIsNone(req["last_error"])
        self.assertTrue(req["has_deadline"], "AgentRequest.deadline_monotonic should be set")
        self.assertFalse(req["cancel_at_entry"])
        ctx = req["context"]
        for key in ("run_id", "node", "inputs", "state", "visit", "attempt", "facts", "open_questions", "artifacts", "guidance", "skills", "tools", "rules", "manifest"):
            self.assertIn(key, ctx, f"ContextPacket missing key {key!r}")
        self.assertEqual(ctx["visit"], 1)
        self.assertEqual(ctx["attempt"], 1)
        for section in ("verified", "supported_unverified", "hypotheses", "assumptions", "rejected", "conflicts"):
            self.assertIn(section, ctx["facts"], f"facts section {section!r} missing")


class EnvelopeValidationTests(SharedEnvCase):
    def test_provider_error_retry_backoff_last_error_and_attempts(self):
        name = self.uniq("retry")
        spec = wf(
            name,
            [
                agent(
                    "start",
                    next={"done": "finish"},
                    max_attempts=3,
                    backoff_s=0.25,
                    timeout_s=10,
                ),
                end("finish"),
            ],
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {"action": "raise", "exception": "ProviderError", "message": "transient boom one"},
                            {"action": "raise", "exception": "RuntimeError", "message": "transient boom two"},
                            respond("done", summary="third time lucky", data={"ok": True}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        reqs = self.env.requests("start")
        self.assertEqual(len(reqs), 3, f"expected 3 attempts, got {len(reqs)}")
        self.assertEqual([r["attempt"] for r in reqs], [1, 2, 3], "attempt numbers should increment 1,2,3")
        self.assertIsNone(reqs[0]["last_error"])
        self.assertIn("boom one", reqs[1]["last_error"] or "", "second attempt must see first last_error")
        self.assertIn("boom two", reqs[2]["last_error"] or "", "third attempt must see second last_error")
        delta = reqs[1]["ts"] - reqs[0]["ts"]
        self.assertGreaterEqual(delta, 0.2, f"backoff_s=0.25 not honored: {delta:.3f}s between attempts")
        attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual(len(attempts), 3, f"attempts recorded: {attempts!r}")
        self.assertEqual([a["status"] for a in attempts], ["failed", "failed", "completed"], f"attempt statuses: {[a.get('status') for a in attempts]}")
        self.assertIsInstance(attempts[0].get("error"), dict)
        self.assertIn("boom one", json.dumps(attempts[0]["error"], ensure_ascii=False))
        self.assertEqual(snap["run"]["usage"]["agent_calls"], 3)
        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertGreaterEqual(types.count("attempt.started"), 3)
        self.assertGreaterEqual(types.count("attempt.failed"), 2)
        self.assertIn("attempt.completed", types)
        self.assertIn("node.retried", types, "retries must emit node.retried events")

    def test_retries_exhausted_blocks_node_error_then_retry_recovers(self):
        name = self.uniq("node-error")
        spec = wf(
            name,
            [agent("start", next={"done": "finish"}, max_attempts=2, backoff_s=0, timeout_s=10), end("finish")],
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {"action": "raise", "exception": "ProviderError", "message": "provider is down"},
                            {"action": "raise", "exception": "ProviderError", "message": "provider still down"},
                            respond("done", summary="provider recovered", data={"recovered": True}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id)
        blk = helpers.blocker_of(snap)
        self.assertEqual(snap["run"]["status"], "blocked")
        self.assertIsNotNone(blk)
        self.assertEqual(blk["kind"], "node_error", f"exhausted retries without next.error must block with node_error: {blk!r}")
        attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertTrue(all(a["status"] == "failed" for a in attempts), f"attempt statuses: {[a.get('status') for a in attempts]}")
        self.assertEqual(len(self.env.requests("start")), 2)
        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertIn("blocker.opened", types)
        self.assertIn("node.failed", types)

        r = self.env.action(run_id, "retry", {"guidance": "Provider is healthy again; retry."})
        self.assertIn(r.status, (200, 202), f"retry after node_error: {r!r}")
        snap = self.env.wait_completed(run_id)
        reqs = self.env.requests("start")
        self.assertEqual(len(reqs), 3, "retry after node_error must re-run the blocked node")
        self.assertIn("Provider is healthy again", " ".join(g.get("message", "") for g in (reqs[2]["guidance"] or [])))
        self.assertEqual(snap["run"]["result"]["data"], {"recovered": True})
        resolved = [b for b in snap["blockers"] if b.get("kind") == "node_error"]
        self.assertTrue(resolved and all(b.get("status") != "open" for b in resolved), f"blocker should be resolved: {resolved!r}")

    def test_error_route_after_exhausted_retries(self):
        name = self.uniq("error-route")
        spec = wf(
            name,
            [
                agent("start", next={"done": "finish", "error": "recover"}, max_attempts=2, backoff_s=0, timeout_s=10),
                agent("recover", next={"done": "finish"}),
                end("finish"),
            ],
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {"action": "raise", "exception": "ProviderError", "message": "first failure"},
                            {"action": "raise", "exception": "ProviderError", "message": "second failure"},
                        ]
                    },
                    "recover": {"steps": [respond("done", summary="recovered via error route", data={"fallback": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("start")), 2, "max_attempts=2 means two provider attempts")
        self.assertEqual(len(self.env.requests("recover")), 1, "next.error must be taken after retries are exhausted")
        self.assertEqual(snap["run"]["result"]["data"], {"fallback": True})
        start_node = helpers.node_of(snap, "start")
        self.assertEqual(start_node.get("last_outcome"), "error", f"last_outcome after error route: {start_node.get('last_outcome')!r}")
        self.assertEqual(start_node.get("status"), "failed")
        self.assertFalse(open_blockers(snap), "using next.error must not leave an open node_error blocker")

    def test_max_attempts_defaults_to_one(self):
        name = self.uniq("attempts-default")
        spec = wf(
            name,
            [agent("start", next={"done": "finish", "error": "recover"}), agent("recover", next={"done": "finish"}), end("finish")],
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [{"action": "raise", "exception": "ProviderError", "message": "one shot"}]},
                    "recover": {"steps": [respond("done", summary="recovered")]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("start")), 1, "default max_attempts must be 1 (no retry)")
        self.assertEqual(len(self.env.requests("recover")), 1)
        self.assertFalse(open_blockers(snap))

    def test_output_schema_failure_is_retried_with_last_error_feedback(self):
        name = self.uniq("schema-retry")
        schema = {
            "type": "object",
            "required": ["answer", "tags", "level"],
            "properties": {
                "answer": {"type": "integer"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "level": {"type": "string", "enum": ["high", "low"]},
            },
        }
        spec = wf(
            name,
            [agent("start", next={"done": "finish"}, output_schema=schema, max_attempts=2, backoff_s=0, timeout_s=10), end("finish")],
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            respond("done", summary="bad data", data={"answer": "not-an-int", "tags": "not-array", "level": "urgent"}),
                            respond("done", summary="good data", data={"answer": 7, "tags": ["uart"], "level": "high"}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        reqs = self.env.requests("start")
        self.assertEqual(len(reqs), 2, "schema failure must trigger a retry")
        self.assertIsNone(reqs[0]["last_error"])
        self.assertTrue(reqs[1]["last_error"], "retry after output schema failure must carry last_error")
        low = (reqs[1]["last_error"] or "").lower()
        self.assertTrue(any(tok in low for tok in ("answer", "tags", "level", "schema", "output", "invalid")), f"last_error should explain schema failure: {reqs[1]['last_error']!r}")
        attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual([a["status"] for a in attempts], ["failed", "completed"], f"attempts: {[a.get('status') for a in attempts]}")
        self.assertEqual(snap["run"]["result"]["data"], {"answer": 7, "tags": ["uart"], "level": "high"})

    def test_output_schema_allows_extra_properties_by_default(self):
        name = self.uniq("schema-extra")
        schema = {
            "type": "object",
            "required": ["answer"],
            "properties": {"answer": {"type": "integer"}},
        }
        spec = wf(name, [agent("start", next={"done": "finish"}, output_schema=schema), end("finish")])
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [respond("done", summary="extra ok", data={"answer": 1, "extra": {"anything": True}})]}
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("start")), 1, "extra properties must be allowed unless additionalProperties=false")
        self.assertEqual(snap["run"]["result"]["data"]["extra"], {"anything": True})

    def test_json_schema_enum_and_nested_array_objects(self):
        name = self.uniq("schema-nested")
        schema = {
            "type": "object",
            "required": ["items"],
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["id", "kind"],
                        "properties": {
                            "id": {"type": "string"},
                            "kind": {"type": "string", "enum": ["source", "log"]},
                        },
                    },
                }
            },
        }
        spec = wf(
            name,
            [agent("start", next={"done": "finish"}, output_schema=schema, max_attempts=3, backoff_s=0, timeout_s=10), end("finish")],
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            respond("done", data={"items": [{"id": "a", "kind": "wrong"}]}),
                            respond("done", data={"items": "not-array"}),
                            respond("done", data={"items": [{"id": "a", "kind": "source"}, {"id": "b", "kind": "log"}]}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("start")), 3, "nested schema violations must each be retried")
        self.assertEqual(len(snap["run"]["result"]["data"]["items"]), 2)
        self.assertTrue(snap["run"]["result"]["data"]["items"][1]["kind"] == "log")

    def test_invalid_envelopes_are_rejected_and_fed_back(self):
        name = self.uniq("envelopes")
        # NOTE: spec limits max_attempts to 1..10, so this node exercises 9 invalid
        # envelopes + 1 valid one.  Other invalid shapes live in their own tests
        # (non-string outcome, claims item shape, verdict declarations, ...).
        cases = [
            ("raw string", {"action": "return_raw", "value": "this is not an envelope"}),
            ("empty outcome", {"action": "respond", "response": {"outcome": ""}}),
            ("reserved outcome default", {"action": "respond", "response": {"outcome": "default"}}),
            ("reserved outcome error", {"action": "respond", "response": {"outcome": "error"}}),
            ("claims not a list", {"action": "respond", "response": {"outcome": "done", "claims": "nope"}}),
            ("artifact missing content", {"action": "respond", "response": {"outcome": "done", "artifacts": [{"kind": "note", "title": "x"}]}}),
            ("artifact non-string content", {"action": "respond", "response": {"outcome": "done", "artifacts": [{"kind": "note", "title": "x", "content": 123}]}}),
            ("state_patch not object", {"action": "respond", "response": {"outcome": "done", "state_patch": "nope"}}),
            ("open_questions not list", {"action": "respond", "response": {"outcome": "done", "open_questions": "a question"}}),
        ]
        steps = list(cases) + [("valid final", respond("done", summary="valid final", data={"ok": True}))]
        spec = wf(
            name,
            [
                agent(
                    "start",
                    next={"done": "finish", "error": "recover"},
                    max_attempts=len(steps),
                    backoff_s=0,
                    timeout_s=10,
                ),
                agent("recover", next={"done": "finish"}),
                end("finish"),
            ],
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [st for _, st in steps]},
                    "recover": {"steps": [respond("done", summary="unexpected error route")]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=30)
        reqs = self.env.requests("start")
        accepted = []
        for i, (label, _) in enumerate(cases):
            # if the engine accepted case i it stopped retrying and ran fewer than len(cases)+1 attempts
            pass
        self.assertEqual(
            len(reqs),
            len(steps),
            f"only {len(reqs)} attempts were made; the engine accepted one of the invalid envelopes early: "
            f"attempts={[r.get('label') for r in reqs]}; labels={[c[0] for c in cases]}",
        )
        self.assertTrue(all(r["last_error"] for r in reqs[1:]), "every retry must receive a non-empty last_error")
        attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual(len(attempts), len(steps))
        self.assertEqual(attempts[-1]["status"], "completed")
        self.assertTrue(all(a["status"] == "failed" for a in attempts[:-1]), f"attempt statuses: {[a.get('status') for a in attempts]}")
        self.assertEqual(snap["run"]["result"]["data"], {"ok": True})
        self.assertEqual(len(self.env.requests("recover")), 0, "valid final step should complete before error route")

    def test_non_string_outcome_rejected_then_retried(self):
        name = self.uniq("outcome-type")
        spec = wf(name, [agent("start", next={"done": "finish"}, max_attempts=2, backoff_s=0, timeout_s=10), end("finish")])
        self.env.save_workflow_ok(spec)
        self.fresh(
            {"nodes": {"start": {"steps": [respond(123, summary="bad outcome type"), respond("done", summary="good outcome", data={"ok": True})]}}}
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)
        reqs = self.env.requests("start")
        self.assertEqual(len(reqs), 2, f"non-string outcome must fail attempt: {len(reqs)} attempts")
        self.assertIn("outcome", (reqs[1]["last_error"] or "").lower())
        self.assertEqual([a["status"] for a in helpers.node_of(snap, "start")["attempts"]], ["failed", "completed"])
        self.assertEqual(snap["run"]["result"]["data"], {"ok": True})

    def test_agent_timeout_enforced_and_routed(self):
        name = self.uniq("timeout")
        spec = wf(
            name,
            [
                agent("start", next={"done": "finish", "error": "recover"}, timeout_s=0.4, max_attempts=2, backoff_s=0),
                agent("recover", next={"done": "finish"}),
                end("finish"),
            ],
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {"action": "sleep_ignore_cancel", "seconds": 1.5, "response": {"outcome": "done", "summary": "too late"}},
                            {"action": "sleep_ignore_cancel", "seconds": 1.5, "response": {"outcome": "done", "summary": "too late"}},
                        ]
                    },
                    "recover": {"steps": [respond("done", summary="recovered after timeouts", data={"timeout_fallback": True})]},
                }
            }
        )
        t0 = time.time()
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)
        self.assertEqual(len(self.env.requests("start")), 2, "each timeout should consume one attempt")
        self.assertEqual(len(self.env.requests("recover")), 1, "exhausted timeouts must route via next.error")
        attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual([a["status"] for a in attempts], ["timed_out", "timed_out"], f"timeout attempts must be marked timed_out: {[a.get('status') for a in attempts]}")
        self.assertEqual(snap["run"]["result"]["data"], {"timeout_fallback": True})
        elapsed = time.time() - t0
        self.assertLess(elapsed, 3.2, f"engine must enforce timeout_s instead of waiting for the provider to return ({elapsed:.2f}s)")
        reqs = self.env.requests("start")
        self.assertTrue(all(r["has_deadline"] for r in reqs), "timed attempts must receive deadline_monotonic")


class ToolNodeTests(SharedEnvCase):
    def test_tool_node_basic_arguments_template_and_artifacts(self):
        name = self.uniq("tool-echo")
        spec = wf(
            name,
            [
                agent("start", next={"done": "read"}),
                tool_node(
                    "read",
                    "mcp:test/echo",
                    next={"done": "finish"},
                    arguments={"text": "{{ inputs.q }}", "tag": "{{ state.tag }}"},
                ),
                end("finish"),
            ],
            inputs={"q": {"type": "string", "required": True}},
            state={"tag": "T1"},
        )
        self.env.save_workflow_ok(spec)
        self.fresh({"nodes": {"start": {"steps": [respond("done", summary="ready for tool")]}}})
        run_id = self.env.start_run(name, {"q": "hello world"})
        snap = self.env.wait_completed(run_id)
        calls = self.env.mcp_calls()
        echo_calls = [c for c in calls if c.get("tool") == "echo"]
        self.assertTrue(echo_calls, f"fixture MCP echo was not called: {calls!r}")
        self.assertEqual(echo_calls[-1]["arguments"], {"text": "hello world", "tag": "T1"}, "tool arguments must support recursive template rendering")
        result_data = snap["run"]["result"]["data"]
        self.assertEqual(result_data, {"echo": "hello world", "length": 11, "tag": "T1"}, f"tool data mismatch: {result_data!r}")
        tool_state = helpers.node_of(snap, "read")
        self.assertEqual(tool_state.get("last_outcome"), "done")
        self.assertEqual(tool_state.get("status"), "done")
        self.assertGreaterEqual(snap["run"]["usage"]["tool_calls"], 1, f"tool_calls must count tool attempts: {snap['run']['usage']}")
        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertIn("capability.called", types, "tool invocation must emit capability.called")

    def test_tool_node_outcome_from_structured_content(self):
        name = self.uniq("tool-outcome")
        spec = wf(
            name,
            [
                tool_node(
                    "t",
                    "mcp:test/outcome",
                    next={"done": "finish", "retry_later": "finish"},
                    arguments={"outcome": "retry_later", "summary": "from tool", "data": {"k": "v"}},
                ),
                end("finish"),
            ],
            entry="t",
        )
        self.env.save_workflow_ok(spec)
        self.fresh({})
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        self.assertEqual(helpers.node_of(snap, "t").get("last_outcome"), "retry_later", "tool outcome must come from structuredContent.outcome")
        self.assertEqual(snap["run"]["result"]["data"], {"k": "v"})

    def test_tool_node_failure_retried_then_recovered(self):
        name = self.uniq("tool-fail-once")
        spec = wf(
            name,
            [
                tool_node("t", "mcp:test/fail_once", next={"done": "finish"}, arguments={"text": "second try"}, max_attempts=2, backoff_s=0, timeout_s=10),
                end("finish"),
            ],
            entry="t",
        )
        self.env.save_workflow_ok(spec)
        self.fresh({})
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        attempts = helpers.node_of(snap, "t")["attempts"]
        self.assertEqual(len(attempts), 2, f"isError result must trigger retry: attempts={len(attempts)}")
        self.assertTrue(attempts[0]["status"] == "failed", f"first tool attempt should be failed: {attempts[0].get('status')}")
        self.assertEqual(attempts[1]["status"], "completed")
        self.assertEqual(snap["run"]["result"]["data"]["text"], "second try")
        self.assertIn("recovered", helpers.node_of(snap, "t").get("last_summary") or "", "node summary should come from the successful retry")
        self.assertGreaterEqual(snap["run"]["usage"]["tool_calls"], 2)

    def test_tool_node_persistent_failure_routes_error_or_blocks(self):
        name = self.uniq("tool-fail")
        spec = wf(
            name,
            [
                tool_node("t", "mcp:test/fail", next={"done": "finish", "error": "recover"}, arguments={"message": "always broken"}, max_attempts=2, backoff_s=0, timeout_s=10),
                agent("recover", next={"done": "finish"}),
                end("finish"),
            ],
            entry="t",
        )
        self.env.save_workflow_ok(spec)
        self.fresh({"nodes": {"recover": {"steps": [respond("done", summary="recovered from tool failure", data={"recovered": True})]}}})
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        attempts = helpers.node_of(snap, "t")["attempts"]
        self.assertEqual(len(attempts), 2, "persistent tool failure must exhaust max_attempts")
        self.assertEqual(len(self.env.requests("recover")), 1)
        self.assertTrue(attempts[0].get("error") or attempts[0].get("status") == "failed")
        self.assertEqual(snap["run"]["result"]["data"], {"recovered": True})

    def test_tool_node_timeout_marked_timed_out(self):
        name = self.uniq("tool-timeout")
        spec = wf(
            name,
            [
                tool_node(
                    "t",
                    "mcp:test/sleep",
                    next={"done": "finish", "error": "recover"},
                    arguments={"seconds": 1.2},
                    timeout_s=0.35,
                    max_attempts=2,
                    backoff_s=0,
                ),
                agent("recover", next={"done": "finish"}),
                end("finish"),
            ],
            entry="t",
        )
        self.env.save_workflow_ok(spec)
        self.fresh({"nodes": {"recover": {"steps": [respond("done", summary="recovered after tool timeout", data={"timed_out": True})]}}})
        t0 = time.time()
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)
        elapsed = time.time() - t0
        attempts = helpers.node_of(snap, "t")["attempts"]
        self.assertEqual(len(attempts), 2, f"expected 2 timed-out tool attempts, got {len(attempts)}")
        self.assertEqual([a["status"] for a in attempts], ["timed_out", "timed_out"], f"tool timeout attempts: {[a.get('status') for a in attempts]}")
        self.assertEqual(snap["run"]["result"]["data"], {"timed_out": True})
        self.assertLess(elapsed, 4.0, f"tool timeout must be enforced (elapsed {elapsed:.2f}s)")


class FailureRoutingTests(SharedEnvCase):
    def test_missing_provider_is_node_error(self):
        # provider name not configured -> ConfigError/validation at runtime; should block with a clear error, not 500
        name = self.uniq("bad-provider")
        spec = wf(name, [agent("start", next={"done": "finish"}, provider="no-such-provider"), end("finish")])
        save = self.env.save_workflow(spec)
        if save.status == 422:
            self.skipTest("validator already rejects unknown provider at save time (acceptable; no provider registry at validate time)")
        self.assertIn(save.status, (200, 201), f"unexpected save response: {save!r}")
        self.fresh({})
        resp = self.env.create_run(name)
        if resp.status == 422:
            # acceptable: start-time provider validation
            return
        self.assertIn(resp.status, (200, 202), f"create run: {resp!r}")
        run_id = resp.json()["run"]["id"]
        snap = self.env.wait_snapshot(run_id, lambda s: s["run"]["status"] in ("blocked", "failed"), timeout=15)
        self.assertIn(snap["run"]["status"], ("blocked", "failed"), f"unknown provider must not be silently ignored: {snapshot_summary(snap)}")

    def test_unknown_capability_in_tool_node_fails_cleanly(self):
        name = self.uniq("unknown-cap")
        spec = wf(
            name,
            [
                tool_node("t", "mcp:test/does_not_exist", next={"done": "finish", "error": "recover"}, max_attempts=2, backoff_s=0, timeout_s=10),
                agent("recover", next={"done": "finish"}),
                end("finish"),
            ],
            entry="t",
        )
        self.env.save_workflow_ok(spec)
        self.fresh({"nodes": {"recover": {"steps": [respond("done", summary="unknown tool handled", data={"handled": True})]}}})
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("recover")), 1, "unknown capability must not fabricate success; it must route to error")
        self.assertEqual(snap["run"]["result"]["data"], {"handled": True})


if __name__ == "__main__":
    unittest.main()
