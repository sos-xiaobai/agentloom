"""Acceptance: fork/join concurrency semantics and human_gate lifecycle.

Covers docs/contracts.md §3.1 fork/join + human gate, §6 Blocker/Decision,
§7 scheduling, §10 fork/join & human gate bullets.
"""
from __future__ import annotations

import json
import time
import unittest

import helpers
from helpers import (
    SharedEnvCase,
    agent,
    end,
    fork,
    gate,
    join,
    open_blockers,
    snapshot_summary,
    wf,
)


def resp(outcome="done", **extra):
    body = {"outcome": outcome}
    body.update(extra)
    return {"action": "respond", "response": body}


def make_fork_wf(name, *, policy=None, a_next=None, b_next=None, extra_nodes=None, branches=None, join_node="merge"):
    """start -> fork(a,b) -> join -> synth(agent) -> end.

    The join itself never calls a provider (it is an engine node); ``synth`` is the
    first agent after the join and must receive the merged branch results.
    """
    nodes = [
        agent("start", next={"done": "fan"}),
        fork("fan", branches or ["a", "b"], join_node),
        agent("a", next=a_next or {"done": join_node}),
        agent("b", next=b_next or {"done": join_node}),
    ]
    if extra_nodes:
        nodes += [n for n in extra_nodes if n["id"] not in {x["id"] for x in nodes}]
    nodes += [
        join(join_node, next={"done": "synth"}),
        agent("synth", next={"done": "finish"}),
        end("finish"),
    ]
    spec = wf(name, nodes, entry="start")
    if policy:
        spec["policy"] = policy
    return spec


class ForkJoinTests(SharedEnvCase):
    def test_fork_runs_branches_in_parallel_and_join_sees_branch_results(self):
        name = self.uniq("fork-parallel")
        spec = make_fork_wf(name)
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [resp("done", summary="kickoff", state_patch={"seed": 1})]},
                    "a": {
                        "steps": [
                            {
                                "action": "sleep",
                                "seconds": 0.7,
                                "response": {"outcome": "done", "summary": "A summary", "data": {"from": "a", "n": 1}, "state_patch": {"a_done": True}},
                            }
                        ]
                    },
                    "b": {
                        "steps": [
                            {
                                "action": "sleep",
                                "seconds": 0.7,
                                "response": {"outcome": "done", "summary": "B summary", "data": {"from": "b", "n": 2}, "state_patch": {"b_done": True}},
                            }
                        ]
                    },
                    "synth": {"steps": [resp("done", summary="synthesized", data={"merged": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)

        # --- concurrency proof from provider timeline ---
        timeline = self.env.timeline()
        starts = {e["node"]: e["ts"] for e in timeline if e["event"] == "start" and e["node"] in ("a", "b")}
        ends = {e["node"]: e["ts"] for e in timeline if e["event"] == "end" and e["node"] in ("a", "b")}
        self.assertEqual(set(starts), {"a", "b"}, f"both branches must start: {timeline!r}")
        self.assertEqual(set(ends), {"a", "b"})
        overlap = min(ends["a"], ends["b"]) - max(starts["a"], starts["b"])
        span = max(ends["a"], ends["b"]) - min(starts["a"], starts["b"])
        self.assertGreater(overlap, 0.3, f"branch providers must overlap in time (parallel), overlap={overlap:.2f}s; starts={starts} ends={ends}")
        self.assertLess(span, 1.2, f"two 0.7s branches should run concurrently (span={span:.2f}s); sequential would be >= 1.4s")
        self.assertGreaterEqual(span, 0.6, "branches should actually take their provider sleep time")

        # --- join must wait for the slowest branch; synth is the first agent after the join ---
        synth_reqs = self.env.requests("synth")
        self.assertEqual(len(synth_reqs), 1, "post-join agent should be dispatched exactly once")
        self.assertGreaterEqual(synth_reqs[0]["ts"], max(ends.values()) - 0.08, "join/synthesis must start only after all branches complete")
        self.assertEqual(len(self.env.requests("start")), 1)

        # --- join data and downstream context carry branch results from both branches ---
        merge_node = helpers.node_of(snap, "merge")
        self.assertEqual(merge_node.get("status"), "done")
        merge_attempts = merge_node.get("attempts") or []
        self.assertTrue(merge_attempts, f"join node should record a synthesized attempt: {merge_node!r}")
        join_data = merge_attempts[-1].get("data")
        self.assertIsInstance(join_data, dict)
        join_br = join_data.get("branch_results")
        self.assertTrue(join_br, f"join attempt data must include branch_results: {join_data!r}")

        ctx = synth_reqs[0]["context"]
        br = ctx.get("branch_results")
        self.assertTrue(br, f"the agent after join must receive branch_results in its ContextPacket, got {br!r}")
        br_dump = json.dumps(br, ensure_ascii=False)
        for needle in ("A summary", "B summary"):
            self.assertIn(needle, br_dump, f"branch_results should contain {needle!r}: {br_dump[:800]}")
        self.assertTrue('"from": "a"' in br_dump or '"from":"a"' in br_dump, f"branch data should be present in branch_results: {br_dump[:800]}")
        self.assertTrue('"from": "b"' in br_dump or '"from":"b"' in br_dump, f"branch data should be present in branch_results: {br_dump[:800]}")
        # branch outputs should be present in the downstream user prompt as data, not as raw hidden reasoning
        self.assertIn("A summary", synth_reqs[0]["user_prompt"] or "", "post-join prompt should include branch summaries")
        self.assertIn("B summary", synth_reqs[0]["user_prompt"] or "")
        self.assertIn("branch_results", synth_reqs[0]["user_prompt"] or "", "post-join prompt should have a branch_results section")

        # --- snapshot / result / accounting ---
        run = snap["run"]
        self.assertEqual(run["result"]["data"], {"merged": True})
        self.assertEqual(run["state"], {"seed": 1, "a_done": True, "b_done": True}, "state patches from parallel branches must both be applied")
        self.assertEqual(run["usage"]["steps"], 5, "steps = non-fork, non-end node visits: start + a + b + join + synth = 5")
        self.assertEqual(run["usage"]["agent_calls"], 4, "agent_calls = start + a + b + synth (join is not an agent call)")
        self.assertEqual(helpers.node_of(snap, "fan").get("status"), "done")
        self.assertEqual(helpers.node_of(snap, "merge").get("status"), "done")
        self.assertEqual(helpers.node_of(snap, "a").get("last_outcome"), "done")
        self.assertEqual(helpers.node_of(snap, "b").get("last_outcome"), "done")
        self.assertEqual(helpers.node_of(snap, "merge").get("last_outcome"), "done")
        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertGreaterEqual(types.count("node.started"), 4)
        self.assertGreaterEqual(types.count("node.completed"), 4)

    def test_branch_custom_outcomes_and_error_route_inside_branch(self):
        name = self.uniq("branch-outcomes")
        nodes = [
            agent("start", next={"done": "fan"}),
            fork("fan", ["a", "b"], "merge"),
            agent("a", next={"found": "merge", "done": "merge", "error": "a_recover"}),
            agent("a_recover", next={"done": "merge"}),
            agent("b", next={"none": "merge", "done": "merge"}),
            join("merge", next={"done": "synth"}),
            agent("synth", next={"done": "finish"}),
            end("finish"),
        ]
        spec = wf(name, nodes, entry="start")
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [resp("done", summary="kickoff")]},
                    "a": {"steps": [{"action": "raise", "exception": "ProviderError", "message": "branch a blew up"}]},
                    "a_recover": {"steps": [resp("done", summary="A recovered", data={"from": "a_recover"})]},
                    "b": {"steps": [resp("none", summary="B found nothing", data={"from": "b", "found": 0})]},
                    "synth": {"steps": [resp("done", summary="merged after recovery", data={"merged": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)
        self.assertEqual(len(self.env.requests("a")), 1, "max_attempts defaults to 1")
        self.assertEqual(len(self.env.requests("a_recover")), 1, "next.error inside a branch must run the in-branch recovery node")
        self.assertEqual(len(self.env.requests("b")), 1)
        self.assertEqual(len(self.env.requests("synth")), 1, "post-join synthesis runs exactly once")
        self.assertEqual(helpers.node_of(snap, "a").get("last_outcome"), "error")
        self.assertEqual(helpers.node_of(snap, "b").get("last_outcome"), "none")
        merge_ctx = self.env.requests("synth")[0]["context"]
        br_dump = json.dumps(merge_ctx.get("branch_results"), ensure_ascii=False)
        self.assertIn("A recovered", br_dump, f"branch_results should reflect the recovery node output: {br_dump[:800]}")
        self.assertIn("B found nothing", br_dump)
        self.assertEqual(snap["run"]["result"]["data"], {"merged": True})

    def test_branch_failure_blocks_node_error_then_retry_recovers_join(self):
        name = self.uniq("branch-fail")
        spec = make_fork_wf(name)
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [resp("done", summary="kickoff")]},
                    "a": {
                        "steps": [
                            {"action": "raise", "exception": "ProviderError", "message": "branch a unavailable"},
                            resp("done", summary="A second attempt", data={"from": "a", "attempt": 2}),
                        ]
                    },
                    "b": {
                        "steps": [
                            resp("done", summary="B done", data={"from": "b"}),
                            resp("done", summary="B done again", data={"from": "b"}),
                        ]
                    },
                    "synth": {"steps": [resp("done", summary="synth after recovery", data={"merged": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_snapshot(
            run_id,
            lambda s: s["run"]["status"] == "blocked" and helpers.node_of(s, "b").get("status") == "done",
            timeout=20,
            desc="blocked after branch failure, other branch settled",
        )
        blk = helpers.blocker_of(snap)
        self.assertIsNotNone(blk, f"branch failure without next.error must block: {snapshot_summary(snap)}")
        self.assertEqual(blk["kind"], "node_error", f"branch failure blocker kind: {blk!r}")
        self.assertTrue(
            blk.get("node_id") == "a" or (blk.get("details") or {}).get("node_id") == "a" or "a" in (blk.get("message") or ""),
            f"branch failure blocker should reference node a: {blk!r}",
        )
        self.assertEqual(len(self.env.requests("synth")), 0, "join/synthesis must not run while a branch is blocked on failure")
        self.assertEqual(len(self.env.requests("a")), 1)

        r = self.env.action(run_id, "retry", {"guidance": "Branch a provider is healthy now; continue."})
        self.assertIn(r.status, (200, 202), f"retry after branch node_error: {r!r}")
        snap = self.env.wait_completed(run_id, timeout=20)
        self.assertEqual(snap["run"]["result"]["data"], {"merged": True})
        self.assertEqual(len(self.env.requests("synth")), 1, "post-join synthesis must run exactly once after the failed branch is recovered")
        self.assertEqual(len(self.env.requests("a")), 2, "retry must re-run the failed branch node")
        self.assertGreaterEqual(len(self.env.requests("b")), 1)
        self.assertFalse(open_blockers(snap))
        synth_ctx = self.env.requests("synth")[0]["context"]
        br_dump = json.dumps(synth_ctx.get("branch_results"), ensure_ascii=False)
        self.assertIn("A second attempt", br_dump, f"recovered branch result should reach the join context: {br_dump[:800]}")
        self.assertIn("B done", br_dump)

    def test_branch_error_route_to_join_marks_failed_branch_result(self):
        # a has `error: merge`: retries exhausted -> branch result with outcome=error/status=failed -> join still runs
        name = self.uniq("branch-error-to-join")
        spec = make_fork_wf(name, a_next={"done": "merge", "error": "merge"})
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [resp("done", summary="kickoff")]},
                    "a": {"steps": [{"action": "raise", "exception": "ProviderError", "message": "a failed permanently"}]},
                    "b": {"steps": [resp("done", summary="B succeeded", data={"ok": True})]},
                    "synth": {"steps": [resp("done", summary="synth with failed branch", data={"synth": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)
        self.assertEqual(snap["run"]["result"]["data"], {"synth": True})
        synth_req = self.env.requests("synth")[0]
        br = synth_req["context"]["branch_results"]
        self.assertEqual(set(br.keys()), {"a", "b"}, f"both branch entries should be present: {br!r}")
        a_res = br["a"]
        self.assertEqual(a_res.get("outcome"), "error", f"failed branch result outcome: {a_res!r}")
        self.assertIn(a_res.get("status"), ("failed", "error"), f"failed branch result status: {a_res!r}")
        self.assertTrue(a_res.get("error"), f"failed branch result should carry the error: {a_res!r}")
        self.assertEqual(br["b"].get("outcome"), "done")
        self.assertEqual(br["b"].get("summary"), "B succeeded")
        self.assertIn("a failed permanently", synth_req["user_prompt"] + json.dumps(br, ensure_ascii=False))
        self.assertFalse(open_blockers(snap), "a branch with next.error -> join must not leave a blocker")

    def test_max_parallel_queues_extra_branches(self):
        name = self.uniq("max-parallel")
        spec = wf(
            name,
            [
                agent("start", next={"done": "fan"}),
                fork("fan", ["a", "b", "c"], "merge"),
                agent("a", next={"done": "merge"}),
                agent("b", next={"done": "merge"}),
                agent("c", next={"done": "merge"}),
                join("merge", next={"done": "synth"}),
                agent("synth", next={"done": "finish"}),
                end("finish"),
            ],
            entry="start",
            policy={"max_parallel": 2, "max_steps": 30, "max_visits_per_node": 5, "max_agent_calls": 10, "max_tokens": 100000, "max_wall_seconds": 60, "no_progress_limit": 10},
        )
        self.env.save_workflow_ok(spec)
        branch_step = {
            "action": "sleep",
            "seconds": 0.45,
            "response": {"outcome": "done", "summary": "branch done"},
        }
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [resp("done", summary="kickoff")]},
                    "a": {"steps": [branch_step]},
                    "b": {"steps": [branch_step]},
                    "c": {"steps": [branch_step]},
                    "synth": {"steps": [resp("done", summary="synth merged all three", data={"merged": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)
        self.assertEqual(snap["run"]["result"]["data"], {"merged": True})
        timeline = self.env.timeline()
        intervals = []
        for node in ("a", "b", "c"):
            st = [e["ts"] for e in timeline if e["event"] == "start" and e["node"] == node]
            en = [e["ts"] for e in timeline if e["event"] == "end" and e["node"] == node]
            self.assertTrue(st and en, f"branch {node} did not run: {timeline!r}")
            intervals.append((st[0], en[0]))
        # sweep-line max concurrency
        points = []
        for st, en in intervals:
            points.append((st, 1))
            points.append((en, -1))
        points.sort(key=lambda p: (p[0], p[1]))
        active = 0
        peak = 0
        for _, delta in points:
            active += delta
            peak = max(peak, active)
        self.assertLessEqual(peak, 2, f"max_parallel=2 violated: peak concurrency {peak}, intervals={intervals}")
        self.assertEqual(peak, 2, f"with 3 branches and max_parallel=2, two should run concurrently: peak={peak}, intervals={intervals}")
        span = max(en for _, en in intervals) - min(st for st, _ in intervals)
        self.assertGreaterEqual(span, 0.8, f"3 branches at concurrency 2 (0.45s each) need at least two waves (~0.9s), span={span:.2f}s")
        self.assertLess(span, 1.9, f"3 branches should not run fully sequentially (span={span:.2f}s)")


class HumanGateTests(SharedEnvCase):
    def _gate_wf(self, name, *, policy=None):
        nodes = [
            agent("start", next={"done": "review"}),
            gate(
                "review",
                [
                    {"id": "approve", "label": "批准继续", "description": "认可证据链并生成报告"},
                    {"id": "reject", "label": "退回补充", "description": "退回并附带修改意见"},
                ],
                next={"approve": "report", "reject": "start"},
                prompt="Review {{ state.phase }} for {{ inputs.bug_report }}",
            ),
            agent("report", next={"done": "finish"}),
            end("finish"),
        ]
        spec = wf(name, nodes, entry="start", inputs={"bug_report": {"type": "string", "required": True}}, state={"phase": "triage"})
        if policy:
            spec["policy"] = policy
        return spec

    def _scenario(self):
        return {
            "nodes": {
                "start": {
                    "steps": [
                        resp("done", summary="draft one", state_patch={"phase": "draft-1"}),
                        resp("done", summary="draft two", state_patch={"phase": "draft-2"}),
                    ]
                },
                "report": {
                    "steps": [
                        resp("done", summary="report generated", data={"report": "final"}),
                    ]
                },
            }
        }

    def _pending_gate(self, env, run_id, timeout=15):
        snap = env.wait_blocked(run_id, timeout=timeout)
        blk = helpers.blocker_of(snap, "human_gate")
        self.assertIsNotNone(blk, f"expected an open human_gate blocker: {snapshot_summary(snap)}")
        return snap, blk

    def test_gate_blocks_waiting_options_prompt_and_waiting_time(self):
        name = self.uniq("gate")
        self.env.save_workflow_ok(self._gate_wf(name))
        self.fresh(self._scenario())
        run_id = self.env.start_run(name, {"bug_report": "BUG-7"})
        snap, blk = self._pending_gate(self.env, run_id)

        self.assertEqual(snap["run"]["status"], "blocked")
        review = helpers.node_of(snap, "review")
        self.assertEqual(review.get("status"), "waiting", f"gate node should be waiting: {review.get('status')}")
        self.assertEqual(blk.get("node_id"), "review")
        self.assertEqual(blk.get("status"), "open")
        self.assertTrue(blk.get("title"), "gate blocker needs a title")
        self.assertTrue(blk.get("message"), "gate blocker needs a message")
        opts = blk.get("options") or []
        self.assertEqual([o.get("id") for o in opts], ["approve", "reject"], f"blocker options must mirror gate decisions: {opts!r}")
        for o in opts:
            self.assertTrue(o.get("label"), f"option needs label: {o!r}")
            self.assertIn("description", o)
        # template-rendered prompt must be discoverable by the UI somewhere in the snapshot
        snap_dump = json.dumps(snap, ensure_ascii=False)
        self.assertIn("Review draft-1 for BUG-7", snap_dump, "rendered gate prompt must be exposed in the snapshot for the UI")
        # while gate is open, no new node may be dispatched
        time.sleep(0.55)
        later = self.env.snapshot(run_id)
        self.assertEqual(len(self.env.requests("report")), 0, "report must not be dispatched while the gate is open")
        self.assertEqual([r["node"] for r in self.env.requests()], ["start"], "only start should have run so far")
        self.assertEqual(helpers.node_of(later, "review").get("status"), "waiting")
        # waiting time accounting
        wm = later["run"]["usage"].get("waiting_ms", 0)
        self.assertGreaterEqual(wm, 250, f"usage.waiting_ms should account for time blocked at the gate (got {wm} after ~0.55s)")
        # gate open does not pretend the run is paused/running
        self.assertEqual(later["run"]["status"], "blocked")
        self.assertFalse(later["run"].get("pause_requested"), "human gate blocking is not a pause request")

        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertIn("node.waiting_human", types, "gate arrival must emit node.waiting_human")
        self.assertIn("blocker.opened", types)
        self.assertIn("run.status_changed", types)
        # note: gate arrival is represented by node.waiting_human (not node.blocked);
        # node.blocked is used for non-gate blockers (loop/budget/no_progress/unhandled).

    def test_invalid_and_duplicate_decisions(self):
        name = self.uniq("gate-invalid")
        self.env.save_workflow_ok(self._gate_wf(name))
        self.fresh(self._scenario())
        run_id = self.env.start_run(name, {"bug_report": "BUG-8"})
        snap, blk = self._pending_gate(self.env, run_id)

        bad_bodies = [
            {"blocker_id": blk["id"], "decision": "not-an-option"},
            {"blocker_id": "blk_does_not_exist", "decision": "approve"},
            {"blocker_id": blk["id"]},
            {"decision": "approve"},
        ]
        for body in bad_bodies:
            with self.subTest(body=body):
                r = self.env.action(run_id, "decisions", body)
                self.assertGreaterEqual(r.status, 400, f"invalid decision must be rejected: {r!r}")
                self.assertLess(r.status, 500, f"invalid decision must be a client error: {r!r}")
                self.assertIsInstance(r.data, dict)
                self.assertIsInstance(r.data.get("error"), dict, f"error envelope missing: {r!r}")
                self.assertFalse(r.ok)
        self.assertEqual(self.env.snapshot(run_id)["run"]["status"], "blocked", "invalid decisions must not change run state")
        self.assertEqual(len(self.env.snapshot(run_id).get("decisions") or []), 0, "invalid decisions must not be recorded")
        self.assertEqual(len(self.env.requests("report")), 0)

        # valid decision: approve
        r = self.env.action(
            run_id,
            "decisions",
            {"blocker_id": blk["id"], "decision": "approve", "comment": "LGTM: evidence is grounded", "data": {"ticket": "T-9"}},
        )
        self.assertIn(r.status, (200, 202), f"valid decision: {r!r}")
        snap = self.env.wait_completed(run_id, timeout=15)
        decisions = snap.get("decisions") or []
        self.assertEqual(len(decisions), 1, f"decisions recorded: {decisions!r}")
        d = decisions[0]
        self.assertEqual(d.get("blocker_id"), blk["id"])
        self.assertEqual(d.get("node_id"), "review")
        self.assertEqual(d.get("decision"), "approve")
        self.assertEqual(d.get("comment"), "LGTM: evidence is grounded")
        self.assertEqual(d.get("data"), {"ticket": "T-9"})
        self.assertTrue(d.get("created_at"))
        self.assertTrue(d.get("id"))
        review = helpers.node_of(snap, "review")
        self.assertEqual(review.get("status"), "done")
        self.assertEqual(review.get("last_outcome"), "approve")
        self.assertIn("LGTM", review.get("last_summary") or "", f"decision comment must become gate summary: {review.get('last_summary')!r}")
        old = [b for b in snap["blockers"] if b["id"] == blk["id"]]
        self.assertTrue(old and old[0]["status"] != "open", f"gate blocker must be resolved: {old!r}")

        # report ran and saw the human decision in context
        rep = self.env.requests("report")
        self.assertEqual(len(rep), 1)
        ctx = rep[0]["context"]
        hd = ctx.get("human_decisions") or []
        self.assertTrue(hd, f"human_decisions missing from downstream context: {ctx.keys()}")
        self.assertEqual(hd[0].get("node_id"), "review")
        self.assertEqual(hd[0].get("decision"), "approve")
        self.assertIn("LGTM", hd[0].get("comment") or "")
        self.assertEqual(rep[0]["state"].get("phase"), "draft-1")
        self.assertEqual(rep[0]["inputs"].get("bug_report"), "BUG-8")

        # duplicate decision after resolution must be rejected
        dup = self.env.action(run_id, "decisions", {"blocker_id": blk["id"], "decision": "approve"})
        self.assertGreaterEqual(dup.status, 400, f"duplicate decision after resolution: {dup!r}")
        self.assertLess(dup.status, 500)
        self.assertEqual(len(self.env.snapshot(run_id).get("decisions") or []), 1)

        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertIn("decision.recorded", types)
        self.assertIn("blocker.resolved", types)

    def test_reject_routes_back_and_second_gate_approval_completes(self):
        name = self.uniq("gate-reject")
        self.env.save_workflow_ok(self._gate_wf(name))
        self.fresh(self._scenario())
        run_id = self.env.start_run(name, {"bug_report": "BUG-9"})
        snap, blk1 = self._pending_gate(self.env, run_id)
        self.assertEqual(len(self.env.requests("start")), 1)
        self.assertEqual(snap["run"]["state"].get("phase"), "draft-1")

        rej = self.env.action(
            run_id,
            "decisions",
            {"blocker_id": blk1["id"], "decision": "reject", "comment": "Add UART log evidence and resubmit", "data": {"missing": "uart.log"}},
        )
        self.assertIn(rej.status, (200, 202), f"reject decision: {rej!r}")
        snap, blk2 = self._pending_gate(self.env, run_id, timeout=15)
        self.assertEqual(len(self.env.requests("start")), 2, "reject must route back to start")
        second_start = self.env.requests("start")[1]
        hd = second_start["context"].get("human_decisions") or []
        self.assertTrue(hd and hd[0].get("decision") == "reject", f"rejection must be visible to the re-run node: {hd!r}")
        self.assertIn("Add UART log evidence", " ".join(str(x) for x in hd))
        self.assertNotEqual(blk2["id"], blk1["id"], "a fresh gate visit must open a new blocker")
        self.assertEqual(blk2.get("status"), "open")
        self.assertEqual(helpers.node_of(snap, "review").get("visits"), 2, "gate node should have been visited twice")
        self.assertEqual(snap["run"]["state"].get("phase"), "draft-2")
        self.assertEqual(len(self.env.requests("report")), 0, "report must wait for the second approval")
        snap_dump = json.dumps(snap, ensure_ascii=False)
        self.assertIn("Review draft-2 for BUG-9", snap_dump, "second gate prompt must render the updated state")

        ok = self.env.action(run_id, "decisions", {"blocker_id": blk2["id"], "decision": "approve", "comment": "Looks good now"})
        self.assertIn(ok.status, (200, 202), f"second approval: {ok!r}")
        snap = self.env.wait_completed(run_id, timeout=15)
        self.assertEqual(len(self.env.requests("report")), 1)
        decisions = snap.get("decisions") or []
        self.assertEqual([d.get("decision") for d in decisions], ["reject", "approve"], f"decisions: {decisions!r}")
        report_ctx = self.env.requests("report")[0]["context"]
        hd_report = report_ctx.get("human_decisions") or []
        self.assertEqual([d.get("decision") for d in hd_report], ["reject", "approve"], f"downstream context should carry both decisions: {hd_report!r}")
        self.assertEqual(snap["run"]["result"]["data"]["report"], "final")

    def test_retry_and_pause_rejected_while_gate_open_steer_queues(self):
        name = self.uniq("gate-controls")
        self.env.save_workflow_ok(self._gate_wf(name))
        self.fresh(self._scenario())
        run_id = self.env.start_run(name, {"bug_report": "BUG-10"})
        snap, blk = self._pending_gate(self.env, run_id)

        # retry must not bypass an open human gate
        r = self.env.action(run_id, "retry", {"guidance": "just skip the gate"})
        self.assertEqual(r.status, 409, f"retry with open human gate must be 409: {r!r}")
        self.assertEqual(r.error_code(), "HUMAN_GATE_OPEN", f"expected HUMAN_GATE_OPEN: {r!r}")
        self.assertEqual(len(self.env.requests("report")), 0)
        self.assertEqual(self.env.snapshot(run_id)["run"]["status"], "blocked")

        # pause only applies to queued/running; blocked gate must not accept pause
        r = self.env.action(run_id, "pause", {"reason": "x"})
        self.assertEqual(r.status, 409, f"pause while blocked at gate must be 409: {r!r}")
        # resume only applies to paused
        r = self.env.action(run_id, "resume", {})
        self.assertEqual(r.status, 409, f"resume while blocked at gate must be 409: {r!r}")
        self.assertEqual(self.env.snapshot(run_id)["run"]["status"], "blocked")

        # steer IS allowed on blocked runs: it queues guidance and must reach the next context
        r = self.env.action(run_id, "steer", {"message": "Remember to cite the uart.log overrun lines", "author": "qa"})
        self.assertIn(r.status, (200, 202), f"steer on blocked run: {r!r}")
        steered = self.env.snapshot(run_id)
        self.assertEqual(steered["run"]["status"], "blocked", "queued steer must not alter gate blocker status")
        self.assertTrue(any(g.get("message", "").startswith("Remember to cite") for g in steered.get("guidance", [])), f"guidance: {steered.get('guidance')!r}")
        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertIn("guidance.added", types, "steer must emit guidance.added immediately")

        # still cannot retry
        r2 = self.env.action(run_id, "retry", {})
        self.assertEqual(r2.status, 409)
        self.assertEqual(r2.error_code(), "HUMAN_GATE_OPEN")

        # approve: queued guidance must be visible in the downstream report context
        r = self.env.action(run_id, "decisions", {"blocker_id": blk["id"], "decision": "approve", "comment": "go"})
        self.assertIn(r.status, (200, 202), f"approve: {r!r}")
        snap = self.env.wait_completed(run_id)
        rep = self.env.requests("report")
        self.assertEqual(len(rep), 1)
        self.assertIn("Remember to cite", " ".join(g.get("message", "") for g in (rep[0]["guidance"] or [])), "queued steer must enter the next agent context")
        self.assertEqual(snap["run"]["result"]["data"]["report"], "final")

    def test_cancel_while_waiting_at_gate(self):
        name = self.uniq("gate-cancel")
        self.env.save_workflow_ok(self._gate_wf(name))
        self.fresh(self._scenario())
        run_id = self.env.start_run(name, {"bug_report": "BUG-11"})
        snap, blk = self._pending_gate(self.env, run_id)
        r = self.env.action(run_id, "cancel", {"reason": "developer withdrew the change"})
        self.assertIn(r.status, (200, 202), f"cancel while blocked at gate: {r!r}")
        snap = self.env.wait_status(run_id, "cancelled", timeout=15)
        run = snap["run"]
        self.assertEqual(run["status"], "cancelled")
        self.assertIsNone(run["result"], "cancelled runs must have result=null")
        self.assertTrue(run.get("cancel_reason") or run.get("end_reason"), f"cancel reason should be recorded: {run.get('cancel_reason')!r}")
        self.assertTrue(run.get("ended_at"))
        # open gate blocker must not remain open on a cancelled run
        self.assertFalse(open_blockers(snap), f"cancelled run still lists open blockers: {open_blockers(snap)!r}")
        # deciding after cancel must be rejected, not resurrect the run
        r2 = self.env.action(run_id, "decisions", {"blocker_id": blk["id"], "decision": "approve"})
        self.assertGreaterEqual(r2.status, 400, f"decision on cancelled run: {r2!r}")
        self.assertLess(r2.status, 500)
        self.assertEqual(len(self.env.requests("report")), 0, "cancelled gate must never dispatch report")
        self.assertEqual(self.env.snapshot(run_id)["run"]["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
