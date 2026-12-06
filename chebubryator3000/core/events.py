"""Журнал событий: append-only, с типизированными ролями и происхождением (ADR-0003).

Типы (диаграмма «Исполнение и ядро»): сообщение, tool-вызов, результат, решение, гейт, одобрение, компакция, задача;
плюс служебные: ход, взаимодействие, расход, уведомление, передача, хук, память, план, снимок, заметка.

Что видит модель (``ContextView``) — проекция журнала, а не сам журнал: компакция добавляет событие-«надгробие»
и ничего не переписывает. Каждое сообщение несёт роль и происхождение; метки переживают любую компакцию (I-07).
"""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from chebubryator3000.core.telemetry.logs import get_logger
from chebubryator3000.core.timeutil import now

if TYPE_CHECKING:
    from chebubryator3000.core.storage.sqlite import Database

log = get_logger("events")


class EventType(StrEnum):
    MESSAGE = "message"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    DECISION = "decision"
    GATE = "gate"
    APPROVAL = "approval"
    COMPACTION = "compaction"
    TASK = "task"
    RUN = "run"
    INTERACTION = "interaction"
    USAGE = "usage"
    NOTICE = "notice"
    HANDOFF = "handoff"
    HOOK = "hook"
    MEMORY = "memory"
    PLAN = "plan"
    SNAPSHOT = "snapshot"
    NOTIFICATION = "notification"
    OUTBOX = "outbox"
    SCHEDULE = "schedule"
    PLUGIN = "plugin"
    TRIGGER = "trigger"
    EVAL = "eval"
    BLUEPRINT = "blueprint"


@dataclass(frozen=True, slots=True)
class Actor:
    """Субъект события: человек, агент, система, планировщик, хук. Вид субъекта обязателен (FR-ROLE-001, I-13)."""

    kind: str
    id: str
    name: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "id": self.id, "name": self.name}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Actor:
        data = data or {}
        return cls(kind=str(data.get("kind", "system")), id=str(data.get("id", "system")), name=str(data.get("name", "")))

    @property
    def ref(self) -> str:
        return f"{self.kind}:{self.id}"


SYSTEM_ACTOR = Actor("system", "system", "chebubryator3000")
SCHEDULER_ACTOR = Actor("scheduler", "scheduler", "планировщик")
TRIGGER_ACTOR = Actor("trigger", "trigger", "события внешних систем")


@dataclass(slots=True)
class Event:
    seq: int
    session_id: str
    type: str
    actor: Actor
    time: float
    task_id: str | None = None
    run_id: str | None = None
    trace_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "session_id": self.session_id,
            "type": self.type,
            "actor": self.actor.to_dict(),
            "time": self.time,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "payload": self.payload,
        }

    @classmethod
    def from_row(cls, row: Any) -> Event:
        return cls(
            seq=int(row["seq"]),
            session_id=row["session_id"],
            type=row["type"],
            actor=Actor(row["actor_kind"], row["actor_id"], row["actor_name"] or ""),
            time=float(row["ts"]),
            task_id=row["task_id"],
            run_id=row["run_id"],
            trace_id=row["trace_id"],
            payload=json.loads(row["payload"] or "{}"),
        )

    @property
    def payload_key(self) -> str:
        """Подтип события (``payload["kind"]``) — например ``message.user``."""
        kind = self.payload.get("kind")
        return f"{self.type}.{kind}" if kind else self.type


class EventLog:
    """Append-only журнал в SQLite. Изменение и удаление запрещены триггерами на уровне БД (I-06)."""

    def __init__(self, db: Database, bus: EventBus | None = None) -> None:
        self.db = db
        self.bus = bus
        self._observers: list[Callable[[Event], None]] = []

    def observe(self, callback: Callable[[Event], None]) -> None:
        """Наблюдатель журнала — телеметрия ставит метки решений и гейтов в трассе; ошибка наблюдателя журнал не замечает."""
        self._observers.append(callback)

    def append(
        self,
        type_: str | EventType,
        session_id: str,
        actor: Actor,
        payload: dict[str, Any] | None = None,
        *,
        task_id: str | None = None,
        run_id: str | None = None,
        trace_id: str | None = None,
        time: float | None = None,
    ) -> Event:
        """Добавить событие и опубликовать его подписчикам (интерфейсам)."""
        payload = dict(payload or {})
        ts = now() if time is None else time
        cur = self.db.execute(
            "INSERT INTO events (session_id, task_id, run_id, type, actor_kind, actor_id, actor_name, ts, trace_id, payload)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                task_id,
                run_id,
                str(type_),
                actor.kind,
                actor.id,
                actor.name,
                ts,
                trace_id,
                _dumps(payload),
            ),
        )
        seq = int(cur.lastrowid or 0)
        if session_id:
            self.db.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (ts, session_id))
        event = Event(seq, session_id, str(type_), actor, ts, task_id, run_id, trace_id, payload)
        if self.bus is not None:
            self.bus.publish(event)
        for observer in self._observers:
            try:
                observer(event)
            except Exception as exc:  # noqa: BLE001 - журнал не зависит от наблюдателей
                log.warning("Наблюдатель журнала упал", type_=str(type_), error=str(exc))
        return event

    def get(self, seq: int) -> Event | None:
        row = self.db.one("SELECT * FROM events WHERE seq = ?", (seq,))
        return Event.from_row(row) if row else None

    def list(
        self,
        session_id: str,
        *,
        after: int = 0,
        until: int | None = None,
        types: tuple[str, ...] | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        """События сессии после ``after`` (для потока интерфейсам и повторного подключения)."""
        sql = "SELECT * FROM events WHERE session_id = ? AND seq > ?"
        params: list[Any] = [session_id, after]
        if until is not None:
            sql += " AND seq <= ?"
            params.append(until)
        if types:
            sql += f" AND type IN ({','.join('?' * len(types))})"
            params.extend(types)
        sql += " ORDER BY seq"
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        return [Event.from_row(r) for r in self.db.query(sql, params)]

    def for_task(self, task_id: str, *, types: tuple[str, ...] | None = None) -> list[Event]:
        sql = "SELECT * FROM events WHERE task_id = ?"
        params: list[Any] = [task_id]
        if types:
            sql += f" AND type IN ({','.join('?' * len(types))})"
            params.extend(types)
        return [Event.from_row(r) for r in self.db.query(sql + " ORDER BY seq", params)]

    def for_trace(self, trace_id: str) -> list[Event]:
        return [Event.from_row(r) for r in self.db.query("SELECT * FROM events WHERE trace_id = ? ORDER BY seq", (trace_id,))]

    def last_seq(self, session_id: str) -> int:
        row = self.db.one("SELECT MAX(seq) AS s FROM events WHERE session_id = ?", (session_id,))
        return int(row["s"] or 0) if row and row["s"] is not None else 0

    def decisions(self, session_id: str | None = None, task_id: str | None = None) -> list[Event]:
        """События решений — основа для вычисления фактического уровня агентности (I-13, FR-OBS-008)."""
        if task_id:
            return self.for_task(task_id, types=(EventType.DECISION,))
        return self.list(session_id or "", types=(EventType.DECISION,)) if session_id else []


class EventSubscription:
    """Подписка интерфейса на события: очередь с неблокирующим чтением."""

    def __init__(self, queue: asyncio.Queue[Event], filter_fn: Any = None) -> None:
        self.queue = queue
        self.filter_fn = filter_fn
        self.closed = False

    def close(self) -> None:
        self.closed = True


class EventBus:
    """Внутрипроцессная публикация событий: одно событие показывается во всех интерфейсах (I-12)."""

    def __init__(self) -> None:
        self._subs: dict[int, EventSubscription] = {}
        self._counter = itertools.count(1)
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self, filter_fn: Any = None, maxsize: int = 1000) -> EventSubscription:
        sub = EventSubscription(asyncio.Queue(maxsize=maxsize), filter_fn)
        self._subs[next(self._counter)] = sub
        return sub

    def unsubscribe(self, sub: EventSubscription) -> None:
        sub.closed = True
        self._subs = {k: v for k, v in self._subs.items() if v is not sub}

    def publish(self, event: Event) -> None:
        """Доставить событие подписчикам; безопасно из любого потока."""
        loop = self._loop
        for sub in list(self._subs.values()):
            if sub.closed:
                continue
            if sub.filter_fn is not None and not sub.filter_fn(event):
                continue
            if loop is not None:
                try:
                    loop.call_soon_threadsafe(self._offer, sub, event)
                except RuntimeError:
                    pass
            else:
                self._offer(sub, event)

    @staticmethod
    def _offer(sub: EventSubscription, event: Event) -> None:
        try:
            sub.queue.put_nowait(event)
        except asyncio.QueueFull:
            pass  # медленный интерфейс теряет событие; историю он дочитает из журнала


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)
