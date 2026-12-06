"""Ожидающие запросы к человеку: вопросы, одобрения, чек-листы, ревью (FR-CORE-011, FR-UI-005, FR-UI-013, I-12).

Запрос создаётся в ядре, публикуется во все интерфейсы и отвечается из любого канала. Срок ожидания и действие
по умолчанию задаются. Одобрение привязано к конкретному действию (хэшу аргументов) и субъекту-человеку;
агент не может одобрить действие от имени человека (I-05). «Разрешить на сессию» — грант сессии.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from chebubryator3000.core.errors import HumanOnly, NotFound
from chebubryator3000.core.events import Actor, EventLog, SCHEDULER_ACTOR, SYSTEM_ACTOR
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.telemetry.audit import AuditLog
from chebubryator3000.core.timeutil import now

log = get_logger("interactions")

DEFAULT_QUESTION_TIMEOUT = 300.0
DEFAULT_APPROVAL_TIMEOUT = 600.0


@dataclass(slots=True)
class Question:
    """1–4 вопроса с 2–4 вариантами и/или свободным ответом, таймаутом и значением по умолчанию (FR-CORE-011)."""

    header: str
    question: str
    options: list[str] | None = None
    free_text: bool = False
    default: str | None = None

    def validate(self) -> None:
        if not self.question.strip():
            raise ValueError("Вопрос не может быть пустым")
        if self.options is not None:
            if not 2 <= len(self.options) <= 4:
                raise ValueError(f"В вопросе «{self.header}» должно быть 2–4 варианта, а не {len(self.options)}")
            if len(set(self.options)) != len(self.options):
                raise ValueError(f"В вопросе «{self.header}» варианты повторяются")
        elif not self.free_text:
            raise ValueError(f"В вопросе «{self.header}» нужны варианты или разрешение свободного ответа")

    def to_dict(self) -> dict[str, Any]:
        return {"header": self.header, "question": self.question, "options": self.options, "free_text": self.free_text, "default": self.default}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Question:
        options = data.get("options")
        return cls(str(data.get("header", "")), str(data.get("question", "")), list(options) if options else None, bool(data.get("free_text", False)), data.get("default"))


@dataclass(slots=True)
class Interaction:
    id: str
    type: str  # question | approval | checklist | review
    title: str
    payload: dict[str, Any]
    state: str = "pending"  # pending | answered | expired | cancelled
    session_id: str | None = None
    task_id: str | None = None
    run_id: str | None = None
    action_hash: str | None = None
    created_at: float = 0.0
    timeout_at: float | None = None
    answered_at: float | None = None
    answered_by: Actor | None = None
    answer: dict[str, Any] = field(default_factory=dict)
    interface: str | None = None

    @property
    def expired_by_timeout(self) -> bool:
        return self.timeout_at is not None and self.timeout_at <= now()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "title": self.title,
            "payload": self.payload,
            "state": self.state,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "action_hash": self.action_hash,
            "created_at": self.created_at,
            "timeout_at": self.timeout_at,
            "answered_at": self.answered_at,
            "answered_by": self.answered_by.to_dict() if self.answered_by else None,
            "answer": self.answer,
            "interface": self.interface,
        }


class SessionGrants:
    """«Разрешить на сессию»: решение человека запоминается для инструмента (и образца аргументов)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def add(self, session_id: str, tool: str, matcher: str, *, granted_by: Actor, action_hash: str | None = None, ttl_s: float | None = None) -> str:
        grant_id = new_id("grant")
        self.db.execute(
            "INSERT INTO session_grants (id, session_id, tool, matcher, action_hash, granted_by_kind, granted_by_id, created_at, expires_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (grant_id, session_id, tool, matcher, action_hash, granted_by.kind, granted_by.id, now(), now() + ttl_s if ttl_s else None),
        )
        return grant_id

    def matches(self, session_id: str, tool: str, matcher: str) -> Actor | None:
        """Кто выдал подходящий грант (или ``None``); грант не переносится на другой инструмент или действие."""
        row = self.db.one(
            "SELECT * FROM session_grants WHERE session_id = ? AND tool = ? AND (matcher = ? OR matcher = '*')"
            " AND (expires_at IS NULL OR expires_at > ?) ORDER BY created_at DESC LIMIT 1",
            (session_id, tool, matcher, now()),
        )
        if row is None:
            return None
        return Actor(row["granted_by_kind"], row["granted_by_id"])

    def clear(self, session_id: str) -> int:
        cur = self.db.execute("DELETE FROM session_grants WHERE session_id = ?", (session_id,))
        return int(cur.rowcount or 0)

    def list(self, session_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.query("SELECT * FROM session_grants WHERE session_id = ? ORDER BY created_at", (session_id,))]


class InteractionService:
    def __init__(self, db: Database, events: EventLog, audit: AuditLog | None = None) -> None:
        self.db = db
        self.events = events
        self.audit = audit or AuditLog(db)
        self.grants = SessionGrants(db)
        self._waiters: dict[str, asyncio.Future[Interaction]] = {}

    # --- вопросы -------------------------------------------------------------------------------------------------
    async def ask_question(
        self,
        session_id: str,
        *,
        questions: list[Question],
        run_id: str | None = None,
        task_id: str | None = None,
        actor: Actor,
        title: str = "Вопрос пользователю",
        timeout_s: float | None = DEFAULT_QUESTION_TIMEOUT,
        interface: str | None = None,
    ) -> list[dict[str, Any]]:
        """Ход приостанавливается до ответа; по таймауту применяются значения по умолчанию."""
        if not 1 <= len(questions) <= 4:
            raise ValueError("Инструмент «Вопрос пользователю»: от 1 до 4 вопросов")
        for question in questions:
            question.validate()
        payload = {"questions": [q.to_dict() for q in questions], "timeout_s": timeout_s}
        interaction = await self._request("question", title, payload, session_id, run_id, task_id, actor, interface, timeout_s)
        answers = interaction.answer.get("answers") or []
        resolved: list[dict[str, Any]] = []
        for index, question in enumerate(questions):
            raw = answers[index] if index < len(answers) else None
            if isinstance(raw, dict):
                resolved.append(raw)
            else:
                resolved.append({"header": question.header, "text": "" if raw is None else str(raw)})
        self.events.append(
            "message",
            session_id,
            interaction.answered_by or SYSTEM_ACTOR,
            {
                "kind": "interaction_answer",
                "role": "user",
                "origin": "human" if (interaction.answered_by and interaction.answered_by.kind == "human") else "system",
                "interaction_id": interaction.id,
                "content": _format_answers(questions, resolved, interaction.state),
            },
            task_id=task_id,
            run_id=run_id,
        )
        return resolved

    # --- одобрения -----------------------------------------------------------------------------------------------
    @staticmethod
    def approval_payload(*, action: dict[str, Any], reason: str, risk: dict[str, Any] | None = None, allow_session: bool = True, timeout_s: float | None = DEFAULT_APPROVAL_TIMEOUT) -> tuple[dict[str, Any], str]:
        """Тело запроса и хэш действия: одобрение привязано к конкретному действию и субъекту (FR-ROLE-007)."""
        return {"action": action, "reason": reason, "risk": risk or {}, "allow_session": allow_session, "timeout_s": timeout_s}, stable_hash(action)

    def finish_approval(self, interaction: Interaction, *, action: dict[str, Any], session_id: str, run_id: str | None = None, task_id: str | None = None, allow_session: bool = True) -> dict[str, Any]:
        """Разобрать ответ на одобрение: аудит, разрешение «на сессию»; таймаут = отказ."""
        action_hash = stable_hash(action)
        decision = str(interaction.answer.get("decision") or "deny")
        if interaction.state == "expired":
            decision = "deny"
        by = interaction.answered_by or SYSTEM_ACTOR
        result = {"decision": decision, "comment": str(interaction.answer.get("comment") or ""), "by": by.to_dict(), "interaction_id": interaction.id}
        if result["decision"] in ("allow", "allow_session"):
            self.audit.record(
                "approval.granted",
                actor=by,
                object=str(action.get("tool", "")),
                detail={"action_hash": action_hash, "interaction_id": interaction.id, "run_id": run_id, "task_id": task_id, "comment": result["comment"]},
            )
            if result["decision"] == "allow_session" and allow_session:
                self.grants.add(session_id, str(action.get("tool", "")), grant_matcher(action), granted_by=by, action_hash=action_hash)
        else:
            self.audit.record(
                "approval.denied",
                actor=by,
                object=str(action.get("tool", "")),
                detail={"action_hash": action_hash, "interaction_id": interaction.id, "comment": result["comment"]},
            )
        return result

    async def request_approval(
        self,
        session_id: str,
        *,
        action: dict[str, Any],
        reason: str,
        run_id: str | None = None,
        task_id: str | None = None,
        actor: Actor,
        title: str = "Нужно одобрение",
        risk: dict[str, Any] | None = None,
        timeout_s: float | None = DEFAULT_APPROVAL_TIMEOUT,
        allow_session: bool = True,
        interface: str | None = None,
    ) -> dict[str, Any]:
        """Одобрение действия: ``{"decision": allow | allow_session | deny, "comment": …, "by": …}``; таймаут = отказ."""
        payload, action_hash = self.approval_payload(action=action, reason=reason, risk=risk, allow_session=allow_session, timeout_s=timeout_s)
        interaction = await self._request("approval", title, payload, session_id, run_id, task_id, actor, interface, timeout_s, action_hash=action_hash)
        return self.finish_approval(interaction, action=action, session_id=session_id, run_id=run_id, task_id=task_id, allow_session=allow_session)

    # --- чек-листы и ревью ---------------------------------------------------------------------------------------
    async def request_checklist(
        self,
        session_id: str,
        *,
        items: list[dict[str, Any]],
        run_id: str | None = None,
        task_id: str | None = None,
        actor: Actor,
        title: str = "Ручная проверка по чек-листу",
        artifacts: list[str] | None = None,
        role: str | None = None,
        timeout_s: float | None = None,
        interface: str | None = None,
    ) -> dict[str, Any]:
        """Гейт ``checklist``: пункты с обязательностью, комментарий проверяющего, атрибуция (ADR-0018, FR-FW-019)."""
        payload = {"items": [{"id": i, "text": it.get("text", ""), "required": bool(it.get("required", True))} for i, it in enumerate(items)], "artifacts": artifacts or [], "role": role}
        interaction = await self._request("checklist", title, payload, session_id, run_id, task_id, actor, interface, timeout_s, human_only=True)
        return self._checklist_result(interaction, payload["items"])

    async def request_review(
        self,
        session_id: str,
        *,
        artifact: str,
        run_id: str | None = None,
        task_id: str | None = None,
        actor: Actor,
        title: str = "Ревью артефакта",
        diff_ref: str = "",
        role: str | None = None,
        timeout_s: float | None = None,
        interface: str | None = None,
    ) -> dict[str, Any]:
        """HITL-ревью артефакта: одобрить / отклонить с комментарием."""
        payload = {"artifact": artifact, "diff_ref": diff_ref, "role": role}
        interaction = await self._request("review", title, payload, session_id, run_id, task_id, actor, interface, timeout_s, human_only=True)
        decision = str(interaction.answer.get("decision") or "reject")
        return {"decision": decision, "comment": str(interaction.answer.get("comment") or ""), "by": (interaction.answered_by or SYSTEM_ACTOR).to_dict(), "interaction_id": interaction.id}

    def _checklist_result(self, interaction: Interaction, items: list[dict[str, Any]]) -> dict[str, Any]:
        marks = {int(m.get("id", -1)): bool(m.get("checked")) for m in interaction.answer.get("items") or []}
        missing = [it["id"] for it in items if it["required"] and not marks.get(it["id"], False)]
        decision = str(interaction.answer.get("decision") or ("approve" if not missing else "reject"))
        passed = decision == "approve" and not missing
        return {
            "passed": passed,
            "decision": "approve" if passed else "reject",
            "missing_required": missing,
            "comment": str(interaction.answer.get("comment") or ""),
            "items": [{**it, "checked": marks.get(it["id"], False)} for it in items],
            "by": (interaction.answered_by or SYSTEM_ACTOR).to_dict(),
            "interaction_id": interaction.id,
        }

    # --- общий механизм ------------------------------------------------------------------------------------------
    def open_request(
        self,
        type_: str,
        title: str,
        payload: dict[str, Any],
        *,
        session_id: str,
        actor: Actor,
        run_id: str | None = None,
        task_id: str | None = None,
        interface: str | None = None,
        timeout_s: float | None = None,
        action_hash: str | None = None,
        human_only: bool = False,
    ) -> str:
        """Создать ожидающий запрос и вернуть его идентификатор, не дожидаясь ответа.

        Так устойчивые ожидания процедур переживают перезапуск: запрос лежит в журнале, а ``wait`` подключается
        к нему позже — из любого канала и после рестарта ядра."""
        ts = now()
        interaction_id = new_id("interaction")
        timeout_at = ts + timeout_s if timeout_s else None
        self.db.execute(
            "INSERT INTO interactions (id, session_id, task_id, run_id, type, title, payload, action_hash, state, created_at, timeout_at, interface)"
            " VALUES (?,?,?,?,?,?,?,?,'pending',?,?,?)",
            (interaction_id, session_id, task_id, run_id, type_, title, json.dumps(payload, ensure_ascii=False), action_hash, ts, timeout_at, interface),
        )
        interaction = self.get(interaction_id) or Interaction(interaction_id, type_, title, payload)
        self.events.append(
            "interaction",
            session_id,
            actor,
            {"kind": "requested", "interaction": interaction.to_dict(), "human_only": human_only},
            task_id=task_id,
            run_id=run_id,
        )
        return interaction_id

    async def wait(self, interaction_id: str, timeout_s: float | None = None) -> Interaction:
        """Дождаться ответа на запрос. Уже отвеченный (в том числе до перезапуска) возвращается сразу; ожидающих
        может быть несколько — общий future не снимается при таймауте или отмене одного из них."""
        interaction = self.get(interaction_id)
        if interaction is None:
            raise NotFound(f"Запрос {interaction_id} не найден")
        if interaction.state != "pending":
            return interaction
        future = self._waiters.get(interaction_id)
        if future is None or future.done():
            future = asyncio.get_running_loop().create_future()
            future.add_done_callback(lambda done: None if done.cancelled() else done.exception())  # исключение отменённого хода не остаётся непрочитанным
            self._waiters[interaction_id] = future
        if timeout_s:
            try:
                return await asyncio.wait_for(asyncio.shield(future), timeout_s)
            except asyncio.TimeoutError:
                return self._expire(interaction_id)
        return await asyncio.shield(future)

    async def _request(
        self,
        type_: str,
        title: str,
        payload: dict[str, Any],
        session_id: str,
        run_id: str | None,
        task_id: str | None,
        actor: Actor,
        interface: str | None,
        timeout_s: float | None,
        *,
        action_hash: str | None = None,
        human_only: bool = False,
    ) -> Interaction:
        interaction_id = self.open_request(type_, title, payload, session_id=session_id, actor=actor, run_id=run_id, task_id=task_id, interface=interface, timeout_s=timeout_s, action_hash=action_hash, human_only=human_only)
        return await self.wait(interaction_id, timeout_s)

    def _default_answer(self, interaction: Interaction) -> dict[str, Any]:
        if interaction.type == "question":
            return {"answers": [{"header": q.get("header", ""), "text": q.get("default") or ""} for q in interaction.payload.get("questions") or []]}
        if interaction.type == "approval":
            return {"decision": "deny", "comment": "истёк срок ожидания"}
        return {}

    def _expire(self, interaction_id: str) -> Interaction:
        """Срок истёк: применить значение по умолчанию (вопрос) или отказ (одобрение) и записать в журнал (FR-UI-013)."""
        interaction = self.get(interaction_id)
        if interaction is None or interaction.state != "pending":
            return interaction or Interaction(interaction_id, "question", "")
        answer = self._default_answer(interaction)
        ts = now()
        with self.db.transaction():
            self.db.execute(
                "UPDATE interactions SET state = 'expired', answered_at = ?, answered_by_kind = 'system', answered_by_id = 'timeout', answer = ?, interface = 'timeout'"
                " WHERE id = ? AND state = 'pending'",
                (ts, json.dumps(answer, ensure_ascii=False), interaction_id),
            )
            self.events.append(
                "interaction",
                interaction.session_id or "",
                SCHEDULER_ACTOR,
                {"kind": "expired", "interaction_id": interaction_id, "answer": answer},
                task_id=interaction.task_id,
                run_id=interaction.run_id,
            )
        expired = self.get(interaction_id) or interaction
        future = self._waiters.get(interaction_id)
        if future is not None and not future.done():
            future.set_result(expired)  # все ждущие этого запроса просыпаются
        return expired

    # --- ответ из любого канала ------------------------------------------------------------------------------------
    def answer(self, interaction_id: str, answer: dict[str, Any], *, by: Actor, interface: str | None = None) -> Interaction:
        """Ответить на ожидающий запрос. Одобрение, чек-лист и ревью — только человек (I-05)."""
        interaction = self.get(interaction_id)
        if interaction is None:
            raise NotFound(f"Запрос {interaction_id} не найден")
        if interaction.state != "pending":
            raise NotFound(f"Запрос {interaction_id} уже закрыт ({interaction.state})", code="interaction.closed")
        if interaction.type != "question" and by.kind != "human":
            raise HumanOnly(
                f"Одобрение («{interaction.title}») даёт только человек; агент не может одобрить действие от имени человека",
                code="policy.human-only",
                details={"interaction_id": interaction_id},
            )
        validated = self._validate_answer(interaction, answer)
        ts = now()
        with self.db.transaction():
            self.db.execute(
                "UPDATE interactions SET state = 'answered', answered_at = ?, answered_by_kind = ?, answered_by_id = ?, answer = ?, interface = ?"
                " WHERE id = ? AND state = 'pending'",
                (ts, by.kind, by.id, json.dumps(validated, ensure_ascii=False), interface, interaction_id),
            )
            self.events.append(
                "interaction",
                interaction.session_id or "",
                by,
                {"kind": "answered", "interaction_id": interaction_id, "answer": validated, "interface": interface},
                task_id=interaction.task_id,
                run_id=interaction.run_id,
            )
        answered = self.get(interaction_id) or interaction
        future = self._waiters.get(interaction_id)
        if future is not None and not future.done():
            future.set_result(answered)
        return answered

    def _validate_answer(self, interaction: Interaction, answer: dict[str, Any]) -> dict[str, Any]:
        if interaction.type == "question":
            questions = interaction.payload.get("questions") or []
            raw = answer.get("answers")
            if raw is None:
                raw = [{"text": answer.get("text", "")}] if isinstance(answer.get("text"), str) else []
            if not isinstance(raw, list):
                raise ValueError("answers должен быть списком")
            out: list[Any] = []
            for index, question in enumerate(questions):
                value = raw[index] if index < len(raw) else None
                if isinstance(value, dict):
                    value = value.get("text", "")
                value = "" if value is None else str(value)
                options = question.get("options") or []
                if options and not question.get("free_text") and value not in options:
                    raise ValueError(f"Ответ «{value}» не входит в варианты: {options}")
                out.append({"header": question.get("header", ""), "text": value})
            return {"answers": out}
        if interaction.type == "approval":
            decision = answer.get("decision")
            if decision not in ("allow", "allow_session", "deny"):
                raise ValueError("decision должен быть allow, allow_session или deny")
            if decision == "allow_session" and not interaction.payload.get("allow_session"):
                decision = "allow"
            return {"decision": decision, "comment": str(answer.get("comment") or "")}
        if interaction.type == "checklist":
            decision = answer.get("decision")
            if decision not in ("approve", "reject"):
                raise ValueError("decision должен быть approve или reject")
            return {"decision": decision, "comment": str(answer.get("comment") or ""), "items": answer.get("items") or []}
        decision = answer.get("decision")
        if decision not in ("approve", "reject"):
            raise ValueError("decision должен быть approve или reject")
        return {"decision": decision, "comment": str(answer.get("comment") or "")}

    # --- чтение и служебное ------------------------------------------------------------------------------------------
    def get(self, interaction_id: str | None) -> Interaction | None:
        row = self.db.one("SELECT * FROM interactions WHERE id = ?", (interaction_id,)) if interaction_id else None
        return _interaction(row) if row else None

    def pending(self, session_id: str | None = None) -> list[Interaction]:
        """Ожидающие запросы — видны и отвечаются из любого канала (FR-UI-013)."""
        if session_id:
            rows = self.db.query("SELECT * FROM interactions WHERE session_id = ? AND state = 'pending' ORDER BY created_at", (session_id,))
        else:
            rows = self.db.query("SELECT * FROM interactions WHERE state = 'pending' ORDER BY created_at")
        return [_interaction(r) for r in rows]

    def history(self, session_id: str, *, limit: int = 100) -> list[Interaction]:
        return [_interaction(r) for r in self.db.query("SELECT * FROM interactions WHERE session_id = ? ORDER BY created_at DESC LIMIT ?", (session_id, limit))]

    def cancel_run(self, run_id: str, actor: Actor, reason: str = "") -> int:
        """Отмена хода закрывает его ожидающие запросы. Закрытие — событие журнала (FR-UI-013): каждый канал убирает
        карточку запроса, а не оставляет кнопки, ведущие к уже закрытому запросу. ``reason`` — почему закрыт запрос,
        когда ход не отменяли человеком (например, ход прерван перезапуском ядра)."""
        rows = self.db.query("SELECT id, session_id, task_id FROM interactions WHERE run_id = ? AND state = 'pending'", (run_id,))
        for row in rows:
            self.db.execute("UPDATE interactions SET state = 'cancelled', answered_at = ? WHERE id = ?", (now(), row["id"]))
            future = self._waiters.get(row["id"])
            if future is not None and not future.done():
                future.set_exception(TimeoutError(f"Запрос {row['id']} отменён вместе с ходом"))
            payload: dict[str, Any] = {"kind": "cancelled", "interaction_id": row["id"], "run_id": run_id}
            if reason:
                payload["reason"] = reason  # без причины событие прежнее: отмена человеком
            self.events.append("interaction", row["session_id"] or "", actor, payload, task_id=row["task_id"], run_id=run_id)
        return len(rows)

    def rehydrate(self) -> int:
        """После перезапуска: истёкшие сроки закрываются по умолчанию, ожидающие без срока остаются доступны."""
        overdue = self.db.query("SELECT id FROM interactions WHERE state = 'pending' AND timeout_at IS NOT NULL AND timeout_at <= ?", (now(),))
        for row in overdue:
            self._expire(row["id"])
        return len(overdue)

    def expire_due(self) -> int:
        overdue = self.db.query("SELECT id FROM interactions WHERE state = 'pending' AND timeout_at IS NOT NULL AND timeout_at <= ?", (now(),))
        for row in overdue:
            self._expire(row["id"])
            future = self._waiters.get(row["id"])
            if future is not None and not future.done():
                future.cancel()
        return len(overdue)


def grant_matcher(action: dict[str, Any]) -> str:
    """Образец действия для гранта сессии: инструмент + первые слова команды (чтобы «на сессию» не стало индульгенцией)."""
    tool = str(action.get("tool", ""))
    args = action.get("args") or {}
    if tool in ("shell", "bash", "powershell") or "command" in args or "input" in args:
        command = str(args.get("command") or args.get("input") or "")
        parts = command.strip().split()
        return f"{tool}:" + " ".join(parts[:2])
    return f"{tool}:{args.get('path', args.get('pattern', ''))}"


def _format_answers(questions: list[Question], answers: list[dict[str, Any]], state: str) -> str:
    if state == "expired":
        lines = ["(срок ожидания истёк — применены значения по умолчанию)"]
    else:
        lines = []
    for question, answer in zip(questions, answers):
        lines.append(f"{question.header}: {answer.get('text') or '—'}")
    return "\n".join(lines)


def _interaction(row: Any) -> Interaction:
    by = None
    if row["answered_by_kind"]:
        by = Actor(row["answered_by_kind"], row["answered_by_id"] or "")
    return Interaction(
        row["id"],
        row["type"],
        row["title"],
        json.loads(row["payload"] or "{}"),
        row["state"],
        row["session_id"],
        row["task_id"],
        row["run_id"],
        row["action_hash"],
        row["created_at"],
        row["timeout_at"],
        row["answered_at"],
        by,
        json.loads(row["answer"] or "{}"),
        row["interface"],
    )
