"""Acceptance: demo scenarios (`scripts/run_demo.py`) and real-browser UI UAT.

Part 1 runs the real demo driver for all 5 scenarios and checks the resulting
metrics/evidence (resolved with a real loop, blocked-at-gate, stuck→retry,
queue-steer, minimal).
Part 2 drives the Web console in headless Chrome over CDP (independent of
ui-dev's capture_ui.py): real API data load, run list, graph, ledger, node
inspector, gate approval with comment, queue steer, new-run form, and
pause/resume/cancel.  Screenshots are written to docs/assets/verification/.

The UI part needs the system Chrome/Edge and the `websockets` package (already
present in the environment; not added to requirements.txt).  If unavailable the
test is skipped and the report says so.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

import yaml

import helpers
from helpers import AcceptanceCase, agent, end, wf

ROOT = helpers.ROOT
VERIFY_ASSETS = ROOT / "docs" / "assets" / "verification"

CHROME_CANDIDATES = [
    os.environ.get("CHROME_PATH", ""),
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def find_chrome():
    for c in CHROME_CANDIDATES:
        if c and Path(c).is_file():
            return c
    return None


def resp(outcome="done", **extra):
    body = {"outcome": outcome}
    body.update(extra)
    return {"action": "respond", "response": body}


class DemoScenarioTests(AcceptanceCase):
    """scripts/run_demo.py --scenario all --json: 5 scenarios, each with its own checks."""

    def test_run_demo_all_five_scenarios(self):
        proc = subprocess.run(
            [helpers.PYTHON, str(ROOT / "scripts" / "run_demo.py"), "--scenario", "all", "--json", "--timeout", "90"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=240,
        )
        self.assertEqual(proc.returncode, 0, f"run_demo failed: rc={proc.returncode}\n--- stdout tail ---\n{proc.stdout[-1500:]}\n--- stderr tail ---\n{proc.stderr[-2500:]}")
        data = json.loads(proc.stdout)
        self.assertTrue(data.get("ok"), f"run_demo ok=false: {data.get('ok')}")
        scenarios = {s["scenario"]: s for s in data.get("scenarios", [])}
        self.assertEqual(set(scenarios), {"resolved", "blocked-at-gate", "stuck-then-guide", "steer", "minimal"}, f"scenario set: {sorted(scenarios)}")
        for name, s in scenarios.items():
            with self.subTest(scenario=name):
                self.assertTrue(s.get("ok"), f"scenario {name} reported ok=false: {json.dumps(s, ensure_ascii=False)[:800]}")
                checks = s.get("checks") or []
                self.assertTrue(checks, f"scenario {name} should report its own assertions")
                failed = [c for c in checks if not c.get("ok", True)]
                self.assertFalse(failed, f"scenario {name} has failed checks: {failed[:3]}")

        # resolved: real loop (synthesize/verify visited 2x), root cause correct & verified, report generated
        resolved = scenarios["resolved"]
        self.assertEqual(resolved["status"], "completed")
        m = resolved["metrics"]
        self.assertEqual(m["synthesize_visits"], 2, f"resolved scenario must actually loop: {m}")
        self.assertEqual(m["verify_visits"], 2, f"verifier must be visited twice (reject then verify): {m}")
        self.assertEqual(m["verified"], 9, f"verified claim count: {m}")
        self.assertEqual(m["rejected"], 2, f"rejected claim count: {m}")
        self.assertEqual(m["supported_unverified"], 0, "every surviving supported claim should have been verified")
        self.assertGreaterEqual(m["agent_calls"], 8)
        self.assertGreaterEqual(m["tool_calls"], 20)
        self.assertGreaterEqual(m["events"], 100, f"event count: {m}")
        self.assertGreater(m["tokens"], 50000, f"token usage: {m}")
        self.assertIn("root_cause", resolved.get("verified_keys") or [], f"root_cause must be verified: {resolved.get('verified_keys')}")
        self.assertNotIn("fifo_refuted", [k for k in (resolved.get("rejected_keys") or [])], "sanity")
        report = resolved.get("report")
        self.assertTrue(report, "resolved scenario must generate the final report")
        self.assertEqual(report.get("artifact_id", "")[:4], "art_", f"report should reference a persisted artifact: {report!r}")
        self.assertGreater(report.get("chars", 0), 3000, f"report artifact seems too small: {report!r}")
        self.assertGreaterEqual(report.get("chars", 0), 5000, f"full report length: {report!r} (docs quote ~14597)")
        gate = resolved.get("gate") or {}
        self.assertTrue(gate.get("approved"), f"resolved scenario should auto-approve the gate: {gate}")

        # blocked-at-gate: stops at the human gate, has options and prompt
        blocked = scenarios["blocked-at-gate"]
        self.assertEqual(blocked["status"], "blocked")
        bg = blocked.get("gate") or {}
        self.assertFalse(bg.get("approved"))
        self.assertTrue(bg.get("blocker_id"), f"gate blocker id missing: {bg}")
        self.assertEqual([o.get("id") for o in bg.get("options") or []], ["approve", "reject"], f"gate options: {bg.get('options')}")
        self.assertGreater(bg.get("prompt_chars", 0), 100, "gate prompt should be rendered and non-trivial")
        self.assertEqual(blocked["metrics"]["supported_unverified"], 0)

        # stuck-then-guide: starts blocked by a loop guard, /retry + guidance recovers, eventually verified
        stuck = scenarios["stuck-then-guide"]
        self.assertEqual(stuck["status"], "completed")
        blk = stuck.get("blocker") or {}
        self.assertIn(blk.get("kind"), ("loop_limit_exceeded", "no_progress"), f"stuck blocker kind: {blk.get('kind')!r}")
        self.assertEqual(blk.get("node_id"), "synthesize", f"stuck blocker node: {blk!r}")
        self.assertEqual(stuck["metrics"]["synthesize_visits"], 4, f"guidance should lead to a 4th synthesize visit: {stuck['metrics']}")
        self.assertIn("root_cause", stuck.get("verified_keys") or [])
        self.assertTrue(stuck.get("guidance"), "stuck scenario must record the guidance used to recover")

        # steer: queue-mode steer during an in-flight node, pause/resume, recovered
        steer = scenarios["steer"]
        self.assertEqual(steer["status"], "completed")
        self.assertTrue(steer.get("steer"), f"steer scenario should report its steer interaction: {steer.get('steer')!r}")
        self.assertIn("root_cause", steer.get("verified_keys") or [])

        # minimal tutorial workflow: needs_rework loop then approved at gate
        minimal = scenarios["minimal"]
        self.assertEqual(minimal["status"], "completed")
        mm = minimal["metrics"]
        self.assertEqual(mm["review_visits"], 2, f"minimal review visits: {mm}")
        self.assertEqual(mm["revise_visits"], 1, f"minimal revise visits: {mm}")

        # persist the demo evidence summary for the report
        try:
            VERIFY_ASSETS.mkdir(parents=True, exist_ok=True)
            (VERIFY_ASSETS / "demo-all-summary.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass


class CDP:
    """Minimal Chrome DevTools Protocol client (websockets sync client)."""

    def __init__(self, ws_url: str):
        from websockets.sync.client import connect

        self._ws = connect(ws_url, max_size=80 * 1024 * 1024, open_timeout=15)
        self._next = 0
        self.events: list[dict] = []

    def call(self, method: str, params: dict | None = None, timeout: float = 20.0) -> dict:
        self._next += 1
        rid = self._next
        self._ws.send(json.dumps({"id": rid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise AssertionError(f"CDP call {method} timed out after {timeout}s")
            try:
                raw = self._ws.recv(timeout=remaining)
            except TimeoutError:
                raise AssertionError(f"CDP call {method} timed out after {timeout}s")
            msg = json.loads(raw)
            if msg.get("id") == rid:
                if "error" in msg:
                    raise AssertionError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {})
            self.events.append(msg)

    def eval(self, expression: str, timeout: float = 20.0):
        res = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True}, timeout=timeout)
        if res.get("exceptionDetails"):
            raise AssertionError(f"JS exception while evaluating {expression[:160]!r}: {json.dumps(res['exceptionDetails'], ensure_ascii=False)[:800]}")
        return res.get("result", {}).get("value")

    def wait_js(self, expression: str, timeout: float = 20.0, desc: str = "") -> object:
        deadline = time.time() + timeout
        last_exc = None
        while time.time() < deadline:
            try:
                val = self.eval(expression)
                if val:
                    return val
            except AssertionError as exc:
                last_exc = exc
            time.sleep(0.08)
        snippet = ""
        try:
            snippet = str(self.eval("(document.body && document.body.innerText || '').slice(0, 800)"))
        except Exception:
            pass
        raise AssertionError(f"UI wait timed out ({desc or expression[:100]}) after {timeout}s; last_exc={last_exc}; page text: {snippet!r}; console_errors={self.console_errors()[:3]}")

    def console_errors(self) -> list[str]:
        out = []
        for e in self.events:
            if e.get("method") == "Runtime.exceptionThrown":
                d = (e.get("params") or {}).get("exceptionDetails") or {}
                out.append("exception: " + str((d.get("exception") or {}).get("description") or d.get("text") or d)[:300])
            elif e.get("method") == "Runtime.consoleAPICalled" and (e.get("params") or {}).get("type") == "error":
                args = [str(a.get("value", a.get("description", ""))) for a in ((e.get("params") or {}).get("args") or [])]
                out.append("console.error: " + " ".join(args)[:300])
        return out

    def close(self):
        try:
            self._ws.close()
        except Exception:
            pass


class ChromeSession:
    def __init__(self, width: int = 1440, height: int = 900):
        chrome = find_chrome()
        if chrome is None:
            raise unittest.SkipTest("no Chrome/Edge found for UI UAT")
        self.profile = Path(tempfile.mkdtemp(prefix="agentloom-chrome-"))
        args = [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--mute-audio",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-default-apps",
            "--disable-component-update",
            "--remote-debugging-port=0",
            "--remote-allow-origins=*",
            f"--user-data-dir={self.profile}",
            f"--window-size={width},{height}",
            "about:blank",
        ]
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port_file = self.profile / "DevToolsActivePort"
        port = None
        deadline = time.time() + 25
        while time.time() < deadline:
            if port_file.exists():
                try:
                    port = int(port_file.read_text(encoding="utf-8").splitlines()[0].strip())
                    break
                except Exception:
                    pass
            if self.proc.poll() is not None:
                raise AssertionError(f"Chrome exited early (rc={self.proc.returncode})")
            time.sleep(0.05)
        if port is None:
            raise AssertionError("Chrome DevToolsActivePort did not appear")
        ws_url = None
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                if pages:
                    ws_url = pages[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
            time.sleep(0.1)
        if not ws_url:
            raise AssertionError("Chrome page target not found via /json/list")
        self.cdp = CDP(ws_url)
        self.cdp.call("Page.enable")
        self.cdp.call("Runtime.enable")
        self.cdp.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
        self.port = port

    def goto(self, url: str):
        self.cdp.call("Page.navigate", {"url": url})
        self.cdp.wait_js("document.readyState === 'complete'", timeout=25, desc="document ready")
        self.cdp.wait_js("!!document.querySelector('#runList')", timeout=15, desc="app shell rendered")

    def screenshot(self, path: Path):
        data = self.cdp.call("Page.captureScreenshot", {"format": "png", "fromSurface": True})["data"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(data))

    def close(self):
        try:
            self.cdp.close()
        except Exception:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=8)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        shutil.rmtree(self.profile, ignore_errors=True)


class UiUatTests(AcceptanceCase):
    def _click(self, chrome: ChromeSession, selector: str, timeout: float = 15.0):
        js = "(function(){var el=document.querySelector(%s); if(!el) return false; el.click(); return true;})()" % json.dumps(selector)
        chrome.cdp.wait_js(js, timeout=timeout, desc=f"click {selector}")

    def _set_value(self, chrome: ChromeSession, selector: str, value: str):
        script = (
            "(function(){var el=document.querySelector(%s); if(!el) return false;"
            "var proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
            "var d = Object.getOwnPropertyDescriptor(proto, 'value'); d.set.call(el, %s);"
            "el.dispatchEvent(new Event('input', {bubbles:true})); el.dispatchEvent(new Event('change', {bubbles:true}));"
            "return true;})()"
        ) % (json.dumps(selector), json.dumps(value))
        chrome.cdp.wait_js(script, timeout=10, desc=f"set {selector}")

    def _make_demo_env(self):
        """Temp server that loads the repo's real demo workflows, skills, mock provider and fixture MCP server."""
        env = self.make_env(mcp_servers=False)
        cfg = {
            "server": {"host": "127.0.0.1", "port": env.port},
            "data_dir": str(env.data_dir),
            "workflows_dir": str(ROOT / "workflows"),
            "skills_dir": str(ROOT / "skills"),
            "default_provider": "mock",
            "providers": {"mock": {"type": "module", "module": "examples.firmware.mock_provider", "class": "FirmwareMockProvider"}},
            "mcp_servers": {
                "firmware": {
                    "command": [helpers.PYTHON, str(ROOT / "examples" / "firmware" / "mcp_server.py")],
                    "cwd": str(ROOT),
                    "env": {},
                }
            },
        }
        env.config_path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
        env.start(timeout=40)
        return env

    def _run_demo_against(self, env, scenario: str) -> dict:
        proc = subprocess.run(
            [helpers.PYTHON, str(ROOT / "scripts" / "run_demo.py"), "--scenario", scenario, "--url", env.base_url, "--json", "--timeout", "75"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=200,
        )
        self.assertEqual(proc.returncode, 0, f"run_demo --url ({scenario}) failed: rc={proc.returncode}\nstdout={proc.stdout[-1200:]}\nstderr={proc.stderr[-1500:]}")
        data = json.loads(proc.stdout)
        self.assertTrue(data.get("ok"), f"run_demo --url scenario {scenario} ok=false: {json.dumps(data, ensure_ascii=False)[:500]}")
        return data

    # ------------------------------------------------------------------ demo UI
    def test_ui_real_demo_load_graph_ledger_gate_steer_approve_new_run(self):
        try:
            import websockets  # noqa: F401
        except Exception:
            self.skipTest("websockets package unavailable; UI CDP UAT skipped")
        if find_chrome() is None:
            self.skipTest("Chrome/Edge unavailable for UI UAT")

        env = self._make_demo_env()
        self.assertEqual(env.request("GET", "/api/v1/workflows").status, 200)
        wfs = {w["name"] for w in env.request("GET", "/api/v1/workflows").json()["workflows"]}
        self.assertIn("firmware-defect-triage", wfs, f"demo workflows not loaded: {wfs}")
        self.assertIn("minimal-review", wfs)

        resolved = self._run_demo_against(env, "resolved")
        resolved_run = resolved["scenarios"][0]["run_id"]
        blocked = self._run_demo_against(env, "blocked-at-gate")
        blocked_run = blocked["scenarios"][0]["run_id"]
        self.assertEqual(env.snapshot(resolved_run)["run"]["status"], "completed")
        blocked_snap = env.snapshot(blocked_run)
        self.assertEqual(blocked_snap["run"]["status"], "blocked")
        blocked_blk = helpers.blocker_of(blocked_snap, "human_gate")
        self.assertIsNotNone(blocked_blk)

        chrome = ChromeSession()
        self.addCleanup(chrome.close)
        cdp = chrome.cdp
        try:
            chrome.goto(env.base_url + "/")
            cdp.wait_js("document.querySelectorAll('.runcard[data-run-id]').length >= 2", timeout=20, desc="run list loaded from real API")
            cdp.wait_js("!document.querySelector('.runcard--skel')", timeout=10, desc="run list skeleton replaced")
            self.assertIsNone(cdp.eval("document.querySelector('#mockBadge') && !document.querySelector('#mockBadge').hidden ? true : null"), "console must NOT be in mock mode when loaded from the real server")
            run_cards = cdp.eval("Array.from(document.querySelectorAll('.runcard[data-run-id]')).map(function(e){return e.dataset.runId})")
            self.assertIn(resolved_run, run_cards, f"completed run missing from UI run list: {run_cards}")
            self.assertIn(blocked_run, run_cards, f"blocked run missing from UI run list: {run_cards}")

            # ---------- 1) completed run: graph, ledger, node inspector, screenshot ----------
            self._click(chrome, f'.runcard[data-run-id="{resolved_run}"]')
            cdp.wait_js(f"document.body.dataset.run === {json.dumps(resolved_run)} && document.body.dataset.ready === '1'", timeout=15, desc="completed run selected and rendered")
            cdp.wait_js("document.querySelector('#runStatusPill') && document.querySelector('#runStatusPill').innerText.includes('完成')", timeout=15, desc="completed run status rendered")
            cdp.wait_js("document.querySelectorAll('#graphNodes .gnode').length >= 8", timeout=20, desc="workflow graph nodes rendered")
            cdp.wait_js("document.querySelector('#ledgerBody') && document.querySelector('#ledgerBody').innerText.length > 50", timeout=15, desc="ledger rendered")
            cdp.wait_js("document.querySelector('#runStatusPill') && document.querySelector('#runStatusPill').innerText.trim().length > 0", timeout=15, desc="status pill text")
            status_txt = str(cdp.eval("(document.querySelector('#runStatusPill')||{}).innerText || ''")).strip()
            self.assertIn("完成", status_txt, f"completed run status text in UI: {status_txt!r}")
            graph_nodes = cdp.eval("Array.from(document.querySelectorAll('#graphNodes .gnode')).map(function(e){return e.dataset.nodeId})")
            for nid in ("intake", "synthesize", "verify_claims", "review_gate", "report", "finish"):
                self.assertIn(nid, graph_nodes, f"graph missing node {nid}: {graph_nodes}")
            ledger_txt = str(cdp.eval("document.querySelector('#ledgerBody').innerText"))
            self.assertIn("root_cause", ledger_txt, "ledger should show the verified root_cause claim")
            self.assertTrue(any(tok in ledger_txt for tok in ("已验证", "verified")), f"ledger should show verified status: {ledger_txt[:300]!r}")
            self.assertIn("fifo", ledger_txt.lower(), "ledger should also show rejected/unverified claims (fifo_refuted)")
            art_count = str(cdp.eval("(document.querySelector('#artifactCount')||{}).textContent || ''")).strip()
            self.assertNotIn(art_count, ("", "0"), f"artifact count should be > 0, got {art_count!r}")
            event_count = str(cdp.eval("(document.querySelector('#eventCount')||{}).textContent || ''")).strip()
            self.assertNotIn(event_count, ("", "0"), f"event count should be > 0, got {event_count!r}")
            cdp.wait_js("document.querySelector('#runStatusPill') && document.querySelector('#runStatusPill').innerText.trim().length > 0", timeout=10, desc="status pill")
            chrome.screenshot(VERIFY_ASSETS / "uat-completed.png")

            # node inspector: click the synthesize node in the graph
            self._click(chrome, '.gnode[data-node-id="synthesize"]')
            cdp.wait_js("document.querySelector('#inspectorBody') && document.querySelector('#inspectorBody').innerText.includes('synthesize')", timeout=15, desc="inspector shows synthesize node")
            insp = str(cdp.eval("document.querySelector('#inspectorBody').innerText"))
            self.assertTrue(any(tok in insp for tok in ("尝试", "attempt", "Instructions", "instructions", "上下文", "Context")), f"inspector content incomplete: {insp[:300]!r}")
            chrome.screenshot(VERIFY_ASSETS / "uat-inspector.png")

            # artifacts side tab
            self._click(chrome, '[data-sidetab="artifacts"]')
            cdp.wait_js("!!document.querySelector('#sideBody, #ledgerBody')", timeout=10, desc="artifacts tab")
            time.sleep(0.3)
            chrome.screenshot(VERIFY_ASSETS / "uat-artifacts.png")

            # ---------- 2) blocked run: gate card, options, prompt ----------
            self._click(chrome, f'.runcard[data-run-id="{blocked_run}"]')
            cdp.wait_js(f"document.body.dataset.run === {json.dumps(blocked_run)} && document.body.dataset.ready === '1'", timeout=15, desc="blocked run selected and rendered")
            cdp.wait_js("!!document.querySelector('.blocker--gate')", timeout=15, desc="human gate blocker card rendered")
            gate_txt = str(cdp.eval("document.querySelector('.blocker--gate').innerText"))
            self.assertTrue(len(gate_txt) > 80, f"gate card text too short: {gate_txt[:200]!r}")
            self.assertTrue(any(tok in gate_txt for tok in ("审阅", "批准", "证据", "审批")), f"gate prompt should be rendered: {gate_txt[:300]!r}")
            self.assertEqual(cdp.eval("document.querySelectorAll('.blocker--gate [data-decision-opt]').length"), 2, "gate should show 2 decision options")
            self.assertTrue(cdp.eval("!!document.querySelector('.blocker--gate [data-gate-comment]')"), "gate comment textarea missing")
            self.assertTrue(cdp.eval("!!document.querySelector('.blocker--gate [data-gate-submit]')"), "gate submit button missing")
            ui_blk_id = cdp.eval("document.querySelector('.blocker--gate').dataset.blockerId")
            self.assertEqual(ui_blk_id, blocked_blk["id"], "UI gate blocker id should match the API snapshot")
            chrome.screenshot(VERIFY_ASSETS / "uat-blocked-gate.png")

            # ---------- 3) queue steer from the UI (blocked run) ----------
            steer_msg = "UAT-STEER: 请优先引用 uart.log 的 ORE 时间线与 DMA 寄存器证据。"
            self._set_value(chrome, "#steerInput", steer_msg)
            cdp.wait_js("!document.querySelector('#steerSendBtn').disabled", timeout=10, desc="steer button enabled")
            self._click(chrome, "#steerSendBtn")
            def _steer_seen():
                s = env.snapshot(blocked_run)
                return any(g.get("message") == steer_msg for g in s.get("guidance", []))
            env.wait_for(_steer_seen, timeout=15, desc="steer guidance recorded via UI")
            cdp.wait_js("document.querySelector('#guidanceChip') && !document.querySelector('#guidanceChip').hidden", timeout=15, desc="guidance chip visible")
            chip_txt = str(cdp.eval("document.querySelector('#guidanceChip').innerText"))
            self.assertIn("已注入", chip_txt, f"guidance chip text: {chip_txt!r}")
            chrome.screenshot(VERIFY_ASSETS / "uat-steered.png")

            # ---------- 4) approve the gate with a comment from the UI ----------
            comment = "UAT 验证：证据链与日志一致，批准生成最终报告。"
            self._click(chrome, '.blocker--gate [data-decision-opt="approve"]')
            self._set_value(chrome, f'.blocker--gate [data-gate-comment="{blocked_blk["id"]}"]', comment)
            self._click(chrome, f'.blocker--gate [data-gate-submit="{blocked_blk["id"]}"]')
            final = env.wait_completed(blocked_run, timeout=40)
            self.assertEqual(final["run"]["status"], "completed", f"run did not complete after UI approval: {helpers.snapshot_summary(final)}")
            decisions = final.get("decisions") or []
            self.assertEqual(len(decisions), 1, f"decisions after UI approval: {decisions!r}")
            self.assertEqual(decisions[0].get("decision"), "approve")
            self.assertEqual(decisions[0].get("comment"), comment, "comment typed in UI must be recorded as decision.comment")
            self.assertTrue(final["run"]["result"].get("summary"), "completed run has no result summary")
            self.assertIn("root_cause", [c.get("key") for c in final["run"]["result"]["verified_claims"]], "verified root_cause should be present in final result")
            cdp.wait_js("!document.querySelector('.blocker--gate')", timeout=25, desc="gate card removed after approval")
            cdp.wait_js("document.body.innerText.includes('已完成')", timeout=25, desc="UI shows completed status")
            chrome.screenshot(VERIFY_ASSETS / "uat-approved.png")

            # ---------- 5) new-run modal with the minimal-review template ----------
            before_count = env.request("GET", "/api/v1/runs?workflow=minimal-review&limit=200").json().get("total", 0)
            self._click(chrome, "#newRunBtn")
            cdp.wait_js("!!document.querySelector('[data-wf-select=\"minimal-review\"]')", timeout=15, desc="new-run modal lists workflows")
            self._click(chrome, '[data-wf-select="minimal-review"]')
            # minimal-review declares a single optional input named `draft`
            cdp.wait_js("!!document.querySelector('[data-nr-field=\"draft\"]')", timeout=20, desc="new-run form shows draft field for minimal-review")
            bug_text = "UAT 新运行：请评审这段最小化的问题单并给出结论。"
            self._set_value(chrome, '[data-nr-field="draft"]', bug_text)
            self._click(chrome, "[data-newrun-submit]")
            def _new_run_created():
                r = env.request("GET", "/api/v1/runs?workflow=minimal-review&limit=200")
                return r.json() if r.status == 200 and r.json().get("total", 0) > before_count else None
            new_list = env.wait_for(_new_run_created, timeout=20, desc="new run created from the UI form")
            new_run = [r for r in new_list["runs"] if r["id"] != blocked_run][0]["id"]
            new_snap = env.wait_blocked(new_run, timeout=25)
            new_blk = helpers.blocker_of(new_snap, "human_gate")
            self.assertIsNotNone(new_blk, f"minimal-review run should stop at human gate: {helpers.snapshot_summary(new_snap)}")
            self.assertEqual(new_snap["run"]["inputs"].get("draft"), bug_text, "the draft typed in the form must become run.inputs.draft")
            cdp.wait_js(f"document.body.dataset.run === {json.dumps(new_run)} && document.body.dataset.ready === '1'", timeout=25, desc="UI selected and rendered the newly created run")
            cdp.wait_js("!!document.querySelector('.blocker--gate')", timeout=20, desc="new run gate card visible")
            chrome.screenshot(VERIFY_ASSETS / "uat-newrun.png")

            # ---------- console cleanliness ----------
            errs = cdp.console_errors()
            self.assertFalse(errs, f"browser console errors during UI UAT: {errs[:5]}")
            summary = {
                "base_url": env.base_url,
                "resolved_run": resolved_run,
                "blocked_run_before": blocked_run,
                "blocked_run_final_status": final["run"]["status"],
                "decision_comment": comment,
                "steer_message": steer_msg,
                "new_run": new_run,
                "new_run_inputs": new_snap["run"]["inputs"],
                "console_errors": errs,
                "screenshots": [
                    "docs/assets/verification/uat-completed.png",
                    "docs/assets/verification/uat-inspector.png",
                    "docs/assets/verification/uat-artifacts.png",
                    "docs/assets/verification/uat-blocked-gate.png",
                    "docs/assets/verification/uat-steered.png",
                    "docs/assets/verification/uat-approved.png",
                    "docs/assets/verification/uat-newrun.png",
                ],
            }
            VERIFY_ASSETS.mkdir(parents=True, exist_ok=True)
            (VERIFY_ASSETS / "ui-uat.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            chrome.close()

    # ------------------------------------------------- pause/resume/cancel UAT
    def test_ui_pause_resume_and_cancel_buttons(self):
        try:
            import websockets  # noqa: F401
        except Exception:
            self.skipTest("websockets package unavailable; UI CDP UAT skipped")
        if find_chrome() is None:
            self.skipTest("Chrome/Edge unavailable for UI UAT")

        env = self.make_env()
        env.start()
        name = "ui-slow"
        spec = wf(name, [agent("start", next={"done": "finish"}), end("finish")], entry="start")
        env.save_workflow_ok(spec)
        env.set_scenario(
            {
                "nodes": {
                    "start": {"default": {"action": "sleep", "seconds": 3.2, "response": {"outcome": "done", "summary": "slow start finished", "data": {"slow": True}}}},
                    "finish": {},
                }
            }
        )
        run1 = env.start_run(name)
        env.wait_for(lambda: len(env.requests("start")) == 1, timeout=10, desc="slow provider call started")

        chrome = ChromeSession()
        self.addCleanup(chrome.close)
        cdp = chrome.cdp
        try:
            chrome.goto(env.base_url + "/")
            cdp.wait_js("document.querySelectorAll('.runcard[data-run-id]').length >= 1", timeout=20, desc="run list loaded")
            self._click(chrome, f'.runcard[data-run-id="{run1}"]')
            cdp.wait_js(f"document.body.dataset.run === {json.dumps(run1)} && document.body.dataset.ready === '1'", timeout=15, desc="slow run selected and rendered")
            cdp.wait_js("document.querySelector('#pauseBtn') && !document.querySelector('#pauseBtn').disabled", timeout=15, desc="pause button enabled on running run")
            self._click(chrome, "#pauseBtn")
            paused = env.wait_status(run1, "paused", timeout=20)
            self.assertEqual(paused["run"]["status"], "paused")
            cdp.wait_js("document.body.innerText.includes('已暂停')", timeout=20, desc="UI shows paused status")
            cdp.wait_js("document.querySelector('#resumeBtn') && !document.querySelector('#resumeBtn').disabled", timeout=15, desc="resume button enabled on paused run")
            chrome.screenshot(VERIFY_ASSETS / "uat-paused.png")

            self._click(chrome, "#resumeBtn")
            completed = env.wait_completed(run1, timeout=25)
            self.assertEqual(completed["run"]["result"]["data"], {"slow": True})
            cdp.wait_js("document.body.innerText.includes('已完成')", timeout=25, desc="UI shows completed after resume")
            # completed run: controls are hidden or disabled (the UI hides pause/resume/cancel for terminal runs)
            cdp.wait_js("(function(){var el=document.querySelector('#pauseBtn'); return el && (el.hidden || el.disabled);})()", timeout=20, desc="pause hidden/disabled on completed run")
            cdp.wait_js("(function(){var el=document.querySelector('#resumeBtn'); return el && (el.hidden || el.disabled);})()", timeout=15, desc="resume hidden/disabled on completed run")
            cdp.wait_js("(function(){var el=document.querySelector('#cancelBtn'); return el && (el.hidden || el.disabled);})()", timeout=15, desc="cancel hidden/disabled on completed run")
            chrome.screenshot(VERIFY_ASSETS / "uat-resumed-completed.png")

            # second slow run -> cancel from the UI (with confirm dialog)
            run2 = env.start_run(name)
            env.wait_for(lambda: len(env.requests("start")) >= 2, timeout=10, desc="second slow provider call started")
            self._click(chrome, "#refreshRunsBtn")
            cdp.wait_js(f"!!document.querySelector('.runcard[data-run-id=\"{run2}\"]')", timeout=20, desc="new run appears in the list")
            self._click(chrome, f'.runcard[data-run-id="{run2}"]')
            cdp.wait_js(f"document.body.dataset.run === {json.dumps(run2)} && document.body.dataset.ready === '1'", timeout=15, desc="second run selected and rendered")
            cdp.wait_js("document.querySelector('#cancelBtn') && !document.querySelector('#cancelBtn').disabled", timeout=15, desc="cancel button enabled on running run")
            self._click(chrome, "#cancelBtn")
            cdp.wait_js("!!document.querySelector('[data-confirm-cancel]')", timeout=10, desc="cancel confirmation dialog")
            self._click(chrome, "[data-confirm-cancel]")
            cancelled = env.wait_status(run2, "cancelled", timeout=25)
            self.assertIsNone(cancelled["run"]["result"])
            cdp.wait_js("document.body.innerText.includes('已取消')", timeout=25, desc="UI shows cancelled status")
            cdp.wait_js("!document.querySelector('[data-confirm-cancel]')", timeout=15, desc="cancel dialog closed")
            chrome.screenshot(VERIFY_ASSETS / "uat-cancelled.png")
            # terminal run: controls are hidden or disabled (wait for the terminal snapshot to render)
            cdp.wait_js("(function(){var el=document.querySelector('#pauseBtn'); return el && (el.hidden || el.disabled);})()", timeout=20, desc="pause hidden/disabled on cancelled run")
            cdp.wait_js("(function(){var el=document.querySelector('#cancelBtn'); return el && (el.hidden || el.disabled);})()", timeout=15, desc="cancel hidden/disabled on cancelled run")
            errs = cdp.console_errors()
            self.assertFalse(errs, f"browser console errors during pause/resume/cancel UAT: {errs[:5]}")
            VERIFY_ASSETS.mkdir(parents=True, exist_ok=True)
            (VERIFY_ASSETS / "ui-uat-controls.json").write_text(
                json.dumps(
                    {
                        "run_paused_then_resumed": run1,
                        "run_cancelled": run2,
                        "pause_observed": "已暂停 (API+UI)",
                        "resume_observed": "已完成 (API+UI)",
                        "cancel_observed": "已取消 (API+UI)",
                        "console_errors": errs,
                        "screenshots": [
                            "docs/assets/verification/uat-paused.png",
                            "docs/assets/verification/uat-resumed-completed.png",
                            "docs/assets/verification/uat-cancelled.png",
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        finally:
            chrome.close()


if __name__ == "__main__":
    unittest.main()
