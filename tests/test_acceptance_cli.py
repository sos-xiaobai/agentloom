"""Acceptance: `python -m agentloom` CLI — validate / run / exit codes / detach /
timeout / YAML file input / token handling.  (serve is exercised by every other
module via subprocess; mcp is exercised by test_acceptance_mcp.py.)
"""
from __future__ import annotations

import json
import time
import unittest

import yaml

import helpers
from helpers import AcceptanceCase, agent, end, gate, wf


def resp(outcome="done", **extra):
    body = {"outcome": outcome}
    body.update(extra)
    return {"action": "respond", "response": body}


class CliValidateTests(AcceptanceCase):
    def test_validate_exit_codes_and_json(self):
        env = self.make_env(mcp_servers=False)
        good = wf("cli-valid", [agent("start", next={"done": "finish"}), end("finish")], entry="start")
        good_path = env.base / "cli-valid.workflow.yaml"
        good_path.write_text(yaml.safe_dump(good, allow_unicode=True, sort_keys=False), encoding="utf-8")
        r = env.run_cli("validate", str(good_path), "--json")
        self.assertEqual(r.returncode, 0, f"valid workflow should exit 0: stdout={r.stdout[:500]!r} stderr={r.stderr[:500]!r}")
        data = json.loads(r.stdout)
        self.assertEqual(data.get("valid"), True, f"validate --json output: {data!r}")
        self.assertEqual(data.get("errors"), [])
        # --file alias
        r_alias = env.run_cli("validate", "--file", str(good_path), "--json")
        self.assertEqual(r_alias.returncode, 0, f"--file alias failed: {r_alias.stderr[:300]}")

        bad = wf("cli-invalid", [agent("start", next={"done": "ghost"}), end("finish")], entry="start")
        bad_path = env.base / "cli-invalid.workflow.yaml"
        bad_path.write_text(yaml.safe_dump(bad, allow_unicode=True, sort_keys=False), encoding="utf-8")
        rb = env.run_cli("validate", str(bad_path), "--json")
        self.assertEqual(rb.returncode, 1, f"invalid workflow should exit 1: {rb.returncode}; stdout={rb.stdout[:300]!r} stderr={rb.stderr[:300]!r}")
        bdata = json.loads(rb.stdout)
        self.assertFalse(bdata.get("valid"))
        self.assertTrue(bdata.get("errors"))

        # broken YAML -> exit 1 (not a traceback)
        broken = env.base / "cli-broken.yaml"
        broken.write_text("name: [unterminated\nnodes: oops\n", encoding="utf-8")
        rbr = env.run_cli("validate", str(broken), "--json")
        self.assertEqual(rbr.returncode, 1, f"broken YAML should exit 1: {rbr.returncode}; stderr={rbr.stderr[:400]!r}")
        self.assertNotIn("Traceback", rbr.stderr)
        self.assertTrue(rbr.stdout.strip() or rbr.stderr.strip(), "invalid YAML should produce an explanatory message")

        # missing file -> exit 2
        rm = env.run_cli("validate", str(env.base / "nope-not-here.yaml"), "--json")
        self.assertEqual(rm.returncode, 2, f"missing file should exit 2: {rm.returncode}; stdout={rm.stdout[:200]!r} stderr={rm.stderr[:200]!r}")
        self.assertTrue(rm.stderr.strip() or rm.stdout.strip())


class CliRunTests(AcceptanceCase):
    def setUp(self):
        self.env = self.make_env()
        self.env.start()

    def _flow(self, name, *, gate_node=False):
        if gate_node:
            nodes = [
                agent("start", next={"done": "review"}),
                gate("review", [{"id": "approve", "label": "批准"}, {"id": "reject", "label": "退回"}], next={"approve": "finish", "reject": "start"}),
                end("finish"),
            ]
        else:
            nodes = [agent("start", next={"done": "finish"}), end("finish")]
        return wf(
            name,
            nodes,
            entry="start",
            inputs={"bug_report": {"type": "string", "required": True}, "board": {"type": "string", "enum": ["uart", "i2c"], "default": "uart"}},
        )

    def test_run_saved_workflow_with_inputs_wait_json(self):
        name = "cli-flow"
        self.env.save_workflow_ok(self._flow(name))
        self.env.set_scenario(
            {
                "nodes": {
                    "start": {
                        "default": resp(
                            "done",
                            summary="cli ok",
                            data={"bug_report": {"__input__": "bug_report"}, "board": {"__input__": "board"}},
                        )
                    }
                }
            }
        )
        r = self.env.run_cli("run", name, "--url", self.env.base_url, "--input", "bug_report=CLI-BUG", "--wait", "--timeout", "20", "--json")
        self.assertEqual(r.returncode, 0, f"CLI run failed: rc={r.returncode}\nstdout={r.stdout[-800:]}\nstderr={r.stderr[-800:]}")
        snap = json.loads(r.stdout)
        self.assertEqual(snap["run"]["status"], "completed", f"CLI --json output: {str(snap)[:400]}")
        self.assertEqual(snap["run"]["result"]["data"], {"bug_report": "CLI-BUG", "board": "uart"}, "defaults must be filled; --input k=v parsed")
        req = self.env.requests("start")[-1]
        self.assertEqual(req["inputs"], {"bug_report": "CLI-BUG", "board": "uart"})

        # --inputs JSON form
        r2 = self.env.run_cli("run", name, "--url", self.env.base_url, "--inputs", '{"bug_report": "JSON-BUG", "board": "i2c"}', "--wait", "--timeout", "20", "--json")
        self.assertEqual(r2.returncode, 0, f"CLI run --inputs JSON failed: {r2.stderr[-800:]}")
        snap2 = json.loads(r2.stdout)
        self.assertEqual(snap2["run"]["result"]["data"], {"bug_report": "JSON-BUG", "board": "i2c"})

        # invalid input -> API error -> exit 2, no run created
        r3 = self.env.run_cli("run", name, "--url", self.env.base_url, "--wait", "--timeout", "10", "--json")
        self.assertEqual(r3.returncode, 2, f"missing required input should exit 2: rc={r3.returncode}; out={r3.stdout[:300]!r}; err={r3.stderr[:300]!r}")
        combined = r3.stdout + r3.stderr
        self.assertIn("INPUT_INVALID", combined, f"CLI should report the API error code: {combined[:500]}")
        runs = self.env.request("GET", f"/api/v1/runs?workflow={name}").json()
        self.assertEqual(runs.get("total"), 2, "failed CLI input validation must not create a run")

    def test_run_yaml_file_saves_and_reuses_version(self):
        name = "cli-file-flow"
        spec = self._flow(name)
        path = self.env.base / "cli-file-flow.workflow.yaml"
        path.write_text(yaml.safe_dump(spec, allow_unicode=True, sort_keys=False), encoding="utf-8")
        self.env.set_scenario(
            {"nodes": {"start": {"default": resp("done", summary="file run ok", data={"bug_report": {"__input__": "bug_report"}})}}}
        )
        r = self.env.run_cli("run", str(path), "--url", self.env.base_url, "--input", "bug_report=FILE-BUG", "--wait", "--timeout", "20", "--json")
        self.assertEqual(r.returncode, 0, f"CLI run from YAML failed: rc={r.returncode}\nstdout={r.stdout[-800:]}\nstderr={r.stderr[-800:]}")
        snap = json.loads(r.stdout)
        self.assertEqual(snap["run"]["workflow"], name)
        self.assertEqual(snap["run"]["workflow_version"], 1)
        self.assertEqual(snap["run"]["result"]["data"], {"bug_report": "FILE-BUG"})
        wf_get = self.env.get_workflow(name)
        self.assertEqual(wf_get.status, 200, "running from a YAML file should save the workflow")
        self.assertEqual(wf_get.json().get("version"), 1)

        # second invocation of the same file must not fail on version conflict (reuse existing)
        r2 = self.env.run_cli("run", str(path), "--url", self.env.base_url, "--input", "bug_report=FILE-BUG-2", "--wait", "--timeout", "20", "--json")
        self.assertEqual(r2.returncode, 0, f"re-running the same YAML file should reuse the existing version: rc={r2.returncode}; err={r2.stderr[-600:]}")
        snap2 = json.loads(r2.stdout)
        self.assertEqual(snap2["run"]["workflow_version"], 1, "same file content should reuse version 1, not create a duplicate")
        self.assertEqual(self.env.get_workflow(name).json().get("version"), 1)

    def test_run_blocked_exit_zero_failed_exit_one_timeout_exit_three(self):
        # blocked at gate -> exit 0, snapshot status blocked
        gname = "cli-gate"
        self.env.save_workflow_ok(self._flow(gname, gate_node=True))
        self.env.set_scenario({"nodes": {"start": {"default": resp("done", summary="draft")}}})
        rb = self.env.run_cli("run", gname, "--url", self.env.base_url, "--input", "bug_report=GATE-BUG", "--wait", "--timeout", "20", "--json")
        self.assertEqual(rb.returncode, 0, f"blocked run should exit 0 per CLI contract: rc={rb.returncode}; stderr={rb.stderr[-400:]}")
        bsnap = json.loads(rb.stdout)
        self.assertEqual(bsnap["run"]["status"], "blocked", f"CLI blocked run snapshot: {str(bsnap)[:300]}")

        # failed run -> exit 1
        fname = "cli-fail"
        fspec = wf(fname, [agent("start", next={"done": "finish"}), end("finish", status="failed", summary="deliberate failure")], entry="start")
        self.env.save_workflow_ok(fspec)
        rf = self.env.run_cli("run", fname, "--url", self.env.base_url, "--wait", "--timeout", "20", "--json")
        self.assertEqual(rf.returncode, 1, f"failed run should exit 1: rc={rf.returncode}; stdout={rf.stdout[-300:]!r}; stderr={rf.stderr[-300:]!r}")
        fsnap = json.loads(rf.stdout)
        self.assertEqual(fsnap["run"]["status"], "failed")

        # timeout -> exit 3, run still running -> cancel it
        sname = "cli-slow"
        self.env.save_workflow_ok(wf(sname, [agent("start", next={"done": "finish"}), end("finish")], entry="start"))
        self.env.set_scenario({"nodes": {"start": {"default": {"action": "sleep", "seconds": 3.0, "response": {"outcome": "done", "summary": "slow"}}}}})
        rt = self.env.run_cli("run", sname, "--url", self.env.base_url, "--wait", "--timeout", "0.6", "--json")
        self.assertEqual(rt.returncode, 3, f"CLI wait timeout should exit 3: rc={rt.returncode}; stdout={rt.stdout[-300:]!r}; stderr={rt.stderr[-300:]!r}")
        tsnap = json.loads(rt.stdout)
        run_id = tsnap["run"]["id"]
        self.assertIn(tsnap["run"]["status"], ("queued", "running"), "timed-out run should still be in flight")
        c = self.env.action(run_id, "cancel", {"reason": "cli test cleanup"})
        self.assertIn(c.status, (200, 202))
        self.env.wait_status(run_id, "cancelled", timeout=15)

    def test_run_detach_returns_immediately(self):
        name = "cli-detach"
        self.env.save_workflow_ok(self._flow(name))
        self.env.set_scenario({"nodes": {"start": {"default": {"action": "sleep", "seconds": 0.5, "response": {"outcome": "done", "summary": "detached", "data": {"ok": True}}}}}})
        t0 = time.time()
        r = self.env.run_cli("run", name, "--url", self.env.base_url, "--input", "bug_report=DETACH-BUG", "--detach", "--json")
        elapsed = time.time() - t0
        self.assertEqual(r.returncode, 0, f"--detach should exit 0: rc={r.returncode}; stderr={r.stderr[-500:]}")
        self.assertLess(elapsed, 2.5, f"--detach should return immediately, not wait for the 0.5s provider sleep (took {elapsed:.2f}s)")
        snap = json.loads(r.stdout)
        run_id = snap["run"]["id"]
        self.assertIn(snap["run"]["status"], ("queued", "running", "completed"))
        final = self.env.wait_completed(run_id, timeout=15)
        self.assertEqual(final["run"]["result"]["data"], {"ok": True})


class CliTokenTests(AcceptanceCase):
    def test_cli_run_with_bearer_token_from_env(self):
        env = self.make_env(auth_token="cli-secret-token-xyz")
        env.write_config(token_env="AGENTLOOM_TOKEN")
        env.extra_env["AGENTLOOM_TOKEN"] = "cli-secret-token-xyz"
        env.start()
        name = "cli-auth-flow"
        env.save_workflow_ok(wf(name, [agent("start", next={"done": "finish"}), end("finish")], entry="start"))
        env.set_scenario({"nodes": {"start": {"default": resp("done", summary="auth cli ok", data={"auth": True})}}})
        # token comes from AGENTLOOM_TOKEN env (child_env carries it)
        r = env.run_cli("run", name, "--url", env.base_url, "--wait", "--timeout", "20", "--json")
        self.assertEqual(r.returncode, 0, f"CLI run with env token failed: rc={r.returncode}; stdout={r.stdout[-400:]!r}; stderr={r.stderr[-400:]!r}")
        snap = json.loads(r.stdout)
        self.assertEqual(snap["run"]["status"], "completed")
        self.assertEqual(snap["run"]["result"]["data"], {"auth": True})
        # without the token in env -> API 401 -> exit 2
        child = env.child_env()
        child.pop("AGENTLOOM_TOKEN", None)
        import subprocess, sys
        r2 = subprocess.run(
            [sys.executable, "-m", "agentloom", "run", name, "--url", env.base_url, "--wait", "--timeout", "5", "--json"],
            cwd=str(helpers.ROOT),
            env=child,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(r2.returncode, 2, f"CLI without token should exit 2 (API 401): rc={r2.returncode}; out={r2.stdout[-200:]!r}; err={r2.stderr[-200:]!r}")
        self.assertNotIn("cli-secret-token-xyz", r2.stdout + r2.stderr, "token must not be printed")


if __name__ == "__main__":
    unittest.main()
