"""Входящие события и триггеры (FR-AST-005, FR-TEAM-011): событие внешней системы → задача ядра (FR-TASK-005).

События приходят двумя путями. Вебхук — адрес ``/hooks/<коннектор>`` веб-интерфейса; тело подписано общим ключом
(HMAC-SHA256 или SHA-1, ``X-Hub-Signature-256``/``X-Hub-Signature``), без верной подписи событие не принимается.
Опрос — когда вебхук доставить некуда (личная машина): GitHub, Jira и Confluence опрашиваются в тике планировщика.

Каждое событие попадает в журнал ``inbound_events`` один раз: повторная доставка или повторный опрос того же
события дубля задачи не создаёт. По событию создаётся задача с указанием триггера; запускать по ней агента владелец
включает явно (``run: true``) — текст события приходит агенту как недоверенный контент (I-08). Событие по объекту,
у которого уже есть открытая задача (комментарий в issue), попадает в обсуждение этой задачи (FR-TASK-010).

Правило — раздел ``inbound`` коннектора в ``config.yaml``::

    connectors:
      github:
        repo: owner/name
        inbound: {poll_s: 120, events: [issue_created], labels: [agent], project_id: proj_site, run: true}
      jira:
        base_url: https://jira.example.com
        inbound: {webhook_secret: JIRA_WEBHOOK_SECRET, jql: 'project = SDD', poll_s: 300, events: [issue_created, comment_created]}
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.connectors.base import ConnectorError, ParsedEvent, header_of
from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.events import Actor, TRIGGER_ACTOR
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.tasks import FREE_REQUEST, Task, TaskStatus
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.timeutil import iso, now, parse_iso
from chebubryator3000.core.tools.base import wrap_untrusted

log = get_logger("triggers")

SIGNATURE_HEADERS = ("X-Hub-Signature-256", "X-Hub-Signature", "X-Signature-256", "X-Signature")
EVENT_WEBHOOK, EVENT_POLL = "webhook", "poll"
DEFAULT_EVENTS: tuple[str, ...] = ("issue_created",)
DEFAULT_PROMPT = "Событие «{kind}» в системе «{source}»: {key} — {title}\nАвтор: {author}\nСсылка: {url}\n\n{body}"
FIELDS = ("kind", "source", "key", "id", "title", "url", "author", "body", "status")
SETTING_SINCE, SETTING_ERROR = "since", "error"


class TriggerError(Chebubryator3000Error):
    """Вебхук не принят или правило триггера неисправно."""

    code = "trigger.error"


def signature_ok(secret: str, body: bytes, headers: Mapping[str, str] | None) -> bool:
    """Сверить HMAC подписи тела (SHA-256 или SHA-1 — что ни есть в заголовках) с общим ключом."""
    key = secret.encode("utf-8")
    for name in SIGNATURE_HEADERS:
        value = header_of(headers, name).strip().lower()
        if not value:
            continue
        digest = value.removeprefix("sha256=").removeprefix("sha1=").encode("utf-8")
        for algorithm in (hashlib.sha256, hashlib.sha1):
            if hmac.compare_digest(hmac.new(key, body, algorithm).hexdigest().encode("utf-8"), digest):
                return True
    return False


def words(value: Any) -> tuple[str, ...]:
    """Список или строка через запятую/пробел → кортеж слов."""
    if isinstance(value, str):
        return tuple(word for word in value.replace(",", " ").split() if word)
    return tuple(str(item) for item in value or [] if item)


@dataclass(slots=True)
class TriggerRule:
    """Раздел ``inbound`` коннектора: какие события создают задачи, откуда приходят и что делать по событию."""

    source: str
    events: tuple[str, ...] = DEFAULT_EVENTS
    secret: str = ""  # имя секрета с общим ключом подписи; пусто — вебхук выключен
    poll_s: float = 0.0  # период опроса; 0 — не опрашивать
    filter: str = ""  # фильтр источника (JQL, CQL) — для опроса
    labels: tuple[str, ...] = ()  # только объекты с одной из этих меток (пусто — все)
    since: float | None = None  # начало опроса (по умолчанию — момент включения)
    project_id: str | None = None
    cwd: Path | None = None
    kind: str = FREE_REQUEST
    prompt: str = DEFAULT_PROMPT
    run: bool = False  # запускать агента по событию сразу

    def wants(self, kind: str) -> bool:
        """Вид события в правиле: точно или по префиксу (``issue_*``)."""
        return any(kind == item or (item.endswith("*") and kind.startswith(item[:-1])) for item in self.events)

    def matches(self, data: dict[str, Any]) -> bool:
        labels = {str(item) for item in data.get("labels") or []}
        return not self.labels or bool(labels & set(self.labels))

    def describe(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "events": list(self.events),
            "webhook": bool(self.secret),
            "poll_s": self.poll_s,
            "filter": self.filter,
            "labels": list(self.labels),
            "project_id": self.project_id,
            "run": self.run,
            "kind": self.kind,
        }


@dataclass(slots=True)
class InboundEvent:
    id: str  # ключ дедупликации: <источник>:<объект с отметкой времени>
    source: str
    kind: str
    payload: dict[str, Any]
    task_id: str
    received_at: float

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "source": self.source, "kind": self.kind, "payload": dict(self.payload), "task_id": self.task_id, "received_at": self.received_at}


class TriggerService:
    def __init__(self, core: Any) -> None:
        self.core = core
        self.db: Database = core.db
        self._rules: dict[str, TriggerRule] | None = None
        self._due: dict[str, float] = {}  # когда опрашивать источник в следующий раз
        self._runs: set[asyncio.Task[Any]] = set()

    # --- правила ---------------------------------------------------------------------------------------------------------
    def rules(self) -> dict[str, TriggerRule]:
        """Правила из разделов ``inbound`` подключённых коннекторов; неисправный раздел — предупреждение в журнал."""
        if self._rules is None:
            found: dict[str, TriggerRule] = {}
            for source, section in (self.core.config.connectors or {}).items():
                rule = self._rule(source, section)
                if rule is not None:
                    found[rule.source] = rule
            self._rules = found
        return self._rules

    def _rule(self, source: Any, section: Any) -> TriggerRule | None:
        data = section.get("inbound") if isinstance(section, dict) else None
        if not isinstance(data, dict):
            return None
        poll_s = float(data.get("poll_s") or data.get("poll") or 0)
        secret = str(data.get("webhook_secret") or "")
        if poll_s <= 0 and not secret:
            return None
        cwd = Path(str(data.get("cwd") or self.core.home.root))
        since = _since(data.get("since"))
        rule = TriggerRule(
            source=str(source),
            events=words(data.get("events")) or DEFAULT_EVENTS,
            secret=secret,
            poll_s=poll_s,
            filter=str(data.get("jql") or data.get("cql") or data.get("filter") or ""),
            labels=words(data.get("labels")),
            since=since,
            project_id=str(data.get("project_id") or "") or None,
            cwd=cwd,
            kind=str(data.get("kind") or FREE_REQUEST),
            prompt=str(data.get("prompt") or DEFAULT_PROMPT),
            run=bool(data.get("run", False)),
        )
        try:
            rule.prompt.format_map({name: "" for name in FIELDS})
        except (KeyError, IndexError, ValueError) as exc:
            log.warning("Шаблон цели триггера неисправен — используется стандартный", source=rule.source, error=str(exc))
            rule.prompt = DEFAULT_PROMPT
        return rule

    def connector(self, source: str) -> Any:
        return self.core.connectors.get(source) if self.core.connectors is not None else None

    # --- журнал событий ---------------------------------------------------------------------------------------------------
    def accept(self, source: str, delivery: str, kind: str, data: dict[str, Any], origin: str) -> InboundEvent | None:
        """Записать событие в журнал; повтор того же события (повторная доставка, повторный опрос) → ``None``."""
        event = InboundEvent(f"{source}:{delivery}", source, kind, data, "", now())
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO inbound_events (id, source, kind, payload, task_id, received_at) VALUES (?,?,?,?,?,?)",
            (event.id, source, kind, json.dumps(data, ensure_ascii=False), "", event.received_at),
        )
        if cursor.rowcount == 0:
            return None
        self.core.events.append("trigger", "", TRIGGER_ACTOR, {"kind": "inbound", "source": source, "origin": origin, "event": event.id, "event_kind": kind, "key": data.get("key")})
        return event

    def get(self, event_id: str) -> InboundEvent | None:
        row = self.db.one("SELECT * FROM inbound_events WHERE id = ?", (str(event_id or ""),))
        return _event(row) if row else None

    def list(self, *, source: str | None = None, limit: int = 50) -> list[InboundEvent]:
        """Журнал входящих событий — последние сверху."""
        if source:
            rows = self.db.query("SELECT * FROM inbound_events WHERE source = ? ORDER BY received_at DESC, rowid DESC LIMIT ?", (source, limit))
        else:
            rows = self.db.query("SELECT * FROM inbound_events ORDER BY received_at DESC, rowid DESC LIMIT ?", (limit,))
        return [_event(row) for row in rows]

    def status(self) -> list[dict[str, Any]]:
        """Правила с состоянием опроса: откуда и когда получены события, была ли ошибка."""
        return [{**rule.describe(), "since": self.db.get_setting(self._key(rule.source, SETTING_SINCE)) or "", "error": self.db.get_setting(self._key(rule.source, SETTING_ERROR)) or ""} for rule in self.rules().values()]

    def _key(self, source: str, name: str) -> str:
        return f"trigger:{source}:{name}"

    # --- вебхук ----------------------------------------------------------------------------------------------------------
    async def webhook(self, source: str, headers: Mapping[str, str] | None, body: bytes) -> dict[str, Any]:
        """Входящий вебхук: проверить подпись, разобрать, записать без дубля, создать задачу."""
        rule = self.rules().get(source)
        connector = self.connector(source)
        if rule is None or connector is None or not rule.secret:
            raise TriggerError(f"Вебхук «{source}» выключен: нужен подключённый коннектор и connectors.{source}.inbound.webhook_secret", code="trigger.disabled")
        secret = self.core.secrets.get(rule.secret)
        if not secret or not signature_ok(secret, body, headers):
            self.core.audit.record("trigger.rejected", actor=TRIGGER_ACTOR, object=source, detail={"reason": "signature"})
            raise TriggerError(f"Вебхук «{source}» отклонён: подпись тела не сошлась с секретом «{rule.secret}»", code="trigger.unauthorized")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise TriggerError(f"Вебхук «{source}»: тело не JSON", code="trigger.payload") from exc
        if not isinstance(payload, dict):
            raise TriggerError(f"Вебхук «{source}»: тело не объект JSON", code="trigger.payload")
        return self.process(source, rule, connector.webhook_event(payload, headers), EVENT_WEBHOOK)

    def process(self, source: str, rule: TriggerRule, parsed: ParsedEvent | None, origin: str) -> dict[str, Any]:
        """Разобранное событие → задача (или в обсуждение уже открытой). Результат — для ответа отправителю."""
        if parsed is None:
            return {"status": "ignored", "reason": "событие не распознано"}
        delivery, kind, data = parsed
        if kind == "ping":
            return {"status": "pong", "kind": kind}
        if not rule.wants(kind) or not rule.matches(data):
            return {"status": "ignored", "kind": kind}
        event = self.accept(source, delivery, kind, data, origin)
        if event is None:
            return {"status": "duplicate", "kind": kind}
        task = self.deliver(source, rule, event)
        return {"status": "accepted", "kind": kind, "task": task.id, "task_title": task.title, "task_status": task.status}

    def deliver(self, source: str, rule: TriggerRule, event: InboundEvent) -> Task:
        """Событие → задача: по объекту с открытой задачей — в её обсуждение; иначе новая задача (и запуск, если разрешён)."""
        linked = self.linked(source, str(event.payload.get("key") or ""))
        if linked is not None:
            self.attach(event, linked)
            return linked
        return self._create(source, rule, event)

    def linked(self, source: str, key: str) -> Task | None:
        """Открытая задача ядра по объекту внешней системы (issue ↔ задача)."""
        if not key:
            return None
        rows = self.db.query("SELECT task_id, json_extract(payload, '$.key') AS object_key FROM inbound_events WHERE source = ? AND task_id != '' ORDER BY received_at DESC", (source,))
        for row in rows:
            if row["object_key"] != key:
                continue
            task = self.core.tasks.get(str(row["task_id"]))
            return task if task is not None and task.is_active else None
        return None

    def attach(self, event: InboundEvent, task: Task) -> None:
        """Событие по объекту открытой задачи: связать с задачей; комментарий — в обсуждение задачи, уведомление."""
        self.db.execute("UPDATE inbound_events SET task_id = ? WHERE id = ?", (task.id, event.id))
        body = str(event.payload.get("body") or "")
        author = str(event.payload.get("author") or event.source)
        if body:
            self.core.tasks.add_comment(task.id, f"«{author}» в системе «{event.source}»:\n{body}", Actor("external", f"{event.source}:{author}", author))
        self.core.events.append("trigger", "", TRIGGER_ACTOR, {"kind": "task_linked", "source": event.source, "event": event.id, "event_kind": event.kind, "key": event.payload.get("key")}, task_id=task.id)
        self._notify(task, f"Событие «{event.kind}» по задаче «{task.title}»" + (f": {body[:300]}" if body else ""), kind="inbound_comment", event=event)

    def _create(self, source: str, rule: TriggerRule, event: InboundEvent) -> Task:
        data = event.payload
        key, title = str(data.get("key") or ""), str(data.get("title") or "")
        session = self.core.sessions.create(cwd=str(rule.cwd), interface="trigger", title=f"{source} {key}: {title}"[:120], project_id=rule.project_id, meta={"inbound": event.id})
        task = self.core.tasks.create(
            goal=self.prompt(rule, event),
            session_id=session.id,
            actor=TRIGGER_ACTOR,
            kind=rule.kind,
            title=f"{source} {key}: {title}"[:160],
            description=f"Событие «{event.kind}» от {data.get('author') or '—'}: {data.get('url') or ''}",
            project_id=rule.project_id,
            trigger={"kind": "event", "source": source, "event": event.kind, "key": key, "url": data.get("url"), "id": event.id},
            hidden=False,
            meta={source: {"key": key, "url": data.get("url")}, "inbound": event.id},
        )
        self.db.execute("UPDATE inbound_events SET task_id = ? WHERE id = ?", (task.id, event.id))
        self.core.events.append("trigger", session.id, TRIGGER_ACTOR, {"kind": "task_created", "source": source, "event": event.id, "event_kind": event.kind, "key": key, "run": rule.run}, task_id=task.id, run_id=None)
        if rule.run:
            self._launch(task, session, rule, event)
        else:
            self._notify(task, f"Событие «{event.kind}» ({source}): {key} — {title}. Создана задача «{task.title}»", kind="inbound", event=event)
        return task

    def prompt(self, rule: TriggerRule, event: InboundEvent) -> str:
        """Цель задачи из шаблона правила; текст события — недоверенный контент в маркировке (I-08)."""
        data = event.payload
        body = wrap_untrusted(str(data.get("body") or ""), event.source)
        values = {name: "" for name in FIELDS}
        values.update(kind=event.kind, source=event.source, body=body)
        values.update({name: str(data.get(name) or "") for name in ("key", "id", "title", "url", "author", "status")})
        return rule.prompt.format_map(values)

    def _launch(self, task: Task, session: Any, rule: TriggerRule, event: InboundEvent) -> None:
        request = RunRequest(session_id=session.id, task_id=task.id, text=task.goal, actor=TRIGGER_ACTOR, interface="trigger", workspace_root=rule.cwd)
        runner = asyncio.get_running_loop().create_task(self._run(task, request))
        self._runs.add(runner)
        runner.add_done_callback(self._done)

    async def _run(self, task: Task, request: RunRequest) -> None:
        try:
            result = await self.core.loop.run(request)
        except Exception:  # noqa: BLE001 - фоновый запуск не должен ронять тик
            log.exception("Запуск по событию упал", task=task.id)
            return
        current = self.core.tasks.get(task.id)
        closed = current is not None and current.status == TaskStatus.DONE
        answer = result.text.strip() or ("задача выполнена" if closed else "агент не оставил текстового ответа")
        self._notify(task, f"«{task.title}»: {answer}"[:2000], kind="task_done" if closed else "task_needs_human", event=None, run_id=result.run.id)

    def _notify(self, task: Task, text: str, *, kind: str, event: InboundEvent | None, run_id: str = "") -> None:
        self.core.notifications.notify(kind, text, task_id=task.id, deliver_to=self.channels(), data={"event": event.id if event else "", "run_id": run_id})

    def channels(self) -> list[str]:
        return [str((self.core.config.assistant or {}).get("default_channel") or "web")]

    # --- опрос -----------------------------------------------------------------------------------------------------------
    async def tick(self) -> int:
        """Один проход: опросить источники, у которых подошло время; вернуть число созданных задач."""
        moment = now()
        created = 0
        for source, rule in self.rules().items():
            if rule.poll_s <= 0 or moment < self._due.get(source, 0.0):
                continue
            self._due[source] = moment + rule.poll_s
            created += await self.poll(source, rule)
        return created

    async def poll(self, source: str, rule: TriggerRule | None = None) -> int:
        """Опросить источник сейчас (тиком или по команде); ошибка — в журнал и в состояние опроса, повтор в следующий тик
        (после 429 — через ``Retry-After``)."""
        rule = rule or self.rules().get(source)
        connector = self.connector(source)
        if rule is None or connector is None:
            raise TriggerError(f"Источник «{source}» не настроен: нужен коннектор с разделом inbound", code="trigger.disabled")
        started = iso(now(), ms=False)
        since = self.db.get_setting(self._key(source, SETTING_SINCE)) or (iso(rule.since, ms=False) if rule.since is not None else None) or started
        try:
            parsed = await connector.triggers(since, filter=rule.filter)
        except ConnectorError as exc:
            self._due[source] = now() + max(rule.poll_s, float(getattr(exc, "retry_after", 0) or 0))
            self.db.set_setting(self._key(source, SETTING_ERROR), str(exc)[:300])
            log.warning("Опрос не удался", source=source, error=str(exc))
            return 0
        self.db.set_setting(self._key(source, SETTING_SINCE), started)
        self.db.set_setting(self._key(source, SETTING_ERROR), "")
        created = 0
        for delivery, kind, data in sorted(parsed, key=lambda item: str(item[2].get("updated") or "")):
            if self.process(source, rule, (delivery, kind, data), EVENT_POLL)["status"] == "accepted":
                created += 1
        return created

    # --- фон -------------------------------------------------------------------------------------------------------------
    def _done(self, task: asyncio.Task[Any]) -> None:
        self._runs.discard(task)

    async def wait(self) -> None:
        if self._runs:
            await asyncio.gather(*self._runs, return_exceptions=True)


def _event(row: Any) -> InboundEvent:
    try:
        payload = json.loads(row["payload"] or "{}")
    except ValueError:
        payload = {}
    return InboundEvent(str(row["id"]), str(row["source"]), str(row["kind"] or ""), payload if isinstance(payload, dict) else {}, str(row["task_id"] or ""), float(row["received_at"] or 0))


def _since(value: Any) -> float | None:
    """Начало опроса из настройки: ISO 8601 или число; пусто — момент включения."""
    if value in (None, ""):
        return None
    try:
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else parse_iso(str(value))
    except (TypeError, ValueError):
        return None


__all__ = ["DEFAULT_EVENTS", "DEFAULT_PROMPT", "EVENT_POLL", "EVENT_WEBHOOK", "FIELDS", "InboundEvent", "SIGNATURE_HEADERS", "TriggerError", "TriggerRule", "TriggerService", "signature_ok", "words"]
