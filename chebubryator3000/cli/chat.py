"""Диалог в терминале (FR-UI-002, FR-UI-005, FR-UI-008, FR-UI-013): заставка с именем, поток ответа, статусы
инструментов, вопросы и одобрения с клавиатуры, коррекция и остановка во время хода, слэш-команды, продолжение
сессии (``/resume``). Интерфейс не хранит состояние: всё через контракт ядра — начатое здесь продолжается в вебе и
наоборот (FR-UI-003).

Строки ввода читаются одним фоновым потоком и складываются в очередь: пока идёт ход, набранное становится ответом
на ожидающий запрос или коррекцией, а после хода — следующим сообщением.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from chebubryator3000 import NAME, TAGLINE, __version__
from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.cli.render import IO, money, num, short, table, when

MODES = {"план": "plan", "plan": "plan", "автомат": "automaton", "automaton": "automaton", "обычный": "default", "default": "default", "авто": "auto", "auto": "auto"}
MODE_TITLES = {"plan": "план", "automaton": "эталонный автомат", "default": "обычный", "auto": "авто"}
HELP = """  /help              эта справка
  /new               новая сессия в этой папке
  /resume [№|id]     продолжить другую сессию (без номера — список)
  /sessions          список сессий
  /mode [режим]      режим сессии: план | автомат | обычный | авто
  /model [алиас]     модель следующих ходов (алиас из каталога)
  /status            ядро: шлюз, песочница, ожидающие запросы
  /usage             расход за неделю
  /why               почему последний ход прошёл так: правила, кто решил, журнал
  /rules             действующие правила сессии с источниками
  /undo [ходы]       отмотать разговор (по умолчанию — один ход)
  /retry             повторить последний ход
  /branch [название] ветка разговора в новой сессии
  /tasks [цель…]     задачи; с текстом — поставить задачу в эту сессию
  /pending           ожидающие вопросы и одобрения — из любого канала
  /stop              остановить идущий ход или отменить прерванный перезапуском
  /continue          продолжить ход, прерванный перезапуском ядра, без нового сообщения
  /notifications     уведомления; «/notifications прочитать» — пометить прочитанными
  /remember текст    записать в личную память
  /exit              выход (Ctrl+D)"""
YES = {"y", "yes", "да", "allow", "разрешить", "разрешаю"}
NO = {"n", "no", "нет", "deny", "отклонить", "запретить", "отказ"}
SESSION_GRANT = {"s", "session", "на сессию", "сессия"}


class Lines:
    """Источник строк: список (тест), весь ввод заранее (канал) или живой терминал (поток-демон). ``None`` — конец ввода."""

    def __init__(self, source: list[str] | None = None, *, interactive: bool = False) -> None:
        self.interactive = interactive
        self.eof = False
        self.exhausted = False  # конец ввода уже встречался: дальше ``None`` возвращается сразу, не ждать вечно
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._front: deque[str] = deque()  # возвращённые строки читаются раньше очереди
        self._thread: threading.Thread | None = None
        if source is not None:
            for line in source:
                self._queue.put_nowait(line)
            self._queue.put_nowait(None)
        elif not interactive:
            for line in sys.stdin.read().splitlines():
                self._queue.put_nowait(line)
            self._queue.put_nowait(None)

    def start(self) -> None:
        if self._thread is None and self.interactive:
            self._thread = threading.Thread(target=self._pump, name="chebubryator3000-stdin", daemon=True)
            self._thread.start()

    def _pump(self) -> None:
        loop = asyncio.get_running_loop()
        for raw in sys.stdin:
            loop.call_soon_threadsafe(self._queue.put_nowait, raw.rstrip("\r\n"))
        loop.call_soon_threadsafe(self._queue.put_nowait, None)

    async def get(self) -> str | None:
        if self._front:
            return self._front.popleft()
        if self.exhausted:
            self.eof = True
            return None
        line = await self._queue.get()
        if line is None:
            self.exhausted = self.eof = True
        return line

    def unread(self, lines: list[str]) -> None:
        """Вернуть строки во ввод: не став ответом, они останутся следующими сообщениями."""
        self._front.extendleft(reversed(lines))
        if lines:
            self.eof = False

    def close(self) -> None:
        if not self.eof:
            self._queue.put_nowait(None)


class Chat:
    def __init__(self, core: Any, io: IO, *, lines: Lines, cwd: Path | None = None, session_id: str | None = None, mode: str | None = None, alias: str | None = None, queue: bool = False) -> None:
        self.core = core
        self.io = io
        self.lines = lines
        self.queue = queue  # в занятой сессии сообщение ждёт конца хода, а не падает (FR-CORE-029)
        self.root = (cwd or Path.cwd()).resolve()
        self.session_id = session_id or ""
        self.mode = mode
        self.alias = alias
        self.title = ""
        self.run_id: str | None = None
        self.interrupted: str | None = None  # ход, прерванный перезапуском ядра и ждущий решения человека (NFR-004)
        self.asking: dict[str, Any] | None = None  # запрос, ждущий ответа прямо сейчас
        self._waiting: deque[dict[str, Any]] = deque()  # остальные ожидающие запросы этого хода
        self._typed: deque[str] = deque()  # строки из канала во время хода: ответ на запрос, если он придёт, иначе — следующее сообщение
        self._line_task: asyncio.Task | None = None
        self._streamed = 0
        self._context = 0
        self.done = False
        self._on_session: Callable[[str], Awaitable[None]] | None = None

    # --- начало -----------------------------------------------------------------------------------------------------------

    async def start(self) -> None:
        if self.session_id:
            await self.switch((await self.core.get_session(self.session_id))["id"])
        else:
            await self.new()  # по умолчанию — новая сессия; продолжить прежнюю: /resume или chebubryator3000 resume
        if self.mode:
            await self.set_mode(self.mode)

    async def switch(self, session_id: str) -> None:
        session = await self.core.get_session(session_id)
        self.session_id = session["id"]
        self.title = session.get("title") or "без названия"
        self.root = Path(session.get("cwd") or self.root)
        self.interrupted = (session.get("interrupted") or {}).get("id")  # ход прерван перезапуском ядра: не идёт, а ждёт решения человека (NFR-004)
        if self._on_session is not None:
            await self._on_session(session_id)

    async def new(self) -> None:
        session = await self.core.create_session(cwd=str(self.root), interface="cli", title=self.root.name or "сессия")
        await self.switch(session["id"])

    def interruption_note(self) -> str:
        """Что делать с ходом, прерванным перезапуском ядра (NFR-004): продолжить, написать новое сообщение или отменить."""
        return "  ! ход прерван перезапуском ядра: сообщение продолжит разговор с этого места · /continue — продолжить без сообщения · /stop — отменить"

    def banner(self, status: dict[str, Any]) -> str:
        gateway = "работает" if status.get("gateway", {}).get("ok") else "недоступен"
        sandbox = status.get("sandbox", {})
        place = "готова" if sandbox.get("sandbox_available") else "недоступна"
        return "\n".join(
            [
                "",
                f"  ╔══════════════════════════════════════════════════════════════════════╗",
                f"  ║  {NAME} · v{__version__}".ljust(72) + "║",
                f"  ║  {TAGLINE}".ljust(72) + "║",
                "  ╚══════════════════════════════════════════════════════════════════════╝",
                f"  папка: {self.root} · сессия: {self.title}",
                f"  шлюз: {gateway} · песочница: {place} · ожидают ответа: {status.get('pending', 0)}",
                *([self.interruption_note()] if self.interrupted else []),
                "  Напишите сообщение. /help — команды, /exit — выход.",
                "",
            ]
        )

    async def run(self, first: str | None = None) -> int:
        code = await self.handle(first) if first is not None else 0
        while not self.done and not self.lines.eof:
            if self.lines.interactive:
                self.io.write(f"\n{self.title} › ")
            text = await self.read_line()
            if text is None:
                break
            code = await self.handle(text)
        return code

    async def read_line(self) -> str | None:
        if self._line_task is None:
            if self.lines.eof:
                return None
            self._line_task = asyncio.ensure_future(self.lines.get())
        line = await self._line_task
        self._line_task = None
        return line

    async def wait_queued(self, queue_id: str) -> dict[str, Any]:
        """Сообщение в очереди: дождаться, когда оно станет идущим ходом; сброшенная очередь — ошибка с причиной."""
        while True:
            item = await self.core.queue_status(self.session_id, queue_id)
            if item["state"] == "running":
                return {"run_id": item["run_id"], "session_id": self.session_id, "status": "running"}
            if item["state"] == "dropped":
                raise Chebubryator3000Error(f"Очередь сброшена: {item['detail']}", code="queue.dropped")
            await asyncio.sleep(0.2)

    async def handle(self, text: str) -> int:
        if text.startswith("/"):
            await self.command(text)
            return 0
        return await self.converse(text)

    # --- ход: поток событий и ввод одновременно -----------------------------------------------------------------------------

    async def converse(self, text: str) -> int:
        core = self.core
        try:
            before = (await core.get_session(self.session_id)).get("last_seq") or 0  # поток — только новые события, без повтора прежних ходов
            started = await core.submit_message(self.session_id, text, interface="cli", alias=self.alias, queue=self.queue)
            if started["status"] == "queued":
                self.io.write(f"  · в очереди ({started['position']}) — ждёт конца идущего хода")
                started = await self.wait_queued(started["queue_id"])
        except Chebubryator3000Error as exc:
            self.io.err(f"  ✗ {exc}")
            return 1
        self.run_id = started["run_id"]
        self.interrupted = None  # новый ход продолжил разговор: прерванный закрыт (NFR-004)
        self._streamed = 0
        iterator = core.stream(self.session_id, after=before, run_id=self.run_id).__aiter__()
        event_task = asyncio.ensure_future(anext(iterator))
        finished: dict[str, Any] | None = None
        try:
            while finished is None:
                pending = {event_task} if self.lines.eof else {event_task, self._ensure_line()}
                done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if self._line_task is not None and self._line_task in done:
                    line = await self.read_line()
                    if line is not None:
                        await self.input_during_run(line)
                if event_task in done:
                    try:
                        event = event_task.result()
                    except StopAsyncIteration:
                        break
                    event_task = asyncio.ensure_future(anext(iterator))
                    await self.render(event)
                    if event.get("type") == "run" and (event.get("payload") or {}).get("kind") == "finished" and event.get("run_id") in (None, self.run_id):
                        finished = event  # конец чужого хода (закрытие прерванного, NFR-004) — не конец этого
        finally:
            self.asking, self._waiting = None, deque()
            event_task.cancel()
            await asyncio.gather(event_task, return_exceptions=True)
            await _close(iterator)
            self.lines.unread(list(self._typed))  # не став ответом — останутся следующими сообщениями
            self._typed.clear()
        if finished is None:  # поток оборвался — спрашиваем ядро, чем кончился ход
            try:
                final = await core.wait_run(self.run_id, timeout_s=5)
            except Chebubryator3000Error:
                return 1
            self.footer({"payload": {"status": final.get("status"), "stop_reason": final.get("stop_reason"), "usage": final.get("usage") or {}}})
            return 0 if final.get("status") == "completed" else 1
        self.footer(finished)
        payload = finished.get("payload") or {}
        return 0 if payload.get("status") == "completed" else 1

    def _ensure_line(self) -> asyncio.Task:
        if self._line_task is None:
            self._line_task = asyncio.ensure_future(self.lines.get())
        return self._line_task

    async def input_during_run(self, line: str) -> None:
        """Строка во время хода: ответ на показанный запрос; в терминале — коррекция; в канале — ждёт возможного запроса."""
        if self.asking is not None:
            await self.answer(self.asking, line)
            return
        if line.strip() == "/stop":
            await self.cancel()
            return
        if not self.lines.interactive:
            self._typed.append(line)
            return
        try:
            await self.core.steer(self.run_id, line, interface="cli")
            self.io.line("  · коррекция принята — встроится перед следующим вызовом модели")
        except Chebubryator3000Error as exc:
            self.io.err(f"  ✗ {exc}")

    async def cancel(self) -> None:
        """Остановить идущий ход или отменить прерванный перезапуском: в обоих случаях сессия освобождается (NFR-004)."""
        target = self.run_id or self.interrupted
        if not target:
            return
        try:
            result = await self.core.cancel_run(target, interface="cli")
            self.io.line("  · прерванный ход отменён — сессия свободна" if result.get("interrupted") else "  · ход остановлен")
            if result.get("interrupted"):
                self.interrupted = None
        except Chebubryator3000Error as exc:
            self.io.err(f"  ✗ {exc}")

    async def continue_interrupted(self) -> None:
        """Продолжить ход, прерванный перезапуском ядра, без нового сообщения (NFR-004)."""
        if not self.interrupted:
            self.io.line("  · прерванных ходов в этой сессии нет")
            return
        await self.converse("")  # пустое сообщение: ядро продолжает сам прерванный ход с последнего события

    async def render(self, event: dict[str, Any]) -> None:
        kind_of = event.get("type")
        payload = event.get("payload") or {}
        kind = payload.get("kind")
        if kind_of == "delta":
            self._streamed += len(payload.get("text") or "")
            self.io.write(payload.get("text") or "")
        elif kind_of == "message":
            if kind == "assistant":
                text = payload.get("text") or ""
                if not self._streamed and text:
                    self.io.line("  " + text.replace("\n", "\n  "))
                elif self._streamed:
                    self.io.line()
                self._streamed = 0
            elif kind in ("notice", "instruction", "memory_recall"):
                self.io.line(f"  · {short(payload.get('text'), 200)}")
        elif kind_of == "tool_call":
            for call in payload.get("calls") or []:
                self.io.line(f"  › {call.get('name')}  {short(json.dumps(call.get('args'), ensure_ascii=False), 110)}")
        elif kind_of == "tool" and kind == "finished" and payload.get("duration_ms") is not None:
            self.io.line(f"     ↳ готово за {int(payload['duration_ms']) / 1000:.1f} с")
        elif kind_of == "tool_result":
            mark = "✓" if payload.get("ok", True) else "✗"
            note = f" ({payload.get('code')})" if payload.get("code") and not payload.get("ok", True) else ""
            self.io.line(f"     ↳ {mark}{note} {short(payload.get('text'), 140)}")
        elif kind_of == "status" and kind == "context" and payload.get("window"):
            self._context = int(100 * int(payload.get("tokens") or 0) / int(payload["window"]))
        elif kind_of == "plan":
            self.io.line("  план на одобрение:\n  " + str(payload.get("text") or "").replace("\n", "\n  "))
        elif kind_of == "interaction":
            await self.interaction(payload)
        elif kind_of == "approval":
            self.io.line(f"  · одобрение: {'разрешено' if payload.get('decision') in ('allow', 'allow_session') else 'отклонено'}")
        elif kind_of == "gate":
            self.io.line(f"  · гейт: {'пройден' if payload.get('passed') else 'не пройден'}")
        elif kind_of == "notification":
            self.io.line(f"  уведомление: {short(payload.get('text'), 160)}")
        elif kind_of == "run" and kind == "finished" and str(payload.get("message") or "").startswith("Ход прерван"):
            self.io.line(f"  · {payload['message']}")  # закрытие хода, прерванного перезапуском ядра (NFR-004), — одной строкой

    def footer(self, event: dict[str, Any]) -> None:
        payload = event.get("payload") or {}
        usage = payload.get("usage") or {}
        if payload.get("status") == "completed":
            self.io.line(f"\n  — готово · шагов {payload.get('steps', 0)} · {num(usage.get('input_tokens'))}+{num(usage.get('output_tokens'))} ток. · ${money(usage.get('cost'))} · контекст {self._context}%")
        else:
            reason = payload.get("message") or payload.get("stop_reason") or ""
            self.io.line(f"\n  — ход не завершён ({payload.get('status')}){': ' + reason if reason else ''}")

    # --- вопросы и одобрения (FR-UI-005) -----------------------------------------------------------------------------------

    async def interaction(self, payload: dict[str, Any]) -> None:
        kind = payload.get("kind")
        if kind == "requested":
            item = payload.get("interaction") or {}
            if self.asking is None:
                await self.ask(item)
            else:
                self._waiting.append(item)
        elif kind in ("answered", "expired", "cancelled") and self.asking is not None and self.asking.get("id") == payload.get("interaction_id"):
            self.asking = None
            await self._next()

    async def _next(self) -> None:
        if self._waiting and self.asking is None:
            await self.ask(self._waiting.popleft())

    async def ask(self, item: dict[str, Any]) -> None:
        """Показать ожидающий запрос; ответ — следующая набранная строка (её обработает ``input_during_run``).
        Строка, набранная в канале заранее, отвечает сразу."""
        self.asking = item
        self._prompt(item)
        if self._typed:
            await self.answer(item, self._typed.popleft())

    def _prompt(self, item: dict[str, Any]) -> None:
        body = item.get("payload") or {}
        if item.get("type") == "approval":
            action = body.get("action") or {}
            self.io.line(f"\n  ? {item.get('title') or 'Нужно одобрение'}")
            self.io.line(f"    действие: {action.get('tool')}  {short(json.dumps(action.get('args'), ensure_ascii=False), 200)}")
            if body.get("reason"):
                self.io.line(f"    причина: {short(body['reason'], 200)}")
            grant = " · [s] на сессию" if body.get("allow_session") else ""
            self.io.write(f"    [y] разрешить{grant} · [Enter] отклонить › ")
        else:
            self.io.line(f"\n  ? {item.get('title') or 'Вопрос'}")
            for index, question in enumerate(body.get("questions") or [], 1):
                self.io.line(f"    {index}. {question.get('question')}")
                for number, option in enumerate(question.get("options") or [], 1):
                    self.io.line(f"         {number}) {option}" + ("  (по умолчанию)" if option == question.get("default") else ""))
                if question.get("free_text") and question.get("options"):
                    self.io.line("         или свободный ответ")
            self.io.write("    ответ (через «;» для нескольких вопросов) › ")

    async def answer(self, item: dict[str, Any], line: str) -> None:
        body = item.get("payload") or {}
        try:
            if item.get("type") == "approval":
                word, _, comment = line.strip().partition(" ")
                lowered = word.lower().strip(",.!")
                if lowered in SESSION_GRANT:
                    decision = "allow_session" if body.get("allow_session") else "allow"
                else:
                    decision = "allow" if lowered in YES else "deny"
                await self.core.approve(item["id"], decision, comment=comment.strip(), interface="cli")
                self.io.line(f"  · {'разрешено' if decision != 'deny' else 'отклонено'}")
            elif item.get("type") == "question":
                questions = body.get("questions") or []
                parts = [part.strip() for part in line.split(";")] if len(questions) > 1 else [line.strip()]
                answers = []
                for question, part in zip(questions, [*parts, *[""] * len(questions)]):
                    options = question.get("options") or []
                    if options and part.isdigit() and 1 <= int(part) <= len(options):
                        answers.append({"text": options[int(part) - 1]})
                    else:
                        answers.append({"text": part or question.get("default") or ""})
                await self.core.answer(item["id"], {"answers": answers}, interface="cli")
            else:  # чек-лист и ревью: решение и комментарий
                word, _, comment = line.strip().partition(" ")
                await self.core.approve(item["id"], "approve" if word.lower() in YES else "reject", comment=comment.strip(), interface="cli")
        except Chebubryator3000Error as exc:
            self.io.err(f"  ✗ {exc}")
        self.asking = None
        await self._next()

    # --- слэш-команды ------------------------------------------------------------------------------------------------------

    async def command(self, text: str) -> None:
        parts = text[1:].split(None, 1)
        name = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        core, io, session = self.core, self.io, self.session_id
        try:
            if name in ("exit", "quit", "q"):
                self.done = True
            elif name == "help":
                io.line(HELP)
            elif name == "new":
                await self.new()
                io.line(f"  · новая сессия: {self.title}")
            elif name == "resume":
                await self.resume(rest)
            elif name == "sessions":
                await self.sessions()
            elif name == "mode":
                await self.set_mode(rest or None)
            elif name == "model":
                self.alias = rest or None
                io.line(f"  · модель следующих ходов: {self.alias or 'по умолчанию'}")
            elif name == "status":
                await self.status()
            elif name == "usage":
                await self.usage()
            elif name == "why":
                io.line(str((await core.why(session)).get("text") or "Пока нечего объяснять."))
            elif name == "rules":
                io.line(table(await core.rules(session), [("effect", "эффект"), ("tools", "инструменты"), ("source", "источник"), ("title", "название")]))
            elif name == "undo":
                result = await core.rewind(session, int(rest) if rest.isdigit() else 1)
                io.line(f"  · отмотано ходов: {result.get('turns')} — файлы не тронуты (/retry повторяет последний ход)")
            elif name == "retry":
                result = await core.retry(session, interface="cli")
                io.line("  " + str(result.get("text") or "").replace("\n", "\n  "))
            elif name == "branch":
                forked = await core.branch(session, title=rest or f"{self.title} — ветка")
                await self.switch(forked["id"])
                io.line(f"  · ветка: {self.title}")
            elif name == "tasks":
                if rest:
                    task = await core.create_task(rest, session_id=session)
                    io.line(f"  · задача: {task['id']}")
                else:
                    await self.tasks()
            elif name == "pending":
                await self.pending()
            elif name == "stop":
                await self.cancel()
            elif name == "continue":
                await self.continue_interrupted()
            elif name == "notifications":
                if rest.startswith("прочит"):
                    io.line(f"  · прочитано: {(await core.mark_read())['read']}")
                else:
                    for item in await core.notifications(limit=20):
                        io.line(f"  {'●' if not item.get('read_at') else ' '} {when(item.get('created_at'))}  {short(item.get('text'), 120)}")
            elif name == "remember":
                await core.admin("memory", "save", {"content": rest})
                io.line("  · записано в личную память")
            else:
                io.err(f"  Неизвестная команда «/{name}». /help — список команд.")
        except Chebubryator3000Error as exc:
            io.err(f"  ✗ {exc}")

    async def resume(self, selector: str) -> None:
        rows = await self.core.list_sessions(limit=20)
        if not selector:
            self.io.line(table([{"№": index, "сессия": row.get("title") or "без названия", "папка": row.get("cwd") or "", "режим": MODE_TITLES.get(row.get("mode"), row.get("mode")), "изменена": when(row.get("updated_at"))} for index, row in enumerate(rows, 1)], [("№", "№"), ("сессия", "сессия"), ("режим", "режим"), ("изменена", "изменена"), ("папка", "папка")]))
            self.io.write("  номер сессии › ")
            selector = (await self.read_line() or "").strip()
            if not selector:
                return
        chosen = next((row for row in rows if row["id"] == selector or str(rows.index(row) + 1) == selector), None)
        if chosen is None:
            self.io.err("  ✗ такой сессии нет в списке")
            return
        await self.switch(chosen["id"])
        for event in await self.core.history(self.session_id, types=("message",)):
            payload = event["payload"]
            if payload.get("kind") == "human":
                self.io.line(f"\n  вы › {payload.get('text')}")
            elif payload.get("kind") == "assistant":
                self.io.line("  " + str(payload.get("text") or "").replace("\n", "\n  "))
        self.io.line(f"  · продолжаем: {self.title}")
        if self.interrupted:
            self.io.line(self.interruption_note())

    async def sessions(self) -> None:
        rows = await self.core.list_sessions(limit=30)
        self.io.line(table([{"сессия": row.get("title") or "без названия", "id": row["id"], "режим": MODE_TITLES.get(row.get("mode"), row.get("mode")), "ход": "прерван" if row.get("interrupted") else "идёт" if row.get("busy") else "", "запросы": row.get("pending") or ""} for row in rows], [("сессия", "сессия"), ("режим", "режим"), ("ход", "ход"), ("запросы", "запросы"), ("id", "id")]))

    async def set_mode(self, mode: str | None) -> None:
        if not mode:
            session = await self.core.get_session(self.session_id)
            self.io.line(f"  · режим: {MODE_TITLES.get(session.get('effective_mode'), session.get('effective_mode'))} (план | автомат | обыччный | авто)")
            return
        key = MODES.get(mode.lower())
        if key is None:
            self.io.err("  ✗ режимы: план, автомат, обычный, авто")
            return
        session = await self.core.set_mode(self.session_id, key, interface="cli")
        self.io.line(f"  · режим: {MODE_TITLES.get(session['mode'], session['mode'])}")

    async def status(self) -> None:
        status = await self.core.status(wait=True)
        sandbox = status.get("sandbox") or {}
        self.io.line(f"  {NAME} v{status.get('version')} · шлюз: {'работает' if status.get('gateway', {}).get('ok') else 'недоступен'} · песочница: {'готова' if sandbox.get('sandbox_available') else 'недоступна'} · ожидают ответа: {status.get('pending')} · планировщик: {'идёт' if (status.get('scheduler') or {}).get('running') else 'стоит'}")

    async def usage(self) -> None:
        dashboard = await self.core.dashboard(days=7)
        usage = dashboard.get("usage") or {}
        today, totals = usage.get("today") or {}, usage.get("totals") or {}
        self.io.line(f"  сегодня: ${money(today.get('cost'))} · {num(today.get('tokens'))} ток. · за 7 дней: ${money(totals.get('cost'))} · {num(totals.get('tokens'))} ток. · вызовов модели: {num(totals.get('calls'))}")

    async def tasks(self) -> None:
        rows = await self.core.list_tasks(limit=40)
        self.io.line(table([{"статус": row.get("status"), "задача": row.get("title") or row.get("goal"), "id": row["id"]} for row in rows], [("статус", "статус"), ("задача", "задача"), ("id", "id")], width=70))

    async def pending(self) -> None:
        rows = await self.core.pending()
        for row in rows:
            body = row.get("payload") or {}
            detail = short(json.dumps((body.get("action") or {}).get("args"), ensure_ascii=False), 120) if row.get("type") == "approval" else short(" ".join(q.get("question", "") for q in body.get("questions") or []), 120)
            self.io.line(f"  {row['id']}  [{row.get('type')}] {row.get('title')}  {detail}")


async def _close(iterator: Any) -> None:
    closer = getattr(iterator, "aclose", None)
    if closer is not None:
        try:
            await closer()
        except Exception:  # noqa: BLE001 - закрытие потока не должно мешать завершению хода
            pass


__all__ = ["Chat", "HELP", "Lines", "MODES", "MODE_TITLES"]
