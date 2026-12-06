"""ACP-сервер (FR-UI-010): IDE-клиент — ещё один тонкий клиент над тем же контрактом, что CLI и веб. События ядра
переводятся в уведомления протокола; одобрение и ответ на вопрос даёт человек в редакторе (I-05); ошибка клиента
на запрос разрешения — отказ; stdio-цикл читает построчный JSON-RPC до конца ввода."""

from __future__ import annotations

import asyncio
import io
import json
import time
from collections.abc import Callable
from typing import Any

from chebubryator3000 import NAME, __version__
from chebubryator3000.acp import AcpAgent, serve
from chebubryator3000.core.api import CoreApi
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.sandbox import LocalRuntime
from tests.support import async_test
from tests.test_gateway import CATALOG
from tests.test_loop import finish


async def make(home, *replies: dict[str, Any]) -> tuple[CoreApi, CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.enqueue(*replies)
    data = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    core = CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    return CoreApi(core), core, server


async def until(out: list[dict[str, Any]], test: Callable[[dict[str, Any]], bool], mark: int = 0) -> dict[str, Any]:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        for message in out[mark:]:
            if test(message):
                return message
        await asyncio.sleep(0.02)
    raise AssertionError(f"нужное сообщение не пришло; было: {json.dumps(out[mark:], ensure_ascii=False)[:1500]}")


async def wait_requests(server: gw.MockGateway, count: int) -> None:
    for _ in range(300):
        if len(server.requests) >= count:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"шлюз не получил запрос ({len(server.requests)} < {count})")


def request(request_id: int, method: str, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def prompt(request_id: int, session_id: str, text: str) -> dict[str, Any]:
    return request(request_id, "session/prompt", sessionId=session_id, prompt=[{"type": "text", "text": text}])


@async_test
async def test_ide_dialog_permissions_and_cancel_use_the_core_contract(isolated_home, workdir):
    api, core, server = await make(
        isolated_home,
        gw.tool_calls(("fs_write", {"path": "allowed.txt", "content": "разрешено"})),
        gw.text("Готово"),
        gw.tool_calls(("fs_write", {"path": "denied.txt", "content": "не должно быть"})),
        gw.text("Не стал"),
        gw.tool_calls(("fs_write", {"path": "unasked.txt", "content": "не должно быть"})),
        gw.text("Клиент не умеет — не делаю"),
        gw.tool_calls(("ask_user", {"questions": [{"header": "Цвет", "question": "Какой цвет?", "options": ["красный", "синий"]}]})),
        gw.text("Синий, понятно"),
    )
    out: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        out.append(message)

    agent = AcpAgent(api, send)
    try:
        await api.admin("rule", "add", {"rule": {"kind": "permission", "effect": "ask", "title": "Запись — только с вопроса", "tools": ["fs_write"]}, "scope": "system"})  # запись внутри рабочей области по умолчанию разрешена
        await agent.handle(request(1, "initialize", protocolVersion=1, clientCapabilities={}))
        assert out[-1]["result"]["agentInfo"] == {"name": NAME, "version": __version__} and out[-1]["result"]["agentCapabilities"]["loadSession"] is True and out[-1]["id"] == 1
        await agent.handle(request(2, "session/new", cwd=str(workdir), mcpServers=[]))
        session_id = out[-1]["result"]["sessionId"]
        await agent.handle(request(3, "session/load", cwd=str(workdir), sessionId=session_id))
        assert out[-1]["result"] == {"sessionId": session_id}
        mark = len(out)
        await agent.handle(prompt(4, "ses_нет", "Привет"))
        missing = await until(out, lambda m: m.get("id") == 4, mark)
        assert missing["error"]["code"] == -32602 and missing["error"]["data"]["code"] == "not-found"  # нет такой сессии
        await agent.handle(request(5, "fs/read_text_file", sessionId=session_id, path="x"))
        assert out[-1]["error"]["code"] == -32601 and "fs/read_text_file" in out[-1]["error"]["message"]

        async def turn(request_id: int, text: str, option: str | None, *, error: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            """Ход до запроса разрешения, ответ человека (или ошибка клиента) и итог хода."""
            mark = len(out)
            await agent.handle(prompt(request_id, session_id, text))
            asked = await until(out, lambda m: m.get("method") == "session/request_permission", mark)
            if error is not None:
                await agent.handle({"jsonrpc": "2.0", "id": asked["id"], "error": error})
            else:
                await agent.handle({"jsonrpc": "2.0", "id": asked["id"], "result": {"outcome": {"outcome": "selected", "optionId": option}}})
            done = await until(out, lambda m: m.get("id") == request_id, mark)
            updates = [m["params"]["update"] for m in out[mark:] if m.get("method") == "session/update"]
            return asked, updates

        def answer(updates: list[dict[str, Any]]) -> str:
            return "".join(u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk")

        asked, updates = await turn(6, "Запиши файл", "allow")
        assert asked["params"]["toolCall"]["kind"] == "edit" and asked["params"]["toolCall"]["rawInput"] == {"path": "allowed.txt", "content": "разрешено"}
        assert [item["optionId"] for item in asked["params"]["options"]] == ["allow", "allow_session", "deny"] and asked["params"]["sessionId"] == session_id
        assert [u["sessionUpdate"] for u in updates] == ["tool_call", "tool_call_update", "agent_message_chunk"]
        assert updates[0]["title"].startswith("fs_write") and updates[0]["status"] == "pending" and updates[1]["status"] == "completed" and answer(updates) == "Готово"
        assert (workdir / "allowed.txt").read_text(encoding="utf-8") == "разрешено"  # файл появился только после ответа человека

        asked, updates = await turn(7, "Ещё раз", "deny")
        assert updates[1]["status"] == "failed" and updates[1]["rawOutput"] == {"code": "policy.denied-by-human"} and "Человек отклонил" in updates[1]["content"][0]["content"]["text"] and answer(updates) == "Не стал"
        asked, updates = await turn(8, "И ещё", None, error={"code": -32601, "message": "Method not found"})  # клиент не умеет спрашивать — отказ, не одобрение
        assert updates[1]["status"] == "failed" and answer(updates) == "Клиент не умеет — не делаю"  # текст идёт несколькими кусками и собирается целиком
        assert not (workdir / "denied.txt").exists() and not (workdir / "unasked.txt").exists()
        history = core.interactions.history(session_id)
        assert [item.answer.get("decision") for item in history if item.type == "approval"][:3][::-1] == ["allow", "deny", "deny"]
        assert all(item.answered_by is not None and item.answered_by.kind == "human" for item in history)  # субъект — владелец, от имени которого говорит канал

        asked, updates = await turn(9, "Спроси цвет", "синий")
        assert [item["optionId"] for item in asked["params"]["options"]] == ["красный", "синий"] and asked["params"]["toolCall"]["rawInput"]["questions"][0]["question"] == "Какой цвет?"
        question = next(item for item in core.interactions.history(session_id) if item.type == "question")
        assert question.answer == {"answers": [{"header": "Цвет", "text": "синий"}]} and answer(updates) == "Синий, понятно"

        await api.set_mode(session_id, "automaton")  # эталонный автомат — без модели
        mark = len(out)
        await agent.handle(prompt(10, session_id, "Спасибо"))
        done = await until(out, lambda m: m.get("id") == 10, mark)
        assert done["result"] == {"stopReason": "end_turn"}
        assert "".join(m["params"]["update"]["content"]["text"] for m in out[mark:] if m.get("method") == "session/update") == "Chebubryator3000. Пожалуйста. Если нужно ещё — скажите."

        await api.set_mode(session_id, "default")
        server.latency_s = 1.5
        mark, before = len(out), len(server.requests)
        await agent.handle(prompt(11, session_id, "Долго"))
        await wait_requests(server, before + 1)
        await agent.handle({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}})
        done = await until(out, lambda m: m.get("id") == 11, mark)
        assert done["result"] == {"stopReason": "cancelled"}
        assert core.loop.active(session_id) == []
    finally:
        await finish(core, server)


@async_test
async def test_stdio_loop_reads_lines_until_eof_and_reports_bad_input(isolated_home, workdir):
    api, core, server = await make(isolated_home)
    try:
        session = await api.create_session(cwd=str(workdir))
        await api.set_mode(session["id"], "automaton")
        lines = [
            json.dumps(request(1, "initialize", protocolVersion=1, clientCapabilities={})),
            json.dumps(request(2, "session/new", cwd=str(workdir))),
            "не json",
            "[1, 2]",
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "нет/метода"}),
            json.dumps(prompt(4, session["id"], "Кто ты?")),
        ]
        out = io.StringIO()
        assert await serve(core=api, stdin=io.StringIO("\n".join(lines) + "\n"), stdout=out) == 0  # конец ввода дожидается идущего хода
        messages = [json.loads(line) for line in out.getvalue().splitlines()]
        assert messages[0]["result"]["agentInfo"]["name"] == NAME and messages[1]["result"]["sessionId"].startswith("ses_")
        assert messages[2]["error"]["code"] == -32700 and messages[3]["error"]["code"] == -32600 and messages[4]["error"]["code"] == -32601
        done = next(m for m in messages if m.get("id") == 4)
        assert done["result"] == {"stopReason": "end_turn"} and messages.index(done) == len(messages) - 1
        text = "".join(m["params"]["update"]["content"]["text"] for m in messages if m.get("method") == "session/update")
        assert text.startswith("Chebubryator3000.") and "помощник" in text
    finally:
        await finish(core, server)
