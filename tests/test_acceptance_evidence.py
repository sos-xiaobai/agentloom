"""Acceptance: claim ledger, deterministic evidence checks, verifier permissions,
conflict detection, overturning verified claims, and the final result fact section.

Covers docs/contracts.md §4.1–4.2 and §10 claim/evidence bullets.  Artifacts are
created through the independent fixture MCP server (``mcp:test/read``) so the
provider must use real artifact ids and real quotes — nothing is hard-coded.
"""
from __future__ import annotations

import hashlib
import json
import unittest

import helpers
from helpers import SharedEnvCase, agent, end, open_blockers, snapshot_summary, tool_node, wf

QUOTE_EXACT = "RXNE interrupt stays enabled while DMA owns the FIFO"
# same source text with different whitespace (line stays within one source comment line)
QUOTE_WS = "Read   DR first,\n then  clear RXNE."
QUOTE_CASE = "rxne interrupt stays enabled while DMA owns the FIFO"
QUOTE_BAD = "THIS TEXT IS ABSENT FROM THE ARTIFACT 12345"


def resp(outcome="done", **extra):
    body = {"outcome": outcome}
    body.update(extra)
    return {"action": "respond", "response": body}


def read_pre(bind="src"):
    return {"capability": "mcp:test/read", "arguments": {"path": "src/uart.c"}, "bind": bind}


def art(bind="src", index=0):
    return {"__call_artifact__": bind, "index": index}


def cid(key=None, **extra):
    spec = dict(extra)
    if key is not None:
        spec["key"] = key
    return {"__claim_id__": spec}


def lids(claims):
    return {c.get("local_id") or c.get("id") for c in claims}


class EvidenceStateTests(SharedEnvCase):
    def _propose_wf(self, name, *, next_target="finish", **node_kw):
        nodes = [agent("propose", next={"done": next_target}, capabilities=["mcp:test/*"], **node_kw), end("finish")]
        return wf(name, nodes, entry="propose")

    def test_evidence_states_and_initial_claim_status(self):
        name = self.uniq("evidence-states")
        self.env.save_workflow_ok(self._propose_wf(name))
        claims = [
            {"id": "c-exact", "key": "k_exact", "kind": "finding", "text": "EXACT: grounded finding", "confidence": 0.9,
             "evidence": [{"artifact_id": art(), "locator": "src/uart.c:13", "quote": QUOTE_EXACT}]},
            {"id": "c-space", "key": "k_space", "kind": "finding", "text": "SPACE: quote differs only by whitespace",
             "evidence": [{"artifact_id": art(), "quote": QUOTE_WS}]},
            {"id": "c-case", "key": "k_case", "kind": "finding", "text": "CASE: quote differs in case",
             "evidence": [{"artifact_id": art(), "quote": QUOTE_CASE}]},
            {"id": "c-missing", "key": "k_missing", "kind": "finding", "text": "MISSING: artifact does not exist",
             "evidence": [{"artifact_id": "art_000000000000", "quote": "anything"}]},
            {"id": "c-unchecked", "key": "k_unchecked", "kind": "finding", "text": "UNCHECKED: no quote supplied",
             "evidence": [{"artifact_id": art()}]},
            {"id": "c-mixed", "key": "k_mixed", "kind": "finding", "text": "MIXED: one grounded and one bad evidence",
             "evidence": [{"artifact_id": art(), "quote": QUOTE_EXACT}, {"artifact_id": art(), "quote": QUOTE_BAD}]},
            {"id": "c-hyp", "key": "k_hyp", "kind": "hypothesis", "text": "HYP: grounded hypothesis still not verified",
             "evidence": [{"artifact_id": art(), "quote": QUOTE_EXACT}]},
            {"id": "c-assume", "key": "k_assume", "kind": "assumption", "text": "ASSUME: no evidence needed"},
        ]
        self.fresh({"nodes": {"propose": {"steps": [dict(resp("done", summary="proposed 8 claims", claims=claims), pre_calls=[read_pre()])]}}})
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=25)
        claims_by_local = {c.get("local_id"): c for c in snap["claims"]}
        self.assertEqual(set(claims_by_local), {c["id"] for c in claims}, f"all claims must be ledgered: {sorted(claims_by_local)}")

        expected_status = {
            "c-exact": "supported",
            "c-space": "supported",
            "c-case": "unsupported",
            "c-missing": "unsupported",
            "c-unchecked": "unsupported",
            "c-mixed": "supported",
            "c-hyp": "hypothesis",
            "c-assume": "assumption",
        }
        for local, want in expected_status.items():
            with self.subTest(claim=local):
                self.assertEqual(claims_by_local[local].get("status"), want, f"{local}: {claims_by_local[local]!r}")

        def states(local):
            return [e.get("state") for e in claims_by_local[local].get("evidence", [])]

        self.assertEqual(states("c-exact"), ["grounded"])
        self.assertEqual(states("c-space"), ["grounded"], "quote matching must ignore whitespace differences")
        self.assertEqual(states("c-case"), ["quote_not_found"], "quote matching must remain case-sensitive")
        self.assertEqual(states("c-missing"), ["artifact_missing"])
        self.assertEqual(states("c-unchecked"), ["unchecked"], "artifact without quote must be unchecked, not grounded")
        self.assertEqual(states("c-mixed"), ["grounded", "quote_not_found"], "supported may coexist with other failed evidence, recorded per item")
        self.assertEqual(states("c-hyp"), ["grounded"])

        # ledger metadata
        for local, c in claims_by_local.items():
            with self.subTest(meta=local):
                self.assertRegex(c.get("id", ""), r"^clm_[0-9a-f]{8}$", f"claim id format: {c.get('id')!r}")
                self.assertEqual(c.get("author_node"), "propose")
                self.assertTrue(c.get("author_attempt_id"), "author_attempt_id must be recorded")
                self.assertTrue(str(c.get("created_at", "")).endswith("Z"), f"created_at should be ISO UTC: {c.get('created_at')!r}")
                self.assertEqual(c.get("verdicts"), [])
                self.assertEqual(c.get("conflicts_with"), [])
        self.assertEqual(claims_by_local["c-exact"].get("local_id"), "c-exact")
        self.assertEqual(claims_by_local["c-exact"].get("confidence"), 0.9)
        self.assertEqual(claims_by_local["c-exact"]["evidence"][0].get("locator"), "src/uart.c:13")

        # final result fact section: nothing is verified; supported stays unverified
        result = snap["run"]["result"]
        self.assertEqual(result["verified_claims"], [], "no claim may appear as verified without an independent verifier")
        self.assertEqual(lids(result["unverified_claims"]), {c["id"] for c in claims}, "unverified_claims must include supported/hypothesis/assumption/unsupported with status")
        self.assertEqual(lids(result["rejected_claims"]), {"c-case", "c-missing", "c-unchecked"}, "unsupported findings belong to rejected/no-basis claims")
        for c in result["unverified_claims"]:
            self.assertIn("status", c, f"unverified claim must carry its status: {c!r}")
            self.assertNotEqual(c.get("status"), "verified")

        evs = self.env.events(run_id, limit=5000).json()["events"]
        types = [e["type"] for e in evs]
        self.assertEqual(types.count("claim.proposed"), len(claims), f"claim.proposed events: {types.count('claim.proposed')}")
        self.assertNotIn("claim.verified", types)
        self.assertNotIn("claim.rejected", types)

    def test_finding_without_evidence_fails_attempt_and_retries(self):
        name = self.uniq("finding-no-evidence")
        spec = self._propose_wf(name, max_attempts=2, backoff_s=0, timeout_s=10)
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "propose": {
                        "steps": [
                            dict(
                                resp("done", summary="finding without evidence", claims=[{"id": "bad", "kind": "finding", "text": "No evidence finding", "key": "no_ev"}]),
                                pre_calls=[read_pre()],
                            ),
                            dict(resp("done", summary="fixed: no unsupported finding", data={"fixed": True}), pre_calls=[read_pre()]),
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)
        reqs = self.env.requests("propose")
        self.assertEqual(len(reqs), 2, "finding without evidence must fail validation and be retried")
        self.assertIsNone(reqs[0]["last_error"])
        self.assertTrue(reqs[1]["last_error"], "retry must receive last_error explaining the missing evidence")
        low = (reqs[1]["last_error"] or "").lower()
        self.assertTrue(any(tok in low for tok in ("evidence", "claim", "finding", "证据")), f"last_error should mention evidence/claim: {reqs[1]['last_error']!r}")
        attempts = helpers.node_of(snap, "propose")["attempts"]
        self.assertEqual([a["status"] for a in attempts], ["failed", "completed"], f"attempts: {[a.get('status') for a in attempts]}")
        self.assertEqual(snap["claims"], [], "claims from a failed attempt must not enter the ledger")
        evs = self.env.events(run_id, limit=5000).json()["events"]
        self.assertEqual([e["type"] for e in evs].count("claim.proposed"), 0, "failed attempt must not emit claim.proposed")
        self.assertIn("node.retried", [e["type"] for e in evs])
        self.assertEqual(snap["run"]["result"]["data"], {"fixed": True})

    def test_invalid_claim_declarations_fail_attempts_without_booking(self):
        name = self.uniq("bad-claims")
        bad_claims = [
            ("empty text", {"text": "   ", "kind": "hypothesis"}),
            ("invalid kind", {"text": "kind is not allowed", "kind": "fact"}),
            ("confidence out of range", {"text": "confidence too high", "kind": "hypothesis", "confidence": 1.5}),
            ("evidence item missing artifact_id", {"text": "finding with malformed evidence", "kind": "finding", "evidence": [{"quote": QUOTE_EXACT}]}),
            ("evidence not a list", {"text": "evidence wrong type", "kind": "finding", "evidence": "nope"}),
            ("claim not an object", "a bare string is not a claim"),
            ("local id wrong type", {"id": {"nested": True}, "text": "bad local id", "kind": "hypothesis"}),
            ("quote non-string", {"text": "finding with numeric quote", "kind": "finding", "evidence": [{"artifact_id": "art_000000000000", "quote": 123}]}),
        ]
        steps = [dict(resp("done", summary=label, claims=[claim]), pre_calls=[read_pre()]) for label, claim in bad_claims]
        steps.append(dict(resp("done", summary="valid final", data={"ok": True}), pre_calls=[read_pre()]))
        spec = self._propose_wf(name, max_attempts=len(steps), backoff_s=0, timeout_s=10)
        self.env.save_workflow_ok(spec)
        self.fresh({"nodes": {"propose": {"steps": steps}}})
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=25)
        reqs = self.env.requests("propose")
        self.assertEqual(
            len(reqs),
            len(steps),
            f"only {len(reqs)} attempts made; engine accepted an invalid claim declaration early: {[r.get('label') for r in reqs]}; cases={[b[0] for b in bad_claims]}",
        )
        self.assertTrue(all(r["last_error"] for r in reqs[1:]), "each retry must see the previous validation error")
        self.assertEqual(snap["claims"], [], "no claim from invalid attempts may be booked")
        self.assertEqual(snap["run"]["result"]["data"], {"ok": True})

    def test_tool_node_claims_are_ledgered(self):
        name = self.uniq("tool-claims")
        spec = wf(
            name,
            [
                agent("propose", next={"done": "tool_claim"}, capabilities=["mcp:test/*"]),
                tool_node(
                    "tool_claim",
                    "mcp:test/claim",
                    next={"done": "finish"},
                    arguments={
                        "artifact_id": "{{ state.src_art }}",
                        "quote": QUOTE_EXACT,
                        "key": "tool_key",
                        "text": "TOOL-CLAIM: the tool itself submitted this finding with a real quote",
                    },
                ),
                end("finish"),
            ],
            entry="propose",
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "propose": {
                        "steps": [
                            dict(
                                resp("done", summary="prepared artifact", state_patch={"src_art": art()}),
                                pre_calls=[read_pre()],
                            )
                        ]
                    }
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)
        claims = [c for c in snap["claims"] if c.get("key") == "tool_key"]
        self.assertEqual(len(claims), 1, f"claims returned by a tool node must be ledgered: {snap['claims']!r}")
        c = claims[0]
        self.assertEqual(c.get("author_node"), "tool_claim", f"tool claim author_node: {c.get('author_node')!r}")
        self.assertEqual(c.get("status"), "supported", f"grounded tool finding should be supported: {c!r}")
        self.assertEqual([e.get("state") for e in c.get("evidence", [])], ["grounded"])
        self.assertIn("TOOL-CLAIM", c.get("text", ""))
        self.assertEqual(snap["run"]["result"]["data"], {"claims": 1}, f"tool data should be the result data: {snap['run']['result']['data']!r}")
        types = [e["type"] for e in self.env.events(run_id, limit=5000).json()["events"]]
        self.assertIn("claim.proposed", types)


class VerifierPermissionTests(SharedEnvCase):
    def _propose_grounded_step(self, claims, *, pre_calls=None):
        return dict(resp("done", summary="proposed claims", claims=claims), pre_calls=pre_calls or [read_pre()])

    def test_non_verifier_verdicts_fail_attempt_and_do_not_change_claims(self):
        name = self.uniq("non-verifier")
        spec = wf(
            name,
            [
                agent("propose", next={"done": "nonverifier"}, capabilities=["mcp:test/*"]),
                agent("nonverifier", next={"done": "finish", "error": "recover"}, max_attempts=1, backoff_s=0, timeout_s=10),
                agent("recover", next={"done": "finish"}),
                end("finish"),
            ],
            entry="propose",
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "propose": {
                        "steps": [
                            self._propose_grounded_step(
                                [{"id": "g1", "key": "root_cause", "kind": "finding", "text": "GROUNDED: RXNE interrupt left enabled during DMA", "evidence": [{"artifact_id": art(), "quote": QUOTE_EXACT}]}]
                            )
                        ]
                    },
                    "nonverifier": {
                        "steps": [
                            resp(
                                "done",
                                summary="tried to verify without permission",
                                claim_verdicts=[{"claim_id": cid("root_cause"), "verdict": "verified", "reason": "rubber stamp"}],
                            )
                        ]
                    },
                    "recover": {"steps": [resp("done", summary="recovered from unauthorized verdict", data={"recovered": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)
        self.assertEqual(len(self.env.requests("nonverifier")), 1, "max_attempts=1; unauthorized verdict must not be retried forever")
        self.assertEqual(len(self.env.requests("recover")), 1, "unauthorized verdict is an OUTPUT_INVALID attempt failure -> next.error")
        nv_attempts = helpers.node_of(snap, "nonverifier")["attempts"]
        self.assertEqual(nv_attempts[0]["status"], "failed")
        err_txt = json.dumps(nv_attempts[0].get("error"), ensure_ascii=False)
        self.assertTrue(
            "VERDICT_NOT_AUTHORIZED" in err_txt or "verify_claims" in err_txt,
            f"attempt error should identify the authorization violation: {err_txt[:600]}",
        )
        claim = snap["claims"][0]
        self.assertEqual(claim.get("status"), "supported", "unauthorized verdict must not promote the claim")
        self.assertEqual(claim.get("verdicts"), [], "no verdict history may be recorded for a rejected attempt")
        self.assertNotIn("verified_by", claim)
        self.assertEqual(snap["run"]["result"]["verified_claims"], [])
        evs = self.env.events(run_id, limit=5000).json()["events"]
        types = [e["type"] for e in evs]
        self.assertNotIn("claim.verified", types, "unauthorized verdict must not emit claim.verified")
        self.assertNotIn("claim.rejected", types)
        rec_ctx = self.env.requests("recover")[0]["context"]
        self.assertEqual(rec_ctx["facts"]["verified"], [])
        self.assertEqual(len(rec_ctx["facts"]["supported_unverified"]), 1)
        self.assertEqual(snap["run"]["result"]["data"], {"recovered": True})

    def test_independent_verifier_promotes_only_supported_and_downgrades_rest(self):
        name = self.uniq("verifier-rules")
        spec = wf(
            name,
            [
                agent("propose", next={"done": "verify"}, capabilities=["mcp:test/*"]),
                agent("verify", next={"done": "finish"}, verify_claims=True),
                end("finish"),
            ],
            entry="propose",
        )
        self.env.save_workflow_ok(spec)
        propose_claims = [
            {"id": "good", "key": "root_cause", "kind": "finding", "text": "GOOD: RXNE interrupt left enabled while DMA owns the FIFO causes overrun",
             "evidence": [{"artifact_id": art(), "quote": QUOTE_EXACT}]},
            {"id": "badquote", "key": "bad_quote_key", "kind": "finding", "text": "BADQUOTE: a finding whose quote is fabricated",
             "evidence": [{"artifact_id": art(), "quote": QUOTE_BAD}]},
            {"id": "hyp", "key": "hyp_key", "kind": "hypothesis", "text": "HYP: grounded hypothesis must not auto-promote",
             "evidence": [{"artifact_id": art(), "quote": QUOTE_EXACT}]},
            {"id": "unchecked", "key": "unchecked_key", "kind": "finding", "text": "UNCHECKED: evidence without a quote",
             "evidence": [{"artifact_id": art()}]},
        ]
        verdicts = [
            {"claim_id": cid("root_cause"), "verdict": "verified", "reason": "quote matches source and log"},
            {"claim_id": cid("bad_quote_key"), "verdict": "verified", "reason": "rubber stamp: looks fine to me"},
            {"claim_id": cid("hyp_key"), "verdict": "verified", "reason": "I choose to trust this hypothesis"},
            {"claim_id": cid("unchecked_key"), "verdict": "verified", "reason": "no quote needed in my opinion"},
        ]
        self.fresh(
            {
                "nodes": {
                    "propose": {"steps": [self._propose_grounded_step(propose_claims)]},
                    "verify": {"steps": [resp("done", summary="reviewed all claims", claim_verdicts=verdicts)]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)
        by_local = {c.get("local_id"): c for c in snap["claims"]}
        self.assertEqual(set(by_local), {"good", "badquote", "hyp", "unchecked"})

        good = by_local["good"]
        self.assertEqual(good["status"], "verified", f"supported + verified -> verified: {good!r}")
        self.assertEqual(good.get("verified_by"), "verify")
        self.assertIn("quote matches", good.get("verification_note", ""))
        self.assertEqual(len(good["verdicts"]), 1)
        v = good["verdicts"][0]
        self.assertEqual(v.get("verdict"), "verified")
        self.assertEqual(v.get("applied_status"), "verified")
        self.assertFalse(v.get("downgraded"))
        self.assertEqual(v.get("by_node"), "verify")
        self.assertEqual(v.get("previous_status"), "supported")

        for local, prev_status in (("badquote", "unsupported"), ("hyp", "hypothesis"), ("unchecked", "unsupported")):
            with self.subTest(claim=local):
                c = by_local[local]
                self.assertEqual(c["status"], "rejected", f"verified request on {prev_status} claim must be downgraded to rejected: {c['status']!r}")
                self.assertEqual(c.get("rejected_by"), "verify")
                self.assertEqual(len(c["verdicts"]), 1)
                vr = c["verdicts"][0]
                self.assertEqual(vr.get("verdict"), "verified", "history must preserve the requested verdict")
                self.assertEqual(vr.get("applied_status"), "rejected")
                self.assertTrue(vr.get("downgraded"), "downgrade flag must be recorded")
                self.assertEqual(vr.get("previous_status"), prev_status)
                self.assertIn("降级", c.get("verification_note", "") + " " + vr.get("note", ""), f"downgrade reason should be recorded: {c.get('verification_note')!r}")
                self.assertNotIn("verified_by", c)

        # verifier saw the supported claims as unverified, never as facts
        vctx = self.env.requests("verify")[0]["context"]
        self.assertEqual(vctx["facts"]["verified"], [], "verifier must not see supported claims as already verified facts")
        self.assertEqual({c.get("local_id") for c in vctx["facts"]["supported_unverified"]}, {"good"})
        self.assertEqual({c.get("local_id") for c in vctx["facts"]["hypotheses"]}, {"hyp"})
        self.assertEqual({c.get("local_id") for c in vctx["facts"]["unsupported"]}, {"badquote", "unchecked"})

        # final result: only the independently verified claim is a fact
        result = snap["run"]["result"]
        self.assertEqual(lids(result["verified_claims"]), {"good"})
        self.assertEqual(lids(result["rejected_claims"]), {"badquote", "hyp", "unchecked"})
        self.assertEqual(result["unverified_claims"], [])
        self.assertEqual(result["verified_claims"][0]["id"], good["id"])

        evs = self.env.events(run_id, limit=5000).json()["events"]
        verified_events = [e for e in evs if e["type"] == "claim.verified"]
        rejected_events = [e for e in evs if e["type"] == "claim.rejected"]
        self.assertEqual(len(verified_events), 1)
        self.assertEqual((verified_events[0].get("payload") or {}).get("claim_id"), good["id"])
        self.assertEqual(len(rejected_events), 3, f"claim.rejected events: {rejected_events!r}")
        self.assertTrue(all((e.get("payload") or {}).get("downgraded") is True for e in rejected_events), "downgraded rejections must be distinguishable in the audit log")
        self.assertGreaterEqual([e["type"] for e in evs].count("claim.proposed"), 4)

    def test_verified_claim_can_be_overturned_and_then_disappears_from_facts(self):
        name = self.uniq("overturn")
        spec = wf(
            name,
            [
                agent("propose", next={"done": "verifier1"}, capabilities=["mcp:test/*"]),
                agent("verifier1", next={"done": "verifier2"}, verify_claims=True),
                agent("verifier2", next={"done": "reader"}, verify_claims=True),
                agent("reader", next={"done": "finish"}),
                end("finish"),
            ],
            entry="propose",
        )
        self.env.save_workflow_ok(spec)
        claim = {"id": "good", "key": "root_cause", "kind": "finding", "text": "ROOT-CAUSE-MARKER: RXNE interrupt left enabled during DMA", "evidence": [{"artifact_id": art(), "quote": QUOTE_EXACT}]}
        self.fresh(
            {
                "nodes": {
                    "propose": {"steps": [self._propose_grounded_step([claim])]},
                    "verifier1": {"steps": [resp("done", summary="v1 verified", claim_verdicts=[{"claim_id": cid("root_cause"), "verdict": "verified", "reason": "v1 confirms quote"}])]},
                    "verifier2": {"steps": [resp("done", summary="v2 overturned", claim_verdicts=[{"claim_id": cid("root_cause"), "verdict": "rejected", "reason": "later UART log contradicts this root cause"}])]},
                    "reader": {"steps": [resp("done", summary="read final ledger", data={"reader": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)
        c = snap["claims"][0]
        self.assertEqual(c["status"], "rejected", "a verified claim rejected by a later verifier must not stay a fact")
        self.assertEqual(len(c["verdicts"]), 2, f"verdict history must keep both decisions: {c['verdicts']!r}")
        self.assertEqual([v.get("verdict") for v in c["verdicts"]], ["verified", "rejected"])
        self.assertEqual(c["verdicts"][1].get("previous_status"), "verified")
        self.assertEqual(c["verdicts"][1].get("applied_status"), "rejected")
        self.assertEqual(c.get("rejected_by"), "verifier2")
        self.assertIn("later UART log contradicts", c.get("verification_note", ""))

        # v2 saw it as verified (after v1); reader must not
        v2_ctx = self.env.requests("verifier2")[0]["context"]
        self.assertEqual([x.get("id") for x in v2_ctx["facts"]["verified"]], [c["id"]], "verifier2 should see the v1-verified claim as a fact")
        self.assertIn("ROOT-CAUSE-MARKER", self.env.requests("verifier2")[0]["user_prompt"])
        reader_req = self.env.requests("reader")[0]
        rctx = reader_req["context"]
        self.assertEqual(rctx["facts"]["verified"], [], "overturned claim must disappear from facts.verified")
        self.assertEqual([x.get("id") for x in rctx["facts"]["rejected"]], [c["id"]])
        self.assertEqual(rctx["facts"]["supported_unverified"], [])
        self.assertIn("已拒绝", reader_req["user_prompt"])
        self.assertIn("later UART log contradicts", reader_req["user_prompt"])
        self.assertIn("暂无已验证事实", reader_req["user_prompt"], "reader prompt must say there are no verified facts")

        result = snap["run"]["result"]
        self.assertEqual(result["verified_claims"], [])
        self.assertEqual(lids(result["rejected_claims"]), {"good"})
        self.assertEqual(result["unverified_claims"], [])

        evs = self.env.events(run_id, limit=5000).json()["events"]
        verified_events = [e for e in evs if e["type"] == "claim.verified"]
        rejected_events = [e for e in evs if e["type"] == "claim.rejected"]
        self.assertEqual(len(verified_events), 1)
        self.assertEqual(len(rejected_events), 1)
        rp = rejected_events[0].get("payload") or {}
        self.assertEqual(rp.get("claim_id"), c["id"])
        self.assertEqual(rp.get("previous_status"), "verified")
        self.assertEqual(rp.get("downgraded"), False, "an explicit rejection of a verified claim is not a downgrade")

    def test_self_verification_across_attempts_is_rejected_by_author_node(self):
        name = self.uniq("self-verify")
        spec = wf(
            name,
            [
                agent("setup", next={"done": "selfv"}, capabilities=["mcp:test/*"]),
                agent("selfv", next={"again": "selfv", "done": "finish"}, verify_claims=True, max_attempts=1, backoff_s=0, timeout_s=10, capabilities=["mcp:test/*"]),
                end("finish"),
            ],
            entry="setup",
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "setup": {"steps": [dict(resp("done", summary="prepared artifact"), pre_calls=[read_pre()])]},
                    "selfv": {
                        "steps": [
                            dict(
                                resp(
                                    "again",
                                    summary="proposed a claim and will revisit myself",
                                    claims=[
                                        {
                                            "id": "self-c1",
                                            "key": "self_key",
                                            "kind": "finding",
                                            "text": "SELF-AUTHORED: this supported claim must never be self-verified",
                                            "evidence": [{"artifact_id": art(), "quote": QUOTE_EXACT}],
                                        }
                                    ],
                                ),
                                pre_calls=[read_pre()],
                            ),
                            resp(
                                "done",
                                summary="self approval attempt",
                                claim_verdicts=[{"claim_id": cid("self_key"), "verdict": "verified", "reason": "I approve my own claim"}],
                            ),
                            resp("done", summary="proceeded without self-verification", data={"self": "not-verified"}),
                        ]
                    },
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_blocked(run_id, timeout=20)
        blk = helpers.blocker_of(snap, "node_error")
        self.assertIsNotNone(blk, f"self-verification must fail the verifier attempt (node_error): {snapshot_summary(snap)}")
        self.assertEqual(snap["run"]["status"], "blocked")
        self.assertEqual(len(self.env.requests("selfv")), 2, "visit 1 proposed, visit 2 tried to self-verify")
        attempts = helpers.node_of(snap, "selfv")["attempts"]
        self.assertEqual([a["status"] for a in attempts], ["completed", "failed"], f"selfv attempts: {[a.get('status') for a in attempts]}")
        err_txt = json.dumps(attempts[1].get("error"), ensure_ascii=False)
        self.assertTrue(
            "VERDICT_SELF_VERIFICATION" in err_txt or "不得验证自己" in err_txt or "author_node" in err_txt,
            f"attempt error should identify self-verification (by author_node, not just attempt id): {err_txt[:800]}",
        )
        claim = snap["claims"][0]
        self.assertEqual(claim.get("author_node"), "selfv")
        self.assertEqual(claim["status"], "supported", "same-node loop must NOT be able to promote its own claim to verified")
        self.assertEqual(claim.get("verdicts"), [], "failed self-verification attempt must not leave verdict history")
        self.assertNotIn("verified_by", claim)
        result = snap["run"]["result"]
        self.assertIsNone(result, "blocked run must not have a result")
        evs = self.env.events(run_id, limit=5000).json()["events"]
        types = [e["type"] for e in evs]
        self.assertNotIn("claim.verified", types, "self-verification must never emit claim.verified")
        self.assertNotIn("claim.rejected", types)

        # retry with guidance and no verdicts: claim stays supported (not fact), run completes
        r = self.env.action(run_id, "retry", {"guidance": "Do not self-verify. Proceed with the claim left as supported."})
        self.assertIn(r.status, (200, 202), f"retry after self-verification block: {r!r}")
        snap = self.env.wait_completed(run_id, timeout=20)
        self.assertEqual(len(self.env.requests("selfv")), 3)
        claim = snap["claims"][0]
        self.assertEqual(claim["status"], "supported")
        self.assertEqual(snap["run"]["result"]["verified_claims"], [])
        self.assertEqual(lids(snap["run"]["result"]["unverified_claims"]), {"self-c1"})
        self.assertEqual(snap["run"]["result"]["data"], {"self": "not-verified"})

    def test_invalid_verdict_declarations_fail_attempt(self):
        name = self.uniq("bad-verdicts")
        cases = [
            ("invalid verdict value", [{"claim_id": cid("root_cause"), "verdict": "maybe", "reason": "x"}]),
            ("unknown claim id", [{"claim_id": "clm_deadbeef", "verdict": "verified", "reason": "x"}]),
            ("missing claim_id", [{"verdict": "verified", "reason": "x"}]),
            ("reason not a string", [{"claim_id": cid("root_cause"), "verdict": "verified", "reason": 123}]),
            (
                "duplicate claim_id",
                [
                    {"claim_id": cid("root_cause"), "verdict": "verified", "reason": "first"},
                    {"claim_id": cid("root_cause"), "verdict": "verified", "reason": "second"},
                ],
            ),
            ("missing reason", [{"claim_id": cid("root_cause"), "verdict": "verified"}]),
        ]
        steps = [dict(resp("done", summary=label, claim_verdicts=v), label=label) for label, v in cases]
        steps.append({"action": "respond", "label": "valid verifier output", "response": {"outcome": "done", "summary": "valid verifier output (no verdicts)"}})
        spec = wf(
            name,
            [
                agent("propose", next={"done": "verify"}, capabilities=["mcp:test/*"]),
                agent("verify", next={"done": "finish", "error": "recover"}, verify_claims=True, max_attempts=len(steps), backoff_s=0, timeout_s=10),
                agent("recover", next={"done": "finish"}),
                end("finish"),
            ],
            entry="propose",
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "propose": {"steps": [self._propose_grounded_step([{"id": "g1", "key": "root_cause", "kind": "finding", "text": "GROUNDED claim for verdict validation", "evidence": [{"artifact_id": art(), "quote": QUOTE_EXACT}]}])]},
                    "verify": {"steps": steps},
                    "recover": {"steps": [resp("done", summary="unexpected error route", data={"error_route": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=25)
        reqs = self.env.requests("verify")
        self.assertEqual(
            len(reqs),
            len(steps),
            f"only {len(reqs)} verifier attempts made; invalid verdict declarations were accepted early: {[r.get('label') for r in reqs]}; cases={[c[0] for c in cases]}",
        )
        self.assertTrue(all(r["last_error"] for r in reqs[1:]), "every retry must carry the previous verdict validation error")
        attempts = helpers.node_of(snap, "verify")["attempts"]
        self.assertEqual(len(attempts), len(steps))
        self.assertTrue(all(a["status"] == "failed" for a in attempts[:-1]), f"invalid verdict attempts must fail: {[a.get('status') for a in attempts]}")
        self.assertEqual(attempts[-1]["status"], "completed")
        claim = snap["claims"][0]
        self.assertEqual(claim["status"], "supported", "no invalid verdict attempt may change claim state")
        self.assertEqual(claim.get("verdicts"), [])
        self.assertEqual(len(self.env.requests("recover")), 0, "all invalid verdict outputs should be retried; valid final output completes normally")
        types = [e["type"] for e in self.env.events(run_id, limit=5000).json()["events"]]
        self.assertNotIn("claim.verified", types)


class ConflictTests(SharedEnvCase):
    def test_conflict_detection_ignores_rejected_and_identical_text(self):
        name = self.uniq("conflicts")
        wf_nodes = [
            agent("propose", next={"done": "reader1"}, capabilities=["mcp:test/*"]),
            agent("reader1", next={"done": "verify"}),
            agent("verify", next={"done": "reader2"}, verify_claims=True),
            agent("reader2", next={"done": "finish"}),
            end("finish"),
        ]
        self.env.save_workflow_ok(wf(name, wf_nodes, entry="propose"))
        claims = [
            {"id": "c-a", "key": "root_cause", "kind": "finding", "text": "CONFLICT-A: root cause is the RXNE interrupt during DMA", "evidence": [{"artifact_id": art(), "quote": QUOTE_EXACT}]},
            {"id": "c-b", "key": "root_cause", "kind": "finding", "text": "CONFLICT-B: root cause is a baud rate mismatch", "evidence": [{"artifact_id": art(), "quote": QUOTE_EXACT}]},
            {"id": "c-same-a", "key": "same_key", "kind": "finding", "text": "SAME-TEXT claim under one key", "evidence": [{"artifact_id": art(), "quote": QUOTE_EXACT}]},
            {"id": "c-same-b", "key": "same_key", "kind": "finding", "text": "SAME-TEXT   claim\nunder one key", "evidence": [{"artifact_id": art(), "quote": QUOTE_EXACT}]},
            {"id": "c-hyp", "key": "unique_key", "kind": "hypothesis", "text": "HYP: unrelated hypothesis"},
        ]
        self.fresh(
            {
                "nodes": {
                    "propose": {"steps": [dict(resp("done", summary="proposed conflicting claims", claims=claims), pre_calls=[read_pre()])]},
                    "reader1": {"steps": [resp("done", summary="saw conflict")]},
                    "verify": {"steps": [resp("done", summary="resolved conflict", claim_verdicts=[{"claim_id": cid("root_cause", text_contains="CONFLICT-B"), "verdict": "rejected", "reason": "log shows DMA/RXNE, not baud rate"}])]},
                    "reader2": {"steps": [resp("done", summary="conflict resolved")]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)
        by_local = {c.get("local_id"): c for c in snap["claims"]}
        a_id, b_id = by_local["c-a"]["id"], by_local["c-b"]["id"]
        pair = sorted([a_id, b_id])

        r1 = self.env.requests("reader1")[0]
        f1 = r1["context"]["facts"]
        self.assertEqual(f1["conflicts"], [pair], f"only same-key different-text claims conflict: {f1['conflicts']!r}")
        self.assertEqual(f1["verified"], [])
        self.assertEqual(by_local["c-a"]["conflicts_with"], [b_id], "both conflicting claims must list each other")
        self.assertEqual(by_local["c-b"]["conflicts_with"], [a_id])
        self.assertEqual(by_local["c-same-a"]["conflicts_with"], [], "whitespace-normalized identical text is not a conflict")
        self.assertEqual(by_local["c-same-b"]["conflicts_with"], [])
        self.assertIn("声明冲突", r1["user_prompt"])
        self.assertIn(a_id, r1["user_prompt"])
        self.assertIn(b_id, r1["user_prompt"])
        self.assertIn("CONFLICT-B", r1["user_prompt"], "both conflicting texts must be shown to downstream agents")
        self.assertEqual(r1["context"]["manifest"]["fact_counts"].get("conflicts"), 1, f"manifest must count conflicts: {r1['context']['manifest']['fact_counts']!r}")

        r2 = self.env.requests("reader2")[0]
        f2 = r2["context"]["facts"]
        self.assertEqual(f2["conflicts"], [], "rejecting one side must resolve the conflict")
        self.assertEqual({c["id"] for c in f2["rejected"]}, {b_id}, "the rejected claim must be in the rejected section")
        self.assertIn("（无冲突）", r2["user_prompt"], "prompt must say the conflict is resolved")
        for c in f2["supported_unverified"]:
            self.assertEqual(c.get("conflicts_with"), [], f"resolved claims must not keep stale conflicts_with: {c!r}")

        evs = self.env.events(run_id, limit=5000).json()["events"]
        conflict_events = [e for e in evs if e["type"] == "claim.conflict"]
        self.assertTrue(conflict_events, "conflict detection must emit claim.conflict events")
        blob = json.dumps(conflict_events, ensure_ascii=False)
        self.assertIn(a_id, blob)
        self.assertIn(b_id, blob)

        result = snap["run"]["result"]
        self.assertEqual(result["verified_claims"], [])
        self.assertEqual(lids(result["rejected_claims"]), {"c-b"})
        self.assertEqual(lids(result["unverified_claims"]), {"c-a", "c-same-a", "c-same-b", "c-hyp"})


class VerdictPermissionSelfCheck(SharedEnvCase):
    """Sanity check that a verifier node cannot verify claims produced by its *own*
    node in the same attempt (claims + verdicts in one envelope).  The provider cannot
    know its own new global claim id, so the contract's self-verification threat is
    the loop/revisit case exercised above.  Here we assert a self-referencing local id
    does not accidentally resolve."""

    def test_verdict_for_local_id_does_not_resolve_to_new_claim(self):
        name = self.uniq("self-same-envelope")
        spec = wf(
            name,
            [
                agent("verify", next={"done": "finish", "error": "recover"}, verify_claims=True, max_attempts=1, backoff_s=0, timeout_s=10, capabilities=["mcp:test/*"]),
                agent("recover", next={"done": "finish"}),
                end("finish"),
            ],
            entry="verify",
        )
        self.env.save_workflow_ok(spec)
        self.fresh(
            {
                "nodes": {
                    "verify": {
                        "steps": [
                            dict(
                                resp(
                                    "done",
                                    summary="tried to verify a local claim id in the same envelope",
                                    claims=[{"id": "local-c1", "key": "k", "kind": "hypothesis", "text": "own claim"}],
                                    claim_verdicts=[{"claim_id": "local-c1", "verdict": "verified", "reason": "self"}],
                                ),
                                pre_calls=[read_pre()],
                            )
                        ]
                    },
                    "recover": {"steps": [resp("done", summary="recovered", data={"recovered": True})]},
                }
            }
        )
        run_id = self.env.start_run(name)
        snap = self.env.wait_completed(run_id, timeout=20)
        self.assertEqual(len(self.env.requests("recover")), 1, "verdict for an unresolvable local claim id must fail the attempt")
        self.assertEqual(snap["claims"], [], "failed attempt claims must not be booked")
        self.assertEqual(snap["run"]["result"]["verified_claims"], [])
        self.assertEqual(snap["run"]["result"]["data"], {"recovered": True})


if __name__ == "__main__":
    unittest.main()
