"""Модель контекста: элемент контекста с типизированной ролью и происхождением (ADR-0019, FR-CTX-006, FR-ROLE-017).

Журнал событий не редактируется: контекст — это проекция журнала. Каждый элемент знает, откуда он (человек, агент,
инструмент, память, сжатие, файл инструкций) и доверенный ли он. Одобрение — это только событие человека; текст
«одобрено» внутри вывода инструмента остаётся недоверенным данным и одобрением не становится.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from chebubryator3000.core.context.tokens import TokenEstimator
from chebubryator3000.core.events import Event

HUMAN = "human"
ASSISTANT = "assistant"
TOOL = "tool"
SUMMARY = "summary"
NOTICE = "notice"
RULE = "rule"
PLAN = "plan"
CRITERIA = "criteria"
INSTRUCTION = "instruction"
SKILL = "skill"
MEMORY = "memory"
HANDOFF = "handoff"
PROGRESS = "progress"
SYSTEM = "system"

PINNED_KINDS: tuple[str, ...] = (RULE, CRITERIA, PLAN, MEMORY)  # дословная реинжекция после суммаризации (FR-CTX-005, FR-MEM-005)

_PROTOCOL_ROLE: dict[str, str] = {
    SYSTEM: "system",
    HUMAN: "user",
    ASSISTANT: "assistant",
    TOOL: "tool",
    SUMMARY: "user",
    NOTICE: "user",
    RULE: "user",
    PLAN: "user",
    CRITERIA: "user",
    INSTRUCTION: "user",
    SKILL: "user",
    MEMORY: "user",
    HANDOFF: "user",
    PROGRESS: "user",
}


@dataclass(slots=True)
class Item:
    kind: str
    text: str
    source: str = "system"  # core | human:<id> | agent | tool:<name> | memory | compaction | file:<path> | framework:<id>@<ver> | profile:<name>
    trusted: bool = True
    seq: int | None = None  # событие журнала, из которого получен элемент
    time: float = 0.0
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] | None = None  # вызовы в сообщении ассистента (формат протокола)
    name: str | None = None
    pinned: bool = False  # дословная реинжекция после компакции (FR-CTX-005)
    tokens: int = 0
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def role(self) -> str:
        return _PROTOCOL_ROLE.get(self.kind, "user")

    def to_openai(self) -> dict[str, Any]:
        message: dict[str, Any] = {"role": self.role, "content": self.text}
        if self.tool_call_id:
            message["tool_call_id"] = self.tool_call_id
        if self.tool_calls:
            message["tool_calls"] = self.tool_calls
        return message

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "source": self.source,
            "trusted": self.trusted,
            "seq": self.seq,
            "tool_call_id": self.tool_call_id,
            "name": self.name,
            "pinned": self.pinned,
            "tokens": self.tokens,
            "text": self.text[:500],
        }


def pinned(kind: str, text: str, source: str) -> Item:
    return Item(kind, text, source=source, trusted=True, pinned=True)


def to_openai(items: list[Item]) -> list[dict[str, Any]]:
    """Сообщения в формате протокола (FR-CORE-002): детерминированный порядок, append-only история (FR-CTX-009)."""
    return [item.to_openai() for item in items if item.text or item.tool_calls]


def items_tokens(items: list[Item], estimator: TokenEstimator | None = None) -> int:
    estimator = estimator or TokenEstimator()
    total = 0
    for item in items:
        if not item.tokens:
            cost = estimator.count(item.text)
            if item.tool_calls:
                cost += estimator.count(json.dumps(item.tool_calls, ensure_ascii=False))
            item.tokens = cost
        total += item.tokens
    return total


# --- проекция журнала в контекст -------------------------------------------------------------------------------


def last_tombstone(events: list[Event]) -> dict[str, Any] | None:
    """Последнее «надгробие» компакции: до какого события история свёрнута и чем она заменена."""
    for event in reversed(events):
        if event.type == "compaction" and event.payload.get("kind") == "tombstone":
            return event.payload
    return None


def is_tombstone(event: Event) -> bool:
    return event.type == "compaction" and bool((event.payload or {}).get("kind") == "tombstone")


def is_rewind(event: Event) -> bool:
    """Метка отката разговора (FR-CORE-030): события после ``until_seq`` до самой метки из контекста убраны."""
    return event.type == "notice" and bool((event.payload or {}).get("kind") == "rewound")


def live_events(events: list[Event]) -> list[Event]:
    """Действующие события журнала: отменённые откатом разговора убраны, надгробия компакции сохранены.
    Журнал не редактируется (I-06) — откат тоже событие, и несколько откатов подряд накладываются корректно:
    каждая метка убирает из действующей истории хвост после своего ``until_seq``."""
    live: list[Event] = []
    floor = 0
    for event in events:
        if is_tombstone(event):
            floor = int(event.payload.get("until_seq") or 0)
            live.append(event)
        elif is_rewind(event):
            cut = max(int(event.payload.get("until_seq") or 0), floor)
            live = [item for item in live if item.seq <= cut or is_tombstone(item)]
        else:
            live.append(event)
    return live


MISSING_RESULT = "Результат не получен: выполнение прервано. Не считайте действие выполненным; сверьтесь с состоянием файлов."


def from_events(events: list[Event]) -> list[Item]:
    """Элементы контекста из событий: после последнего надгробия, с суммаризацией во главе (I-06: журнал не редактируется).

    Надгробие — новое событие, а не правка старых: оно говорит, до какого события история заменена суммаризацией, и
    какие выводы инструментов свёрнуты или обрезаны (``replacements`` — воспроизводится при перезапуске, NFR-004).
    Пары «сообщение ассистента с вызовами → результаты» держатся вместе: один ответ модели — одно сообщение со всеми
    его вызовами, и у каждого вызова есть результат (иначе протокол считает запрос некорректным).
    """
    events = live_events(events)
    tomb = last_tombstone(events)
    until = int(tomb["until_seq"]) if tomb else 0
    replacements: dict[int, str] = {int(k): str(v) for k, v in (tomb or {}).get("replacements", {}).items()}
    items: list[Item] = []
    if tomb and tomb.get("summary"):
        items.append(Item(SUMMARY, str(tomb["summary"]), source="compaction", trusted=False, seq=tomb.get("seq"), time=0.0, meta={"stats": tomb.get("stats", {})}))
    pending_calls: set[str] = set()
    deferred: list[Item] = []  # заметки между сообщением с вызовами и результатами: модель увидит их после результатов
    pending_run: str | None = None
    previous: Event | None = None
    for event in events:
        if event.seq <= until:
            continue
        item = item_from_event(event)
        if item is None:
            continue
        if item.seq in replacements and item.kind == TOOL:
            item.text = replacements.pop(item.seq)
            item.meta["folded"] = True
        if item.kind == ASSISTANT and item.tool_calls:
            last = items[-1] if items else None
            same_reply = last is not None and previous is not None and previous.run_id == event.run_id
            into_text = same_reply and last.kind == ASSISTANT and not last.tool_calls and previous.type == "message"  # текст ответа + его вызовы
            into_batch = same_reply and last.kind == ASSISTANT and bool(last.tool_calls) and previous.type == "tool_call"  # вызовы одного ответа
            if into_text or into_batch:
                last.tool_calls = [*(last.tool_calls or []), *item.tool_calls]
            else:
                items.append(item)
            pending_calls.update(str(call.get("id")) for call in item.tool_calls)
            pending_run = event.run_id
        elif item.kind == TOOL and item.tool_call_id and item.tool_call_id not in pending_calls:
            continue  # результат без родительского вызова (после ручной правки журнала) — не восстанавливается
        elif pending_calls and item.kind != TOOL and event.run_id == pending_run:
            # Между вызовом и его результатом (одобрение человека, ответ на вопрос) модель не должна видеть постороннего
            # сообщения: иначе результат идёт «висячим» и модель его не читает — перезванивает инструмент вслепую.
            deferred.append(item)
            continue
        else:
            items.append(item)
            if item.kind == TOOL and item.tool_call_id:
                pending_calls.discard(item.tool_call_id)
                if not pending_calls and deferred:
                    items.extend(deferred)
                    deferred = []
        previous = event
    items.extend(deferred)
    _close_dangling(items)
    return items


def _close_dangling(items: list[Item]) -> None:
    """Вызовы без результата (ход оборвался) закрываются явной заглушкой на своём месте — сразу за сообщением с
    вызовами, а не в конце истории (NFR-004): когда разговор после обрыва пошёл дальше, запрос обязан заканчиваться
    последним сообщением человека, иначе модель отвечает на устаревший вызов инструмента. Обрывов может быть несколько
    — закрывается каждый."""
    for index in range(len(items) - 1, -1, -1):
        item = items[index]
        if item.kind != ASSISTANT or not item.tool_calls:
            continue
        answered = {later.tool_call_id for later in items[index + 1 :] if later.kind == TOOL}
        stubs = [Item(TOOL, MISSING_RESULT, source="system", trusted=True, tool_call_id=str(call.get("id") or ""), name=str((call.get("function") or {}).get("name") or "")) for call in item.tool_calls if str(call.get("id") or "") and str(call.get("id") or "") not in answered]
        items[index + 1 : index + 1] = stubs


def item_from_event(event: Event) -> Item | None:
    payload = event.payload or {}
    kind = str(payload.get("kind") or "")
    trusted_actor = event.actor.kind in ("human", "system")
    base = {"seq": event.seq, "time": event.time}
    if event.type == "message":
        if kind in ("human", "user"):
            return Item(HUMAN, str(payload.get("text") or ""), source=f"human:{event.actor.id}", trusted=True, **base)
        if kind == "interaction_answer":
            # Ответ человека на вопрос (или значение по таймауту — от системного субъекта): текст лежит в ``content``
            return Item(HUMAN, str(payload.get("text") or payload.get("content") or ""), source=f"human:{event.actor.id}", trusted=True, name=str(payload.get("header") or "") or None, **base)
        if kind == "assistant":
            return Item(ASSISTANT, str(payload.get("text") or ""), source="agent", trusted=False, meta={"alias": payload.get("alias")}, **base)
        if kind == "notice" and trusted_actor:
            return Item(NOTICE, str(payload.get("text") or ""), source="system", trusted=True, **base)
        if kind in ("memory_recall", "handoff", "progress"):
            item_kind = {"memory_recall": MEMORY, "handoff": HANDOFF, "progress": PROGRESS}[kind]
            return Item(item_kind, str(payload.get("text") or ""), source=str(payload.get("source") or kind), trusted=False, **base)
        if kind == "skill":
            return Item(SKILL, str(payload.get("text") or ""), source=str(payload.get("source") or "skill"), trusted=bool(payload.get("trusted")), name=payload.get("name"), **base)
        if kind == "instruction":
            return Item(INSTRUCTION, str(payload.get("text") or ""), source=str(payload.get("source") or "file"), trusted=bool(payload.get("trusted")), **base)
        return None
    if event.type == "tool_call":
        # Один ответ модели — одно событие со всеми вызовами; одиночный вызов записывается как {"id", "name", "args"}
        calls = payload.get("calls")
        batch = calls if isinstance(calls, list) else [{"id": payload.get("id"), "name": payload.get("name"), "args": payload.get("args")}]
        return Item(
            ASSISTANT,
            "",
            source="agent",
            trusted=False,
            tool_calls=[{"id": str(call.get("id") or ""), "type": "function", "function": {"name": str(call.get("name") or ""), "arguments": json.dumps(call.get("args") or {}, ensure_ascii=False)}} for call in batch],
            meta={"decision": payload.get("decision")},
            **base,
        )
    if event.type == "tool_result":
        return Item(
            TOOL,
            str(payload.get("text") or ""),
            source=f"tool:{payload.get('name')}",
            trusted=bool(payload.get("trusted")),
            tool_call_id=str(payload.get("id") or "") or None,
            name=str(payload.get("name") or "") or None,
            meta={"ok": payload.get("ok"), "duration_ms": payload.get("duration_ms")},
            **base,
        )
    if event.type == "approval" and trusted_actor:
        return Item(NOTICE, str(payload.get("text") or ""), source=f"human:{event.actor.id}", trusted=True, meta={"action_hash": payload.get("action_hash")}, **base)
    if event.type == "plan":
        return Item(PLAN, str(payload.get("text") or ""), source="system", trusted=True, **base)
    return None


__all__ = [
    "ASSISTANT",
    "CRITERIA",
    "HUMAN",
    "HANDOFF",
    "INSTRUCTION",
    "Item",
    "MEMORY",
    "NOTICE",
    "PINNED_KINDS",
    "PLAN",
    "PROGRESS",
    "RULE",
    "SKILL",
    "SUMMARY",
    "SYSTEM",
    "TOOL",
    "from_events",
    "item_from_event",
    "is_rewind",
    "is_tombstone",
    "items_tokens",
    "last_tombstone",
    "live_events",
    "pinned",
    "to_openai",
]
