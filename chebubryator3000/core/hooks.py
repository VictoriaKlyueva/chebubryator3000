"""Хуки событий (FR-EXT-005, FR-FW-020): контракт, совместимый с распространённым, и декларативные хуки фреймворков.

События цикла — ``session.start``, ``user.prompt``, ``tool.pre``, ``tool.post``, ``stop``, ``pre.compact`` — цикл вызывает
синхронно, и часть из них блокирует (``tool.pre``, ``stop``, ``pre.compact``): код возврата 2 = блок, вывод — причина.
Остальные события приходят из журнала (``task.awaiting_human``, ``gate.failed``, ``task.blocked``, ``outbox.failed``…) —
хук слушает шину событий ядра. Имена принимаются и в распространённом написании (``PreToolUse``, ``Stop``…).

Хук-команда исполняется только в песочнице; вход — файл JSON, его путь передаётся последним аргументом и в переменной
``CHEBUBRYATOR3000_HOOK_INPUT`` (песочница не передаёт stdin). Команда списком аргументов собирается под профиль shell внутри песочницы
(``argv: [python, hooks/lint.py]``), строкой — пишется для shell внутри песочницы сразу. Вывод ``user.prompt`` становится
дополнительным контекстом разговора. Доверие: хуки проекта (``.chebubryator3000/hooks.json``) работают только в доверенной
папке и только пока файл не менялся с момента одобрения человеком (хэш).
Декларативный хук фреймворка — «событие → действие»: уведомление, предложение в аутбокс, задача; ``after: N`` — не раньше
N-го случая подряд, ``include`` — что из контекста приложить (``report``, ``diff``).
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chebubryator3000.core.errors import Chebubryator3000Error, HumanOnly, NotFound
from chebubryator3000.core.events import SYSTEM_ACTOR, Event
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.jsonutil import text_sha256
from chebubryator3000.core.paths import write_text_atomic
from chebubryator3000.core.shellquote import shell_command
from chebubryator3000.core.tasks import FREE_REQUEST
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.tools.base import ToolContext

log = get_logger("hooks")

HOOK_ALIASES: dict[str, str] = {"PreToolUse": "tool.pre", "PostToolUse": "tool.post", "Stop": "stop", "SessionStart": "session.start", "UserPromptSubmit": "user.prompt", "PreCompact": "pre.compact"}
BLOCKING: frozenset[str] = frozenset({"tool.pre", "stop", "pre.compact"})
JOURNAL_EVENTS: dict[tuple[str, str], str] = {
    ("procedure", "waiting"): "task.awaiting_human",
    ("procedure", "blocked"): "task.blocked",
    ("procedure", "finished"): "run.finished",
    ("outbox", "awaiting_approval"): "outbox.awaiting_approval",
    ("outbox", "sent"): "outbox.sent",
    ("outbox", "failed"): "outbox.failed",
    ("interaction", "requested"): "approval.requested",
    ("task", "gate_passed"): "task.done",
    ("framework", "activated"): "framework.activated",
}
PROJECT_FILE = ".chebubryator3000/hooks.json"
OUTPUT_LIMIT = 4_000
DIFF_LIMIT = 50
INPUT_ENV = "CHEBUBRYATOR3000_HOOK_INPUT"
JOURNAL_TYPES: frozenset[str] = frozenset({"procedure", "outbox", "interaction", "task", "framework", "gate"})
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\}")


def canonical(name: str) -> str:
    return HOOK_ALIASES.get(name, name.strip())


@dataclass(slots=True)
class HookSpec:
    event: str
    source: str  # config | project | framework:<id>@<version>
    matcher: str = ""  # шаблон имени инструмента (для tool.pre / tool.post)
    command: str = ""  # строка команды для shell внутри песочницы
    argv: list[str] = field(default_factory=list)  # команда списком — собирается с экранированием под профиль shell
    timeout_s: float = 60.0
    after: int = 1
    include: list[str] = field(default_factory=list)
    notify: list[str] = field(default_factory=list)
    text: str = ""
    outbox: dict[str, Any] = field(default_factory=dict)
    create_task: dict[str, Any] = field(default_factory=dict)

    @property
    def ref(self) -> str:
        """Чем один хук отличается от другого с тем же событием (счётчик ``after`` ведётся на эту строку)."""
        if self.command or self.argv:
            return self.command or " ".join(self.argv)
        return json.dumps({"notify": self.notify, "outbox": self.outbox, "create_task": self.create_task, "text": self.text}, ensure_ascii=False, sort_keys=True)


@dataclass(slots=True)
class HookOutcome:
    ran: int = 0
    blocked: bool = False
    reason: str = ""
    context: str = ""  # вывод хука: дополнительный контекст
    results: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"ran": self.ran, "blocked": self.blocked, "reason": self.reason, "context": self.context, "results": self.results}


def hook_from(data: dict[str, Any], event: str, source: str, matcher: str = "") -> HookSpec:
    """Описание хука: плоское (``{matcher, command, timeout_s, notify, outbox, create_task}``) или из манифеста."""
    raw = data.get("command") or data.get("argv") or ""
    return HookSpec(
        event=canonical(str(data.get("on") or event)),
        source=source,
        matcher=str(data.get("matcher") or matcher or ""),
        command=raw if isinstance(raw, str) else "",
        argv=[str(item) for item in raw] if isinstance(raw, list) else [],
        timeout_s=float(data.get("timeout_s") or 60.0),
        after=max(1, int(data.get("after") or 1)),
        include=[str(item) for item in data.get("include") or []],
        notify=[str(channel) for channel in data.get("notify") or []],
        text=str(data.get("text") or ""),
        outbox=dict(data.get("outbox") or {}),
        create_task=dict(data.get("create_task") or {}),
    )


def hooks_from_file(data: dict[str, Any], source: str) -> list[HookSpec]:
    """Файл хуков: ``{hooks: {PreToolUse: [{matcher, hooks: [{command}]}]}}`` — как в распространённом контракте;
    плоские записи с ``command`` прямо в matcher-блоке тоже принимаются."""
    result: list[HookSpec] = []
    for name, entries in ((data or {}).get("hooks") or {}).items():
        for entry in entries or []:
            if not isinstance(entry, dict):
                continue
            inner = entry.get("hooks") if isinstance(entry.get("hooks"), list) else [entry]
            for item in inner:
                if isinstance(item, dict) and (item.get("command") or item.get("argv") or item.get("notify") or item.get("create_task") or item.get("outbox")):
                    result.append(hook_from(item, canonical(str(name)), source, matcher=str(entry.get("matcher") or "")))
    return result


def render(text: str, context: dict[str, Any]) -> str:
    """Подставить поля контекста в текст хука: ``Изменение «{change}» принято``; через точку — выходы шагов
    (``{steps.create_epic.key}``). Отсутствующее поле остаётся как было."""
    def value(match: re.Match[str]) -> str:
        current: Any = context
        for part in match.group(1).split("."):
            if not isinstance(current, dict) or part not in current:
                return match.group(0)
            current = current[part]
        return str(current)

    return _PLACEHOLDER.sub(value, text)


def fingerprint(root: Path) -> str:
    """Хэш файла хуков проекта — «доверие по хэшу»: изменился файл — нужно новое одобрение."""
    path = Path(root) / PROJECT_FILE
    return text_sha256(path.read_text("utf-8")) if path.is_file() else ""


class HookService:
    def __init__(self, core: Any) -> None:
        self.core = core
        self._streaks: dict[tuple[str, str, str], int] = {}
        self._subscription: Any = None
        self._listener: asyncio.Task[None] | None = None

    # --- какие хуки действуют -------------------------------------------------------------------------------------
    def definitions(self, session_id: str, *, root: Path | None = None, trusted: bool = False) -> list[HookSpec]:
        """Хуки сессии: владельца (config.yaml), доверенного проекта с одобренным файлом, действующих фреймворков."""
        hooks: list[HookSpec] = []
        for name, entries in (self.core.config.hooks or {}).items():
            if isinstance(entries, list):
                hooks.extend(hooks_from_file({"hooks": {name: entries}}, "config"))
        plugins = getattr(self.core, "plugins", None)
        if plugins is not None:  # хуки установленных расширений — уровень владельца: действуют во всех сессиях
            hooks.extend(plugins.hook_specs())
        if root is not None and trusted:
            path = Path(root) / PROJECT_FILE
            if path.is_file():
                digest = fingerprint(root)
                approved = self.core.db.get_setting(self._approval_key(root))
                if approved == digest:
                    try:
                        hooks.extend(hooks_from_file(json.loads(path.read_text("utf-8")), "project"))
                    except ValueError:
                        log.warning("Файл хуков проекта не разбирается", path=str(path))
                else:
                    log.info("Хуки проекта не одобрены или изменились: не выполняются", path=str(path))
        if session_id:
            for item in self.core.frameworks.effective(session_id, project_id=self.core.project_id_of(session_id)):
                for data in item.manifest.get("hooks") or []:
                    if isinstance(data, dict) and data.get("on"):
                        hooks.append(hook_from(data, canonical(str(data["on"])), f"framework:{item.ref}"))
        return hooks

    def _approval_key(self, root: Path) -> str:
        """Ключ одобрения — по пути корня проекта: не зависит от того, зарегистрирован ли проект на момент одобрения."""
        return f"hooks:{Path(root).resolve()}"

    def approve_project(self, root: Path, by: Any) -> str:
        """Человек одобряет текущий файл хуков проекта (по хэшу); изменившийся файл снова ждёт одобрения."""
        if by.kind != "human":
            raise HumanOnly("Одобрить хуки проекта может только человек")
        digest = fingerprint(root)
        if not digest:
            raise NotFound(f"В {root} нет файла {PROJECT_FILE}")
        self.core.db.set_setting(self._approval_key(root), digest)
        self.core.audit.record("hooks.approved", actor=by, object=str(Path(root).resolve()), detail={"fingerprint": digest})
        return digest

    # --- исполнение ------------------------------------------------------------------------------------------------
    async def run(self, event: str, context: dict[str, Any], ctx: ToolContext, *, root: Path | None = None, trusted: bool = False) -> HookOutcome:
        """Выполнить хуки события: декларативные действия и команды в песочнице. Ошибка хука не роняет ядро;
        блокирующий хук без песочницы блокирует действие (fail-closed)."""
        outcome = HookOutcome()
        hooks = [hook for hook in self.definitions(ctx.session_id, root=root, trusted=trusted) if hook.event == event and (not hook.matcher or event not in ("tool.pre", "tool.post") or fnmatch.fnmatchcase(str(context.get("tool") or ""), hook.matcher))]
        if not hooks:
            return outcome
        payload = {**context, "event": event, "session_id": ctx.session_id, "task_id": ctx.task_id, "run_id": ctx.run_id, "cwd": str(ctx.root)}
        for hook in hooks:
            key = (ctx.session_id, hook.source, f"{hook.event}:{hook.ref}")
            count = self._streaks.get(key, 0) + 1
            self._streaks[key] = count
            if count < hook.after:
                continue
            try:
                outcome.results.append(await self._one(hook, {**payload, "streak": count}, ctx))
            except Exception as exc:  # noqa: BLE001 - упавший хук не должен ронять ход
                log.warning("Хук упал", event=event, source=hook.source, error=str(exc))
                outcome.results.append({"source": hook.source, "error": f"{type(exc).__name__}: {exc}"})
        outcome.ran = len(outcome.results)
        for record in outcome.results:
            if record.get("blocked"):
                outcome.blocked, outcome.reason = True, str(record.get("reason") or "заблокировано хуком")
            if record.get("context"):
                outcome.context = (outcome.context + "\n\n" if outcome.context else "") + str(record["context"])
        return outcome

    async def _one(self, hook: HookSpec, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        if "report" in hook.include:
            payload["report"] = str(payload.get("report") or payload.get("evidence") or payload.get("reason") or "")[-OUTPUT_LIMIT:]
        if "diff" in hook.include:
            payload["diff"] = await self._changes(ctx)
        record: dict[str, Any] = {"source": hook.source, "event": hook.event}
        text = render(hook.text or str(hook.outbox.get("text") or ""), payload)  # текст — общий для уведомления и действия
        if hook.notify:
            note = self.core.notifications.notify("info", (text or f"Событие {hook.event}").strip()[:2000], session_id=ctx.session_id or None, task_id=ctx.task_id, deliver_to=[*hook.notify], data={"hook": hook.event, "source": hook.source})
            record["notified"] = note.id
        if hook.outbox:
            target = dict(hook.outbox)
            connector_name, action_name = str(target.get("connector") or ""), str(target.get("action") or "")
            args = {key: render(str(value), payload) for key, value in (target.get("args") or {}).items()}
            if text:
                owned = self.core.connectors.own(f"{connector_name}.{action_name}") if self.core.connectors is not None else None
                properties = ((owned[0].action(owned[1]).parameters or {}).get("properties") or {}) if owned else {}
                fields = [key for key in ("text", "body") if key in properties] or ["text", "body"]  # текст ложится в поле, которое принимает действие
                for key in fields:
                    args.setdefault(key, text)
            if self.core.outbox is not None:
                submission = await self.core.outbox.submit(ctx, connector_name, action_name, args, gate="auto")
                record["outbox"] = submission.item.id
                record["outbox_status"] = submission.item.status
        if hook.create_task:
            spec = dict(hook.create_task)
            task = self.core.tasks.create(goal=render(str(spec.get("goal") or spec.get("title") or hook.event), payload), session_id=ctx.session_id, actor=SYSTEM_ACTOR, kind=str(spec.get("kind") or FREE_REQUEST), title=render(str(spec.get("title") or ""), payload) or None, project_id=ctx.project_id, parent_id=ctx.task_id if spec.get("child", True) else None)
            record["task"] = task.id
        if hook.command or hook.argv:
            record.update(await self._command(hook, payload, ctx))
        self.core.events.append("hook", ctx.session_id, SYSTEM_ACTOR, {"kind": "ran", **record}, task_id=ctx.task_id, run_id=ctx.run_id)
        return record

    async def _changes(self, ctx: ToolContext) -> list[str]:
        try:
            status = await self.core.workspace.status(ctx.root)
            return [str(item) for item in (status.get("changes") or [])][:DIFF_LIMIT]
        except Chebubryator3000Error:
            return []

    async def _command(self, hook: HookSpec, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        """Команда хука — в песочнице от корня рабочей области; вход — файл JSON (путь — последний аргумент и
        переменная ``CHEBUBRYATOR3000_HOOK_INPUT``); код 2 — блок."""
        if not await self.core.sandbox.available():
            record = {"error": "песочница недоступна: команда хука не исполнена"}
            if hook.event in BLOCKING:
                record.update(blocked=True, reason="Блокирующий хук не исполнен: песочница недоступна (fail-closed)")
            return record
        path = ctx.root / ".chebubryator3000" / "hooks" / f"{new_id('hook')}.json"
        write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=1, default=str))
        relative = Path(os.path.relpath(path, ctx.root)).as_posix()  # путь от корня рабочей области: одинаков на хосте и в контейнере
        command = shell_command(hook.argv or hook.command, await self.core.sandbox.command_profile(), relative)  # профиль shell внутри песочницы, не на хосте
        try:
            run = await self.core.sandbox.execute(self.core.sandbox.request(command, cwd=ctx.root, step=f"hook:{hook.event}", env={INPUT_ENV: relative}, timeout_s=hook.timeout_s), ctx)
        finally:
            path.unlink(missing_ok=True)
        text = " ".join(part for part in (run.stdout.strip(), run.stderr.strip()) if part)[:OUTPUT_LIMIT]
        record: dict[str, Any] = {"exit_code": run.exit_code, "timed_out": run.timed_out}
        if run.exit_code == 2 and hook.event in BLOCKING:
            record.update(blocked=True, reason=text or f"Хук {hook.source} заблокировал {hook.event}")
        elif text:
            record["context"] = text
        return record

    # --- события журнала ---------------------------------------------------------------------------------------------
    def attach(self) -> None:
        """Подписаться на события журнала (процедуры, гейты, задачи, аутбокс) без фонового слушателя — обработка через ``drain()``."""
        if self._subscription is None:
            self._subscription = self.core.bus.subscribe(lambda event: event.type in JOURNAL_TYPES)

    def start(self) -> None:
        """Слушать журнал: события процедур, гейтов, задач и аутбокса превращаются в события хуков."""
        self.attach()
        if self._listener is None or self._listener.done():
            self._listener = asyncio.get_running_loop().create_task(self._listen())

    async def _listen(self) -> None:
        assert self._subscription is not None
        while True:
            event = await self._subscription.queue.get()
            try:
                await self.handle(event)
            except Exception:  # noqa: BLE001 - фон не должен ронять ядро
                log.exception("Хук по событию журнала упал", event=event.type)

    async def drain(self) -> int:
        """Обработать всё накопленное в шине сейчас (тесты, завершение работы); возвращает число обработанных событий."""
        processed = 0
        if self._subscription is None:
            return processed
        while not self._subscription.queue.empty():
            event = self._subscription.queue.get_nowait()
            await self.handle(event)
            processed += 1
        return processed

    async def handle(self, event: Event) -> HookOutcome | None:
        name = journal_name(event)
        if name is None or not event.session_id:
            return None
        session = self.core.sessions.get(event.session_id)
        if session is None:
            return None
        root = Path(session.cwd or Path.cwd()).resolve()
        project = self.core.projects.resolve(root)
        ctx = ToolContext(run_id=event.run_id or "", session_id=session.id, task_id=event.task_id, cwd=root, actor=SYSTEM_ACTOR, services=self.core, project_id=session.project_id, step="hook")
        return await self.run(name, journal_context(self.core, event, name), ctx, root=root, trusted=bool(project and project.trusted))

    async def stop(self) -> None:
        if self._listener is not None and not self._listener.done():
            self._listener.cancel()
            await asyncio.gather(self._listener, return_exceptions=True)
        if self._subscription is not None:
            self.core.bus.unsubscribe(self._subscription)
        self._listener = self._subscription = None


def journal_name(event: Event) -> str | None:
    """Имя события хука по событию журнала: гейты — по вердикту, HITL — ``node.<узел>.<вердикт>``."""
    kind = str(event.payload.get("kind") or "")
    if event.type == "procedure" and kind == "node_finished":
        if event.payload.get("node_kind") == "gate":
            verdict = str(event.payload.get("verdict") or "")
            return "gate.passed" if verdict == "pass" else "gate.failed" if verdict in ("fail", "rejected") else None
        if event.payload.get("node_kind") == "hitl":
            return f"node.{event.payload.get('node')}.{event.payload.get('verdict')}"
    if event.type == "gate" and kind == "stop_gate":
        return "gate.passed" if event.payload.get("passed") else "gate.failed"
    return JOURNAL_EVENTS.get((event.type, kind))


def journal_context(core: Any, event: Event, name: str) -> dict[str, Any]:
    """Контекст события журнала: полезная нагрузка плюс понятные поля — задача, узел, отчёт (доказательство гейта —
    из записи шага), входы экземпляра процедуры (``{change}``, ``{goal}``…)."""
    payload = event.payload or {}
    task = core.tasks.get(event.task_id) if event.task_id else None
    context: dict[str, Any] = {"payload": {key: value for key, value in payload.items() if key != "interaction"}}
    context.update(task=task.title if task is not None else "", node=payload.get("node") or "", procedure=payload.get("procedure") or "", reason=payload.get("reason") or payload.get("error") or "")
    run_id = str(payload.get("procedure_run") or "")
    run = core.procedures.get(run_id) if run_id and core.procedures is not None else None
    if run is not None:
        context.update(run.inputs)
        context["inputs"] = run.inputs
    report = str(payload.get("evidence") or payload.get("report") or "")
    if run is not None and payload.get("node"):
        records = [step for step in core.procedures.steps(run_id) if step["node_id"] == payload["node"]]
        outputs = (records[-1]["outputs"] if records else {}) or {}
        report = report or str(outputs.get("evidence") or outputs.get("report") or "")
    context["report"] = report[-OUTPUT_LIMIT:]
    if run is not None:
        context["steps"] = {step["node_id"]: step["outputs"] for step in core.procedures.steps(run_id)}  # выходы шагов: {steps.<узел>.<поле>}
    if name.startswith("outbox."):
        item = core.outbox.get(str(payload.get("item") or "")) if core.outbox is not None else None
        if item is not None:
            context.update(connector=item.connector, action=item.action, idempotency_key=item.idempotency_key)
    return context


__all__ = ["BLOCKING", "HOOK_ALIASES", "HookOutcome", "HookService", "HookSpec", "canonical", "fingerprint", "hook_from", "hooks_from_file", "journal_context", "journal_name", "render", "shell_command"]
