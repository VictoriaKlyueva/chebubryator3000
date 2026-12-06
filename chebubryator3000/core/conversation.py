"""Откат и ветвление разговора (FR-CORE-030): журнал не редактируется (I-06), поэтому откат — тоже событие.

Ход — сообщение человека и всё, что за ним последовало до следующего сообщения человека. ``rewind`` убирает из
действующего контекста последние N ходов: в журнал добавляется метка «разговор откачен» с границей, и контекст
собирается без хвоста за ней; прежние события остаются в журнале на месте. Файлы не трогаются: к метке прилагаются
снимок рабочей области перед первым из отменённых ходов и список изменённых путей — вернуть файлы человек может
отдельно, когда увидит список. ``branch`` создаёт новую сессию с копией действующей истории до точки ветвления;
``retry`` откатывает последний ход и повторяет его запрос. Все три — действия человека: агент не переписывает
собственный контекст.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from chebubryator3000.core.agent import RunRequest, RunResult
from chebubryator3000.core.context.items import is_tombstone, last_tombstone, live_events
from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.events import SYSTEM_ACTOR, Actor, Event
from chebubryator3000.core.sessions import Session

PROMPTS = ("human", "user")
COPY_TYPES = ("message", "tool_call", "tool_result", "approval", "plan")
WRITES = ("fs_write", "fs_edit", "fs_patch")
HUMANS = ("human", "system")


class ConversationError(Chebubryator3000Error):
    """Разговор не откатывается и не ветвится: идёт ход, ходов меньше, чем просят, или просит не человек."""

    code = "conversation.error"


@dataclass(slots=True)
class Turn:
    index: int  # номер с начала действующей истории
    seq: int  # событие с сообщением человека
    text: str
    runs: list[str]
    last_seq: int

    def to_dict(self) -> dict[str, Any]:
        return {"index": self.index, "seq": self.seq, "text": self.text, "runs": list(self.runs), "last_seq": self.last_seq}


class ConversationService:
    def __init__(self, core: Any) -> None:
        self.core = core

    # --- история и ходы ---------------------------------------------------------------------------------------------------
    def events(self, session_id: str) -> list[Event]:
        """Действующие события сессии — без отменённых откатами и до последнего надгробия компакции."""
        return live_events(self.core.events.list(session_id))

    def turns(self, session_id: str) -> list[Turn]:
        """Ходы действующей истории. Ход начинается с события «ход начат» того хода, что несёт сообщение человека
        (оно идёт раньше сообщения), и кончается перед началом следующего хода."""
        events = self.events(session_id)
        until = int((last_tombstone(events) or {}).get("until_seq") or 0)
        started = {event.run_id: event.seq for event in events if event.type == "run" and event.payload.get("kind") == "started" and event.run_id}
        prompts = [event for event in events if event.seq > until and event.type == "message" and event.payload.get("kind") in PROMPTS]
        found: list[Turn] = []
        for index, prompt in enumerate(prompts):
            begin = started.get(prompt.run_id or "", prompt.seq)
            if index and begin <= prompts[index - 1].seq:
                begin = prompt.seq  # начало хода не заходит в предыдущий ход
            following = prompts[index + 1] if index + 1 < len(prompts) else None
            end = started.get(following.run_id or "", following.seq) if following is not None else events[-1].seq + 1
            span = [event for event in events if begin <= event.seq < end]
            runs: list[str] = []
            for event in span:
                if event.run_id and event.run_id not in runs:
                    runs.append(event.run_id)
            found.append(Turn(index + 1, begin, str(prompt.payload.get("text") or "")[:200], runs, span[-1].seq if span else begin))
        return found

    def _idle(self, session_id: str) -> Session:
        """Откат и ветвление — между ходами: посреди хода контекст собирается заново на каждом шаге."""
        session = self.core.sessions.require(session_id)
        if self.core.loop is not None and self.core.loop.is_running(session_id):
            raise ConversationError("В этой сессии идёт ход: дождитесь конца или остановите ход", code="conversation.busy")
        return session

    @staticmethod
    def _human(by: Actor) -> None:
        if by.kind not in HUMANS:
            raise ConversationError("Откат и ветвление разговора — действия человека; агент не переписывает свой контекст", code="policy.human-only")

    # --- откат ------------------------------------------------------------------------------------------------------------
    def rewind(self, session_id: str, turns: int = 1, *, by: Actor) -> dict[str, Any]:
        """Убрать из разговора последние ``turns`` ходов. Журнал цел: в него добавляется метка с границей; файлы на диске
        не меняются — возвращаются снимок до первого отменённого хода и изменённые за них пути."""
        self._human(by)
        session = self._idle(session_id)
        found = self.turns(session_id)
        if turns < 1 or turns > len(found):
            raise ConversationError(f"Откатить можно от 1 до {len(found)} ходов, а просят {turns}", code="conversation.range", details={"turns": len(found)})
        dropped_turns = found[len(found) - turns :]
        cut = dropped_turns[0].seq - 1
        dropped = [event for event in self.events(session_id) if event.seq > cut]
        runs = [run_id for turn in dropped_turns for run_id in turn.runs]
        snapshot = self._snapshot_before(runs)
        changed = self._changed_files(runs, dropped)
        marker = self.core.events.append("notice", session.id, by, {"kind": "rewound", "until_seq": cut, "turns": turns, "dropped_events": len(dropped), "dropped_prompts": [turn.text for turn in dropped_turns], "snapshot": snapshot, "changed_files": changed}, task_id=session.task_id)
        self.core.audit.record("conversation.rewound", actor=by, object=session.id, detail={"turns": turns, "until_seq": cut, "snapshot": snapshot})
        return {"session_id": session.id, "cut_seq": cut, "turns": turns, "prompts": [turn.text for turn in dropped_turns], "events": len(dropped), "snapshot": snapshot, "changed_files": changed, "marker_seq": marker.seq}

    def _snapshot_before(self, runs: list[str]) -> str:
        """Снимок перед самым ранним из ходов — состояние файлов до первого отменённого хода."""
        if self.core.workspace is None or not runs:
            return ""
        candidates = [record for record in self.core.workspace.list() if record.run_id in runs and record.label == "turn"]
        return min(candidates, key=lambda record: record.created_at).id if candidates else ""

    def _changed_files(self, runs: list[str], events: list[Event]) -> list[str]:
        """Пути, изменённые за отменяемые ходы: из журнала исполнения (команды) и из вызовов инструментов записи."""
        names: set[str] = set()
        if runs:
            marks = ",".join("?" * len(runs))
            for row in self.core.db.query(f"SELECT changed_files FROM exec_log WHERE run_id IN ({marks})", runs):
                names.update(str(name) for name in json.loads(row["changed_files"] or "[]"))
        for event in events:
            if event.type != "tool_call":
                continue
            calls = event.payload.get("calls") if isinstance(event.payload.get("calls"), list) else [event.payload]
            names.update(str((call.get("args") or {}).get("path") or "") for call in calls if call.get("name") in WRITES)
        return sorted(name for name in names if name)

    async def restore(self, session_id: str, snapshot_id: str, *, by: Actor) -> dict[str, Any]:
        """Вернуть файлы рабочей области к снимку, найденному откатом (действие человека: правки после снимка,
        в том числе человеческие, будут убраны — поэтому откат их не трогает сам)."""
        self._human(by)
        session = self._idle(session_id)
        record = await self.core.workspace.restore(snapshot_id)
        files = int(record.meta.get("files") or 0)
        self.core.events.append("notice", session.id, by, {"kind": "files_restored", "snapshot": snapshot_id, "files": files}, task_id=session.task_id)
        self.core.audit.record("conversation.files_restored", actor=by, object=session.id, detail={"snapshot": snapshot_id})
        return {"snapshot": record.id, "adapter": record.adapter, "root": record.root, "files": files}

    async def retry(self, session_id: str, *, by: Actor, interface: str | None = None) -> RunResult:
        """Откатить последний ход и повторить его запрос — «ответь заново»."""
        self._human(by)
        outcome = self.rewind(session_id, 1, by=by)
        session = self.core.sessions.require(session_id)
        return await self.core.loop.run(RunRequest(session_id=session.id, text=outcome["prompts"][-1], actor=by, interface=interface or session.interface))

    # --- ветвление --------------------------------------------------------------------------------------------------------
    def branch(self, session_id: str, turns: int = 0, *, title: str = "", by: Actor) -> Session:
        """Новая сессия — ветка разговора: копия действующей истории без последних ``turns`` ходов (0 — целиком).
        Журнал родителя не меняется; копии сохраняют авторов, время и ссылки на исходные ходы."""
        self._human(by)
        parent = self._idle(session_id)
        found = self.turns(session_id)
        if turns < 0 or turns >= len(found):
            raise ConversationError(f"Ветка без последних {turns} ходов была бы пуста: в разговоре {len(found)} ходов", code="conversation.range", details={"turns": len(found)})
        events = self.events(session_id)
        if turns:
            events = [event for event in events if event.seq <= found[len(found) - turns].seq - 1]
        session = self.core.sessions.create(project_id=parent.project_id, task_id=parent.task_id, cwd=parent.cwd, interface=parent.interface, title=title or f"Ветка: {parent.title}", mode=parent.mode, frameworks=parent.frameworks, meta={"branched_from": {"session": parent.id, "at_seq": events[-1].seq if events else 0, "turns": turns, "by": by.to_dict()}})
        until = int((last_tombstone(events) or {}).get("until_seq") or 0)
        copied: dict[str, int] = {}
        summary, stats, replacements = "", {}, {}
        with self.core.db.transaction():
            for event in events:
                if is_tombstone(event):  # свёрнутая часть родителя переносится тем же текстом; замены — с новыми номерами
                    summary, stats = str(event.payload.get("summary") or ""), dict(event.payload.get("stats") or {})
                    replacements = {str(seq): text for seq, text in (event.payload.get("replacements") or {}).items()}
                    continue
                if event.seq <= until or event.type not in COPY_TYPES:
                    continue
                copy = self.core.events.append(event.type, session.id, Actor(event.actor.kind, event.actor.id, event.actor.name), event.payload, task_id=event.task_id, run_id=event.run_id, trace_id=event.trace_id, time=event.time)
                copied[str(event.seq)] = copy.seq
            if summary or replacements:
                self.core.events.append("compaction", session.id, SYSTEM_ACTOR, {"kind": "tombstone", "until_seq": 0, "summary": summary, "replacements": {str(copied[seq]): text for seq, text in replacements.items() if seq in copied}, "stats": {**stats, "branched_from": parent.id}}, task_id=parent.task_id)
        self.core.events.append("notice", session.id, by, {"kind": "branched", "from": parent.id, "at_seq": events[-1].seq if events else 0, "turns": turns, "copied": len(copied)}, task_id=parent.task_id)
        self.core.audit.record("conversation.branched", actor=by, object=session.id, detail={"from": parent.id, "at_seq": events[-1].seq if events else 0, "turns": turns})
        return self.core.sessions.require(session.id)


__all__ = ["COPY_TYPES", "HUMANS", "PROMPTS", "WRITES", "ConversationError", "ConversationService", "Turn"]
