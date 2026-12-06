"""Сессия — устойчивый диалоговый контекст с журналом событий; интерфейсы к ней подключаются (ADR-0002, ADR-0003). Сессия — окно в краткосрочный контекст задачи (FR-MEM-001); задача переживает сессии, возврат из любого интерфейса восстанавливает контекст и статус (FR-TASK-006).

Сессия не принадлежит интерфейсу. Контекст — свойство задачи (ADR-0019): сессия — окно в контекст задачи
(или в «свободный» разговор). Сессия фиксирует версии активных фреймворков (I-14).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from chebubryator3000.core.errors import NotFound, ValidationError
from chebubryator3000.core.events import Actor, Event, EventLog
from chebubryator3000.core.identity import Principal
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.policy.model import MODE_DEFAULT, MODE_LEVEL, MODES
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.timeutil import now


@dataclass(slots=True)
class Session:
    id: str
    project_id: str | None
    task_id: str | None
    title: str
    status: str = "active"
    interface: str | None = None
    cwd: str | None = None
    mode: str = MODE_DEFAULT  # plan | automaton | default | auto (уровни автономии — policy.model.MODES)
    frameworks: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "project_id": self.project_id,
            "task_id": self.task_id,
            "title": self.title,
            "status": self.status,
            "interface": self.interface,
            "cwd": self.cwd,
            "mode": self.mode,
            "frameworks": list(self.frameworks),
            "meta": dict(self.meta),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_row(cls, row: Any) -> Session:
        return cls(
            row["id"],
            row["project_id"],
            row["task_id"],
            row["title"],
            row["status"],
            row["interface"],
            row["cwd"],
            row["mode"],
            json.loads(row["frameworks"] or "[]"),
            json.loads(row["meta"] or "{}"),
            row["created_at"],
            row["updated_at"],
        )


class SessionService:
    def __init__(self, db: Database, events: EventLog) -> None:
        self.db = db
        self.events = events

    # --- жизненный цикл ------------------------------------------------------------------------------------------
    def create(
        self,
        *,
        project_id: str | None = None,
        task_id: str | None = None,
        cwd: str | None = None,
        interface: str | None = None,
        title: str = "",
        mode: str = MODE_DEFAULT,
        frameworks: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> Session:
        ts = now()
        session_id = new_id("session")
        if mode not in MODES:
            raise ValidationError(f"Неизвестный режим сессии «{mode}»", details={"allowed": list(MODES)})
        self.db.execute(
            "INSERT INTO sessions (id, project_id, task_id, title, status, interface, cwd, mode, frameworks, meta, created_at, updated_at)"
            " VALUES (?,?,?,?, 'active', ?,?,?,?,?,?,?)",
            (
                session_id,
                project_id,
                task_id,
                title,
                interface,
                cwd,
                mode,
                json.dumps(frameworks or [], ensure_ascii=False),
                json.dumps(meta or {}, ensure_ascii=False),
                ts,
                ts,
            ),
        )
        return self.get(session_id) or Session(session_id, project_id, task_id, title)

    def get(self, session_id: str | None) -> Session | None:
        row = self.db.one("SELECT * FROM sessions WHERE id = ?", (session_id,)) if session_id else None
        return Session.from_row(row) if row else None

    def require(self, session_id: str) -> Session:
        session = self.get(session_id)
        if session is None:
            raise NotFound(f"Сессия {session_id} не найдена")
        return session

    def list(self, *, status: str | None = "active", project_id: str | None = None, limit: int = 50) -> list[Session]:
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return [Session.from_row(r) for r in self.db.query(f"SELECT * FROM sessions{where} ORDER BY updated_at DESC LIMIT ?", [*params, limit])]

    def for_task(self, task_id: str) -> list[Session]:
        return [Session.from_row(r) for r in self.db.query("SELECT * FROM sessions WHERE task_id = ? ORDER BY created_at", (task_id,))]

    # --- изменения --------------------------------------------------------------------------------------------------
    def update(self, session_id: str, **fields: Any) -> Session:
        simple = {"title", "status", "interface", "cwd", "mode", "task_id", "project_id"}
        json_fields = {"frameworks", "meta"}
        sets, params = [], []
        for key, value in fields.items():
            if key in simple:
                sets.append(f"{key} = ?")
                params.append(value)
            elif key in json_fields:
                sets.append(f"{key} = ?")
                params.append(json.dumps(value, ensure_ascii=False))
        if sets:
            sets.append("updated_at = ?")
            params += [now(), session_id]
            self.db.execute(f"UPDATE sessions SET {', '.join(sets)} WHERE id = ?", params)
        return self.require(session_id)

    def attach(self, session_id: str, interface: str) -> Session:
        """Интерфейс подключился к сессии (одно и то же событие показывается во всех каналах)."""
        session = self.require(session_id)
        self.db.execute("UPDATE sessions SET interface = ?, updated_at = ? WHERE id = ?", (interface, now(), session_id))
        return self.require(session_id)

    def set_mode(self, session_id: str, mode: str, *, by: Principal | None = None) -> Session:
        """Сменить режим сессии. Агент понижает автономию свободно, повышает — только человек (FR-ROLE-008, I-09);
        «авто» — человеческая возможность ``raise_autonomy``. Смена режима — событие журнала."""
        if mode not in MODES:
            raise ValidationError(f"Неизвестный режим сессии «{mode}»", details={"allowed": list(MODES)})
        session = self.require(session_id)
        target, current = MODE_LEVEL[mode], MODE_LEVEL.get(session.mode, MODE_LEVEL[MODE_DEFAULT])
        if target > current:
            principal = by or Principal("pr_unknown", "agent", "неизвестный субъект")
            principal.require_human("raise_autonomy")
        if mode != session.mode:
            self.events.append(
                "notice",
                session_id,
                by.actor() if by else Actor("system", "system", "chebubryator3000"),
                {"kind": "mode_changed", "before": session.mode, "after": mode},
            )
        return self.update(session_id, mode=mode)

    def set_task(self, session_id: str, task_id: str | None) -> Session:
        return self.update(session_id, task_id=task_id)

    def pin_frameworks(self, session_id: str, installations: list[dict[str, Any]]) -> Session:
        """Сессия фиксирует версии активных фреймворков; изменение набора — событие журнала (I-14, FR-FW-012).
        Набор сравнивается целиком: другая установка того же фреймворка меняет параметры и правила сессии."""
        before = self.require(session_id)
        self.update(session_id, frameworks=installations)
        if before.frameworks != installations:
            self.events.append(
                "notice",
                session_id,
                Actor("system", "system", "chebubryator3000"),
                {"kind": "frameworks_changed", "before": before.frameworks, "after": installations},
            )
        return self.require(session_id)

    def history(
        self,
        session_id: str,
        *,
        after: int = 0,
        types: tuple[str, ...] | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        """События сессии после ``after`` — для потока интерфейсу и повторного подключения."""
        return self.events.list(session_id, after=after, types=types, limit=limit)

    def close(self, session_id: str) -> Session:
        return self.update(session_id, status="closed")

    def archive_idle(self, older_than: float) -> int:
        """Архивировать давно неактивные сессии, чтобы очередь не шумела (ADR-0004)."""
        cur = self.db.execute("UPDATE sessions SET status = 'archived' WHERE status = 'active' AND updated_at < ?", (older_than,))
        return int(cur.rowcount or 0)
