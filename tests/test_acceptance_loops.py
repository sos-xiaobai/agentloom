"""Acceptance: loop guards, budgets, no-progress detection, and /retry extension.

Covers docs/contracts.md §3.1 loop guardrails, §5 /retry, §7 budget accounting
and §10 "直接与循环工作流 / 预算 / 无进展" bullets.

Every guard test asserts three things:
  1. the run is *blocked* (never spins forever, never silently fails),
  2. the blocker kind is the contract-specified one (loop_limit_exceeded /
     budget_exhausted / no_progress),
  3. `/retry` (with guidance and/or `extend`) actually resumes the preserved
     token and completes, rather than restarting from scratch.
"""
from __future__ import annotations

import json
import time
import unittest

import helpers
from helpers import SharedEnvCase, agent, end, open_blockers, snapshot_summary, wf


BASE_POLICY = {
    "max_steps": 50,
    "max_visits_per_node": 10,
    "max_agent_calls": 20,
    "max_tokens": 1000000,
    "max_wall_seconds": 120,
    "max_parallel": 3,
    "no_progress_limit": 50,
    "context_budget_tokens": 8000,
}


def policy(**overrides):
    p = dict(BASE_POLICY)
    p.update(overrides)
    return p


def resp(outcome="done", **extra):
    body = {"outcome": outcome}
    body.update(extra)
    return {"action": "respond", "response": body}


class LoopAndBudgetTests(SharedEnvCase):
    def loop_wf(self, name, pol, **nodekw):
        return wf(
            name,
            [agent("spin", next={"again": "spin", "done": "finish"}, **nodekw), end("finish")],
            entry="spin",
            policy=pol,
        )

    def _retry(self, run_id, **body):
        r = self.env.action(run_id, "retry", body)
        self.assertIn(r.status, (200, 202), f"retry must be accepted for a blocked run: {r!r}")
        return r

    # -- max_visits ------------------------------------------------------
    def test_max_visits_blocks_then_retry_with_guidance_completes(self):
        name = self.uniq("max-visits")
        self.env.save_workflow_ok(self.loop_wf(name, policy(max_visits_per_node=2, no_progress_limit=50)))
        self.fresh(
            {
                "nodes": {
                    "spin": {
                        "steps": [
                            resp("again", summary="visit one", state_patch={"tick": 1}),
                            resp("again", summary="visit two", state_patch={"tick": 2}),
                            resp("done", summary="third visit done", data={"visits": 3}, state_patch={"tick": 3}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id)
        blk = helpers.blocker_of(snap)
        self.assertEqual(blk["kind"], "loop_limit_exceeded", f"max_visits must block with loop_limit_exceeded: {blk!r}")
        self.assertEqual(snap["run"]["usage"]["steps"], 2, f"steps should count the two dispatches: {snap['run']['usage']}")
        self.assertEqual(helpers.node_of(snap, "spin")["visits"], 2, f"node.visits: {helpers.node_of(snap, 'spin')['visits']}")
        self.assertEqual(len(self.env.requests("spin")), 2, "the third visit must not be dispatched while blocked")
        self.assertEqual(snap["run"]["state"], {"tick": 2}, "state from completed visits must be preserved")

        self._retry(run_id, guidance="Stop looping: use outcome done now.")
        snap = self.env.wait_completed(run_id)
        reqs = self.env.requests("spin")
        self.assertEqual(len(reqs), 3, "retry must re-dispatch the preserved token once, not restart the loop")
        self.assertIn("Stop looping", " ".join(g.get("message", "") for g in (reqs[2]["guidance"] or [])))
        self.assertEqual(snap["run"]["usage"]["steps"], 3)
        self.assertEqual(helpers.node_of(snap, "spin")["visits"], 3)
        self.assertEqual(snap["run"]["result"]["data"], {"visits": 3})
        self.assertEqual(snap["run"]["state"], {"tick": 3})
        self.assertFalse(open_blockers(snap))
        kinds = [(b.get("kind"), b.get("status")) for b in snap["blockers"]]
        self.assertIn(("loop_limit_exceeded", "resolved"), kinds, f"blocker should be resolved, got {kinds}")
        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertIn("run.retry_requested", types)

    def test_max_visits_node_override(self):
        name = self.uniq("node-max-visits")
        spec = wf(
            name,
            [
                agent("spin", next={"again": "spin", "done": "finish"}, max_visits=1),
                end("finish"),
            ],
            entry="spin",
            policy=policy(max_visits_per_node=5, no_progress_limit=50),
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "spin": {
                        "steps": [
                            resp("again", summary="one", state_patch={"tick": 1}),
                            resp("done", summary="two", state_patch={"tick": 2}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id)
        self.assertEqual(helpers.blocker_of(snap)["kind"], "loop_limit_exceeded")
        self.assertEqual(helpers.node_of(snap, "spin")["visits"], 1, "node-level max_visits must override policy max_visits_per_node")
        self.assertEqual(len(self.env.requests("spin")), 1)

        self._retry(run_id, guidance="proceed")
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("spin")), 2)
        self.assertEqual(snap["run"]["status"], "completed")
        self.assertEqual(snap["run"]["state"], {"tick": 2})
        self.assertFalse(open_blockers(snap))

    def test_retry_default_extend_allows_two_more_visits(self):
        # contract default extend: visits +2, so a max_visits=1 node gets 3 visits total
        name = self.uniq("default-visits")
        self.env.save_workflow_ok(self.loop_wf(name, policy(max_visits_per_node=1, no_progress_limit=50)))
        self.fresh(
            {
                "nodes": {
                    "spin": {
                        "steps": [
                            resp("again", summary="one", state_patch={"tick": 1}),
                            resp("again", summary="two", state_patch={"tick": 2}),
                            resp("done", summary="three", state_patch={"tick": 3}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id)
        self.assertEqual(helpers.blocker_of(snap)["kind"], "loop_limit_exceeded")
        self._retry(run_id)  # no extend -> defaults (visits +2)
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("spin")), 3, "default /retry extend must raise visits limit by 2")
        self.assertEqual(snap["run"]["result"]["state"], {"tick": 3})

    def test_explicit_extend_visits_is_incremental(self):
        name = self.uniq("extend-visits")
        self.env.save_workflow_ok(self.loop_wf(name, policy(max_visits_per_node=1, no_progress_limit=50)))
        self.fresh(
            {
                "nodes": {
                    "spin": {
                        "steps": [
                            resp("again", summary="one", state_patch={"tick": 1}),
                            resp("again", summary="two", state_patch={"tick": 2}),
                            resp("done", summary="three", state_patch={"tick": 3}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id)
        self.assertEqual(helpers.blocker_of(snap)["kind"], "loop_limit_exceeded")

        self._retry(run_id, extend={"visits": 1}, guidance="one more try")
        snap = self.env.wait_blocked(run_id)
        self.assertEqual(helpers.blocker_of(snap)["kind"], "loop_limit_exceeded", "extend.visits=1 should allow exactly one more visit")
        self.assertEqual(len(self.env.requests("spin")), 2)

        self._retry(run_id, extend={"visits": 1}, guidance="last try")
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("spin")), 3)
        self.assertFalse(open_blockers(snap))

    # -- max_steps -------------------------------------------------------
    def test_max_steps_blocks_budget_exhausted_then_extend_completes(self):
        name = self.uniq("max-steps")
        spec = wf(
            name,
            [
                agent("a", next={"done": "b"}),
                agent("b", next={"done": "a", "finish": "finish"}),
                end("finish"),
            ],
            entry="a",
            policy=policy(max_steps=3, max_visits_per_node=10, no_progress_limit=50),
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "a": {
                        "steps": [
                            resp("done", summary="a1", state_patch={"tick": 1}),
                            resp("done", summary="a2", state_patch={"tick": 3}),
                        ]
                    },
                    "b": {
                        "steps": [
                            resp("done", summary="b1", state_patch={"tick": 2}),
                            resp("finish", summary="b2 finish", data={"finished": True}, state_patch={"tick": 4}),
                        ]
                    },
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id)
        blk = helpers.blocker_of(snap)
        # steps is a loop guard (access/steps limit) -> loop_limit_exceeded; agent/token/wall budgets -> budget_exhausted
        self.assertEqual(blk["kind"], "loop_limit_exceeded", f"max_steps must block with loop_limit_exceeded: {blk!r}")
        self.assertIn("steps", str((blk.get("details") or {}).get("budget", "")) + " " + str(blk.get("message", "")), f"blocker should mention the steps budget: {blk!r}")
        self.assertEqual(snap["run"]["usage"]["steps"], 3, "steps budget must be checked before dispatch")
        self.assertEqual(len(self.env.requests("a")), 2)
        self.assertEqual(len(self.env.requests("b")), 1, "the 4th dispatch (b) must not happen before retry")
        self.assertEqual([helpers.node_of(snap, "b")["visits"]], [1])

        self._retry(run_id, extend={"steps": 1}, guidance="finish now")
        snap = self.env.wait_completed(run_id)
        self.assertEqual(snap["run"]["usage"]["steps"], 4)
        b_reqs = self.env.requests("b")
        self.assertEqual(len(b_reqs), 2, "retry must re-dispatch the blocked node (b), not restart from entry")
        self.assertIn("finish now", " ".join(g.get("message", "") for g in (b_reqs[1]["guidance"] or [])))
        self.assertEqual(snap["run"]["result"]["data"], {"finished": True})
        self.assertFalse(open_blockers(snap))

    def test_retry_default_extend_steps_allows_eight_more_steps(self):
        name = self.uniq("default-steps")
        self.env.save_workflow_ok(self.loop_wf(name, policy(max_steps=1, max_visits_per_node=10, no_progress_limit=50)))
        self.fresh(
            {
                "nodes": {
                    "spin": {
                        "steps": [
                            resp("again", summary="one", state_patch={"tick": 1}),
                            resp("again", summary="two", state_patch={"tick": 2}),
                            resp("again", summary="three", state_patch={"tick": 3}),
                            resp("again", summary="four", state_patch={"tick": 4}),
                            resp("done", summary="five", state_patch={"tick": 5}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id)
        self.assertEqual(helpers.blocker_of(snap)["kind"], "loop_limit_exceeded")
        self.assertEqual(snap["run"]["usage"]["steps"], 1)
        self._retry(run_id)  # defaults: steps +8
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("spin")), 5, "default /retry extend must raise the steps budget by 8 (enough for 4 more)")
        self.assertEqual(snap["run"]["usage"]["steps"], 5)

    # -- agent_calls -----------------------------------------------------
    def test_max_agent_calls_blocks_then_extend_completes(self):
        name = self.uniq("max-calls")
        self.env.save_workflow_ok(self.loop_wf(name, policy(max_agent_calls=2, no_progress_limit=50)))
        self.fresh(
            {
                "nodes": {
                    "spin": {
                        "steps": [
                            resp("again", summary="call one", state_patch={"tick": 1}),
                            resp("again", summary="call two", state_patch={"tick": 2}),
                            resp("done", summary="call three", state_patch={"tick": 3}, data={"ok": True}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id)
        self.assertEqual(helpers.blocker_of(snap)["kind"], "budget_exhausted")
        self.assertEqual(snap["run"]["usage"]["agent_calls"], 2)
        self.assertEqual(len(self.env.requests("spin")), 2, "third agent call must not be dispatched")

        self._retry(run_id, extend={"agent_calls": 1}, guidance="one more call")
        snap = self.env.wait_completed(run_id)
        self.assertEqual(snap["run"]["usage"]["agent_calls"], 3)
        self.assertEqual(len(self.env.requests("spin")), 3)
        self.assertEqual(snap["run"]["result"]["data"], {"ok": True})

    # -- tokens ----------------------------------------------------------
    def test_max_tokens_blocks_budget_exhausted_then_extend_completes(self):
        name = self.uniq("max-tokens")
        self.env.save_workflow_ok(self.loop_wf(name, policy(max_tokens=250, no_progress_limit=50)))
        self.fresh(
            {
                "nodes": {
                    "spin": {
                        "steps": [
                            resp("again", summary="tokens 200", usage={"input_tokens": 150, "output_tokens": 50}, state_patch={"tick": 1}),
                            resp("again", summary="tokens 300", usage={"input_tokens": 70, "output_tokens": 30}, state_patch={"tick": 2}),
                            resp("done", summary="tokens 350", usage={"input_tokens": 30, "output_tokens": 20}, state_patch={"tick": 3}, data={"done": True}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id)
        blk = helpers.blocker_of(snap)
        self.assertEqual(blk["kind"], "budget_exhausted", f"token budget must block with budget_exhausted: {blk!r}")
        usage = snap["run"]["usage"]
        self.assertGreaterEqual(usage["tokens"], 250, f"token budget should be exhausted: {usage}")
        self.assertLess(usage["tokens"], 350, f"the run must stop before executing all three planned calls: {usage}")
        self.assertEqual(len(self.env.requests("spin")), usage["agent_calls"], "agent_calls should equal executed provider calls")

        self._retry(run_id, extend={"tokens": 500}, guidance="budget extended")
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("spin")), 3)
        self.assertEqual(snap["run"]["usage"]["tokens"], 350, f"final token usage: {snap['run']['usage']}")
        self.assertEqual(snap["run"]["result"]["data"], {"done": True})
        self.assertFalse(open_blockers(snap))

    # -- wall clock ------------------------------------------------------
    def test_max_wall_seconds_blocks_budget_exhausted_then_extend_completes(self):
        name = self.uniq("max-wall")
        spec = wf(
            name,
            [
                agent("start", next={"done": "slow"}, timeout_s=10),
                agent("slow", next={"done": "finish"}, timeout_s=10),
                end("finish"),
            ],
            entry="start",
            policy=policy(max_wall_seconds=0.5, max_agent_calls=5, max_steps=10, no_progress_limit=50),
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {
                                "action": "sleep_ignore_cancel",
                                "seconds": 0.9,
                                "response": {"outcome": "done", "summary": "slow but completed", "state_patch": {"tick": 1}},
                            }
                        ]
                    },
                    "slow": {"steps": [resp("done", summary="after extension", data={"after_wall": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id, timeout=15)
        blk = helpers.blocker_of(snap)
        self.assertEqual(blk["kind"], "budget_exhausted", f"exceeding max_wall_seconds must block with budget_exhausted: {blk!r}; {snapshot_summary(snap)}")
        self.assertEqual(len(self.env.requests("slow")), 0, "next node must not be dispatched after wall budget is exceeded")
        self.assertEqual(len(self.env.requests("start")), 1)

        self._retry(run_id, extend={"wall_seconds": 10}, guidance="wall clock extended")
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("slow")), 1)
        self.assertEqual(snap["run"]["result"]["data"], {"after_wall": True})
        self.assertFalse(open_blockers(snap))

    # -- no progress -----------------------------------------------------
    def _no_progress_scenario(self, recover_marker="RECOVER"):
        gate_step = {
            "if_guidance": {
                "contains": recover_marker,
                "then": {
                    "action": "respond",
                    "response": {"outcome": "done", "summary": "guided recovery", "data": {"guided": True}},
                },
                "else": {
                    "action": "respond",
                    "response": {"outcome": "again", "summary": "same outcome, nothing new"},
                },
            }
        }
        return {"nodes": {"spin": {"steps": [gate_step] * 8}}}

    def test_no_progress_blocks_then_retry_with_guidance_recovers(self):
        name = self.uniq("no-progress")
        self.env.save_workflow_ok(self.loop_wf(name, policy(no_progress_limit=2, max_visits_per_node=12, max_steps=30)))
        self.fresh(self._no_progress_scenario())
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id)
        blk = helpers.blocker_of(snap)
        self.assertEqual(blk["kind"], "no_progress", f"oscillation without progress must block with no_progress: {blk!r}")
        calls = len(self.env.requests("spin"))
        self.assertGreaterEqual(calls, 2, "no_progress_limit=2 should take at least two completions")
        self.assertLessEqual(calls, 3, f"no_progress_limit=2 must stop after at most 3 completions, got {calls}")
        self.assertEqual(snap["run"]["usage"]["steps"], calls)

        self._retry(run_id, guidance="RECOVER: the root cause is the RXNE interrupt during DMA; use outcome done.")
        snap = self.env.wait_completed(run_id)
        reqs = self.env.requests("spin")
        self.assertEqual(len(reqs), calls + 1, "retry must re-run the stalled token once, then finish")
        self.assertIn("RECOVER", " ".join(g.get("message", "") for g in (reqs[-1]["guidance"] or [])))
        self.assertEqual(snap["run"]["result"]["data"], {"guided": True})
        self.assertFalse(open_blockers(snap))
        evs = self.env.events(run_id).json()["events"]
        opened = [e for e in evs if e.get("type") == "blocker.opened" and (e.get("payload") or {}).get("kind") == "no_progress"]
        self.assertTrue(opened, "expected blocker.opened event with kind=no_progress")
        self.assertIn("run.retry_requested", [e.get("type") for e in evs])

    def test_state_progress_prevents_false_no_progress(self):
        name = self.uniq("progress-state")
        self.env.save_workflow_ok(self.loop_wf(name, policy(no_progress_limit=2)))
        self.fresh(
            {
                "nodes": {
                    "spin": {
                        "steps": [
                            resp("again", summary="progress 1", state_patch={"tick": 1}),
                            resp("again", summary="progress 2", state_patch={"tick": 2}),
                            resp("again", summary="progress 3", state_patch={"tick": 3}),
                            resp("again", summary="progress 4", state_patch={"tick": 4}),
                            resp("done", summary="finished", state_patch={"tick": 5}, data={"ok": True}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("spin")), 5, "state changes each visit must reset the no-progress counter")
        self.assertFalse(any(b.get("kind") == "no_progress" for b in snap.get("blockers", [])), f"no_progress must not fire when state changes: {snap.get('blockers')!r}")
        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertNotIn("run.status_changed:blocked", types)
        self.assertNotIn("blocker.opened", types)

    def test_artifact_progress_prevents_false_no_progress(self):
        name = self.uniq("progress-artifact")
        self.env.save_workflow_ok(self.loop_wf(name, policy(no_progress_limit=2)))
        self.fresh(
            {
                "nodes": {
                    "spin": {
                        "steps": [
                            resp("again", summary="artifact 1", artifacts=[{"kind": "note", "title": "tick-1", "content": "artifact content one"}]),
                            resp("again", summary="artifact 2", artifacts=[{"kind": "note", "title": "tick-2", "content": "artifact content two"}]),
                            resp("again", summary="artifact 3", artifacts=[{"kind": "note", "title": "tick-3", "content": "artifact content three"}]),
                            resp("done", summary="artifact 4", artifacts=[{"kind": "note", "title": "tick-4", "content": "artifact content four"}], data={"ok": True}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("spin")), 4, "new artifacts each visit must reset the no-progress counter")
        self.assertEqual(len(snap["artifacts"]), 4)
        self.assertFalse(any(b.get("kind") == "no_progress" for b in snap.get("blockers", [])))

    def test_claim_progress_prevents_false_no_progress(self):
        name = self.uniq("progress-claim")
        self.env.save_workflow_ok(self.loop_wf(name, policy(no_progress_limit=2)))

        def hypothesis(i):
            return {"text": f"hypothesis {i}", "kind": "hypothesis", "key": f"h{i}"}

        self.fresh(
            {
                "nodes": {
                    "spin": {
                        "steps": [
                            resp("again", summary="claim 1", claims=[hypothesis(1)]),
                            resp("again", summary="claim 2", claims=[hypothesis(2)]),
                            resp("again", summary="claim 3", claims=[hypothesis(3)]),
                            resp("done", summary="claim 4", claims=[hypothesis(4)], data={"ok": True}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("spin")), 4, "new claims each visit must reset the no-progress counter")
        self.assertEqual(len(snap["claims"]), 4)
        self.assertFalse(any(b.get("kind") == "no_progress" for b in snap.get("blockers", [])))

    def test_guidance_added_mid_loop_resets_no_progress(self):
        # steer (queue) adds guidance while the run is still looping -> must reset the stall counter
        name = self.uniq("progress-guidance")
        self.env.save_workflow_ok(self.loop_wf(name, policy(no_progress_limit=2, max_visits_per_node=12, max_steps=30)))

        gate = {
            "if_guidance": {
                "contains": "RECOVER",
                "then": {
                    "action": "sleep",
                    "seconds": 0.3,
                    "response": {"outcome": "done", "summary": "done after steer", "data": {"ok": True}},
                },
                "else": {
                    "action": "sleep",
                    "seconds": 0.3,
                    "response": {"outcome": "again", "summary": "no progress"},
                },
            }
        }
        # visits are slow enough for the test to inject guidance between them
        steps = [gate] * 8
        self.fresh({"nodes": {"spin": {"steps": steps}}})
        run_id = self.env.start_run(name)
        # wait until the first visit completed, then steer before the stall limit can trip (limit=2)
        self.env.wait_snapshot(
            run_id,
            lambda s: s["run"]["usage"]["steps"] >= 1 and helpers.node_of(s, "spin").get("visits", 0) >= 1,
            timeout=10,
        )
        r = self.env.action(run_id, "steer", {"message": "RECOVER: guidance arrives mid-loop"})
        self.assertIn(r.status, (200, 202), f"steer on running run: {r!r}")
        snap = self.env.wait_completed(run_id)
        self.assertFalse(any(b.get("kind") == "no_progress" for b in snap.get("blockers", [])), f"guidance must reset the stall counter: {snap.get('blockers')!r}")
        last = self.env.requests("spin")[-1]
        self.assertIn("RECOVER", " ".join(g.get("message", "") for g in (last["guidance"] or [])))
        self.assertLessEqual(len(self.env.requests("spin")), 4, "guidance queued during loop should cause recovery soon")

    def test_stall_recovers_after_progress_then_stalls_again(self):
        # progress resets the counter; a fresh stall after progress should need another full limit
        name = self.uniq("stall-reset")
        self.env.save_workflow_ok(self.loop_wf(name, policy(no_progress_limit=2, max_visits_per_node=12, max_steps=30)))
        gate = {
            "if_guidance": {
                "contains": "RECOVER",
                "then": {"action": "respond", "response": {"outcome": "done", "summary": "guided", "data": {"ok": True}}},
                "else": {"action": "respond", "response": {"outcome": "again", "summary": "stalling"}},
            }
        }
        steps = [
            {"action": "respond", "response": {"outcome": "again", "summary": "state change 1", "state_patch": {"tick": 1}}},
            {"action": "respond", "response": {"outcome": "again", "summary": "stall 1"}},
            {"action": "respond", "response": {"outcome": "again", "summary": "stall 2"}},
            gate,
            gate,
        ]
        self.fresh({"nodes": {"spin": {"steps": steps}}})
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id)
        self.assertEqual(helpers.blocker_of(snap)["kind"], "no_progress")
        calls = len(self.env.requests("spin"))
        # 1 progress completion + 2 stall completions (the stall baseline was reset by state change)
        self.assertEqual(calls, 3, f"expected 1 progress + 2 stalls before blocking, got {calls} calls")
        self._retry(run_id, guidance="RECOVER now")
        self.env.wait_completed(run_id)


if __name__ == "__main__":
    unittest.main()
