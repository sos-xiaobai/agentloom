"""Acceptance: event log integrity, SSE snapshot/update + after_seq/Last-Event-ID
reconnect, run listing, persistence across restart, interrupted-run recovery,
paused/blocked preservation, and optional bearer-token auth.

Covers docs/contracts.md §5 (events/stream/runs/auth), §6 (recovery, RunSummary),
§7 persistence/restart, §10 persistence & recovery bullets.
"""
from __future__ import annotations

import json
import time
import unittest

import helpers
from helpers import AcceptanceCase, SharedEnvCase, agent, end, gate, join, open_blockers, snapshot_summary, tool_node, wf


def resp(outcome="done", **extra):
    body = {"outcome": outcome}
    body.update(extra)
    return {"action": "respond", "response": body}


def read_pre(bind="src"):
    return {"capability": "mcp:test/read", "arguments": {"path": "src/uart.c"}, "bind": bind}


def art(bind="src", index=0):
    return {"__call_artifact__": bind, "index": index}


def cid(key=None):
    return {"__claim_id__": {"key": key}}


class EventLogTests(SharedEnvCase):
    env_kwargs = {"mcp_servers": True}

    def test_event_seq_shape_pagination_and_required_types(self):
        name = self.uniq("events")
        spec = wf(name, [agent("start", next={"done": "second"}), agent("second", next={"done": "finish"}), end("finish")], entry="start")
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [{"action": "sleep", "seconds": 0.35, "response": {"outcome": "done", "summary": "first"}}]},
                    "second": {"steps": [resp("done", summary="second")]},
                }
            }
        )
        run_id = self.env.start_run(name)
        self.env.wait_for(lambda: len(self.env.requests("start")) == 1, timeout=10, desc="start in flight")
        self.env.action(run_id, "steer", {"message": "events-steer-marker"})
        self.env.wait_completed(run_id, timeout=20)

        full_resp = self.env.events(run_id, after_seq=0, limit=5000)
        self.assertEqual(full_resp.status, 200)
        data = full_resp.json()
        events = data["events"]
        self.assertTrue(events, "event log must not be empty")
        self.assertContinuousSeq(events, start=1)
        self.assertEqual(data.get("last_seq"), events[-1]["seq"])
        self.assertEqual(events[0]["type"], "run.created")
        self.assertEqual(events[-1]["type"], "run.completed", f"last event should be run.completed: {events[-1]['type']}")
        for ev in events:
            self.assertIsInstance(ev.get("seq"), int)
            self.assertIsInstance(ev.get("type"), str)
            self.assertTrue(ev.get("type"))
            self.assertTrue(str(ev.get("ts", "")).endswith("Z"), f"event ts must be ISO UTC: {ev.get('ts')!r}")
            self.assertIsInstance(ev.get("message"), str)
            self.assertTrue(ev.get("message", "").strip(), f"event message must be a human-readable string: {ev!r}")
            self.assertIn("payload", ev)
            self.assertIsInstance(ev.get("payload"), dict, f"event payload should be an object: {ev!r}")
        types = [e["type"] for e in events]
        required = [
            "run.created", "run.started", "run.status_changed", "run.completed",
            "node.started", "node.completed", "attempt.started", "attempt.completed",
            "guidance.added", "blocker.opened", "blocker.resolved",
            "node.retried", "run.retry_requested", "run.paused", "run.resumed",
            "decision.recorded", "claim.proposed", "claim.verified", "claim.rejected",
            "claim.conflict", "artifact.created", "capability.called", "node.waiting_human",
        ]
        # Only the types exercised by this run are required to appear here; the rest of the
        # catalogue is exercised across the other acceptance modules.  Check this run's set:
        for t in ("run.created", "run.started", "run.status_changed", "run.completed", "node.started", "node.completed", "attempt.started", "attempt.completed", "guidance.added"):
            self.assertIn(t, types, f"missing event type {t}: {types}")

        # pagination: after_seq + limit -> no gaps, no duplicates, contiguous
        collected = []
        cursor = 0
        pages = 0
        while True:
            pages += 1
            self.assertLess(pages, 50, "pagination did not terminate")
            page = self.env.events(run_id, after_seq=cursor, limit=3)
            self.assertEqual(page.status, 200)
            pdata = page.json()
            pev = pdata["events"]
            self.assertLessEqual(len(pev), 3, "limit must be respected")
            if not pev:
                self.assertEqual(pdata.get("last_seq"), cursor, "empty page should report the cursor as last_seq")
                break
            self.assertEqual(pdata.get("last_seq"), pev[-1]["seq"])
            self.assertEqual(pev[0]["seq"], cursor + 1, "after_seq pagination must continue at cursor+1 without gaps")
            collected.extend(pev)
            cursor = pev[-1]["seq"]
        self.assertEqual(collected, events, "paginated events must equal the full event log")
        self.assertGreater(pages, 2, "test should actually exercise multiple pages")
        beyond = self.env.events(run_id, after_seq=events[-1]["seq"] + 100)
        self.assertEqual(beyond.status, 200)
        self.assertEqual(beyond.json()["events"], [])
        # snapshot.events is the last <=100 events
        snap = self.env.snapshot(run_id)
        self.assertLessEqual(len(snap["events"]), 100)
        self.assertEqual([e["seq"] for e in snap["events"]], [e["seq"] for e in events[-len(snap["events"]):]])

    def test_sse_snapshot_updates_after_seq_reconnect_and_last_event_id(self):
        name = self.uniq("sse")
        spec = wf(name, [agent("start", next={"done": "second"}), agent("second", next={"done": "finish"}), end("finish")], entry="start")
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {"steps": [{"action": "sleep", "seconds": 0.5, "response": {"outcome": "done", "summary": "first"}}]},
                    "second": {"steps": [{"action": "sleep", "seconds": 0.5, "response": {"outcome": "done", "summary": "second"}}]},
                }
            }
        )
        run_id = self.env.start_run(name)
        s1 = self.env.sse(run_id, after_seq=0, timeout=10)
        try:
            self.assertEqual(s1.status, 200, f"SSE connect: {s1.error}")
            self.assertIn("text/event-stream", s1.headers.get("content-type", ""), f"content-type: {s1.headers}")
            snap_ev = s1.wait_for(lambda e: e["event"] == "snapshot", timeout=8)
            self.assertIsInstance(snap_ev["data"], dict)
            self.assertEqual(snap_ev["data"].get("run", {}).get("id"), run_id, "snapshot event must carry the RunSnapshot")
            for key in ("run", "workflow", "edges", "nodes", "blockers", "claims", "artifacts", "guidance", "decisions", "events"):
                self.assertIn(key, snap_ev["data"], f"SSE snapshot missing {key}")
            ev = s1.wait_for(lambda e: e["event"] == "update" and isinstance(e["data"], dict) and e["data"].get("seq", 0) >= 1, timeout=10)
            self.assertEqual(ev["data"].get("type"), "run.created")
            self.assertEqual(str(ev["id"]), str(ev["data"]["seq"]), "SSE update id should equal the event seq for Last-Event-ID")
            # wait for a second update (e.g. node.started) and then drop the connection mid-run
            s1.wait_for(lambda e: e["event"] == "update" and isinstance(e["data"], dict) and e["data"].get("seq", 0) >= 2, timeout=10)
            seen = [e["data"]["seq"] for e in s1.all_events() if e["event"] == "update"]
            self.assertEqual(seen, list(range(1, len(seen) + 1)), f"updates on first connection must be contiguous: {seen}")
            seen_max = max(seen)
        finally:
            s1.close()
        # reconnect from the last seq we saw; the server must replay everything after it (no loss, no dup)
        s2 = self.env.sse(run_id, after_seq=seen_max, timeout=15)
        try:
            self.assertEqual(s2.status, 200, f"SSE reconnect: {s2.error}")
            s2.wait_for(lambda e: e["event"] == "snapshot", timeout=8)
            s2.wait_for(lambda e: e["event"] == "update" and isinstance(e["data"], dict) and e["data"].get("type") == "run.completed", timeout=20)
            self.assertTrue(s2.wait_eof(timeout=4.0), f"SSE stream must close after the run reaches a terminal state (eof={s2.eof}, timeout={s2.timed_out}, err={s2.error})")
            s2_updates = [e["data"] for e in s2.all_events() if e["event"] == "update"]
        finally:
            s2.close()
        full = self.env.events(run_id, limit=5000).json()["events"]
        self.assertContinuousSeq(full)
        max_seq = full[-1]["seq"]
        self.assertEqual([e["seq"] for e in s2_updates], list(range(seen_max + 1, max_seq + 1)), "after_seq reconnect must deliver exactly the missing events, without gaps or duplicates")
        self.assertGreater(seen_max, 0)
        self.assertLess(seen_max, max_seq, "test should reconnect before the run completed")

        # Last-Event-ID header on a completed run replays only newer events, then closes
        s3 = self.env.sse(run_id, last_event_id=seen_max, timeout=10)
        try:
            self.assertEqual(s3.status, 200, f"SSE Last-Event-ID connect: {s3.error}")
            s3.wait_for(lambda e: e["event"] == "snapshot", timeout=8)
            s3.wait_eof(timeout=8.0)
            s3_updates = [e["data"] for e in s3.all_events() if e["event"] == "update"]
            self.assertEqual([e["seq"] for e in s3_updates], list(range(seen_max + 1, max_seq + 1)), "Last-Event-ID must replay events after the given id")
        finally:
            s3.close()

        # after_seq == max_seq on a finished run: snapshot only, no updates, closes
        s4 = self.env.sse(run_id, after_seq=max_seq, timeout=10)
        try:
            self.assertEqual(s4.status, 200, f"SSE after_seq=last: {s4.error}")
            s4.wait_for(lambda e: e["event"] == "snapshot", timeout=8)
            self.assertTrue(s4.wait_eof(timeout=5.0), "SSE should close immediately when the run is terminal and no newer events exist")
            self.assertEqual([e for e in s4.all_events() if e["event"] == "update"], [])
        finally:
            s4.close()

        # unknown run -> HTTP error, not an SSE stream that hangs
        bad = self.env.sse("run_does_not_exist", timeout=5)
        try:
            self.assertEqual(bad.status, 404, f"SSE for unknown run: status={bad.status}, err={bad.error}")
            self.assertEqual(bad.all_events(), [])
        finally:
            bad.close()


class RunListingTests(SharedEnvCase):
    def test_run_list_filters_ordering_and_summary_fields(self):
        wf_a = self.uniq("list-a")
        wf_b = self.uniq("list-b")
        spec_a = wf(wf_a, [agent("a_start", next={"done": "a_finish"}), end("a_finish")], entry="a_start")
        spec_b = wf(
            wf_b,
            [
                agent("b_start", next={"done": "b_review"}),
                gate("b_review", [{"id": "approve", "label": "批准"}, {"id": "reject", "label": "退回"}], next={"approve": "b_report", "reject": "b_start"}),
                agent("b_report", next={"done": "b_finish"}),
                end("b_finish"),
            ],
            entry="b_start",
        )
        self.env.save_workflow_ok(spec_a)
        self.env.save_workflow_ok(spec_b)
        self.fresh(
            {
                "nodes": {
                    "a_start": {"default": {"action": "sleep", "seconds": 0.12, "response": {"outcome": "done", "summary": "a done", "data": {"a": True}}}},
                    "b_start": {"default": resp("done", summary="b draft")},
                    "b_report": {"default": resp("done", summary="b report", data={"report": True})},
                }
            }
        )
        a1 = self.env.start_run(wf_a)
        self.env.wait_completed(a1, timeout=15)
        a2 = self.env.start_run(wf_a)
        self.env.wait_completed(a2, timeout=15)
        b1 = self.env.start_run(wf_b)
        blocked = self.env.wait_blocked(b1, timeout=15)
        gate_blk = helpers.blocker_of(blocked, "human_gate")
        self.assertIsNotNone(gate_blk)

        # workflow filter + ordering (updated_at desc)
        r = self.env.request("GET", f"/api/v1/runs?workflow={wf_a}&limit=200")
        self.assertEqual(r.status, 200, f"{r!r}")
        data = r.json()
        self.assertEqual(data.get("total"), 2, f"total must count all matching runs: {data!r}")
        ids = [x["id"] for x in data["runs"]]
        self.assertEqual(set(ids), {a1, a2})
        self.assertEqual(ids[0], a2, f"runs should be ordered by updated_at desc: {ids}")
        self.assertEqual(ids[1], a1)

        summary = data["runs"][0]
        for key in ("id", "workflow", "workflow_version", "title", "status", "created_at", "updated_at", "started_at", "ended_at", "usage", "open_blockers", "current_nodes"):
            self.assertIn(key, summary, f"RunSummary missing {key}: {summary!r}")
        self.assertEqual(summary["workflow"], wf_a)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["open_blockers"], [])
        self.assertEqual(summary["current_nodes"], [])
        self.assertIsInstance(summary["usage"], dict)
        for k in ("steps", "agent_calls", "tokens", "wall_ms"):
            self.assertIn(k, summary["usage"])

        # blocked filter + open_blockers/current_nodes
        rb = self.env.request("GET", f"/api/v1/runs?workflow={wf_b}&status=blocked")
        self.assertEqual(rb.status, 200)
        bdata = rb.json()
        self.assertEqual(bdata.get("total"), 1, f"status filter: {bdata!r}")
        bsum = bdata["runs"][0]
        self.assertEqual(bsum["id"], b1)
        self.assertEqual(bsum["status"], "blocked")
        self.assertTrue(bsum["open_blockers"], "RunSummary.open_blockers must list open blockers")
        ob = bsum["open_blockers"][0]
        for key in ("id", "kind", "title"):
            self.assertIn(key, ob, f"open_blockers entry missing {key}: {ob!r}")
        self.assertEqual(ob["kind"], "human_gate")
        self.assertEqual(ob["id"], gate_blk["id"])
        self.assertIn("b_review", bsum["current_nodes"], f"current_nodes should include the waiting gate node: {bsum['current_nodes']!r}")

        # status filter that matches nothing; unknown workflow; limit/offset
        empty = self.env.request("GET", f"/api/v1/runs?workflow={wf_a}&status=blocked")
        self.assertEqual(empty.status, 200)
        self.assertEqual(empty.json().get("total"), 0)
        self.assertEqual(empty.json().get("runs"), [])
        unknown = self.env.request("GET", "/api/v1/runs?workflow=no-such-workflow-zzz")
        self.assertEqual(unknown.status, 200)
        self.assertEqual(unknown.json().get("total"), 0)
        page = self.env.request("GET", f"/api/v1/runs?workflow={wf_a}&limit=1&offset=1")
        self.assertEqual(page.status, 200)
        pdata = page.json()
        self.assertEqual(pdata.get("total"), 2, "total must be the full filtered count, independent of limit/offset")
        self.assertEqual(len(pdata["runs"]), 1)
        self.assertEqual(pdata["runs"][0]["id"], a1)
        # all-runs listing includes the blocked run
        allr = self.env.request("GET", "/api/v1/runs?status=blocked&limit=200")
        self.assertEqual(allr.status, 200)
        self.assertIn(b1, [x["id"] for x in allr.json()["runs"]])


class PersistenceRestartTests(SharedEnvCase):
    def test_completed_run_survives_restart_identical_and_artifacts_persist(self):
        name = self.uniq("persist")
        ping = self.uniq("persist-ping")
        spec = wf(
            name,
            [
                agent("propose", next={"done": "verify"}, capabilities=["mcp:test/*"]),
                agent("verify", next={"done": "finish"}, verify_claims=True),
                end("finish"),
            ],
            entry="propose",
        )
        ping_spec = wf(ping, [agent("ping_start", next={"done": "ping_finish"}), end("ping_finish")], entry="ping_start")
        self.env.save_workflow_ok(spec)
        self.env.save_workflow_ok(ping_spec)
        self.fresh(
            {
                "nodes": {
                    "propose": {
                        "steps": [
                            dict(
                                resp(
                                    "done",
                                    summary="proposed",
                                    claims=[
                                        {"id": "g1", "key": "root_cause", "kind": "finding", "text": "PERSIST-CLAIM: RXNE interrupt left enabled during DMA", "evidence": [{"artifact_id": art(), "quote": "RXNE interrupt stays enabled while DMA owns the FIFO"}]},
                                        {"id": "h1", "key": "hyp", "kind": "hypothesis", "text": "PERSIST-HYPOTHESIS: maybe baud rate", "confidence": 0.3},
                                    ],
                                    artifacts=[{"kind": "note", "title": "summary-note.txt", "content": "PERSIST-NOTE-CONTENT", "media_type": "text/markdown"}],
                                    open_questions=["OQ-PERSIST: confirm with hardware"],
                                    state_patch={"phase": "verified"},
                                ),
                                pre_calls=[read_pre()],
                            )
                        ]
                    },
                    "verify": {"steps": [resp("done", summary="verified", claim_verdicts=[{"claim_id": cid("root_cause"), "verdict": "verified", "reason": "quote matches"}])]},
                    "ping_start": {"default": resp("done", summary="ping ok", data={"pong": True})},
                }
            }
        )
        run_id = self.env.start_run(name)
        before = self.env.wait_completed(run_id, timeout=25)
        events_before = self.env.events(run_id, limit=5000).json()
        art_ids = [a["id"] for a in before["artifacts"]]
        self.assertEqual(len(art_ids), 2, f"expected src artifact + note artifact: {before['artifacts']!r}")
        contents_before = {aid: self.env.artifact(aid).json()["content"] for aid in art_ids}
        specs_before = self.env.get_workflow(name).json()
        self.assertEqual(len(before["run"]["result"]["verified_claims"]), 1)
        self.assertIn("PERSIST-NOTE-CONTENT", contents_before.values())

        self.env.restart()
        self.env.wait_ready(timeout=20)

        after = self.env.snapshot(run_id)
        # identical snapshot (only server_time may change)
        b = {k: v for k, v in before.items() if k != "server_time"}
        a = {k: v for k, v in after.items() if k != "server_time"}
        if json.dumps(a, sort_keys=True, ensure_ascii=False) != json.dumps(b, sort_keys=True, ensure_ascii=False):
            diffs = [k for k in set(a) | set(b) if json.dumps(a.get(k), sort_keys=True, ensure_ascii=False) != json.dumps(b.get(k), sort_keys=True, ensure_ascii=False)]
            self.fail(f"snapshot changed across restart for keys {diffs}; run.usage before={before['run'].get('usage')} after={after['run'].get('usage')}")
        self.assertEqual(after["run"]["status"], "completed")
        self.assertEqual(len(after["run"]["result"]["verified_claims"]), 1)
        events_after = self.env.events(run_id, limit=5000).json()
        self.assertEqual(events_after, events_before, "event log must be identical across restart")
        for aid in art_ids:
            got = self.env.artifact(aid)
            self.assertEqual(got.status, 200, f"artifact {aid} lost after restart")
            self.assertEqual(got.json()["content"], contents_before[aid])
        self.assertEqual(self.env.get_workflow(name).json(), specs_before, "workflow + versions must persist")
        runs_a = self.env.request("GET", f"/api/v1/runs?workflow={name}").json()
        self.assertEqual(runs_a.get("total"), 1)
        self.assertEqual(runs_a["runs"][0]["id"], run_id)

        # a new run after restart gets its own event seq starting at 1
        ping_run = self.env.start_run(ping)
        ping_snap = self.env.wait_completed(ping_run, timeout=15)
        ping_events = self.env.events(ping_run, limit=5000).json()["events"]
        self.assertContinuousSeq(ping_events, start=1)
        self.assertEqual(ping_events[0]["type"], "run.created")
        self.assertEqual(ping_snap["run"]["result"]["data"], {"pong": True})

    def test_interrupted_run_recovers_as_engine_restart_blocked_then_retry_continues(self):
        name = self.uniq("interrupted")
        spec = wf(
            name,
            [
                tool_node("seed", "mcp:test/read", next={"done": "start"}),
                agent("start", next={"done": "second"}, timeout_s=30, max_attempts=1),
                agent("second", next={"done": "finish"}),
                end("finish"),
            ],
            entry="seed",
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "start": {
                        "steps": [
                            {"action": "block", "release_file": "never-released-after-crash", "max_wait": 30, "response": {"outcome": "done", "summary": "should not happen before crash", "state_patch": {"phase": "crashed"}}},
                            resp("done", summary="resumed after restart", state_patch={"phase": "restarted"}),
                        ]
                    },
                    "second": {"steps": [resp("done", summary="second ran after recovery", data={"recovered": True})]},
                }
            }
        )
        self.env.unrelease("never-released-after-crash")
        run_id = self.env.start_run(name)
        # wait until the seed artifact exists and the start attempt is genuinely in flight
        self.env.wait_snapshot(
            run_id,
            lambda s: len(s.get("artifacts", [])) >= 1
            and helpers.node_of(s, "start").get("status") == "running"
            and any(a.get("status") == "running" for a in helpers.node_of(s, "start").get("attempts", [])),
            timeout=20,
            desc="start attempt in flight after seed artifact",
        )
        pre_snap = self.env.snapshot(run_id)
        art_ids = [a["id"] for a in pre_snap["artifacts"]]
        self.assertEqual(len(art_ids), 1)
        pre_events = self.env.events(run_id, limit=5000).json()["events"]
        self.assertGreaterEqual(len(pre_events), 5)
        self.assertEqual(len(self.env.requests("start")), 1)

        # hard-kill the server (no graceful shutdown), then restart on the same data dir
        self.env.kill()
        self.env.restart()
        self.env.wait_ready(timeout=25)
        snap = self.env.wait_blocked(run_id, timeout=20)
        blk = helpers.blocker_of(snap)
        self.assertIsNotNone(blk, f"interrupted run must be blocked after restart: {snapshot_summary(snap)}")
        self.assertEqual(blk["kind"], "engine_restart", f"blocker kind for a crash-interrupted run: {blk!r}")
        self.assertEqual(snap["run"]["status"], "blocked")
        self.assertEqual((snap["run"].get("error") or {}).get("code"), "ENGINE_RESTART", f"run.error: {snap['run'].get('error')!r}")
        details = blk.get("details") or {}
        self.assertTrue(details.get("at_least_once"), f"engine_restart blocker should flag at-least-once semantics: {details!r}")
        self.assertTrue(details.get("requeued_tokens"), f"in-flight token should be requeued: {details!r}")
        self.assertTrue((snap["run"].get("error") or {}).get("message"), "engine_restart error should carry a human-readable message")
        start_attempts = helpers.node_of(snap, "start")["attempts"]
        self.assertEqual(start_attempts[0]["status"], "failed")
        self.assertEqual((start_attempts[0].get("error") or {}).get("code"), "ENGINE_RESTART", "in-flight attempt must be marked failed(ENGINE_RESTART)")
        self.assertEqual(helpers.node_of(snap, "seed").get("status"), "done")
        self.assertEqual([a["id"] for a in snap["artifacts"]], art_ids, "artifact metadata must survive the crash")
        got = self.env.artifact(art_ids[0])
        self.assertEqual(got.status, 200)
        self.assertIn("RXNE interrupt stays enabled", got.json()["content"])
        # no autonomous continuation: after a short wait, nothing new ran
        time.sleep(0.45)
        self.assertEqual(self.env.snapshot(run_id)["run"]["status"], "blocked")
        self.assertEqual(len(self.env.requests("start")), 1, "recovery must NOT auto re-run the in-flight node; it waits for /retry")
        # events continue from the previous seq without resetting; old prefix is unchanged
        ev_after = self.env.events(run_id, limit=5000).json()["events"]
        self.assertContinuousSeq(ev_after)
        self.assertEqual([e["seq"] for e in ev_after[: len(pre_events)]], [e["seq"] for e in pre_events], "existing events must be immutable across restart")
        types = [e["type"] for e in ev_after]
        self.assertIn("run.recovery_blocked", types)
        self.assertIn("blocker.opened", types)
        self.assertGreater(len(ev_after), len(pre_events), "recovery should append new events after the preserved sequence")

        # /retry continues from the preserved token and re-runs the interrupted node
        r = self.env.action(run_id, "retry", {"guidance": "Continue after restart; the artifact is still valid."})
        self.assertIn(r.status, (200, 202), f"retry after engine_restart: {r!r}")
        snap = self.env.wait_completed(run_id, timeout=25)
        reqs = self.env.requests("start")
        self.assertEqual(len(reqs), 2, f"retry after engine_restart must re-run the in-flight node once: {len(reqs)} requests")
        self.assertIn("Continue after restart", " ".join(g.get("message", "") for g in (reqs[1]["guidance"] or [])))
        self.assertGreaterEqual(len(reqs[1]["context"].get("artifacts") or []), 1, "recovered retry context must still contain the persisted artifact")
        self.assertEqual(snap["run"]["result"]["data"], {"recovered": True})
        self.assertEqual(snap["run"]["state"], {"phase": "restarted"})
        self.assertEqual([a["status"] for a in helpers.node_of(snap, "start")["attempts"]], ["failed", "completed"])
        self.assertEqual(helpers.node_of(snap, "start")["visits"], 1, "the recovered token is the same visit; it must not consume a new visit")
        self.assertEqual(snap["run"]["usage"]["steps"], 3, "steps = seed + start + second; recovery re-run must not add a step")
        self.assertFalse(open_blockers(snap))
        final_events = self.env.events(run_id, limit=5000).json()["events"]
        self.assertContinuousSeq(final_events)
        ftypes = [e["type"] for e in final_events]
        self.assertIn("run.retry_requested", ftypes)
        self.assertIn("run.completed", ftypes)
        self.assertEqual(ftypes.count("run.completed"), 1)

    def test_paused_and_gate_blocked_runs_are_preserved_across_restart(self):
        pw = self.uniq("restart-paused")
        gw = self.uniq("restart-gate")
        p_spec = wf(pw, [agent("p_start", next={"done": "p_second"}), agent("p_second", next={"done": "p_finish"}), end("p_finish")], entry="p_start")
        g_spec = wf(
            gw,
            [
                agent("g_start", next={"done": "g_review"}),
                gate("g_review", [{"id": "approve", "label": "批准"}, {"id": "reject", "label": "退回"}], next={"approve": "g_report", "reject": "g_start"}),
                agent("g_report", next={"done": "g_finish"}),
                end("g_finish"),
            ],
            entry="g_start",
        )
        self.env.save_workflow_ok(p_spec)
        self.env.save_workflow_ok(g_spec)
        self.fresh(
            {
                "nodes": {
                    "p_start": {"steps": [{"action": "block", "release_file": "go-restart-pause", "max_wait": 20, "response": {"outcome": "done", "summary": "inflight finished pre-pause"}}]},
                    "p_second": {"steps": [resp("done", summary="p second", data={"p": True})]},
                    "g_start": {"default": resp("done", summary="g draft", state_patch={"phase": "draft"})},
                    "g_report": {"default": resp("done", summary="g report", data={"report": True})},
                }
            }
        )
        self.env.unrelease("go-restart-pause")
        p_run = self.env.start_run(pw)
        self.env.wait_for(lambda: len(self.env.requests("p_start")) == 1, timeout=10, desc="p_start in flight")
        self.assertIn(self.env.action(p_run, "pause", {"reason": "pre-restart pause"}).status, (200, 202))
        self.env.release("go-restart-pause")
        paused = self.env.wait_status(p_run, "paused", timeout=15)
        self.assertTrue(paused["run"]["pause_requested"])
        self.assertEqual(len(self.env.requests("p_second")), 0)

        g_run = self.env.start_run(gw)
        g_blocked = self.env.wait_blocked(g_run, timeout=15)
        g_blk = helpers.blocker_of(g_blocked, "human_gate")
        self.assertIsNotNone(g_blk)
        g_blk_id = g_blk["id"]

        self.env.kill()
        self.env.restart()
        self.env.wait_ready(timeout=25)

        # paused run stays paused with the same pending work
        p_after = self.env.snapshot(p_run)
        self.assertEqual(p_after["run"]["status"], "paused", f"paused run must stay paused across restart: {snapshot_summary(p_after)}")
        self.assertTrue(p_after["run"]["pause_requested"])
        self.assertEqual(helpers.node_of(p_after, "p_start").get("status"), "done")
        self.assertEqual(len(self.env.requests("p_second")), 0, "restart must not dispatch work for a paused run")
        self.assertFalse(any(b.get("kind") == "engine_restart" for b in p_after.get("blockers", [])), "paused runs must not be converted to engine_restart")
        # blocked gate run stays blocked with the same blocker
        g_after = self.env.snapshot(g_run)
        self.assertEqual(g_after["run"]["status"], "blocked")
        self.assertFalse(any(b.get("kind") == "engine_restart" for b in g_after.get("blockers", [])), "blocked runs must be preserved as-is, not engine_restart")
        same = [b for b in g_after["blockers"] if b["id"] == g_blk_id]
        self.assertTrue(same and same[0]["status"] == "open", f"gate blocker must survive restart: {g_after.get('blockers')!r}")
        self.assertEqual(same[0].get("options"), g_blk.get("options"))
        self.assertEqual(helpers.node_of(g_after, "g_review").get("status"), "waiting")
        self.assertEqual(len(self.env.requests("g_report")), 0)

        # both can continue after restart
        r = self.env.action(p_run, "resume", {"guidance": "resume after restart"})
        self.assertIn(r.status, (200, 202), f"resume after restart: {r!r}")
        p_done = self.env.wait_completed(p_run, timeout=20)
        self.assertEqual(p_done["run"]["result"]["data"], {"p": True})
        second_req = self.env.requests("p_second")
        self.assertEqual(len(second_req), 1, "resumed run should dispatch the pending node once")
        self.assertIn("resume after restart", " ".join(g.get("message", "") for g in (second_req[0]["guidance"] or [])))
        d = self.env.action(g_run, "decisions", {"blocker_id": g_blk_id, "decision": "approve", "comment": "approved after restart"})
        self.assertIn(d.status, (200, 202), f"decision after restart: {d!r}")
        g_done = self.env.wait_completed(g_run, timeout=20)
        self.assertEqual(g_done["run"]["result"]["data"], {"report": True})
        self.assertEqual(len(self.env.requests("g_report")), 1)
        for rid in (p_run, g_run):
            evs = self.env.events(rid, limit=5000).json()["events"]
            self.assertContinuousSeq(evs, start=1)
            self.assertEqual(evs[-1]["type"], "run.completed")


class AuthTests(AcceptanceCase):
    TOKEN = "s3cr3t-verify-token-9f2a"

    def _env(self):
        env = self.make_env(auth_token=self.TOKEN)
        env.write_config(token_env="AGENTLOOM_TOKEN")
        env.extra_env["AGENTLOOM_TOKEN"] = self.TOKEN
        env.start()
        return env

    def test_auth_required_for_api_and_static_is_public(self):
        env = self._env()
        # no token -> 401 error envelope for API
        for method, path, body in (
            ("GET", "/api/v1/meta", None),
            ("GET", "/api/v1/runs", None),
            ("GET", "/api/v1/workflows", None),
            ("POST", "/api/v1/workflows/validate", {"spec": {}}),
            ("GET", "/api/v1/runs/run_x/events", None),
            ("GET", "/api/v1/artifacts/art_x", None),
        ):
            with self.subTest(method=method, path=path):
                r = env.request(method, path, body, auth=False)
                self.assertEqual(r.status, 401, f"{method} {path} without token must be 401: {r!r}")
                self.assertErrorEnvelope(r, code="UNAUTHORIZED", status=401)
        # wrong token / wrong scheme -> 401
        self.assertEqual(env.request("GET", "/api/v1/meta", auth=False, headers={"Authorization": "Bearer wrong-token"}).status, 401)
        self.assertEqual(env.request("GET", "/api/v1/meta", token="wrong-token").status, 401)
        self.assertEqual(env.request("GET", "/api/v1/meta", auth=False, headers={"Authorization": "Token " + self.TOKEN}).status, 401)
        self.assertEqual(env.request("GET", "/api/v1/meta", auth=False, headers={"X-AgentLoom-Token": "nope"}).status, 401)

        # valid credentials: Bearer and X-AgentLoom-Token
        ok = env.request("GET", "/api/v1/meta")
        self.assertEqual(ok.status, 200, f"Bearer auth failed: {ok!r}")
        m = ok.json()
        self.assertTrue(m.get("auth_required"), f"meta.auth_required should be true: {m.get('auth_required')!r}")
        self.assertNotIn(self.TOKEN, ok.text, "the auth token must never be echoed in /meta")
        self.assertEqual(env.request("GET", "/api/v1/meta", auth=False, headers={"X-AgentLoom-Token": self.TOKEN}).status, 200)

        # static console is not blocked, but the page must not embed the secret
        root = env.request("GET", "/", auth=False)
        self.assertEqual(root.status, 200, f"static index should be public: {root!r}")
        self.assertIn("text/html", root.headers.get("content-type", ""))
        self.assertIn("AgentLoom", root.text)
        self.assertIn("assets/app.js", root.text)
        self.assertNotIn(self.TOKEN, root.text)
        for asset in ("/assets/app.js", "/assets/styles.css", "/assets/graph.js"):
            a = env.request("GET", asset, auth=False)
            self.assertEqual(a.status, 200, f"static asset {asset} should be public: {a!r}")
            self.assertGreater(len(a.text), 100)
        # root /health stays public
        h = env.request("GET", "/health", auth=False)
        self.assertEqual(h.status, 200, f"root /health: {h!r}")
        self.assertEqual(h.json().get("ok"), True)

        # authenticated write + read roundtrip
        wf_name = "auth-flow"
        spec = wf(wf_name, [agent("start", next={"done": "finish"}), end("finish")], entry="start")
        self.assertEqual(env.save_workflow(spec).status, 201)
        env.set_scenario({"nodes": {"start": {"default": resp("done", summary="auth ok", data={"auth": True})}}})
        run_id = env.start_run(wf_name)
        snap = env.wait_completed(run_id, timeout=15)
        self.assertEqual(snap["run"]["result"]["data"], {"auth": True})
        self.assertEqual(env.request("GET", f"/api/v1/runs/{run_id}", auth=False).status, 401)

    def test_sse_auth_header_query_token_and_rejection(self):
        env = self._env()
        wf_name = "auth-sse"
        spec = wf(wf_name, [agent("start", next={"done": "finish"}), end("finish")], entry="start")
        env.save_workflow_ok(spec)
        env.set_scenario({"nodes": {"start": {"default": {"action": "sleep", "seconds": 0.2, "response": {"outcome": "done", "summary": "auth sse"}}}}})
        run_id = env.start_run(wf_name)

        # unauthenticated SSE -> 401, not a hanging stream
        bad = env.sse(run_id, auth=False, timeout=5)
        try:
            self.assertEqual(bad.status, 401, f"SSE without token must be 401 (got status={bad.status}, err={bad.error})")
            self.assertEqual(bad.all_events(), [])
        finally:
            bad.close()
        # wrong query token -> 401
        badq = env.sse(run_id, auth=False, query_token="wrong-query-token", timeout=5)
        try:
            self.assertEqual(badq.status, 401, f"SSE with wrong ?token= must be 401: {badq.error}")
        finally:
            badq.close()

        # Authorization header works
        good = env.sse(run_id, timeout=10)
        try:
            self.assertEqual(good.status, 200, f"SSE with Bearer header failed: {good.error}")
            good.wait_for(lambda e: e["event"] == "update" and isinstance(e["data"], dict) and e["data"].get("type") == "run.completed", timeout=15)
            self.assertTrue(good.wait_eof(timeout=4.0), "authenticated SSE should close at terminal")
        finally:
            good.close()
        env.wait_completed(run_id, timeout=10)

        # ?token= query parameter works for SSE (and only SSE)
        q = env.sse(run_id, auth=False, use_query_token=True, after_seq=0, timeout=10)
        try:
            self.assertEqual(q.status, 200, f"SSE with ?token= failed: {q.error}")
            q.wait_for(lambda e: e["event"] == "snapshot", timeout=8)
            self.assertTrue(q.wait_eof(timeout=8.0), "SSE with query token should replay completed events and close")
            self.assertTrue(any(e["event"] == "update" and e["data"].get("type") == "run.completed" for e in q.all_events()))
        finally:
            q.close()
        # query token is NOT accepted on regular API endpoints
        r = env.request("GET", f"/api/v1/runs/{run_id}?token={self.TOKEN}", auth=False)
        self.assertEqual(r.status, 401, f"?token= must only be accepted for SSE, not regular API: {r!r}")
        # X-AgentLoom-Token header works for SSE too
        s = env.sse(run_id, auth=False, headers={"X-AgentLoom-Token": self.TOKEN}, after_seq=0, timeout=8)
        try:
            self.assertEqual(s.status, 200, f"SSE with X-AgentLoom-Token failed: {s.error}")
            s.wait_for(lambda e: e["event"] == "snapshot", timeout=8)
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
