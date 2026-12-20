#!/usr/bin/env python
"""Run AgentLoom's independent acceptance suite and print a compact result table.

Usage (from the repo root):
    python scripts/verify_acceptance.py                 # everything
    python scripts/verify_acceptance.py --group spec    # one group
    python scripts/verify_acceptance.py --group spec,engine
    python scripts/verify_acceptance.py --pattern test_acceptance_evidence.py
    python scripts/verify_acceptance.py --list
    python scripts/verify_acceptance.py --json-out .verify-results.json
    python scripts/verify_acceptance.py --failfast -v

Exit code: 0 = all selected tests passed, 1 = failures/errors (or no tests),
2 = usage/discovery problem.  This script only runs tests; it is the single
entry point referenced by docs/verification-report.md.

The tests are black-box: they spawn the real `python -m agentloom serve`
subprocess with a temp data dir and a scripted provider/MCP fixture.  No
runtime internals are imported by the tests.  Runtime artifacts (temp
workspaces) are cleaned up unless AGENTLOOM_VERIFY_KEEP=1.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import io
import json
import os
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = ROOT / "tests"

# Logical groups -> module names (without .py).  Keep in sync with docs/verification-report.md.
GROUPS: dict[str, list[str]] = {
    "smoke": ["test_acceptance_smoke"],
    "spec": ["test_acceptance_spec"],
    "engine": ["test_acceptance_engine"],
    "loops": ["test_acceptance_loops"],
    "fork_gate": ["test_acceptance_fork_gate"],
    "controls": ["test_acceptance_controls"],
    "evidence": ["test_acceptance_evidence"],
    "context": ["test_acceptance_context"],
    "events": ["test_acceptance_events"],
    "mcp": ["test_acceptance_mcp"],
    "provider": ["test_acceptance_provider"],
    "cli": ["test_acceptance_cli"],
    "adversarial": ["test_acceptance_adversarial"],
    "demo_ui": ["test_acceptance_demo_ui"],
}

GROUP_ORDER = list(GROUPS)


def _enable_utf8_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


class RecordingResult(unittest.TextTestResult):
    """Collect per-test status/duration for the JSON report."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records: list[dict] = []
        self._starts: dict[str, float] = {}

    def startTest(self, test):
        self._starts[test.id()] = time.time()
        super().startTest(test)

    def _record(self, test, status: str, detail: str = ""):
        started = self._starts.get(test.id(), time.time())
        self.records.append(
            {
                "test": test.id(),
                "status": status,
                "duration_s": round(time.time() - started, 3),
                "detail": detail[-4000:] if detail else "",
            }
        )

    def addSuccess(self, test):
        super().addSuccess(test)
        self._record(test, "passed")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._record(test, "failed", self._exc_info_to_string(err, test))

    def addError(self, test, err):
        super().addError(test, err)
        self._record(test, "error", self._exc_info_to_string(err, test))

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._record(test, "skipped", reason)

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._record(test, "expected_failure", self._exc_info_to_string(err, test))

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._record(test, "unexpected_success")


def discover(pattern: str = "test_acceptance_*.py", modules: list[str] | None = None):
    loader = unittest.defaultTestLoader
    tests_dir = str(TESTS_DIR)
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    if modules:
        suite = unittest.TestSuite()
        for mod in modules:
            suite.addTests(loader.loadTestsFromName(mod))
        return suite
    return loader.discover(tests_dir, pattern=pattern, top_level_dir=tests_dir)


def main(argv: list[str] | None = None) -> int:
    _enable_utf8_stdout()
    parser = argparse.ArgumentParser(description="AgentLoom independent acceptance suite runner")
    parser.add_argument("--group", "-g", help="comma separated logical groups: " + ", ".join(GROUP_ORDER))
    parser.add_argument("--pattern", default=None, help="unittest discover pattern (default test_acceptance_*.py)")
    parser.add_argument("--list", action="store_true", help="list selected test ids and exit")
    parser.add_argument("--json-out", default=None, help="write machine-readable results JSON to this path")
    parser.add_argument("--failfast", "-f", action="store_true")
    parser.add_argument("--verbosity", "-v", type=int, default=2)
    parser.add_argument("--quiet", "-q", action="store_true")
    parser.add_argument("--keep-workspaces", action="store_true", help="set AGENTLOOM_VERIFY_KEEP=1 (do not delete temp envs)")
    args = parser.parse_args(argv)

    if not TESTS_DIR.is_dir():
        print(f"tests directory not found: {TESTS_DIR}", file=sys.stderr)
        return 2

    modules: list[str] | None = None
    selected_groups: list[str] = []
    pattern = args.pattern or "test_acceptance_*.py"
    if args.group:
        for raw in args.group.split(","):
            name = raw.strip()
            if not name:
                continue
            if name not in GROUPS:
                print(f"unknown group {name!r}; valid: {', '.join(GROUP_ORDER)}", file=sys.stderr)
                return 2
            selected_groups.append(name)
        modules = [m for g in selected_groups for m in GROUPS[g]]
        if args.pattern:
            print("note: --pattern is ignored when --group is used", file=sys.stderr)
    elif args.pattern and not args.group:
        modules = None

    if args.keep_workspaces:
        os.environ["AGENTLOOM_VERIFY_KEEP"] = "1"

    try:
        suite = discover(pattern=pattern, modules=modules)
    except Exception as exc:  # import error / bad module
        print(f"failed to discover tests: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if args.list:
        def _iter_tests(s):
            for item in s:
                if isinstance(item, unittest.TestSuite):
                    yield from _iter_tests(item)
                else:
                    yield item

        for test in _iter_tests(suite):
            print(test.id())
        return 0

    if not suite.countTestCases():
        print("no tests selected", file=sys.stderr)
        return 1

    started_at = _dt.datetime.now(_dt.timezone.utc)
    t0 = time.time()
    stream = io.StringIO() if args.quiet else sys.stdout
    runner = unittest.TextTestRunner(
        stream=stream,
        verbosity=0 if args.quiet else args.verbosity,
        failfast=args.failfast,
        resultclass=RecordingResult,
    )
    result: RecordingResult = runner.run(suite)  # type: ignore[assignment]
    duration = time.time() - t0
    ended_at = _dt.datetime.now(_dt.timezone.utc)

    records = result.records
    passed = [r for r in records if r["status"] == "passed"]
    failed = [r for r in records if r["status"] in ("failed", "error", "unexpected_success")]
    skipped = [r for r in records if r["status"] == "skipped"]

    summary = {
        "started_at": started_at.isoformat(),
        "ended_at": ended_at.isoformat(),
        "duration_s": round(duration, 2),
        "selected_groups": selected_groups,
        "pattern": pattern,
        "total": len(records),
        "passed": len(passed),
        "failed": len(failed),
        "skipped": len(skipped),
        "results": records,
    }

    print("")
    print("=" * 78)
    print(f"AgentLoom acceptance: {len(passed)} passed, {len(failed)} failed/error, {len(skipped)} skipped, {duration:.1f}s")
    if selected_groups:
        print("groups: " + ", ".join(selected_groups))
    print("-" * 78)
    for rec in records:
        mark = {"passed": "PASS", "failed": "FAIL", "error": "ERROR", "skipped": "SKIP"}.get(rec["status"], rec["status"].upper())
        print(f"{mark:5s} {rec['duration_s']:7.2f}s  {rec['test'].split('.')[-1] if '.' in rec['test'] else rec['test']}")
    if failed:
        print("-" * 78)
        print("FAILURES / ERRORS:")
        for rec in failed:
            print(f"\n### {rec['test']}")
            print(rec["detail"].strip()[:3500])
    if args.quiet and failed:
        # print failure details collected in the silenced stream
        print("-" * 78)
        text = stream.getvalue()
        print(text[-8000:])
    print("=" * 78)

    if args.json_out:
        out = Path(args.json_out)
        if not out.is_absolute():
            out = ROOT / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"results JSON written to {out}")

    ok = bool(records) and not failed and not any(r["status"] == "unexpected_success" for r in records)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
