"""Аутбокс внешних записей (ADR-0023, FR-TEAM-009, FR-TEAM-011, FR-TEAM-012).

Любая запись наружу — Jira, Confluence, pull request, сообщение — проходит очередь: «предложено → гейт → отправлено
→ подтверждено». Агент и код-шаг процедуры только формируют предложение; отправляет коннектор — после гейта.
Гейт бывает детерминированным (правила политики ответили «можно») или человеческим (запрос на одобрение; даёт только
человек — I-05); запрет политики не перекрывается ничем (I-09). Отправка идемпотентна: у предложения есть ключ, и
повторная отправка (сбой сети, 429, перезапуск) не создаёт дубль во внешней системе.

Каждая запись имеет автора, гейт и идентификатор — они лежат в журнале событий (``outbox.*``) и в журнале аудита.

Правило гейта шага (``gate``): ``policy`` — по умолчанию, решают правила политики и порог класса риска; ``human`` — всегда
человек; ``auto`` — детерминированный гейт, шаг идёт без вопроса, если политика не запретила и ни одно явное правило
не требует спросить (общий порог риска он снимает — его место заняло одобрение фреймворка при активации).
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

from chebubryator3000.core.connectors.base import RateLimited
from chebubryator3000.core.errors import Chebubryator3000Error, ConnectorError, HumanOnly, NotFound
from chebubryator3000.core.events import SYSTEM_ACTOR, Actor, EventLog
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.jsonutil import stable_hash, to_jsonable
from chebubryator3000.core.orchestration import OrchestrationError
from chebubryator3000.core.policy.engine import PolicyContext
from chebubryator3000.core.policy.model import ALLOW, ASK, MODE_DEFAULT, PolicyRequest
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.tasks import FREE_REQUEST
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.timeutil import now
from chebubryator3000.core.tools.base import CallAspects, ToolContext

log = get_logger("outbox")

PROPOSED = "proposed"
APPROVED = "approved"
REJECTED = "rejected"
SENT = "sent"
FAILED = "failed"
STATUSES: tuple[str, ...] = (PROPOSED, APPROVED, REJECTED, SENT, FAILED)
SETTLED: frozenset[str] = frozenset({REJECTED, SENT, FAILED})

GATE_POLICY = "policy"
GATE_AUTO = "auto"
GATE_HUMAN = "human"
GATES: tuple[str, ...] = (GATE_POLICY, GATE_AUTO, GATE_HUMAN)
THRESHOLD_REASONS: frozenset[str] = frozenset({"risk.level", "sandbox.full"})  # общий порог риска — не явное правило

MAX_BACKOFF_S = 300.0


@dataclass(slots=True)
class OutboxItem:
    id: str
    connector: str
    action: str
    payload: dict[str, Any]
    status: str
    idempotency_key: str
    gate: dict[str, Any] = field(default_factory=dict)
    gate_result: dict[str, Any] = field(default_factory=dict)
    attempts: int = 0
    next_attempt_at: float | None = None
    created_by: Actor = field(default_factory=lambda: Actor("system", "system", "chebubryator3000"))
    task_id: str | None = None
    run_id: str | None = None
    session_id: str = ""
    interaction_id: str = ""
    response: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    created_at: float = 0.0
    sent_at: float | None = None

    @property
    def settled(self) -> bool:
        return self.status in SETTLED

    @property
    def sent(self) -> bool:
        return self.status == SENT

    @property
    def needs_human(self) -> bool:
        """Предложение ждёт решения человека на гейте."""
        return self.status == PROPOSED and bool(self.interaction_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "connector": self.connector,
            "action": self.action,
            "payload": self.payload,
            "status": self.status,
            "idempotency_key": self.idempotency_key,
            "gate": self.gate,
            "gate_result": self.gate_result,
            "attempts": self.attempts,
            "next_attempt_at": self.next_attempt_at,
            "created_by": self.created_by.to_dict(),
            "task_id": self.task_id,
            "run_id": self.run_id,
            "session_id": self.session_id,
            "interaction_id": self.interaction_id,
            "response": self.response,
            "error": self.error,
            "created_at": self.created_at,
            "sent_at": self.sent_at,
        }


@dataclass(slots=True)
class Submission:
    """Результат ``submit``: предложение и то, ждал ли оно человека (отправки ещё не было)."""

    item: OutboxItem
    waiting: bool = False
    error: str = ""


class OutboxService:
    def __init__(
        self,
        db: Database,
        events: EventLog,
        connectors: Any,
        core: Any,
        *,
        max_attempts: int = 5,
        backoff_s: float = 2.0,
        poll_s: float = 5.0,
    ) -> None:
        self.db = db
        self.events = events
        self.connectors = connectors
        self.core = core
        self.max_attempts = max_attempts
        self.backoff_s = backoff_s
        self.poll_s = poll_s
        self._ticker: asyncio.Task[None] | None = None
        self._listener: asyncio.Task[None] | None = None
        self._subscription: Any = None
        self._delivering: dict[str, asyncio.Future[None]] = {}  # идёт отправка: параллельный ждущий получает её результат

    # --- чтение -------------------------------------------------------------------------------------------------
    def get(self, item_id: str | None) -> OutboxItem | None:
        row = self.db.one("SELECT * FROM outbox WHERE id = ?", (item_id,)) if item_id else None
        return _item(row) if row else None

    def list(self, *, status: str | None = None, connector: str | None = None, session_id: str | None = None, task_id: str | None = None, limit: int = 100) -> list[OutboxItem]:
        clauses, params = [], []
        for column, value in (("status", status), ("connector", connector), ("session_id", session_id), ("task_id", task_id)):
            if value:
                clauses.append(f"{column} = ?")
                params.append(value)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return [_item(row) for row in self.db.query(f"SELECT * FROM outbox{where} ORDER BY created_at DESC LIMIT ?", [*params, limit])]

    # --- предложение и гейт ---------------------------------------------------------------------------------------
    async def propose(
        self,
        ctx: ToolContext,
        connector: str,
        action: str,
        payload: dict[str, Any],
        *,
        gate: str | dict[str, Any] | None = None,
        key: str | None = None,
        preapproval: dict[str, Any] | None = None,
    ) -> OutboxItem:
        """Записать предложение (идемпотентно: тот же ключ — то же предложение) и провести его через гейт.

        ``gate`` — правило гейта шага: ``policy`` (по умолчанию — решают правила политики), ``human`` (всегда человек),
        ``auto`` (без вопроса, если политика не запретила). ``preapproval`` — уже данный человеком ответ на это же
        действие (цикл агента спросил до вызова инструмента): второе одобрение не нужно.
        """
        conn = self.connectors.get(connector)
        if conn is None:
            raise ConnectorError(f"Коннектор «{connector}» не подключён: добавьте его раздел в config.yaml", code="connector.missing")
        spec = conn.action(action)
        payload = self._redact(payload)
        idem = str(key or stable_hash({"connector": connector, "action": action, "payload": payload}, length=24))
        existing = self.db.one("SELECT id FROM outbox WHERE connector = ? AND idempotency_key = ?", (connector, idem))
        if existing is not None:
            return self.get(str(existing["id"])) or OutboxItem("", connector, action, payload, PROPOSED, idem)
        item = OutboxItem(
            new_id("outbox"),
            connector,
            action,
            payload,
            PROPOSED,
            idem,
            gate={"kind": _gate_kind(gate), "effect": spec.effect},
            created_by=ctx.actor,
            task_id=ctx.task_id,
            run_id=ctx.run_id,
            session_id=ctx.session_id,
            created_at=now(),
        )
        self.db.execute(
            "INSERT INTO outbox (id, connector, action, payload, status, idempotency_key, gate, attempts, created_by_kind, created_by_id, task_id, run_id, response, created_at, session_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (item.id, connector, action, json.dumps(payload, ensure_ascii=False), PROPOSED, idem, json.dumps(item.gate, ensure_ascii=False), 0, ctx.actor.kind, ctx.actor.id, ctx.task_id, ctx.run_id, "{}", item.created_at, ctx.session_id),
        )
        self._emit(item, "proposed", ctx.actor, effect=spec.effect)
        return await self._gate(item, ctx, preapproval)

    async def submit(
        self,
        ctx: ToolContext,
        connector: str,
        action: str,
        payload: dict[str, Any],
        *,
        gate: str | dict[str, Any] | None = None,
        key: str | None = None,
        preapproval: dict[str, Any] | None = None,
    ) -> Submission:
        """Предложить и, если гейт детерминированный, сразу отправить; ждавшее человека предложение не отправляется."""
        item = await self.propose(ctx, connector, action, payload, gate=gate, key=key, preapproval=preapproval)
        if item.needs_human:
            return Submission(item, waiting=True)
        if item.status == APPROVED:
            item = await self.deliver(item.id)
        return Submission(item, error=item.error or "")

    async def enqueue_step(self, ctx: ToolContext, connector: str, action: str, payload: dict[str, Any], *, gate: str | dict[str, Any] | None = None, key: str | None = None) -> dict[str, Any]:
        """Действие кода ``<коннектор>.<действие>`` вне движка процедур (хук, разовое действие): предложение → гейт →
        отправка; ждавшее человека предложение возвращается неотправленным."""
        submission = await self.submit(ctx, connector, action, payload, gate=gate, key=key)
        return self.output(submission.item)

    async def settle(self, item_id: str, *, wait: bool = True) -> OutboxItem:
        """Дождаться решения человека (если гейт человеческий) и отправить. Ожидание переживает перезапуск:
        запрос лежит в журнале — ``interactions.wait`` подключается к нему из любого процесса."""
        item = self.get(item_id)
        if item is None:
            raise NotFound(f"Предложение аутбокса {item_id} не найдено")
        if item.needs_human:
            interaction = await self._wait_gate(item) if wait else self.core.interactions.get(item.interaction_id)
            if interaction is None or interaction.state == "pending":
                return item
            item = self._apply_answer(item, interaction)
        if item.status == APPROVED:
            item = await self.deliver(item.id)
        return item

    async def _wait_gate(self, item: OutboxItem) -> Any:
        try:
            return await self.core.interactions.wait(item.interaction_id)
        except TimeoutError:  # запрос закрыли вместе с отменённым ходом
            return self.core.interactions.get(item.interaction_id)

    async def _gate(self, item: OutboxItem, ctx: ToolContext, preapproval: dict[str, Any] | None) -> OutboxItem:
        """Провести предложение через гейт: политика (запрет не перекрывается) → правило шага → человек."""
        conn = self.connectors.get(item.connector)
        spec = conn.action(item.action)
        kind = str(item.gate.get("kind") or GATE_POLICY)
        request = PolicyRequest(
            tool=f"{item.connector}.{item.action}",
            args=item.payload,
            aspects=CallAspects(effect=spec.effect, risk_level=RiskLevel.HIGH if spec.effect != Effect.READ else RiskLevel.LOW, domains=[conn.host()], step=ctx.step),
            risk_class=RiskClass.EXTERNAL,
            actor_kind=ctx.actor.kind,
            step=ctx.step,
        )
        decision = self.core.policy.decide(request, self._policy_context(ctx))
        reasons = [{"code": reason.get("code", ""), "text": str(reason.get("text", ""))[:300]} for reason in decision.reasons]
        result: dict[str, Any] = {"kind": kind, "effect": decision.effect, "code": decision.code, "reasons": reasons}
        if decision.denied:
            return self._reject(item, result, f"Политика запретила внешнюю запись: {decision.explain()}", ctx.actor)
        if decision.needs_approval and not (kind == GATE_AUTO and _threshold_only(decision.reasons)):
            approved = self._preapproved(item, preapproval)
            if approved is not None:
                return self._approve(item, {**result, "kind": "human", **approved}, Actor(str(approved["by"].get("kind", "human")), str(approved["by"].get("id", ""))))
            return self._ask_human(item, ctx, result, decision.explain())
        if kind == GATE_AUTO:
            result["effect"] = ALLOW
            result["note"] = "детерминированный гейт шага: без вопроса, политика не запретила"
        return self._approve(item, result, SYSTEM_ACTOR)

    def _policy_context(self, ctx: ToolContext) -> PolicyContext:
        """Обстановка для политики: сессия, правила областей, потолки фреймворков. Без сессии (уведомление, хук) действуют
        правила владельца и системы — запрет не перестаёт действовать от того, что сессии нет (I-09). Потолок сети не
        учитывается — он про сеть песочницы, а коннектор ходит наружу сам, после гейта."""
        core = self.core
        session = core.sessions.get(ctx.session_id) if ctx.session_id else None
        ceilings = {key: value for key, value in core.policy_ceilings(ctx.session_id).items() if key != "network"} if ctx.session_id else {}
        return PolicyContext(
            session_id=ctx.session_id,
            workspace=ctx.root,
            mode=core.effective_mode(session) if session is not None else MODE_DEFAULT,
            rules=core.rules_for(session) if session is not None else ([*core.config_rules(), *core.rule_store.for_system()] if core.sessions is not None else []),
            step=ctx.step,
            cwd=ctx.cwd,
            project_id=ctx.project_id,
            run_id=ctx.run_id,
            task_id=ctx.task_id,
            trace_id=ctx.trace_id,
            interface=ctx.interface,
            ceilings=ceilings,
        )

    def _ask_human(self, item: OutboxItem, ctx: ToolContext, result: dict[str, Any], reason: str) -> OutboxItem:
        """Человеческий гейт: запрос на одобрение (даёт только человек — I-05), уведомление, событие."""
        interactions = self.core.interactions
        payload, action_hash = interactions.approval_payload(
            action={"tool": f"{item.connector}.{item.action}", "args": item.payload, "item": item.id},
            reason=reason or "Внешняя запись: нужно одобрение человека",
            risk={"effect": item.gate.get("effect"), "level": "high", "approver": "human"},
            allow_session=False,
            timeout_s=None,
        )
        interaction_id = interactions.open_request(
            "approval",
            f"Одобрение внешней записи: {item.connector}.{item.action}",
            payload,
            session_id=ctx.session_id,
            actor=ctx.actor,
            run_id=ctx.run_id,
            task_id=ctx.task_id,
            interface=ctx.interface,
            action_hash=action_hash,
            human_only=True,
        )
        self._update(item.id, interaction_id=interaction_id, gate_result=json.dumps(result, ensure_ascii=False))
        item.interaction_id, item.gate_result = interaction_id, result
        self._emit(item, "awaiting_approval", ctx.actor, interaction_id=interaction_id, reason=reason)
        self._notify("approval_requested", f"Нужно одобрение внешней записи: {item.connector}.{item.action}" + (f" — {reason}" if reason else ""), item)
        return item

    def _preapproved(self, item: OutboxItem, preapproval: dict[str, Any] | None) -> dict[str, Any] | None:
        """Ответ человека на это же действие уже получен (цикл агента спросил до вызова инструмента)."""
        if not preapproval or preapproval.get("decision") not in ("allow", "allow_session"):
            return None
        action_hash = stable_hash({"tool": f"{item.connector}.{item.action}", "args": self.connectors.get(item.connector).action(item.action).hash_args(item.payload)})
        interaction = self.core.interactions.get(str(preapproval.get("interaction_id") or ""))
        answered_by = preapproval.get("by") or {}
        if interaction is None or interaction.action_hash != action_hash or answered_by.get("kind") != "human":
            return None
        return {"decision": preapproval["decision"], "by": answered_by, "comment": str(preapproval.get("comment") or ""), "interaction_id": interaction.id}

    def _apply_answer(self, item: OutboxItem, interaction: Any) -> OutboxItem:
        """Решение человека по гейту; отказ (в том числе по таймауту) — предложение никогда не будет отправлено.
        Без ``await``: ждущий шаг и слушатель ответа не применяют одно решение дважды."""
        current = self.get(item.id) or item
        if current.status != PROPOSED:
            return current  # гейт уже решён параллельным ждущим
        item = current
        action = {"tool": f"{item.connector}.{item.action}", "args": item.payload, "item": item.id}
        answer = self.core.interactions.finish_approval(interaction, action=action, session_id=item.session_id, run_id=item.run_id, task_id=item.task_id, allow_session=False)
        by = Actor(str(answer["by"].get("kind", "human")), str(answer["by"].get("id", "")), str(answer["by"].get("name", "")))
        verdict = {**item.gate_result, "kind": "human", "decision": answer["decision"], "comment": answer["comment"][:500], "by": answer["by"], "interaction_id": interaction.id}
        if answer["decision"] in ("allow", "allow_session"):
            return self._approve(item, verdict, by)
        return self._reject(item, verdict, f"Человек отклонил внешнюю запись{' — ' + answer['comment'] if answer['comment'] else ''}", by)

    def _approve(self, item: OutboxItem, verdict: dict[str, Any], by: Actor) -> OutboxItem:
        self._update(item.id, status=APPROVED, gate_result=json.dumps(verdict, ensure_ascii=False), next_attempt_at=now())
        item.status, item.gate_result, item.next_attempt_at = APPROVED, verdict, now()
        self._emit(item, "approved", by, gate=verdict.get("kind"))
        return item

    def _reject(self, item: OutboxItem, verdict: dict[str, Any], reason: str, by: Actor) -> OutboxItem:
        self._update(item.id, status=REJECTED, gate_result=json.dumps(verdict, ensure_ascii=False), error=reason[:1000], next_attempt_at=None)
        item.status, item.gate_result, item.error = REJECTED, verdict, reason[:1000]
        self._emit(item, "rejected", by, reason=item.error)
        return item

    # --- отправка ------------------------------------------------------------------------------------------------
    async def deliver(self, item_id: str) -> OutboxItem:
        """Отправить одобренное предложение коннектором. Сбой сети и 429 — повтор с паузой; исчерпание попыток,
        отказ учётных данных, конфликт 409 — «не отправлено» и задача человеку."""
        item = self.get(item_id)
        if item is None:
            raise NotFound(f"Предложение аутбокса {item_id} не найдено")
        if item.status != APPROVED:
            return item
        inflight = self._delivering.get(item_id)
        if inflight is not None:  # отправка уже идёт (ждущий шаг и слушатель ответа проснулись вместе)
            await asyncio.shield(inflight)
            return self.get(item_id) or item
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._delivering[item_id] = future
        try:
            return await self._send(item)
        finally:
            future.set_result(None)
            self._delivering.pop(item_id, None)

    async def _send(self, item: OutboxItem) -> OutboxItem:
        conn = self.connectors.get(item.connector)
        if conn is None:
            return self._fail(item, f"Коннектор «{item.connector}» не подключён", "connector.missing", retriable=False)
        attempts = item.attempts + 1
        started = time.monotonic()
        try:
            response = await conn.send(item.action, item.payload, idempotency_key=item.idempotency_key)
        except ConnectorError as exc:
            retriable = isinstance(exc, RateLimited) or exc.code == "http.transport" or exc.code.startswith("connector.http.")
            return self._fail(item, self._redact(str(exc)), exc.code, retriable=retriable, retry_after=getattr(exc, "retry_after", None))
        except Exception as exc:  # noqa: BLE001 - ошибка коннектора не роняет ядро
            return self._fail(item, self._redact(f"{type(exc).__name__}: {exc}"), "connector.error", retriable=False)
        response = to_jsonable(response if isinstance(response, dict) else {"result": response})
        sent_at = now()
        self._update(item.id, status=SENT, response=json.dumps(response, ensure_ascii=False), error=None, attempts=attempts, next_attempt_at=None, sent_at=sent_at)
        item.status, item.response, item.error, item.attempts, item.next_attempt_at, item.sent_at = SENT, response, None, attempts, None, sent_at
        self._emit(item, "sent", item.created_by, attempts=attempts, duration_ms=int((time.monotonic() - started) * 1000), response=_brief(response))
        return item

    def _fail(self, item: OutboxItem, error: str, code: str, *, retriable: bool, retry_after: float | None = None) -> OutboxItem:
        attempts = item.attempts + 1
        if retriable and attempts < self.max_attempts:
            delay = min(MAX_BACKOFF_S, float(retry_after or self.backoff_s * (2 ** (attempts - 1))))
            next_at = now() + delay
            self._update(item.id, attempts=attempts, error=error[:1000], next_attempt_at=next_at)
            item.attempts, item.error, item.next_attempt_at = attempts, error[:1000], next_at
            self._emit(item, "retry_scheduled", SYSTEM_ACTOR, attempts=attempts, retry_after_s=round(delay, 1), code=code, error=item.error)
            return item
        self._update(item.id, status=FAILED, attempts=attempts, error=error[:1000], next_attempt_at=None)
        item.status, item.attempts, item.error, item.next_attempt_at = FAILED, attempts, error[:1000], None
        self._emit(item, "failed", SYSTEM_ACTOR, attempts=attempts, code=code, error=item.error)
        self._notify("task_needs_human", f"Внешняя запись не отправлена ({item.connector}.{item.action}): {item.error}", item)
        if code == "connector.conflict":
            self._task_for_human(item, error)
        return item

    def _task_for_human(self, item: OutboxItem, error: str) -> None:
        """Конфликт во внешней системе (409): задача человеку — истина где-то рядом, агенту её не видать (FR-TEAM-012)."""
        task = self.core.tasks.get(item.task_id) if item.task_id else None
        try:
            self.core.tasks.create(
                goal=f"Разрешите конфликт внешней записи «{item.connector}.{item.action}»:\n\n{error}\n\nПредложение: {json.dumps(item.payload, ensure_ascii=False)[:1500]}",
                session_id=item.session_id,
                actor=SYSTEM_ACTOR,
                kind="outbox.conflict",
                title=f"Конфликт внешней записи: {item.connector}.{item.action}",
                project_id=task.project_id if task is not None else None,
                hidden=False,
                parent_id=item.task_id,
                assignee=(None, "human", None),
                meta={"outbox_item": item.id, "connector": item.connector, "action": item.action},
            )
        except Chebubryator3000Error as exc:  # noqa: BLE001 - задача для человека не должна мешать отчёту о сбое
            log.warning("Задача о конфликте не создана", item=item.id, error=str(exc))

    async def flush(self) -> int:
        """Отправить всё одобренное, чему пора (включая повторы после паузы), и провести через гейт предложения,
        на которые человек уже ответил — без ждущего шага (хук, инструмент агента, ответ во время простоя ядра)."""
        for row in self.db.query("SELECT id, interaction_id FROM outbox WHERE status = ? AND interaction_id != ''", (PROPOSED,)):
            interaction = self.core.interactions.get(str(row["interaction_id"]))
            item = self.get(str(row["id"]))
            if item is None or interaction is None or interaction.state == "pending":
                continue
            self._apply_answer(item, interaction)
        due = [str(row["id"]) for row in self.db.query("SELECT id FROM outbox WHERE status = ? AND (next_attempt_at IS NULL OR next_attempt_at <= ?) ORDER BY created_at", (APPROVED, now()))]
        sent = 0
        for item_id in due:
            if (await self.deliver(item_id)).sent:
                sent += 1
        return sent

    def retry(self, item_id: str, by: Actor) -> OutboxItem:
        """Человек возвращает неудавшееся предложение в очередь (агенту отмена и повтор недоступны — I-05)."""
        if by.kind != "human":
            raise HumanOnly("Повтор внешней записи возвращает только человек")
        item = self.get(item_id)
        if item is None:
            raise NotFound(f"Предложение аутбокса {item_id} не найдено")
        if item.status != FAILED:
            raise Chebubryator3000Error(f"Повтор возможен только для неудавшейся записи (статус «{item.status}»)", code="outbox.status")
        self._update(item_id, status=APPROVED, attempts=0, next_attempt_at=None)
        item.status, item.attempts, item.next_attempt_at = APPROVED, 0, None
        self._emit(item, "approved", by, gate="human_retry")
        return item

    def cancel(self, item_id: str, by: Actor) -> OutboxItem:
        """Отозвать предложение (человек): оно никогда не будет отправлено."""
        if by.kind != "human":
            raise HumanOnly("Отозвать внешнюю запись может только человек")
        item = self.get(item_id)
        if item is None:
            raise NotFound(f"Предложение аутбокса {item_id} не найдено")
        if item.settled:
            raise Chebubryator3000Error(f"Запись уже закрыта (статус «{item.status}»)", code="outbox.status")
        if item.interaction_id:
            try:
                self.core.interactions.answer(item.interaction_id, {"decision": "deny", "comment": "отозвано человеком"}, by=by)
            except Chebubryator3000Error:
                pass  # запрос уже закрыт — решение записано в гейте
        return self._reject(item, {**item.gate_result, "kind": "human", "by": by.to_dict()}, "Отозвано человеком", by)

    # --- фон -----------------------------------------------------------------------------------------------------
    def start(self) -> None:
        """Фоновая работа аутбокса: ответ человека на гейт (из любого интерфейса) сразу ведёт к отправке, такт —
        отправляет одобренное без ждущего (хуки, инструменты) и повторы после паузы."""
        if self._ticker is not None and not self._ticker.done():
            return
        loop = asyncio.get_running_loop()
        self._subscription = self.core.bus.subscribe(lambda event: event.type == "interaction" and event.payload.get("kind") in ("answered", "expired"))
        self._ticker = loop.create_task(self._tick())
        self._listener = loop.create_task(self._listen())

    async def _listen(self) -> None:
        queue = self._subscription.queue
        while True:
            event = await queue.get()
            row = self.db.one("SELECT id FROM outbox WHERE interaction_id = ?", (str(event.payload.get("interaction_id") or ""),))
            if row is None:
                continue
            try:
                await self.settle(str(row["id"]))
            except Exception:  # noqa: BLE001 - фон не должен ронять ядро
                log.exception("Отправка после ответа человека упала", item=str(row["id"]))

    async def _tick(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.poll_s)
                await self.flush()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - фон не должен ронять ядро
                log.exception("Фоновая отправка аутбокса упала")

    async def stop(self) -> None:
        tasks = [task for task in (self._ticker, self._listener) if task is not None and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._subscription is not None:
            self.core.bus.unsubscribe(self._subscription)
        self._ticker = self._listener = self._subscription = None

    # --- служебное -----------------------------------------------------------------------------------------------
    def output(self, item: OutboxItem) -> dict[str, Any]:
        """Выход шага процедуры по состоянию предложения: подтверждение внешней системы — в полях."""
        base = {"item": item.id, "idempotency_key": item.idempotency_key, "status": item.status}
        if item.sent:
            return {"ok": True, "queued": False, **(item.response if isinstance(item.response, dict) else {}), **base}  # поля подтверждения — в выходе шага; служебные имена не перекрываются
        if item.needs_human:
            return {"ok": False, "queued": True, "waiting": True, **base, "error": "Предложение ждёт одобрения человека"}
        return {"ok": False, "queued": item.status == APPROVED, **base, "error": item.error or f"Внешняя запись не отправлена ({item.status})"}

    def _redact(self, value: Any) -> Any:
        """Значения секретов не попадают в журнал и предложения (I-17)."""
        secrets = self.core.secrets
        if isinstance(value, str):
            return secrets.redact(value)
        if isinstance(value, dict):
            return {key: self._redact(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._redact(item) for item in value]
        return value

    def _update(self, item_id: str, **fields: Any) -> None:
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        self.db.execute(f"UPDATE outbox SET {assignments} WHERE id = ?", [*fields.values(), item_id])

    def _emit(self, item: OutboxItem, kind: str, actor: Actor, **payload: Any) -> None:
        self.events.append(
            "outbox",
            item.session_id,
            actor,
            {"kind": kind, "item": item.id, "connector": item.connector, "action": item.action, "idempotency_key": item.idempotency_key, "status": item.status, **payload},
            task_id=item.task_id,
            run_id=item.run_id,
        )

    def _notify(self, notification_kind: str, text: str, item: OutboxItem) -> None:
        try:
            self.core.notifications.notify(notification_kind, text[:2000], session_id=item.session_id or None, task_id=item.task_id, data={"outbox_item": item.id, "connector": item.connector, "action": item.action})
        except Exception:  # noqa: BLE001 - уведомление не мешает гейту
            pass


def _gate_kind(gate: str | dict[str, Any] | None) -> str:
    kind = gate.get("kind") if isinstance(gate, dict) else gate
    kind = str(kind or GATE_POLICY)
    if kind not in GATES:
        raise Chebubryator3000Error(f"Неизвестное правило гейта «{kind}»: допустимы policy, auto, human", code="outbox.gate")
    return kind


def register_outbox_actions(registry: Any, core: Any) -> None:
    """Действия кода вокруг аутбокса: ``outbox.enqueue`` — любое предложение коннектору из процедуры или хука;
    ``task.create`` — новая задача (например, человеку); действия самих коннекторов регистрирует реестр коннекторов."""

    async def enqueue(ctx: ToolContext, args: dict[str, Any], services: Any) -> dict[str, Any]:
        connector = str(args.get("connector") or "")
        action = str(args.get("action") or "")
        raw = args.get("payload")
        payload = dict(raw) if isinstance(raw, dict) else {key: value for key, value in args.items() if key not in ("connector", "action", "gate", "key", "payload")}
        return await services.outbox.enqueue_step(ctx, connector, action, payload, gate=args.get("gate"), key=args.get("key"))

    async def create_task(ctx: ToolContext, args: dict[str, Any], services: Any) -> dict[str, Any]:
        """Новая задача из шага процедуры. Дочерняя (по умолчанию) — подзадача текущей задачи: её создаёт служба оркестрации
        с проверкой режима декомпозиции, глубины и прав ролей (FR-FLOW-006); отдельная (``child: false``) — без этих проверок."""
        explicit = args.get("kind")  # тип дочерней задачи без явного типа — как у родителя; отдельной — свободный запрос
        kind = str(explicit) if explicit else FREE_REQUEST
        goal = str(args.get("goal") or args.get("title") or kind)
        human = str(args.get("assignee") or "agent") == "human"
        meta = {"created_by_step": ctx.step, **({"outbox_item": args["item"]} if args.get("item") else {})}
        if args.get("child", True) and ctx.task_id:
            try:
                task = services.orchestration.create_children(
                    parent_id=ctx.task_id,
                    session_id=ctx.session_id,
                    actor=ctx.actor,
                    by="procedure",
                    children=[{"goal": goal, "kind": explicit or None, "title": str(args.get("title") or "") or None, "description": str(args.get("description") or ""), "role": args.get("role"), "human": human, "hidden": False, "blocked_by": list(args.get("blocked_by") or []), "meta": meta}],
                    trace_id=ctx.trace_id,
                )[0]
            except OrchestrationError as exc:
                return {"ok": False, "error": str(exc), "code": exc.code}
            return {"ok": True, "task": task.id, "kind": task.kind, "status": task.status, "assignee": "human" if task.assignee_kind == "human" else task.assignee_role or "agent"}
        task = services.tasks.create(
            goal=goal,
            session_id=ctx.session_id,
            actor=ctx.actor,
            kind=kind,
            title=str(args.get("title") or "") or None,
            project_id=ctx.project_id,
            description=str(args.get("description") or ""),
            hidden=False,
            parent_id=None,
            assignee=(None, "human", None) if human else (None, "agent", None),
            meta=meta,
        )
        return {"ok": True, "task": task.id, "kind": task.kind, "status": task.status, "assignee": "human" if human else "agent"}

    registry.register("outbox.enqueue", enqueue, effect=Effect.MODIFY, description="Предложить внешнюю запись коннектору (через гейт аутбокса)")
    registry.register("task.create", create_task, effect=Effect.ADDITIVE, description="Создать задачу — агенту или человеку; дочерняя — подзадача по режиму декомпозиции (FR-FLOW-006)")


def _threshold_only(reasons: list[dict[str, Any]]) -> bool:
    """Политика спрашивает только из-за общего порога риска: явных правил «спросить» и потолков нет."""
    asking = [reason for reason in reasons if reason.get("effect") == ASK]
    return bool(asking) and all(reason.get("code") in THRESHOLD_REASONS for reason in asking)


def _brief(response: dict[str, Any]) -> dict[str, Any]:
    """Скалярные поля подтверждения — в событие журнала (ключ, номер, адрес); длинные строки обрезаются."""
    brief = {key: (value[:200] if isinstance(value, str) else value) for key, value in response.items() if value is None or isinstance(value, (str, int, float, bool))}
    return to_jsonable(brief)


def _item(row: Any) -> OutboxItem:
    def loads(text: str | None, default: Any) -> Any:
        return json.loads(text) if text else default

    return OutboxItem(
        row["id"],
        row["connector"],
        row["action"],
        loads(row["payload"], {}),
        row["status"],
        row["idempotency_key"],
        loads(row["gate"], {}),
        loads(row["gate_result"], {}),
        int(row["attempts"] or 0),
        row["next_attempt_at"],
        Actor(row["created_by_kind"], row["created_by_id"]),
        row["task_id"],
        row["run_id"],
        row["session_id"] or "",
        row["interaction_id"] or "",
        loads(row["response"], {}),
        row["error"],
        row["created_at"],
        row["sent_at"],
    )



__all__ = ["APPROVED", "FAILED", "GATES", "OutboxItem", "OutboxService", "PROPOSED", "REJECTED", "SENT", "STATUSES", "SETTLED", "Submission", "register_outbox_actions"]
