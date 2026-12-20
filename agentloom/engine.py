"""AgentLoom 运行时引擎：直接图执行（支持环 / fork-join / human gate）、证据账本、控制面与恢复。

核心结构
--------
- 每个 run 一个 ``_Run``（可重入锁 + 后台 worker 线程 + 在途任务表）。HTTP 线程只做状态修改，
  绝不等待节点完成；节点在独立线程中执行，Provider/Tool 调用再用一层线程 + 取消事件 + 超时监控，
  保证坏 Provider 不会卡死调度。
- ``pending_tokens``：待执行 token 队列（持久化）；``active_tokens``：在途 token（持久化，用于重启恢复）。
  token = ``{id, node_id, entered, visit, attempt, failures, branch, fork, join, last_error, prior_tool_results}``。
- 所有状态变更都在 ``run.lock`` 内完成，并在同一个事务里写事件 + 快照（``Store.commit_run``）。
- 恢复：启动时把 queued/running 的 run 转为 blocked + ``engine_restart`` blocker，在途 token 重新入队，
  不自动续跑；paused/blocked 原样保留。``/retry`` 后继续（at-least-once）。
"""
from __future__ import annotations

import copy
import logging
import threading
import time
import uuid
from typing import Any, Callable

from .context import (
    RULES,
    apply_verdicts,
    build_context,
    build_result_claims,
    compute_conflict_pairs,
    estimate_tokens,
    make_claim,
    refresh_conflicts,
    validate_claim_declarations,
    validate_claim_verdicts,
    verify_evidence_items,
)
from .contracts import RESERVED_OUTCOMES, AgentRequest, AgentResult
from .errors import (
    CapabilityError,
    ConflictError,
    LoomError,
    NotFoundError,
    ProviderError,
    StateError,
    ValidationError,
)
from .spec import (
    compile_edges,
    render_template as spec_render_template,
    render_value as spec_render_value,
    resolve_inputs,
)
from .store import Store, iso_to_ms, now_iso, now_ms

log = logging.getLogger("agentloom.engine")

TERMINAL = ("completed", "failed", "cancelled")
DEFAULT_RETRY_EXTEND = {"steps": 8, "visits": 2, "agent_calls": 4, "tokens": 50000, "wall_seconds": 120}
EXTEND_KEYS = ("steps", "visits", "agent_calls", "tokens", "wall_seconds")
EXTEND_TO_LIMIT = {
    "steps": "max_steps",
    "agent_calls": "max_agent_calls",
    "tokens": "max_tokens",
    "wall_seconds": "max_wall_seconds",
}
INTERRUPT_GRACE_S = 0.8
_TERMINAL_NODE_STATUSES = ("running", "waiting")


class _Unset:
    pass


_UNSET = _Unset()


def _new_id(prefix: str, n: int = 10) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:n]}"


def _truncate_str(text: Any, limit: int = 2000) -> str:
    s = "" if text is None else str(text)
    return s if len(s) <= limit else s[: limit - 1] + "…"


class _Run:
    """运行期对象（不直接持久化；``state`` 才是持久化内容）。"""

    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.inflight: dict[str, dict[str, Any]] = {}
        self.interrupt_tokens: set[str] = set()
        self.worker: threading.Thread | None = None
        self.artifact_contents: dict[str, str | None] = {}
        nodes = state.get("workflow", {}).get("nodes", [])
        self.spec_nodes: dict[str, dict[str, Any]] = {n["id"]: n for n in nodes if isinstance(n, dict) and "id" in n}
        self.spec_order: list[str] = [n["id"] for n in nodes if isinstance(n, dict) and "id" in n]


class Engine:
    """AgentLoom 运行时引擎（单实例，线程安全）。"""

    def __init__(
        self,
        store: Store,
        capabilities: Any = None,
        providers: dict[str, Any] | None = None,
        default_provider: str | None = None,
        config: Any = None,
        server: Any = None,
    ) -> None:
        self.store = store
        self.config = config
        self._server = server
        self._providers_override: dict[str, Any] | None = providers if server is None else None
        self._default_override: str | None = default_provider if server is None else None
        self._capabilities_override: Any = capabilities if server is None else None
        self._runs: dict[str, _Run] = {}
        self._runs_lock = threading.RLock()
        self._closing = False
        self._recovered = False

    # ------------------------------------------------------------------ 依赖注入（server 可热替换）
    @property
    def providers(self) -> dict[str, Any]:
        if self._providers_override is not None:
            return self._providers_override
        if self._server is not None:
            return getattr(self._server, "providers", {}) or {}
        return {}

    @providers.setter
    def providers(self, value: dict[str, Any]) -> None:
        self._providers_override = value

    @property
    def default_provider(self) -> str | None:
        if self._default_override is not None:
            return self._default_override
        if self._server is not None:
            return getattr(self._server, "default_provider", None)
        return None

    @default_provider.setter
    def default_provider(self, value: str | None) -> None:
        self._default_override = value

    @property
    def capabilities(self) -> Any:
        if self._capabilities_override is not None:
            return self._capabilities_override
        if self._server is not None:
            return getattr(self._server, "capabilities", None)
        return None

    @capabilities.setter
    def capabilities(self, value: Any) -> None:
        self._capabilities_override = value

    def set_providers(self, providers: dict[str, Any], default_provider: str | None = None) -> None:
        self._providers_override = providers
        if default_provider is not None:
            self._default_override = default_provider

    # ------------------------------------------------------------------ 启动恢复 / 关闭
    def recover(self) -> int:
        """启动时恢复：queued/running → blocked(engine_restart)；paused/blocked 原样保留。"""

        if self._recovered:
            return 0
        self._recovered = True
        recovered = 0
        try:
            states = self.store.list_incomplete_states()
        except Exception:
            log.exception("recover: 读取未终态运行失败")
            return 0
        for state in states:
            try:
                run = _Run(state)
                with run.lock:
                    self._recover_one_locked(run)
                with self._runs_lock:
                    self._runs[run.state["run"]["id"]] = run
                recovered += 1
            except Exception:
                log.exception("recover: 恢复运行 %s 失败", state.get("run", {}).get("id"))
        if recovered:
            log.warning("AgentLoom 恢复：%d 个未终态运行已转为 blocked(engine_restart)", recovered)
        return recovered

    def _recover_one_locked(self, run: _Run) -> None:
        state = run.state
        r = state["run"]
        eng = state["engine"]
        old_status = r.get("status", "running")
        nowi = now_iso()
        nowms = now_ms()
        events: list[dict[str, Any]] = []
        # 停机时间不计入 active/waiting
        eng["clock_ts"] = nowms
        for nid, ns in state["nodes"].items():
            for att in ns.get("attempts", []):
                if att.get("status") == "running":
                    started_ms = iso_to_ms(att.get("started_at")) or nowms
                    att["status"] = "failed"
                    att["ended_at"] = nowi
                    att["duration_ms"] = max(0, nowms - started_ms)
                    att["error"] = {
                        "code": "ENGINE_RESTART",
                        "message": "服务进程重启，在途尝试被中断（at-least-once：外部副作用可能已发生）",
                    }
                    events.append(
                        {
                            "type": "attempt.failed",
                            "message": f"尝试 {att['id']} 因服务重启中断",
                            "payload": {"attempt_id": att["id"], "node_id": nid, "status": "failed", "error": att["error"]},
                        }
                    )
                    ns["active_attempt_id"] = None
                    if ns.get("status") == "running":
                        ns["status"] = "failed"
                        ns["ended_at"] = nowi
        active = eng.get("active_tokens") or {}
        pending = eng.setdefault("pending_tokens", [])
        existing_ids = {t.get("id") for t in pending}
        requeued: list[str] = []
        for tid, tok in active.items():
            if tid not in existing_ids:
                pending.insert(0, tok)
                requeued.append(tid)
        eng["active_tokens"] = {}
        r["pause_requested"] = False
        r["cancel_requested"] = False
        r["error"] = None
        node_id = pending[0]["node_id"] if pending else None
        message = (
            "服务进程重启时运行尚未结束；已保留待执行 token 与已落盘证据，请检查后 /retry 继续。"
            "重试语义为 at-least-once：崩溃时在途工具/Agent 可能已产生外部副作用，请为副作用使用幂等键。"
        )
        details = {
            "previous_status": old_status,
            "requeued_tokens": requeued,
            "pending_tokens": len(pending),
            "at_least_once": True,
        }
        events.append(
            {
                "type": "run.recovery_blocked",
                "message": "服务重启，发现未终态运行，已转为 blocked 等待恢复",
                "payload": details,
            }
        )
        self._block_locked(
            run,
            "engine_restart",
            "引擎重启，等待恢复",
            message,
            events,
            node_id=node_id,
            details=details,
            error_code="ENGINE_RESTART",
        )
        self._commit(run, events)

    def shutdown(self) -> None:
        """停止调度线程（不改变未终态 run 的持久化状态，下次启动按 engine_restart 恢复）。"""

        self._closing = True
        with self._runs_lock:
            runs = list(self._runs.values())
        for run in runs:
            run.wake.set()
        deadline = time.time() + 2.5
        for run in runs:
            t = run.worker
            if t is not None and t is not threading.current_thread() and t.is_alive():
                t.join(timeout=max(0.0, min(0.6, deadline - time.time())))
        # 保持 _closing=True：shutdown 后的迟到 Provider 线程不得再写入已关闭的 store。

    # ------------------------------------------------------------------ 运行装载
    def _get_run(self, run_id: str) -> _Run:
        with self._runs_lock:
            run = self._runs.get(run_id)
        if run is not None:
            return run
        state = self.store.get_run_state(run_id)
        if state is None:
            raise NotFoundError(f"运行不存在：{run_id}", code="RUN_NOT_FOUND")
        self._normalize_loaded_state(state)
        run = _Run(state)
        with self._runs_lock:
            existing = self._runs.get(run_id)
            if existing is not None:
                return existing
            self._runs[run_id] = run
        return run

    @staticmethod
    def _normalize_loaded_state(state: dict[str, Any]) -> None:
        """对从持久化恢复的 state 做兼容性补全（不改变既有字段）。"""

        eng = state.setdefault("engine", {})
        eng.setdefault("pending_tokens", [])
        eng.setdefault("active_tokens", {})
        eng.setdefault("joins", {})
        eng.setdefault("progress_version", 0)
        eng.setdefault("stall", {"count": 0, "last": {}})
        eng.setdefault("conflict_pairs", [])
        eng.setdefault("conflict_history", [])
        eng.setdefault("last_branch_results", {})
        eng.setdefault("extensions", {k: 0 for k in EXTEND_KEYS})
        eng.setdefault("visit_starts", {})
        eng.setdefault("token_seq", 0)
        if "clock_mode" not in eng:
            st = state.get("run", {}).get("status")
            eng["clock_mode"] = "running" if st in ("running", "queued") else "waiting" if st in ("paused", "blocked") else "stopped"
            eng["clock_ts"] = iso_to_ms(state.get("run", {}).get("updated_at")) or now_ms()
        run = state.get("run", {})
        run.setdefault("pause_requested", False)
        run.setdefault("cancel_requested", False)
        run.setdefault("open_questions", [])
        run.setdefault("state", {})
        run.setdefault("metadata", {})
        run.setdefault("usage", {})
        usage = run["usage"]
        for k in ("steps", "agent_calls", "tool_calls", "tokens", "input_tokens", "output_tokens", "wall_ms", "active_ms", "waiting_ms"):
            usage.setdefault(k, 0)

    # ------------------------------------------------------------------ 创建 / 查询
    def create_run(
        self,
        workflow_name: str,
        *,
        version: int | None = None,
        inputs: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """创建运行并后台启动；返回 ``(RunSnapshot, created)``（幂等命中时 created=False）。"""

        wf = self.store.get_workflow(workflow_name, version)
        if wf is None:
            if version is not None:
                raise NotFoundError(
                    f"工作流 {workflow_name} 的版本 {version} 不存在",
                    code="WORKFLOW_VERSION_NOT_FOUND",
                    details={"workflow": workflow_name, "version": version},
                )
            raise NotFoundError(f"工作流不存在：{workflow_name}", code="WORKFLOW_NOT_FOUND")
        spec = wf["spec"]
        if not isinstance(spec, dict) or not spec.get("nodes"):
            raise ConflictError("已保存的工作流定义损坏，无法启动", code="WORKFLOW_INVALID")
        try:
            resolved_inputs = resolve_inputs(spec, inputs if inputs is not None else {})
        except LoomError:
            raise
        except Exception as exc:  # 输入校验异常统一为 INPUT_INVALID
            raise ValidationError(f"输入不合法：{exc}", code="INPUT_INVALID", details={"errors": [{"path": "inputs", "code": "INVALID_INPUT", "message": str(exc)}]}) from exc
        meta = dict(metadata or {})
        title = meta.get("title")
        if not isinstance(title, str) or not title.strip():
            title = spec.get("title") or spec.get("name") or workflow_name
        title = _truncate_str(title, 300)

        run_id = _new_id("run", 12)
        nowi = now_iso()
        nowms = now_ms()
        policy = dict(spec.get("policy") or {})
        limits = {
            "max_steps": int(policy.get("max_steps", 24)),
            "max_visits_per_node": int(policy.get("max_visits_per_node", 3)),
            "max_agent_calls": int(policy.get("max_agent_calls", 16)),
            "max_tokens": int(policy.get("max_tokens", 200000)),
            "max_wall_seconds": policy.get("max_wall_seconds", 1800),
            "max_parallel": max(1, int(policy.get("max_parallel", 3))),
            "no_progress_limit": int(policy.get("no_progress_limit", 2)),
            "context_budget_tokens": max(1, int(policy.get("context_budget_tokens", 8000))),
        }
        nodes_state: dict[str, Any] = {}
        for node in spec.get("nodes", []):
            nid = node["id"]
            nodes_state[nid] = {
                "id": nid,
                "type": node.get("type"),
                "title": node.get("title") or nid,
                "status": "pending",
                "visits": 0,
                "duration_ms": 0,
                "started_at": None,
                "ended_at": None,
                "last_outcome": None,
                "last_summary": "",
                "active_attempt_id": None,
                "blocker_ids": [],
                "attempts": [],
            }
        usage = {
            "steps": 0,
            "agent_calls": 0,
            "tool_calls": 0,
            "tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "wall_ms": 0,
            "active_ms": 0,
            "waiting_ms": 0,
        }
        run_view = {
            "id": run_id,
            "workflow": spec.get("name", workflow_name),
            "workflow_version": int(spec.get("version", wf.get("version", 1))),
            "title": title,
            "status": "running",
            "created_at": nowi,
            "started_at": nowi,
            "ended_at": None,
            "updated_at": nowi,
            "inputs": resolved_inputs,
            "metadata": meta,
            "state": copy.deepcopy(spec.get("state") or {}),
            "open_questions": [],
            "pause_requested": False,
            "cancel_requested": False,
            "usage": usage,
            "error": None,
            "result": None,
            "cancel_reason": None,
        }
        entry_token = self._make_token(run_id, spec.get("entry"), state={"engine": {"token_seq": 0}})
        entry_token["id"] = _new_id("tok", 10)
        state = {
            "run": run_view,
            "workflow": spec,
            "edges": compile_edges(spec),
            "nodes": nodes_state,
            "blockers": [],
            "claims": [],
            "artifacts": [],
            "guidance": [],
            "decisions": [],
            "engine": {
                "limits": limits,
                "base_limits": copy.deepcopy(limits),
                "extensions": {k: 0 for k in EXTEND_KEYS},
                "pending_tokens": [entry_token],
                "active_tokens": {},
                "joins": {},
                "progress_version": 0,
                "stall": {"count": 0, "last": {}},
                "conflict_pairs": [],
                "conflict_history": [],
                "last_branch_results": {},
                "clock_mode": "running",
                "clock_ts": nowms,
                "created_ms": nowms,
                "started_ms": nowms,
                "ended_ms": None,
                "last_data": None,
                "last_data_node": None,
                "last_summary": "",
                "visit_starts": {},
                "token_seq": 1,
            },
        }
        events = [
            {
                "type": "run.created",
                "message": f"运行已创建：工作流 {run_view['workflow']} v{run_view['workflow_version']}",
                "payload": {"run_id": run_id, "workflow": run_view["workflow"], "workflow_version": run_view["workflow_version"], "title": title},
            },
            {
                "type": "run.started",
                "message": "运行开始执行",
                "payload": {"run_id": run_id, "entry": spec.get("entry")},
            },
        ]
        actual_id, created = self.store.create_run(state, events, idempotency_key=idempotency_key)
        if not created:
            run = self._get_run(actual_id)
            with run.lock:
                return self._snapshot_locked(run), False
        run = _Run(state)
        with self._runs_lock:
            self._runs[run_id] = run
        with run.lock:
            self._ensure_worker_locked(run)
            snap = self._snapshot_locked(run)
        return snap, True

    # ------------------------------------------------------------------ 快照 / 列表 / 事件 / 工件
    @staticmethod
    def _projected_usage_from_state(state: dict[str, Any], now: int | None = None) -> dict[str, Any]:
        now = now_ms() if now is None else now
        r = state["run"]
        eng = state.get("engine", {})
        u = r.get("usage", {})
        out = {
            "steps": int(u.get("steps", 0)),
            "agent_calls": int(u.get("agent_calls", 0)),
            "tool_calls": int(u.get("tool_calls", 0)),
            "tokens": int(u.get("tokens", 0)),
            "input_tokens": int(u.get("input_tokens", 0)),
            "output_tokens": int(u.get("output_tokens", 0)),
            "wall_ms": int(u.get("wall_ms", 0)),
            "active_ms": int(u.get("active_ms", 0)),
            "waiting_ms": int(u.get("waiting_ms", 0)),
        }
        mode = eng.get("clock_mode")
        ts = eng.get("clock_ts") or now
        if mode == "running":
            out["active_ms"] += max(0, now - ts)
        elif mode == "waiting":
            out["waiting_ms"] += max(0, now - ts)
        started = eng.get("started_ms")
        if started is not None:
            ended = eng.get("ended_ms")
            out["wall_ms"] = max(0, (ended if ended is not None else now) - started)
        out["tokens"] = out["input_tokens"] + out["output_tokens"]
        return out

    def _snapshot_locked(self, run: _Run) -> dict[str, Any]:
        state = run.state
        r = state["run"]
        now = now_ms()
        usage = self._projected_usage_from_state(state, now)
        run_view = {
            k: copy.deepcopy(r.get(k))
            for k in (
                "id",
                "workflow",
                "workflow_version",
                "title",
                "status",
                "created_at",
                "started_at",
                "ended_at",
                "updated_at",
                "inputs",
                "metadata",
                "state",
                "open_questions",
                "pause_requested",
                "cancel_requested",
                "error",
                "result",
                "cancel_reason",
            )
        }
        run_view["usage"] = usage
        wf = state.get("workflow", {})
        workflow_view = {
            "name": wf.get("name"),
            "version": wf.get("version"),
            "title": wf.get("title", ""),
            "description": wf.get("description", ""),
            "tags": wf.get("tags", []),
            "entry": wf.get("entry"),
            "inputs": wf.get("inputs", {}),
            "policy": wf.get("policy", {}),
            "nodes": wf.get("nodes", []),
        }
        events = self.store.get_event_tail(r["id"], 100)
        return copy.deepcopy(
            {
                "run": run_view,
                "workflow": workflow_view,
                "edges": state.get("edges", []),
                "nodes": state.get("nodes", {}),
                "blockers": state.get("blockers", []),
                "claims": state.get("claims", []),
                "artifacts": state.get("artifacts", []),
                "guidance": state.get("guidance", []),
                "decisions": state.get("decisions", []),
                "events": events,
                "server_time": now_iso(),
            }
        )

    def snapshot(self, run_id: str) -> dict[str, Any]:
        run = self._get_run(run_id)
        with run.lock:
            return self._snapshot_locked(run)

    def run_status(self, run_id: str) -> str:
        """轻量读取运行状态（SSE 轮询用，不构造完整快照）。"""

        run = self._get_run(run_id)
        with run.lock:
            return str(run.state["run"].get("status", ""))

    @staticmethod
    def _summary_from_state(state: dict[str, Any]) -> dict[str, Any]:
        r = state["run"]
        eng = state.get("engine", {})
        usage = Engine._projected_usage_from_state(state)
        open_blockers = [
            {"id": b["id"], "kind": b["kind"], "title": b.get("title", "")}
            for b in state.get("blockers", [])
            if b.get("status") == "open"
        ]
        current_nodes = [
            nid
            for nid, ns in state.get("nodes", {}).items()
            if ns.get("status") in ("running", "waiting")
        ]
        summary = ""
        result = r.get("result")
        if isinstance(result, dict) and result.get("summary"):
            summary = result["summary"]
        elif open_blockers:
            summary = open_blockers[0]["title"]
        else:
            summary = eng.get("last_summary") or ""
        out: dict[str, Any] = {
            "id": r["id"],
            "workflow": r.get("workflow"),
            "workflow_version": r.get("workflow_version"),
            "title": r.get("title", ""),
            "status": r.get("status"),
            "created_at": r.get("created_at"),
            "updated_at": r.get("updated_at"),
            "started_at": r.get("started_at"),
            "ended_at": r.get("ended_at"),
            "usage": usage,
            "open_blockers": open_blockers,
            "current_nodes": current_nodes,
        }
        if summary:
            out["summary"] = str(summary)[:500]
        return out

    def list_runs(
        self,
        *,
        status: str | None = None,
        workflow: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        states, total = self.store.list_run_states(status=status, workflow=workflow, limit=limit, offset=offset)
        summaries: list[dict[str, Any]] = []
        for state in states:
            rid = state.get("run", {}).get("id")
            with self._runs_lock:
                run = self._runs.get(rid) if rid else None
            if run is not None:
                with run.lock:
                    summaries.append(self._summary_from_state(run.state))
            else:
                summaries.append(self._summary_from_state(state))
        return {"runs": summaries, "total": total}

    def get_events(self, run_id: str, after_seq: int = 0, limit: int = 500) -> dict[str, Any]:
        self._get_run(run_id)  # 404 检查
        events = self.store.get_events(run_id, max(0, int(after_seq)), max(1, int(limit)))
        last_seq = int(events[-1]["seq"]) if events else max(0, int(after_seq))
        return {"events": events, "last_seq": last_seq}

    def get_artifact(self, artifact_id: str) -> dict[str, Any]:
        art = self.store.get_artifact(artifact_id)
        if art is None:
            raise NotFoundError(f"工件不存在：{artifact_id}", code="ARTIFACT_NOT_FOUND")
        return {
            "id": art["id"],
            "kind": art["kind"],
            "title": art["title"],
            "media_type": art["media_type"],
            "sha256": art["sha256"],
            "size": art["size"],
            "origin_node": art.get("origin_node"),
            "origin_attempt_id": art.get("origin_attempt_id"),
            "created_at": art.get("created_at"),
            "content": art["content"],
            "encoding": "utf-8",
        }

    # ------------------------------------------------------------------ 控制动作
    @staticmethod
    def _require_str(value: Any, name: str, *, allow_empty: bool = False) -> str:
        if not isinstance(value, str) or (not allow_empty and not value.strip()):
            raise ValidationError(f"{name} 必须是非空字符串", code="VALIDATION_ERROR", details={"field": name})
        return value

    def pause(self, run_id: str, reason: str | None = None) -> dict[str, Any]:
        run = self._get_run(run_id)
        with run.lock:
            r = run.state["run"]
            st = r["status"]
            if st == "paused":
                return self._snapshot_locked(run)
            if st in TERMINAL:
                raise StateError(f"终态运行不可暂停（当前 {st}）", code="RUN_TERMINAL")
            if st not in ("queued", "running"):
                raise StateError(f"仅 queued/running 状态可暂停（当前 {st}）", code="INVALID_STATE")
            if r.get("pause_requested"):
                return self._snapshot_locked(run)
            events: list[dict[str, Any]] = []
            r["pause_requested"] = True
            events.append(
                {
                    "type": "run.pause_requested",
                    "message": "开发者请求暂停，等待在途节点收尾" + (f"（{reason}）" if reason else ""),
                    "payload": {"reason": reason or ""},
                }
            )
            if not run.inflight:
                self._set_paused_locked(run, events)
            else:
                self._commit(run, events)
            run.wake.set()
            return self._snapshot_locked(run)

    def resume(self, run_id: str, guidance: str | None = None) -> dict[str, Any]:
        run = self._get_run(run_id)
        with run.lock:
            r = run.state["run"]
            st = r["status"]
            if st in TERMINAL:
                raise StateError(f"终态运行不可 resume（当前 {st}）", code="RUN_TERMINAL")
            if st != "paused":
                raise StateError(f"仅 paused 状态可 resume（当前 {st}）", code="INVALID_STATE")
            if guidance is not None and not isinstance(guidance, str):
                raise ValidationError("guidance 必须是字符串", code="VALIDATION_ERROR")
            events: list[dict[str, Any]] = []
            if guidance and guidance.strip():
                self._add_guidance_locked(run, guidance, "developer", kind="resume", events=events)
            r["pause_requested"] = False
            self._set_status_locked(run, "running", events, message="运行已恢复", error=None)
            events.append({"type": "run.resumed", "message": "运行已恢复", "payload": {"run_id": r["id"]}})
            self._commit(run, events)
            self._ensure_worker_locked(run)
            return self._snapshot_locked(run)

    def cancel(self, run_id: str, reason: str | None = None) -> dict[str, Any]:
        run = self._get_run(run_id)
        with run.lock:
            r = run.state["run"]
            st = r["status"]
            if st == "cancelled":
                return self._snapshot_locked(run)
            if st in ("completed", "failed"):
                raise StateError(f"终态运行不可取消（当前 {st}）", code="RUN_TERMINAL")
            if reason is not None and not isinstance(reason, str):
                raise ValidationError("reason 必须是字符串", code="VALIDATION_ERROR")
            r["cancel_reason"] = (reason.strip() if isinstance(reason, str) and reason.strip() else None) or r.get("cancel_reason") or "开发者取消"
            r["cancel_requested"] = True
            events: list[dict[str, Any]] = [
                {
                    "type": "run.cancel_requested",
                    "message": f"开发者请求取消运行：{r['cancel_reason']}",
                    "payload": {"reason": r["cancel_reason"]},
                }
            ]
            if not run.inflight:
                self._finalize_cancel_locked(run, events)
            else:
                r["updated_at"] = now_iso()
                self._commit(run, events)
            run.wake.set()
            return self._snapshot_locked(run)

    def steer(
        self,
        run_id: str,
        message: str,
        author: str = "developer",
        interrupt: bool = False,
    ) -> dict[str, Any]:
        self._require_str(message, "message")
        if author is None:
            author = "developer"
        if not isinstance(author, str):
            raise ValidationError("author 必须是字符串", code="VALIDATION_ERROR")
        if not isinstance(interrupt, bool):
            raise ValidationError("interrupt 必须是布尔值", code="VALIDATION_ERROR")
        run = self._get_run(run_id)
        with run.lock:
            r = run.state["run"]
            st = r["status"]
            if st in TERMINAL:
                raise StateError(f"终态运行不可 steer（当前 {st}）", code="RUN_TERMINAL")
            events: list[dict[str, Any]] = []
            self._add_guidance_locked(run, message, author or "developer", kind="steer", events=events)
            targets: list[str] = []
            if interrupt:
                for tid, info in list(run.inflight.items()):
                    tok = info["token"]
                    node = run.spec_nodes.get(tok.get("node_id"), {})
                    if node.get("type") in ("agent", "tool"):
                        run.interrupt_tokens.add(tid)
                        targets.append(tid)
                if targets:
                    events.append(
                        {
                            "type": "node.interrupt_requested",
                            "message": f"开发者请求中断在途尝试并携带引导重跑（{len(targets)} 个）",
                            "payload": {"tokens": targets},
                        }
                    )
            r["updated_at"] = now_iso()
            self._commit(run, events)
            if interrupt:
                run.wake.set()
            return self._snapshot_locked(run)

    def decide(
        self,
        run_id: str,
        blocker_id: str,
        decision: str,
        comment: str = "",
        data: Any = None,
    ) -> dict[str, Any]:
        self._require_str(blocker_id, "blocker_id")
        self._require_str(decision, "decision")
        if comment is None:
            comment = ""
        if not isinstance(comment, str):
            raise ValidationError("comment 必须是字符串", code="VALIDATION_ERROR")
        try:
            import json as _json

            _json.dumps(data, ensure_ascii=False)
        except Exception as exc:
            raise ValidationError(f"data 必须可 JSON 序列化：{exc}", code="VALIDATION_ERROR") from exc
        run = self._get_run(run_id)
        with run.lock:
            state = run.state
            r = state["run"]
            if r["status"] in TERMINAL:
                raise StateError(f"终态运行不可提交决策（当前 {r['status']}）", code="RUN_TERMINAL")
            blocker = next((b for b in state["blockers"] if b["id"] == blocker_id), None)
            if blocker is None:
                raise NotFoundError(f"blocker 不存在：{blocker_id}", code="BLOCKER_NOT_FOUND")
            if blocker.get("status") != "open":
                raise StateError(f"blocker 不是 open 状态：{blocker_id}", code="BLOCKER_NOT_OPEN")
            if blocker.get("kind") != "human_gate":
                raise StateError(f"blocker 不是 human_gate：{blocker_id}", code="NOT_HUMAN_GATE")
            gate_node_id = blocker.get("node_id")
            gate_node = run.spec_nodes.get(gate_node_id)
            if gate_node is None:
                raise StateError("human_gate 节点定义缺失", code="INVALID_STATE")
            options = blocker.get("options") or []
            allowed_ids = [o.get("id") for o in options]
            if decision not in allowed_ids:
                raise ValidationError(
                    f"decision 必须属于该 gate 的选项：{allowed_ids}",
                    code="INVALID_DECISION",
                    details={"allowed": allowed_ids, "decision": decision},
                )
            nowi = now_iso()
            nowms = now_ms()
            events: list[dict[str, Any]] = []
            dec = {
                "id": self._unique_id(state, "decisions", "dec", 8),
                "blocker_id": blocker_id,
                "node_id": gate_node_id,
                "decision": decision,
                "comment": comment,
                "data": copy.deepcopy(data),
                "created_at": nowi,
            }
            state["decisions"].append(dec)
            blocker["status"] = "resolved"
            blocker["resolved_at"] = nowi
            blocker["resolution"] = {"decision": decision, "comment": comment, "resolved_by": "developer"}
            events.append(
                {
                    "type": "decision.recorded",
                    "message": f"人工决策：{gate_node_id} → {decision}" + (f"（{_truncate_str(comment, 120)}）" if comment else ""),
                    "payload": {"decision_id": dec["id"], "blocker_id": blocker_id, "node_id": gate_node_id, "decision": decision, "comment": comment},
                }
            )
            events.append(
                {
                    "type": "blocker.resolved",
                    "message": f"阻塞已解除：{blocker.get('title', '')}",
                    "payload": {"blocker_id": blocker_id, "kind": "human_gate", "resolution": blocker["resolution"]},
                }
            )
            ns = state["nodes"][gate_node_id]
            summary = comment or f"人工决策：{decision}"
            ns["status"] = "done"
            ns["last_outcome"] = decision
            ns["last_summary"] = summary
            ns["ended_at"] = nowi
            ns["active_attempt_id"] = None
            self._finish_node_duration_locked(run, gate_node_id, nowms)
            gate_started = ns.get("started_at") or nowi
            dur = max(0, nowms - (iso_to_ms(gate_started) or nowms))
            att = {
                "id": self._unique_id(state, "gate_attempt_ids", "att", 10),
                "node_id": gate_node_id,
                "index": len(ns["attempts"]) + 1,
                "status": "completed",
                "started_at": gate_started,
                "ended_at": nowi,
                "duration_ms": dur,
                "outcome": decision,
                "summary": summary,
                "data": self._truncate_data(data),
                "error": None,
                "claims": [],
                "verdicts": [],
                "usage": {"input_tokens": 0, "output_tokens": 0, "tokens": 0},
                "tool_calls": [],
            }
            ns["attempts"].append(att)
            events.append(
                {
                    "type": "attempt.completed",
                    "message": f"人工门尝试完成（decision={decision}）",
                    "payload": {"attempt_id": att["id"], "node_id": gate_node_id, "outcome": decision, "status": "completed"},
                }
            )
            events.append(
                {
                    "type": "node.completed",
                    "message": f"节点 {gate_node_id} 完成（人工决策 {decision}）",
                    "payload": {"node_id": gate_node_id, "visit": ns.get("visits", 1), "outcome": decision, "summary": _truncate_str(summary, 400), "attempt_id": att["id"]},
                }
            )
            if data is not None:
                state["engine"]["last_data"] = self._cap_result_data(data)
                state["engine"]["last_data_node"] = gate_node_id
            if summary:
                state["engine"]["last_summary"] = summary
            state["engine"]["progress_version"] = int(state["engine"].get("progress_version", 0)) + 1
            self._record_completion_locked(run, gate_node_id, decision)
            target = (gate_node.get("next") or {}).get(decision)
            if target is None:
                target = (gate_node.get("next") or {}).get("default")
            route_tok = {"id": _new_id("tok", 10), "node_id": gate_node_id, "branch": None, "fork": None, "join": None}
            if target is None:
                newtok = self._new_token(run, gate_node_id, last_error=f"人工决策 outcome {decision} 未在 next 中声明")
                state["engine"]["pending_tokens"].append(newtok)
                self._block_unhandled_locked(run, gate_node, decision, events)
            else:
                self._route_success_locked(run, route_tok, target, decision, summary, data, events)
            self._set_status_locked(run, "running", events, message=f"人工决策 {decision} 已记录，继续执行", error=None)
            self._commit(run, events)
            self._ensure_worker_locked(run)
            return self._snapshot_locked(run)

    def retry(
        self,
        run_id: str,
        guidance: str | None = None,
        blocker_id: str | None = None,
        extend: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if guidance is not None and not isinstance(guidance, str):
            raise ValidationError("guidance 必须是字符串", code="VALIDATION_ERROR")
        if blocker_id is not None and (not isinstance(blocker_id, str) or not blocker_id.strip()):
            raise ValidationError("blocker_id 必须是非空字符串", code="VALIDATION_ERROR")
        if extend is not None:
            if not isinstance(extend, dict):
                raise ValidationError("extend 必须是对象", code="INVALID_EXTEND")
            for k, v in extend.items():
                if k not in EXTEND_KEYS:
                    raise ValidationError(f"extend 不支持字段 {k!r}；允许：{list(EXTEND_KEYS)}", code="INVALID_EXTEND")
                if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                    raise ValidationError(f"extend.{k} 必须是非负数字", code="INVALID_EXTEND")
        run = self._get_run(run_id)
        with run.lock:
            state = run.state
            r = state["run"]
            eng = state["engine"]
            st = r["status"]
            if st in TERMINAL:
                raise StateError(f"终态运行不可 retry（当前 {st}）", code="RUN_TERMINAL")
            if st != "blocked":
                raise StateError(f"仅 blocked 状态可 retry（当前 {st}）", code="INVALID_STATE")
            open_blockers = [b for b in state["blockers"] if b.get("status") == "open"]
            if any(b.get("kind") == "human_gate" for b in open_blockers):
                raise StateError(
                    "人工门尚未决策，请先 POST /runs/{id}/decisions 提交决策", code="HUMAN_GATE_OPEN"
                )
            target_blocker = None
            if blocker_id is not None:
                target_blocker = next((b for b in state["blockers"] if b["id"] == blocker_id), None)
                if target_blocker is None:
                    raise NotFoundError(f"blocker 不存在：{blocker_id}", code="BLOCKER_NOT_FOUND")
                if target_blocker.get("status") != "open":
                    raise StateError(f"blocker 不是 open 状态：{blocker_id}", code="BLOCKER_NOT_OPEN")
                if target_blocker.get("kind") == "human_gate":
                    raise StateError("人工门尚未决策，请先 POST /runs/{id}/decisions 提交决策", code="HUMAN_GATE_OPEN")
            pending = eng.get("pending_tokens") or []
            if not pending and not run.inflight:
                raise StateError("该阻塞没有可恢复的待执行 token，无法 retry", code="NO_PENDING_TOKEN")
            deltas: dict[str, Any]
            if extend is None:
                deltas = dict(DEFAULT_RETRY_EXTEND)
            else:
                deltas = {k: v for k, v in extend.items()}
            nowi = now_iso()
            events: list[dict[str, Any]] = [
                {
                    "type": "run.retry_requested",
                    "message": "开发者请求重试并解除阻塞",
                    "payload": {"blocker_id": blocker_id, "extend": deltas, "guidance": _truncate_str(guidance or "", 400)},
                }
            ]
            limits = eng["limits"]
            ext = eng.setdefault("extensions", {k: 0 for k in EXTEND_KEYS})
            for k in EXTEND_KEYS:
                delta = deltas.get(k, 0)
                if not delta:
                    continue
                ext[k] = ext.get(k, 0) + delta
                if k == "visits":
                    limits["max_visits_per_node"] = limits.get("max_visits_per_node", 0) + delta
                else:
                    limits[EXTEND_TO_LIMIT[k]] = limits.get(EXTEND_TO_LIMIT[k], 0) + delta
            if guidance and guidance.strip():
                self._add_guidance_locked(run, guidance, "developer", kind="retry", events=events)
            # 清除可重试 blocker
            for b in open_blockers:
                b["status"] = "resolved"
                b["resolved_at"] = nowi
                b["resolution"] = {"resolved_by": "developer", "guidance": _truncate_str(guidance or "", 400)}
                events.append(
                    {
                        "type": "blocker.resolved",
                        "message": f"阻塞已解除：{b.get('title', '')}",
                        "payload": {"blocker_id": b["id"], "kind": b.get("kind"), "resolution": b["resolution"]},
                    }
                )
            # 重置无进展基线；给待执行 token 新的尝试额度与已消费的失败计数清零
            eng["stall"] = {"count": 0, "last": {}}
            for tok in pending:
                tok["failures"] = 0
            r["pause_requested"] = False
            self._set_status_locked(run, "running", events, message="开发者重试，继续执行", error=None)
            self._commit(run, events)
            self._ensure_worker_locked(run)
            return self._snapshot_locked(run)

    # ------------------------------------------------------------------ 底层状态助手（均需持 run.lock）
    @staticmethod
    def _unique_id(state: dict[str, Any], bucket: str, prefix: str, n: int) -> str:
        used: set[str] = set()
        for key in ("blockers", "claims", "guidance", "decisions", "artifacts"):
            for item in state.get(key, []):
                if isinstance(item, dict) and item.get("id"):
                    used.add(item["id"])
        for ns in state.get("nodes", {}).values():
            for att in ns.get("attempts", []):
                used.add(att.get("id"))
        while True:
            cid = _new_id(prefix, n)
            if cid not in used:
                return cid

    def _commit(self, run: _Run, events: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """持锁调用：累计时钟、更新 updated_at/wall_ms，并事务性写快照+事件。"""

        nowms = now_ms()
        self._accrue_clock_locked(run, nowms)
        state = run.state
        r = state["run"]
        eng = state["engine"]
        r["updated_at"] = now_iso()
        u = r["usage"]
        u["tokens"] = int(u.get("input_tokens", 0)) + int(u.get("output_tokens", 0))
        if eng.get("started_ms") is not None:
            u["wall_ms"] = max(0, (eng.get("ended_ms") if eng.get("ended_ms") is not None else nowms) - eng["started_ms"])
        return self.store.commit_run(r["id"], state, events or [])

    @staticmethod
    def _accrue_clock_locked(run: _Run, now: int | None = None) -> None:
        now = now_ms() if now is None else now
        eng = run.state["engine"]
        mode = eng.get("clock_mode")
        ts = eng.get("clock_ts") or now
        delta = max(0, now - ts)
        u = run.state["run"]["usage"]
        if mode == "running":
            u["active_ms"] = int(u.get("active_ms", 0)) + delta
        elif mode == "waiting":
            u["waiting_ms"] = int(u.get("waiting_ms", 0)) + delta
        eng["clock_ts"] = now

    def _set_status_locked(
        self,
        run: _Run,
        new: str,
        events: list[dict[str, Any]],
        *,
        message: str | None = None,
        error: Any = _UNSET,
    ) -> bool:
        r = run.state["run"]
        eng = run.state["engine"]
        old = r["status"]
        if old == new:
            if error is not _UNSET:
                r["error"] = error
            return False
        nowms = now_ms()
        self._accrue_clock_locked(run, nowms)
        r["status"] = new
        if new in ("running", "queued"):
            eng["clock_mode"] = "running"
        elif new in ("paused", "blocked"):
            eng["clock_mode"] = "waiting"
        else:
            eng["clock_mode"] = "stopped"
            eng["ended_ms"] = nowms
            r["ended_at"] = now_iso()
        if error is not _UNSET:
            r["error"] = error
        events.append(
            {
                "type": "run.status_changed",
                "message": message or f"运行状态：{old} → {new}",
                "payload": {"from": old, "to": new},
            }
        )
        return True

    def _add_guidance_locked(
        self, run: _Run, message: str, author: str, *, kind: str, events: list[dict[str, Any]]
    ) -> dict[str, Any]:
        state = run.state
        gid = self._unique_id(state, "guidance", "gd", 8)
        g = {
            "id": gid,
            "message": message,
            "author": author or "developer",
            "created_at": now_iso(),
            "status": "active",
            "kind": kind,
        }
        state["guidance"].append(g)
        state["engine"]["progress_version"] = int(state["engine"].get("progress_version", 0)) + 1
        events.append(
            {
                "type": "guidance.added",
                "message": f"新增{'中断' if kind == 'steer' else ''}引导（{g['author']}）：{_truncate_str(message, 120)}",
                "payload": {"guidance_id": gid, "message": message, "author": g["author"], "kind": kind},
            }
        )
        return g

    def _new_token(
        self,
        run: _Run,
        node_id: str,
        *,
        branch: str | None = None,
        fork: str | None = None,
        join: str | None = None,
        last_error: str | None = None,
    ) -> dict[str, Any]:
        eng = run.state["engine"]
        eng["token_seq"] = int(eng.get("token_seq", 0)) + 1
        return {
            "id": _new_id("tok", 10),
            "node_id": node_id,
            "entered": False,
            "visit": 0,
            "attempt": 0,
            "failures": 0,
            "branch": branch,
            "fork": fork,
            "join": join,
            "last_error": last_error,
            "prior_tool_results": [],
        }

    @staticmethod
    def _make_token(run_id: str, node_id: str, state: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "id": _new_id("tok", 10),
            "node_id": node_id,
            "entered": False,
            "visit": 0,
            "attempt": 0,
            "failures": 0,
            "branch": None,
            "fork": None,
            "join": None,
            "last_error": None,
            "prior_tool_results": [],
        }

    def _route_success_locked(
        self,
        run: _Run,
        tok: dict[str, Any],
        target: str,
        outcome: str,
        summary: str,
        data: Any,
        events: list[dict[str, Any]],
        *,
        error: bool = False,
        error_message: str | None = None,
    ) -> dict[str, Any] | None:
        """处理成功/错误路由：分支到达 join 则登记并可能调度 join；否则创建下一 token。"""

        state = run.state
        eng = state["engine"]
        branch = tok.get("branch")
        join_id = tok.get("join")
        fork_id = tok.get("fork")
        if branch and join_id and join_id in eng.get("joins", {}):
            if target == join_id:
                j = eng["joins"][join_id]
                if branch not in j.setdefault("buffer", {}):
                    res = {
                        "branch": branch,
                        "node_id": tok.get("node_id"),
                        "outcome": outcome,
                        "summary": summary or "",
                        "data": self._cap_result_data(data),
                        "status": "failed" if (error or outcome == "error") else "completed",
                    }
                    if error_message:
                        res["error"] = _truncate_str(error_message, 1000)
                    j["buffer"][branch] = res
                self._maybe_schedule_join_locked(run, join_id, events)
                return None
            nxt = self._new_token(run, target, branch=branch, fork=fork_id, join=join_id)
            eng["pending_tokens"].append(nxt)
            return nxt
        nxt = self._new_token(run, target, join=join_id if target == join_id else None)
        eng["pending_tokens"].append(nxt)
        return nxt

    def _maybe_schedule_join_locked(self, run: _Run, join_id: str, events: list[dict[str, Any]]) -> None:
        eng = run.state["engine"]
        j = eng.get("joins", {}).get(join_id)
        if not j or j.get("scheduled"):
            return
        branches = j.get("branches") or []
        buf = j.get("buffer") or {}
        if branches and all(b in buf for b in branches):
            j["scheduled"] = True
            jt = self._new_token(run, join_id, fork=j.get("fork"), join=join_id)
            eng["pending_tokens"].append(jt)

    def _record_completion_locked(self, run: _Run, node_id: str, outcome: str) -> bool:
        """无进展检测：同节点以相同 outcome 再次完成且期间 progress_version 未变 → 记一次停滞。"""

        eng = run.state["engine"]
        stall = eng.setdefault("stall", {"count": 0, "last": {}})
        last = stall.setdefault("last", {})
        pv = int(eng.get("progress_version", 0))
        prev = last.get(node_id)
        if prev is not None and prev.get("outcome") == outcome and prev.get("pv") == pv:
            stall["count"] = int(stall.get("count", 0)) + 1
        else:
            stall["count"] = 0
        last[node_id] = {"outcome": outcome, "pv": pv}
        limit = int(eng.get("limits", {}).get("no_progress_limit", 2) or 0)
        return limit > 0 and int(stall["count"]) >= limit

    def _block_locked(
        self,
        run: _Run,
        kind: str,
        title: str,
        message: str,
        events: list[dict[str, Any]],
        *,
        node_id: str | None = None,
        details: dict[str, Any] | None = None,
        error_code: str | None = None,
    ) -> dict[str, Any]:
        state = run.state
        nowi = now_iso()
        bid = self._unique_id(state, "blockers", "blk", 10)
        blocker: dict[str, Any] = {
            "id": bid,
            "kind": kind,
            "status": "open",
            "title": title,
            "message": message,
            "node_id": node_id,
            "node_run_id": None,
            "created_at": nowi,
            "resolved_at": None,
            "resolution": None,
            "details": details or {},
        }
        state["blockers"].append(blocker)
        ns = state["nodes"].get(node_id) if node_id else None
        if ns is not None:
            ns.setdefault("blocker_ids", []).append(bid)
        events.append(
            {
                "type": "blocker.opened",
                "message": f"阻塞：{title}",
                "payload": {"blocker_id": bid, "kind": kind, "node_id": node_id, "title": title, "message": message},
            }
        )
        if ns is not None:
            events.append(
                {
                    "type": "node.blocked",
                    "message": f"节点 {node_id} 受阻：{_truncate_str(message, 160)}",
                    "payload": {"node_id": node_id, "blocker_id": bid, "kind": kind},
                }
            )
        err = {"code": error_code or kind.upper(), "message": message}
        self._set_status_locked(run, "blocked", events, message=f"运行阻塞：{title}", error=err)
        return blocker

    def _block_no_progress_locked(
        self, run: _Run, node_id: str, outcome: str, events: list[dict[str, Any]]
    ) -> None:
        eng = run.state["engine"]
        stall = eng.get("stall", {})
        count = int(stall.get("count", 0))
        limit = int(eng.get("limits", {}).get("no_progress_limit", 2) or 0)
        msg = (
            f"节点 {node_id} 以相同 outcome「{outcome}」连续 {count} 次完成，且期间没有新增/变更的工件、claim、state 或引导"
            f"（阈值 {limit}）；已暂停调度以防死循环。请补充引导/证据或 /retry 后继续。"
        )
        self._block_locked(
            run,
            "no_progress",
            "检测到无进展循环",
            msg,
            events,
            node_id=node_id,
            details={
                "node_id": node_id,
                "outcome": outcome,
                "stall_count": count,
                "limit": limit,
                "progress_version": int(eng.get("progress_version", 0)),
                "next_nodes": [t.get("node_id") for t in eng.get("pending_tokens", [])],
            },
            error_code="NO_PROGRESS",
        )

    def _block_unhandled_locked(
        self, run: _Run, node: dict[str, Any], outcome: str, events: list[dict[str, Any]]
    ) -> None:
        allowed = list((node.get("next") or {}).keys())
        msg = (
            f"节点 {node['id']} 返回了未声明的 outcome「{outcome}」；next 中声明的 outcome：{allowed}。"
            "已保留待执行 token，可补充引导后 /retry 或 /steer 重跑该节点。"
        )
        self._block_locked(
            run,
            "unhandled_outcome",
            "未匹配的 outcome",
            msg,
            events,
            node_id=node["id"],
            details={"node_id": node["id"], "outcome": outcome, "allowed_outcomes": allowed},
            error_code="UNHANDLED_OUTCOME",
        )

    def _finalize_cancel_locked(self, run: _Run, events: list[dict[str, Any]]) -> None:
        state = run.state
        r = state["run"]
        if r["status"] == "cancelled":
            return
        nowi = now_iso()
        for b in state["blockers"]:
            if b.get("status") == "open":
                b["status"] = "dismissed"
                b["resolved_at"] = nowi
                b["resolution"] = {"resolved_by": "engine", "reason": "run cancelled"}
                events.append(
                    {
                        "type": "blocker.resolved",
                        "message": f"运行取消，阻塞关闭：{b.get('title', '')}",
                        "payload": {"blocker_id": b["id"], "kind": b.get("kind"), "status": "dismissed"},
                    }
                )
        for ns in state["nodes"].values():
            if ns.get("status") in _TERMINAL_NODE_STATUSES:
                ns["status"] = "pending"
                ns["active_attempt_id"] = None
                ns["ended_at"] = None
        eng = state["engine"]
        eng["pending_tokens"] = []
        eng["active_tokens"] = {}
        r["result"] = None
        r["error"] = None
        r["cancel_requested"] = True
        r["pause_requested"] = False
        self._set_status_locked(run, "cancelled", events, message=f"运行已取消：{r.get('cancel_reason') or '开发者取消'}", error=None)
        events.append(
            {
                "type": "run.cancelled",
                "message": f"运行已取消：{r.get('cancel_reason') or '开发者取消'}",
                "payload": {"run_id": r["id"], "reason": r.get("cancel_reason")},
            }
        )
        self._commit(run, events)

    def _set_paused_locked(self, run: _Run, events: list[dict[str, Any]]) -> None:
        r = run.state["run"]
        self._set_status_locked(run, "paused", events, message="运行已暂停（在途节点已收尾）")
        events.append({"type": "run.paused", "message": "运行已暂停，等待 resume", "payload": {"run_id": r["id"]}})
        self._commit(run, events)

    def _finish_node_duration_locked(self, run: _Run, node_id: str, nowms: int | None = None) -> None:
        nowms = now_ms() if nowms is None else nowms
        eng = run.state["engine"]
        ns = run.state["nodes"].get(node_id)
        if ns is None:
            return
        start = eng.setdefault("visit_starts", {}).pop(node_id, None)
        if start is not None:
            ns["duration_ms"] = int(ns.get("duration_ms", 0)) + max(0, nowms - int(start))

    def _release_inflight_locked(self, run: _Run, token_id: str) -> None:
        run.inflight.pop(token_id, None)
        run.state["engine"].get("active_tokens", {}).pop(token_id, None)

    # ------------------------------------------------------------------ 节点内联执行（fork / join / gate / end）
    def _precheck_and_enter_locked(self, run: _Run, tok: dict[str, Any], events: list[dict[str, Any]]) -> bool:
        """启动节点前的护栏检查（步数/访问/agent 调用/token/墙钟）；超限则阻塞并保留 token。"""

        state = run.state
        eng = state["engine"]
        limits = eng["limits"]
        u = state["run"]["usage"]
        nid = tok["node_id"]
        node = run.spec_nodes.get(nid)
        ns = state["nodes"].get(nid)
        if node is None or ns is None:
            self._block_locked(run, "node_error", "节点定义缺失", f"节点 {nid} 不在工作流定义中", events, node_id=nid, error_code="NODE_ERROR")
            return False
        ntype = node.get("type")
        nowms = now_ms()
        elapsed = max(0, nowms - int(eng.get("started_ms") or nowms))
        kind = code = msg = None
        details: dict[str, Any] = {}
        if ntype != "end":
            wall_limit = float(limits.get("max_wall_seconds", 1800)) * 1000
            ext = eng.get("extensions", {})
            if node.get("max_visits") is not None:
                vlimit = int(node["max_visits"]) + int(ext.get("visits", 0) or 0)
            else:
                vlimit = int(limits.get("max_visits_per_node", 3))
            if elapsed >= wall_limit:
                kind, code = "budget_exhausted", "BUDGET_EXHAUSTED"
                msg = f"墙钟预算耗尽：已用 {elapsed / 1000:.1f}s，上限 {float(limits.get('max_wall_seconds', 1800)):.1f}s；已保留待执行 token，/retry 可放宽后继续"
                details = {"budget": "wall_seconds", "used_ms": elapsed, "limit": limits.get("max_wall_seconds"), "node_id": nid}
            elif ns.get("visits", 0) + 1 > vlimit:
                kind, code = "loop_limit_exceeded", "LOOP_LIMIT_EXCEEDED"
                msg = f"节点 {nid} 访问次数达到上限：已访问 {ns.get('visits', 0)} 次 / 上限 {vlimit}；/retry 可放宽后继续"
                details = {"budget": "visits", "node_id": nid, "used": ns.get("visits", 0), "limit": vlimit}
            elif ntype not in ("fork", "end") and int(u.get("steps", 0)) + 1 > int(limits.get("max_steps", 24)):
                kind, code = "loop_limit_exceeded", "LOOP_LIMIT_EXCEEDED"
                msg = f"步骤预算耗尽：已用 {u.get('steps', 0)} / 上限 {limits.get('max_steps')}；/retry 可放宽后继续"
                details = {"budget": "steps", "node_id": nid, "used": u.get("steps", 0), "limit": limits.get("max_steps")}
            elif ntype == "agent" and int(u.get("agent_calls", 0)) + 1 > int(limits.get("max_agent_calls", 16)):
                kind, code = "budget_exhausted", "BUDGET_EXHAUSTED"
                msg = f"Agent 调用预算耗尽：已用 {u.get('agent_calls', 0)} / 上限 {limits.get('max_agent_calls')}；/retry 可放宽后继续"
                details = {"budget": "agent_calls", "node_id": nid, "used": u.get("agent_calls", 0), "limit": limits.get("max_agent_calls")}
            elif int(u.get("tokens", 0)) >= int(limits.get("max_tokens", 200000)):
                kind, code = "budget_exhausted", "BUDGET_EXHAUSTED"
                msg = f"Token 预算耗尽：已用 {u.get('tokens', 0)} / 上限 {limits.get('max_tokens')}；/retry 可放宽后继续"
                details = {"budget": "tokens", "node_id": nid, "used": u.get("tokens", 0), "limit": limits.get("max_tokens")}
        if kind is not None:
            self._block_locked(run, kind, "循环护栏触发" if kind == "loop_limit_exceeded" else "预算耗尽", msg or "", events, node_id=nid, details=details, error_code=code)
            return False
        self._enter_token_locked(run, tok, node, ns, events)
        return True

    def _enter_token_locked(
        self, run: _Run, tok: dict[str, Any], node: dict[str, Any], ns: dict[str, Any], events: list[dict[str, Any]]
    ) -> None:
        state = run.state
        eng = state["engine"]
        nid = node["id"]
        nowi = now_iso()
        nowms = now_ms()
        ns["visits"] = int(ns.get("visits", 0)) + 1
        tok["visit"] = ns["visits"]
        tok["entered"] = True
        tok["attempt"] = 0
        tok["failures"] = 0
        ns["status"] = "running"
        ns["started_at"] = nowi
        ns["ended_at"] = None
        ns["active_attempt_id"] = None
        eng.setdefault("visit_starts", {})[nid] = nowms
        if node.get("type") not in ("fork", "end"):
            state["run"]["usage"]["steps"] = int(state["run"]["usage"].get("steps", 0)) + 1
        events.append(
            {
                "type": "node.started",
                "message": f"节点 {nid}（{node.get('title') or nid}）开始执行（第 {ns['visits']} 次访问）",
                "payload": {"node_id": nid, "type": node.get("type"), "visit": ns["visits"], "title": node.get("title") or nid},
            }
        )

    def _exec_fork_locked(self, run: _Run, tok: dict[str, Any], events: list[dict[str, Any]]) -> None:
        state = run.state
        eng = state["engine"]
        node = run.spec_nodes[tok["node_id"]]
        ns = state["nodes"][node["id"]]
        nowi = now_iso()
        nowms = now_ms()
        branches = list(node.get("branches") or [])
        join_id = node.get("join")
        # 新一轮 fork 重置上一轮 join 的分支结果，避免下游 Agent 读到过期结果
        eng["last_branch_results"] = {}
        # 新一轮 fork 重置 join 汇聚状态
        eng.setdefault("joins", {})[join_id] = {
            "fork": node["id"],
            "branches": branches,
            "buffer": {},
            "scheduled": False,
            "processed": False,
        }
        ns["status"] = "done"
        ns["last_outcome"] = "done"
        ns["last_summary"] = f"派发 {len(branches)} 个并行分支"
        ns["ended_at"] = nowi
        self._finish_node_duration_locked(run, node["id"], nowms)
        events.append(
            {
                "type": "node.completed",
                "message": f"节点 {node['id']} 派发 {len(branches)} 个并行分支",
                "payload": {"node_id": node["id"], "visit": ns.get("visits", 1), "outcome": "done", "branches": branches, "join": join_id},
            }
        )
        for entry in branches:
            nxt = self._new_token(run, entry, branch=entry, fork=node["id"], join=join_id)
            eng["pending_tokens"].append(nxt)

    def _exec_join_locked(self, run: _Run, tok: dict[str, Any], events: list[dict[str, Any]]) -> None:
        state = run.state
        eng = state["engine"]
        node = run.spec_nodes[tok["node_id"]]
        nid = node["id"]
        ns = state["nodes"][nid]
        nowi = now_iso()
        nowms = now_ms()
        join_id = tok.get("join")
        j = eng.get("joins", {}).get(join_id, {}) if join_id else {}
        buf = j.get("buffer", {}) if isinstance(j, dict) else {}
        order = j.get("branches") if isinstance(j, dict) and j.get("branches") else list(buf.keys())
        branch_results = {b: buf[b] for b in order if b in buf}
        data = {"branch_results": branch_results}
        summary = f"已合并 {len(branch_results)} 个分支结果"
        started = ns.get("started_at") or nowi
        dur = max(0, nowms - (iso_to_ms(started) or nowms))
        att = {
            "id": self._unique_id(state, "attempts", "att", 10),
            "node_id": nid,
            "index": len(ns["attempts"]) + 1,
            "status": "completed",
            "started_at": started,
            "ended_at": nowi,
            "duration_ms": dur,
            "outcome": "done",
            "summary": summary,
            "data": self._truncate_data(data),
            "error": None,
            "claims": [],
            "verdicts": [],
            "usage": {"input_tokens": 0, "output_tokens": 0, "tokens": 0},
            "tool_calls": [],
        }
        ns["attempts"].append(att)
        ns["status"] = "done"
        ns["last_outcome"] = "done"
        ns["last_summary"] = summary
        ns["ended_at"] = nowi
        ns["active_attempt_id"] = None
        self._finish_node_duration_locked(run, nid, nowms)
        if isinstance(j, dict):
            j["processed"] = True
        # join 合并后的分支结果对下游 Agent 可见（ContextPacket.branch_results / user_prompt）
        eng["last_branch_results"] = branch_results
        eng["last_data"] = self._cap_result_data(data)
        eng["last_data_node"] = nid
        eng["last_summary"] = summary
        events.append(
            {
                "type": "attempt.completed",
                "message": f"join 尝试完成（合并 {len(branch_results)} 个分支）",
                "payload": {"attempt_id": att["id"], "node_id": nid, "outcome": "done", "status": "completed"},
            }
        )
        events.append(
            {
                "type": "node.completed",
                "message": f"节点 {nid} 完成（join，合并 {len(branch_results)} 个分支结果）",
                "payload": {"node_id": nid, "visit": ns.get("visits", 1), "outcome": "done", "summary": summary, "attempt_id": att["id"]},
            }
        )
        stall_hit = self._record_completion_locked(run, nid, "done")
        nxt = node.get("next") or {}
        target = nxt.get("done")
        if target is None:
            target = nxt.get("default")
        if target is None:
            newtok = self._new_token(run, nid, last_error="join 的 next 缺少 done/default 路由；请修复工作流")
            eng["pending_tokens"].append(newtok)
            self._block_unhandled_locked(run, node, "done", events)
            return
        self._route_success_locked(run, {"node_id": nid, "branch": tok.get("branch"), "fork": tok.get("fork"), "join": join_id}, target, "done", summary, data, events)
        if stall_hit:
            self._block_no_progress_locked(run, nid, "done", events)

    def _exec_gate_locked(self, run: _Run, tok: dict[str, Any], events: list[dict[str, Any]]) -> None:
        state = run.state
        node = run.spec_nodes[tok["node_id"]]
        nid = node["id"]
        ns = state["nodes"][nid]
        eng = state["engine"]
        nowi = now_iso()
        ctx = {
            "inputs": state["run"].get("inputs", {}),
            "state": state["run"].get("state", {}),
            "run_id": state["run"]["id"],
            "visit": tok.get("visit", 1),
            "attempt": 1,
            "last_summary": eng.get("last_summary", ""),
        }
        prompt = spec_render_template(node.get("prompt", "") or "", ctx)
        options = [
            {"id": d.get("id"), "label": d.get("label", d.get("id")), "description": d.get("description", "")}
            for d in (node.get("decisions") or [])
        ]
        bid = self._unique_id(state, "blockers", "blk", 10)
        blocker: dict[str, Any] = {
            "id": bid,
            "kind": "human_gate",
            "status": "open",
            "title": f"人工审批：{node.get('title') or nid}",
            "message": prompt or f"请对节点「{node.get('title') or nid}」做出决策",
            "node_id": nid,
            "node_run_id": None,
            "created_at": nowi,
            "resolved_at": None,
            "resolution": None,
            "options": options,
            "details": {"prompt": prompt, "visit": tok.get("visit", 1), "decisions": options},
        }
        state["blockers"].append(blocker)
        ns["status"] = "waiting"
        ns["active_attempt_id"] = None
        ns.setdefault("blocker_ids", []).append(bid)
        events.append(
            {
                "type": "node.waiting_human",
                "message": f"节点 {nid} 等待人工决策（{len(options)} 个选项）",
                "payload": {"node_id": nid, "blocker_id": bid, "prompt": prompt, "options": options},
            }
        )
        events.append(
            {
                "type": "blocker.opened",
                "message": f"阻塞：{blocker['title']}",
                "payload": {"blocker_id": bid, "kind": "human_gate", "node_id": nid, "title": blocker["title"], "message": blocker["message"], "options": options},
            }
        )
        self._set_status_locked(run, "blocked", events, message="等待人工审批", error=None)

    def _exec_end_locked(self, run: _Run, tok: dict[str, Any], events: list[dict[str, Any]]) -> None:
        state = run.state
        eng = state["engine"]
        node = run.spec_nodes[tok["node_id"]]
        nid = node["id"]
        ns = state["nodes"][nid]
        nowi = now_iso()
        nowms = now_ms()
        ctx = {
            "inputs": state["run"].get("inputs", {}),
            "state": state["run"].get("state", {}),
            "run_id": state["run"]["id"],
            "visit": tok.get("visit", 1),
            "attempt": 1,
            "last_summary": eng.get("last_summary", "") or "",
        }
        summary_tpl = node.get("summary")
        if isinstance(summary_tpl, str) and summary_tpl != "":
            summary = spec_render_template(summary_tpl, ctx)
            if summary == "" and eng.get("last_summary"):
                summary = eng.get("last_summary") or ""
        else:
            summary = eng.get("last_summary") or ""
        data = copy.deepcopy(eng.get("last_data")) if eng.get("last_data") is not None else None
        status = node.get("status") if node.get("status") in ("completed", "failed") else "completed"
        ns["status"] = "done" if status == "completed" else "failed"
        ns["last_outcome"] = "done"
        ns["last_summary"] = summary
        ns["ended_at"] = nowi
        ns["active_attempt_id"] = None
        self._finish_node_duration_locked(run, nid, nowms)
        if status == "completed":
            events.append(
                {
                    "type": "node.completed",
                    "message": f"节点 {nid} 完成（end），工作流结算",
                    "payload": {"node_id": nid, "visit": ns.get("visits", 1), "outcome": "done", "summary": _truncate_str(summary, 500)},
                }
            )
        else:
            events.append(
                {
                    "type": "node.failed",
                    "message": f"节点 {nid} 以 failed 状态结束工作流",
                    "payload": {"node_id": nid, "visit": ns.get("visits", 1), "outcome": "failed", "summary": _truncate_str(summary, 500)},
                }
            )
        self._finalize_run_locked(run, status, summary, data, events)

    def _finalize_run_locked(
        self, run: _Run, status: str, summary: str, data: Any, events: list[dict[str, Any]]
    ) -> None:
        state = run.state
        r = state["run"]
        nowi = now_iso()
        nowms = now_ms()
        error = None
        if status == "failed":
            error = {"code": "WORKFLOW_FAILED", "message": summary or "工作流以 failed 状态结束"}
        self._set_status_locked(run, status, events, message="运行完成" if status == "completed" else "运行失败", error=error)
        # _set_status_locked 写 ended_at/ended_ms/clock_mode=stopped
        usage = self._projected_usage_from_state(state, nowms)
        claim_groups = build_result_claims(state.get("claims", []))
        result = {
            "outcome": status,
            "summary": summary,
            "data": self._cap_result_data(data),
            "state": copy.deepcopy(r.get("state", {})),
            "verified_claims": claim_groups["verified_claims"],
            "unverified_claims": claim_groups["unverified_claims"],
            "rejected_claims": claim_groups["rejected_claims"],
            "open_questions": copy.deepcopy(r.get("open_questions", [])),
            "artifacts": copy.deepcopy(state.get("artifacts", [])),
            "usage": usage,
        }
        r["result"] = result
        r["pause_requested"] = False
        r["error"] = error
        if status == "completed":
            events.append(
                {
                    "type": "run.completed",
                    "message": f"运行完成：{_truncate_str(summary, 160)}",
                    "payload": {"run_id": r["id"], "summary": _truncate_str(summary, 2000), "outcome": "completed"},
                }
            )
        else:
            events.append(
                {
                    "type": "run.failed",
                    "message": f"运行失败：{_truncate_str(summary, 160)}",
                    "payload": {"run_id": r["id"], "summary": _truncate_str(summary, 2000), "error": error},
                }
            )

    # ------------------------------------------------------------------ worker 调度
    def _ensure_worker_locked(self, run: _Run) -> None:
        if self._closing:
            return
        r = run.state["run"]
        if r["status"] not in ("running", "queued"):
            return
        t = run.worker
        if t is not None and t.is_alive():
            run.wake.set()
            return
        t = threading.Thread(target=self._worker_main, args=(run,), name=f"loom-{r['id'][-8:]}", daemon=True)
        run.worker = t
        t.start()

    def _worker_main(self, run: _Run) -> None:
        try:
            while True:
                with run.lock:
                    state = run.state
                    r = state["run"]
                    st = r["status"]
                    if self._closing:
                        break
                    if st in TERMINAL or st in ("paused", "blocked"):
                        break
                    if r.get("cancel_requested"):
                        if not run.inflight:
                            self._finalize_cancel_locked(run, [])
                        # 有在途任务：等待任务自行取消收尾
                    elif r.get("pause_requested"):
                        if not run.inflight:
                            self._set_paused_locked(run, [])
                    else:
                        self._dispatch_locked(run)
                    # 本轮结束后的收敛判断
                    r = state["run"]
                    st = r["status"]
                    if st in TERMINAL or st in ("paused", "blocked"):
                        break
                    if r.get("cancel_requested") and not run.inflight:
                        self._finalize_cancel_locked(run, [])
                        break
                    if r.get("pause_requested") and not run.inflight:
                        self._set_paused_locked(run, [])
                        break
                    if not run.inflight and not state["engine"].get("pending_tokens"):
                        # 死路：没有任何可执行 token 且无在途任务（理论上合法工作流不会走到）
                        ev: list[dict[str, Any]] = []
                        self._block_locked(
                            run,
                            "node_error",
                            "调度死路",
                            "没有待执行 token 且在途任务为空（工作流可能缺少 end 或路由缺失）；请修复工作流后重试",
                            ev,
                            details={"pending_tokens": 0, "inflight": 0},
                            error_code="NODE_ERROR",
                        )
                        self._commit(run, ev)
                        break
                run.wake.wait(0.12)
                run.wake.clear()
        except Exception:
            log.exception("调度线程异常（run=%s）", run.state.get("run", {}).get("id"))
            try:
                with run.lock:
                    # 回收未真正启动的占位 inflight，避免死锁
                    for tid, info in list(run.inflight.items()):
                        if info.get("thread") is None:
                            tok = info.get("token")
                            run.inflight.pop(tid, None)
                            run.state["engine"].get("active_tokens", {}).pop(tid, None)
                            if tok is not None:
                                run.state["engine"]["pending_tokens"].insert(0, tok)
                    if not self._closing and run.state["run"]["status"] == "running":
                        ev = []
                        self._block_locked(
                            run,
                            "node_error",
                            "调度器内部错误",
                            "调度线程异常终止；请查看服务日志后 /retry",
                            ev,
                            details={"error": "worker_exception"},
                            error_code="ENGINE_ERROR",
                        )
                        self._commit(run, ev)
            except Exception:
                log.exception("调度线程异常后的收敛也失败")
        finally:
            with run.lock:
                if run.worker is threading.current_thread():
                    run.worker = None
                r = run.state["run"]
                should_restart = (
                    not self._closing
                    and r.get("status") == "running"
                    and not r.get("cancel_requested")
                )
                if should_restart and not self._closing:
                    self._ensure_worker_locked(run)

    def _dispatch_locked(self, run: _Run) -> None:
        state = run.state
        eng = state["engine"]
        r = state["run"]
        events: list[dict[str, Any]] = []
        start_list: list[dict[str, Any]] = []
        dirty = False
        max_parallel = max(1, int(eng.get("limits", {}).get("max_parallel", 3)))
        while True:
            r = state["run"]
            if r["status"] != "running" or r.get("cancel_requested") or r.get("pause_requested"):
                break
            pending = eng.get("pending_tokens") or []
            if not pending:
                break
            if len(run.inflight) >= max_parallel:
                break
            tok = pending[0]
            nid = tok.get("node_id")
            node = run.spec_nodes.get(nid)
            ns = state["nodes"].get(nid)
            if node is None or ns is None:
                pending.pop(0)
                dirty = True
                self._block_locked(run, "node_error", "节点定义缺失", f"待执行 token 指向未知节点：{nid}", events, details={"token": tok}, error_code="NODE_ERROR")
                break
            if not tok.get("entered"):
                ok = self._precheck_and_enter_locked(run, tok, events)
                dirty = True
                if not ok:
                    break
                pending.pop(0)
            else:
                # 保留 token 重新派发（interrupt / 引擎重启 / 阻塞后 retry）：不重复计 visits/steps
                pending.pop(0)
                dirty = True
                ns["status"] = "running"
                ns["active_attempt_id"] = None
                ns["ended_at"] = None
                eng.setdefault("visit_starts", {})[nid] = now_ms()
            ntype = node.get("type")
            if ntype == "fork":
                self._exec_fork_locked(run, tok, events)
                continue
            if ntype == "join":
                self._exec_join_locked(run, tok, events)
                continue
            if ntype == "human_gate":
                self._exec_gate_locked(run, tok, events)
                break
            if ntype == "end":
                self._exec_end_locked(run, tok, events)
                break
            # agent / tool：登记在途并稍后启动线程
            run.inflight[tok["id"]] = {"token": tok, "thread": None}
            eng.setdefault("active_tokens", {})[tok["id"]] = tok
            start_list.append(tok)
        if dirty:
            try:
                self._commit(run, events)
            except Exception:
                # 回滚未启动的占位在途 token，交给 worker 异常处理
                for t in start_list:
                    run.inflight.pop(t["id"], None)
                    eng.get("active_tokens", {}).pop(t["id"], None)
                raise
        for tok in start_list:
            info = run.inflight.get(tok["id"])
            if info is None:
                continue
            t = threading.Thread(target=self._task_main, args=(run, tok), name=f"loom-task-{tok['id'][-6:]}", daemon=True)
            info["thread"] = t
            t.start()

    def _task_main(self, run: _Run, tok: dict[str, Any]) -> None:
        try:
            node = run.spec_nodes.get(tok["node_id"])
            if node is None:
                raise RuntimeError(f"未知节点 {tok['node_id']}")
            if node.get("type") == "agent":
                self._agent_task(run, tok, node)
            else:
                self._tool_task(run, tok, node)
        except Exception as exc:  # 任务内未预期异常：记录并阻塞，保留 token
            log.exception("节点任务异常（run=%s node=%s）", run.state.get("run", {}).get("id"), tok.get("node_id"))
            try:
                with run.lock:
                    if not self._closing and run.state["run"]["status"] not in TERMINAL:
                        self._recover_unexpected_task_error_locked(run, tok, exc)
            except Exception:
                log.exception("节点任务异常处理失败")
        finally:
            with run.lock:
                run.inflight.pop(tok["id"], None)
                run.state["engine"].get("active_tokens", {}).pop(tok["id"], None)
                run.interrupt_tokens.discard(tok["id"])
            run.wake.set()

    def _recover_unexpected_task_error_locked(self, run: _Run, tok: dict[str, Any], exc: Exception) -> None:
        state = run.state
        eng = state["engine"]
        node = run.spec_nodes.get(tok["node_id"], {"id": tok["node_id"], "next": {}})
        ns = state["nodes"].get(tok["node_id"])
        events: list[dict[str, Any]] = []
        nowi = now_iso()
        nowms = now_ms()
        if ns is not None:
            for att in ns.get("attempts", []):
                if att.get("status") == "running":
                    att["status"] = "failed"
                    att["ended_at"] = nowi
                    att["duration_ms"] = max(0, nowms - (iso_to_ms(att.get("started_at")) or nowms))
                    att["error"] = {"code": "ENGINE_ERROR", "message": f"运行时内部错误：{type(exc).__name__}: {_truncate_str(exc, 500)}"}
                    events.append({"type": "attempt.failed", "message": f"尝试 {att['id']} 因运行时内部错误失败", "payload": {"attempt_id": att["id"], "node_id": tok["node_id"], "status": "failed", "error": att["error"]}})
            ns["active_attempt_id"] = None
            if ns.get("status") == "running":
                ns["status"] = "failed"
                ns["ended_at"] = nowi
        if run.state["run"].get("cancel_requested"):
            # 取消请求优先：不重新入队，由 worker 收敛为 cancelled
            return
        if tok["id"] not in (state["engine"].get("active_tokens") or {}):
            pass
        if tok not in eng["pending_tokens"]:
            eng["pending_tokens"].insert(0, tok)
        self._release_inflight_locked(run, tok["id"])
        self._block_locked(
            run,
            "node_error",
            "运行时内部错误",
            f"节点 {tok['node_id']} 执行时发生运行时内部错误：{type(exc).__name__}: {_truncate_str(exc, 300)}；已保留 token，可 /retry 重试",
            events,
            node_id=tok["node_id"],
            details={"error": {"code": "ENGINE_ERROR", "message": _truncate_str(exc, 1000)}},
            error_code="ENGINE_ERROR",
        )
        self._commit(run, events)

    # ------------------------------------------------------------------ 尝试预算 / 失败 / 中断/取消
    def _attempt_budget_block_locked(self, run: _Run, tok: dict[str, Any], node: dict[str, Any]) -> bool:
        """每次尝试开始前的预算检查；超限 → 阻塞并保留 token（返回 True）。"""

        state = run.state
        eng = state["engine"]
        limits = eng["limits"]
        u = state["run"]["usage"]
        nowms = now_ms()
        elapsed = max(0, nowms - int(eng.get("started_ms") or nowms))
        nid = node["id"]
        ntype = node.get("type")
        kind = code = msg = None
        details: dict[str, Any] = {}
        wall_limit = float(limits.get("max_wall_seconds", 1800)) * 1000
        if elapsed >= wall_limit:
            kind, code = "budget_exhausted", "BUDGET_EXHAUSTED"
            msg = f"墙钟预算耗尽：已用 {elapsed / 1000:.1f}s，上限 {float(limits.get('max_wall_seconds', 1800)):.1f}s；已保留待执行 token，/retry 可放宽后继续"
            details = {"budget": "wall_seconds", "used_ms": elapsed, "limit": limits.get("max_wall_seconds"), "node_id": nid}
        elif int(u.get("tokens", 0)) >= int(limits.get("max_tokens", 200000)):
            kind, code = "budget_exhausted", "BUDGET_EXHAUSTED"
            msg = f"Token 预算耗尽：已用 {u.get('tokens', 0)} / 上限 {limits.get('max_tokens')}；/retry 可放宽后继续"
            details = {"budget": "tokens", "node_id": nid, "used": u.get("tokens", 0), "limit": limits.get("max_tokens")}
        elif ntype == "agent" and int(u.get("agent_calls", 0)) + 1 > int(limits.get("max_agent_calls", 16)):
            kind, code = "budget_exhausted", "BUDGET_EXHAUSTED"
            msg = f"Agent 调用预算耗尽：已用 {u.get('agent_calls', 0)} / 上限 {limits.get('max_agent_calls')}；/retry 可放宽后继续"
            details = {"budget": "agent_calls", "node_id": nid, "used": u.get("agent_calls", 0), "limit": limits.get("max_agent_calls")}
        if kind is None:
            return False
        # 保留 token：已进入访问（entered=True），放回队首
        pending = eng["pending_tokens"]
        if not any(t.get("id") == tok.get("id") for t in pending):
            pending.insert(0, tok)
        ns = state["nodes"].get(nid)
        if ns is not None:
            ns["active_attempt_id"] = None
            ns["status"] = "failed"
        tok["last_error"] = msg
        self._release_inflight_locked(run, tok["id"])
        events: list[dict[str, Any]] = []
        self._block_locked(run, kind, "预算耗尽", msg or "", events, node_id=nid, details=details, error_code=code)
        self._commit(run, events)
        return True

    @staticmethod
    def _out_text_for_usage(obj: Any) -> str:
        if obj is None:
            return ""
        try:
            return json_dumps(obj)
        except Exception:
            return str(obj)

    @staticmethod
    def _truncate_data(data: Any, max_str: int = 4000, max_total: int = 32768) -> Any:
        """快照中的 data 截断：每个字符串 ≤ max_str，总 JSON ≤ max_total，并标注截断。"""

        if data is None:
            return None

        def walk(value: Any, depth: int = 0) -> Any:
            if depth > 12:
                return "…[truncated:depth]"
            if isinstance(value, str):
                return value if len(value) <= max_str else value[:max_str] + "…[truncated]"
            if isinstance(value, list):
                return [walk(v, depth + 1) for v in value]
            if isinstance(value, dict):
                return {str(k): walk(v, depth + 1) for k, v in value.items()}
            return value

        trimmed = walk(data)
        try:
            serialized = json_dumps(trimmed)
        except Exception:
            serialized = str(trimmed)
            trimmed = serialized
        if len(serialized) > max_total:
            keep = max(0, max_total - 800)
            return {
                "_truncated": True,
                "message": f"data 过大（原始 JSON {len(serialized)} 字符），已截断，仅保留 preview",
                "preview": serialized[:keep] + "…[truncated]",
            }
        return trimmed

    @classmethod
    def _cap_result_data(cls, data: Any) -> Any:
        """结果区（run.result.data / last_data / join branch_results）保留完整 data，不做截断。

        契约只要求 Attempt.data 截断；“完整 result 可更大些”。（仅做深拷贝防止外部修改影响内部状态。）
        """

        return copy.deepcopy(data)

    def _finalize_usage_locked(
        self,
        run: _Run,
        att: dict[str, Any],
        *,
        in_text: str,
        out_obj: Any = None,
        reported: dict[str, Any] | None = None,
    ) -> None:
        inp: int | None = None
        outp: int | None = None
        if isinstance(reported, dict):
            v = reported.get("input_tokens")
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                inp = v
            v = reported.get("output_tokens")
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                outp = v
        if inp is None:
            inp = estimate_tokens(in_text)
        if outp is None:
            outp = estimate_tokens(self._out_text_for_usage(out_obj)) if out_obj is not None else 0
        att["usage"] = {"input_tokens": int(inp), "output_tokens": int(outp), "tokens": int(inp) + int(outp)}
        u = run.state["run"]["usage"]
        u["input_tokens"] = int(u.get("input_tokens", 0)) + int(inp)
        u["output_tokens"] = int(u.get("output_tokens", 0)) + int(outp)
        u["tokens"] = int(u["input_tokens"]) + int(u["output_tokens"])

    @staticmethod
    def _attempt_duration_ms(att: dict[str, Any], nowms: int | None = None) -> int:
        nowms = now_ms() if nowms is None else nowms
        return max(0, nowms - (iso_to_ms(att.get("started_at")) or nowms))

    def _finish_attempt_cancelled_locked(
        self,
        run: _Run,
        tok: dict[str, Any],
        node: dict[str, Any],
        att: dict[str, Any],
        *,
        in_text: str,
        raw_result: Any = None,
        events: list[dict[str, Any]],
    ) -> None:
        nowi = now_iso()
        nowms = now_ms()
        att["status"] = "cancelled"
        att["ended_at"] = nowi
        att["duration_ms"] = self._attempt_duration_ms(att, nowms)
        att["error"] = {"code": "CANCELLED", "message": "运行被取消，在途尝试协作式终止"}
        reported = raw_result.get("usage") if isinstance(raw_result, dict) else None
        self._finalize_usage_locked(run, att, in_text=in_text, out_obj=raw_result, reported=reported)
        ns = run.state["nodes"].get(node["id"])
        if ns is not None:
            ns["active_attempt_id"] = None
            if ns.get("status") == "running":
                ns["status"] = "pending"
                ns["ended_at"] = None
        events.append(
            {
                "type": "attempt.failed",
                "message": f"尝试 {att['id']} 已取消（运行取消）",
                "payload": {"attempt_id": att["id"], "node_id": node["id"], "status": "cancelled", "error": att["error"]},
            }
        )
        self._release_inflight_locked(run, tok["id"])
        run.interrupt_tokens.discard(tok["id"])

    def _finish_attempt_interrupted_locked(
        self,
        run: _Run,
        tok: dict[str, Any],
        node: dict[str, Any],
        att: dict[str, Any] | None,
        *,
        in_text: str,
        raw_result: Any = None,
        events: list[dict[str, Any]],
    ) -> None:
        nowi = now_iso()
        nowms = now_ms()
        if att is not None:
            att["status"] = "interrupted"
            att["ended_at"] = nowi
            att["duration_ms"] = self._attempt_duration_ms(att, nowms)
            att["error"] = {"code": "INTERRUPTED", "message": "被 steer interrupt 中止；将以同一 token 携带新引导重跑（不消耗重试额度/访问次数）"}
            reported = raw_result.get("usage") if isinstance(raw_result, dict) else None
            self._finalize_usage_locked(run, att, in_text=in_text, out_obj=raw_result, reported=reported)
            events.append(
                {
                    "type": "attempt.failed",
                    "message": f"尝试 {att['id']} 被 steer 中断（interrupted）",
                    "payload": {"attempt_id": att["id"], "node_id": node["id"], "status": "interrupted", "error": att["error"]},
                }
            )
        ns = run.state["nodes"].get(node["id"])
        if ns is not None:
            ns["active_attempt_id"] = None
            ns["status"] = "pending"
            ns["ended_at"] = None
        tok["failures"] = int(tok.get("failures", 0))
        pending = run.state["engine"]["pending_tokens"]
        if not any(t.get("id") == tok.get("id") for t in pending):
            pending.insert(0, tok)
        self._release_inflight_locked(run, tok["id"])
        run.interrupt_tokens.discard(tok["id"])
        events.append(
            {
                "type": "node.interrupted",
                "message": f"节点 {node['id']} 被 steer 中断，将携带新引导以同一 token 重跑（visit 不增）",
                "payload": {"node_id": node["id"], "visit": tok.get("visit"), "attempt": tok.get("attempt"), "token_id": tok["id"]},
            }
        )

    def _sleep_backoff(self, run: _Run, tok: dict[str, Any], seconds: float) -> str:
        """可被 cancel/interrupt/关闭打断的退避等待；返回 ok|interrupt|cancel|closing。"""

        end = time.monotonic() + max(0.0, float(seconds))
        while True:
            if self._closing:
                return "closing"
            with run.lock:
                if run.state["run"].get("cancel_requested"):
                    return "cancel"
                if tok["id"] in run.interrupt_tokens:
                    return "interrupt"
            remaining = end - time.monotonic()
            if remaining <= 0:
                return "ok"
            time.sleep(min(0.05, remaining))

    def _invoke_monitored(
        self,
        run: _Run,
        tok: dict[str, Any],
        cancel_event: threading.Event,
        deadline: float,
        fn: Callable[[threading.Event], Any],
    ) -> tuple[str, Any, BaseException | None]:
        """在子线程中执行 Provider/Tool 调用；超时/取消/中断用 cancel_event + 有界等待兜底。"""

        holder: dict[str, Any] = {}
        done = threading.Event()

        def target() -> None:
            try:
                holder["result"] = fn(cancel_event)
            except BaseException as exc:  # noqa: BLE001 - 记录 provider 任意异常
                holder["error"] = exc
            finally:
                done.set()

        t = threading.Thread(target=target, name="loom-attempt", daemon=True)
        t.start()
        mode = "done"
        while True:
            if done.wait(0.04):
                mode = "done"
                break
            with run.lock:
                creq = bool(run.state["run"].get("cancel_requested"))
                ireq = tok["id"] in run.interrupt_tokens
            now = time.monotonic()
            if creq:
                cancel_event.set()
                remaining = deadline - now
                if remaining > 0:
                    done.wait(remaining)
                mode = "done" if done.is_set() else "cancelled"
                break
            if ireq:
                cancel_event.set()
                remaining = min(deadline - now, INTERRUPT_GRACE_S)
                if remaining > 0:
                    done.wait(remaining)
                mode = "done" if done.is_set() else "interrupted"
                break
            if now >= deadline:
                cancel_event.set()
                mode = "timed_out"
                break
        if mode == "done":
            return "done", holder.get("result"), holder.get("error")
        return mode, holder.get("result") if done.is_set() else None, holder.get("error") if done.is_set() else None

    # ------------------------------------------------------------------ 能力 / 技能采集（锁外执行）
    @staticmethod
    def _capability_allowed(capability_id: str, allowed: list[str] | None) -> bool:
        if allowed is None:
            return True
        try:
            from .capabilities import capability_allowed as _ca  # type: ignore

            return bool(_ca(capability_id, allowed))
        except Exception:
            pass
        import fnmatch

        if not allowed:
            return False
        for pat in allowed:
            p = str(pat)
            if p == "*" or p == capability_id or fnmatch.fnmatchcase(capability_id, p):
                return True
        return False

    def _safe_list_tools(self, allowed: list[str]) -> list[dict[str, Any]]:
        caps = self.capabilities
        if caps is None:
            return []
        try:
            tools = caps.list_tools(list(allowed))
        except Exception as exc:
            raise CapabilityError(f"工具发现失败：{exc}", code="CAPABILITY_DISCOVERY_FAILED") from exc
        out: list[dict[str, Any]] = []
        for t in tools or []:
            if isinstance(t, dict) and t.get("id"):
                out.append(t)
        return out

    def _gather_capabilities(self, node: dict[str, Any]) -> dict[str, Any]:
        """锁外采集节点授权的 tools + skills（空 capabilities 一律无工具，绝不回退为全部）。"""

        errors: list[str] = []
        allowed_patterns = list(node.get("capabilities") or [])
        tools_payload: list[dict[str, Any]] = []
        allowed_ids: list[str] = []
        if allowed_patterns:
            try:
                raw_tools = self._safe_list_tools(allowed_patterns)
                # 二次白名单过滤，防止能力层行为异常导致越权
                for t in raw_tools:
                    tid = t.get("id")
                    if tid and self._capability_allowed(tid, allowed_patterns):
                        tools_payload.append(
                            {
                                "capability_id": tid,
                                "name": t.get("name") or str(tid).split("/")[-1],
                                "description": t.get("description") or "",
                                "input_schema": t.get("input_schema"),
                            }
                        )
                        allowed_ids.append(tid)
            except Exception as exc:
                errors.append(f"tools: {exc}")
        # skills
        catalog: list[dict[str, Any]] = []
        loaded: list[dict[str, Any]] = []
        missing: list[str] = []
        caps = self.capabilities
        if caps is not None:
            try:
                catalog = [dict(s) for s in (caps.list_skills() or []) if isinstance(s, dict)]
            except Exception as exc:
                errors.append(f"skills_catalog: {exc}")
                catalog = []
        requested = list(node.get("skills") or [])
        if requested and caps is not None:
            targets: list[str] = []
            if "*" in requested:
                targets = [str(s.get("name")) for s in catalog if s.get("name")]
            else:
                targets = [str(n)[6:] if str(n).startswith("skill:") else str(n) for n in requested]
            for name in targets:
                try:
                    sk = caps.get_skill(name)
                except Exception as exc:
                    errors.append(f"skill {name}: {exc}")
                    sk = None
                if isinstance(sk, dict):
                    loaded.append(
                        {
                            "name": sk.get("name", name),
                            "description": sk.get("description", ""),
                            "when_to_use": sk.get("when_to_use", ""),
                            "body": sk.get("body", ""),
                        }
                    )
                else:
                    missing.append(name)
        return {
            "allowed_ids": allowed_ids,
            "allowed_patterns": allowed_patterns,
            "tools_payload": tools_payload,
            "skills_catalog": catalog,
            "skills_loaded": loaded,
            "skills_missing": missing,
            "errors": errors,
        }

    def _resolve_tool_allowed(self, node: dict[str, Any]) -> list[str]:
        cap_id = node.get("capability")
        if not isinstance(cap_id, str) or not cap_id:
            raise CapabilityError("tool 节点缺少 capability", code="CAPABILITY_NOT_CONFIGURED")
        tools = self._safe_list_tools([cap_id])
        ids = [t.get("id") for t in tools if t.get("id")]
        if cap_id not in ids:
            raise CapabilityError(f"能力未注册或不可用：{cap_id}", code="CAPABILITY_NOT_FOUND")
        return [cap_id]

    # ------------------------------------------------------------------ 上下文构造（持锁）
    def _artifact_content_locked(self, run: _Run, artifact_id: str) -> str | None:
        cache = run.artifact_contents
        if artifact_id in cache:
            return cache[artifact_id]
        content = self.store.read_artifact_content(artifact_id)
        cache[artifact_id] = content
        return content

    def _build_agent_context_locked(
        self,
        run: _Run,
        tok: dict[str, Any],
        node: dict[str, Any],
        attempt_no: int,
        caps: dict[str, Any],
        last_error: str | None,
    ) -> dict[str, Any]:
        state = run.state
        eng = state["engine"]
        r = state["run"]
        artifacts_for_ctx: list[dict[str, Any]] = []
        for meta in state.get("artifacts", []):
            content = self._artifact_content_locked(run, meta["id"])
            item = dict(meta)
            item["content"] = content if content is not None else ""
            artifacts_for_ctx.append(item)
        branch_results: dict[str, Any] = {}
        if node.get("type") == "join":
            join_id = tok.get("join")
            j = eng.get("joins", {}).get(join_id, {}) if join_id else {}
            if isinstance(j, dict):
                buf = j.get("buffer", {}) or {}
                order = j.get("branches") or list(buf.keys())
                branch_results = {b: buf[b] for b in order if b in buf}
        else:
            # join 之后的下游节点：沿用最近一次 join 合并得到的分支结果（直到下一次 fork 重置）
            cached = eng.get("last_branch_results") or {}
            if isinstance(cached, dict):
                branch_results = cached
        workflow = {
            "name": r.get("workflow"),
            "version": r.get("workflow_version"),
            "title": state.get("workflow", {}).get("title", ""),
            "description": state.get("workflow", {}).get("description", ""),
            "tags": state.get("workflow", {}).get("tags", []),
        }
        bundle = build_context(
            run_id=r["id"],
            workflow=workflow,
            node=node,
            inputs=copy.deepcopy(r.get("inputs", {})),
            state=copy.deepcopy(r.get("state", {})),
            visit=int(tok.get("visit", 1)),
            attempt=int(attempt_no),
            claims=state.get("claims", []),
            artifacts=artifacts_for_ctx,
            open_questions=r.get("open_questions", []),
            guidance=state.get("guidance", []),
            decisions=state.get("decisions", []),
            skills_catalog=caps.get("skills_catalog", []),
            skills_loaded=caps.get("skills_loaded", []),
            skills_missing=caps.get("skills_missing", []),
            tools=caps.get("tools_payload", []),
            branch_results=branch_results,
            last_error=last_error,
            context_artifact_chars=int(node.get("context_artifact_chars", 500) or 500),
            context_budget_tokens=int(eng.get("limits", {}).get("context_budget_tokens", 8000)),
        )
        if caps.get("errors"):
            bundle["manifest"]["capability_errors"] = list(caps["errors"])
            bundle["context"]["manifest"]["capability_errors"] = list(caps["errors"])
        return bundle

    # ------------------------------------------------------------------ Agent 任务
    def _agent_task(self, run: _Run, tok: dict[str, Any], node: dict[str, Any]) -> None:
        state = run.state
        nid = node["id"]
        prior: list[dict[str, Any]] = list(tok.get("prior_tool_results") or [])
        last_error: str | None = tok.get("last_error")
        max_attempts = max(1, int(node.get("max_attempts", 1) or 1))
        backoff_s = max(0.0, float(node.get("backoff_s", 0) or 0))
        timeout_s = max(0.05, float(node.get("timeout_s", 120) or 120))

        while True:
            # 每次（重）尝试前都从 token 取最新错误，保证重试上下文/AgentRequest.last_error 是最新失败原因
            last_error = tok.get("last_error") or last_error
            # ---------- 前置检查（锁内） ----------
            with run.lock:
                if self._closing:
                    return
                r = state["run"]
                if r["status"] in TERMINAL:
                    return
                if r.get("cancel_requested"):
                    return
                if tok["id"] in run.interrupt_tokens:
                    ev: list[dict[str, Any]] = []
                    self._finish_attempt_interrupted_locked(run, tok, node, None, in_text="", raw_result=None, events=ev)
                    self._commit(run, ev)
                    return
                if self._attempt_budget_block_locked(run, tok, node):
                    return

            # ---------- 锁外采集技能/工具（可能触发 MCP 发现，不阻塞控制面） ----------
            caps = self._gather_capabilities(node)

            # ---------- 创建尝试（锁内） ----------
            with run.lock:
                if self._closing:
                    return
                r = state["run"]
                if r["status"] in TERMINAL:
                    return
                if r.get("cancel_requested"):
                    return
                if tok["id"] in run.interrupt_tokens:
                    ev = []
                    self._finish_attempt_interrupted_locked(run, tok, node, None, in_text="", raw_result=None, events=ev)
                    self._commit(run, ev)
                    return
                if self._attempt_budget_block_locked(run, tok, node):
                    return
                ns = state["nodes"][nid]
                u = r["usage"]
                attempt_id = self._unique_id(state, "attempts", "att", 10)
                tok["attempt"] = int(tok.get("attempt", 0)) + 1
                attempt_no = int(tok["attempt"])
                bundle = self._build_agent_context_locked(run, tok, node, attempt_no, caps, last_error)
                manifest = copy.deepcopy(bundle["manifest"])
                nowi = now_iso()
                att: dict[str, Any] = {
                    "id": attempt_id,
                    "node_id": nid,
                    "index": len(ns["attempts"]) + 1,
                    "status": "running",
                    "started_at": nowi,
                    "ended_at": None,
                    "duration_ms": 0,
                    "outcome": None,
                    "summary": None,
                    "data": None,
                    "error": None,
                    "claims": [],
                    "verdicts": [],
                    "usage": {"input_tokens": 0, "output_tokens": 0, "tokens": 0},
                    "context_manifest": manifest,
                    "tool_calls": [],
                    "logs": [],
                }
                ns["attempts"].append(att)
                ns["active_attempt_id"] = attempt_id
                ns["status"] = "running"
                ns["ended_at"] = None
                u["agent_calls"] = int(u.get("agent_calls", 0)) + 1
                ev = [
                    {
                        "type": "attempt.started",
                        "message": f"节点 {nid} 第 {attempt_no} 次尝试开始（visit {tok.get('visit')}）",
                        "payload": {
                            "attempt_id": attempt_id,
                            "node_id": nid,
                            "index": att["index"],
                            "attempt": attempt_no,
                            "visit": tok.get("visit"),
                            "max_attempts": max_attempts,
                        },
                    }
                ]
                self._commit(run, ev)
                system_prompt = bundle["system_prompt"]
                user_prompt = bundle["user_prompt"]
                context_for_request = copy.deepcopy(bundle["context"])
                tools_payload = copy.deepcopy(caps.get("tools_payload", []))
                allowed_ids = list(caps.get("allowed_ids", []))
                provider_name = node.get("provider") or self.default_provider
                inputs_copy = copy.deepcopy(r.get("inputs", {}))
                state_copy = copy.deepcopy(r.get("state", {}))
                guidance_copy = copy.deepcopy(state.get("guidance", []))
                node_copy = copy.deepcopy(node)

            # ---------- 锁外调用 Provider ----------
            cancel_event = threading.Event()
            start_mono = time.monotonic()
            deadline = start_mono + timeout_s
            in_text = (system_prompt or "") + "\n" + (user_prompt or "")

            def call_cap(capability_id: str, arguments: dict[str, Any], _att_id: str = attempt_id, _allowed: list[str] = allowed_ids) -> dict[str, Any]:
                return self._call_capability_for_attempt(run, tok, _att_id, _allowed, capability_id, arguments, prior)

            def emit(message: str, payload: dict[str, Any] | None = None, _att_id: str = attempt_id) -> None:
                self._emit_attempt_log(run, _att_id, message, payload)

            request = AgentRequest(
                run_id=r["id"],
                workflow=r["workflow"],
                workflow_version=int(r["workflow_version"]),
                node=node_copy,
                attempt=attempt_no,
                visit=int(tok.get("visit", 1)),
                inputs=inputs_copy,
                state=state_copy,
                context=context_for_request,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                tools=tools_payload,
                output_schema=node.get("output_schema"),
                guidance=guidance_copy,
                cancel_event=cancel_event,
                deadline_monotonic=deadline,
                call_capability=call_cap,
                emit=emit,
                last_error=last_error,
                prior_tool_results=list(prior),
            )
            mode, raw_result, exc = self._invoke_monitored(
                run, tok, cancel_event, deadline, lambda ce: self._invoke_provider(provider_name, request)
            )

            # ---------- 锁内处理结果 ----------
            need_sleep = False
            with run.lock:
                if self._closing:
                    return
                r = state["run"]
                ns = state["nodes"][nid]
                att = self._find_attempt(ns, attempt_id)
                if att is None:
                    return
                if r.get("cancel_requested") or mode == "cancelled":
                    ev = []
                    self._finish_attempt_cancelled_locked(run, tok, node, att, in_text=in_text, raw_result=raw_result, events=ev)
                    self._commit(run, ev)
                    return
                if tok["id"] in run.interrupt_tokens or mode == "interrupted":
                    ev = []
                    self._finish_attempt_interrupted_locked(run, tok, node, att, in_text=in_text, raw_result=raw_result, events=ev)
                    self._commit(run, ev)
                    return
                if mode == "timed_out":
                    err = {
                        "code": "TIMEOUT",
                        "message": f"节点 {nid} 尝试超时（>{timeout_s:.2f}s），Provider 未在期限内返回；已通过取消事件中止等待",
                    }
                    need_sleep = self._handle_attempt_failure_locked(
                        run, tok, node, att, err, in_text=in_text, raw_result=None, backoff_s=backoff_s, max_attempts=max_attempts
                    )
                elif exc is not None:
                    code = getattr(exc, "code", None)
                    if not isinstance(code, str) or not code:
                        code = "PROVIDER_ERROR"
                    msg = getattr(exc, "message", None) or str(exc) or type(exc).__name__
                    err = {"code": code, "message": _truncate_str(msg, 1500)}
                    need_sleep = self._handle_attempt_failure_locked(
                        run, tok, node, att, err, in_text=in_text, raw_result=None, backoff_s=backoff_s, max_attempts=max_attempts
                    )
                else:
                    env, errors = self._prepare_agent_output_locked(run, node, att, raw_result)
                    if errors:
                        msg = self._format_output_errors(errors)
                        err = {"code": "OUTPUT_INVALID", "message": msg}
                        # 校验失败：claims/artifacts 不落账（工具已产出的工件除外）；用量按已返回内容计
                        reported = None
                        if isinstance(raw_result, dict) and isinstance(raw_result.get("usage"), dict):
                            reported = raw_result["usage"]
                        elif isinstance(raw_result, AgentResult):
                            reported = dict(raw_result.usage or {})
                        need_sleep = self._handle_attempt_failure_locked(
                            run, tok, node, att, err, in_text=in_text, raw_result=raw_result, reported=reported, backoff_s=backoff_s, max_attempts=max_attempts
                        )
                    else:
                        self._apply_output_success_locked(run, tok, node, att, env, in_text=in_text)
                        return
            if need_sleep:
                if backoff_s > 0:
                    status = self._sleep_backoff(run, tok, backoff_s)
                    if status == "closing":
                        return
                    if status == "cancel":
                        return
                    if status == "interrupt":
                        with run.lock:
                            if self._closing:
                                return
                            ev = []
                            self._finish_attempt_interrupted_locked(run, tok, node, None, in_text="", raw_result=None, events=ev)
                            self._commit(run, ev)
                        return
                continue
            return

    def _find_attempt(self, ns: dict[str, Any], attempt_id: str) -> dict[str, Any] | None:
        for att in ns.get("attempts", []):
            if att.get("id") == attempt_id:
                return att
        return None

    def _invoke_provider(self, provider_name: str | None, request: AgentRequest) -> Any:
        providers = self.providers or {}
        if not provider_name:
            raise ProviderError("未配置 Provider：节点未指定 provider 且没有 default_provider")
        provider = providers.get(provider_name)
        if provider is None:
            raise ProviderError(f"未找到 Provider：{provider_name!r}（已加载：{sorted(providers.keys())}）")
        complete = getattr(provider, "complete", None)
        if not callable(complete):
            raise ProviderError(f"Provider {provider_name!r} 未实现 complete(request)")
        return complete(request)

    def _format_output_errors(self, errors: list[dict[str, Any]]) -> str:
        parts: list[str] = []
        for e in errors[:12]:
            parts.append(f"{e.get('path', 'output')}: {e.get('message', '')} [{e.get('code', 'OUTPUT_INVALID')}]")
        msg = "输出校验失败：" + "；".join(parts)
        if len(errors) > 12:
            msg += f"；…共 {len(errors)} 项"
        return msg[:2000]

    def _prepare_agent_output_locked(
        self, run: _Run, node: dict[str, Any], att: dict[str, Any], raw: Any
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """校验顺序：信封形状 → outcome → output_schema(data) → claims 声明 → 已授权 verdict。"""

        env, errors = self._normalize_envelope(raw)
        if errors:
            return None, errors
        schema = node.get("output_schema")
        if schema:
            try:
                from .json_schema import validate_instance

                serrs = validate_instance(env["data"], schema, path="data")
            except Exception as exc:
                serrs = [{"path": "data", "message": f"schema 校验异常：{type(exc).__name__}: {exc}"}]
            if serrs:
                return None, [
                    {"path": e.get("path", "data"), "code": "OUTPUT_SCHEMA", "message": e.get("message", "data 不满足 output_schema")}
                    for e in serrs
                ]
        verdicts, verrs = validate_claim_verdicts(
            env.get("_raw_verdicts", []),
            claims=run.state.get("claims", []),
            node_id=node["id"],
            attempt_id=att["id"],
            verify_claims=bool(node.get("verify_claims")),
        )
        if verrs:
            return None, verrs
        env["claim_verdicts"] = verdicts
        env.pop("_raw_verdicts", None)
        return env, []

    def _normalize_envelope(self, raw: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        errors: list[dict[str, Any]] = []

        def e(path: str, code: str, message: str) -> None:
            errors.append({"path": path, "code": code, "message": message})

        if isinstance(raw, AgentResult):
            raw = {
                "outcome": raw.outcome,
                "summary": raw.summary,
                "data": raw.data,
                "claims": raw.claims,
                "claim_verdicts": raw.claim_verdicts,
                "artifacts": raw.artifacts,
                "open_questions": raw.open_questions,
                "state_patch": raw.state_patch,
                "usage": raw.usage,
            }
        if not isinstance(raw, dict):
            e("output", "ENVELOPE_INVALID", f"输出必须是 JSON 对象或 AgentResult（实际为 {type(raw).__name__}）")
            return {}, errors
        outcome = raw.get("outcome", "done")
        if outcome is None:
            outcome = "done"
        if not isinstance(outcome, str) or not outcome.strip():
            e("outcome", "OUTCOME_INVALID", "outcome 必须是非空字符串")
        elif outcome in RESERVED_OUTCOMES:
            e("outcome", "OUTCOME_RESERVED", f"outcome 不得为保留值 {outcome!r}（default/error 是保留路由）")
        summary = raw.get("summary", "")
        if summary is None:
            summary = ""
        if not isinstance(summary, str):
            e("summary", "SUMMARY_INVALID", "summary 必须是字符串")
            summary = ""
        data = raw.get("data", None)
        try:
            json_dumps(data)
        except Exception as exc:
            e("data", "DATA_NOT_JSON", f"data 必须可 JSON 序列化：{exc}")
        claims_norm, cerrs = validate_claim_declarations(raw.get("claims", []))
        errors.extend(cerrs)
        raw_verdicts = raw.get("claim_verdicts", [])
        if raw_verdicts is None:
            raw_verdicts = []
        if not isinstance(raw_verdicts, list):
            e("claim_verdicts", "VERDICT_INVALID", "claim_verdicts 必须是列表")
            raw_verdicts = []
        # artifacts
        arts_norm: list[dict[str, Any]] = []
        raw_arts = raw.get("artifacts", [])
        if raw_arts is None:
            raw_arts = []
        if not isinstance(raw_arts, list):
            e("artifacts", "ARTIFACT_INVALID", "artifacts 必须是列表")
            raw_arts = []
        for i, a in enumerate(raw_arts):
            base = f"artifacts[{i}]"
            if not isinstance(a, dict):
                e(base, "ARTIFACT_INVALID", "artifact 必须是对象")
                continue
            content = a.get("content")
            if not isinstance(content, str):
                e(f"{base}.content", "ARTIFACT_INVALID", "artifact.content 必须是 UTF-8 字符串（v1 不做二进制）")
                continue
            if len(content) > 8_000_000:
                e(f"{base}.content", "ARTIFACT_TOO_LARGE", "artifact.content 超过 8MB 上限")
                continue
            kind = a.get("kind", "note")
            if kind is None:
                kind = "note"
            if not isinstance(kind, str) or not kind.strip():
                e(f"{base}.kind", "ARTIFACT_INVALID", "artifact.kind 必须是非空字符串")
                continue
            title = a.get("title", "")
            if title is None:
                title = ""
            if not isinstance(title, str):
                e(f"{base}.title", "ARTIFACT_INVALID", "artifact.title 必须是字符串")
                continue
            media_type = a.get("media_type", "text/plain")
            if media_type is None:
                media_type = "text/plain"
            if not isinstance(media_type, str) or not media_type:
                e(f"{base}.media_type", "ARTIFACT_INVALID", "artifact.media_type 必须是非空字符串")
                continue
            arts_norm.append({"kind": kind, "title": title, "content": content, "media_type": media_type})
        # open_questions
        oq_raw = raw.get("open_questions", [])
        if oq_raw is None:
            oq_raw = []
        oq: list[str] = []
        if not isinstance(oq_raw, list):
            e("open_questions", "OPEN_QUESTIONS_INVALID", "open_questions 必须是字符串列表")
        else:
            for i, q in enumerate(oq_raw):
                if not isinstance(q, str) or not q.strip():
                    e(f"open_questions[{i}]", "OPEN_QUESTIONS_INVALID", "open_questions 元素必须是非空字符串")
                else:
                    oq.append(q)
        # state_patch
        sp_raw = raw.get("state_patch", {})
        if sp_raw is None:
            sp_raw = {}
        sp: dict[str, Any] = {}
        if not isinstance(sp_raw, dict):
            e("state_patch", "STATE_PATCH_INVALID", "state_patch 必须是对象")
        else:
            for k, v in sp_raw.items():
                if not isinstance(k, str) or not k:
                    e("state_patch", "STATE_PATCH_INVALID", "state_patch 的键必须是非空字符串")
                    continue
                if k.startswith("_"):
                    e(f"state_patch.{k}", "RESERVED_STATE_KEY", f"state_patch 不得覆盖内部保留键（_ 开头）：{k}")
                    continue
                sp[k] = v
            try:
                json_dumps(sp)
            except Exception as exc:
                e("state_patch", "STATE_PATCH_INVALID", f"state_patch 必须可 JSON 序列化：{exc}")
        # usage
        usage_raw = raw.get("usage", {})
        if usage_raw is None:
            usage_raw = {}
        usage: dict[str, int] = {}
        if not isinstance(usage_raw, dict):
            e("usage", "USAGE_INVALID", "usage 必须是对象")
        else:
            for k in ("input_tokens", "output_tokens"):
                if k in usage_raw and usage_raw[k] is not None:
                    v = usage_raw[k]
                    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                        e(f"usage.{k}", "USAGE_INVALID", f"usage.{k} 必须是非负整数")
                    else:
                        usage[k] = v
        env = {
            "outcome": outcome if isinstance(outcome, str) else "done",
            "summary": summary,
            "data": data,
            "claims": claims_norm,
            "claim_verdicts": [],
            "_raw_verdicts": raw_verdicts,
            "artifacts": arts_norm,
            "open_questions": oq,
            "state_patch": sp,
            "usage": usage,
        }
        return env, errors

    def _handle_attempt_failure_locked(
        self,
        run: _Run,
        tok: dict[str, Any],
        node: dict[str, Any],
        att: dict[str, Any],
        err: dict[str, Any],
        *,
        in_text: str,
        raw_result: Any = None,
        reported: dict[str, Any] | None = None,
        backoff_s: float = 0.0,
        max_attempts: int = 1,
    ) -> bool:
        """记录一次失败尝试；返回 True 表示将退避后重试，False 表示已路由/阻塞结束。"""

        state = run.state
        eng = state["engine"]
        nid = node["id"]
        ns = state["nodes"][nid]
        nowi = now_iso()
        nowms = now_ms()
        if reported is None and isinstance(raw_result, dict) and isinstance(raw_result.get("usage"), dict):
            reported = raw_result["usage"]
        if reported is None and isinstance(raw_result, AgentResult):
            reported = dict(raw_result.usage or {})
        status = "timed_out" if err.get("code") == "TIMEOUT" else "failed"
        att["status"] = status
        att["ended_at"] = nowi
        att["duration_ms"] = self._attempt_duration_ms(att, nowms)
        att["error"] = {"code": err.get("code", "PROVIDER_ERROR"), "message": _truncate_str(err.get("message", ""), 2000)}
        self._finalize_usage_locked(run, att, in_text=in_text, out_obj=raw_result, reported=reported)
        ns["active_attempt_id"] = None
        tok["last_error"] = f"{att['error']['code']}: {att['error']['message']}"
        tok["failures"] = int(tok.get("failures", 0)) + 1
        events: list[dict[str, Any]] = [
            {
                "type": "attempt.failed",
                "message": f"尝试 {att['id']} 失败：{_truncate_str(att['error']['message'], 160)}",
                "payload": {
                    "attempt_id": att["id"],
                    "node_id": nid,
                    "attempt": tok.get("attempt"),
                    "visit": tok.get("visit"),
                    "status": status,
                    "error": att["error"],
                },
            }
        ]
        if int(tok["failures"]) < max_attempts:
            events.append(
                {
                    "type": "node.retried",
                    "message": f"节点 {nid} 第 {int(tok['failures']) + 1} 次尝试（共 {max_attempts} 次）；上次失败：{_truncate_str(att['error']['message'], 120)}",
                    "payload": {
                        "node_id": nid,
                        "attempt": tok.get("attempt"),
                        "next_attempt": int(tok["failures"]) + 1,
                        "max_attempts": max_attempts,
                        "backoff_s": backoff_s,
                        "error": att["error"],
                    },
                }
            )
            self._commit(run, events)
            return True
        # 重试耗尽
        ns["status"] = "failed"
        ns["last_outcome"] = "error"
        ns["last_summary"] = _truncate_str(att["error"]["message"], 1000)
        ns["ended_at"] = nowi
        self._finish_node_duration_locked(run, nid, nowms)
        events.append(
            {
                "type": "node.failed",
                "message": f"节点 {nid} 重试 {max_attempts} 次后仍失败：{_truncate_str(att['error']['message'], 160)}",
                "payload": {"node_id": nid, "visit": tok.get("visit"), "error": att["error"], "attempts": max_attempts},
            }
        )
        nxt = node.get("next") or {}
        if "error" in nxt:
            target = nxt["error"]
            self._route_success_locked(
                run,
                tok,
                target,
                "error",
                ns["last_summary"],
                None,
                events,
                error=True,
                error_message=att["error"]["message"],
            )
            self._release_inflight_locked(run, tok["id"])
            self._commit(run, events)
            return False
        # 无 error 路由：保留 token 供 /retry 重跑同一节点（重新给满尝试额度）
        tok["failures"] = 0
        pending = eng["pending_tokens"]
        if not any(t.get("id") == tok.get("id") for t in pending):
            pending.insert(0, tok)
        self._release_inflight_locked(run, tok["id"])
        self._block_locked(
            run,
            "node_error",
            "节点执行失败",
            f"节点 {nid} 重试 {max_attempts} 次后仍失败：{_truncate_str(att['error']['message'], 500)}；已保留待执行 token，可补充引导后 /retry",
            events,
            node_id=nid,
            details={"node_id": nid, "error": att["error"], "attempts": max_attempts, "visit": tok.get("visit")},
            error_code="NODE_ERROR",
        )
        self._commit(run, events)
        return False

    def _apply_output_success_locked(
        self,
        run: _Run,
        tok: dict[str, Any],
        node: dict[str, Any],
        att: dict[str, Any],
        env: dict[str, Any],
        *,
        in_text: str,
        pre_artifacts: list[dict[str, Any]] | None = None,
    ) -> None:
        """应用一次已通过校验的输出：工件→claims→evidence→conflicts→verdicts→state→usage→路由。"""

        state = run.state
        eng = state["engine"]
        r = state["run"]
        nid = node["id"]
        ns = state["nodes"][nid]
        nowi = now_iso()
        nowms = now_ms()
        events: list[dict[str, Any]] = []
        # 1) 工件落盘
        art_metas: list[dict[str, Any]] = list(pre_artifacts or [])
        added_art_ids: set[str] = set()
        for art in env.get("artifacts", []):
            meta, is_new = self.store.add_artifact(
                r["id"],
                kind=art["kind"],
                title=art["title"],
                content=art["content"],
                media_type=art["media_type"],
                origin_node=nid,
                origin_attempt_id=att["id"],
                created_at=nowi,
            )
            run.artifact_contents[meta["id"]] = art["content"]
            if is_new:
                state["artifacts"].append(meta)
                added_art_ids.add(meta["id"])
                events.append(
                    {
                        "type": "artifact.created",
                        "message": f"工件 {meta['id']} 已创建：{_truncate_str(meta['title'], 80)}（{meta['kind']}，{meta['size']} bytes）",
                        "payload": {k: meta[k] for k in ("id", "kind", "title", "media_type", "sha256", "size", "origin_node", "origin_attempt_id")},
                    }
                )
                eng["progress_version"] = int(eng.get("progress_version", 0)) + 1
            existing = next((m for m in art_metas if m.get("id") == meta["id"]), None)
            if existing is None:
                art_metas.append(meta)
        if added_art_ids:
            pass
        # 2) claims 入账（先持久化工件，再核验 evidence）
        artifacts_by_id = {m["id"]: m for m in state["artifacts"]}
        contents: dict[str, str | None] = {}
        for fields in env.get("claims", []):
            for ev in fields.get("evidence", []):
                aid = ev["artifact_id"]
                if aid not in contents and aid in artifacts_by_id:
                    contents[aid] = self._artifact_content_locked(run, aid)
        new_claims: list[dict[str, Any]] = []
        for fields in env.get("claims", []):
            ev_states = verify_evidence_items(fields["evidence"], artifacts_by_id, contents)
            cid = self._unique_id(state, "claims", "clm", 8)
            claim = make_claim(
                fields,
                claim_id=cid,
                author_node=nid,
                author_attempt_id=att["id"],
                created_at=nowi,
                evidence_states=ev_states,
            )
            state["claims"].append(claim)
            new_claims.append(claim)
            att["claims"].append(cid)
            eng["progress_version"] = int(eng.get("progress_version", 0)) + 1
            events.append(
                {
                    "type": "claim.proposed",
                    "message": f"声明 {cid} 入账（{claim['kind']}/{claim['status']}）：{_truncate_str(claim['text'], 100)}",
                    "payload": {
                        "claim_id": cid,
                        "local_id": claim.get("local_id"),
                        "key": claim.get("key"),
                        "kind": claim["kind"],
                        "status": claim["status"],
                        "author_node": nid,
                        "author_attempt_id": att["id"],
                        "evidence": [{"artifact_id": e.get("artifact_id"), "state": e.get("state")} for e in claim["evidence"]],
                    },
                }
            )
            if claim["status"] == "unsupported":
                events.append(
                    {
                        "type": "claim.unsupported",
                        "message": f"声明 {cid} 无 grounded 证据，记为 unsupported（不作为事实）",
                        "payload": {"claim_id": cid, "evidence": claim["evidence"]},
                    }
                )
        # 3) verdicts
        verdict_events: list[dict[str, Any]] = []
        if env.get("claim_verdicts"):
            applied, verdict_events, vchanged = apply_verdicts(
                state["claims"],
                env["claim_verdicts"],
                node_id=nid,
                attempt_id=att["id"],
                created_at=nowi,
            )
            att["verdicts"] = applied
            events.extend(verdict_events)
            if vchanged:
                eng["progress_version"] = int(eng.get("progress_version", 0)) + 1
        # 4) 冲突检测：active 冲突对用于事件/上下文；历史冲突对写入 claims[].conflicts_with（保留）
        active_pairs = compute_conflict_pairs(state["claims"])
        history: set[tuple[str, str]] = {tuple(p) for p in (eng.get("conflict_history") or [])}
        for p in active_pairs:
            if tuple(p) not in history:
                history.add(tuple(p))
                events.append(
                    {
                        "type": "claim.conflict",
                        "message": f"声明冲突：{p[0]} 与 {p[1]} 的 key 相同但文本不同，需 verifier 裁决",
                        "payload": {"claims": [p[0], p[1]], "key": next((c.get("key") for c in state["claims"] if c["id"] == p[0]), None)},
                    }
                )
        eng["conflict_history"] = sorted([list(p) for p in history])
        eng["conflict_pairs"] = [list(p) for p in active_pairs]
        hist_map: dict[str, set[str]] = {}
        for a, b in history:
            hist_map.setdefault(a, set()).add(b)
            hist_map.setdefault(b, set()).add(a)
        for claim in state["claims"]:
            claim["conflicts_with"] = sorted(hist_map.get(claim["id"], set()))
        # 5) state_patch 浅合并
        patch = env.get("state_patch") or {}
        if patch:
            old_state = copy.deepcopy(r.get("state", {}))
            new_state = dict(r.get("state", {}))
            for k, v in patch.items():
                if v is None:
                    new_state.pop(k, None)
                else:
                    new_state[k] = copy.deepcopy(v)
            if new_state != old_state:
                r["state"] = new_state
                eng["progress_version"] = int(eng.get("progress_version", 0)) + 1
        # 6) open_questions 追加去重
        existed = set(r.get("open_questions", []))
        for q in env.get("open_questions", []):
            if q not in existed:
                r.setdefault("open_questions", []).append(q)
                existed.add(q)
        # 7) 用量
        self._finalize_usage_locked(run, att, in_text=in_text, out_obj=env, reported=env.get("usage") or {})
        # 8) attempt 完成
        outcome = env["outcome"]
        summary = env["summary"]
        data = env["data"]
        att["status"] = "completed"
        att["ended_at"] = nowi
        att["duration_ms"] = self._attempt_duration_ms(att, nowms)
        att["outcome"] = outcome
        att["summary"] = summary
        att["data"] = self._truncate_data(data)
        att["error"] = None
        ns["active_attempt_id"] = None
        events.append(
            {
                "type": "attempt.completed",
                "message": f"尝试 {att['id']} 完成（outcome={outcome}）",
                "payload": {
                    "attempt_id": att["id"],
                    "node_id": nid,
                    "attempt": tok.get("attempt"),
                    "visit": tok.get("visit"),
                    "outcome": outcome,
                    "summary": _truncate_str(summary, 400),
                    "status": "completed",
                },
            }
        )
        # 9) 节点完成
        ns["status"] = "done"
        ns["last_outcome"] = outcome
        ns["last_summary"] = summary
        ns["ended_at"] = nowi
        self._finish_node_duration_locked(run, nid, nowms)
        events.append(
            {
                "type": "node.completed",
                "message": f"节点 {nid} 完成（outcome={outcome}）：{_truncate_str(summary, 120)}",
                "payload": {
                    "node_id": nid,
                    "visit": tok.get("visit"),
                    "outcome": outcome,
                    "summary": _truncate_str(summary, 500),
                    "attempt_id": att["id"],
                },
            }
        )
        if data is not None:
            eng["last_data"] = self._cap_result_data(data)
            eng["last_data_node"] = nid
        if summary:
            eng["last_summary"] = summary
        # 10) 无进展检测 + 路由
        stall_hit = self._record_completion_locked(run, nid, outcome)
        nxt = node.get("next") or {}
        target = nxt.get(outcome)
        if target is None:
            target = nxt.get("default")
        if target is None:
            last_err = (
                f"上一次输出 outcome={outcome!r} 未在节点 next 中声明；可用 outcome：{list(nxt.keys())}。"
                "请重新输出 next 中声明的 outcome（或由开发者补充引导）。"
            )
            newtok = self._new_token(run, nid, last_error=last_err)
            eng["pending_tokens"].append(newtok)
            self._block_unhandled_locked(run, node, outcome, events)
        else:
            self._route_success_locked(run, tok, target, outcome, summary, data, events)
            if stall_hit:
                self._block_no_progress_locked(run, nid, outcome, events)
        self._commit(run, events)

    # ------------------------------------------------------------------ 工具调用（Agent 内的 call_capability）
    def _record_agent_tool_call_locked(
        self,
        run: _Run,
        tok: dict[str, Any],
        att: dict[str, Any],
        *,
        capability: str,
        ok: bool,
        duration_ms: int,
        summary: str,
        error: str | None = None,
    ) -> None:
        state = run.state
        u = state["run"]["usage"]
        u["tool_calls"] = int(u.get("tool_calls", 0)) + 1
        entry: dict[str, Any] = {"capability": capability, "ok": bool(ok), "duration_ms": int(duration_ms), "summary": _truncate_str(summary, 300)}
        if error:
            entry["error"] = _truncate_str(error, 500)
        att.setdefault("tool_calls", []).append(entry)
        events: list[dict[str, Any]] = [
            {
                "type": "capability.called",
                "message": f"Agent 调用能力 {capability}（{'成功' if ok else '失败'}，{int(duration_ms)}ms）",
                "payload": {"capability": capability, "ok": bool(ok), "duration_ms": int(duration_ms), "node_id": tok.get("node_id"), "attempt_id": att["id"], "summary": _truncate_str(summary, 300), "error": error},
            }
        ]
        self._commit(run, events)

    def _emit_attempt_log(self, run: _Run, attempt_id: str, message: Any, payload: Any = None) -> None:
        try:
            with run.lock:
                if self._closing:
                    return
                for ns in run.state["nodes"].values():
                    att = self._find_attempt(ns, attempt_id)
                    if att is not None:
                        if att.get("status") != "running":
                            return
                        logs = att.setdefault("logs", [])
                        if len(logs) < 100:
                            logs.append({"ts": now_iso(), "message": _truncate_str(message, 500), "payload": payload if isinstance(payload, dict) else {"value": payload}})
                        return
        except Exception:
            pass

    def _call_capability_for_attempt(
        self,
        run: _Run,
        tok: dict[str, Any],
        attempt_id: str,
        allowed_ids: list[str],
        capability_id: str,
        arguments: Any,
        prior: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Agent 内工具调用：白名单校验 → 调用 → 工件落盘/元数据 → 记录 attempt/event → 返回信封化结果。"""

        if not isinstance(capability_id, str) or not capability_id:
            raise CapabilityError("capability_id 必须是非空字符串", code="CAPABILITY_INVALID")
        if not self._capability_allowed(capability_id, list(allowed_ids or [])):
            with run.lock:
                ns = run.state["nodes"].get(tok.get("node_id"))
                att = self._find_attempt(ns, attempt_id) if ns else None
                if att is not None and att.get("status") == "running":
                    self._record_agent_tool_call_locked(
                        run, tok, att, capability=capability_id, ok=False, duration_ms=0,
                        summary="工具未授权（节点 capabilities 白名单外）", error="CAPABILITY_NOT_ALLOWED",
                    )
            raise CapabilityError(
                f"工具未授权：{capability_id!r} 不在节点 capabilities 白名单内（allowed={list(allowed_ids or [])}）",
                code="CAPABILITY_NOT_ALLOWED",
            )
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise CapabilityError("工具 arguments 必须是对象", code="CAPABILITY_ARGUMENTS_INVALID")
        caps = self.capabilities
        if caps is None:
            raise CapabilityError("能力注册表不可用", code="CAPABILITY_UNAVAILABLE")
        start = time.monotonic()
        raw: Any = None
        call_exc: BaseException | None = None
        try:
            raw = caps.call_tool(capability_id, copy.deepcopy(arguments))
        except BaseException as exc:  # noqa: BLE001
            call_exc = exc
        duration_ms = int((time.monotonic() - start) * 1000)
        with run.lock:
            if self._closing:
                raise CapabilityError("服务正在关闭，工具调用中止", code="ENGINE_CLOSING")
            state = run.state
            ns = state["nodes"].get(tok.get("node_id"))
            att = self._find_attempt(ns, attempt_id) if ns else None
            if att is None or att.get("status") != "running":
                raise CapabilityError("该尝试已结束，拒绝执行工具调用", code="ATTEMPT_INACTIVE")
            if call_exc is not None:
                msg = getattr(call_exc, "message", None) or str(call_exc) or type(call_exc).__name__
                self._record_agent_tool_call_locked(
                    run, tok, att, capability=capability_id, ok=False, duration_ms=duration_ms,
                    summary=f"CapabilityError: {_truncate_str(msg, 200)}", error=_truncate_str(msg, 500),
                )
                if isinstance(call_exc, LoomError):
                    raise call_exc
                raise CapabilityError(f"工具调用失败：{_truncate_str(msg, 500)}", code="CAPABILITY_ERROR") from call_exc
            if not isinstance(raw, dict):
                self._record_agent_tool_call_locked(run, tok, att, capability=capability_id, ok=False, duration_ms=duration_ms, summary="Capability 返回值不是对象", error="CAPABILITY_BAD_RESULT")
                raise CapabilityError("Capability.call_tool 返回值必须是对象", code="CAPABILITY_BAD_RESULT")
            is_error = bool(raw.get("is_error"))
            # 原始 artifacts 落盘
            metas: list[dict[str, Any]] = []
            events: list[dict[str, Any]] = []
            for art in raw.get("artifacts") or []:
                meta, is_new = self._persist_tool_artifact_locked(run, tok, att, art, events)
                if meta is not None and not any(m.get("id") == meta["id"] for m in metas):
                    metas.append(meta)
            env, raw_error = self._normalize_tool_result(raw, cap_id=capability_id)
            summary = env.get("summary") or ""
            outcome = env.get("outcome") or "done"
            data = env.get("data")
            err_text = None
            if is_error:
                err_text = (raw_error or {}).get("message") or summary or "MCP 工具返回 isError"
            if events:
                self._commit(run, events)
            self._record_agent_tool_call_locked(
                run, tok, att, capability=capability_id, ok=not is_error, duration_ms=duration_ms,
                summary=summary or (err_text or ""), error=err_text,
            )
            result: dict[str, Any] = {
                "capability": capability_id,
                "outcome": "error" if is_error else outcome,
                "summary": summary or (err_text or ""),
                "data": data,
                "artifacts": metas,
                "is_error": is_error,
            }
            if raw.get("text") is not None:
                result["text"] = raw.get("text")
            if err_text:
                result["error"] = {"code": "CAPABILITY_ERROR", "message": _truncate_str(err_text, 1000)}
            # 记录供重试/中断后参考的紧凑结果
            compact = {
                "capability": capability_id,
                "outcome": result["outcome"],
                "summary": _truncate_str(result["summary"], 500),
                "data": self._truncate_data(data),
                "is_error": is_error,
                "artifacts": [m["id"] for m in metas],
            }
            prior.append(compact)
            del prior[:-8]
            tok["prior_tool_results"] = list(prior)
            return result

    def _persist_tool_artifact_locked(
        self, run: _Run, tok: dict[str, Any], att: dict[str, Any], art: Any, events: list[dict[str, Any]]
    ) -> tuple[dict[str, Any] | None, bool]:
        if not isinstance(art, dict):
            return None, False
        content = art.get("content")
        if not isinstance(content, str):
            return None, False
        kind = art.get("kind") if isinstance(art.get("kind"), str) and art.get("kind") else "note"
        title = art.get("title") if isinstance(art.get("title"), str) else ""
        media_type = art.get("media_type") if isinstance(art.get("media_type"), str) and art.get("media_type") else "text/plain"
        meta, is_new = self.store.add_artifact(
            run.state["run"]["id"],
            kind=kind,
            title=title,
            content=content,
            media_type=media_type,
            origin_node=tok.get("node_id"),
            origin_attempt_id=att.get("id"),
            created_at=now_iso(),
        )
        run.artifact_contents[meta["id"]] = content
        if is_new:
            run.state["artifacts"].append(meta)
            run.state["engine"]["progress_version"] = int(run.state["engine"].get("progress_version", 0)) + 1
            events.append(
                {
                    "type": "artifact.created",
                    "message": f"工件 {meta['id']} 已创建（工具产物）：{_truncate_str(meta['title'], 80)}（{meta['kind']}，{meta['size']} bytes）",
                    "payload": {k: meta[k] for k in ("id", "kind", "title", "media_type", "sha256", "size", "origin_node", "origin_attempt_id")},
                }
            )
            return meta, True
        return meta, False

    def _normalize_tool_result(self, raw: dict[str, Any], *, cap_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """把 capability 返回值归一化为统一信封（Agent 内 call_capability 与 Tool 节点共用）。"""

        raw_error = raw.get("error") if isinstance(raw.get("error"), dict) else None
        text = raw.get("text")
        if text is None and isinstance(raw.get("content"), str):
            text = raw.get("content")
        structured = raw.get("structured")
        if structured is None and isinstance(text, str) and text.strip():
            try:
                import json as _json

                parsed = _json.loads(text.strip())
                if isinstance(parsed, (dict, list)):
                    structured = parsed
            except Exception:
                structured = None
        env_keys = ("outcome", "summary", "data", "claims", "claim_verdicts", "artifacts", "open_questions", "state_patch", "usage")
        env: dict[str, Any]
        if isinstance(structured, dict):
            outcome = structured.get("outcome", raw.get("outcome")) or "done"
            summary = structured.get("summary", raw.get("summary"))
            if not isinstance(summary, str):
                summary = raw.get("summary") if isinstance(raw.get("summary"), str) else ""
            if "data" in structured:
                data = structured.get("data")
            elif any(k in structured for k in env_keys):
                data = None
            else:
                data = structured
            env = {
                "outcome": outcome,
                "summary": summary,
                "data": data,
                "claims": structured.get("claims", []),
                "claim_verdicts": structured.get("claim_verdicts", []),
                "artifacts": [] if raw.get("artifacts") else (structured.get("artifacts", []) if isinstance(structured.get("artifacts"), list) else []),
                "open_questions": structured.get("open_questions", []),
                "state_patch": structured.get("state_patch", {}),
                "usage": structured.get("usage", {}) if isinstance(structured.get("usage"), dict) else {},
                "_raw_verdicts": structured.get("claim_verdicts", []),
            }
        elif structured is not None:
            env = {
                "outcome": raw.get("outcome") or "done",
                "summary": raw.get("summary") if isinstance(raw.get("summary"), str) else "",
                "data": structured,
                "claims": [],
                "claim_verdicts": [],
                "artifacts": [],
                "open_questions": [],
                "state_patch": {},
                "usage": {},
                "_raw_verdicts": [],
            }
        else:
            txt = text if isinstance(text, str) else ""
            env = {
                "outcome": raw.get("outcome") or "done",
                "summary": raw.get("summary") if isinstance(raw.get("summary"), str) else "",
                "data": txt if txt else None,
                "claims": [],
                "claim_verdicts": [],
                "artifacts": [],
                "open_questions": [],
                "state_patch": {},
                "usage": {},
                "_raw_verdicts": [],
            }
        return env, raw_error

    # ------------------------------------------------------------------ Tool 任务
    def _tool_task(self, run: _Run, tok: dict[str, Any], node: dict[str, Any]) -> None:
        state = run.state
        nid = node["id"]
        cap_id = node.get("capability")
        last_error: str | None = tok.get("last_error")
        max_attempts = max(1, int(node.get("max_attempts", 1) or 1))
        backoff_s = max(0.0, float(node.get("backoff_s", 0) or 0))
        timeout_s = max(0.05, float(node.get("timeout_s", 60) or 60))

        while True:
            last_error = tok.get("last_error") or last_error
            with run.lock:
                if self._closing:
                    return
                r = state["run"]
                if r["status"] in TERMINAL:
                    return
                if r.get("cancel_requested"):
                    return
                if tok["id"] in run.interrupt_tokens:
                    ev = []
                    self._finish_attempt_interrupted_locked(run, tok, node, None, in_text="", raw_result=None, events=ev)
                    self._commit(run, ev)
                    return
                if self._attempt_budget_block_locked(run, tok, node):
                    return

            allowed_error: BaseException | None = None
            allowed_ids: list[str] = []
            try:
                allowed_ids = self._resolve_tool_allowed(node)
            except BaseException as exc:  # noqa: BLE001
                allowed_error = exc

            with run.lock:
                if self._closing:
                    return
                r = state["run"]
                if r["status"] in TERMINAL:
                    return
                if r.get("cancel_requested"):
                    return
                if tok["id"] in run.interrupt_tokens:
                    ev = []
                    self._finish_attempt_interrupted_locked(run, tok, node, None, in_text="", raw_result=None, events=ev)
                    self._commit(run, ev)
                    return
                if self._attempt_budget_block_locked(run, tok, node):
                    return
                ns = state["nodes"][nid]
                u = r["usage"]
                attempt_id = self._unique_id(state, "attempts", "att", 10)
                tok["attempt"] = int(tok.get("attempt", 0)) + 1
                attempt_no = int(tok["attempt"])
                nowi = now_iso()
                ctx = {
                    "inputs": r.get("inputs", {}),
                    "state": r.get("state", {}),
                    "run_id": r["id"],
                    "visit": int(tok.get("visit", 1)),
                    "attempt": attempt_no,
                    "last_summary": state["engine"].get("last_summary", ""),
                }
                raw_args = node.get("arguments", {})
                try:
                    arguments = spec_render_value(raw_args, ctx)
                except Exception:
                    arguments = raw_args
                if not isinstance(arguments, dict):
                    arguments = {}
                att: dict[str, Any] = {
                    "id": attempt_id,
                    "node_id": nid,
                    "index": len(ns["attempts"]) + 1,
                    "status": "running",
                    "started_at": nowi,
                    "ended_at": None,
                    "duration_ms": 0,
                    "outcome": None,
                    "summary": None,
                    "data": None,
                    "error": None,
                    "claims": [],
                    "verdicts": [],
                    "usage": {"input_tokens": 0, "output_tokens": 0, "tokens": 0},
                    "tool_calls": [],
                }
                ns["attempts"].append(att)
                ns["active_attempt_id"] = attempt_id
                ns["status"] = "running"
                ns["ended_at"] = None
                u["tool_calls"] = int(u.get("tool_calls", 0)) + 1
                events = [
                    {
                        "type": "attempt.started",
                        "message": f"tool 节点 {nid} 第 {attempt_no} 次尝试开始（{cap_id}）",
                        "payload": {"attempt_id": attempt_id, "node_id": nid, "index": att["index"], "attempt": attempt_no, "visit": tok.get("visit"), "capability": cap_id},
                    }
                ]
                self._commit(run, events)
                in_text = self._out_text_for_usage(arguments)

            # ---------- 锁外调用工具 ----------
            cancel_event = threading.Event()
            deadline = time.monotonic() + timeout_s
            mode = "done"
            raw: Any = None
            exc: BaseException | None = allowed_error
            start = time.monotonic()
            if exc is None:
                caps = self.capabilities

                def do_call(ce: threading.Event, _cap=cap_id, _args=copy.deepcopy(arguments), _caps=caps) -> Any:
                    return _caps.call_tool(_cap, _args)

                mode, raw, call_exc = self._invoke_monitored(run, tok, cancel_event, deadline, do_call)
                if call_exc is not None:
                    exc = call_exc
            duration_ms = int((time.monotonic() - start) * 1000)

            need_sleep = False
            with run.lock:
                if self._closing:
                    return
                r = state["run"]
                ns = state["nodes"][nid]
                att = self._find_attempt(ns, attempt_id)
                if att is None:
                    return
                if r.get("cancel_requested") or mode == "cancelled":
                    ev = []
                    self._finish_attempt_cancelled_locked(run, tok, node, att, in_text=in_text, raw_result=raw, events=ev)
                    self._commit(run, ev)
                    return
                if tok["id"] in run.interrupt_tokens or mode == "interrupted":
                    ev = []
                    self._finish_attempt_interrupted_locked(run, tok, node, att, in_text=in_text, raw_result=raw, events=ev)
                    self._commit(run, ev)
                    return
                fail_err: dict[str, Any] | None = None
                if mode == "timed_out":
                    fail_err = {"code": "TIMEOUT", "message": f"tool 节点 {nid} 调用 {cap_id} 超时（>{timeout_s:.2f}s）"}
                elif exc is not None:
                    code = getattr(exc, "code", None) or "CAPABILITY_ERROR"
                    msg = getattr(exc, "message", None) or str(exc) or type(exc).__name__
                    fail_err = {"code": str(code), "message": f"工具 {cap_id} 调用失败：{_truncate_str(msg, 1200)}"}
                elif not isinstance(raw, dict):
                    fail_err = {"code": "CAPABILITY_BAD_RESULT", "message": f"工具 {cap_id} 返回了非对象结果"}
                else:
                    is_error = bool(raw.get("is_error"))
                    env, raw_error = self._normalize_tool_result(raw, cap_id=str(cap_id))
                    summary = env.get("summary") or ""
                    err_text = (raw_error or {}).get("message") if raw_error else None
                    # 原始 artifacts 落盘（无论后续校验是否失败，工具产物都应保留）
                    pre_metas: list[dict[str, Any]] = []
                    pre_events: list[dict[str, Any]] = []
                    if raw.get("artifacts"):
                        for art in raw.get("artifacts") or []:
                            meta, _is_new = self._persist_tool_artifact_locked(run, tok, att, art, pre_events)
                            if meta is not None and not any(m.get("id") == meta["id"] for m in pre_metas):
                                pre_metas.append(meta)
                    tool_call = {
                        "capability": cap_id,
                        "ok": not is_error,
                        "duration_ms": duration_ms,
                        "summary": _truncate_str(summary or (err_text or ""), 300),
                    }
                    if err_text:
                        tool_call["error"] = _truncate_str(err_text, 500)
                    att["tool_calls"].append(tool_call)
                    pre_events.append(
                        {
                            "type": "capability.called",
                            "message": f"Tool 节点 {nid} 调用 {cap_id}（{'成功' if not is_error else '失败'}，{duration_ms}ms）",
                            "payload": {"capability": cap_id, "ok": not is_error, "duration_ms": duration_ms, "node_id": nid, "attempt_id": attempt_id, "summary": _truncate_str(summary, 300), "error": err_text},
                        }
                    )
                    if pre_events:
                        self._commit(run, pre_events)
                    if is_error:
                        fail_err = {"code": "CAPABILITY_ERROR", "message": f"工具 {cap_id} 返回错误：{_truncate_str(err_text or summary or 'isError', 1200)}"}
                    else:
                        env2, errors = self._prepare_agent_output_locked(run, node, att, env)
                        if errors:
                            fail_err = {"code": "OUTPUT_INVALID", "message": self._format_output_errors(errors)}
                        else:
                            self._apply_output_success_locked(run, tok, node, att, env2, in_text=in_text, pre_artifacts=pre_metas)
                            return
                if fail_err is not None:
                    need_sleep = self._handle_attempt_failure_locked(
                        run, tok, node, att, fail_err, in_text=in_text, raw_result=raw if isinstance(raw, dict) else None,
                        backoff_s=backoff_s, max_attempts=max_attempts,
                    )
            if need_sleep:
                if backoff_s > 0:
                    status = self._sleep_backoff(run, tok, backoff_s)
                    if status == "closing":
                        return
                    if status == "cancel":
                        return
                    if status == "interrupt":
                        with run.lock:
                            if self._closing:
                                return
                            ev = []
                            self._finish_attempt_interrupted_locked(run, tok, node, None, in_text="", raw_result=None, events=ev)
                            self._commit(run, ev)
                        return
                continue
            return


def json_dumps(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, default=str)
