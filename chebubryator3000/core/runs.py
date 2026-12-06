"""Ходы (run): один запуск цикла агента — с трассой, расходом и состоянием для возобновления (NFR-004).

Статусы: ``queued`` → ``running`` → ``completed`` | ``stopped`` | ``failed`` | ``interrupted``. Падение процесса
оставляет ход «running» — при старте ядро помечает такие как ``interrupted``: сессия ждёт решения человека. Продолжить
прерванный ход можно новым сообщением (новый ход подхватывает разговор с последнего события), новым ходом без сообщения
или отменой — во всех трёх случаях прерванный ход закрывается (``stopped``: ``resumed`` | ``superseded`` |
``cancelled``), и сессия снова свободна.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from chebubryator3000.core.ids import new_id, new_trace_id
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.timeutil import now

QUEUED = "queued"
RUNNING = "running"
COMPLETED = "completed"
STOPPED = "stopped"
FAILED = "failed"
INTERRUPTED = "interrupted"
CANCELLED = "cancelled"
ACTIVE: tuple[str, ...] = (QUEUED, RUNNING)
PROCEDURE_PROFILE = "procedure"  # так помечены ходы экземпляров процедур: их продолжает и отменяет движок процедур


@dataclass(slots=True)
class Run:
    id: str
    session_id: str
    status: str
    started_at: float
    task_id: str | None = None
    parent_run_id: str | None = None
    trace_id: str | None = None
    stop_reason: str | None = None
    ended_at: float | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    model_alias: str | None = None
    profile: str | None = None
    principal_kind: str = "agent"
    principal_id: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        return self.status in ACTIVE

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "parent_run_id": self.parent_run_id,
            "trace_id": self.trace_id,
            "status": self.status,
            "stop_reason": self.stop_reason,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "usage": self.usage,
            "model_alias": self.model_alias,
            "profile": self.profile,
            "principal_kind": self.principal_kind,
            "principal_id": self.principal_id,
            "meta": self.meta,
        }

    @classmethod
    def from_row(cls, row: Any) -> Run:
        return cls(
            row["id"],
            row["session_id"],
            row["status"],
            row["started_at"],
            row["task_id"],
            row["parent_run_id"],
            row["trace_id"],
            row["stop_reason"],
            row["ended_at"],
            json.loads(row["usage"] or "{}"),
            row["model_alias"],
            row["profile"],
            row["principal_kind"],
            row["principal_id"],
            json.loads(row["meta"] or "{}"),
        )


class RunService:
    def __init__(self, db: Database) -> None:
        self.db = db

    def create(
        self,
        *,
        session_id: str,
        actor: Any,
        task_id: str | None = None,
        parent_run_id: str | None = None,
        model_alias: str | None = None,
        profile: str | None = None,
        meta: dict[str, Any] | None = None,
        status: str = RUNNING,
    ) -> Run:
        run = Run(new_id("run"), session_id, status, now(), task_id, parent_run_id, new_trace_id(), None, model_alias=model_alias, profile=profile, principal_kind=actor.kind, principal_id=actor.id, meta=meta or {})
        self.db.execute(
            "INSERT INTO runs (id, session_id, task_id, parent_run_id, trace_id, status, started_at, usage, model_alias, profile, principal_kind, principal_id, meta)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run.id, run.session_id, run.task_id, run.parent_run_id, run.trace_id, run.status, run.started_at, "{}", run.model_alias, run.profile, run.principal_kind, run.principal_id, json.dumps(run.meta, ensure_ascii=False)),
        )
        return run

    def get(self, run_id: str | None) -> Run | None:
        row = self.db.one("SELECT * FROM runs WHERE id = ?", (run_id,)) if run_id else None
        return Run.from_row(row) if row else None

    def require(self, run_id: str) -> Run:
        run = self.get(run_id)
        if run is None:
            from chebubryator3000.core.errors import NotFound

            raise NotFound(f"Ход {run_id} не найден")
        return run

    def list(self, *, session_id: str | None = None, task_id: str | None = None, status: str | None = None, limit: int = 100) -> list[Run]:
        clauses, params = [], []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return [Run.from_row(r) for r in self.db.query(f"SELECT * FROM runs{where} ORDER BY started_at DESC, rowid DESC LIMIT ?", [*params, limit])]

    def finish(self, run_id: str, *, status: str, stop_reason: str, usage: dict[str, Any] | None = None, meta: dict[str, Any] | None = None) -> Run:
        sets = ["status = ?", "stop_reason = ?", "ended_at = ?"]
        params: list[Any] = [status, stop_reason, now()]
        if usage is not None:
            sets.append("usage = ?")
            params.append(json.dumps(usage, ensure_ascii=False))
        if meta is not None:
            sets.append("meta = ?")
            params.append(json.dumps(meta, ensure_ascii=False))
        params.append(run_id)
        self.db.execute(f"UPDATE runs SET {', '.join(sets)} WHERE id = ?", params)
        return self.require(run_id)

    def restart(self, run_id: str, *, meta: dict[str, Any] | None = None) -> Run:
        """Снова в работе: продолжение после ожидания человека или перезапуска ядра (ход процедур живёт так)."""
        current = self.require(run_id)
        self.db.execute("UPDATE runs SET status = ?, stop_reason = NULL, ended_at = NULL, meta = ? WHERE id = ?", (RUNNING, json.dumps({**current.meta, **(meta or {})}, ensure_ascii=False), run_id))
        return self.require(run_id)

    def touch_usage(self, run_id: str, usage: dict[str, Any]) -> None:
        self.db.execute("UPDATE runs SET usage = ? WHERE id = ?", (json.dumps(usage, ensure_ascii=False), run_id))

    def save_state(self, run_id: str, *, read_paths: dict[str, Any] | None = None, state: dict[str, Any] | None = None) -> None:
        """Состояние для возобновления: прочитанные файлы (для правок) и служебные счётчики."""
        current = self.db.one("SELECT * FROM run_state WHERE run_id = ?", (run_id,))
        read = json.loads(current["read_paths"]) if current else {}
        extra = json.loads(current["state"]) if current else {}
        if read_paths is not None:
            read = read_paths
        if state is not None:
            extra = state
        self.db.execute(
            "INSERT INTO run_state (run_id, read_paths, state) VALUES (?,?,?) ON CONFLICT(run_id) DO UPDATE SET read_paths = excluded.read_paths, state = excluded.state",
            (run_id, json.dumps(read), json.dumps(extra, ensure_ascii=False)),
        )

    def state(self, run_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        row = self.db.one("SELECT * FROM run_state WHERE run_id = ?", (run_id,))
        if row is None:
            return {}, {}
        return json.loads(row["read_paths"] or "{}"), json.loads(row["state"] or "{}")

    def mark_interrupted(self) -> list[Run]:
        """После падения процесса: ходы, оставшиеся «running», помечаются прерванными (NFR-004)."""
        before = self.list(status=RUNNING, limit=1000)
        self.db.execute("UPDATE runs SET status = ?, stop_reason = 'interrupted' WHERE status IN (?, ?)", (INTERRUPTED, RUNNING, QUEUED))
        return before

    def last_active(self, session_id: str) -> Run | None:
        row = self.db.one("SELECT * FROM runs WHERE session_id = ? AND status IN (?, ?) ORDER BY started_at DESC, rowid DESC LIMIT 1", (session_id, RUNNING, INTERRUPTED))
        return Run.from_row(row) if row else None

    def interrupted(self, session_id: str | None = None) -> list[Run]:
        """Ходы, прерванные перезапуском или сбоем ядра и ещё не разрешённые человеком (NFR-004)."""
        clause, params = (" AND session_id = ?", [session_id]) if session_id else ("", [])
        return [Run.from_row(r) for r in self.db.query(f"SELECT * FROM runs WHERE status = ?{clause} ORDER BY started_at, rowid", [INTERRUPTED, *params])]


__all__ = ["ACTIVE", "CANCELLED", "COMPLETED", "FAILED", "INTERRUPTED", "PROCEDURE_PROFILE", "QUEUED", "RUNNING", "STOPPED", "Run", "RunService"]
