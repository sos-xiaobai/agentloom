#!/usr/bin/env python3
"""Offline self-check for the firmware example (no HTTP server / engine needed).

This is a **development aid** (not part of the runtime).  It drives
``FirmwareMockProvider`` through the real MCP tool handlers and the real
``agentloom.context`` evidence helpers, simulating the engine loop for the
``firmware-defect-triage`` scenarios (normal / stuck+guidance / steer) and
``minimal-review``.  Use it to catch broken anchors / quotes / verdict logic
before running the full server.

Run from the repository root::

    python examples/firmware/tools/selfcheck.py

It prints a short summary and exits non-zero on the first failed assertion.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sys
import threading
from pathlib import Path

os.environ.setdefault("AGENTLOOM_MOCK_FAST", "1")  # skip the 1.5 s steer delay here

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import yaml  # noqa: E402

from agentloom.capabilities import SkillRegistry, capability_allowed  # noqa: E402
from agentloom.context import (  # noqa: E402
    apply_verdicts,
    build_context,
    make_claim,
    validate_claim_declarations,
    validate_claim_verdicts,
    verify_evidence_items,
)
from agentloom.json_schema import validate_instance  # noqa: E402
from examples.firmware import mcp_server as fw_mcp  # noqa: E402
from examples.firmware.mock_provider import FirmwareMockProvider  # noqa: E402

FIXTURE = REPO / "examples" / "firmware"
WORKFLOW_FILE = REPO / "workflows" / "firmware-defect-triage.workflow.yaml"
MINIMAL_FILE = REPO / "workflows" / "minimal-review.workflow.yaml"


@dataclasses.dataclass
class Request:
    run_id: str
    workflow: str
    workflow_version: int
    node: dict
    attempt: int
    visit: int
    inputs: dict
    state: dict
    context: dict
    system_prompt: str
    user_prompt: str
    tools: list
    output_schema: dict | None
    guidance: list
    cancel_event: threading.Event
    deadline_monotonic: float | None
    call_capability: object
    emit: object
    last_error: str | None = None
    prior_tool_results: list = dataclasses.field(default_factory=list)


class Sim:
    """Tiny engine simulator built on the real context/claim helpers."""

    def __init__(self, workflow_file: Path, scenario: str | None = None) -> None:
        self.spec = yaml.safe_load(workflow_file.read_text(encoding="utf-8"))
        self.workflow_name = self.spec["name"]
        self.nodes = {n["id"]: n for n in self.spec["nodes"]}
        self.policy = self.spec.get("policy") or {}
        self.provider = FirmwareMockProvider()
        self.registry = SkillRegistry(str(REPO / "skills"))
        self.catalog = self.registry.list_skills()
        self.run_id = f"run_selfcheck_{scenario or 'normal'}"

        defaults = {k: v.get("default") for k, v in (self.spec.get("inputs") or {}).items() if "default" in v}
        self.inputs = dict(defaults)
        if scenario is not None:
            self.inputs["scenario"] = scenario
        self.state = dict(self.spec.get("state") or {})
        if scenario is not None:
            self.state["scenario"] = scenario

        self.claims: list[dict] = []
        self.contents: dict[str, str] = {}
        self.artifacts_meta: dict[str, dict] = {}
        self.artifact_order: list[str] = []
        self.visits: dict[str, int] = {nid: 0 for nid in self.nodes}
        self.agent_calls = 0
        self.steps = 0
        self.guidance: list[dict] = []
        self.open_questions: list[str] = []
        self.decisions: list[dict] = []
        self.usage = {"input_tokens": 0, "output_tokens": 0}
        self._seq_art = 0
        self._seq_claim = 0
        self._seq_att = 0
        self._seq_gd = 0
        self._seq_dec = 0
        self._seq_ev = 0

    # ---- infrastructure -------------------------------------------------
    def _new_art(self, art: dict, origin: str = "tool") -> dict:
        aid = f"art_{self._seq_art:012x}"
        self._seq_art += 1
        content = art.get("content", "")
        meta = {
            "id": aid,
            "kind": art.get("kind", "note"),
            "title": art.get("title", ""),
            "media_type": art.get("media_type", "text/plain"),
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "size": len(content.encode("utf-8")),
            "origin_node": origin,
            "origin_attempt_id": "att_sim",
            "created_at": "2026-11-19T00:00:00Z",
            "preview": content[:200],
        }
        self.contents[aid] = content
        self.artifacts_meta[aid] = meta
        self.artifact_order.append(aid)
        return meta

    def _make_cc(self, node_id: str):
        node = self.nodes[node_id]
        allowed = node.get("capabilities") or []

        def call_capability(cap: str, args: dict) -> dict:
            if not capability_allowed(cap, allowed):
                raise RuntimeError(f"capability {cap} 不在节点 {node_id} 的 capabilities 白名单内")
            server, _, tool = cap.partition(":")[2].partition("/")
            assert server == "firmware", cap
            structured = fw_mcp.TOOL_HANDLERS[tool](dict(args or {}))
            metas = [self._new_art(a, origin=f"{node_id}:tool") for a in structured.get("artifacts") or []]
            return {
                "capability": cap,
                "outcome": structured.get("outcome", "done"),
                "summary": structured.get("summary", ""),
                "data": structured.get("data"),
                "artifacts": metas,
                "is_error": False,
            }

        return call_capability

    def _skills_for(self, node: dict):
        wanted = node.get("skills") or []
        names = [s["name"] for s in self.catalog] if wanted == "*" or "*" in wanted else wanted
        loaded = []
        for name in names:
            skill = self.registry.get_skill(name)
            if skill:
                loaded.append(skill)
        return loaded

    def _make_context(self, node: dict, visit: int, attempt: int):
        facts_claims = [json.loads(json.dumps(c)) for c in self.claims]
        arts = []
        for aid in self.artifact_order:
            meta = dict(self.artifacts_meta[aid])
            meta["content"] = self.contents[aid]
            arts.append(meta)
        tools = []
        for t in fw_mcp.TOOLS:
            cap = f"mcp:firmware/{t['name']}"
            if capability_allowed(cap, node.get("capabilities") or []):
                tools.append(
                    {
                        "capability_id": cap,
                        "name": t["name"],
                        "description": t["description"],
                        "input_schema": t["inputSchema"],
                    }
                )
        built = build_context(
            run_id=self.run_id,
            workflow={k: self.spec.get(k) for k in ("name", "version", "title", "description", "tags")},
            node=node,
            inputs=self.inputs,
            state=self.state,
            visit=visit,
            attempt=attempt,
            claims=facts_claims,
            artifacts=arts,
            open_questions=list(self.open_questions),
            guidance=list(self.guidance),
            decisions=list(self.decisions),
            skills_catalog=self.catalog,
            skills_loaded=self._skills_for(node),
            tools=tools,
            context_artifact_chars=int(node.get("context_artifact_chars", 500)),
            context_budget_tokens=int(self.policy.get("context_budget_tokens", 8000)),
        )
        return built, tools

    # ---- run one agent node --------------------------------------------
    def run_agent(self, node_id: str) -> tuple[str, dict]:
        node = self.nodes[node_id]
        assert node["type"] == "agent", node_id
        self.visits[node_id] = self.visits.get(node_id, 0) + 1
        visit = self.visits[node_id]
        self.agent_calls += 1
        self.steps += 1
        self._seq_att += 1
        attempt_id = f"att_{self._seq_att:04x}"
        built, tools = self._make_context(node, visit, 1)
        cc = self._make_cc(node_id)

        def emit(message, payload=None):
            pass

        request = Request(
            run_id=self.run_id,
            workflow=self.workflow_name,
            workflow_version=int(self.spec.get("version", 1)),
            node=node,
            attempt=1,
            visit=visit,
            inputs=dict(self.inputs),
            state=json.loads(json.dumps(self.state)),
            context=built["context"],
            system_prompt=built["system_prompt"],
            user_prompt=built["user_prompt"],
            tools=tools,
            output_schema=node.get("output_schema"),
            guidance=list(self.guidance),
            cancel_event=threading.Event(),
            deadline_monotonic=None,
            call_capability=cc,
            emit=emit,
        )
        result = self.provider.complete(request)
        if not isinstance(result, dict):
            raise AssertionError("provider must return a dict envelope")
        outcome = result.get("outcome") or "done"
        data = result.get("data")
        schema = node.get("output_schema")
        if schema is not None:
            errs = validate_instance(data, schema)
            if errs:
                raise AssertionError(f"[{node_id}] output_schema 不符：{errs[:4]} data={data!r}")

        # ---- claims declaration -> evidence -> ledger ----
        raw_claims = result.get("claims") or []
        normalized, errs = validate_claim_declarations(raw_claims)
        if errs:
            raise AssertionError(f"[{node_id}] claims 声明非法：{errs[:4]}")
        new_ids = []
        for fields in normalized:
            evidence_states = verify_evidence_items(fields["evidence"], self.artifacts_meta, self.contents)
            bad = [e for e in evidence_states if e["state"] not in ("grounded", "unchecked")]
            if bad:
                raise AssertionError(f"[{node_id}] evidence 未 grounded：{bad}")
            self._seq_claim += 1
            claim = make_claim(
                fields,
                claim_id=f"clm_{self._seq_claim:08x}",
                author_node=node_id,
                author_attempt_id=attempt_id,
                created_at="2026-11-19T00:00:00Z",
                evidence_states=evidence_states,
            )
            self.claims.append(claim)
            new_ids.append(claim["id"])

        # ---- verdicts ----
        raw_verdicts = result.get("claim_verdicts") or []
        if raw_verdicts:
            normalized_v, verrs = validate_claim_verdicts(
                raw_verdicts,
                claims=self.claims,
                node_id=node_id,
                attempt_id=attempt_id,
                verify_claims=bool(node.get("verify_claims")),
            )
            if verrs:
                raise AssertionError(f"[{node_id}] verdict 非法：{verrs[:4]}")
            applied, _events, _changed = apply_verdicts(
                self.claims,
                normalized_v,
                node_id=node_id,
                attempt_id=attempt_id,
                created_at="2026-11-19T00:00:00Z",
            )
            downgraded = [a for a in applied if a.get("downgraded")]
            if downgraded:
                raise AssertionError(f"[{node_id}] 存在被引擎降级的 verified 请求：{downgraded}")
        for _ in new_ids:
            pass

        # ---- artifacts produced by the provider ----
        for art in result.get("artifacts") or []:
            self._new_art(art, origin=node_id)

        # ---- state / open questions / usage ----
        for key, value in (result.get("state_patch") or {}).items():
            if str(key).startswith("_"):
                raise AssertionError(f"[{node_id}] state_patch 不得写保留键 {key}")
            if value is None:
                self.state.pop(key, None)
            else:
                self.state[key] = value
        for q in result.get("open_questions") or []:
            if q not in self.open_questions:
                self.open_questions.append(q)
        usage = result.get("usage") or {}
        self.usage["input_tokens"] += int(usage.get("input_tokens", 0) or 0)
        self.usage["output_tokens"] += int(usage.get("output_tokens", 0) or 0)
        return outcome, result

    # ---- tool node (extract_timeline) -----------------------------------
    def run_tool(self, node_id: str) -> str:
        node = self.nodes[node_id]
        assert node["type"] == "tool"
        self.visits[node_id] = self.visits.get(node_id, 0) + 1
        self.steps += 1
        cap = node["capability"]
        assert capability_allowed(cap, [cap])
        _, _, tool = cap.partition(":")[2].partition("/")
        from agentloom.spec import render_value

        args = render_value(node.get("arguments") or {}, {"inputs": self.inputs, "state": self.state, "run_id": self.run_id, "visit": 1, "attempt": 1})
        structured = fw_mcp.TOOL_HANDLERS[tool](args)
        for art in structured.get("artifacts") or []:
            self._new_art(art, origin=node_id)
        if node.get("output_schema") is not None:
            errs = validate_instance(structured.get("data"), node["output_schema"])
            if errs:
                raise AssertionError(f"[{node_id}] tool data schema 不符：{errs[:3]}")
        return "done"

    # ---- control actions -------------------------------------------------
    def steer(self, message: str, author: str = "developer") -> None:
        self._seq_gd += 1
        self.guidance.append(
            {"id": f"gd_{self._seq_gd:04x}", "message": message, "author": author, "created_at": "2026-11-19T00:00:01Z", "kind": "steer"}
        )

    def decide(self, node_id: str, decision: str, comment: str = "") -> None:
        self._seq_dec += 1
        self.decisions.append(
            {"id": f"dec_{self._seq_dec:04x}", "node_id": node_id, "decision": decision, "comment": comment, "created_at": "2026-11-19T00:00:02Z"}
        )

    # ---- conveniences ----------------------------------------------------
    def claims_by(self, **filters):
        out = []
        for c in self.claims:
            if all(c.get(k) == v for k, v in filters.items()):
                out.append(c)
        return out

    def verified_keys(self):
        return sorted({c.get("key") for c in self.claims if c.get("status") == "verified"})


# ---------------------------------------------------------------------------
# scenario flows
# ---------------------------------------------------------------------------


def check_workflow(spec: dict) -> None:
    from agentloom.spec import validate_workflow

    res = validate_workflow(spec)
    if not res.get("valid"):
        raise AssertionError(f"workflow 校验失败：{res.get('errors')}")
    print(f"  workflow valid: {spec['name']} v{spec.get('version')} ({len(spec['nodes'])} nodes)")


def run_firmware(scenario: str = "normal") -> Sim:
    spec = yaml.safe_load(WORKFLOW_FILE.read_text(encoding="utf-8"))
    sim = Sim(WORKFLOW_FILE, scenario=scenario)
    print(f"\n=== firmware-defect-triage scenario={scenario} ===")
    out, _ = sim.run_agent("intake")
    assert out == "done", out
    assert sim.run_tool("extract_timeline") == "done"
    out, _ = sim.run_agent("code_scan")
    assert out == "done", out
    out, _ = sim.run_agent("log_scan")
    assert out == "done", out
    # join has no provider call; synthesize is the next agent node

    if scenario == "normal":
        for round_no in range(1, 6):
            out_s, res_s = sim.run_agent("synthesize")
            assert out_s == "done", out_s
            out_v, res_v = sim.run_agent("verify_claims")
            print(f"  loop {round_no}: synthesize={out_s} verify={out_v} data.round={res_v['data']['round']}")
            if out_v == "verified":
                break
            assert out_v == "needs_rework", out_v
        else:
            raise AssertionError("normal 场景未在 5 轮内通过")
        assert res_s["data"]["rework"] is True
        assert res_v["data"]["root_cause_verified"] is True
        assert sim.visits["synthesize"] >= 2, sim.visits
        assert sim.visits["verify_claims"] >= 2, sim.visits
    elif scenario == "stuck":
        blocked_at = None
        for round_no in range(1, 8):
            if sim.visits["synthesize"] >= 3:
                blocked_at = "synth_visits_limit(3)"
                break
            out_s, _ = sim.run_agent("synthesize")
            assert out_s == "done", out_s
            out_v, res_v = sim.run_agent("verify_claims")
            print(f"  guard loop {round_no}: synthesize={out_s} verify={out_v} round={res_v['data']['round']} visits[verify]={sim.visits['verify_claims']}")
            assert out_v == "needs_rework", out_v
        assert blocked_at, "stuck 场景应在 synthesize 第 4 次访问前被 max_visits 拦下"
        print(f"  -> would block (loop_limit_exceeded): {blocked_at}; guidance + retry")
        assert sim.claims_by(key="root_cause", status="rejected"), "stuck 应先产生 rejected root_cause"
        sim.steer("优先检查 DMA 完成中断与 UART ISR 的优先级，并核对 ORE 清除时序。")
        out_s, res_s = sim.run_agent("synthesize")
        assert out_s == "done" and res_s["data"]["guidance_applied"] is True, res_s["data"]
        assert res_s["data"]["rework"] is True
        out_v, res_v = sim.run_agent("verify_claims")
        assert out_v == "verified", (out_v, res_v["data"])
        print(f"  after guidance+retry: synthesize visit={sim.visits['synthesize']} verify={out_v} round={res_v['data']['round']}")
    elif scenario == "steer":
        out_s, _ = sim.run_agent("synthesize")
        assert out_s == "done"
        out_v, res_v = sim.run_agent("verify_claims")
        assert out_v == "needs_rework", out_v
        sim.steer("优先检查 DMA 完成中断与 UART ISR 的优先级，并核对 ORE 清除时序。")
        out_s, res_s = sim.run_agent("synthesize")
        assert res_s["data"]["guidance_applied"] is True, res_s["data"]
        out_v, res_v = sim.run_agent("verify_claims")
        assert out_v == "verified", (out_v, res_v["data"])
        print(f"  steer applied at synthesize visit={sim.visits['synthesize']} -> verify={out_v}")
    else:
        raise AssertionError(scenario)

    # ---- gate: approve -> report ----
    assert any(c.get("key") == "root_cause" and c.get("status") == "verified" for c in sim.claims)
    sim.decide("review_gate", "approve", "证据链与日志时间线一致，批准生成报告。")
    out, res = sim.run_agent("report")
    assert out == "done", out
    md = res["data"]["report_markdown"]
    assert len(md) >= 200
    # Keep the generated report compact and readable.  (The runtime keeps
    # run.result.data untruncated; snapshot Attempt.data truncates strings at
    # 4000 chars, so full report text is read from result.data / the report
    # artifact.  This <15000 guard is a quality constraint of the demo.)
    assert len(md) < 15000, f"report too long for the demo template: {len(md)} chars"
    verified = [c for c in sim.claims if c.get("status") == "verified"]
    rejected = [c for c in sim.claims if c.get("status") == "rejected"]
    assert len(verified) >= 2, len(verified)
    assert len(rejected) >= 1, len(rejected)
    assert any(c.get("key") == "root_cause" and c.get("status") == "verified" for c in verified)
    assert not any(c.get("key") == "root_cause" and c.get("status") == "verified" and "FIFO 深度不足" in c.get("text", "") for c in verified)
    # every verified claim's id appears in the report; the rejected wrong root is only in the excluded section
    for c in verified:
        assert c["id"] in md, f"report 未引用已验证 claim {c['id']}"
    assert "已排除的假设" in md and "修复建议" in md and "残余风险" in md
    verdicts = [(c.get("key"), c.get("status"), c.get("text", "")[:40]) for c in sim.claims]
    print(f"  report: {len(md)} chars; verified={len(verified)} rejected={len(rejected)}")
    print(f"  verified keys: {sim.verified_keys()}")
    for key, status, text in verdicts:
        if key in ("root_cause", "fifo_depth"):
            print(f"    {key:<12} {status:<9} {text}…")
    print(f"  usage estimate: input={sim.usage['input_tokens']} output={sim.usage['output_tokens']} total={sum(sim.usage.values())}")
    return sim


def run_minimal() -> None:
    spec = yaml.safe_load(MINIMAL_FILE.read_text(encoding="utf-8"))
    sim = Sim(MINIMAL_FILE, scenario=None)
    print("\n=== minimal-review ===")
    out, res = sim.run_agent("review")
    assert out == "needs_rework", out
    assert res["data"]["issues"], res["data"]
    out, _ = sim.run_agent("revise")
    assert out == "done", out
    out, res = sim.run_agent("review")
    assert out == "approved", (out, res["data"])
    assert sim.state.get("draft_revised") is True
    sim.decide("review_gate", "approve", "接受修订稿。")
    print(f"  review -> revise -> review(approved); state.draft_revised={sim.state.get('draft_revised')}; expected next: human_gate -> done")
    print(f"  visits: review={sim.visits['review']} revise={sim.visits['revise']}")


def main() -> int:
    print("firmware fixture self-check (offline; real MCP handlers + real context helpers)")
    for f in (WORKFLOW_FILE, MINIMAL_FILE):
        spec = yaml.safe_load(f.read_text(encoding="utf-8"))
        check_workflow(spec)
    for scenario in ("normal", "stuck", "steer"):
        run_firmware(scenario)
    run_minimal()
    print("\nALL SELF-CHECKS PASSED")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"\nSELF-CHECK FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
