"""Аудит безопасности: субъект, действие, одобрения, изменения политик и фреймворков (FR-OBS-006).

Append-only на уровне БД (триггеры). Удаление — только владельцем и с записью о удалении (``purge``).
Любое одобрение находит своего автора-человека (``approvals_for``).
"""

from __future__ import annotations

import json
from typing import Any

from chebubryator3000.core.events import Actor
from chebubryator3000.core.identity import Principal
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.timeutil import now


class AuditLog:
    def __init__(self, db: Database) -> None:
        self.db = db

    def record(self, action: str, *, actor: Actor, object: str = "", detail: dict[str, Any] | None = None, trace_id: str | None = None) -> int:
        """Записать событие аудита; возвращает ``seq``."""
        cur = self.db.execute(
            "INSERT INTO audit (ts, actor_kind, actor_id, action, object, detail, trace_id) VALUES (?,?,?,?,?,?,?)",
            (now(), actor.kind, actor.id, action, object, json.dumps(detail or {}, ensure_ascii=False), trace_id),
        )
        return int(cur.lastrowid or 0)

    def find(
        self,
        *,
        action: str | None = None,
        actor_id: str | None = None,
        object: str | None = None,
        since: float | None = None,
        until: float | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        if action:
            clauses.append("action = ?")
            params.append(action)
        if actor_id:
            clauses.append("actor_id = ?")
            params.append(actor_id)
        if object:
            clauses.append("object = ?")
            params.append(object)
        if since is not None:
            clauses.append("ts >= ?")
            params.append(since)
        if until is not None:
            clauses.append("ts <= ?")
            params.append(until)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.query(f"SELECT * FROM audit{where} ORDER BY seq DESC LIMIT ?", [*params, limit])
        return [
            {**{k: r[k] for k in r.keys()}, "detail": json.loads(r["detail"] or "{}"), "actor": {"kind": r["actor_kind"], "id": r["actor_id"]}}
            for r in rows
        ]

    def approvals_for(self, action_hash: str) -> list[dict[str, Any]]:
        """Кто из людей одобрил действие с этим хэшем аргументов (FR-OBS-006, I-05)."""
        return [r for r in self.find(action="approval.granted", limit=5000) if r["detail"].get("action_hash") == action_hash]

    def count(self) -> int:
        return int(self.db.scalar("SELECT COUNT(*) FROM audit", default=0) or 0)

    def purge(self, before: float, actor: Principal) -> dict[str, Any]:
        """Удалить аудит до даты: только владелец (FR-ROLE-002 ``delete_audit``); о удалении остаётся запись."""
        actor.require_human("delete_audit")
        with self.db.transaction() as conn:
            rows = conn.execute("SELECT COUNT(*) FROM audit WHERE ts < ?", (before,)).fetchone()[0]
            conn.execute("DROP TRIGGER IF EXISTS audit_no_delete")
            conn.execute("DELETE FROM audit WHERE ts < ?", (before,))
            conn.execute(
                "CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit"
                " BEGIN SELECT RAISE(ABORT, 'audit: append-only (FR-OBS-006)'); END"
            )
        self.record(
            "audit.purged",
            actor=actor.actor(),
            detail={"before": before, "deleted": int(rows)},
        )
        return {"deleted": int(rows), "before": before}
