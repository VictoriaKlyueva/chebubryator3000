"""Точка входа ``chebubryator3000``: разбор аргументов, подключение к ядру (демона нет — запускает его), выполнение команды.
Без подкоманды — диалог; остальные команды — тонкие вызовы контракта ядра. Подробная справка: ``chebubryator3000 help``."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any

from chebubryator3000 import NAME, TAGLINE, __version__
from chebubryator3000.cli import commands as base
from chebubryator3000.cli.admin_cmds import CALLS, Call, o
from chebubryator3000.cli.chat import MODES, Chat, Lines
from chebubryator3000.cli.render import IO, table, when
from chebubryator3000.cli.setup import MODES, PROVIDERS, gateway_check, gateway_key, gateway_start, gateway_status, gateway_stop, setup
from chebubryator3000.core import doctor
from chebubryator3000.core.diagnostics import automaton_report, render_automaton
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.errors import Chebubryator3000Error, NotFound
from chebubryator3000.core.jsonutil import json_dumps
from chebubryator3000.core.paths import Home
from chebubryator3000.core.service import CoreService, connect, endpoint_url, read_endpoint, running_endpoint, start_daemon, stop_daemon

TOP_LEVEL: set[str] = set()


class Ctx:
    """Контекст одного вызова: ядро (или None для команд без ядра), аргументы, вывод, каталог владельца."""

    def __init__(self, core: Any, ns: argparse.Namespace, io: IO, home: Home, options: dict[str, Any] | None = None) -> None:
        self.core, self.ns, self.io, self.home = core, ns, io, home
        self.options = options or {}

    def show(self, value: Any, render: Any = None) -> int:
        """Скрипту — JSON, человеку — ``render``."""
        self.io.data(value, lambda: self.io.line((render or base.pretty)(value)))
        return 0


# --- сессия по умолчанию ----------------------------------------------------------------------------------------------------


async def session_for(ctx: Ctx, *, create: bool = False) -> str:
    """``--session`` или последняя сессия текущей папки; с ``create`` — новая, если подходящей нет."""
    if ctx.ns.session:
        return ctx.ns.session
    root = Path(ctx.ns.cwd or ".").resolve()
    for row in await ctx.core.list_sessions(limit=50):
        if row.get("cwd") and Path(row["cwd"]).resolve() == root:
            return row["id"]
    if not create:
        raise NotFound("Нет сессии для этой папки — укажите --session или начните диалог: chebubryator3000", code="session.none")
    return (await ctx.core.create_session(cwd=str(root), interface="cli", title=root.name or "сессия"))["id"]


def _tty(options: dict[str, Any]) -> bool:
    return bool(options.get("interactive", sys.stdin.isatty()))


# --- диалог и его разновидности ---------------------------------------------------------------------------------------------


async def cmd_chat(ctx: Ctx) -> int:
    lines = ctx.options.get("lines_obj")  # диалог после выбора сессии: тот же поток ввода, а не второй
    if lines is None:
        source = ctx.options.get("lines")
        lines = Lines(source, interactive=_tty(ctx.options) if source is None else False)
        lines.start()
    chat = Chat(ctx.core, ctx.io, lines=lines, cwd=Path(ctx.ns.cwd) if ctx.ns.cwd else None, session_id=ctx.ns.session, mode=MODES.get(ns_mode, ns_mode) if (ns_mode := getattr(ctx.ns, "mode", None)) else None, alias=ctx.ns.model)
    await chat.start()
    if lines.interactive:
        ctx.io.line(chat.banner(await ctx.core.status(wait=True)))
    return await chat.run(" ".join(ctx.ns.text) if getattr(ctx.ns, "text", None) else None)


async def cmd_send(ctx: Ctx) -> int:
    """Одно сообщение и ответ текстом — для скриптов и каналов; строки ввода во время хода — ответы на запросы."""
    session = await session_for(ctx, create=True)
    lines = Lines(list(ctx.options.get("lines") or []), interactive=False)
    chat = Chat(ctx.core, ctx.io, lines=lines, session_id=session, mode=MODES.get(ctx.ns.mode, ctx.ns.mode) if ctx.ns.mode else None, alias=ctx.ns.model, queue=bool(ctx.ns.queue))
    await chat.start()
    return await chat.run(ctx.ns.text)


async def cmd_run(ctx: Ctx) -> int:
    """Headless: одно задание, события журнала и потока — по JSON на строку, последняя строка — итог."""
    session = await session_for(ctx, create=True)
    before = (await ctx.core.get_session(session)).get("last_seq") or 0
    started = await ctx.core.submit_message(session, ctx.ns.text, interface="api", alias=ctx.ns.model)
    async for event in ctx.core.stream(session, after=before, run_id=started["run_id"]):
        if not ctx.ns.text_only:
            ctx.io.line(json_dumps(event))
    final = await ctx.core.wait_run(started["run_id"])
    if ctx.ns.text_only:
        ctx.io.line(final["text"])
    else:
        ctx.io.line(json_dumps({"type": "result", "run_id": started["run_id"], "session_id": session, "status": final["status"], "stop_reason": final["stop_reason"], "text": final["text"], "usage": final.get("usage"), "agency": final.get("agency")}))
    return 0 if final["status"] == "completed" else 1


async def cmd_resume(ctx: Ctx) -> int:
    rows = await ctx.core.list_sessions(limit=30)
    selector = ctx.ns.selector
    if not selector:
        ctx.io.line(table([{"№": index, "сессия": row.get("title") or "без названия", "id": row["id"], "режим": row.get("mode"), "создана": when(row.get("created_at")), "папка": row.get("cwd") or ""} for index, row in enumerate(rows, 1)], [("№", "№"), ("сессия", "сессия"), ("режим", "режим"), ("создана", "создана"), ("id", "id"), ("папка", "папка")]))
        source = ctx.options.get("lines")
        if source is not None:  # канал: первая строка — номер, остальные — реплики диалога
            selector, rest = (source[0] if source else ""), source[1:]
            ctx.options = {**ctx.options, "lines": rest}
        else:
            lines = Lines(None, interactive=_tty(ctx.options))
            lines.start()
            ctx.io.write("номер сессии › ")
            selector = (await lines.get() or "").strip()
            ctx.options = {**ctx.options, "lines_obj": lines}
        if not selector:
            return 0
    chosen = next((row for row in rows if row["id"] == selector or str(rows.index(row) + 1) == selector), None)
    if chosen is None:
        ctx.io.err(f"✗ сессия «{selector}» не найдена")
        return 1
    ctx.ns.session = chosen["id"]
    return await cmd_chat(ctx)


# --- сессии, задачи, запросы, уведомления -----------------------------------------------------------------------------------


async def cmd_sessions_close(ctx: Ctx) -> int:
    return ctx.show(await ctx.core.close_session(ctx.ns.id), lambda s: f"сессия {s.get('id')} закрыта")


async def cmd_board(ctx: Ctx) -> int:
    return ctx.show(await ctx.core.board(ctx.ns.project), lambda board: "\n\n".join(f"{status}:\n" + "\n".join(f"  {row.get('id')}  {row.get('title') or row.get('goal')}" for row in rows) for status, rows in board.items()))


async def cmd_why(ctx: Ctx) -> int:
    return await base.why(ctx, await session_for(ctx, create=True), ctx.ns.tool, ctx.ns.args)


async def cmd_undo(ctx: Ctx) -> int:
    return await base.conversation(ctx, "undo", ctx.ns.session or await session_for(ctx), ctx.ns.turns)


async def cmd_retry(ctx: Ctx) -> int:
    return await base.conversation(ctx, "retry", ctx.ns.session or await session_for(ctx))


async def cmd_branch(ctx: Ctx) -> int:
    return await base.conversation(ctx, "branch", ctx.ns.session or await session_for(ctx), title=ctx.ns.title)


async def cmd_turns(ctx: Ctx) -> int:
    return await base.conversation(ctx, "turns", ctx.ns.session or await session_for(ctx))


async def cmd_notifications_read(ctx: Ctx) -> int:
    return ctx.show(await ctx.core.mark_read(list(ctx.ns.ids) or None), lambda value: f"прочитано: {value.get('read')}")


async def cmd_secret_set(ctx: Ctx) -> int:
    value = ctx.ns.value or (getpass.getpass(f"{ctx.ns.name} (не выводится): ").strip() if sys.stdin.isatty() else "")
    if not value:
        ctx.io.err("Нужен --value или терминал для скрытого ввода")
        return 2
    return ctx.show(await ctx.core.admin("secret", "set", {"name": ctx.ns.name, "value": value}), lambda saved: f"секрет {saved.get('name')} сохранён")


# --- эталонный автомат, веб, демон, шлюз, установка, диагностика --------------------------------------------------------------


async def cmd_automaton(ctx: Ctx) -> int:
    """Прогнать таблицу проверочных реплик через ядро (FR-UI-011, FR-UI-023): каждая реплика должна совпасть и пройти
    проверку кодом, уровень агентности — L0."""
    return ctx.show(await automaton_report(ctx.core, cwd=ctx.ns.cwd or "", interface="cli"), render_automaton)


async def cmd_web(ctx: Ctx) -> int:
    """Открыть интерфейс одной командой (FR-UI-025): ядро к этому моменту уже работает — его подняла общая подготовка
    команды, если оно не отвечало; адрес страницы с ключом доступа печатается, ``--open`` или настройка открывают браузер."""
    endpoint = read_endpoint(ctx.home) or {}
    url = endpoint_url(endpoint) + "/?token=" + str(endpoint.get("token") or "")
    ctx.io.line(f"{NAME} — веб-интерфейс: {url}")
    if ctx.ns.open or CoreConfig.load(ctx.home).web.open_browser:
        webbrowser.open(url)
    return 0


async def cmd_daemon(ctx: Ctx) -> int:
    action = ctx.ns.action
    if action == "run":
        service = CoreService(CoreConfig.load(ctx.home))  # по команде перезапуска служба сама поднимет новый демон (FR-UI-020)
        ready = None if ctx.ns.quiet else lambda info: ctx.io.line(f"ядро работает: {info['url']} (pid {info['pid']}); остановка — Ctrl+C или chebubryator3000 daemon stop")
        await service.serve(on_ready=ready)
        return 0
    if action == "start":
        active = await running_endpoint(ctx.home) or await start_daemon(ctx.home)
        ctx.io.line(f"ядро работает: {endpoint_url(active)} (pid {active.get('pid')})")
        return 0
    if action in ("stop", "restart"):
        result = await stop_daemon(ctx.home)
        if action == "stop":
            ctx.io.line("ядро остановлено" if result.get("stopped") else f"ядро не отвечало ({result.get('reason')})")
            return 0
        active = await start_daemon(ctx.home)
        ctx.io.line(f"ядро перезапущено: {endpoint_url(active)} (pid {active.get('pid')})")
        return 0
    active = await running_endpoint(ctx.home)
    if active is None:
        ctx.io.line("ядро не запущено — chebubryator3000 daemon start")
        return 1
    ctx.io.line(f"ядро работает: {endpoint_url(active)} (pid {active.get('pid')}, с {when(active.get('started_at'))})")
    return 0


async def cmd_gateway(ctx: Ctx) -> int:
    """Шлюз модели: состояние, ключ, проверка связи (FR-LLM-015). Процесс LiteLLM Proxy — только в режиме ``litellm``;
    в прямом режиме ядро говорит с провайдером само, и start/stop ничего не делают (FR-LLM-014)."""
    action = ctx.ns.action
    if action == "start":
        return gateway_start(ctx.home, ctx.io, detach=bool(ctx.ns.detach))
    if action == "stop":
        return gateway_stop(ctx.home, ctx.io)
    if action == "restart":
        gateway_stop(ctx.home, ctx.io)
        return gateway_start(ctx.home, ctx.io, detach=True)
    if action == "url":
        ctx.io.line(CoreConfig.load(ctx.home).gateway.url)
        return 0
    if action == "key":
        return gateway_key(ctx.home, ctx.ns.provider, ctx.ns.value or "", ctx.io)
    if action == "check":
        return await gateway_check(ctx.home, ctx.io, url=ctx.ns.url, key=ctx.ns.key, provider=ctx.ns.provider)
    return await gateway_status(ctx.home, ctx.io)


async def cmd_setup(ctx: Ctx) -> int:
    return await setup(ctx.home, ctx.io, provider=ctx.ns.provider, model=ctx.ns.model, key=ctx.ns.key or "", budget=ctx.ns.budget or "", trust=ctx.ns.trust, cwd=Path(ctx.ns.cwd) if ctx.ns.cwd else None, answers=ctx.options.get("lines"), check=not ctx.ns.no_check, launch=ctx.options.get("launch", True), mode=ctx.ns.mode, url=ctx.ns.url, embed_provider=ctx.ns.embed_provider, embed_model=ctx.ns.embed_model)


async def cmd_doctor(ctx: Ctx) -> int:
    """Проверка установки (FR-UI-017, FR-UI-023): интерпретатор, каталог, конфигурация, шлюз и ключ, песочница, ядро —
    каждая проверка объясняет, что не так и что сделать. ``--offline`` — не обращаться к провайдеру."""
    sandbox = None
    active = await running_endpoint(ctx.home)
    if active is not None:
        try:
            core = await connect(ctx.home, launch=False)
            try:
                sandbox = (await core.status(wait=True)).get("sandbox")
            finally:
                await core.close()
        except Chebubryator3000Error:
            pass  # ядро остановилось, пока шла проверка, — строка «ядро» ниже скажет об этом
    report = await doctor.examine(ctx.home, network=not ctx.ns.offline, sandbox=sandbox)
    detail = f"{endpoint_url(active)} (pid {active.get('pid')})" if active else "не запущено — поднимется при первом обращении"
    report["checks"].append({"name": "ядро", "ok": True, "detail": detail, "hint": "", "level": "info"})
    ctx.show(report, doctor.render)
    return 0 if report["ok"] else 1


async def cmd_desktop(ctx: Ctx) -> int:
    """Окно приложения (FR-UI-024): ядро поднимается само, интерфейс открывается окном без панелей браузера.
    ``--shortcut`` добавляет ярлык меню «Пуск» (с ``--desktop`` — и на рабочий стол), ``--remove-shortcut`` убирает.
    Ядро не поднялось — причина и хвост журнала демона (FR-UI-017)."""
    from chebubryator3000 import desktop

    if ctx.ns.remove_shortcut:
        removed = desktop.remove_shortcut(ctx.home, desktop=bool(ctx.ns.desktop))["removed"]
        ctx.show({"removed": removed}, lambda value: "ярлык удалён: " + ", ".join(value["removed"]) if value["removed"] else "ярлыка не было")
    if ctx.ns.shortcut:
        ctx.show(desktop.create_shortcut(ctx.home, desktop=bool(ctx.ns.desktop)), lambda made: "\n".join(f"  ✓ ярлык: {path}" for path in made["created"]))
    if ctx.ns.no_window or (ctx.ns.remove_shortcut and not ctx.ns.shortcut):
        return 0
    result = await desktop.launch(ctx.home, open_window=ctx.options.get("open_window"))
    ctx.show(result, desktop_report)
    return 0 if result["ok"] else 1  # окно с причиной открылось, но для сценария запуск не удался


def desktop_report(result: dict[str, Any]) -> str:
    if not result["ok"]:
        return "\n".join([f"✗ {result['error']}", *(f"  {line}" for line in result.get("log") or []), "выполните chebubryator3000 doctor — он объяснит, чего не хватает"])
    window = "окно приложения (" + result["browser"] + ")" if result["window"] else "окно браузера по умолчанию (Edge или Chrome не найдены — окно без панелей недоступно)"
    return f"{NAME} — {window}\nядро: {result['endpoint']} (pid {result.get('pid')})\nинтерфейс: {result['url']}"


async def cmd_acp(ctx: Ctx) -> int:
    from chebubryator3000.acp import serve

    return await serve(ctx.home)


async def write_export(ctx: Ctx, *, session_id: str = "", task_id: str = "") -> int:
    """Журнал, ходы, запросы и трассы — JSON-файл в ``~/.chebubryator3000/exports`` (или ``--out``); ``--json`` — пакет на stdout."""
    bundle = await ctx.core.export(session_id, task_id=task_id)
    if ctx.io.json_mode:
        return ctx.show(bundle)
    target = Path(ctx.ns.out) if ctx.ns.out else ctx.home.exports_dir / f"{session_id or task_id}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(bundle, ensure_ascii=False, indent=1)
    target.write_text(payload, encoding="utf-8")
    ctx.io.line(f"экспорт: {target} · событий {len(bundle['events'])} · ходов {len(bundle['runs'])} · запросов {len(bundle['interactions'])} · трасс {len(bundle['traces'])} · {len(payload.encode('utf-8')) / 1024:.0f} КБ")
    return 0


async def cmd_sessions_export(ctx: Ctx) -> int:
    return await write_export(ctx, session_id=ctx.ns.id)


async def cmd_tasks_export(ctx: Ctx) -> int:
    return await write_export(ctx, task_id=ctx.ns.id)


async def cmd_help(ctx: Ctx) -> int:
    ctx.io.line(HELP_TEXT)
    return 0


# --- построение парсера -----------------------------------------------------------------------------------------------------


def _run_call(call: Call):
    async def handler(ctx: Ctx) -> int:
        kind, _, target = call.call.partition(":")
        args = call.args(ctx.ns)
        if kind == "api":
            result = await getattr(ctx.core, target)(**args)
        else:
            domain, operation = target.split(":", 1)
            result = await ctx.core.admin(domain, operation, args)
        ctx.io.data(result, lambda: ctx.io.line(call.render(result) if call.render else base.pretty(result)))
        return 0

    return handler


HELP_TEXT = f"""{NAME} — {TAGLINE}

  chebubryator3000                        диалог (сообщение можно передать аргументами)
  chebubryator3000 resume                 продолжить сессию: список и выбор
  chebubryator3000 send «текст»           одно сообщение и ответ текстом
  chebubryator3000 run «задача»           одно задание; события — JSON-строками, итог — последней строкой
  chebubryator3000 status | doctor        состояние ядра | проверка установки
  chebubryator3000 setup                  первый запуск: провайдер, ключ в шлюз, бюджет, доверие
  chebubryator3000 web                    открыть веб-интерфейс (desktop — окном приложения, --shortcut — ярлык)
  chebubryator3000 daemon …               ядро как фоновый процесс: start | stop | restart | status | run
  chebubryator3000 gateway …              шлюз модели: status | check | url | key; start | stop | restart — только LiteLLM Proxy

  sessions · tasks · board · pending · approve · answer · notifications
  usage · dashboard · why · rules · undo · retry · branch · automaton
  framework · profile · project · secrets · mcp · plugin · hooks · schedule · calendar · trigger
  eval · blueprint · decision · sandbox · memory · skills · procedure · openspec · outbox · budget · config
  audit · traces · logs

  Общие ключи: --json (вывод для скриптов), --home КАТАЛОГ, --no-daemon. Справка по команде: chebubryator3000 КОМАНДА --help.
  В диалоге: /help."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="chebubryator3000", description=f"{NAME} — {TAGLINE}", epilog=HELP_TEXT, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true", help="вывод JSON для скриптов")
    parser.add_argument("--home", default="", help="каталог владельца (по умолчанию ~/.chebubryator3000 или $CHEBUBRYATOR3000_HOME)")
    parser.add_argument("--no-daemon", action="store_true", help="не запускать ядро, если оно не работает")
    parser.add_argument("--version", action="version", version=f"{NAME} {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="КОМАНДА")

    def add(parent: Any, path: str, help_text: str, handler: Any, specs: tuple[Any, ...] = (), *, needs_core: bool = True) -> None:
        node = parent.add_parser(path, help=help_text, description=help_text)
        for flags, kwargs in specs:
            node.add_argument(*flags, **kwargs)
        node.set_defaults(handler=handler, needs_core=needs_core)

    groups: dict[str, Any] = {}  # «КОМАНДА ПОДКОМАНДА» → разбор подкоманд

    def group(name: str, help_text: str) -> Any:
        TOP_LEVEL.add(name)
        node = sub.add_parser(name, help=help_text, description=help_text)
        groups[name] = node.add_subparsers(dest="subcommand", metavar="ПОДКОМАНДА")
        return groups[name]

    def child(name: str) -> Any:
        """Группа создаётся при первом обращении к имени."""
        return groups[name] if name in groups else group(name, GROUP_HELP.get(name, name))

    session_opts = (o("--session", help="идентификатор сессии"), o("--cwd", help="папка проекта"))
    chat_opts = (*session_opts, o("--mode", help="режим: план | автомат | обычный | авто"), o("--model", help="алиас модели"))
    TOP_LEVEL.update({"chat", "send", "run", "resume", "board", "pending", "wait", "approve", "answer", "status", "dashboard", "usage", "why", "undo", "retry", "branch", "turns", "automaton", "web", "desktop", "daemon", "gateway", "setup", "doctor", "acp", "help"})
    add(sub, "chat", "диалог с chebubryator3000 (и по умолчанию, если команда не указана)", cmd_chat, (o("text", nargs="*", help="первое сообщение"), *chat_opts))
    add(sub, "send", "одно сообщение и ответ текстом (скрипты, каналы)", cmd_send, (o("text"), *chat_opts, o("--queue", action="store_true", help="в занятой сессии ждать конца хода в очереди, а не падать")))
    add(sub, "run", "одно задание без диалога: события JSON-строками, итог — последней строкой", cmd_run, (o("text"), *chat_opts, o("--text-only", action="store_true", help="только ответ текстом")))
    add(sub, "resume", "продолжить сессию: список и выбор (или номер / идентификатор)", cmd_resume, (o("selector", nargs="?"), *session_opts, o("--model", help="алиас модели")))
    add(sub, "board", "доска задач по статусам", cmd_board, (o("--project"),), needs_core=True)
    add(sub, "pending", "ожидающие вопросы и одобрения — из любого канала", base.pending, (o("--session"),))
    add(sub, "wait", "дождаться ожидающего запроса и напечатать его (для скриптов и уведомлений)", base.wait_pending, (o("--session"), o("--timeout", type=float, default=30.0)))
    add(sub, "approve", "ответить на одобрение: allow | deny | session (по умолчанию allow)", base.approve, (o("id"), o("decision", nargs="?", default="allow"), o("--comment")))
    add(sub, "answer", "ответить на вопрос", base.answer, (o("id"), o("text", nargs="+")))
    add(sub, "status", "ядро: шлюз, песочница, ожидающие запросы", base.status)
    add(sub, "dashboard", "расход, задачи, бюджеты", base.dashboard, (o("--days", type=int, default=7),))
    add(sub, "usage", "расход за N дней", base.dashboard, (o("--days", type=int, default=7),))
    add(sub, "why", "объяснить последний ход сессии; с --tool — пустило бы правило", cmd_why, (*session_opts, o("--tool"), o("--args", help="JSON аргументов инструмента")))
    add(sub, "undo", "отмотать разговор на N ходов (файлы не тронуты)", cmd_undo, (o("session", nargs="?"), o("turns", nargs="?", type=int)))
    add(sub, "retry", "повторить последний ход", cmd_retry, (o("session", nargs="?"),))
    add(sub, "branch", "ветка разговора в новой сессии", cmd_branch, (o("session", nargs="?"), o("--title")))
    add(sub, "turns", "ходы разговора", cmd_turns, (o("session", nargs="?"),))
    sessions = group("sessions", "сессии")
    add(sessions, "list", "список сессий", base.sessions_list, (o("--all", action="store_true", help="и закрытые"), o("--limit", type=int, default=50)))
    add(sessions, "show", "история сессии", base.sessions_show, (o("id"), o("--after", type=int, default=0), o("--raw", action="store_true", help="журнал целиком, с отменёнными репликами")))
    add(sessions, "new", "новая сессия", base.sessions_new, (o("--cwd", default=""), o("--title", default=""), o("--mode", default="default", help="plan | automaton | default | auto")))
    add(sessions, "mode", "сменить режим сессии", base.sessions_mode, (o("id"), o("mode")))
    add(sessions, "close", "закрыть сессию", cmd_sessions_close, (o("id"),))
    add(sessions, "export", "журнал, ходы, запросы и трассы сессии — в JSON-файл (FR-OBS-007)", cmd_sessions_export, (o("id"), o("--out", default="", help="куда записать (по умолчанию ~/.chebubryator3000/exports)")))
    tasks = group("tasks", "задачи")
    add(tasks, "list", "список задач", base.tasks_list, (o("--status"), o("--limit", type=int, default=100), o("--all", action="store_true", help="включая скрытые"), o("--assignee", help="очередь конкретного человека")))
    add(tasks, "show", "задача: критерии, комментарии, история", base.tasks_show, (o("id"),))
    add(tasks, "new", "поставить задачу; с --parent — подзадача", base.tasks_new, (o("goal"), o("--title"), o("--session"), o("--priority"), o("--assignee", help="идентификатор человека-исполнителя"), o("--parent", default="", help="идентификатор родительской задачи: подзадача (FR-FLOW-006)"), o("--role", default="", help="роль-исполнитель из фреймворка проекта (FR-FLOW-007)")))
    add(tasks, "assign", "назначить задачу человеку", base.tasks_assign, (o("id"), o("--assignee", default="")))
    add(tasks, "move", "перевести задачу в статус", base.tasks_move, (o("id"), o("status"), o("--reason")))
    add(tasks, "comment", "комментарий к задаче", base.tasks_comment, (o("id"), o("body", nargs="+")))
    add(tasks, "export", "журнал, ходы, запросы и трассы задачи — в JSON-файл", cmd_tasks_export, (o("id"), o("--out", default="", help="куда записать")))
    notifications = group("notifications", "уведомления")
    add(notifications, "list", "непрочитанные уведомления", base.notifications, (o("--all", action="store_true"), o("--limit", type=int, default=50)))
    add(notifications, "read", "пометить прочитанными (все или перечисленные)", cmd_notifications_read, (o("ids", nargs="*"),))
    add(notifications, "send", "отправить уведомление в ленту", base.notifications_send, (o("kind"), o("text"), o("--session")))
    automaton = group("automaton", "эталонный диалоговый автомат")
    add(automaton, "check", "прогнать таблицу проверочных реплик через ядро", cmd_automaton, (o("--cwd", default=""),))
    for call in CALLS:
        if call.call == "cmd:secret_set":
            continue
        add(child(call.path[0]), call.path[-1], call.help, _run_call(call), call.options)
    secrets = child("secrets")
    add(secrets, "set", "записать секрет коннектора; без --value спрашивает скрыто", cmd_secret_set, (o("name"), o("--value")))
    add(sub, "web", "адрес веб-интерфейса (ядро поднимется само); --open — открыть браузер", cmd_web, (o("--open", action="store_true"),))
    add(sub, "daemon", "ядро как фоновый процесс", cmd_daemon, (o("action", nargs="?", default="status", choices=["run", "start", "stop", "restart", "status"]), o("--quiet", action="store_true")), needs_core=False)
    add(sub, "gateway", "шлюз модели: status | check | url | key ПРОВАЙДЕР [ключ] | start | stop | restart (последние три — только LiteLLM Proxy)", cmd_gateway, (o("action", nargs="?", default="status"), o("--detach", action="store_true"), o("provider", nargs="?", default=""), o("value", nargs="?", default=""), o("--url", default="", help="адрес-кандидат для check"), o("--key", default="", help="ключ-кандидат для check (иначе — сохранённый)")), needs_core=False)
    add(sub, "setup", "первый запуск: провайдер → ключ в шлюз → бюджет → доверие; без флагов — вопросы по одному", cmd_setup, (o("--provider", help=", ".join(PROVIDERS)), o("--mode", help=" | ".join(f"{name} — {MODES[name][1]}" for name in MODES)), o("--model"), o("--url", default="", help="свой адрес API (релеи, локальные серверы)"), o("--key", help="ключ провайдера (иначе — скрытый ввод)"), o("--embed-provider", default=""), o("--embed-model", default="", help="модель эмбеддингов (необязательно)"), o("--budget", help="дневной бюджет, $"), o("--trust", action="store_true", help="доверять текущей папке"), o("--no-check", action="store_true", help="не запускать проверку"), o("--cwd", default="")), needs_core=False)
    add(sub, "doctor", "проверка установки: что не так и что сделать", cmd_doctor, (o("--offline", action="store_true", help="не обращаться к провайдеру"),), needs_core=False)
    add(sub, "desktop", "окно приложения (ядро поднимется само); --shortcut — ярлык меню «Пуск», с --desktop — и на рабочий стол, --remove-shortcut — убрать ярлык, --no-window — без окна", cmd_desktop, (o("--shortcut", action="store_true"), o("--desktop", action="store_true"), o("--remove-shortcut", action="store_true"), o("--no-window", action="store_true")), needs_core=False)
    add(sub, "acp", "ACP-сервер для IDE-клиентов (JSON-RPC на stdio)", cmd_acp, needs_core=False)
    add(sub, "help", "обзор команд", cmd_help, needs_core=False)
    return parser


GROUP_HELP = {"framework": "фреймворки: встроенные, установка, доверие, версии", "profile": "профили агентов", "project": "проекты и доверие", "rules": "правила разрешений", "secrets": "секреты коннекторов", "mcp": "MCP-серверы", "plugin": "расширения", "hooks": "хуки событий", "schedule": "планировщик", "calendar": "календари", "trigger": "входящие события", "channels": "каналы уведомлений (Telegram)", "eval": "оценка качества", "learning": "цикл улучшения: навыки из трасс и правки с оценкой", "blueprint": "готовность окружения", "decision": "точки решений", "sandbox": "песочница", "memory": "память", "skills": "навыки", "procedure": "процедуры", "openspec": "OpenSpec", "outbox": "аутбокс внешних записей", "budget": "бюджеты", "config": "конфигурация", "audit": "аудит", "traces": "трассы", "logs": "журнал ядра"}


# --- вход -------------------------------------------------------------------------------------------------------------------


def _globals(argv: list[str]) -> tuple[list[str], dict[str, Any]]:
    """Общие ключи (``--json``, ``--home``, ``--no-daemon``) действуют в любом месте командной строки."""
    flags: dict[str, Any] = {}
    rest: list[str] = []
    position = 0
    while position < len(argv):
        token = argv[position]
        if token == "--json":
            flags["json"] = True
        elif token == "--no-daemon":
            flags["no_daemon"] = True
        elif token == "--home":
            position += 1
            if position >= len(argv):
                raise ValueError("--home: нужен каталог")
            flags["home"] = argv[position]
        elif token.startswith("--home="):
            flags["home"] = token.split("=", 1)[1]
        else:
            rest.append(token)
        position += 1
    return rest, flags


async def dispatch(argv: list[str] | None = None, *, core: Any = None, home: Home | None = None, io: IO | None = None, **options: Any) -> int:
    """Выполнить одну команду. ``core`` — готовый клиент (тесты, встроенные вызовы); иначе — подключение к демону."""
    parser = build_parser()
    argv, flags = _globals(list(sys.argv[1:] if argv is None else argv))
    if argv and not argv[0].startswith("-") and argv[0] not in TOP_LEVEL:
        argv = ["chat", *argv]  # chebubryator3000 привет → диалог с первым сообщением
    ns = parser.parse_args(argv if argv else ["chat"])
    ns.json = bool(ns.json or flags.get("json"))
    ns.no_daemon = bool(ns.no_daemon or flags.get("no_daemon"))
    ns.home = ns.home or flags.get("home") or ""
    io = io or IO(json_mode=ns.json)
    io.json_mode = io.json_mode or ns.json  # --json в командной строке переключает и готовый вывод
    home = home or (Home(Path(ns.home)) if ns.home else Home.default())
    ctx = Ctx(None, ns, io, home, options)
    handler = getattr(ns, "handler", None)
    if handler is None:  # группа без подкоманды
        io.err(f"Укажите подкоманду: chebubryator3000 {argv[0]} --help")
        return 2
    try:
        if getattr(ns, "needs_core", True):
            ctx.core = core or await connect(home, launch=not ns.no_daemon)
        try:
            return await handler(ctx)
        finally:
            if ctx.core is not None and core is None:
                await ctx.core.close()
    except Chebubryator3000Error as exc:
        io.err(f"✗ {exc}")
        for line in (exc.details or {}).get("log") or []:  # почему ядро не поднялось — сразу, а не «см. журнал» (FR-UI-017)
            io.err("  " + str(line))
        return 1
    except (ValueError, KeyError, TypeError) as exc:  # аргументы JSON и подобные
        io.err(f"✗ {type(exc).__name__}: {exc}")
        return 2


def main(argv: list[str] | None = None, **options: Any) -> int:
    if sys.stdout is None or sys.stderr is None:  # pythonw (ярлык окна приложения): консоли нет — вывод некуда
        devnull = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - живёт до конца процесса
        sys.stdout, sys.stderr = sys.stdout or devnull, sys.stderr or devnull
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        return asyncio.run(dispatch(argv, **options))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # python -m chebubryator3000.cli.main
    sys.exit(main())
