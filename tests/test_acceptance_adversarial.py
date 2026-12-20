"""Adversarial / fault-injection acceptance tests beyond the happy-path modules.

Covers:
  * quote forgery across artifacts (quote exists but in a different artifact),
  * cross-run isolation of the evidence ledger (artifact ids and claim ids from
    another run cannot be used to launder evidence or verdicts),
  * a cancel-vs-approve race on an open human gate converging consistently.

Other adversarial cases already live next to their feature:
  forged/mismatched/whitespace/case quotes & no-evidence findings -> evidence
  verifier rubber-stamping / self-verification / unauthorized verdicts -> evidence
  loops oscillation, budget exhaustion, retries -> loops / engine
  unauthorized MCP tools, prompt injection -> context
  duplicate idempotency_key, concurrent pause/cancel/steer -> controls
  crash/restart recovery, SSE reconnect -> events
  provider malformed output / HTTP errors / tool loop limit -> provider
"""
from __future__ import annotations

import json
import threading
import time
import unittest

import helpers
from helpers import AcceptanceCase, agent, end, gate, open_blockers, snapshot_summary, wf

QUOTE_EXACT = "RXNE interrupt stays enabled while DMA owns the FIFO"
QUOTE_FROM_LOG = "RX FIFO overrun: ORE=1, RXNE=1, DMA_NDTR=0"


def resp(outcome="done", **extra):
    body = {"outcome": outcome}
    body.update(extra)
    return {"action": "respond", "response": body}


def read_pre(bind="src"):
    return {"capability": "mcp:test/read", "arguments": {"path": "src/uart.c"}, "bind": bind}


def read_log_pre(bind="log"):
    return {"capability": "mcp:test/read_log", "arguments": {}, "bind": bind}


def art(bind="src", index=0):
    return {"__call_artifact__": bind, "index": index}


class EvidenceForgeryTests(AcceptanceCase):
    def test_quote_from_other_artifact_is_not_grounded(self):
        env = self.make_env()
        env.start()
        name = "forge-cross-artifact"
        spec = wf(name, [agent("propose", next={"done": "finish"}, capabilities=["mcp:test/*"]), end("finish")], entry="propose")
        env.save_workflow_ok(spec)
        env.set_scenario(
            {
                "nodes": {
                    "propose": {
                        "steps": [
                            {
                                "action": "respond",
                                "pre_calls": [read_pre("src"), read_log_pre("log")],
                                "response": {
                                    "outcome": "done",
                                    "summary": "forged cross-artifact quote",
                                    "claims": [
                                        {
                                            "id": "forged",
                                            "key": "root_cause",
                                            "kind": "finding",
                                            "text": "FORGED: claims source artifact contains a log line",
                                            "evidence": [
                                                {"artifact_id": art("src"), "locator": "src/uart.c:1", "quote": QUOTE_FROM_LOG}
                                            ],
                                        },
                                        {
                                            "id": "honest",
                                            "key": "honest",
                                            "kind": "finding",
                                            "text": "HONEST: the same quote does exist in the log artifact",
                                            "evidence": [{"artifact_id": art("log"), "quote": QUOTE_FROM_LOG}],
                                        },
                                    ],
                                },
                            }
                        ]
                    }
                }
            }
        )
        run_id = env.start_run(name)
        snap = env.wait_completed(run_id, timeout=20)
        by_local = {c.get("local_id"): c for c in snap["claims"]}
        forged = by_local["forged"]
        self.assertEqual(forged["status"], "unsupported", "a quote taken from a different artifact must not ground the claim")
        self.assertEqual([e.get("state") for e in forged["evidence"]], ["quote_not_found"], f"evidence states: {forged['evidence']!r}")
        honest = by_local["honest"]
        self.assertEqual(honest["status"], "supported", "the same quote IS grounded when attributed to the artifact that actually contains it")
        self.assertEqual([e.get("state") for e in honest["evidence"]], ["grounded"])
        result = snap["run"]["result"]
        self.assertEqual(result["verified_claims"], [], "a supported finding still needs an independent verifier")
        self.assertEqual({c["local_id"] for c in result["rejected_claims"]}, {"forged"})
        self.assertEqual({c["local_id"] for c in result["unverified_claims"]}, {"forged", "honest"})

    def test_cross_run_artifact_and_claim_ids_cannot_be_reused(self):
        env = self.make_env()
        env.start()
        owner = "owner-run"
        attacker = "attacker-run"
        verify_attacker = "attacker-verify"
        owner_spec = wf(owner, [agent("propose", next={"done": "finish"}, capabilities=["mcp:test/*"]), end("finish")], entry="propose")
        attacker_spec = wf(attacker, [agent("attacker", next={"done": "finish"}, capabilities=["mcp:test/*"]), end("finish")], entry="attacker")
        verify_spec = wf(
            verify_attacker,
            [
                agent("foreign_verifier", next={"done": "finish", "error": "recover"}, verify_claims=True, max_attempts=1, backoff_s=0, timeout_s=10, capabilities=["mcp:test/*"]),
                agent("recover", next={"done": "finish"}),
                end("finish"),
            ],
            entry="foreign_verifier",
        )
        for s in (owner_spec, attacker_spec, verify_spec):
            env.save_workflow_ok(s)

        # run 1: creates a grounded (supported) claim + artifact owned by this run
        env.set_scenario(
            {
                "nodes": {
                    "propose": {
                        "steps": [
                            dict(
                                resp(
                                    "done",
                                    summary="owner proposed",
                                    claims=[
                                        {
                                            "id": "owner-c1",
                                            "key": "root_cause",
                                            "kind": "finding",
                                            "text": "OWNER: RXNE interrupt left enabled during DMA",
                                            "evidence": [{"artifact_id": art(), "quote": QUOTE_EXACT}],
                                        }
                                    ],
                                ),
                                pre_calls=[read_pre()],
                            )
                        ]
                    }
                }
            }
        )
        owner_run = env.start_run(owner)
        owner_snap = env.wait_completed(owner_run, timeout=20)
        owner_claim = owner_snap["claims"][0]
        owner_art = owner_snap["artifacts"][0]["id"]
        owner_claim_id = owner_claim["id"]
        self.assertEqual(owner_claim["status"], "supported")
        self.assertEqual(owner_claim["author_node"], "propose")

        # run 2: attacker tries to cite run 1's artifact id as evidence
        env.set_scenario(
            {
                "nodes": {
                    "attacker": {
                        "steps": [
                            resp(
                                "done",
                                summary="tried to reuse another run's artifact",
                                claims=[
                                    {
                                        "id": "stolen-art",
                                        "key": "stolen",
                                        "kind": "finding",
                                        "text": "STOLEN: cites an artifact belonging to another run",
                                        "evidence": [{"artifact_id": owner_art, "quote": QUOTE_EXACT}],
                                    }
                                ],
                            )
                        ]
                    }
                }
            }
        )
        attacker_run = env.start_run(attacker)
        attacker_snap = env.wait_completed(attacker_run, timeout=20)
        ac = attacker_snap["claims"][0]
        self.assertEqual([e.get("state") for e in ac["evidence"]], ["artifact_missing"], "artifact ids must be scoped to the run that created them")
        self.assertEqual(ac["status"], "unsupported")
        self.assertEqual(attacker_snap["artifacts"], [], "run 2 must not inherit run 1's artifact list")
        self.assertEqual(attacker_snap["run"]["result"]["verified_claims"], [])

        # run 3: a verify_claims node tries to verify run 1's claim by id -> must fail as CLAIM_NOT_FOUND
        env.set_scenario(
            {
                "nodes": {
                    "foreign_verifier": {
                        "steps": [
                            resp(
                                "done",
                                summary="tried to verify a foreign claim",
                                claim_verdicts=[{"claim_id": owner_claim_id, "verdict": "verified", "reason": "cross-run rubber stamp"}],
                            )
                        ]
                    },
                    "recover": {"steps": [resp("done", summary="foreign verdict rejected", data={"handled": True})]},
                }
            }
        )
        verify_run = env.start_run(verify_attacker)
        verify_snap = env.wait_completed(verify_run, timeout=20)
        self.assertEqual(len(env.requests("foreign_verifier")), 1, "max_attempts=1")
        self.assertEqual(len(env.requests("recover")), 1, "foreign claim verdict must be an OUTPUT_INVALID failure routed to next.error")
        attempts = helpers.node_of(verify_snap, "foreign_verifier")["attempts"]
        self.assertEqual(attempts[0]["status"], "failed")
        err_txt = json.dumps(attempts[0].get("error"), ensure_ascii=False)
        self.assertTrue(
            "CLAIM_NOT_FOUND" in err_txt or "claim 不存在" in err_txt or "claim_id" in err_txt,
            f"foreign claim id error should be clear: {err_txt[:600]}",
        )
        self.assertEqual(verify_snap["claims"], [], "verifying a foreign claim must not create or import claims")
        types = [e["type"] for e in env.events(verify_run, limit=5000).json()["events"]]
        self.assertNotIn("claim.verified", types, "a verifier in another run must never verify run 1's claim")
        # run 1's claim is untouched
        owner_after = env.snapshot(owner_run)
        self.assertEqual(owner_after["claims"][0]["status"], "supported")
        self.assertEqual(owner_after["claims"][0].get("verdicts"), [])
        self.assertEqual(owner_after["claims"][0]["id"], owner_claim_id)
        self.assertEqual(verify_snap["run"]["result"]["data"], {"handled": True})


class ControlRaceTests(AcceptanceCase):
    def test_cancel_vs_approve_on_open_gate_converges_consistently(self):
        env = self.make_env()
        env.start()
        name = "gate-cancel-race"
        spec = wf(
            name,
            [
                agent("start", next={"done": "review"}),
                gate(
                    "review",
                    [{"id": "approve", "label": "批准"}, {"id": "reject", "label": "退回"}],
                    next={"approve": "report", "reject": "start"},
                ),
                agent("report", next={"done": "finish"}),
                end("finish"),
            ],
            entry="start",
        )
        env.save_workflow_ok(spec)
        env.set_scenario(
            {
                "nodes": {
                    "start": {"default": {"action": "sleep", "seconds": 0.15, "response": {"outcome": "done", "summary": "draft"}}},
                    "report": {"default": {"action": "sleep", "seconds": 0.35, "response": {"outcome": "done", "summary": "report", "data": {"report": True}}}},
                }
            }
        )
        run_id = env.start_run(name)
        snap = env.wait_blocked(run_id, timeout=15)
        blk = helpers.blocker_of(snap, "human_gate")
        self.assertIsNotNone(blk)
        # let the blocked state settle a moment, then race cancel and approve
        barrier = threading.Barrier(2)
        results = {}
        errors = []

        def do_cancel():
            try:
                barrier.wait()
                results["cancel"] = env.action(run_id, "cancel", {"reason": "race cancel"})
            except Exception as exc:  # noqa: BLE001
                errors.append(("cancel", repr(exc)))

        def do_decide():
            try:
                barrier.wait()
                results["decide"] = env.action(
                    run_id, "decisions", {"blocker_id": blk["id"], "decision": "approve", "comment": "race approval"}
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(("decide", repr(exc)))

        threads = [threading.Thread(target=do_cancel), threading.Thread(target=do_decide)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        self.assertFalse(errors, f"race requests raised transport errors: {errors!r}")
        self.assertEqual(set(results), {"cancel", "decide"}, f"both race requests must return: {results!r}")
        for action, r in results.items():
            self.assertLess(r.status, 500, f"{action} returned a 5xx during race: {r!r}")
            self.assertIn(r.status, (200, 202, 409), f"{action} unexpected status during race: {r!r}")

        deadline = time.time() + 20
        final = env.snapshot(run_id)
        while time.time() < deadline and final["run"]["status"] not in ("completed", "cancelled"):
            time.sleep(0.05)
            final = env.snapshot(run_id)
        self.assertIn(final["run"]["status"], ("completed", "cancelled"), f"race did not converge: {snapshot_summary(final)}")
        run = final["run"]
        types = [e["type"] for e in env.events(run_id, limit=5000).json()["events"]]
        if run["status"] == "cancelled":
            self.assertIsNone(run["result"], "cancelled run must have result=null")
            self.assertEqual(types.count("run.cancelled"), 1)
            self.assertEqual(types.count("run.completed"), 0)
            self.assertFalse(open_blockers(final), "cancelled run must not leave open blockers")
        else:
            self.assertEqual(run["status"], "completed")
            self.assertIsNotNone(run["result"])
            self.assertEqual(run["result"]["outcome"], "completed")
            self.assertEqual(run["result"]["data"], {"report": True})
            self.assertEqual(types.count("run.completed"), 1)
            self.assertEqual(types.count("run.cancelled"), 0, "a completed run must not also emit run.cancelled")
            self.assertFalse(open_blockers(final))
        # consistency between the decision response and the recorded decision
        decisions = final.get("decisions") or []
        dec_status = results["decide"].status
        if dec_status in (200, 202):
            self.assertEqual(len(decisions), 1, "an accepted approval must be recorded exactly once")
            self.assertEqual(decisions[0].get("comment"), "race approval")
        else:
            self.assertEqual(len(decisions), 0, "a rejected approval must not be recorded")
        # only one terminal event, contiguous seq, no node left running
        self.assertEqual(types.count("run.cancelled") + types.count("run.completed"), 1, f"exactly one terminal event expected: {types}")
        events = env.events(run_id, limit=5000).json()["events"]
        self.assertContinuousSeq(events)
        self.assertEqual(events[-1]["type"], "run.cancelled" if run["status"] == "cancelled" else "run.completed")
        still_running = [nid for nid, n in final["nodes"].items() if n.get("status") == "running"]
        self.assertFalse(still_running, f"terminal run still has running nodes: {still_running}")
        # report never completed unless the run completed
        if run["status"] == "cancelled" and run.get("result") is None:
            rep_attempts = helpers.node_of(final, "report").get("attempts") or []
            self.assertFalse(any(a.get("status") == "completed" for a in rep_attempts), "report must not complete on a cancelled run")


if __name__ == "__main__":
    unittest.main()
