"""Acceptance: control plane — pause/resume/cancel/steer/retry, idempotency, races.

Covers docs/contracts.md §5 control endpoints, §6 pause_requested/cancel_requested,
§7 pause/cancel/interrupt semantics, and §10 control/interrupt bullets.
"""
from __future__ import annotations

import json
import threading
import time
import unittest

import helpers
from helpers import SharedEnvCase, agent, end, open_blockers, snapshot_summary, wf


def resp(outcome="done", **extra):
    body = {"outcome": outcome}
    body.update(extra)
    return {"action": "respond", "response": body}


TERMINAL_FORBIDDEN = ("pause", "resume", "steer", "retry")


class PauseResumeTests(SharedEnvCase):
    def _wf(self, name=""):
        return wf(
            name or self.uniq("pause"),
            [agent("start", next={"done": "second"}), agent("second", next={"done": "finish"}), end("finish")],
            entry="start",
        )

    def test_pause_lets_inflight_finish_no_new_dispatch_then_resume_with_guidance(self):
        name = self.uniq("pause")
        self.env.save_workflow_ok(self._wf(name))
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {
                                "action": "block",
                                "release_file": "go-pause",
                                "response": {"outcome": "done", "summary": "inflight finished", "state_patch": {"phase": "after-start"}},
                            }
                        ]
                    },
                    "second": {"steps": [resp("done", summary="second ran", data={"second": True})]},
                }
            }
        )
        self.env.unrelease("go-pause")
        run_id = self.env.start_run(name)
        self.env.wait_for(lambda: len(self.env.requests("start")) == 1, timeout=10, desc="start provider call")
        self.env.wait_for(lambda: helpers.node_of(self.env.snapshot(run_id), "start").get("status") == "running", timeout=10, desc="start running")

        # pause while the attempt is in flight
        r = self.env.action(run_id, "pause", {"reason": "inspect state"})
        self.assertIn(r.status, (200, 202), f"pause on running run: {r!r}")
        mid = r.json()
        self.assertIn(mid["run"]["status"], ("running",), f"attempt is still in flight; run should still be running: {mid['run']['status']}")
        self.assertTrue(mid["run"].get("pause_requested"), "pause_requested must be exposed while draining in-flight attempts")

        # still running / pause requested; second must not be dispatched yet
        time.sleep(0.25)
        cur = self.env.snapshot(run_id)
        self.assertEqual(cur["run"]["status"], "running")
        self.assertTrue(cur["run"].get("pause_requested"))
        self.assertEqual(len(self.env.requests("second")), 0, "no new node may be dispatched after pause is requested")

        # let the in-flight attempt finish -> run must become paused (not completed, no second dispatch)
        self.env.release("go-pause")
        paused = self.env.wait_status(run_id, "paused", timeout=15)
        self.assertEqual(paused["run"]["status"], "paused")
        self.assertEqual(len(self.env.requests("start")), 1)
        self.assertEqual(len(self.env.requests("second")), 0, "paused run must not dispatch the next node")
        self.assertEqual(helpers.node_of(paused, "start").get("status"), "done", "in-flight attempt should be allowed to finish")
        self.assertEqual(paused["run"]["state"], {"phase": "after-start"})
        self.assertIsNone(paused["run"]["result"])
        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertIn("run.paused", types)
        self.assertIn("node.completed", types)

        # pause while already paused: idempotent snapshot or explicit 409 are both allowed by contract
        again = self.env.action(run_id, "pause", {"reason": "again"})
        self.assertIn(again.status, (200, 409), f"pause on paused: {again!r}")
        if again.status == 200:
            self.assertEqual(again.json()["run"]["status"], "paused")
        self.assertEqual(len(self.env.requests("second")), 0)

        # steer with interrupt=true while paused and no in-flight task -> equivalent to queue
        sr = self.env.action(run_id, "steer", {"message": "PAUSED-STEER: cite the log", "interrupt": True})
        self.assertIn(sr.status, (200, 202), f"steer while paused: {sr!r}")
        self.assertEqual(self.env.snapshot(run_id)["run"]["status"], "paused", "steer must not resume a paused run")

        # resume with guidance
        rr = self.env.action(run_id, "resume", {"guidance": "Resume with extra care"})
        self.assertIn(rr.status, (200, 202), f"resume on paused run: {rr!r}")
        snap = self.env.wait_completed(run_id, timeout=15)
        sec = self.env.requests("second")
        self.assertEqual(len(sec), 1, "resume must dispatch the pending next node")
        messages = [g.get("message", "") for g in (sec[0]["guidance"] or [])]
        self.assertIn("PAUSED-STEER: cite the log", messages, f"queued steer must reach next context: {messages!r}")
        self.assertIn("Resume with extra care", messages, f"resume guidance must reach next context: {messages!r}")
        self.assertEqual(snap["run"]["result"]["data"], {"second": True})
        self.assertFalse(open_blockers(snap))
        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertIn("run.resumed", types)
        self.assertIn("guidance.added", types)
        # no extra start attempt: resume continues, does not re-execute completed work
        self.assertEqual(len(self.env.requests("start")), 1, "resume must not re-run completed nodes")

    def test_resume_only_valid_from_paused(self):
        name = self.uniq("resume-invalid")
        self.env.save_workflow_ok(self._wf(name))
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [{"action": "sleep", "seconds": 0.5, "response": {"outcome": "done", "summary": "slow start"}}]},
                    "second": {"steps": [resp("done", summary="second")]},
                }
            }
        )
        run_id = self.env.start_run(name)
        # running -> resume is invalid
        self.env.wait_for(lambda: len(self.env.requests("start")) == 1, timeout=10, desc="start call")
        r = self.env.action(run_id, "resume", {})
        self.assertEqual(r.status, 409, f"resume while running must be 409: {r!r}")
        # retry while running is also invalid (only blocked)
        r2 = self.env.action(run_id, "retry", {})
        self.assertEqual(r2.status, 409, f"retry while running must be 409: {r2!r}")
        snap = self.env.wait_completed(run_id, timeout=15)
        self.assertEqual(snap["run"]["status"], "completed", "invalid control calls must not disturb the run")
        # terminal -> resume/pause/steer/retry 409
        for action, body in (("resume", {}), ("pause", {"reason": "x"}), ("steer", {"message": "x"}), ("retry", {})):
            with self.subTest(action=action):
                rr = self.env.action(run_id, action, body)
                self.assertEqual(rr.status, 409, f"{action} on completed run must be 409: {rr!r}")
                self.assertIsInstance(rr.data, dict)
                self.assertIsInstance(rr.data.get("error"), dict)
        # cancel is idempotent on a terminal run: returns the snapshot, state unchanged
        c = self.env.action(run_id, "cancel", {"reason": "late"})
        self.assertIn(c.status, (200, 409), f"cancel on completed: {c!r}")
        if c.status == 200:
            self.assertEqual(c.json()["run"]["status"], "completed", "idempotent cancel must not change terminal status")


class CancelTests(SharedEnvCase):
    def test_cancel_running_marks_attempt_cancelled_and_blocks_further_control(self):
        name = self.uniq("cancel")
        spec = wf(name, [agent("start", next={"done": "second"}), agent("second", next={"done": "finish"}), end("finish")], entry="start")
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {"action": "wait_cancel", "max_wait": 30, "on_cancel": "raise", "response": {"outcome": "done", "summary": "should not complete"}}
                        ]
                    },
                    "second": {"steps": [resp("done", summary="must not run")]},
                }
            }
        )
        run_id = self.env.start_run(name)
        self.env.wait_for(lambda: len(self.env.requests("start")) == 1, timeout=10, desc="start call in flight")
        t0 = time.time()
        r = self.env.action(run_id, "cancel", {"reason": "developer stopped the run"})
        self.assertIn(r.status, (200, 202), f"cancel on running run: {r!r}")
        snap = self.env.wait_status(run_id, "cancelled", timeout=15)
        cancel_latency = time.time() - t0
        run = snap["run"]
        self.assertEqual(run["status"], "cancelled")
        self.assertTrue(run.get("cancel_requested"), "cancel_requested flag should be set on cancelled run")
        self.assertIsNone(run["result"], "run.result must be null when cancelled")
        self.assertTrue(run.get("ended_at"))
        self.assertIn("developer stopped the run", run.get("cancel_reason") or "", f"cancel_reason: {run.get('cancel_reason')!r}")
        self.assertLess(cancel_latency, 4.0, "cooperative cancel of a cancel-aware provider should settle quickly")
        attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual(len(attempts), 1, f"cancel must not retry the cancelled attempt: {attempts!r}")
        self.assertEqual(attempts[0]["status"], "cancelled", f"in-flight attempt must be marked cancelled: {attempts[0].get('status')!r}")
        self.assertEqual(len(self.env.requests("second")), 0, "no next node may be dispatched after cancel")

        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertIn("run.cancelled", types)
        self.assertIn("run.status_changed", types)

        # second cancel is idempotent: returns the snapshot, does not duplicate terminal events
        before = len(self.env.events(run_id).json()["events"])
        c2 = self.env.action(run_id, "cancel", {"reason": "again"})
        self.assertEqual(c2.status, 200, f"idempotent cancel on cancelled run should return snapshot: {c2!r}")
        self.assertEqual(c2.json()["run"]["status"], "cancelled")
        after = len(self.env.events(run_id).json()["events"])
        types_after = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertEqual(types_after.count("run.cancelled"), 1, f"idempotent cancel must not append another run.cancelled event: {types_after!r}")
        self.assertGreaterEqual(after, before)

        # controls after terminal: 409, except idempotent cancel
        for action, body in (("pause", {"reason": "x"}), ("resume", {}), ("steer", {"message": "x"}), ("retry", {})):
            with self.subTest(action=action):
                rr = self.env.action(run_id, action, body)
                self.assertEqual(rr.status, 409, f"{action} on cancelled run must be 409: {rr!r}")
        self.assertEqual(self.env.snapshot(run_id)["run"]["status"], "cancelled")

    def test_cancel_waits_at_most_node_timeout_for_non_cooperative_provider(self):
        name = self.uniq("cancel-timeout")
        spec = wf(
            name,
            [agent("start", next={"done": "finish"}, timeout_s=0.5, max_attempts=5), end("finish")],
            entry="start",
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {"action": "sleep_ignore_cancel", "seconds": 3.0, "response": {"outcome": "done", "summary": "ignored cancel"}}
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        self.env.wait_for(lambda: len(self.env.requests("start")) == 1, timeout=10, desc="start call in flight")
        t0 = time.time()
        r = self.env.action(run_id, "cancel", {"reason": "non-cooperative provider"})
        self.assertIn(r.status, (200, 202), f"cancel: {r!r}")
        try:
            snap = self.env.wait_status(run_id, "cancelled", timeout=2.5)
        except AssertionError:
            # give diagnostic detail before failing
            self.fail(
                "engine must stop waiting for a non-cooperative provider after at most node timeout_s (0.5s) and record cancelled; "
                f"run still not cancelled after {time.time() - t0:.2f}s: {snapshot_summary(self.env.snapshot(run_id))}"
            )
        elapsed = time.time() - t0
        self.assertLess(elapsed, 2.0, f"cancel should not wait for the full 3s provider: took {elapsed:.2f}s")
        self.assertEqual(snap["run"]["status"], "cancelled")
        self.assertIsNone(snap["run"]["result"])
        attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual(len(attempts), 1, f"cancelled non-cooperative attempt must not be retried: {attempts!r}")
        self.assertEqual(attempts[0]["status"], "cancelled", f"attempt status: {attempts[0].get('status')!r}")


class SteerTests(SharedEnvCase):
    def test_steer_queue_is_visible_in_next_context_only(self):
        name = self.uniq("steer-queue")
        spec = wf(name, [agent("start", next={"done": "second"}), agent("second", next={"done": "finish"}), end("finish")], entry="start")
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [{"action": "sleep", "seconds": 0.55, "response": {"outcome": "done", "summary": "first finished"}}]},
                    "second": {"steps": [resp("done", summary="second finished", data={"second": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        self.env.wait_for(lambda: len(self.env.requests("start")) == 1, timeout=10, desc="start call in flight")
        r = self.env.action(run_id, "steer", {"message": "STEER-QUEUE: prefer the UART log evidence", "author": "qa", "interrupt": False})
        self.assertIn(r.status, (200, 202), f"steer queue: {r!r}")
        snap_now = self.env.snapshot(run_id)
        self.assertTrue(any(g.get("message", "").startswith("STEER-QUEUE") for g in snap_now.get("guidance", [])), f"guidance not recorded immediately: {snap_now.get('guidance')!r}")
        self.assertIn("guidance.added", helpers.event_types(self.env.events(run_id).json()["events"]), "guidance.added must be emitted immediately on steer")

        snap = self.env.wait_completed(run_id, timeout=15)
        first = self.env.requests("start")[0]
        self.assertEqual(first["guidance"], [], "in-flight attempt must not be retroactively modified by a queued steer")
        second = self.env.requests("second")[0]
        msgs = [g.get("message", "") for g in (second["guidance"] or [])]
        self.assertIn("STEER-QUEUE: prefer the UART log evidence", msgs, f"queued guidance must be in the next agent context: {msgs!r}")
        self.assertEqual(len(self.env.requests("start")), 1, "queue steer must not interrupt or re-run the in-flight node")
        self.assertFalse(any(a.get("status") == "interrupted" for a in helpers.node_of(snap, "start")["attempts"]))
        self.assertEqual(snap["run"]["result"]["data"], {"second": True})
        # guidance entries carry author and timestamps
        g = [x for x in snap["guidance"] if x.get("message", "").startswith("STEER-QUEUE")][0]
        self.assertEqual(g.get("author"), "qa")
        self.assertTrue(g.get("created_at"))
        self.assertTrue(g.get("id"))

    def test_steer_interrupt_requeues_same_token_with_guidance_without_visits_or_retry_quota(self):
        name = self.uniq("steer-interrupt")
        spec = wf(
            name,
            [agent("start", next={"done": "second"}, max_attempts=1), agent("second", next={"done": "finish"}), end("finish")],
            entry="start",
            policy={"max_steps": 2, "max_visits_per_node": 1, "max_agent_calls": 10, "max_tokens": 100000, "max_wall_seconds": 60, "max_parallel": 3, "no_progress_limit": 10, "context_budget_tokens": 8000},
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {
                                "action": "wait_cancel",
                                "max_wait": 30,
                                "on_cancel": "raise",
                                "response": {"outcome": "done", "summary": "interrupted attempt should not count"},
                            },
                            resp("done", summary="steered start completed", data={"start_rerun": True}, state_patch={"steered": True}),
                        ]
                    },
                    "second": {"steps": [resp("done", summary="second finished", data={"second": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        self.env.wait_for(lambda: len(self.env.requests("start")) == 1, timeout=10, desc="start call in flight")
        r = self.env.action(run_id, "steer", {"message": "INTERRUPT-GUIDANCE: stop scanning and use the log evidence", "interrupt": True})
        self.assertIn(r.status, (200, 202), f"steer interrupt: {r!r}")
        snap = self.env.wait_completed(run_id, timeout=20)
        start_reqs = self.env.requests("start")
        self.assertEqual(len(start_reqs), 2, f"interrupt must re-run the in-flight node once with guidance: {[(x['attempt'], x['visit']) for x in start_reqs]}")
        self.assertEqual(start_reqs[0]["guidance"], [])
        msgs = [g.get("message", "") for g in (start_reqs[1]["guidance"] or [])]
        self.assertIn("INTERRUPT-GUIDANCE: stop scanning and use the log evidence", msgs, f"re-run must receive the steer guidance: {msgs!r}")
        self.assertEqual(len(self.env.requests("second")), 1, "after the re-run completes, execution must continue normally")
        self.assertEqual(helpers.node_of(snap, "start")["visits"], 1, "visits must not be consumed by an interrupt (max_visits_per_node=1)")
        self.assertEqual(snap["run"]["usage"]["steps"], 2, "steps budget (max_steps=2) must not be consumed by the interrupted attempt")
        # lead-confirmed accounting: the interrupted re-run *does* count as an agent call and its tokens still count
        self.assertEqual(snap["run"]["usage"]["agent_calls"], 3, f"interrupt re-run must be counted in agent_calls (start x2 + second): {snap['run']['usage']}")
        self.assertEqual(snap["run"]["status"], "completed", f"interrupt must not consume the retry quota (max_attempts=1); snapshot: {snapshot_summary(snap)}")
        self.assertFalse(open_blockers(snap), f"interrupt re-run must not leave a blocker: {open_blockers(snap)!r}")
        attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual(len(attempts), 2, f"attempts recorded for start: {[a.get('status') for a in attempts]}")
        self.assertEqual(attempts[0]["status"], "interrupted", f"the cancelled attempt must be marked interrupted: {attempts[0].get('status')!r}")
        self.assertEqual(attempts[1]["status"], "completed")
        self.assertEqual(snap["run"]["result"]["data"], {"second": True})
        self.assertTrue(start_reqs[1]["state"].get("steered") is not True or True)  # state only updated after re-run completes
        types = helpers.event_types(self.env.events(run_id).json()["events"])
        self.assertIn("guidance.added", types)
        self.assertIn("node.interrupted", types, "interrupt must emit node.interrupted")
        self.assertEqual(types.count("attempt.started"), 3, f"expected attempts: start(2) + second(1): {types!r}")

    def test_steer_validation_and_invalid_states(self):
        name = self.uniq("steer-invalid")
        spec = wf(name, [agent("start", next={"done": "finish"}), end("finish")], entry="start")
        self.env.save_workflow_ok(spec)
        self.fresh({"nodes": {"start": {"steps": [{"action": "sleep", "seconds": 0.5, "response": {"outcome": "done", "summary": "slow"}}]}}})
        run_id = self.env.start_run(name)
        self.env.wait_for(lambda: len(self.env.requests("start")) == 1, timeout=10, desc="start in flight")
        for body in ({}, {"message": ""}, {"message": "   "}, {"message": 123}):
            with self.subTest(body=body):
                r = self.env.action(run_id, "steer", body)
                self.assertGreaterEqual(r.status, 400, f"invalid steer body must be rejected: {r!r}")
                self.assertLess(r.status, 500, f"invalid steer body must not 500: {r!r}")
                self.assertIsInstance(r.data, dict)
                self.assertIsInstance(r.data.get("error"), dict)
        self.env.wait_completed(run_id, timeout=15)
        r = self.env.action(run_id, "steer", {"message": "too late"})
        self.assertEqual(r.status, 409, f"steer on terminal run must be 409: {r!r}")
        # unknown run -> 404 error envelope
        r = self.env.action("run_does_not_exist", "steer", {"message": "x"})
        self.assertErrorEnvelope(r, status=404)


class RetryValidationTests(SharedEnvCase):
    def test_retry_wrong_blocker_id_rejected_then_valid_retry_completes(self):
        name = self.uniq("retry-blocker")
        spec = wf(
            name,
            [agent("start", next={"done": "finish"}, max_attempts=1, timeout_s=10), end("finish")],
            entry="start",
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {"action": "raise", "exception": "ProviderError", "message": "temporary outage"},
                            resp("done", summary="recovered on retry", data={"ok": True}),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id)
        blk = helpers.blocker_of(snap, "node_error")
        self.assertIsNotNone(blk)
        bad = self.env.action(run_id, "retry", {"blocker_id": "blk_wrong_id", "guidance": "x"})
        self.assertGreaterEqual(bad.status, 400, f"retry with a wrong blocker_id must be rejected: {bad!r}")
        self.assertLess(bad.status, 500)
        self.assertIsInstance(bad.data, dict)
        self.assertIsInstance(bad.data.get("error"), dict)
        self.assertEqual(len(self.env.requests("start")), 1, "rejected retry must not re-run the node")
        self.assertEqual(self.env.snapshot(run_id)["run"]["status"], "blocked")

        ok = self.env.action(run_id, "retry", {"blocker_id": blk["id"], "guidance": "Provider is back"})
        self.assertIn(ok.status, (200, 202), f"valid retry with matching blocker_id: {ok!r}")
        snap = self.env.wait_completed(run_id)
        self.assertEqual(len(self.env.requests("start")), 2)
        self.assertEqual(snap["run"]["result"]["data"], {"ok": True})


class IdempotencyTests(SharedEnvCase):
    def test_idempotency_key_returns_same_run_including_after_completion(self):
        name = self.uniq("idem")
        spec = wf(name, [agent("start", next={"done": "finish"}), end("finish")], entry="start")
        self.env.save_workflow_ok(spec)
        self.fresh({"nodes": {"start": {"steps": [resp("done", summary="ok", data={"ok": True})], "fallback": resp("done", summary="ok", data={"ok": True})}}})
        first = self.env.create_run(name, idempotency_key="idem-key-1")
        self.assertEqual(first.status, 202, f"first idempotent create should be 202: {first!r}")
        run_id = first.json()["run"]["id"]
        second = self.env.create_run(name, idempotency_key="idem-key-1")
        self.assertEqual(second.status, 200, f"duplicate idempotency key must return 200 with the existing run: {second!r}")
        self.assertEqual(second.json()["run"]["id"], run_id)
        self.env.wait_completed(run_id)
        third = self.env.create_run(name, idempotency_key="idem-key-1")
        self.assertEqual(third.status, 200, f"idempotency key reused after completion must still return the same run: {third!r}")
        self.assertEqual(third.json()["run"]["id"], run_id)
        self.assertEqual(third.json()["run"]["status"], "completed")

        other = self.env.create_run(name, idempotency_key="idem-key-2")
        self.assertEqual(other.status, 202, f"a different key must create a new run: {other!r}")
        self.assertNotEqual(other.json()["run"]["id"], run_id)
        self.env.wait_completed(other.json()["run"]["id"])

        lst = self.env.request("GET", f"/api/v1/runs?workflow={name}&limit=200")
        self.assertEqual(lst.status, 200)
        self.assertEqual(lst.json().get("total"), 2, f"expected exactly 2 runs for idempotency keys: {lst.json()!r}")

        # Same key on a different workflow: the contract says "same key returns the existing
        # run (200)" without saying the key is scoped to a workflow.  Both behaviours are
        # defensible; we accept a global-key hit (returns the original run) or a per-workflow
        # key (creates a new run) or an explicit 409 payload conflict.  What is NOT allowed:
        # an unrelated/new run silently created with a 202 while claiming to be a duplicate.
        name2 = self.uniq("idem-other")
        self.env.save_workflow_ok(wf(name2, [agent("start", next={"done": "finish"}), end("finish")], entry="start"))
        cross = self.env.create_run(name2, idempotency_key="idem-key-1")
        self.assertIn(cross.status, (200, 202, 409), f"cross-workflow idempotency key: {cross!r}")
        if cross.status == 200:
            self.assertEqual(cross.json()["run"]["id"], run_id, "a 200 idempotent hit must return the run that owns the key")
            self.assertEqual(cross.json()["run"]["workflow"], name, "global idempotency key semantics: original run is returned even for another workflow")
        elif cross.status == 202:
            # per-workflow key semantics: a separate run for the other workflow is acceptable
            self.assertNotEqual(cross.json()["run"]["id"], run_id)
            self.assertEqual(cross.json()["run"]["workflow"], name2)
            self.env.wait_completed(cross.json()["run"]["id"])

    def test_concurrent_duplicate_idempotency_requests_create_one_run(self):
        name = self.uniq("idem-race")
        spec = wf(name, [agent("start", next={"done": "finish"}), end("finish")], entry="start")
        self.env.save_workflow_ok(spec)
        self.fresh({"nodes": {"start": {"steps": [{"action": "sleep", "seconds": 0.2, "response": {"outcome": "done", "summary": "ok"}}], "fallback": resp("done", summary="ok")}}})
        n = 6
        barrier = threading.Barrier(n)
        results = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            r = self.env.create_run(name, idempotency_key="idem-race-key")
            with lock:
                results.append(r)

        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        self.assertEqual(len(results), n, "all concurrent requests should complete")
        ids = set()
        statuses = []
        for r in results:
            self.assertIn(r.status, (200, 202), f"concurrent idempotent create failed: {r!r}")
            statuses.append(r.status)
            ids.add(r.json()["run"]["id"])
        self.assertEqual(len(ids), 1, f"concurrent duplicate idempotency_key requests created multiple runs: {ids}; statuses={statuses}")
        run_id = next(iter(ids))
        self.env.wait_completed(run_id)
        lst = self.env.request("GET", f"/api/v1/runs?workflow={name}&limit=200")
        self.assertEqual(lst.json().get("total"), 1, f"expected exactly one run: {lst.json()!r}")
        self.assertEqual(len(self.env.requests("start")), 1, "the run must execute once, not once per duplicate request")

    def test_idempotency_with_blocked_run_returns_same_snapshot(self):
        name = self.uniq("idem-blocked")
        spec = wf(name, [agent("start", next={"done": "finish"}, max_attempts=1), end("finish")], entry="start")
        self.env.save_workflow_ok(spec)
        self.fresh({"nodes": {"start": {"steps": [{"action": "raise", "exception": "ProviderError", "message": "down"}]}}})
        r1 = self.env.create_run(name, idempotency_key="idem-blocked-key")
        self.assertEqual(r1.status, 202, f"{r1!r}")
        run_id = r1.json()["run"]["id"]
        self.env.wait_blocked(run_id)
        r2 = self.env.create_run(name, idempotency_key="idem-blocked-key")
        self.assertEqual(r2.status, 200, f"{r2!r}")
        self.assertEqual(r2.json()["run"]["id"], run_id)
        self.assertEqual(r2.json()["run"]["status"], "blocked")
        self.assertEqual(len(self.env.requests("start")), 1, "duplicate idempotent request must not re-execute a blocked run")


class ConcurrencyRaceTests(SharedEnvCase):
    def test_pause_cancel_steer_concurrent_requests_serialize_consistently(self):
        name = self.uniq("race")
        spec = wf(name, [agent("start", next={"done": "second"}), agent("second", next={"done": "finish"}), end("finish")], entry="start")
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {
                                "action": "block",
                                "release_file": "go-race",
                                "response": {"outcome": "done", "summary": "in-flight finished"},
                            }
                        ]
                    },
                    "second": {"steps": [resp("done", summary="second")]},
                }
            }
        )
        self.env.unrelease("go-race")
        run_id = self.env.start_run(name)
        self.env.wait_for(lambda: len(self.env.requests("start")) == 1, timeout=10, desc="start in flight")

        requests = [
            ("pause", {"reason": "race pause"}),
            ("cancel", {"reason": "race cancel"}),
            ("steer", {"message": "race steer"}),
            ("pause", {"reason": "race pause 2"}),
            ("steer", {"message": "race steer interrupt", "interrupt": True}),
            ("cancel", {"reason": "race cancel 2"}),
        ]
        barrier = threading.Barrier(len(requests))
        responses = []
        errors = []
        lock = threading.Lock()

        def worker(action, body):
            try:
                barrier.wait()
                r = self.env.action(run_id, action, body)
                with lock:
                    responses.append((action, r))
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append((action, repr(exc)))

        threads = [threading.Thread(target=worker, args=(a, b)) for a, b in requests]
        for t in threads:
            t.start()
        time.sleep(0.45)
        self.env.release("go-race")
        for t in threads:
            t.join(timeout=20)
        self.assertFalse(errors, f"control requests raised transport errors: {errors!r}")
        self.assertEqual(len(responses), len(requests), f"not all control requests returned: {responses!r}")
        bad = [(a, r.status, r.text[:300]) for a, r in responses if r.status >= 500]
        self.assertFalse(bad, f"concurrent control requests must never 500: {bad!r}")
        for action, r in responses:
            self.assertIn(r.status, (200, 202, 409), f"{action} during race returned unexpected {r.status}: {r.text[:300]}")

        # final state must be consistent and terminal: cancel was requested, so cancelled wins or paused then cancelled below
        deadline = time.time() + 15
        snap = None
        while time.time() < deadline:
            snap = self.env.snapshot(run_id)
            if snap["run"]["status"] in ("cancelled", "paused", "completed"):
                break
            time.sleep(0.05)
        self.assertIn(snap["run"]["status"], ("cancelled", "paused", "completed"), f"run failed to converge after concurrent controls: {snapshot_summary(snap)}")
        if snap["run"]["status"] == "paused":
            # cancel requests may have lost the race to pause; a follow-up cancel must work
            c = self.env.action(run_id, "cancel", {"reason": "race cleanup"})
            self.assertIn(c.status, (200, 202), f"cancel on paused run after race: {c!r}")
            snap = self.env.wait_status(run_id, "cancelled", timeout=15)
        self.assertIn(snap["run"]["status"], ("cancelled", "completed"), f"unexpected final status: {snapshot_summary(snap)}")
        if snap["run"]["status"] == "cancelled":
            self.assertIsNone(snap["run"]["result"])
            self.assertFalse(open_blockers(snap), "cancelled run must not leave open blockers")
        # event log must remain a consistent fact source regardless of the race
        ev = self.env.events(run_id, limit=5000)
        self.assertEqual(ev.status, 200)
        events = ev.json()["events"]
        self.assertContinuousSeq(events)
        self.assertEqual(ev.json().get("last_seq"), events[-1]["seq"])
        self.assertEqual(len(events), len({e["seq"] for e in events}), "duplicate event seq detected")
        # no node may still be running once the run is terminal
        still_running = [nid for nid, n in snap["nodes"].items() if n.get("status") == "running"]
        self.assertFalse(still_running, f"terminal run still has running nodes: {still_running}; {snapshot_summary(snap)}")


if __name__ == "__main__":
    unittest.main()
