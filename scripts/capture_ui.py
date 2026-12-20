#!/usr/bin/env python3
"""AgentLoom · 任务控制台 — 截图与浏览器 UAT 脚本（零第三方依赖，除本机已装的 websockets）。

默认行为（推荐，真实后端 + demo 数据）：
  1. 用本机 Chrome/Edge headless + CDP 打开真实控制面；
  2. 截取 `docs/assets/dashboard-completed.png`（完成态）与 `dashboard-blocked.png`（human gate 阻塞态）；
  3. 额外截图：`dashboard-stuck.png`（非 gate 阻塞 / retry）、`dashboard-inspector.png`（Context manifest）、
     `dashboard-newrun.png`（新建运行弹窗）、`dashboard-artifact.png`（工件预览弹窗）；
  4. 不做数据变更（不点击控制按钮）。可重复运行。

常用命令：
  python scripts/capture_ui.py --base-url http://127.0.0.1:8765
  python scripts/capture_ui.py --base-url http://127.0.0.1:8765 --uat
  python scripts/capture_ui.py --base-url http://127.0.0.1:8765 --also-1440
  python scripts/capture_ui.py --mock                      # 离线视觉回归：启动临时静态服务器 + ?mock=1
  python scripts/capture_ui.py --base-url http://127.0.0.1:8765 --write-mock web/mock_snapshot.json

交互 UAT（--uat，建议在截图之后执行，因为会新建若干 run）：
  * 首页/运行列表、深链 ?run=、点击节点切换详情、attempt 展开、Context manifest；
  * 证据账本分组/筛选、artifact 预览弹窗、事件流排序、工件 tab；
  * 新建运行（改 bug_report / scenario=stuck / 标题）→ 循环上限阻塞 → 补充引导重试 → human gate → 批准 → 完成；
  * 运行中 Steer（带“中断当前步骤并用引导重跑”）；
  * 暂停 → 已暂停 → 恢复；阻塞态取消（确认弹窗）→ cancelled；
  * 顶部按钮可见性/禁用状态断言、全程 console error 收集。

依赖：Python 3.11 标准库；`websockets`（本机已装，仅用其同步客户端）。
本脚本不联网（只访问本机 127.0.0.1），不修改业务代码，不依赖 Playwright/Selenium。
"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
DEFAULT_OUT_DIR = ROOT / "docs" / "assets"
DEFAULT_MOCK = WEB_DIR / "mock_snapshot.json"

# Keep Chinese log lines readable when stdout is piped (e.g. PowerShell / CI capture).
try:
    if not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

TERMINAL = {"completed", "failed", "cancelled"}


# ──────────────────────────────────────────────────────────────────────────────
#  Helpers
# ──────────────────────────────────────────────────────────────────────────────
def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http_json(base: str, path: str, method: str = "GET", body: Any = None, timeout: float = 30) -> Any:
    url = base.rstrip("/") + "/api/v1" + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"HTTP {exc.code} {method} {path}: {detail}") from exc


def find_browser(explicit: str | None = None) -> str:
    cands: list[str] = []
    if explicit:
        cands.append(explicit)
    if os.environ.get("CHROME_PATH"):
        cands.append(os.environ["CHROME_PATH"])
    cands += [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/microsoft-edge",
    ]
    for c in cands:
        if c and Path(c).is_file():
            return str(c)
    for name in ("google-chrome", "chrome", "chromium", "chromium-browser", "msedge", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError("找不到本机 Chrome/Edge，可用 --chrome 指定可执行文件路径（或设置 CHROME_PATH）")


class CDPError(RuntimeError):
    pass


# ──────────────────────────────────────────────────────────────────────────────
#  Minimal Chrome DevTools Protocol client (synchronous websockets)
# ──────────────────────────────────────────────────────────────────────────────
class CDP:
    def __init__(self, chrome: str, width: int = 1600, height: int = 1000, dsf: float = 2):
        self.chrome = chrome
        self.width = width
        self.height = height
        self.dsf = dsf
        self.proc: subprocess.Popen | None = None
        self.ws = None
        self.profile: Path | None = None
        self._id = 0
        self.exceptions: list[str] = []
        self.console_errors: list[str] = []
        self.console_warnings: list[str] = []

    def start(self) -> None:
        try:
            from websockets.sync.client import connect
        except Exception as exc:  # pragma: no cover
            raise RuntimeError("缺少 websockets 库（pip install websockets）") from exc
        port = free_port()
        self.profile = Path(tempfile.mkdtemp(prefix="agentloom-ui-"))
        args = [
            self.chrome,
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-sync",
            "--mute-audio",
            "--disable-features=Translate,OptimizationHints,MediaRouter",
            "--force-color-profile=srgb",
            "--lang=zh-CN",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={self.profile}",
            f"--window-size={self.width},{self.height}",
            "about:blank",
        ]
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base = f"http://127.0.0.1:{port}"
        deadline = time.time() + 25
        while time.time() < deadline:
            try:
                urllib.request.urlopen(base + "/json/version", timeout=1).read()
                break
            except Exception:
                time.sleep(0.15)
        else:
            raise RuntimeError("Chrome DevTools 端口未就绪（headless 启动失败？）")
        pages: list[dict] = []
        for _ in range(60):
            try:
                targets = json.loads(urllib.request.urlopen(base + "/json", timeout=2).read())
                pages = [t for t in targets if t.get("type") == "page"]
                if pages:
                    break
            except Exception:
                pass
            time.sleep(0.1)
        if not pages:
            raise RuntimeError("Chrome 没有可用 page target")
        self.ws = connect(pages[0]["webSocketDebuggerUrl"], max_size=200 * 1024 * 1024, open_timeout=15)
        self.call("Runtime.enable")
        self.call("Page.enable")
        self.call("Log.enable")
        self.set_viewport(self.width, self.height, self.dsf)

    # -- messages ------------------------------------------------------------
    def _drain(self, msg: dict) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "Runtime.exceptionThrown":
            d = params.get("exceptionDetails") or {}
            desc = ((d.get("exception") or {}).get("description") or d.get("text") or "exception").strip()
            self.exceptions.append(desc.splitlines()[0][:600])
        elif method == "Runtime.consoleAPICalled":
            typ = params.get("type")
            if typ in ("error", "warning", "assert"):
                text = " ".join(
                    str(a.get("value", a.get("description", ""))) for a in (params.get("args") or [])
                ).strip()[:700]
                (self.console_errors if typ in ("error", "assert") else self.console_warnings).append(text)
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if entry.get("level") == "error":
                url = entry.get("url") or ""
                text = entry.get("text") or ""
                if "favicon" not in url.lower() and "favicon" not in text.lower():
                    self.console_errors.append((text or url)[:500])

    def call(self, method: str, params: dict | None = None, timeout: float = 60) -> dict:
        if self.ws is None:
            raise CDPError("CDP 尚未连接")
        self._id += 1
        call_id = self._id
        self.ws.send(json.dumps({"id": call_id, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            remaining = max(0.05, deadline - time.time())
            try:
                raw = self.ws.recv(timeout=remaining)
            except TimeoutError:
                break
            msg = json.loads(raw)
            if msg.get("id") == call_id:
                if "error" in msg:
                    raise CDPError(f"{method} 失败：{msg['error']}")
                return msg.get("result") or {}
            self._drain(msg)
        raise CDPError(f"等待 CDP 响应超时：{method}")

    def eval(self, expr: str, await_promise: bool = True) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": True,
            },
        )
        if "exceptionDetails" in res:
            d = res["exceptionDetails"]
            desc = ((d.get("exception") or {}).get("description") or d.get("text") or "")
            raise CDPError("页面 JS 异常：" + str(desc)[:600])
        return (res.get("result") or {}).get("value")

    def set_viewport(self, width: int, height: int, dsf: float) -> None:
        self.width, self.height, self.dsf = width, height, dsf
        self.call(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": width,
                "height": height,
                "deviceScaleFactor": dsf,
                "mobile": False,
                "screenWidth": width,
                "screenHeight": height,
            },
        )

    def wait_for(self, expr: str, timeout: float = 30, label: str | None = None, interval: float = 0.12) -> Any:
        start = time.time()
        last_err = ""
        while time.time() - start < timeout:
            try:
                v = self.eval(expr)
                if v:
                    return v
            except CDPError as exc:
                last_err = str(exc)
            time.sleep(interval)
        snapshot = ""
        try:
            snapshot = json.dumps(
                self.eval(
                    "({url: location.pathname + location.search, ready: document.body && document.body.dataset.ready,"
                    " status: document.body && document.body.dataset.status, run: document.body && document.body.dataset.run,"
                    " modal: !!document.querySelector('.modal'), text: document.body ? document.body.innerText.slice(0, 260) : ''})"
                ),
                ensure_ascii=False,
            )
        except Exception:
            pass
        raise CDPError(f"wait_for 超时（{label or expr}）：{snapshot} {last_err}")

    def navigate(self, url: str, run_id: str | None = None, settle: float = 0.8, expect_sse: bool = False) -> None:
        """Navigate and wait for the console to finish loading the requested run."""
        try:
            self.eval("window.__navMarker = 1")
        except Exception:
            pass
        self.call("Page.navigate", {"url": url})
        cond = (
            "typeof window.__navMarker === 'undefined' && document.readyState === 'complete' && !!document.body"
            " && document.body.dataset.ready === '1' && document.body.dataset.graphReady === '1'"
            " && document.body.dataset.status !== 'loading' && document.body.dataset.status !== 'error'"
        )
        if run_id:
            cond += " && document.body.dataset.run === " + json.dumps(run_id)
        self.wait_for(cond, timeout=35, label="console ready " + (run_id or url))
        if expect_sse:
            try:
                self.wait_for(
                    "['live','ended'].includes(document.body.dataset.connection || '')",
                    timeout=8,
                    label="SSE live",
                )
            except CDPError:
                pass
        if settle:
            time.sleep(settle)

    def screenshot(self, path: Path) -> int:
        res = self.call(
            "Page.captureScreenshot",
            {"format": "png", "fromSurface": True, "captureBeyondViewport": False},
        )
        data = base64.b64decode(res["data"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return len(data)

    def console_problem_count(self) -> int:
        return len(self.exceptions) + len(self.console_errors)

    def close(self) -> None:
        try:
            if self.ws is not None:
                self.ws.close()
        except Exception:
            pass
        self.ws = None
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=6)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None
        if self.profile is not None:
            shutil.rmtree(self.profile, ignore_errors=True)
            self.profile = None


# ──────────────────────────────────────────────────────────────────────────────
#  Mock mode: tiny static server for web/ (still no network)
# ──────────────────────────────────────────────────────────────────────────────
class _StaticHandler(SimpleHTTPRequestHandler):
    def translate_path(self, path: str) -> str:  # noqa: D401
        raw = urllib.parse.unquote(path.split("?", 1)[0].split("#", 1)[0])
        if raw in ("/", "/index.html"):
            rel = "index.html"
        elif raw.startswith("/assets/"):
            rel = raw[len("/assets/"):]
        else:
            rel = raw.lstrip("/")
        candidate = (WEB_DIR / rel).resolve()
        try:
            candidate.relative_to(WEB_DIR.resolve())
        except ValueError:
            return str(WEB_DIR / "__forbidden__")
        return str(candidate)

    def log_message(self, fmt: str, *args: Any) -> None:  # silence access logs
        return


class StaticMockServer:
    def __init__(self) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _StaticHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass


def page_url(base: str, run_id: str | None = None, mock: bool = False) -> str:
    q = []
    if run_id:
        q.append("run=" + urllib.parse.quote(run_id))
    if mock:
        q.append("mock=1")
    return base.rstrip("/") + "/" + ("?" + "&".join(q) if q else "")


# ──────────────────────────────────────────────────────────────────────────────
#  Run resolution
# ──────────────────────────────────────────────────────────────────────────────
def _has_gate(run: dict) -> bool:
    return any(b.get("kind") == "human_gate" for b in (run.get("open_blockers") or []))


def resolve_runs(base: str, args: argparse.Namespace, mock_data: dict | None = None) -> dict[str, str | None]:
    if mock_data is not None:
        runs = mock_data.get("runs") or []
    else:
        runs = http_json(base, "/runs?limit=100").get("runs") or []
    if not runs:
        raise RuntimeError("控制面没有运行记录；先用 run_demo.py 或 POST /api/v1/runs 生成 demo run")

    def rank(r: dict, kind: str) -> int:
        """Prefer curated demo runs over auto-generated UAT runs when auto-picking."""
        title = str(r.get("title") or "")
        score = 0
        if title.startswith("UAT") or "UAT ·" in title or "UAT 新建" in title:
            score -= 100
        if kind == "completed":
            if "批准" in title:
                score += 20
            if "根因" in title:
                score += 5
        elif kind == "blocked":
            if "待人工审批" in title:
                score += 20
            if "正常路径" in title:
                score += 5
        elif kind == "stuck":
            if "stuck" in title.lower():
                score += 10
            if "无进展" in title:
                score += 10
        score += min(8, len(str(r.get("summary") or "")) // 30)
        return score

    def pick(explicit: str | None, pred, kind: str) -> str | None:
        if explicit:
            if runs and not any(r["id"] == explicit for r in runs):
                try:
                    if mock_data is None:
                        http_json(base, "/runs/" + urllib.parse.quote(explicit))
                    elif explicit not in (mock_data.get("snapshots") or {}):
                        raise KeyError(explicit)
                except Exception as exc:
                    raise RuntimeError(f"找不到指定的运行：{explicit}（{exc}）") from exc
            return explicit
        cands = [r for r in runs if pred(r)]
        if not cands:
            return None
        cands.sort(key=lambda r: rank(r, kind), reverse=True)
        return cands[0]["id"]

    completed = pick(args.completed_run, lambda r: r.get("status") == "completed", "completed")
    blocked = pick(args.blocked_run, lambda r: r.get("status") == "blocked" and _has_gate(r), "blocked")
    stuck = pick(args.stuck_run, lambda r: r.get("status") == "blocked" and not _has_gate(r), "stuck")
    return {"completed": completed, "blocked": blocked, "stuck": stuck, "all": [r["id"] for r in runs]}


# ──────────────────────────────────────────────────────────────────────────────
#  Screenshots
# ──────────────────────────────────────────────────────────────────────────────
LAYOUT_PROBE = """(() => {
  const q = (s) => document.querySelector(s);
  const rect = (s) => { const el = q(s); if (!el) return null; const r = el.getBoundingClientRect(); return [Math.round(r.top), Math.round(r.bottom), Math.round(r.height)]; };
  const n = q('#graphNodes');
  return {
    run: document.body.dataset.run, status: document.body.dataset.status, conn: document.body.dataset.connection,
    title: q('#runTitle') ? q('#runTitle').innerText : '',
    viewport: [window.innerWidth, window.innerHeight],
    mainScroll: [q('#main').scrollHeight, q('#main').clientHeight],
    head: rect('#runHead'), result: rect('#resultLine'), blocker: rect('#blockerSlot'), graph: rect('#graphPanel'),
    lower: rect('#lower'), steer: rect('#steerBar'),
    nodes: document.querySelectorAll('.gnode').length, edges: document.querySelectorAll('.edge').length,
    claims: document.querySelectorAll('.claim').length, events: document.querySelectorAll('.event').length,
    artifacts: q('#artifactCount') ? q('#artifactCount').innerText : '0',
    selected: q('.gnode.is-selected') ? q('.gnode.is-selected').dataset.nodeId : null,
    zoom: q('#zoomFitBtn') ? q('#zoomFitBtn').innerText : '',
    graphScroll: q('#main') ? [q('#main').scrollTop, q('#main').scrollHeight, q('#main').clientHeight] : null,
    lowerScroll: [q('#ledgerBody') ? q('#ledgerBody').scrollHeight : 0, q('#ledgerBody') ? q('#ledgerBody').clientHeight : 0],
    inspectorScroll: [q('#inspectorBody') ? q('#inspectorBody').scrollHeight : 0, q('#inspectorBody') ? q('#inspectorBody').clientHeight : 0],
    domReady: document.body.dataset.ready
  };
})()"""


def capture_shot(
    cdp: CDP,
    base: str,
    run_id: str,
    out_path: Path,
    *,
    width: int,
    height: int,
    dsf: float,
    mock: bool,
    before: str | None = None,
    wait_expr: str | None = None,
    settle: float = 0.9,
    label: str = "",
) -> dict:
    cdp.set_viewport(width, height, dsf)
    cdp.navigate(page_url(base, run_id, mock), run_id=run_id, settle=settle, expect_sse=not mock)
    if before:
        cdp.eval(before)
    if wait_expr:
        cdp.wait_for(wait_expr, timeout=20, label=label or "before-shot condition")
        time.sleep(0.45)
    metrics = cdp.eval(LAYOUT_PROBE)
    size = cdp.screenshot(out_path)
    try:
        rel = out_path.resolve().relative_to(ROOT.resolve())
    except ValueError:
        rel = out_path
    print(f"  [shot] {label or out_path.name}: {rel}  ·  {size / 1024:.0f} KB  ·  viewport {width}x{height} @ {dsf}x  ·  PNG {int(width * dsf)}x{int(height * dsf)}")
    print(
        f"         run={metrics.get('run')} status={metrics.get('status')} conn={metrics.get('conn')}"
        f" nodes={metrics.get('nodes')} edges={metrics.get('edges')} claims={metrics.get('claims')}"
        f" events={metrics.get('events')} selected={metrics.get('selected')} zoom={metrics.get('zoom')}"
        f" mainScroll={metrics.get('mainScroll')} lower={metrics.get('lower')}"
    )
    return {"path": str(out_path), "label": label or out_path.name, "png": [int(width * dsf), int(height * dsf)], "viewport": [width, height], "dsf": dsf, "bytes": size, "metrics": metrics}


def capture_default_shots(cdp: CDP, base: str, runs: dict, out_dir: Path, args: argparse.Namespace, mock: bool) -> list[dict]:
    shots: list[dict] = []
    out_dir.mkdir(parents=True, exist_ok=True)
    w, h, dsf = args.width, args.height, args.dsf
    print("== 截图（真实后端 + demo 数据）" if not mock else "== 截图（mock 离线数据 · 仅视觉回归）")

    if runs.get("completed"):
        shots.append(
            capture_shot(
                cdp, base, runs["completed"], out_dir / "dashboard-completed.png",
                width=w, height=h, dsf=dsf, mock=mock, settle=1.0, label="dashboard-completed",
            )
        )
    else:
        print("  [skip] 没有 completed run（dashboard-completed.png）")
    if runs.get("blocked"):
        shots.append(
            capture_shot(
                cdp, base, runs["blocked"], out_dir / "dashboard-blocked.png",
                width=w, height=h, dsf=dsf, mock=mock, settle=1.0, label="dashboard-blocked",
            )
        )
    else:
        print("  [skip] 没有 human_gate blocked run（dashboard-blocked.png）")

    if not args.skip_extras:
        if runs.get("stuck"):
            shots.append(
                capture_shot(
                    cdp, base, runs["stuck"], out_dir / "dashboard-stuck.png",
                    width=w, height=h, dsf=dsf, mock=mock, settle=0.9, label="dashboard-stuck",
                )
            )
        if runs.get("completed"):
            # ── inspector / manifest shot ───────────────────────────────────
            def prep_inspector() -> None:
                cdp.eval("(() => { const n = document.querySelector('.gnode[data-node-id=\"verify_claims\"]'); if (n) n.click(); return true; })()")
                cdp.wait_for(
                    "document.querySelector('.gnode.is-selected') && document.querySelector('.gnode.is-selected').dataset.nodeId === 'verify_claims'"
                    " && document.querySelectorAll('#inspectorBody .attempt.is-open').length >= 1",
                    timeout=10, label="select verify_claims",
                )
                cdp.eval(
                    "(() => { const body = document.querySelector('#inspectorBody'); const a = body.querySelector('.attempt.is-open');"
                    " if (!a) return false; body.scrollTop = a.getBoundingClientRect().top - body.getBoundingClientRect().top + body.scrollTop - 6; return true; })()"
                )

            cdp.set_viewport(w, h, dsf)
            cdp.navigate(page_url(base, runs["completed"], mock), run_id=runs["completed"], settle=0.9, expect_sse=not mock)
            prep_inspector()
            time.sleep(0.5)
            size = cdp.screenshot(out_dir / "dashboard-inspector.png")
            print(f"  [shot] dashboard-inspector（节点详情 / attempts / Context manifest）: {size / 1024:.0f} KB")
            shots.append({"path": str(out_dir / "dashboard-inspector.png"), "png": [int(w * dsf), int(h * dsf)], "bytes": size, "label": "inspector"})

            # ── new run modal ──────────────────────────────────────────────
            cdp.set_viewport(w, h, dsf)
            cdp.navigate(page_url(base, runs["completed"], mock), run_id=runs["completed"], settle=0.7, expect_sse=not mock)
            cdp.eval("document.querySelector('#newRunBtn').click()")
            cdp.wait_for("!!document.querySelector('.modal--newrun [data-nr-field]')", timeout=20, label="new run modal")
            time.sleep(0.5)
            size = cdp.screenshot(out_dir / "dashboard-newrun.png")
            print(f"  [shot] dashboard-newrun（新建运行弹窗）: {size / 1024:.0f} KB")
            shots.append({"path": str(out_dir / "dashboard-newrun.png"), "png": [int(w * dsf), int(h * dsf)], "bytes": size, "label": "newrun"})
            cdp.eval("document.querySelector('.modal [data-modal-close]').click()")

            # ── artifact preview modal ─────────────────────────────────────
            cdp.eval("document.querySelector('.claim .artifact-link').click()")
            cdp.wait_for("!!document.querySelector('.modal--artifact .artm__content')", timeout=15, label="artifact modal")
            time.sleep(0.4)
            size = cdp.screenshot(out_dir / "dashboard-artifact.png")
            print(f"  [shot] dashboard-artifact（证据 quote → 工件预览）: {size / 1024:.0f} KB")
            shots.append({"path": str(out_dir / "dashboard-artifact.png"), "png": [int(w * dsf), int(h * dsf)], "bytes": size, "label": "artifact"})
            cdp.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
            time.sleep(0.15)

    if args.also_1440:
        print("== 1440×900 视口回归（额外文件 dashboard-*-1440.png）")
        for key, name in (("completed", "dashboard-completed-1440.png"), ("blocked", "dashboard-blocked-1440.png")):
            if runs.get(key):
                shots.append(
                    capture_shot(
                        cdp, base, runs[key], out_dir / name,
                        width=1440, height=900, dsf=dsf, mock=mock, settle=0.9,
                        label=name.replace(".png", ""),
                    )
                )
        cdp.set_viewport(w, h, dsf)

    return shots


# ──────────────────────────────────────────────────────────────────────────────
#  Browser UAT (against the real server; creates fresh runs)
# ──────────────────────────────────────────────────────────────────────────────
def run_uat(cdp: CDP, base: str, runs: dict[str, Any]) -> tuple[list[dict], str | None]:
    """Drive the real console through the required interactions and assert results."""
    checks: list[dict] = []

    def check(name: str, ok: Any, detail: str = "") -> bool:
        ok = bool(ok)
        checks.append({"name": name, "ok": ok, "detail": str(detail)})
        print(("  [PASS] " if ok else "  [FAIL] ") + name + (("  — " + str(detail)) if detail else ""))
        return ok

    def js(expr: str) -> Any:
        return cdp.eval(expr)

    def click(selector: str) -> None:
        sel = json.dumps(selector)
        cdp.eval(
            "(() => { const el = document.querySelector(" + sel + "); if (!el) throw new Error('缺少元素: ' + " + sel + "); el.click(); return true; })()"
        )

    def set_value(selector: str, value: str) -> None:
        cdp.eval(
            "(() => { const el = document.querySelector(" + json.dumps(selector) + "); if (!el) throw new Error('缺少输入框: ' + "
            + json.dumps(selector) + "); el.focus(); el.value = " + json.dumps(value)
            + "; el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); return true; })()"
        )

    def start_run(inputs: dict, title: str) -> str:
        snap = http_json(base, "/runs", "POST", {"workflow": "firmware-defect-triage", "inputs": inputs, "metadata": {"title": title}})
        return snap["run"]["id"]

    completed_id = runs.get("completed")
    created_run_ids: dict[str, str] = {}

    print("== 浏览器交互 UAT（真实 API · 会新建若干 run）")
    if not completed_id:
        check("UAT 需要一条 completed run 作为起点", False, "未找到 completed run")
        return checks, None

    # ── 0. 控制台初始加载 & 深链 ──────────────────────────────────────────
    cdp.set_viewport(1600, 1000, 1)
    cdp.navigate(base + "/", settle=0.6, expect_sse=True)
    check("首页自动载入运行控制台（SSE 已连接）", js("document.body.dataset.ready === '1' && ['live','ended'].includes(document.body.dataset.connection)"))
    check("运行列表渲染条目", js("document.querySelectorAll('.runcard').length") >= 1, "runcards=" + str(js("document.querySelectorAll('.runcard').length")))
    check("顶栏显示真实版本/品牌", "AgentLoom" in (js("document.body.innerText") or ""))

    # ── 1. 深链 + 图 + 节点详情 + attempt/manifest ─────────────────────────
    print("-- 深链 / 图 / 节点详情")
    cdp.navigate(page_url(base, completed_id), run_id=completed_id, settle=0.8, expect_sse=True)
    check("?run= 深链选中 completed run", js("document.body.dataset.run") == completed_id)
    check("运行状态为 completed", js("document.body.dataset.status") == "completed")
    node_count = js("document.querySelectorAll('.gnode').length")
    edge_count = js("document.querySelectorAll('.edge').length")
    check("工作流图渲染节点与边", node_count >= 8 and edge_count >= 8, f"nodes={node_count}, edges={edge_count}")
    check("图含回边（循环弧线）标签", js("[...document.querySelectorAll('.elabel')].some(x => String(x.textContent || '').includes('↺'))") is True)
    elapsed_txt = js("document.querySelector('#elapsedValue').innerText")
    check(
        "完成态显示结果行与耗时/预算",
        bool(js("document.querySelector('#resultLine') && !document.querySelector('#resultLine').hidden"))
        and bool(re.match(r"^(\d{2}:\d{2}:\d{2}|\d+\.\d+s)$", str(elapsed_txt or "")))
        and js("document.querySelectorAll('#budgets .meter').length") == 3,
        f"elapsed={elapsed_txt}",
    )
    click('.gnode[data-node-id="verify_claims"]')
    cdp.wait_for("document.querySelector('.insp-head__title') && document.querySelector('.insp-head__title').innerText.includes('独立证据复核')", timeout=8, label="inspector verify_claims")
    check("点击节点 → 右侧节点详情切换", js("document.querySelector('.gnode.is-selected').dataset.nodeId") == "verify_claims")
    check("节点详情显示 instructions / skills / capabilities", js("!!document.querySelector('#inspectorBody .instructions') && document.querySelectorAll('#inspectorBody .insp-row .chip').length >= 2"))
    check("attempts 与 Context manifest 已渲染", js("document.querySelectorAll('#inspectorBody .attempt').length >= 1 && document.querySelectorAll('#inspectorBody .manifest').length >= 1"))
    manifest_text = js("document.querySelector('#inspectorBody .manifest').innerText")
    check(
        "manifest 含 token 预算 / 分项 / 技能 / 工具 / 事实计数 / 裁剪",
        all(k in (manifest_text or "") for k in ("上下文构成", "tok", "技能", "工具", "事实", "裁剪")),
        f"manifest chars={len(manifest_text or '')}",
    )
    before_open = js("document.querySelectorAll('#inspectorBody .attempt.is-open').length")
    js("(() => { const el = document.querySelector('#inspectorBody .attempt:not(.is-open) .attempt__row'); if (el) el.click(); return !!el; })()")
    time.sleep(0.25)
    after_open = js("document.querySelectorAll('#inspectorBody .attempt.is-open').length")
    check("点击 attempt 行可展开历史尝试", after_open > before_open, f"open {before_open} → {after_open}")
    click('.gnode[data-node-id="report"]')
    cdp.wait_for("document.querySelector('.insp-head__title') && document.querySelector('.insp-head__title').innerText.includes('生成根因分析报告')", timeout=8, label="inspector report")
    check("切换节点 → 详情同步为 report", js("document.querySelector('.gnode.is-selected').dataset.nodeId") == "report")

    # ── 2. 证据账本 / artifact 弹窗 / 事件流 / 工件 tab ───────────────────
    print("-- 证据账本 / artifact / 事件流")
    check("证据账本渲染 claim 卡片", js("document.querySelectorAll('#ledgerBody .claim').length") >= 5, "claims=" + str(js("document.querySelectorAll('#ledgerBody .claim').length")))
    click('[data-ledger-filter="rejected"]')
    time.sleep(0.25)
    rej_n = js("document.querySelectorAll('#ledgerBody .claim').length")
    rej_chips = js("[...document.querySelectorAll('#ledgerBody .claim .claim__top .chip')].map(x => x.innerText)")
    check("证据账本筛选「已拒绝」", rej_n >= 1 and all(("已拒绝" in c or "无依据" in c) for c in (rej_chips or [])), f"count={rej_n}")
    click('[data-ledger-filter="all"]')
    time.sleep(0.2)
    check("证据账本恢复「全部」并分组", js("document.querySelectorAll('#ledgerBody .lgroup').length") >= 2)

    # Synthetic conflict rendering check (client-state only; server snapshot untouched, refreshed right after).
    js(
        "(() => { const s = window.__loom.state.snapshot; const cs = (s && s.claims) || []; if (cs.length < 2) return false;"
        " window.__conflictBackup = [cs[0].conflicts_with || [], cs[1].conflicts_with || []];"
        " cs[0].conflicts_with = [cs[1].id]; cs[1].conflicts_with = [cs[0].id]; window.__loom.rerender(); return true; })()"
    )
    time.sleep(0.35)
    conflict_cards = js("document.querySelectorAll('#ledgerBody .claim__conflict').length")
    check(
        "冲突声明：claim 卡片显示冲突提示 / 冲突筛选 / 跳转链接",
        conflict_cards >= 2
        and bool(js("!!document.querySelector('[data-ledger-filter=\"conflict\"]')"))
        and js("document.querySelectorAll('#ledgerBody .conflict-link').length") >= 2,
        f"conflict cards={conflict_cards}",
    )
    click('[data-ledger-filter="conflict"]')
    time.sleep(0.25)
    check("证据账本筛选「冲突」只保留冲突 claim", js("document.querySelectorAll('#ledgerBody .claim').length") == 2, "claims=" + str(js("document.querySelectorAll('#ledgerBody .claim').length")))
    js(
        "(() => { const s = window.__loom.state.snapshot; const cs = (s && s.claims) || []; const b = window.__conflictBackup || [[], []];"
        " for (let i = 0; i < 2 && i < cs.length; i++) cs[i].conflicts_with = b[i] || []; window.__loom.rerender(); return true; })()"
    )
    time.sleep(0.35)
    cdp.wait_for("document.querySelectorAll('#ledgerBody .claim__conflict').length === 0", timeout=10, label="conflict synthetic cleared after refresh")
    check("冲突测试后客户端快照恢复（无残留 conflicts_with）", js("document.querySelectorAll('#ledgerBody .claim__conflict').length") == 0)
    click('[data-ledger-filter="all"]')
    time.sleep(0.2)
    first_seq_before = js("(document.querySelector('#sideBody .event .event__seq') || {}).innerText")
    click('.claim .artifact-link')
    cdp.wait_for("!!document.querySelector('.modal--artifact .artm__content')", timeout=15, label="artifact modal")
    art_title = js("document.querySelector('.modal--artifact .modal__title').innerText")
    art_len = js("document.querySelector('.artm__content').innerText.length")
    check("证据 artifact 链接 → 弹窗加载工件正文", art_len > 20, f"title={art_title}, content={art_len} chars")
    cdp.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
    cdp.wait_for("!document.querySelector('.modal')", timeout=5, label="artifact modal closed")
    check("Esc 关闭工件弹窗", True)
    click('.sidetab[data-sidetab="artifacts"]')
    cdp.wait_for("document.querySelectorAll('#sideBody .art').length >= 1", timeout=6, label="artifacts tab")
    art_rows = js("document.querySelectorAll('#sideBody .art').length")
    check("工件 tab 列出 artifacts", art_rows >= 5, f"artifacts={art_rows}")
    js("document.querySelector('#sideBody .art').click()")
    cdp.wait_for("!!document.querySelector('.modal--artifact .artm__content')", timeout=10, label="artifact modal 2")
    cdp.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
    cdp.wait_for("!document.querySelector('.modal')", timeout=5, label="artifact modal 2 closed")
    click('.sidetab[data-sidetab="events"]')
    time.sleep(0.25)
    ev_count = js("document.querySelectorAll('#sideBody .event').length")
    check("事件流渲染全部事件（含 SSE 合并）", ev_count >= 100, f"events={ev_count}")
    click("#eventOrderBtn")
    time.sleep(0.35)
    first_seq = js("(document.querySelector('#sideBody .event .event__seq') || {}).innerText")
    check("事件排序切换为时间正序（首条 #1）", (first_seq or "").strip() == "#1", f"first={first_seq}")
    click("#eventOrderBtn")
    time.sleep(0.3)

    # ── 3. 新建运行（stuck）→ 循环阻塞 → 重试 → gate → 批准 → completed ──
    print("-- 新建运行 / 非 gate 阻塞重试 / human gate 批准")
    old_run = js("document.body.dataset.run")
    click("#newRunBtn")
    cdp.wait_for("!!document.querySelector('.modal--newrun .wfitem.is-active') && !!document.querySelector('.modal--newrun [data-nr-field]')", timeout=20, label="new run modal")
    fields = js("[...document.querySelectorAll('.modal [data-nr-field]')].map(x => x.dataset.nrField)")
    check("新建运行弹窗列出模板与 inputs 表单", "bug_report" in (fields or []) and "scenario" in (fields or []) and "log_file" in (fields or []), ", ".join(fields or []))
    scen_opts = js("[...document.querySelectorAll('.modal [data-nr-field=\"scenario\"] option')].map(o => o.value)")
    check("enum 输入渲染为下拉选项 normal/stuck/steer", all(x in (scen_opts or []) for x in ("normal", "stuck", "steer")), str(scen_opts))
    set_value('.modal [data-nr-field="bug_report"]', "UAT 浏览器验证：USART1 高吞吐偶发连续丢帧，请结合日志与源码定位根因。")
    set_value('.modal [data-nr-field="scenario"]', "stuck")
    set_value('.modal [data-nr-title]', "UAT · 浏览器验证 · stuck→retry→approve")
    shot_dir = Path(tempfile.gettempdir()) / "agentloom-ui-uat"
    shot_dir.mkdir(exist_ok=True)
    cdp.screenshot(shot_dir / "uat-newrun-modal.png")
    click("[data-newrun-submit]")
    cdp.wait_for(
        "!document.querySelector('.modal--newrun') && document.body.dataset.ready === '1' && document.body.dataset.run !== " + json.dumps(old_run),
        timeout=25, label="new run selected",
    )
    new_id = js("document.body.dataset.run")
    created_run_ids["new_run"] = new_id
    check("提交新建运行 → 自动选中新 run", new_id != old_run and bool(new_id), str(new_id))
    cdp.wait_for("document.body.dataset.status === 'blocked' && document.querySelector('.blocker') && document.querySelector('.blocker').dataset.kind === 'loop_limit_exceeded'", timeout=35, label="stuck blocked")
    check("新建 run 走到循环上限阻塞（loop_limit_exceeded）", js("document.querySelector('.blocker').dataset.kind") == "loop_limit_exceeded")
    check("新建 run 的标题 / bug_report 输入生效", (js("document.querySelector('#runTitle').innerText") == "UAT · 浏览器验证 · stuck→retry→approve") and ("UAT 浏览器验证" in (js("window.__loom.state.snapshot.run.inputs.bug_report") or "")))
    check("blocked 时顶栏：暂停隐藏、取消可见、恢复/再次运行隐藏", js("document.querySelector('#pauseBtn').hidden && !document.querySelector('#cancelBtn').hidden && document.querySelector('#resumeBtn').hidden && document.querySelector('#rerunBtn').hidden") is True)
    set_value("[data-retry-guidance]", "优先检查 DMA1_Stream0 完成中断与 USART1 ISR 的优先级反转，按真实日志修订根因。")
    js("document.querySelector('.blocker [data-retry-submit]').click()")
    cdp.wait_for("document.querySelector('.blocker') && document.querySelector('.blocker').dataset.kind === 'human_gate'", timeout=40, label="retry → gate")
    check("补充引导 + 重试 → 进入 human_gate 阻塞", js("document.querySelector('.blocker').dataset.kind") == "human_gate")
    check("重试引导进入 guidance 并显示注入计数", js("(window.__loom.state.snapshot.guidance || []).some(g => String(g.message).includes('DMA1_Stream0'))") and js("(document.querySelector('#guidanceChip') || {}).innerText || ''").startswith("已注入"))
    options_n = js("document.querySelectorAll('.gate-opt').length")
    check(
        "human gate 展示 prompt / 决策按钮 / 意见输入",
        options_n == 2
        and bool(js("document.querySelector('.blocker__prompt').innerText.length > 10"))
        and bool(js("!!document.querySelector('[data-gate-comment]')")),
        f"options={options_n}",
    )
    js("document.querySelector('[data-decision-opt=\"reject\"]').click()")
    time.sleep(0.2)
    set_value("[data-gate-comment]", "复核意见：证据链完整，批准生成报告。")
    js("document.querySelector('[data-decision-opt=\"approve\"]').click()")
    time.sleep(0.2)
    check("切换决策选项保留已输入意见", "复核意见" in (js("document.querySelector('[data-gate-comment]').value") or "") and js("document.querySelector('[data-decision-opt=\"approve\"]').classList.contains('is-selected')") is True)
    js("document.querySelector('[data-gate-submit]').click()")
    cdp.wait_for("document.body.dataset.status === 'completed'", timeout=40, label="gate approve → completed")
    cdp.wait_for("document.querySelector('#resultLine') && !document.querySelector('#resultLine').hidden", timeout=6, label="result line")
    check("提交批准 → 运行 completed", js("document.body.dataset.status") == "completed")
    check("完成态：结果行、已完成 pill、再次运行按钮；暂停/取消隐藏", js("document.querySelector('#resultLine').innerText.includes('运行完成')") is True and js("document.querySelector('#runStatusPill').innerText.includes('已完成')") is True and (not js("document.querySelector('#rerunBtn').hidden")) and js("document.querySelector('#pauseBtn').hidden && document.querySelector('#cancelBtn').hidden && document.querySelector('#resumeBtn').hidden"))
    check("完成后 steer 输入禁用", js("document.querySelector('#steerInput').disabled") is True)
    cdp.wait_for("document.querySelector('.runcard.is-active .runcard__status') && document.querySelector('.runcard.is-active .runcard__status').innerText.includes('已完成')", timeout=8, label="rail active completed")
    check("左侧列表选中项状态同步为已完成", True)

    # ── 4. Steer（运行中 · 中断当前步骤并用引导重跑）──────────────────────
    print("-- Steer（运行中 + 中断重跑）")
    steer_id = start_run({"scenario": "steer"}, "UAT · 浏览器验证 · steer interrupt")
    created_run_ids["steer"] = steer_id
    cdp.navigate(page_url(base, steer_id), run_id=steer_id, settle=0.1, expect_sse=True)
    was_running = js("document.body.dataset.status === 'running'")
    if was_running:
        js("(() => { const cb = document.querySelector('#steerInterrupt'); if (cb && !cb.disabled && !cb.checked) cb.click(); return true; })()")
    set_value("#steerInput", "请优先核对 DMA1_Stream0 完成中断与 USART1 ISR 的优先级，依据现场日志修正根因。")
    js("document.querySelector('#steerSendBtn').click()")
    cdp.wait_for("!document.querySelector('#guidanceChip').hidden", timeout=12, label="guidance applied")
    check("运行中发送 Steer → guidance 入账并显示计数", js("(window.__loom.state.snapshot.guidance || []).length >= 1") and (js("document.querySelector('#guidanceChip').innerText") or "").startswith("已注入"))
    check("Steer 输入框成功后清空", (js("document.querySelector('#steerInput').value") or "") == "")
    cdp.wait_for("document.body.dataset.status === 'blocked' || document.body.dataset.status === 'completed'", timeout=40, label="steer run settles")
    snapped = js("({status: document.body.dataset.status, interrupted: (window.__loom.state.snapshot.nodes.synthesize.attempts || []).some(a => a.status === 'interrupted'), interruptedEvents: window.__loom.state.events.filter(e => /interrupt/i.test(e.type)).length, guidance: (window.__loom.state.snapshot.guidance || []).length})")
    check("Steer 后运行推进到 gate（或完成）", snapped.get("status") in ("blocked", "completed"), str(snapped))
    check("引导进入 Context / 账本（guidance>0，含 guidance.added 事件）", snapped.get("guidance", 0) >= 1 and js("window.__loom.state.events.some(e => e.type === 'guidance.added')") is True)
    check("中断重跑观测：interrupt 事件 / interrupted attempt", bool(snapped.get("interrupted")) or int(snapped.get("interruptedEvents") or 0) > 0, f"interrupted={snapped.get('interrupted')}, events={snapped.get('interruptedEvents')}")
    if js("document.body.dataset.status") == "blocked":
        js("document.querySelector('[data-gate-submit]').click()")
        cdp.wait_for("document.body.dataset.status === 'completed'", timeout=35, label="steer run completed")
        check("Steer 场景 gate 批准 → completed", js("document.body.dataset.status") == "completed")

    # ── 5. 暂停 / 恢复 ────────────────────────────────────────────────────
    print("-- 暂停 / 恢复")
    pause_id = start_run({"scenario": "steer"}, "UAT · 浏览器验证 · pause / resume")
    created_run_ids["pause_resume"] = pause_id
    cdp.navigate(page_url(base, pause_id), run_id=pause_id, settle=0.1, expect_sse=True)
    cdp.wait_for("document.body.dataset.status === 'running'", timeout=5, label="pause-run running")
    check("运行中顶栏：暂停可见、恢复隐藏、取消可见", js("!document.querySelector('#pauseBtn').hidden && document.querySelector('#resumeBtn').hidden && !document.querySelector('#cancelBtn').hidden"))
    click("#pauseBtn")
    try:
        cdp.wait_for("document.body.dataset.status === 'paused'", timeout=15, label="paused")
    except CDPError:
        pass
    paused = js("document.body.dataset.status") == "paused"
    check("点击暂停 → 请求进入 pause_requested，在途收尾后 paused", paused, "status=" + str(js("document.body.dataset.status")))
    if paused:
        check("暂停态：暂停隐藏、恢复可见、取消可见、steer 可用、中断选项禁用", js("document.querySelector('#pauseBtn').hidden && !document.querySelector('#resumeBtn').hidden && !document.querySelector('#cancelBtn').hidden && !document.querySelector('#steerInput').disabled && document.querySelector('#steerInterrupt').disabled") is True)
        cdp.screenshot(shot_dir / "uat-paused.png")
        click("#resumeBtn")
        cdp.wait_for("['running','blocked','completed'].includes(document.body.dataset.status)", timeout=10, label="resumed")
        check("点击恢复 → 运行继续", js("document.body.dataset.status") in ("running", "blocked", "completed"), "status=" + str(js("document.body.dataset.status")))
        cdp.wait_for("document.body.dataset.status === 'blocked' || document.body.dataset.status === 'completed'", timeout=35, label="resume settles")
    # ensure the run is sitting blocked at the gate for the cancel step
    if js("document.body.dataset.status") == "running":
        cdp.wait_for("['blocked','completed'].includes(document.body.dataset.status)", timeout=30, label="pause run final")
    cancel_id = pause_id
    if js("document.body.dataset.status") != "blocked":
        # fall back to a fresh blocked-at-gate run for the cancel test
        cancel_id = start_run({"scenario": "normal"}, "UAT · 浏览器验证 · cancel")
        created_run_ids["cancel_fallback"] = cancel_id
        cdp.navigate(page_url(base, cancel_id), run_id=cancel_id, settle=0.5, expect_sse=True)
        cdp.wait_for("document.body.dataset.status === 'blocked'", timeout=25, label="cancel run blocked")
        cancel_run_id = cancel_id
    else:
        cancel_run_id = pause_id
        created_run_ids["cancel"] = cancel_run_id

    # ── 6. 取消（确认弹窗） ───────────────────────────────────────────────
    print("-- 取消（确认弹窗）")
    click("#cancelBtn")
    cdp.wait_for("!!document.querySelector('.modal--sm')", timeout=6, label="cancel confirm modal")
    check("取消按钮 → 弹出确认对话框", "取消" in (js("document.querySelector('.modal--sm .modal__title').innerText") or ""))
    cdp.screenshot(shot_dir / "uat-cancel-modal.png")
    js("document.querySelector('[data-confirm-cancel]').click()")
    cdp.wait_for("document.body.dataset.status === 'cancelled'", timeout=25, label="cancelled")
    cdp.wait_for("!document.querySelector('.modal')", timeout=6, label="modal gone after cancel")
    check("确认取消 → run cancelled", js("document.body.dataset.status") == "cancelled")
    check("取消态：结果行/已取消 pill；暂停/取消隐藏、再次运行可见、steer 禁用", js("document.querySelector('#resultLine').innerText.includes('运行已取消')") is True and js("document.querySelector('#runStatusPill').innerText.includes('已取消')") is True and js("document.querySelector('#pauseBtn').hidden && document.querySelector('#cancelBtn').hidden && document.querySelector('#resumeBtn').hidden && !document.querySelector('#rerunBtn').hidden && document.querySelector('#steerInput').disabled") is True)
    check("取消后阻塞卡片消失", js("!document.querySelector('.blocker')") is True)

    # ── 7. 用示例数据一键启动 ────────────────────────────────────────────
    print("-- 用示例数据一键启动")
    old_run = js("document.body.dataset.run")
    click("#newRunBtn")
    cdp.wait_for("!!document.querySelector('.modal--newrun [data-nr-field]') && !!document.querySelector('[data-newrun-sample]')", timeout=20, label="new run modal for sample")
    js("document.querySelector('[data-newrun-sample]').click()")
    cdp.wait_for(
        "!document.querySelector('.modal--newrun') && document.body.dataset.ready === '1' && document.body.dataset.run !== " + json.dumps(old_run),
        timeout=25, label="sample run selected",
    )
    sample_id = js("document.body.dataset.run")
    created_run_ids["sample"] = sample_id
    cdp.wait_for("document.body.dataset.status === 'blocked' || document.body.dataset.status === 'completed'", timeout=35, label="sample run settles")
    sample_title = str(js("document.querySelector('#runTitle').innerText") or "")
    check("用示例数据启动 → 新 run 采用工作流默认标题 / 默认 inputs", sample_title.startswith("嵌入式缺陷定位") and js("window.__loom.state.snapshot.run.inputs.scenario") == "normal", sample_title[:40])
    check("示例 run 进入 human_gate 阻塞并展示审批卡片", js("document.body.dataset.status") == "blocked" and js("document.querySelector('.blocker') && document.querySelector('.blocker').dataset.kind") == "human_gate")

    # ── 8. console 错误 ───────────────────────────────────────────────────
    time.sleep(0.4)
    problems = list(cdp.exceptions) + list(cdp.console_errors)
    check("浏览器 console 无 error / 未捕获异常", len(problems) == 0, "; ".join(problems[:3]))
    if cdp.console_warnings:
        print("  [note] console warnings:", len(cdp.console_warnings), cdp.console_warnings[:2])

    passed = sum(1 for c in checks if c["ok"])
    failed = len(checks) - passed
    print(f"== UAT 结果：{passed} passed / {failed} failed  ·  新建 runs: {json.dumps(created_run_ids)}")
    return checks, (None if failed == 0 else f"{failed} checks failed")


# ──────────────────────────────────────────────────────────────────────────────
#  Mock snapshot writer
# ──────────────────────────────────────────────────────────────────────────────
def write_mock(base: str, out_path: Path) -> None:
    print(f"== 从真实后端生成 mock 快照：{base} → {out_path}")
    meta = http_json(base, "/meta")
    caps = http_json(base, "/capabilities")
    workflows = (http_json(base, "/workflows") or {}).get("workflows") or []
    specs: dict[str, Any] = {}
    for wf in workflows:
        name = wf["name"]
        latest = wf.get("latest")
        q = ("?version=" + urllib.parse.quote(str(latest))) if latest is not None else ""
        specs[name] = http_json(base, "/workflows/" + urllib.parse.quote(name) + q)
    runs = (http_json(base, "/runs?limit=50") or {}).get("runs") or []
    snapshots: dict[str, Any] = {}
    artifacts: dict[str, Any] = {}
    total_events = 0
    for r in runs:
        rid = r["id"]
        snap = http_json(base, "/runs/" + urllib.parse.quote(rid))
        ev = http_json(base, "/runs/" + urllib.parse.quote(rid) + "/events?after_seq=0&limit=5000") or {}
        snap["events"] = ev.get("events") or snap.get("events") or []
        total_events += len(snap["events"])
        snapshots[rid] = snap
        for art in snap.get("artifacts") or []:
            aid = art.get("id")
            if aid and aid not in artifacts:
                try:
                    artifacts[aid] = http_json(base, "/artifacts/" + urllib.parse.quote(aid))
                except Exception as exc:
                    print(f"  [warn] artifact {aid}: {exc}")
    # collect any artifact ids referenced by claims that were not in the artifact index
    for snap in snapshots.values():
        for c in snap.get("claims") or []:
            for e in c.get("evidence") or []:
                aid = e.get("artifact_id")
                if aid and aid not in artifacts:
                    try:
                        artifacts[aid] = http_json(base, "/artifacts/" + urllib.parse.quote(aid))
                    except Exception:
                        pass
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    payload = {
        "generated_at": now_iso,
        "clock_base": now_iso,
        "source": "Captured from real AgentLoom demo runs via scripts/capture_ui.py --write-mock; for offline visual regression only (?mock=1).",
        "meta": meta,
        "capabilities": caps,
        "workflows": workflows,
        "workflow_specs": specs,
        "runs": runs,
        "snapshots": snapshots,
        "artifacts": artifacts,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(
        f"  written {out_path}  ·  {out_path.stat().st_size / 1024:.0f} KB  ·  {len(runs)} runs"
        f"  ·  {total_events} events  ·  {len(artifacts)} artifacts  ·  {len(specs)} workflow specs"
    )


# ──────────────────────────────────────────────────────────────────────────────
#  main
# ──────────────────────────────────────────────────────────────────────────────
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="AgentLoom 任务控制台 · Chrome/Edge headless CDP 截图与浏览器 UAT（无外网依赖）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：\n  python scripts/capture_ui.py --base-url http://127.0.0.1:8765\n  python scripts/capture_ui.py --base-url http://127.0.0.1:8765 --uat --also-1440\n  python scripts/capture_ui.py --mock\n",
    )
    ap.add_argument("--base-url", default="http://127.0.0.1:8765", help="真实 AgentLoom 控制面地址（默认 http://127.0.0.1:8765）")
    ap.add_argument("--completed-run", default=None, help="用于 dashboard-completed.png 的 run id（默认自动选 completed）")
    ap.add_argument("--blocked-run", default=None, help="用于 dashboard-blocked.png 的 human_gate 阻塞 run id（默认自动选）")
    ap.add_argument("--stuck-run", default=None, help="用于 dashboard-stuck.png 的非 gate 阻塞 run id（默认自动选）")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="截图输出目录（默认 docs/assets）")
    ap.add_argument("--width", type=int, default=1600, help="视口宽 CSS px（默认 1600）")
    ap.add_argument("--height", type=int, default=1000, help="视口高 CSS px（默认 1000）")
    ap.add_argument("--dsf", type=float, default=2.0, help="deviceScaleFactor（默认 2 → PNG 3200x2000）")
    ap.add_argument("--also-1440", action="store_true", help="额外截 1440×900 的 completed/blocked 回归图（dashboard-*-1440.png）")
    ap.add_argument("--mock", action="store_true", help="离线视觉回归：启动临时静态服务器并以 ?mock=1 加载 web/mock_snapshot.json（不需要后端）")
    ap.add_argument("--skip-shots", action="store_true", help="跳过截图，只跑 --uat")
    ap.add_argument("--skip-extras", action="store_true", help="跳过额外截图（stuck / inspector / newrun / artifact）")
    ap.add_argument("--uat", action="store_true", help="执行真实浏览器交互 UAT（会新建若干 run；建议放在截图之后）")
    ap.add_argument("--write-mock", nargs="?", const=str(DEFAULT_MOCK), default=None, help="从真实后端抓取 demo runs 写入 mock 快照（默认 web/mock_snapshot.json）并退出")
    ap.add_argument("--json-report", default=None, help="将截图/UAT 结果写入 JSON 报告")
    ap.add_argument("--chrome", default=None, help="Chrome/Edge 可执行文件路径（默认自动探测本机）")
    ap.add_argument("--no-console-gate", action="store_true", help="截图阶段 console error 不导致非零退出（不推荐）")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir = Path(args.out_dir)
    if not out_dir.is_absolute():
        out_dir = (ROOT / out_dir).resolve()
    report: dict[str, Any] = {"started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "args": vars(args), "shots": [], "console": {}}
    mock_server: StaticMockServer | None = None
    cdp: CDP | None = None
    exit_code = 0
    try:
        # ── --write-mock: no browser needed ──────────────────────────────
        if args.write_mock is not None:
            target = Path(args.write_mock)
            if not target.is_absolute():
                target = (ROOT / target).resolve()
            write_mock(args.base_url.rstrip("/"), target)
            return 0

        try:
            browser = find_browser(args.chrome)
            print(f"== 浏览器：{browser}")
        except RuntimeError as exc:
            print("ERROR:", exc, file=sys.stderr)
            return 2

        mock = bool(args.mock)
        if mock:
            mock_data = json.loads(DEFAULT_MOCK.read_text(encoding="utf-8"))
            mock_server = StaticMockServer()
            mock_server.start()
            base = mock_server.base_url
            print(f"== mock 模式：临时静态服务器 {base} + ?mock=1（离线视觉回归）")
        else:
            mock_data = None
            base = args.base_url.rstrip("/")
            try:
                health = http_json(base, "/health", timeout=5)
            except Exception as exc:
                print(f"ERROR: 无法连接控制面 {base}/api/v1/health：{exc}", file=sys.stderr)
                print("       请先启动 `python -m agentloom serve --config agentloom.yaml`，或使用 --mock 做离线视觉回归。", file=sys.stderr)
                return 2
            print(f"== 控制面：{base}  ·  {health.get('framework')} v{health.get('version')}")

        if args.skip_shots and not args.uat:
            print("没有可执行的步骤（--skip-shots 且未加 --uat）。")
            return 0

        try:
            runs = resolve_runs(base, args, mock_data=mock_data)
        except Exception as exc:
            print("ERROR:", exc, file=sys.stderr)
            return 2
        print("== 选用 runs：", json.dumps(runs, ensure_ascii=False))

        cdp = CDP(browser, args.width, args.height, args.dsf)
        cdp.start()
        print(f"== CDP 已连接（headless · 初始视口 {args.width}x{args.height} @ {args.dsf}x）")

        if not args.skip_shots:
            shots = capture_default_shots(cdp, base, runs, out_dir, args, mock)
            report["shots"] = shots
            for shot in shots:
                m = shot.get("metrics") or {}
                ms = m.get("mainScroll") or [0, 0]
                if shot.get("viewport") == [args.width, args.height] and ms[0] > ms[1] + 2:
                    print(f"  [layout] {Path(shot['path']).name}: 主区纵向溢出 {ms[0] - ms[1]}px（建议检查，不影响出图）")

        if args.uat:
            if mock:
                print("== --mock 模式下跳过交互 UAT（mock 仅用于视觉回归；请对真实后端运行 --uat）。")
            else:
                checks, uat_err = run_uat(cdp, base, runs)
                report["uat"] = {"checks": checks, "error": uat_err}
                if uat_err:
                    exit_code = 1

        problems = cdp.console_problem_count()
        report["console"] = {
            "exceptions": list(cdp.exceptions),
            "errors": list(cdp.console_errors),
            "warnings": list(cdp.console_warnings),
        }
        print(f"== console：exceptions={len(cdp.exceptions)} errors={len(cdp.console_errors)} warnings={len(cdp.console_warnings)}")
        for item in (cdp.exceptions + cdp.console_errors)[:8]:
            print("   !", item[:300])
        if problems and not args.no_console_gate:
            print("ERROR: 页面 console 出现 error / 未捕获异常，详见上方。", file=sys.stderr)
            exit_code = 1

        report["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if args.json_report:
            rp = Path(args.json_report)
            if not rp.is_absolute():
                rp = (ROOT / rp).resolve()
            rp.parent.mkdir(parents=True, exist_ok=True)
            rp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"== 报告：{rp}")
        return exit_code
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        if cdp is not None:
            cdp.close()
        if mock_server is not None:
            mock_server.stop()


if __name__ == "__main__":
    mimetypes.init()
    sys.exit(main())
