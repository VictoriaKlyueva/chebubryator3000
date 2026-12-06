"""ACP-сервер для IDE-клиентов (FR-UI-010): Agent Client Protocol — JSON-RPC 2.0, по объекту в строке на stdio.

Минимальное подмножество, которого хватает редактору: ``initialize``, ``session/new``, ``session/load`` (продолжение
сессии chebubryator3000), ``session/prompt`` с потоком ``session/update`` (текст ответа, вызовы инструментов, план) и
``session/cancel``. Одобрения и вопросы уходят клиенту запросом ``session/request_permission``; без ответа человека
действие не выполняется — агент не одобряет за человека (I-05). Ограничения подмножества: несколько вопросов в одном
запросе — клиент отвечает на первый, остальные получают значения по умолчанию; вложения и изображения не передаются.
Всё идёт через тот же контракт ядра, что CLI и веб.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from chebubryator3000 import NAME, __version__
from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.service import connect

PROTOCOL = 1
DRAIN_S = 5.0  # сколько ждать идущие ходы после закрытия ввода
KINDS = {"fs_read": "read", "fs_tree": "search", "glob": "search", "grep": "search", "fs_write": "edit", "fs_edit": "edit", "shell": "execute", "code": "execute", "web_fetch": "fetch", "web_search": "search", "tool_search": "search"}
ERROR_CODES = {"parse": -32700, "invalid": -32600, "method": -32601, "params": -32602, "internal": -32603}
Send = Callable[[dict[str, Any]], Awaitable[None]]


def agent_info() -> dict[str, Any]:
    return {
        "protocolVersion": PROTOCOL,
        "agentCapabilities": {"loadSession": True, "promptCapabilities": {"image": False, "audio": False}, "mcpCapabilities": {"http": False, "sse": False}},
        "authMethods": [],
        "agentInfo": {"name": NAME, "version": __version__},
    }


class AcpAgent:
    """Обработчик протокола: ``handle`` разбирает одно сообщение, ``send`` отдаёт исходящие (ответы, уведомления, запросы)."""

    def __init__(self, core: Any, send: Send, *, interface: str = "ide") -> None:
        self.core = core
        self.send = send
        self.interface = interface
        self._counter = 0
        self._tasks: set[asyncio.Task[None]] = set()
        self._permissions: dict[int, tuple[str, asyncio.Future[dict[str, Any] | None]]] = {}  # наш запрос → (идентификатор взаимодействия, ответ)
        self._runs: dict[str, str] = {}  # session_id → run_id: отмена приходит с идентификатором сессии

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> None:
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)  # ссылка живёт до конца задачи — иначе сборщик мусора может забрать выполняющуюся
        task.add_done_callback(self._tasks.discard)

    async def reply(self, request_id: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            message["error"] = error
        else:
            message["result"] = result
        await self.send(message)

    async def fail(self, request_id: Any, exc: Chebubryator3000Error) -> None:
        await self.reply(request_id, error={"code": ERROR_CODES["params"], "message": str(exc), "data": {"code": exc.code}})

    async def chunk(self, session_id: str, text: str) -> None:
        await self.notify(session_id, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})

    async def notify(self, session_id: str, update: dict[str, Any]) -> None:
        await self.send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session_id, "update": update}})

    # --- входящее сообщение ------------------------------------------------------------------------------------------
    async def handle(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        method = message.get("method")
        if not method:  # ответ клиента на наш запрос (session/request_permission)
            try:
                entry = self._permissions.pop(int(request_id), None) if request_id is not None else None
            except (TypeError, ValueError):
                entry = None
            if entry is not None and not entry[1].done():
                entry[1].set_result(message)
            return
        params = message.get("params") or {}
        if method == "session/cancel":
            await self.cancel(str(params.get("sessionId") or ""))
            if request_id is not None:
                await self.reply(request_id, {})
            return
        if request_id is None:  # прочие уведомления (без ответа) не требуют реакции
            return
        try:
            if method == "initialize":
                await self.reply(request_id, agent_info())
            elif method == "session/new":
                session = await self.core.create_session(cwd=str(params.get("cwd") or ""), interface=self.interface, title="IDE")
                await self.reply(request_id, {"sessionId": session["id"]})
            elif method == "session/load":
                session = await self.core.get_session(str(params.get("sessionId") or ""))
                await self.reply(request_id, {"sessionId": session["id"]})
            elif method == "session/prompt":
                self._spawn(self.prompt(request_id, str(params.get("sessionId") or ""), params.get("prompt") or []))
            else:
                await self.reply(request_id, error={"code": ERROR_CODES["method"], "message": f"Метод «{method}» не поддерживается"})
        except Chebubryator3000Error as exc:
            await self.fail(request_id, exc)
        except Exception as exc:  # noqa: BLE001 - одно сообщение не должно ронять сервер
            await self.reply(request_id, error={"code": ERROR_CODES["internal"], "message": f"Внутренняя ошибка: {type(exc).__name__}: {exc}"})

    async def cancel(self, session_id: str) -> None:
        run_id = self._runs.get(session_id)
        if run_id:
            try:
                await self.core.cancel_run(run_id, interface=self.interface)
            except Chebubryator3000Error:  # ход уже закончился
                pass

    # --- ход диалога -------------------------------------------------------------------------------------------------------
    async def prompt(self, request_id: Any, session_id: str, blocks: list[dict[str, Any]]) -> None:
        """Один ход: поток событий ядра → ``session/update``; ответ на ``session/prompt`` — по завершении хода."""
        text = "\n".join(str(block.get("text") or "") for block in blocks if isinstance(block, dict) and block.get("type") == "text").strip()
        try:
            before = int((await self.core.get_session(session_id)).get("last_seq") or 0)
            started = await self.core.submit_message(session_id, text, interface=self.interface)
        except Chebubryator3000Error as exc:
            await self.fail(request_id, exc)
            return
        run_id = str(started["run_id"])
        self._runs[session_id] = run_id
        reason = "end_turn"
        chunks = 0
        try:
            async for event in self.core.stream(session_id, after=before, run_id=run_id):
                payload = event.get("payload") or {}
                kind = event.get("type")
                if kind == "delta":
                    chunks += 1
                    await self.chunk(session_id, str(payload.get("text") or ""))
                elif kind == "message" and payload.get("kind") == "assistant" and not chunks:
                    chunks += 1
                    await self.chunk(session_id, str(payload.get("text") or ""))
                elif kind == "message" and payload.get("kind") == "notice" and payload.get("text"):
                    await self.chunk(session_id, "\n" + str(payload["text"]) + "\n")
                elif kind == "plan":
                    await self.notify(session_id, {"sessionUpdate": "plan", "entries": [{"content": str(step.get("step") or ""), "priority": "medium", "status": "in_progress" if step.get("status") == "in_progress" else "completed" if step.get("status") == "completed" else "pending"} for step in payload.get("steps") or [] if isinstance(step, dict)]})
                elif kind == "tool_call":
                    for call in payload.get("calls") or []:
                        await self.notify(session_id, {"sessionUpdate": "tool_call", "toolCallId": call.get("id"), "title": f"{call.get('name')} {json.dumps(call.get('args'), ensure_ascii=False)[:160]}", "kind": KINDS.get(str(call.get("name")), "other"), "status": "pending", "rawInput": call.get("args") or {}})
                elif kind == "tool_result":
                    update: dict[str, Any] = {"sessionUpdate": "tool_call_update", "toolCallId": payload.get("id"), "status": "completed" if payload.get("ok", True) else "failed", "content": [{"type": "content", "content": {"type": "text", "text": str(payload.get("text") or "")[:4000]}}]}
                    if payload.get("code"):
                        update["rawOutput"] = {"code": payload["code"]}  # код отказа виден редактору: policy.denied-by-human и т. п.
                    await self.notify(session_id, update)
                elif kind == "interaction" and payload.get("kind") == "requested":
                    self._spawn(self.permission(session_id, payload.get("interaction") or {}))
                elif kind == "interaction" and payload.get("kind") in ("expired", "cancelled", "answered"):
                    await self.close_permission(str(payload.get("interaction_id") or ""))
                elif kind == "run" and payload.get("kind") == "finished":
                    reason = "cancelled" if payload.get("stop_reason") == "cancelled" else "end_turn"
        except Chebubryator3000Error as exc:
            await self.fail(request_id, exc)
            return
        finally:
            self._runs.pop(session_id, None)
        if not chunks:  # ответа в потоке не было (ход прерван до текста) — показать то, что ядро успело сохранить
            try:
                final = await self.core.wait_run(run_id)
            except Chebubryator3000Error:
                final = {}
            if final.get("text"):
                await self.chunk(session_id, str(final["text"]))
        await self.reply(request_id, {"stopReason": reason})

    # --- одобрения и вопросы: ответ даёт человек в редакторе -------------------------------------------------------------
    async def permission(self, session_id: str, item: dict[str, Any]) -> None:
        body = item.get("payload") or {}
        kind = str(item.get("type") or "approval")
        questions = body.get("questions") or []
        if kind == "question":
            first = questions[0] if questions else {}
            options = [{"optionId": option, "name": option, "kind": "allow_once"} for option in first.get("options") or []]
            if not options:  # свободный ответ: вариант один — значение по умолчанию; иной текст клиент вернёт как optionId
                options = [{"optionId": str(first.get("default") or ""), "name": str(first.get("default") or "Ответить"), "kind": "allow_once"}]
            call = {"toolCallId": item.get("id"), "title": item.get("title") or "Вопрос", "kind": "other", "status": "pending", "rawInput": {"questions": questions}}
        elif kind == "approval":
            action = body.get("action") or {}
            options = [{"optionId": "allow", "name": "Разрешить", "kind": "allow_once"}, {"optionId": "deny", "name": "Отклонить", "kind": "reject_once"}]
            if body.get("allow_session"):
                options.insert(1, {"optionId": "allow_session", "name": "Разрешить до конца сессии", "kind": "allow_always"})
            call = {"toolCallId": item.get("id"), "title": item.get("title") or "Одобрение", "kind": KINDS.get(str(action.get("tool")), "other"), "status": "pending", "rawInput": action.get("args") or {}}
        else:  # чек-лист и ревью: принять или вернуть на доработку
            options = [{"optionId": "approve", "name": "Принять", "kind": "allow_once"}, {"optionId": "reject", "name": "Вернуть на доработку", "kind": "reject_once"}]
            call = {"toolCallId": item.get("id"), "title": item.get("title") or "Проверка", "kind": "other", "status": "pending", "rawInput": {}}
        self._counter += 1
        request_id = self._counter
        future: asyncio.Future[dict[str, Any] | None] = asyncio.get_running_loop().create_future()
        self._permissions[request_id] = (str(item.get("id") or ""), future)
        await self.send({"jsonrpc": "2.0", "id": request_id, "method": "session/request_permission", "params": {"sessionId": session_id, "toolCall": call, "options": options}})
        answer = await future
        if answer is None:  # запрос закрылся в другом канале или истёк — ядро уже применило отказ
            return
        outcome = ((answer.get("result") or {}).get("outcome") or {}) if "error" not in answer else {}
        await self._decide(item, questions, str(outcome.get("optionId") or ""))

    async def close_permission(self, interaction_id: str) -> None:
        for request_id, (known, future) in list(self._permissions.items()):
            if known == interaction_id and not future.done():
                future.set_result(None)
                self._permissions.pop(request_id, None)

    async def _decide(self, item: dict[str, Any], questions: list[dict[str, Any]], option: str) -> None:
        try:
            if item.get("type") == "question":  # остальные вопросы — значения по умолчанию: у ACP нет формы на несколько ответов
                answers = [{"text": option}] + [{"text": str(question.get("default") or (question.get("options") or [""])[0])} for question in questions[1:]]
                await self.core.answer(item["id"], {"answers": answers}, interface=self.interface)
                return
            positive = ("allow", "allow_session") if item.get("type") == "approval" else ("approve",)
            negative = "deny" if item.get("type") == "approval" else "reject"
            await self.core.approve(item["id"], option if option in (*positive, negative) else negative, interface=self.interface)
        except Chebubryator3000Error:  # срок истёк или запрос уже закрыт из другого канала — ядро уже применило отказ
            pass

    async def drain(self, timeout_s: float) -> None:
        """Клиент закрыл ввод: дать идущим ходам закончиться (ответы уже некому читать, но ход в ядре не рвём)."""
        if self._tasks:
            _done, pending = await asyncio.wait(set(self._tasks), timeout=timeout_s)
            for task in pending:
                task.cancel()
        for _, future in self._permissions.values():
            if not future.done():
                future.set_result(None)


def _utf8(stream: Any) -> Any:
    """Протокол — UTF-8 независимо от кодировки консоли (иначе кириллица в cp1251 ломает JSON-RPC)."""
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(encoding="utf-8")
    return stream


async def serve(home: Any = None, *, core: Any = None, stdin: Any = None, stdout: Any = None) -> int:
    """Работать до конца ввода. Демона нет — запускается как для CLI; ``core``/``stdin``/``stdout`` — для тестов."""
    client = core or await connect(home)
    source = _utf8(stdin if stdin is not None else sys.stdin)
    target = _utf8(stdout if stdout is not None else sys.stdout)
    lock = asyncio.Lock()

    async def send(message: dict[str, Any]) -> None:
        async with lock:
            target.write(json.dumps(message, ensure_ascii=False) + "\n")
            target.flush()

    agent = AcpAgent(client, send)
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def pump() -> None:  # блокирующее чтение — в потоке; в цикл события попадают через потокобезопасную очередь
        for line in source:
            loop.call_soon_threadsafe(queue.put_nowait, line)
        loop.call_soon_threadsafe(queue.put_nowait, None)

    threading.Thread(target=pump, name="chebubryator3000-acp-stdin", daemon=True).start()
    try:
        while True:
            line = await queue.get()
            if line is None:
                return 0
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                await agent.reply(None, error={"code": ERROR_CODES["parse"], "message": "Строка — не JSON"})
                continue
            if not isinstance(message, dict):
                await agent.reply(None, error={"code": ERROR_CODES["invalid"], "message": "Ожидается объект JSON-RPC"})
                continue
            await agent.handle(message)
    finally:
        await agent.drain(DRAIN_S)
        if core is None:
            await client.close()


__all__ = ["AcpAgent", "agent_info", "serve"]
