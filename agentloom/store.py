"""AgentLoom 持久化层：SQLite（WAL）事件日志 + 运行快照 + 内容寻址工件。

设计要点：
- 每次运行状态变更都在同一个事务里写 ``run_state`` 快照并追加事件；事件 ``seq`` 每 run 从 1 连续递增。
- 工件正文按 ``sha256`` 落盘到 ``<data_dir>/artifacts/<sha256>``；元数据在 SQLite 中索引，
  同一 run 内相同内容复用同一个 ``art_*`` ID（跨 run 不共享 ID，但共享内容文件）。
- 所有公开方法都持有同一把可重入锁，单连接（``check_same_thread=False``）；供 HTTP 线程、
  调度线程、SSE 线程共享。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .errors import ConflictError, NotFoundError

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS workflows (
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    spec_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (name, version)
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    workflow TEXT NOT NULL,
    workflow_version INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    ended_at TEXT,
    idempotency_key TEXT,
    next_seq INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_idem ON runs(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_runs_updated ON runs(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);
CREATE TABLE IF NOT EXISTS run_state (
    run_id TEXT PRIMARY KEY,
    state_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    ts TEXT NOT NULL,
    type TEXT NOT NULL,
    message TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    media_type TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    origin_node TEXT,
    origin_attempt_id TEXT,
    created_at TEXT NOT NULL,
    preview TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_artifacts_run ON artifacts(run_id);
CREATE INDEX IF NOT EXISTS idx_artifacts_sha ON artifacts(run_id, sha256);
"""


def now_iso() -> str:
    """ISO-8601 UTC，毫秒精度，以 ``Z`` 结尾。"""

    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def iso_to_ms(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return None


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _json_loads(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except Exception:
        return default


class Store:
    """SQLite 持久化门面。所有方法线程安全。"""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir = self.data_dir / "artifacts"
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "agentloom.db"
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=30.0,
            isolation_level="DEFERRED",
        )
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.execute("PRAGMA foreign_keys=ON")
        except sqlite3.Error:
            pass
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._conn.commit()

    # ------------------------------------------------------------------ 生命周期
    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.commit()
            except Exception:
                pass
            try:
                self._conn.close()
            except Exception:
                pass

    @property
    def closed(self) -> bool:
        return self._closed

    # ------------------------------------------------------------------ 工作流
    def save_workflow(
        self,
        name: str,
        version: int,
        spec: dict[str, Any],
        *,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """保存一个工作流版本；同 name+version 已存在且未 overwrite → ConflictError。"""

        ts = now_iso()
        payload = _json_dumps(spec)
        with self._lock:
            existing = self._conn.execute(
                "SELECT name, version FROM workflows WHERE name=? AND version=?", (name, version)
            ).fetchone()
            if existing is not None and not overwrite:
                raise ConflictError(
                    f"工作流 {name} 的版本 {version} 已存在",
                    code="WORKFLOW_VERSION_EXISTS",
                    details={"name": name, "version": version},
                )
            with self._conn:
                self._conn.execute(
                    "INSERT INTO workflows(name, version, spec_json, created_at, updated_at) "
                    "VALUES (?,?,?,?,?) "
                    "ON CONFLICT(name, version) DO UPDATE SET spec_json=excluded.spec_json, updated_at=excluded.updated_at",
                    (name, version, payload, ts, ts),
                )
            return {"name": name, "version": version, "created_at": ts}

    def get_workflow(self, name: str, version: int | None = None) -> dict[str, Any] | None:
        with self._lock:
            if version is None:
                row = self._conn.execute(
                    "SELECT name, version, spec_json, created_at FROM workflows WHERE name=? "
                    "ORDER BY version DESC LIMIT 1",
                    (name,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT name, version, spec_json, created_at FROM workflows WHERE name=? AND version=?",
                    (name, version),
                ).fetchone()
        if row is None:
            return None
        spec = _json_loads(row["spec_json"], {})
        return {
            "name": row["name"],
            "version": int(row["version"]),
            "spec": spec,
            "created_at": row["created_at"],
        }

    def workflow_versions(self, name: str) -> list[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT version FROM workflows WHERE name=? ORDER BY version ASC", (name,)
            ).fetchall()
        return [int(r["version"]) for r in rows]

    def next_workflow_version(self, name: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(version) AS v FROM workflows WHERE name=?", (name,)
            ).fetchone()
        return int(row["v"] or 0) + 1

    def list_workflows(self) -> list[dict[str, Any]]:
        """返回 [{name, latest, versions, title, description, tags}]，按 name 排序。"""

        with self._lock:
            rows = self._conn.execute(
                "SELECT name, version, spec_json FROM workflows ORDER BY name ASC, version ASC"
            ).fetchall()
        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            entry = grouped.setdefault(row["name"], {"name": row["name"], "versions": []})
            entry["versions"].append(int(row["version"]))
            spec = _json_loads(row["spec_json"], {}) or {}
            entry["latest"] = int(row["version"])
            entry["title"] = spec.get("title") or row["name"]
            entry["description"] = spec.get("description") or ""
            entry["tags"] = spec.get("tags") or []
        return [grouped[k] for k in sorted(grouped)]

    def count_workflows(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM workflows").fetchone()
        return int(row["c"])

    # ------------------------------------------------------------------ 运行
    def find_run_by_idempotency(self, key: str) -> str | None:
        if not key:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT run_id FROM runs WHERE idempotency_key=?", (key,)
            ).fetchone()
        return row["run_id"] if row else None

    def create_run(
        self,
        state: dict[str, Any],
        events: list[dict[str, Any]] | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> tuple[str, bool]:
        """事务性创建 run + 快照 + 初始事件。

        返回 ``(run_id, created)``；若 ``idempotency_key`` 命中已有 run，则返回已有 run_id 且
        ``created=False``（不覆盖旧 run）。
        """

        run = state["run"]
        run_id = run["id"]
        ts = run.get("updated_at") or now_iso()
        with self._lock:
            if idempotency_key:
                existing = self._conn.execute(
                    "SELECT run_id FROM runs WHERE idempotency_key=?", (idempotency_key,)
                ).fetchone()
                if existing is not None:
                    return existing["run_id"], False
            try:
                with self._conn:
                    self._conn.execute(
                        "INSERT INTO runs(run_id, workflow, workflow_version, title, status, created_at, "
                        "updated_at, started_at, ended_at, idempotency_key, next_seq) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            run_id,
                            run.get("workflow", ""),
                            int(run.get("workflow_version", 1)),
                            run.get("title", ""),
                            run.get("status", "queued"),
                            run.get("created_at", ts),
                            ts,
                            run.get("started_at"),
                            run.get("ended_at"),
                            idempotency_key,
                            len(events or []) + 1,
                        ),
                    )
                    self._conn.execute(
                        "INSERT INTO run_state(run_id, state_json) VALUES (?,?)",
                        (run_id, _json_dumps(state)),
                    )
                    seq = 1
                    for event in events or []:
                        self._append_event_raw(run_id, seq, event)
                        seq += 1
                    self._conn.execute(
                        "UPDATE runs SET next_seq=? WHERE run_id=?", (seq, run_id)
                    )
            except sqlite3.IntegrityError:
                # 并发 idempotency 冲突：回滚后返回已有 run
                if idempotency_key:
                    existing = self._conn.execute(
                        "SELECT run_id FROM runs WHERE idempotency_key=?", (idempotency_key,)
                    ).fetchone()
                    if existing is not None:
                        return existing["run_id"], False
                raise
        return run_id, True

    def get_run_state(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT state_json FROM run_state WHERE run_id=?", (run_id,)
            ).fetchone()
        if row is None:
            return None
        return _json_loads(row["state_json"], None)

    def run_exists(self, run_id: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return row is not None

    def commit_run(
        self,
        run_id: str,
        state: dict[str, Any],
        events: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """原子提交：快照 + 投影字段 + 追加事件（分配连续 seq），返回带 seq 的事件。"""

        events = events or []
        run = state.get("run", {})
        ts = run.get("updated_at") or now_iso()
        with self._lock:
            stored_events: list[dict[str, Any]] = []
            with self._conn:
                row = self._conn.execute(
                    "SELECT next_seq FROM runs WHERE run_id=?", (run_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"运行不存在：{run_id}", code="RUN_NOT_FOUND")
                seq = int(row["next_seq"] or 1)
                self._conn.execute(
                    "UPDATE runs SET workflow=?, workflow_version=?, title=?, status=?, created_at=?, "
                    "updated_at=?, started_at=?, ended_at=? WHERE run_id=?",
                    (
                        run.get("workflow", ""),
                        int(run.get("workflow_version", 1)),
                        run.get("title", ""),
                        run.get("status", ""),
                        run.get("created_at", ts),
                        ts,
                        run.get("started_at"),
                        run.get("ended_at"),
                        run_id,
                    ),
                )
                self._conn.execute(
                    "INSERT INTO run_state(run_id, state_json) VALUES (?,?) "
                    "ON CONFLICT(run_id) DO UPDATE SET state_json=excluded.state_json",
                    (run_id, _json_dumps(state)),
                )
                for event in events:
                    stored_events.append(self._append_event_raw(run_id, seq, event))
                    seq += 1
                self._conn.execute("UPDATE runs SET next_seq=? WHERE run_id=?", (seq, run_id))
            return stored_events

    def _append_event_raw(self, run_id: str, seq: int, event: dict[str, Any]) -> dict[str, Any]:
        ts = event.get("ts") or now_iso()
        payload = event.get("payload")
        if payload is None:
            payload = {}
        self._conn.execute(
            "INSERT INTO events(run_id, seq, ts, type, message, payload_json) VALUES (?,?,?,?,?,?)",
            (
                run_id,
                seq,
                ts,
                str(event.get("type", "event")),
                str(event.get("message", "")),
                _json_dumps(payload),
            ),
        )
        return {
            "seq": seq,
            "ts": ts,
            "type": str(event.get("type", "event")),
            "message": str(event.get("message", "")),
            "payload": payload,
        }

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "seq": int(row["seq"]),
            "ts": row["ts"],
            "type": row["type"],
            "message": row["message"],
            "payload": _json_loads(row["payload_json"], {}),
        }

    def get_events(self, run_id: str, after_seq: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, ts, type, message, payload_json FROM events WHERE run_id=? AND seq>? "
                "ORDER BY seq ASC LIMIT ?",
                (run_id, int(after_seq), int(limit)),
            ).fetchall()
        return [self._event_from_row(r) for r in rows]

    def get_event_tail(self, run_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, ts, type, message, payload_json FROM events WHERE run_id=? "
                "ORDER BY seq DESC LIMIT ?",
                (run_id, int(limit)),
            ).fetchall()
        return [self._event_from_row(r) for r in reversed(rows)]

    def last_event_seq(self, run_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(seq) AS s FROM events WHERE run_id=?", (run_id,)
            ).fetchone()
        return int(row["s"] or 0)

    def list_run_states(
        self,
        *,
        status: str | None = None,
        workflow: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """按 updated_at 倒序返回过滤后的 run 状态（含完整 state）与总数。"""

        where: list[str] = []
        params: list[Any] = []
        if status:
            where.append("r.status=?")
            params.append(status)
        if workflow:
            where.append("r.workflow=?")
            params.append(workflow)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._lock:
            total_row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM runs r" + clause, params
            ).fetchone()
            rows = self._conn.execute(
                "SELECT s.state_json FROM runs r JOIN run_state s ON s.run_id=r.run_id"
                + clause
                + " ORDER BY r.updated_at DESC, r.rowid DESC LIMIT ? OFFSET ?",
                params + [int(limit), int(offset)],
            ).fetchall()
        states: list[dict[str, Any]] = []
        for row in rows:
            state = _json_loads(row["state_json"], None)
            if isinstance(state, dict):
                states.append(state)
        return states, int(total_row["c"])

    def list_incomplete_states(self) -> list[dict[str, Any]]:
        """启动恢复用：返回 queued/running 状态的 run 状态（按创建时间升序）。"""

        with self._lock:
            rows = self._conn.execute(
                "SELECT s.state_json FROM runs r JOIN run_state s ON s.run_id=r.run_id "
                "WHERE r.status IN ('queued','running') ORDER BY r.created_at ASC, r.rowid ASC"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            state = _json_loads(row["state_json"], None)
            if isinstance(state, dict):
                out.append(state)
        return out

    def count_runs(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT status, COUNT(*) AS c FROM runs GROUP BY status").fetchall()
        counts = {r["status"]: int(r["c"]) for r in rows}
        counts["total"] = sum(counts.values())
        return counts

    # ------------------------------------------------------------------ 工件
    def add_artifact(
        self,
        run_id: str,
        *,
        kind: str = "note",
        title: str = "",
        content: str,
        media_type: str = "text/plain",
        origin_node: str | None = None,
        origin_attempt_id: str | None = None,
        created_at: str | None = None,
        preview_chars: int = 500,
    ) -> tuple[dict[str, Any], bool]:
        """落盘一个文本工件；返回 ``(ArtifactMeta, is_new)``。

        同一 run 内相同内容（sha256）复用已有工件；跨 run 复用内容文件但分配独立 ID。
        """

        if not isinstance(content, str):
            raise ValueError("artifact content 必须是 UTF-8 字符串")
        created = created_at or now_iso()
        raw = content.encode("utf-8")
        sha = hashlib.sha256(raw).hexdigest()
        size = len(raw)
        preview = content[: max(0, int(preview_chars))] + ("…[truncated]" if len(content) > max(0, int(preview_chars)) else "")
        path = self.artifacts_dir / sha
        if not path.exists():
            tmp = self.artifacts_dir / f".{sha}.{uuid.uuid4().hex[:8]}.tmp"
            with open(tmp, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM artifacts WHERE run_id=? AND sha256=? ORDER BY rowid ASC LIMIT 1",
                (run_id, sha),
            ).fetchone()
            if existing is not None:
                return self._artifact_meta_from_row(existing), False
            art_id = ""
            for prefix_len in (12, 16, 20, 24, 32, 64):
                candidate = "art_" + sha[:prefix_len]
                taken = self._conn.execute(
                    "SELECT 1 FROM artifacts WHERE id=?", (candidate,)
                ).fetchone()
                if taken is None:
                    art_id = candidate
                    break
            if not art_id:
                art_id = "art_" + uuid.uuid4().hex[:12]
            with self._conn:
                self._conn.execute(
                    "INSERT INTO artifacts(id, run_id, kind, title, media_type, sha256, size, origin_node, "
                    "origin_attempt_id, created_at, preview) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        art_id,
                        run_id,
                        str(kind or "note"),
                        str(title or ""),
                        str(media_type or "text/plain"),
                        sha,
                        size,
                        origin_node,
                        origin_attempt_id,
                        created,
                        preview,
                    ),
                )
            row = self._conn.execute("SELECT * FROM artifacts WHERE id=?", (art_id,)).fetchone()
            return self._artifact_meta_from_row(row), True

    @staticmethod
    def _artifact_meta_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "kind": row["kind"],
            "title": row["title"],
            "media_type": row["media_type"],
            "sha256": row["sha256"],
            "size": int(row["size"]),
            "origin_node": row["origin_node"],
            "origin_attempt_id": row["origin_attempt_id"],
            "created_at": row["created_at"],
            "preview": row["preview"],
        }

    def get_artifact_meta(self, artifact_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
        return self._artifact_meta_from_row(row) if row is not None else None

    def read_artifact_content(self, artifact_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT sha256 FROM artifacts WHERE id=?", (artifact_id,)
            ).fetchone()
        if row is None:
            return None
        return self._read_sha(row["sha256"])

    def _read_sha(self, sha: str) -> str | None:
        path = self.artifacts_dir / sha
        try:
            return path.read_text(encoding="utf-8")
        except Exception:
            return None

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        """返回工件元数据 + 正文（/artifacts/{id} 用）。"""

        with self._lock:
            row = self._conn.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
        if row is None:
            return None
        meta = self._artifact_meta_from_row(row)
        content = self._read_sha(row["sha256"])
        meta["content"] = content if content is not None else ""
        meta["encoding"] = "utf-8"
        return meta

    def list_artifacts(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM artifacts WHERE run_id=? ORDER BY rowid ASC", (run_id,)
            ).fetchall()
        return [self._artifact_meta_from_row(r) for r in rows]

    def verify_artifact_file(self, artifact_id: str) -> bool:
        """测试/诊断用：校验磁盘内容 sha256 与元数据一致。"""

        with self._lock:
            row = self._conn.execute(
                "SELECT sha256, size FROM artifacts WHERE id=?", (artifact_id,)
            ).fetchone()
        if row is None:
            return False
        path = self.artifacts_dir / row["sha256"]
        try:
            data = path.read_bytes()
        except Exception:
            return False
        return hashlib.sha256(data).hexdigest() == row["sha256"] and len(data) == int(row["size"])

    def close_artifacts(self) -> None:  # pragma: no cover - 兼容别名
        pass
