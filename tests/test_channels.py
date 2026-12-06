"""Канал уведомлений Telegram (FR-UI-009): сообщение уходит наружу только через аутбокс; уведомления ядра доставляются
в настроенный канал, запрет правила не перекрывается, ключ бота не попадает в журнал; канал включается из интерфейса."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from chebubryator3000.core.api import CoreApi
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import ConnectorError
from chebubryator3000.core.events import Actor
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.tools.base import ToolContext
from tests.support import async_test
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER

AGENT = Actor("agent", "pr_agent", "chebubryator3000")
TG_TOKEN = "tg-test-token-000000"


class Chat:
    """Подставной Telegram Bot API на локальном сервере: записывает каждый запрос."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []  # что бот «получил»: getUpdates отдаёт это списком
        self.url = ""
        self._runner: Any = None

    async def handle(self, request: Any) -> Any:
        self.requests.append({"method": request.method, "path": request.path, "authorization": request.headers.get("Authorization", ""), "body": await request.json() if request.body_exists else {}})
        if request.path.endswith("/getUpdates"):
            return web.json_response({"ok": True, "result": self.updates})
        return web.json_response({"ok": True, "result": {"message_id": len(self.requests), "chat": {"id": 42}}})

    async def start(self) -> str:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"  # type: ignore[attr-defined]
        self._runner = runner
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


def core_of(home: Any, chat: Chat, *rules: dict[str, Any]) -> CoreServices:
    data: dict[str, Any] = {
        "gateway": {"url": "http://127.0.0.1:9", "autostart": False, "retries": 0},
        "permissions": {"rules": list(rules)},
        "connectors": {"telegram": {"base_url": chat.url + "/tg", "chat_id": "42"}},
    }
    core = CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    for tool in core.connectors.tools():
        core.registry.register(tool)
    core.secrets.set("TELEGRAM_BOT_TOKEN", TG_TOKEN)
    return core


def ctx_of(core: CoreServices, workdir: Path) -> ToolContext:
    session = core.sessions.create(cwd=str(workdir), interface="cli")
    return ToolContext(run_id="", session_id=session.id, task_id=None, cwd=workdir, actor=AGENT, services=core, interface="cli")


def everything(core: CoreServices) -> str:
    """Журнал, аудит и аутбокс одним текстом — в нём не должно быть ключа."""
    return json.dumps([dict(row) for row in core.db.query("SELECT * FROM events")], ensure_ascii=False, default=str) + json.dumps(core.audit.find(limit=5000), ensure_ascii=False, default=str) + json.dumps([item.to_dict() for item in core.outbox.list()], ensure_ascii=False, default=str)


def event_for(note: Any) -> Any:
    return type("E", (), {"payload": {"notification_id": note.id, "text": note.text, "kind": note.kind, "deliver_to": ["telegram"]}, "session_id": "", "task_id": None})()


@async_test
async def test_telegram_sends_through_the_outbox_and_keeps_the_bot_key_out_of_the_journal(isolated_home, workdir):
    """Канал — коннектор с одним действием (FR-UI-009): по умолчанию сообщение ждёт человека, гейт «авто» отпускает его;
    ненастроенный канал объясняет, чего не хватает; ключ бота — только в адресе запроса: не в журнале и не в тексте ошибки."""
    chat = Chat()
    await chat.start()
    core = core_of(isolated_home, chat)
    try:
        ctx = ctx_of(core, workdir)
        assert "telegram_send" in core.registry.names() and "telegram.send" in core.procedures.actions.names() and core.registry.get("telegram_send").deferred
        waiting = await core.outbox.submit(ctx, "telegram", "send", {"text": "привет"})
        assert waiting.waiting and chat.requests == []  # внешняя запись — с одобрения человека
        core.outbox.cancel(waiting.item.id, OWNER)
        sent = await core.outbox.submit(ctx, "telegram", "send", {"text": "привет"}, gate="auto", key="hello-once")
        assert sent.item.sent and sent.item.response == {"message_id": 1, "chat": 42} and chat.requests[-1]["path"] == f"/tg/bot{TG_TOKEN}/sendMessage"
        assert chat.requests[-1]["body"] == {"chat_id": "42", "text": "привет", "disable_web_page_preview": True}
        chat.updates = [{"update_id": 7, "message": {"chat": {"id": 42, "type": "private", "first_name": "Влада"}}}, {"update_id": 8, "message": {"chat": {"id": 42, "type": "private", "first_name": "Влада"}}}, {"update_id": 9, "channel_post": {"chat": {"id": -5, "type": "channel", "title": "Канал"}}}]
        assert await core.channels.chats() == {"chats": [{"chat_id": "42", "type": "private", "title": "Влада", "username": ""}, {"chat_id": "-5", "type": "channel", "title": "Канал", "username": ""}]}  # получателя выбирают из тех, кто уже писал боту
        connector = core.connectors.get("telegram")
        connector.context.config["base_url"] = "http://127.0.0.1:9/tg"  # адрес недоступен
        with pytest.raises(ConnectorError) as unreachable:
            await connector.send("send", {"text": "x"}, idempotency_key="k2")
        assert unreachable.value.code == "http.transport" and TG_TOKEN not in str(unreachable.value)
        connector.context.config["base_url"] = chat.url + "/tg"
        connector.context.config.pop("chat_id")
        with pytest.raises(ConnectorError) as unconfigured:
            await connector.send("send", {"text": "x"}, idempotency_key="k3")
        assert unconfigured.value.code == "connector.config" and "chat_id" in str(unconfigured.value)
        assert TG_TOKEN not in everything(core)
    finally:
        await core.close()
        await chat.stop()


@async_test
async def test_notifications_reach_telegram_and_the_channel_is_enabled_from_the_interface(isolated_home, workdir):
    """Уведомление ядла уходит в канал из ``notifications.channels`` тем же путём через аутбокс (FR-UI-009, FR-UI-006):
    повтор события не шлёт второе сообщение, хук владельца на завершение задачи тоже отправляет в канал. Канал включается
    из интерфейса без перезапуска и проверяется тестовым сообщением (FR-UI-018)."""
    chat = Chat()
    await chat.start()
    data = {"gateway": {"url": "http://127.0.0.1:9", "autostart": False, "retries": 0}, "connectors": {"telegram": {"base_url": chat.url + "/tg"}}}
    core = CoreServices.create(CoreConfig.from_dict(data, home=isolated_home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    try:
        core.channels.start()
        ctx = ctx_of(core, workdir)
        core.secrets.set("TELEGRAM_BOT_TOKEN", TG_TOKEN)
        note = core.notifications.notify("task_done", "Задача «Пример» завершена")
        assert await core.channels.drain() == 0 and core.outbox.list() == []  # получатель не задан: уведомление осталось в ленте
        api = CoreApi(core)
        before = (await api.admin("channels", "list"))["channel"]
        assert before["ready"] is False and "chat_id" in before["missing"] and before["token_set"] is True and before["mirror"] is False
        enabled = await api.admin("channels", "set", {"chat_id": "42", "mirror": True})
        assert enabled["ready"] is True and enabled["mirror"] is True and "telegram_send" in core.registry.names()
        stored = CoreConfig.load(isolated_home.root)
        assert stored.connectors["telegram"] == {"base_url": chat.url + "/tg", "chat_id": "42"} and stored.notifications == {"channels": ["telegram"]}
        mirrored = core.notifications.notify("task_done", "Вторая задача завершена")
        assert mirrored.delivered_to == ["telegram"] and await core.channels.drain() == 1 and chat.requests[-1]["body"] == {"chat_id": "42", "text": "Вторая задача завершена", "disable_web_page_preview": True}
        assert core.notifications.get(mirrored.id).delivered_to == ["telegram"]
        assert await core.channels.handle(event_for(mirrored)) == 1 and len(chat.requests) == 1  # тот же ключ: сообщение не повторяется
        assert await core.channels.handle(event_for(note)) == 1 and chat.requests[-1]["body"]["text"] == "Задача «Пример» завершена"  # канал отдельного уведомления (deliver_to)

        core.config.hooks = {"task.completed": [{"outbox": {"connector": "telegram", "action": "send", "args": {"text": "Задача завершена"}}}]}
        outcome = await core.hooks.run("task.completed", {"task": {"title": "Пример"}}, ctx)
        assert outcome.ran == 1 and chat.requests[-1]["body"]["text"] == "Задача завершена" and core.outbox.list()[0].sent
        check = await api.admin("channels", "test", {})
        assert check["sent"] is True and check["response"]["message_id"] == 4 and chat.requests[-1]["body"]["text"].startswith("Проверка канала Telegram")
        chat.updates = [{"update_id": 3, "message": {"chat": {"id": 42, "type": "private", "first_name": "Влада"}}}]
        assert await api.admin("channels", "chats") == {"chats": [{"chat_id": "42", "type": "private", "title": "Влада", "username": ""}]}  # получателя выбирают из тех, кто уже писал боту
        assert TG_TOKEN not in everything(core)
    finally:
        await core.close()
        await chat.stop()


@async_test
async def test_a_denying_rule_stops_delivery_to_the_channel(isolated_home, workdir):
    """Запрет правила не перекрывается гейтом «авто» доставки (I-09): уведомление в канал не уходит, предложение отклонено."""
    chat = Chat()
    await chat.start()
    core = core_of(isolated_home, chat, {"effect": "deny", "tools": ["telegram.*"], "title": "Telegram молчит"})
    try:
        core.notifications.mirror = ["telegram"]
        core.channels.start()
        core.notifications.notify("info", "под запретом")
        assert await core.channels.drain() == 0 and chat.requests == [] and core.outbox.list()[0].status == "rejected"
    finally:
        await core.close()
        await chat.stop()
