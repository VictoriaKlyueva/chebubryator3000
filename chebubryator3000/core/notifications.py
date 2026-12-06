"""Асинхронные уведомления без активной сессии (FR-UI-006): напоминания, завершение задачи, запрос на ревью.

Уведомление хранится в ядре и публикуется в ленту всех интерфейсов (веб, CLI); внешние каналы — Telegram, e-mail, Matrix —
получают его службой ``ChannelDelivery`` (FR-UI-009). Для напоминаний есть подтверждение получения (FR-AST-002).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from chebubryator3000.core.errors import HumanOnly
from chebubryator3000.core.events import Actor, EventLog
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.timeutil import now


@dataclass(slots=True)
class Notification:
    id: str
    kind: str
    text: str
    session_id: str | None = None
    task_id: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    delivered_to: list[str] = field(default_factory=list)
    ack: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    read_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__slots__}  # type: ignore[attr-defined]


class NotificationService:
    KINDS: tuple[str, ...] = (
        "reminder",
        "task_done",
        "task_assigned",
        "task_comment",
        "task_needs_human",
        "review_requested",
        "approval_requested",
        "question_asked",
        "budget_warning",
        "framework",
        "info",
    )

    def __init__(self, db: Database, events: EventLog | None = None) -> None:
        self.db = db
        self.events = events
        self.mirror: list[str] = []  # внешние каналы, куда уходит каждое уведомление (notifications.channels; FR-UI-009)

    def notify(
        self,
        kind: str,
        text: str,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        data: dict[str, Any] | None = None,
        deliver_to: list[str] | None = None,
    ) -> Notification:
        """Создать уведомление и опубликовать его в ленту (доставка при закрытом CLI)."""
        targets = list(dict.fromkeys([*(deliver_to or []), *self.mirror]))
        nid = new_id("notification")
        ts = now()
        self.db.execute(
            "INSERT INTO notifications (id, kind, text, session_id, task_id, data, delivered_to, ack, created_at) VALUES (?,?,?,?,?,?,?,'{}',?)",
            (nid, kind, text, session_id, task_id, json.dumps(data or {}, ensure_ascii=False), json.dumps(targets, ensure_ascii=False), ts),
        )
        if self.events is not None:
            self.events.append(
                "notification",
                session_id or "",
                Actor("system", "system", "chebubryator3000"),
                {"kind": kind, "notification_id": nid, "text": text, "task_id": task_id, "data": data or {}, "deliver_to": targets},
                task_id=task_id,
            )
        return self.get(nid) or Notification(nid, kind, text)

    def get(self, nid: str) -> Notification | None:
        row = self.db.one("SELECT * FROM notifications WHERE id = ?", (nid,)) if nid else None
        return _notification(row) if row else None

    def list(self, *, unread: bool | None = None, kind: str | None = None, limit: int = 50) -> list[Notification]:
        clauses, params = [], []
        if unread is True:
            clauses.append("read_at IS NULL")
        elif unread is False:
            clauses.append("read_at IS NOT NULL")
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return [_notification(r) for r in self.db.query(f"SELECT * FROM notifications{where} ORDER BY created_at DESC, rowid DESC LIMIT ?", [*params, limit])]

    def mark_read(self, ids: list[str] | None = None) -> int:
        if ids:
            marks = ",".join("?" * len(ids))
            cur = self.db.execute(f"UPDATE notifications SET read_at = ? WHERE read_at IS NULL AND id IN ({marks})", [now(), *ids])
        else:
            cur = self.db.execute("UPDATE notifications SET read_at = ? WHERE read_at IS NULL", (now(),))
        return int(cur.rowcount or 0)

    def mark_delivered(self, nid: str, channel: str) -> None:
        found = self.get(nid)
        if not found:
            return
        channels = list(dict.fromkeys([*found.delivered_to, channel]))
        self.db.execute("UPDATE notifications SET delivered_to = ? WHERE id = ?", (json.dumps(channels, ensure_ascii=False), nid))

    def ack(self, nid: str, by: Actor, channel: str = "") -> Notification:
        """Подтверждение получения напоминания — с атрибуцией; даёт только человек (агент не подтверждает за владельца)."""
        if by.kind != "human":
            raise HumanOnly("Подтверждение получения напоминания даёт только человек", code="policy.human-only")
        found = self.get(nid)
        if not found:
            return Notification(nid, "info", "")
        ack = {**found.ack, "by": by.to_dict(), "at": now(), "channel": channel}
        self.db.execute("UPDATE notifications SET ack = ?, read_at = COALESCE(read_at, ?) WHERE id = ?", (json.dumps(ack, ensure_ascii=False), now(), nid))
        return self.get(nid) or found


def _notification(row: Any) -> Notification:
    return Notification(
        row["id"],
        row["kind"],
        row["text"],
        row["session_id"],
        row["task_id"],
        json.loads(row["data"] or "{}"),
        json.loads(row["delivered_to"] or "[]"),
        json.loads(row["ack"] or "{}"),
        row["created_at"],
        row["read_at"],
    )
