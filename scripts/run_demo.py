#!/usr/bin/env python3
"""AgentLoom firmware demo driver (single-file, stdlib only).

Drives the embedded defect-triage example against a real AgentLoom server.
By default it starts a **managed** server on a free port with a fresh temporary
data directory (so your ``.agentloom`` runs and port 8765 are left untouched);
pass ``--url`` to use an already running server instead.

Scenarios
---------
``resolved``           normal run: synthesize visits 2 (1 real loop), verifier
                       rejects the wrong FIFO root cause and verifies the clues,
                       rework passes, human gate is approved via API, report is
                       generated; asserts the evidence/report invariants.
``blocked-at-gate``    normal run stopped at ``review_gate``; prints run id and
                       does NOT approve.  Combine with ``--keep-server`` (alias
                       ``--keep-alive``) or ``--serve-only`` for UI screenshots.
``stuck-then-guide``   scenario=stuck: synthesize repeats the wrong root cause
                       until ``loop_limit_exceeded`` (or ``no_progress``) blocks;
                       ``/retry`` with guidance (“检查 DMA/中断优先级”) is adopted
                       by the next synthesize context, rework verifies, gate is
                       approved, report is generated.
``steer``              scenario=steer: while synthesize visit 1 is in flight,
                       sends queue-mode ``/steer``, pauses (in-flight finishes),
                       resumes; the next synthesize context adopts the guidance.
``minimal``            the 5-node tutorial workflow (review ↔ revise → gate).
``all``                runs resolved, blocked-at-gate, stuck-then-guide, steer,
                       minimal one after another.

Useful invocations
------------------
::

    # isolated self-contained run (temp data dir, free port, cleaned up):
    python scripts/run_demo.py --scenario resolved
    python scripts/run_demo.py --scenario stuck-then-guide
    python scripts/run_demo.py --scenario all --json

    # run against an existing server, leaving runs visible in its UI:
    python scripts/run_demo.py --serve-only --port 8765          # terminal A
    python scripts/run_demo.py --url http://127.0.0.1:8765 --scenario all   # terminal B

    # hold a blocked-at-gate run (and the server) open for manual / UI use:
    python scripts/run_demo.py --scenario blocked-at-gate --keep-server --port 8765

    # connect to a server configured with server.auth_token_env:
    python scripts/run_demo.py --url http://127.0.0.1:8765 --token "$AGENTLOOM_TOKEN" --scenario resolved

Exit codes: 0 = all assertions passed; 1 = a scenario assertion failed;
2 = setup/transport error (server failed to start, HTTP error, ...).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

try:  # make Chinese output correct in pipes / Windows terminals
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:  # pragma: no cover
    pass

REPO = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO / "agentloom.yaml"

FIRMWARE_WORKFLOW = "firmware-defect-triage"
MINIMAL_WORKFLOW = "minimal-review"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_UI_PORT = 8765
APPROVAL_COMMENT = "证据链与日志时间线一致，批准生成报告。"
MINIMAL_APPROVAL_COMMENT = "接受修订稿：已区分按配置计算与实测，并删除无证据的根因断言。"
GUIDANCE_TEXT = "优先检查 DMA 完成中断与 UART ISR 的优先级，并核对 ORE 清除时序。"
WRONG_ROOT_SNIPPET = "根因是 RX FIFO 深度不足"


# ---------------------------------------------------------------------------
# errors / checks
# ---------------------------------------------------------------------------


class DemoError(RuntimeError):
    """Fatal setup / transport / wait failure."""


class ApiError(DemoError):
    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class Checks:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def check(self, name: str, ok: Any, detail: str = "") -> bool:
        ok = bool(ok)
        self.items.append({"name": name, "ok": ok, "detail": str(detail)})
        return ok

    def ok(self) -> bool:
        return all(item["ok"] for item in self.items)

    def failed(self) -> list[dict[str, Any]]:
        return [item for item in self.items if not item["ok"]]


# ---------------------------------------------------------------------------
# HTTP client (urllib; no dependency on agentloom.client)
# ---------------------------------------------------------------------------


class Api:
    def __init__(self, base_url: str, token: str | None = None, timeout: float = 25.0) -> None:
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def request(self, method: str, path: str, body: Any = None) -> Any:
        url = self.base + path
        data = None
        headers = {"Accept": "application/json", "User-Agent": "agentloom-run-demo/1.0"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
            headers["X-AgentLoom-Token"] = self.token
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            err: dict[str, Any] = {}
            try:
                payload = json.loads(raw)
                err = payload.get("error") or {}
            except Exception:
                pass
            msg = err.get("message") or raw[:400] or str(exc)
            raise ApiError(
                f"{method} {path} -> HTTP {exc.code}: {msg}",
                status=exc.code,
                code=err.get("code"),
            ) from None
        except urllib.error.URLError as exc:
            raise ApiError(f"无法连接 {url}：{exc.reason}") from None
        except TimeoutError:
            raise ApiError(f"{method} {path} 超时（{self.timeout:.0f}s）") from None

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, body: Any | None = None) -> Any:
        return self.request("POST", path, {} if body is None else body)


def health(base_url: str, timeout: float = 3.0) -> bool:
    try:
        req = urllib.request.Request(base_url.rstrip("/") + "/health", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("ok"))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# managed server
# ---------------------------------------------------------------------------


def _port_free(host: str, port: int) -> int:
    """Return a free TCP port (bind port 0 when ``port`` == 0)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, port))
        return int(s.getsockname()[1])


def _port_busy(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex((host, port)) == 0


class ServerHandle:
    def __init__(self, *, base_url: str, url: str, proc: subprocess.Popen | None, port: int,
                 data_dir: Path | None, temp_dir: Path | None, log_path: Path | None,
                 kept: bool) -> None:
        self.base_url = base_url
        self.ui_url = url
        self.proc = proc
        self.port = port
        self.data_dir = data_dir
        self.temp_dir = temp_dir
        self.log_path = log_path
        self.kept = kept

    def tail_log(self, lines: int = 30) -> str:
        if not self.log_path or not self.log_path.is_file():
            return "(no server log)"
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(text[-lines:]) or "(empty server log)"
        except Exception:
            return "(server log unreadable)"

    def stop(self) -> None:
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
            except Exception:
                pass
        self.proc = None
        if self.temp_dir is not None:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.temp_dir = None
        if self.log_path is not None:
            try:
                self.log_path.unlink(missing_ok=True)
            except Exception:
                pass


def start_managed_server(args: argparse.Namespace) -> tuple[ServerHandle, Api]:
    config_path = Path(args.config).resolve()
    if not config_path.is_file():
        raise DemoError(f"找不到配置文件：{config_path}")
    keep = bool(args.serve_only or args.keep_server)

    if args.port is None:
        port = DEFAULT_UI_PORT if keep else 0
    else:
        port = int(args.port)
    host = args.host or DEFAULT_HOST
    if port != 0 and _port_busy(host, port):
        raise DemoError(
            f"端口 {host}:{port} 已被占用。请使用 --url 连接已有服务，或换一个 --port；"
            "（不传 --port 时脚本会自动挑选空闲端口并使用隔离的临时 data_dir）"
        )
    if port == 0:
        port = _port_free(host, 0)

    temp_dir: Path | None = None
    data_dir: Path | None = None
    if args.data_dir:
        data_dir = Path(args.data_dir).resolve()
        data_dir.mkdir(parents=True, exist_ok=True)
    elif keep:
        data_dir = None  # let the server use agentloom.yaml data_dir (e.g. .agentloom)
    else:
        temp_dir = Path(tempfile.mkdtemp(prefix="agentloom-demo-"))
        data_dir = temp_dir

    log_path = tempfile.NamedTemporaryFile(
        prefix="agentloom-demo-server-", suffix=".log", delete=False
    ).name
    log_path = Path(log_path)

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")

    cmd = [
        sys.executable, "-m", "agentloom", "serve",
        "--config", str(config_path),
        "--host", host,
        "--port", str(port),
    ]
    if data_dir is not None:
        cmd += ["--data-dir", str(data_dir)]

    log_fp = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        cmd,
        cwd=str(REPO),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log_fp,
        stderr=subprocess.STDOUT,
    )
    log_fp.close()

    ui_url = f"http://{host}:{port}/"
    base_url = f"http://{host}:{port}"
    handle = ServerHandle(
        base_url=base_url,
        url=ui_url,
        proc=proc,
        port=port,
        data_dir=data_dir,
        temp_dir=temp_dir,
        log_path=log_path,
        kept=False,
    )
    deadline = time.monotonic() + 45.0
    ready = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise DemoError(
                f"AgentLoom server 启动失败（exit={proc.returncode}）。日志尾部：\n{handle.tail_log(40)}"
            )
        if health(base_url, timeout=1.0):
            ready = True
            break
        time.sleep(0.2)
    if not ready:
        raise DemoError(f"等待 server 健康检查超时（45s）。日志尾部：\n{handle.tail_log(40)}")

    api = Api(base_url, token=args.token or None)
    if handle.data_dir is None:
        try:
            meta = api.get("/api/v1/meta") or {}
            cfg = meta.get("config") if isinstance(meta.get("config"), dict) else {}
            if isinstance(cfg.get("data_dir"), str) and cfg["data_dir"]:
                handle.data_dir = Path(cfg["data_dir"])
        except Exception:
            pass
    try:
        wfs = api.get("/api/v1/workflows").get("workflows") or []
    except Exception as exc:
        raise DemoError(f"服务已启动但 /api/v1/workflows 不可用：{exc}") from None
    names = {w.get("name") for w in wfs}
    missing = [w for w in (FIRMWARE_WORKFLOW, MINIMAL_WORKFLOW) if w not in names]
    if missing:
        handle.stop()
        raise DemoError(
            f"服务未加载工作流 {missing}（当前：{sorted(x for x in names if x)}）。"
            "请确认 --config 指向仓库根的 agentloom.yaml 且 workflows_dir 正确。"
        )
    return handle, api


def connect_existing(args: argparse.Namespace) -> tuple[ServerHandle, Api]:
    base_url = str(args.url).rstrip("/")
    if not health(base_url):
        raise DemoError(f"无法连接 {base_url}/health —— 请确认服务已启动（python -m agentloom serve --config agentloom.yaml）")
    api = Api(base_url, token=args.token or None)
    remote_data_dir: Path | None = None
    try:
        meta = api.get("/api/v1/meta") or {}
        cfg = meta.get("config") if isinstance(meta.get("config"), dict) else {}
        if isinstance(cfg.get("data_dir"), str) and cfg["data_dir"]:
            remote_data_dir = Path(cfg["data_dir"])
    except Exception:
        pass
    wfs = api.get("/api/v1/workflows").get("workflows") or []
    names = {w.get("name") for w in wfs}
    missing = [w for w in (FIRMWARE_WORKFLOW, MINIMAL_WORKFLOW) if w not in names]
    if missing:
        raise DemoError(f"目标服务未加载工作流 {missing}（当前：{sorted(x for x in names if x)}）")
    ui_url = base_url + "/"
    handle = ServerHandle(
        base_url=base_url,
        url=ui_url,
        proc=None,
        port=urllib.parse.urlparse(base_url).port or 80,
        data_dir=remote_data_dir,
        temp_dir=None,
        log_path=None,
        kept=True,
    )
    return handle, api


# ---------------------------------------------------------------------------
# snapshot helpers
# ---------------------------------------------------------------------------


def run_status(snap: dict[str, Any]) -> str:
    return str((snap.get("run") or {}).get("status") or "")


def open_blockers(snap: dict[str, Any]) -> list[dict[str, Any]]:
    return [b for b in (snap.get("blockers") or []) if b.get("status") == "open"]


def gate_blocker(snap: dict[str, Any]) -> dict[str, Any] | None:
    for b in open_blockers(snap):
        if b.get("kind") == "human_gate":
            return b
    return None


def non_gate_blockers(snap: dict[str, Any]) -> list[dict[str, Any]]:
    return [b for b in open_blockers(snap) if b.get("kind") != "human_gate"]


def blocker_summary(snap: dict[str, Any]) -> str:
    return "; ".join(
        f"{b.get('kind')}[{b.get('node_id')}]: {b.get('message') or b.get('title')}" for b in open_blockers(snap)
    ) or "(none)"


def claim_counts(snap: dict[str, Any]) -> dict[str, int]:
    claims = snap.get("claims") or []
    out = {"verified": 0, "rejected": 0, "supported": 0, "hypothesis": 0, "unsupported": 0, "assumption": 0}
    for cl in claims:
        st = str(cl.get("status") or "")
        if st in out:
            out[st] += 1
    return out


def node_visits(snap: dict[str, Any], node_id: str) -> int:
    return int(((snap.get("nodes") or {}).get(node_id) or {}).get("visits") or 0)


def event_counts(events: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for ev in events:
        t = str(ev.get("type") or "")
        counts[t] = counts.get(t, 0) + 1
    return counts


def get_events(api: Api, run_id: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    after = 0
    while True:
        resp = api.get(f"/api/v1/runs/{run_id}/events?after_seq={after}&limit=5000")
        chunk = resp.get("events") or []
        out.extend(chunk)
        if len(chunk) < 5000 or not chunk:
            break
        after = int(chunk[-1].get("seq") or after)
    return out


def wait_for(
    api: Api,
    run_id: str,
    pred: Callable[[dict[str, Any]], bool],
    timeout: float,
    desc: str,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(1.0, timeout)
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        snap = api.get(f"/api/v1/runs/{run_id}")
        last = snap
        if pred(snap):
            return snap
        status = run_status(snap)
        if status in ("completed", "failed", "cancelled"):
            break
        if status == "blocked" and non_gate_blockers(snap):
            break
        time.sleep(0.1)
    status = run_status(last or {})
    err = ((last or {}).get("run") or {}).get("error")
    raise DemoError(
        f"{desc}：{timeout:.0f}s 内未达成。run={run_id} status={status!r}；open blockers: {blocker_summary(last or {})}；error={err}"
    )


def wait_terminal(api: Api, run_id: str, timeout: float, desc: str = "等待终态") -> dict[str, Any]:
    return wait_for(api, run_id, lambda s: run_status(s) in ("completed", "failed", "cancelled"), timeout, desc)


def start_run(api: Api, workflow: str, *, inputs: dict[str, Any] | None = None, title: str) -> dict[str, Any]:
    body: dict[str, Any] = {
        "workflow": workflow,
        "metadata": {"title": title, "source": "scripts/run_demo.py"},
    }
    if inputs is not None:
        body["inputs"] = inputs
    snap = api.post("/api/v1/runs", body)
    if not isinstance(snap, dict) or not (snap.get("run") or {}).get("id"):
        raise DemoError(f"POST /api/v1/runs 返回异常：{snap!r}")
    return snap


def approve_gate(api: Api, run_id: str, snap: dict[str, Any], comment: str) -> dict[str, Any]:
    b = gate_blocker(snap)
    if b is None:
        raise DemoError(f"run {run_id} 当前没有 open 的 human_gate blocker：{blocker_summary(snap)}")
    options = [o.get("id") for o in (b.get("options") or []) if isinstance(o, dict)]
    if options and "approve" not in options:
        raise DemoError(f"gate 没有 approve 选项：{options}")
    return api.post(
        f"/api/v1/runs/{run_id}/decisions",
        {"blocker_id": b["id"], "decision": "approve", "comment": comment},
    )


def gate_prompt(snap: dict[str, Any], blocker: dict[str, Any]) -> str:
    details = blocker.get("details") if isinstance(blocker.get("details"), dict) else {}
    prompt = details.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        return prompt
    node_spec = None
    for n in ((snap.get("workflow") or {}).get("nodes") or []):
        if n.get("id") == "review_gate":
            node_spec = n
            break
    return str((node_spec or {}).get("prompt") or "")


def final_report_artifacts(snap: dict[str, Any]) -> list[dict[str, Any]]:
    """Artifacts produced by the report node (issue tickets are kind=note, not report)."""
    return [
        a
        for a in (snap.get("artifacts") or [])
        if a.get("kind") == "report" and "根因分析报告" in str(a.get("title") or "")
    ]


def report_artifact(api: Api, snap: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    metas = final_report_artifacts(snap)
    if not metas:
        return None, None
    meta = metas[-1]
    try:
        full = api.get(f"/api/v1/artifacts/{meta['id']}")
        return meta, full.get("content")
    except Exception:
        return meta, None


def _is_good_root(claim: dict[str, Any]) -> bool:
    text = str(claim.get("text") or "")
    return claim.get("key") == "root_cause" and "g_rx_window_epoch" in text and "优先级" in text


def _is_bad_root(claim: dict[str, Any]) -> bool:
    text = str(claim.get("text") or "")
    return claim.get("key") == "root_cause" and "FIFO" in text and "深度不足" in text


# ---------------------------------------------------------------------------
# shared checks
# ---------------------------------------------------------------------------


def gate_checks(checks: Checks, gate: dict[str, Any]) -> dict[str, Any] | None:
    """Assertions for a run waiting at review_gate (before approval)."""
    b = gate_blocker(gate)
    checks.check("运行停在 human_gate（status=blocked 且有 open gate blocker）", run_status(gate) == "blocked" and b is not None, f"status={run_status(gate)}; blockers={blocker_summary(gate)}")
    if b is None:
        return None
    options = [o.get("id") for o in (b.get("options") or []) if isinstance(o, dict)]
    checks.check("gate 提供 approve 与 reject 两个选项", "approve" in options and "reject" in options, f"options={options}")
    checks.check("review_gate 节点状态 waiting", ((gate.get("nodes") or {}).get("review_gate") or {}).get("status") == "waiting", str(((gate.get("nodes") or {}).get("review_gate") or {}).get("status")))
    prompt = gate_prompt(gate, b)
    checks.check("gate prompt 提示批准/退回并展示候选根因", "批准" in prompt and "退回" in prompt and "候选根因" in prompt, f"prompt_chars={len(prompt)}")
    checks.check("gate 前已发生真实环回：synthesize visits >= 2", node_visits(gate, "synthesize") >= 2, f"synthesize_visits={node_visits(gate, 'synthesize')}")
    checks.check("gate 前 verify_claims visits >= 2", node_visits(gate, "verify_claims") >= 2, f"verify_visits={node_visits(gate, 'verify_claims')}")
    counts = claim_counts(gate)
    checks.check("gate 时账本 verified >= 2 且 rejected >= 1", counts["verified"] >= 2 and counts["rejected"] >= 1, f"verified={counts['verified']} rejected={counts['rejected']}")
    claims = gate.get("claims") or []
    checks.check("gate 时正确根因已 verified", any(_is_good_root(c) and c.get("status") == "verified" for c in claims), "root_cause verified?")
    checks.check("gate 时错误 FIFO 根因已 rejected（不残留为 supported/verified）", any(_is_bad_root(c) and c.get("status") == "rejected" for c in claims) and not any(_is_bad_root(c) and c.get("status") in ("supported", "verified") for c in claims), "wrong root rejected")
    checks.check("gate 时没有遗留 supported claim 待处理", counts["supported"] == 0, f"supported={counts['supported']}")
    checks.check(
        "gate 时报告尚未生成（无最终报告工件 / run.result 为空）",
        not final_report_artifacts(gate) and (gate.get("run") or {}).get("result") is None,
        "final report must not exist before approval",
    )
    return b


def final_checks(
    api: Api,
    checks: Checks,
    final: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    approval_comment: str | None,
) -> dict[str, Any]:
    """Assertions for a completed run: ledger, loop, report, verification, usage."""
    run = final.get("run") or {}
    run_id = str(run.get("id") or "")
    claims = final.get("claims") or []
    nodes = final.get("nodes") or {}
    counts = claim_counts(final)
    usage = run.get("usage") or {}
    evt = event_counts(events)

    checks.check("运行状态 completed", run.get("status") == "completed", f"status={run.get('status')}")
    checks.check("至少一次真实环回：synthesize visits >= 2", node_visits(final, "synthesize") >= 2, f"synthesize_visits={node_visits(final, 'synthesize')}")
    checks.check("至少一次真实环回：verify_claims visits >= 2", node_visits(final, "verify_claims") >= 2, f"verify_visits={node_visits(final, 'verify_claims')}")
    checks.check("账本 rejected >= 1", counts["rejected"] >= 1, f"rejected={counts['rejected']}")
    checks.check("账本 verified >= 2", counts["verified"] >= 2, f"verified={counts['verified']}")

    result = run.get("result")
    checks.check("run.result 已写入", isinstance(result, dict), type(result).__name__)
    if not isinstance(result, dict):
        return {"metrics": metrics_snapshot(final, events), "error": "run.result missing"}

    vclaims = [c for c in (result.get("verified_claims") or []) if isinstance(c, dict)]
    uclaims = [c for c in (result.get("unverified_claims") or []) if isinstance(c, dict)]
    rclaims = [c for c in (result.get("rejected_claims") or []) if isinstance(c, dict)]
    v_ids = {c.get("id") for c in vclaims}
    u_ids = {c.get("id") for c in uclaims}
    r_ids = {c.get("id") for c in rclaims}
    snap_v_ids = {c.get("id") for c in claims if c.get("status") == "verified"}

    checks.check("result.verified_claims 全部 status=verified 且非空", bool(vclaims) and all(c.get("status") == "verified" for c in vclaims), f"n={len(vclaims)}")
    checks.check("result.verified_claims 与快照账本一致", v_ids == snap_v_ids, f"result={len(v_ids)} snapshot={len(snap_v_ids)}")
    checks.check("verified 与 unverified / rejected 无交集（只有 verified 进入事实区）", not (v_ids & (u_ids | r_ids)), f"overlap={sorted(x for x in (v_ids & (u_ids | r_ids)) if x)}")
    missing_grounded = [
        (c.get("id"), ev)
        for c in vclaims
        for ev in (c.get("evidence") or [])
        if ev.get("state") != "grounded"
    ]
    checks.check("所有 verified claim 的每条证据均为 grounded", not missing_grounded, f"bad={missing_grounded[:2]}")

    good_root = [c for c in vclaims if _is_good_root(c)]
    bad_root_verified = [c for c in vclaims if _is_bad_root(c)]
    bad_root_rejected = [c for c in rclaims if _is_bad_root(c)]
    checks.check("正确根因（优先级反转 + g_rx_window_epoch）已 verified", len(good_root) == 1, f"count={len(good_root)}")
    checks.check("错误 FIFO 根因被 rejected 且未进入 verified_claims", bool(bad_root_rejected) and not bad_root_verified, f"rejected={len(bad_root_rejected)} verified={len(bad_root_verified)}")
    checks.check("FIFO 深度 hypothesis 已被 rejected", any(c.get("key") == "fifo_depth" for c in rclaims), "fifo_depth in rejected_claims")
    checks.check("contributing_ore 已 verified（放大因素）", any(c.get("key") == "contributing_ore" for c in vclaims), "contributing_ore in verified_claims")
    verified_keys = sorted({str(c.get("key")) for c in vclaims})
    for k in ("isr_priority", "idle_busy_wait", "dma_epoch", "baud_integrity", "drop_correlation", "fifo_refuted", "ore_clear_latency"):
        checks.check(f"线索 claim `{k}` 已 verified", k in verified_keys, f"key={k}")

    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    md = data.get("report_markdown") if isinstance(data.get("report_markdown"), str) else ""
    checks.check("result.data.report_markdown 存在且为完整报告（>=2000 字符）", len(md) >= 2000, f"chars={len(md)}")
    # Demo quality guard only: the runtime keeps run.result.data untruncated;
    # we still want the generated report to stay compact and readable.
    checks.check("报告长度在演示预期范围内（2000–16000 字符）", 2000 <= len(md) < 16000, f"chars={len(md)}")
    checks.check("run.result.data.report_markdown 未被截断且以报告标题开头", "…[truncated]" not in md and md.startswith("# 缺陷分析报告"), f"chars={len(md)}")
    checks.check("报告 verified_claim_ids 与 facts.verified 一致", set(data.get("verified_claim_ids") or []) == v_ids, f"report={len(data.get('verified_claim_ids') or [])} ledger={len(v_ids)}")
    checks.check("报告 rejected_claim_ids 与 facts.rejected 一致", set(data.get("rejected_claim_ids") or []) == r_ids, f"report={len(data.get('rejected_claim_ids') or [])} ledger={len(r_ids)}")
    sections = (
        "## 1. 结论（根因）",
        "## 2. 证据链（仅 verified）",
        "## 3. 已排除的假设",
        "## 4. 修复建议",
        "## 5. 残余风险与未验证项",
        "## 6. 验证与审批记录",
    )
    checks.check("报告含 结论/证据链/已排除/修复建议/残余风险/审批记录 六节", all(s in md for s in sections), f"missing={[s for s in sections if s not in md]}")
    fact_part = md.split("## 3. 已排除的假设")[0] if "## 3. 已排除的假设" in md else md
    excl_part = md.split("## 3. 已排除的假设", 1)[1].split("## 4.", 1)[0] if "## 3. 已排除的假设" in md else ""
    checks.check("报告事实区不含“根因是 RX FIFO 深度不足”", WRONG_ROOT_SNIPPET not in fact_part, "wrong root must only be in excluded section")
    checks.check("被拒 FIFO 根因仅出现在“已排除的假设”区", WRONG_ROOT_SNIPPET in excl_part, "wrong root present in section 3")
    checks.check("报告含逐字 quote 与 locator（源码 + 日志）", "src/uart_driver.c:" in md and "logs/field_uart_overflow.log:" in md and "    > " in md, "quotes + locators")
    checks.check("报告含根因 claim id 与修复验证判据", "root_cause" in md and "soak" in md and "idle_wait_tc_timeouts == 0" in md, "fix criteria")

    report_meta, report_content = report_artifact(api, final)
    checks.check("kind=report 工件存在", report_meta is not None, f"id={report_meta.get('id') if report_meta else None}")
    checks.check("报告工件正文与 run.result.data.report_markdown 完全一致", report_meta is not None and report_content == md, f"artifact={len(report_content or '')} chars vs data={len(md)} chars")

    tokens = int(usage.get("tokens") or 0)
    checks.check("usage.tokens > 0", tokens > 0, f"tokens={tokens} (in={usage.get('input_tokens')} out={usage.get('output_tokens')})")
    checks.check("usage.agent_calls >= 8", int(usage.get("agent_calls") or 0) >= 8, f"agent_calls={usage.get('agent_calls')}")
    checks.check("usage.wall_ms 已记录", usage.get("wall_ms") is not None, f"wall_ms={usage.get('wall_ms')}")
    checks.check("usage.steps >= 10", int(usage.get("steps") or 0) >= 10, f"steps={usage.get('steps')}")

    checks.check("事件流含 claim.rejected >= 1", evt.get("claim.rejected", 0) >= 1, f"count={evt.get('claim.rejected', 0)}")
    checks.check("事件流含 claim.verified >= 2", evt.get("claim.verified", 0) >= 2, f"count={evt.get('claim.verified', 0)}")
    checks.check("事件流含 run.completed >= 1", evt.get("run.completed", 0) >= 1, f"count={evt.get('run.completed', 0)}")
    checks.check("事件流含 synthesize 的多次 node.started（>=2）", sum(1 for e in events if e.get("type") == "node.started" and (e.get("payload") or {}).get("node_id") == "synthesize") >= 2, "loop visible in events")

    if approval_comment is not None:
        decisions = final.get("decisions") or []
        checks.check("人工审批记录含 approve 与意见", any(d.get("decision") == "approve" and d.get("comment") == approval_comment for d in decisions), f"decisions={len(decisions)}")
        checks.check("事件流含 decision.recorded", evt.get("decision.recorded", 0) >= 1, f"count={evt.get('decision.recorded', 0)}")

    return {
        "metrics": metrics_snapshot(final, events),
        "report_artifact_id": report_meta.get("id") if report_meta else None,
        "report_chars": len(md),
        "verified_keys": verified_keys,
        "claim_ids": {"verified": sorted(x for x in v_ids if x), "rejected": sorted(x for x in r_ids if x)},
    }


def metrics_snapshot(snap: dict[str, Any], events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    run = snap.get("run") or {}
    usage = run.get("usage") or {}
    counts = claim_counts(snap)
    return {
        "status": run.get("status"),
        "synthesize_visits": node_visits(snap, "synthesize"),
        "verify_visits": node_visits(snap, "verify_claims"),
        "review_visits": node_visits(snap, "review"),
        "revise_visits": node_visits(snap, "revise"),
        "verified": counts["verified"],
        "rejected": counts["rejected"],
        "supported_unverified": counts["supported"],
        "hypothesis": counts["hypothesis"],
        "tokens": usage.get("tokens"),
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "agent_calls": usage.get("agent_calls"),
        "tool_calls": usage.get("tool_calls"),
        "steps": usage.get("steps"),
        "wall_ms": usage.get("wall_ms"),
        "events": len(events) if events is not None else None,
    }


# ---------------------------------------------------------------------------
# scenarios
# ---------------------------------------------------------------------------


def scenario_resolved(api: Api, args: argparse.Namespace, *, title: str) -> dict[str, Any]:
    checks = Checks()
    snap = start_run(api, FIRMWARE_WORKFLOW, inputs={"scenario": "normal"}, title=title)
    run_id = snap["run"]["id"]
    gate = wait_for(api, run_id, lambda s: gate_blocker(s) is not None, args.timeout, "等待 normal 场景到达 human_gate")
    gate_checks(checks, gate)
    b = gate_blocker(gate)
    if b is None:
        return {"scenario": "resolved", "ok": False, "run_id": run_id, "workflow": FIRMWARE_WORKFLOW, "checks": checks.items, "metrics": metrics_snapshot(gate)}
    try:
        approve_gate(api, run_id, gate, APPROVAL_COMMENT)
    except ApiError as exc:
        checks.check("POST /decisions 批准 human gate", False, str(exc))
        return {"scenario": "resolved", "ok": False, "run_id": run_id, "workflow": FIRMWARE_WORKFLOW, "checks": checks.items, "metrics": metrics_snapshot(gate)}
    final = wait_terminal(api, run_id, args.timeout, "等待批准后的终态")
    events = get_events(api, run_id)
    info = final_checks(api, checks, final, events, approval_comment=APPROVAL_COMMENT)
    checks.check("批准后最终状态为 completed", run_status(final) == "completed", f"status={run_status(final)}")

    return {
        "scenario": "resolved",
        "ok": checks.ok(),
        "run_id": run_id,
        "workflow": FIRMWARE_WORKFLOW,
        "status": run_status(final),
        "checks": checks.items,
        "metrics": info.get("metrics", metrics_snapshot(final, events)),
        "report": {"artifact_id": info.get("report_artifact_id"), "chars": info.get("report_chars")},
        "verified_keys": info.get("verified_keys", []),
        "gate": {"approved": True, "comment": APPROVAL_COMMENT},
        "notes": "真实环回 1 次：synthesize 第 1 轮错误根因被 verifier rejected，第 2 轮修订后 verified → 人工批准 → report → finish。",
    }


def scenario_blocked_gate(api: Api, args: argparse.Namespace, *, title: str) -> dict[str, Any]:
    checks = Checks()
    snap = start_run(api, FIRMWARE_WORKFLOW, inputs={"scenario": "normal"}, title=title)
    run_id = snap["run"]["id"]
    gate = wait_for(api, run_id, lambda s: gate_blocker(s) is not None, args.timeout, "等待 normal 场景到达 human_gate")
    b = gate_checks(checks, gate)
    prompt = gate_prompt(gate, b) if b else ""
    options = [{"id": o.get("id"), "label": o.get("label")} for o in ((b or {}).get("options") or []) if isinstance(o, dict)]
    return {
        "scenario": "blocked-at-gate",
        "ok": checks.ok(),
        "run_id": run_id,
        "workflow": FIRMWARE_WORKFLOW,
        "status": run_status(gate),
        "checks": checks.items,
        "metrics": metrics_snapshot(gate),
        "gate": {
            "blocker_id": (b or {}).get("id"),
            "node_id": (b or {}).get("node_id"),
            "options": options,
            "prompt_chars": len(prompt),
            "approved": False,
        },
        "notes": "尚未审批：run 停在 review_gate，等待人工/UI 操作。用 --keep-server 或 --url 连接已有 server 以保留该 run。",
    }


def scenario_stuck_guide(api: Api, args: argparse.Namespace, *, title: str) -> dict[str, Any]:
    checks = Checks()
    snap = start_run(api, FIRMWARE_WORKFLOW, inputs={"scenario": "stuck"}, title=title)
    run_id = snap["run"]["id"]

    def blocked_nongate(s: dict[str, Any]) -> bool:
        return run_status(s) == "blocked" and gate_blocker(s) is None and bool(non_gate_blockers(s))

    blocked = wait_for(api, run_id, blocked_nongate, args.timeout, "等待 stuck 场景被循环护栏阻塞")
    bs = non_gate_blockers(blocked)
    b = bs[0] if bs else {}
    kind = str(b.get("kind") or "")
    checks.check("stuck 被循环护栏阻塞（loop_limit_exceeded / no_progress）", kind in ("loop_limit_exceeded", "no_progress"), f"kind={kind} node={b.get('node_id')} message={b.get('message')}")
    checks.check("阻塞发生在 synthesize 的访问上限（loop_limit）或等价的 no_progress", str(b.get("node_id") or "") in ("synthesize", "verify_claims"), f"node_id={b.get('node_id')}")
    checks.check("阻塞前已 rejected 至少 2 条错误 root_cause（重复无新证据的假设）", sum(1 for c in (blocked.get("claims") or []) if _is_bad_root(c) and c.get("status") == "rejected") >= 2, f"bad_rejected={sum(1 for c in (blocked.get('claims') or []) if _is_bad_root(c) and c.get('status') == 'rejected')}")
    checks.check("阻塞时尚无 verified 的 root_cause", not any(_is_good_root(c) and c.get("status") == "verified" for c in (blocked.get("claims") or [])), "no good root yet")
    checks.check("阻塞时 synth visits 已达到 3", node_visits(blocked, "synthesize") >= 3, f"synthesize_visits={node_visits(blocked, 'synthesize')}")
    checks.check("阻塞时 run.result 为空且无最终报告工件", (blocked.get("run") or {}).get("result") is None and not final_report_artifacts(blocked), "not finalized")
    blocked_metrics = metrics_snapshot(blocked)

    retry_body = {
        "blocker_id": b.get("id"),
        "guidance": GUIDANCE_TEXT,
        "extend": {"steps": 8, "visits": 4, "agent_calls": 6, "tokens": 50000, "wall_seconds": 120},
    }
    try:
        api.post(f"/api/v1/runs/{run_id}/retry", retry_body)
    except ApiError as exc:
        checks.check("POST /retry（带 guidance 与额度放宽）", False, str(exc))
        return {"scenario": "stuck-then-guide", "ok": False, "run_id": run_id, "workflow": FIRMWARE_WORKFLOW, "checks": checks.items, "metrics": blocked_metrics, "blocker": {"kind": kind, "node_id": b.get("node_id"), "message": b.get("message")}}

    # After retry the run must reach the human gate (not block again).
    gate = wait_for(api, run_id, lambda s: gate_blocker(s) is not None, args.timeout, "等待 retry + guidance 后到达 human_gate")
    gds = [g for g in (gate.get("guidance") or []) if g.get("message") == GUIDANCE_TEXT]
    checks.check("guidance 已记录在 run.guidance 中", bool(gds), f"guidance={len(gate.get('guidance') or [])}")
    gid = gds[-1].get("id") if gds else None
    synth_attempts = ((gate.get("nodes") or {}).get("synthesize") or {}).get("attempts") or []
    adopted = [a for a in synth_attempts if gid and gid in (((a.get("context_manifest") or {}).get("guidance_ids")) or [])]
    checks.check("guidance 进入后续 synthesize 尝试的 ContextPacket 上下文", bool(adopted), f"gid={gid}; synthesize_attempts={len(synth_attempts)}; adopted={len(adopted)}")
    last_synth_att = synth_attempts[-1] if synth_attempts else {}
    checks.check("修订的 synthesize 尝试 data.guidance_applied=true", bool((last_synth_att.get("data") or {}).get("guidance_applied")), str((last_synth_att.get("data") or {}).get("guidance_applied")))
    checks.check("恢复后 synthesize visits >= 4（第 4 次访问采纳引导）", node_visits(gate, "synthesize") >= 4, f"synthesize_visits={node_visits(gate, 'synthesize')}")
    checks.check("恢复后到达 gate 时错误根因已 rejected、正确根因已 verified", any(_is_bad_root(c) and c.get("status") == "rejected" for c in (gate.get("claims") or [])) and any(_is_good_root(c) and c.get("status") == "verified" for c in (gate.get("claims") or [])), "root verdicts at gate")
    gate_checks(checks, gate)
    b_gate = gate_blocker(gate)
    if b_gate is None:
        return {"scenario": "stuck-then-guide", "ok": False, "run_id": run_id, "workflow": FIRMWARE_WORKFLOW, "checks": checks.items, "metrics": metrics_snapshot(gate)}
    try:
        approve_gate(api, run_id, gate, APPROVAL_COMMENT)
    except ApiError as exc:
        checks.check("POST /decisions 批准 human gate", False, str(exc))
        return {"scenario": "stuck-then-guide", "ok": False, "run_id": run_id, "workflow": FIRMWARE_WORKFLOW, "checks": checks.items, "metrics": metrics_snapshot(gate)}
    final = wait_terminal(api, run_id, args.timeout, "等待批准后的终态")
    events = get_events(api, run_id)
    evt = event_counts(events)
    info = final_checks(api, checks, final, events, approval_comment=APPROVAL_COMMENT)
    checks.check("事件流含 run.retry_requested", evt.get("run.retry_requested", 0) >= 1, f"count={evt.get('run.retry_requested', 0)}")
    checks.check("事件流含 guidance.added", evt.get("guidance.added", 0) >= 1, f"count={evt.get('guidance.added', 0)}")
    checks.check("事件流含 blocker.opened 与 blocker.resolved", evt.get("blocker.opened", 0) >= 1 and evt.get("blocker.resolved", 0) >= 1, f"opened={evt.get('blocker.opened', 0)} resolved={evt.get('blocker.resolved', 0)}")
    checks.check("最终状态 completed", run_status(final) == "completed", f"status={run_status(final)}")

    return {
        "scenario": "stuck-then-guide",
        "ok": checks.ok(),
        "run_id": run_id,
        "workflow": FIRMWARE_WORKFLOW,
        "status": run_status(final),
        "checks": checks.items,
        "metrics": info.get("metrics", metrics_snapshot(final, events)),
        "report": {"artifact_id": info.get("report_artifact_id"), "chars": info.get("report_chars")},
        "verified_keys": info.get("verified_keys", []),
        "blocker": {
            "kind": kind,
            "node_id": b.get("node_id"),
            "message": b.get("message"),
            "id": b.get("id"),
            "metrics_at_block": blocked_metrics,
        },
        "guidance": {"id": gid, "message": GUIDANCE_TEXT, "adopted_in_synthesize_attempts": len(adopted)},
        "gate": {"approved": True, "comment": APPROVAL_COMMENT},
        "notes": "stuck 场景先由 loop_limit_exceeded/no_progress 阻塞；/retry + guidance 后第 4 次 synthesize 采纳引导修订，恢复并通过 gate。",
    }


def scenario_steer(api: Api, args: argparse.Namespace, *, title: str) -> dict[str, Any]:
    checks = Checks()
    snap = start_run(api, FIRMWARE_WORKFLOW, inputs={"scenario": "steer"}, title=title)
    run_id = snap["run"]["id"]

    inflight = wait_for(
        api,
        run_id,
        lambda s: ((s.get("nodes") or {}).get("synthesize") or {}).get("status") == "running",
        timeout=min(args.timeout, 30.0),
        desc="等待 synthesize 第 1 次尝试运行中（steer 窗口）",
    )
    synth_node = (inflight.get("nodes") or {}).get("synthesize") or {}
    checks.check("steer 时 run=running 且 synthesize 在途（visit 1）", run_status(inflight) == "running" and synth_node.get("status") == "running", f"run={run_status(inflight)} synth={synth_node.get('status')} visits={synth_node.get('visits')}")
    inflight_visit = int(synth_node.get("visits") or 0)
    steer_resp = api.post(
        f"/api/v1/runs/{run_id}/steer",
        {"message": GUIDANCE_TEXT, "author": "demo-dev", "interrupt": False},
    )
    checks.check("运行中 POST /steer 被接受（非终态）", isinstance(steer_resp, dict) and (steer_resp.get("run") or {}).get("id") == run_id, "steer accepted")
    paused_ok = False
    try:
        api.post(f"/api/v1/runs/{run_id}/pause", {"reason": "demo: 运行中暂停（验证 steer 排队后 resume 生效）"})
        paused = wait_for(api, run_id, lambda s: run_status(s) == "paused", timeout=min(args.timeout, 30.0), desc="等待 pause 生效（在途 synthesize 收尾）")
        paused_ok = run_status(paused) == "paused"
        checks.check("pause 生效：在途 attempt 收尾后 run=paused", paused_ok, f"status={run_status(paused)}")
        if paused_ok:
            resumed = api.post(f"/api/v1/runs/{run_id}/resume", {})
            checks.check("POST /resume 被接受", isinstance(resumed, dict) and (resumed.get("run") or {}).get("id") == run_id, "resume accepted")
    except (ApiError, DemoError) as exc:
        checks.check("pause/resume 演示成功（运行中暂停→恢复）", False, str(exc))

    gate = wait_for(api, run_id, lambda s: gate_blocker(s) is not None, args.timeout, "等待 steer 后到达 human_gate")
    gds = [g for g in (gate.get("guidance") or []) if g.get("message") == GUIDANCE_TEXT]
    gid = gds[-1].get("id") if gds else None
    checks.check("steer 的 guidance 已记录", bool(gds), f"guidance={len(gate.get('guidance') or [])}")
    attempts = ((gate.get("nodes") or {}).get("synthesize") or {}).get("attempts") or []
    adopted = [a for a in attempts if gid and gid in (((a.get("context_manifest") or {}).get("guidance_ids")) or [])]
    checks.check("steer 的 guidance 进入后续 synthesize 上下文（下一次访问生效）", bool(adopted), f"gid={gid}; attempts={len(attempts)}; adopted={len(adopted)}")
    last_att = attempts[-1] if attempts else {}
    checks.check("采纳引导的 synthesize 尝试 data.guidance_applied=true", bool((last_att.get("data") or {}).get("guidance_applied")), str((last_att.get("data") or {}).get("guidance_applied")))
    checks.check("steer 后 synthesize visits >= 2", node_visits(gate, "synthesize") >= 2, f"synthesize_visits={node_visits(gate, 'synthesize')}")
    checks.check("gate 时正确根因已 verified、错误根因已 rejected", any(_is_good_root(c) and c.get("status") == "verified" for c in (gate.get("claims") or [])) and any(_is_bad_root(c) and c.get("status") == "rejected" for c in (gate.get("claims") or [])), "root verdicts")
    gate_checks(checks, gate)
    b = gate_blocker(gate)
    if b is None:
        return {"scenario": "steer", "ok": False, "run_id": run_id, "workflow": FIRMWARE_WORKFLOW, "checks": checks.items, "metrics": metrics_snapshot(gate)}
    try:
        approve_gate(api, run_id, gate, APPROVAL_COMMENT)
    except ApiError as exc:
        checks.check("POST /decisions 批准 human gate", False, str(exc))
        return {"scenario": "steer", "ok": False, "run_id": run_id, "workflow": FIRMWARE_WORKFLOW, "checks": checks.items, "metrics": metrics_snapshot(gate)}
    final = wait_terminal(api, run_id, args.timeout, "等待批准后的终态")
    events = get_events(api, run_id)
    evt = event_counts(events)
    info = final_checks(api, checks, final, events, approval_comment=APPROVAL_COMMENT)
    checks.check("事件流含 run.paused 与 run.resumed", evt.get("run.paused", 0) >= 1 and evt.get("run.resumed", 0) >= 1, f"paused={evt.get('run.paused', 0)} resumed={evt.get('run.resumed', 0)}")
    checks.check("事件流含 guidance.added（steer）", evt.get("guidance.added", 0) >= 1, f"count={evt.get('guidance.added', 0)}")
    checks.check("最终状态 completed", run_status(final) == "completed", f"status={run_status(final)}")

    return {
        "scenario": "steer",
        "ok": checks.ok(),
        "run_id": run_id,
        "workflow": FIRMWARE_WORKFLOW,
        "status": run_status(final),
        "checks": checks.items,
        "metrics": info.get("metrics", metrics_snapshot(final, events)),
        "report": {"artifact_id": info.get("report_artifact_id"), "chars": info.get("report_chars")},
        "verified_keys": info.get("verified_keys", []),
        "steer": {"sent_while": "running", "synthesize_visit_inflight": inflight_visit, "guidance_id": gid, "adopted_in_synthesize_attempts": len(adopted), "paused_resumed": paused_ok},
        "gate": {"approved": True, "comment": APPROVAL_COMMENT},
        "notes": "运行中（synthesize 第 1 次尝试在途）发送 queue-mode steer → pause（在途收尾）→ resume → 下一次 synthesize 上下文采纳引导并修订 → gate → report。",
    }


def scenario_minimal(api: Api, args: argparse.Namespace, *, title: str) -> dict[str, Any]:
    checks = Checks()
    snap = start_run(api, MINIMAL_WORKFLOW, title=title)
    run_id = snap["run"]["id"]
    gate = wait_for(api, run_id, lambda s: gate_blocker(s) is not None, args.timeout, "等待 minimal-review 到达 human_gate")
    b = gate_blocker(gate)
    checks.check("minimal-review 停在 human_gate", run_status(gate) == "blocked" and b is not None, f"status={run_status(gate)}")
    checks.check("review 经环回访问 >=2 次（needs_rework → revise → approved）", node_visits(gate, "review") >= 2, f"review_visits={node_visits(gate, 'review')}")
    checks.check("revise 被访问 >=1 次", node_visits(gate, "revise") >= 1, f"revise_visits={node_visits(gate, 'revise')}")
    checks.check("review 最后一次 outcome 为 approved", ((gate.get("nodes") or {}).get("review") or {}).get("last_outcome") == "approved", str(((gate.get("nodes") or {}).get("review") or {}).get("last_outcome")))
    checks.check("state.draft_revised=true 且 revised_draft 进入 gate prompt", (gate.get("run") or {}).get("state", {}).get("draft_revised") is True and "修订稿" in gate_prompt(gate, b), "revised draft in state/prompt")
    checks.check("minimal-review 无证据 claim（只有审阅循环）", not (gate.get("claims") or []), f"claims={len(gate.get('claims') or [])}")
    if b is not None:
        options = [o.get("id") for o in (b.get("options") or []) if isinstance(o, dict)]
        checks.check("gate 选项含 approve/reject", "approve" in options and "reject" in options, f"options={options}")
        try:
            approve_gate(api, run_id, gate, MINIMAL_APPROVAL_COMMENT)
        except ApiError as exc:
            checks.check("POST /decisions 批准 human gate", False, str(exc))
    final = wait_terminal(api, run_id, args.timeout, "等待 minimal-review 终态")
    events = get_events(api, run_id)
    evt = event_counts(events)
    checks.check("minimal-review 最终 completed", run_status(final) == "completed", f"status={run_status(final)}")
    checks.check("state.draft_revised 保留为 true", (final.get("run") or {}).get("state", {}).get("draft_revised") is True, "state.draft_revised")
    checks.check("事件流含 decision.recorded 与 run.completed", evt.get("decision.recorded", 0) >= 1 and evt.get("run.completed", 0) >= 1, f"decision={evt.get('decision.recorded', 0)} completed={evt.get('run.completed', 0)}")
    return {
        "scenario": "minimal",
        "ok": checks.ok(),
        "run_id": run_id,
        "workflow": MINIMAL_WORKFLOW,
        "status": run_status(final),
        "checks": checks.items,
        "metrics": metrics_snapshot(final, events),
        "gate": {"approved": True, "comment": MINIMAL_APPROVAL_COMMENT},
        "notes": "最小教程：review(needs_rework) → revise → review(approved) → human_gate → end。",
    }


SCENARIO_FUNCS: dict[str, Callable[..., dict[str, Any]]] = {
    "resolved": scenario_resolved,
    "blocked-at-gate": scenario_blocked_gate,
    "stuck-then-guide": scenario_stuck_guide,
    "steer": scenario_steer,
    "minimal": scenario_minimal,
}
ALL_SCENARIOS = ["resolved", "blocked-at-gate", "stuck-then-guide", "steer", "minimal"]


# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------


def print_scenario_result(res: dict[str, Any], *, as_json: bool) -> None:
    stream = sys.stderr if as_json else sys.stdout
    if as_json:
        return
    mark = "OK " if res.get("ok") else "FAIL"
    m = res.get("metrics") or {}
    print(f"\n[{mark}] scenario={res.get('scenario')}  run_id={res.get('run_id')}  status={res.get('status')}", file=stream, flush=True)
    if res.get("error"):
        print(f"  error: {res['error']}", file=stream)
    print(
        "  metrics: synthesize_visits={} verify_visits={} verified={} rejected={} tokens={} agent_calls={} steps={} wall_ms={} events={}".format(
            m.get("synthesize_visits"), m.get("verify_visits"), m.get("verified"), m.get("rejected"),
            m.get("tokens"), m.get("agent_calls"), m.get("steps"), m.get("wall_ms"), m.get("events"),
        ),
        file=stream,
    )
    if res.get("report"):
        print(f"  report: artifact={res['report'].get('artifact_id')} chars={res['report'].get('chars')}", file=stream)
    if res.get("blocker"):
        b = res["blocker"]
        print(f"  blocker: kind={b.get('kind')} node={b.get('node_id')} message={b.get('message')}", file=stream)
    if res.get("guidance"):
        g = res["guidance"]
        print(f"  guidance: id={g.get('id')} adopted_in_synthesize_attempts={g.get('adopted_in_synthesize_attempts')}", file=stream)
    failed = [c for c in (res.get("checks") or []) if not c["ok"]]
    print(f"  checks: {len(res.get('checks') or []) - len(failed)}/{len(res.get('checks') or [])} passed", file=stream, flush=True)
    for c in failed:
        print(f"    [FAIL] {c['name']} :: {c['detail']}", file=stream)


def print_human_summary(summary: dict[str, Any]) -> None:
    print("\n" + "=" * 78)
    ok = summary.get("ok")
    results = summary.get("scenarios") or []
    passed = sum(1 for r in results if r.get("ok"))
    print(f"AgentLoom firmware demo — {'全部通过' if ok else '存在失败'}（{passed}/{len(results)} 场景）")
    print(f"server: {summary.get('server', {}).get('url')}  (managed={summary.get('server', {}).get('managed')})")
    srv = summary.get("server") or {}
    if srv.get("data_dir"):
        print(f"data_dir: {srv['data_dir']}")
    print("-" * 78)
    for r in results:
        m = r.get("metrics") or {}
        print(f"  {'OK  ' if r.get('ok') else 'FAIL'} {r.get('scenario'):<18} run_id={r.get('run_id')}  status={r.get('status')}  synth_visits={m.get('synthesize_visits')} verified={m.get('verified')} rejected={m.get('rejected')} tokens={m.get('tokens')}")
        if r.get("error"):
            print(f"       error: {r['error']}")
        if r.get("scenario") in ("blocked-at-gate",) and r.get("run_id"):
            print(f"       → 停在 human_gate 未审批；请在 UI 中打开该 run，或 POST /api/v1/runs/{r['run_id']}/decisions")
        if r.get("scenario") == "blocked-at-gate" and r.get("gate", {}).get("blocker_id"):
            print(f"       → blocker_id={r['gate']['blocker_id']}  options={[o.get('id') for o in (r['gate'].get('options') or [])]}")
    print("-" * 78)
    if not summary.get("ok"):
        print("失败断言：")
        for r in results:
            for c in (r.get("checks") or []):
                if not c["ok"]:
                    print(f"  - [{r.get('scenario')}] {c['name']} :: {c['detail']}")
    print(f"总耗时: {summary.get('elapsed_s')}s")
    if not srv.get("managed") and srv.get("url"):
        print(f"已连接的外部 server 保持运行；run 已保留：{srv['url']}")
    elif srv.get("kept"):
        print(f"server 保持运行（Ctrl+C 停止）：{srv.get('url')}")
    elif srv.get("managed"):
        print("本次使用临时 data_dir，服务已停止并清理（如需在 UI 查看，请用 --url 连接已有 server 或 --keep-server）。")
    print("=" * 78)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="run_demo.py",
        description="AgentLoom firmware-defect-triage demo driver (managed or existing server).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="See docs/demo-walkthrough.md for the full walkthrough.",
    )
    p.add_argument("--scenario", choices=[*SCENARIO_FUNCS.keys(), "all"], default="resolved",
                   help="要运行的演示场景（默认 resolved；all=依次运行全部 5 个）")
    p.add_argument("--url", default=None,
                   help="连接已运行的 AgentLoom server（如 http://127.0.0.1:8765）；缺省时自动启动被管理的子进程 server")
    p.add_argument("--config", default=str(DEFAULT_CONFIG), help="agentloom.yaml 路径（默认仓库根）")
    p.add_argument("--port", type=int, default=None,
                   help="被管理 server 的端口；缺省 resolved 等场景用空闲端口，--serve-only/--keep-server 用 8765")
    p.add_argument("--host", default=DEFAULT_HOST, help="监听地址（默认 127.0.0.1）")
    p.add_argument("--data-dir", default=None,
                   help="覆盖 data_dir；缺省时普通场景用临时目录（退出清理），--serve-only/--keep-server 用配置的 data_dir")
    p.add_argument("--serve-only", action="store_true", help="只启动并保持 server（用配置 data_dir；默认端口 8765），跑一个 run 也不做")
    p.add_argument("--keep-server", "--keep-alive", dest="keep_server", action="store_true",
                   help="场景跑完后保持 server 运行直到 Ctrl+C（并用配置 data_dir 保留 run；便于 UI/人工继续操作）")
    p.add_argument("--json", action="store_true", help="stdout 只输出 JSON 摘要（人类可读日志走 stderr）")
    p.add_argument("--token", default=os.environ.get("AGENTLOOM_TOKEN") or None,
                   help="API token（默认读 AGENTLOOM_TOKEN）；配置了 auth_token_env 时使用")
    p.add_argument("--timeout", type=float, default=90.0, help="单次等待（到 gate / blocked / 终态）超时秒数，默认 90")
    p.add_argument("--quiet", action="store_true", help="不打印每场景的检查明细（仅摘要）")
    return p.parse_args(argv)


def wait_for_sigint(message: str) -> None:
    try:
        print(message, flush=True)
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，正在停止…", flush=True)


def run_one(scenario: str, api: Api, args: argparse.Namespace) -> dict[str, Any]:
    title = f"demo · {scenario}"
    if scenario == "blocked-at-gate":
        title = "demo · blocked-at-gate（待人工审批）"
    func = SCENARIO_FUNCS[scenario]
    try:
        return func(api, args, title=title)
    except ApiError as exc:
        return {"scenario": scenario, "ok": False, "run_id": None, "status": "error", "error": f"API 错误：{exc}", "checks": []}
    except DemoError as exc:
        return {"scenario": scenario, "ok": False, "run_id": None, "status": "error", "error": str(exc), "checks": []}
    except Exception as exc:  # keep the demo report JSON-able; include traceback in non-JSON mode
        import traceback

        return {"scenario": scenario, "ok": False, "run_id": None, "status": "error", "error": f"{type(exc).__name__}: {exc}", "checks": [], "traceback": traceback.format_exc()}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    started = time.monotonic()
    handle: ServerHandle | None = None
    summary: dict[str, Any] = {"ok": False, "scenarios": [], "server": {}}
    exit_code = 2

    def emit_progress(msg: str) -> None:
        print(msg, file=sys.stderr if args.json else sys.stdout, flush=True)

    try:
        if args.url:
            handle, api = connect_existing(args)
            emit_progress(f"[demo] 连接已有 server: {handle.base_url}")
        else:
            handle, api = start_managed_server(args)
            emit_progress(f"[demo] 已启动 server: {handle.base_url}  (ui={handle.ui_url})")
            if args.serve_only:
                pass

        server_info: dict[str, Any] = {
            "url": handle.base_url,
            "ui_url": handle.ui_url,
            "managed": handle.proc is not None,
            "port": handle.port,
            "data_dir": str(handle.data_dir) if handle.data_dir else "(config data_dir / .agentloom)",
            "kept": False,
        }
        summary["server"] = server_info

        if args.serve_only:
            if args.url:
                raise DemoError("--serve-only 不能与 --url 同用：--serve-only 用于启动并保持被管理 server")
            data_note = str(handle.data_dir) if handle.data_dir else "配置中的 data_dir（默认 .agentloom）"
            banner = (
                "\n" + "=" * 78 + "\n"
                f"AgentLoom demo server 已就绪：{handle.ui_url}\n"
                f"API: {handle.base_url}/api/v1   data_dir: {data_note}\n"
                "在另一个终端运行场景（run 会保留在本服务中，供 UI / 人工操作）：\n"
                f"  python scripts/run_demo.py --url {handle.base_url} --scenario resolved\n"
                f"  python scripts/run_demo.py --url {handle.base_url} --scenario blocked-at-gate\n"
                f"  python scripts/run_demo.py --url {handle.base_url} --scenario all\n"
                "或在 UI 里选择工作流 firmware-defect-triage / minimal-review 一键启动。\n"
                "保持运行中；按 Ctrl+C 停止 server。\n" + "=" * 78
            )
            wait_for_sigint(banner)
            exit_code = 0
            return exit_code

        scenarios = ALL_SCENARIOS if args.scenario == "all" else [args.scenario]
        results: list[dict[str, Any]] = []
        for sc in scenarios:
            emit_progress(f"\n[demo] 运行场景：{sc} …")
            res = run_one(sc, api, args)
            results.append(res)
            if not args.quiet:
                print_scenario_result(res, as_json=args.json)
            elif args.json:
                print(f"[demo] scenario={sc} ok={res.get('ok')} run_id={res.get('run_id')}", file=sys.stderr, flush=True)
        summary["scenarios"] = results
        summary["ok"] = all(bool(r.get("ok")) for r in results) and bool(results)
        summary["elapsed_s"] = round(time.monotonic() - started, 2)
        exit_code = 0 if summary["ok"] else 1

        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print_human_summary(summary)

        if args.keep_server and handle.proc is not None and exit_code == 0:
            handle.kept = True
            server_info["kept"] = True
            run_ids = [r.get("run_id") for r in results if r.get("run_id")]
            msg = (
                "\n" + "=" * 78 + "\n"
                f"server 保持运行：{handle.ui_url}\n"
                f"run ids: {', '.join(run_ids)}\n"
                f"data_dir: {server_info['data_dir']}\n"
                "现在可以在 UI 中查看证据账本/循环/阻塞，或继续人工审批/steer/retry。\n"
                "按 Ctrl+C 停止 server（run 数据保留在 data_dir 中）。\n" + "=" * 78
            )
            wait_for_sigint(msg)
            exit_code = 0
        elif args.keep_server and handle.proc is None:
            emit_progress("[demo] --keep-server 对 --url 的外部 server 无作用：该 server 由调用者管理，会继续运行。")
        return exit_code

    except DemoError as exc:
        print(f"\n[demo] 失败：{exc}", file=sys.stderr if args.json else sys.stdout)
        summary["error"] = str(exc)
        summary["elapsed_s"] = round(time.monotonic() - started, 2)
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        exit_code = 2
        return exit_code
    except KeyboardInterrupt:
        print("\n[demo] 已中断。", file=sys.stderr)
        exit_code = 130
        return exit_code
    finally:
        if handle is not None:
            handle.stop()


if __name__ == "__main__":
    raise SystemExit(main())
