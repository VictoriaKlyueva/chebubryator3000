"""Канал уведомлений владельца — Telegram (FR-UI-009).

Канал — коннектор с одним действием ``send``: сообщение уходит наружу только через аутбокс (ADR-0023). Адрес и получатель —
в ``config.yaml`` (``connectors.telegram``), ключ бота — в хранилище секретов. Уведомление ядра с каналом в ``deliver_to``
уходит туда службой ``ChannelDelivery`` тем же путём — с гейтом «авто»: без вопроса, но запрет правила не перекрывается (I-09).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import urlparse

from chebubryator3000.core.connectors.base import Connector, ConnectorAction, check
from chebubryator3000.core.errors import ConnectorError
from chebubryator3000.core.events import SYSTEM_ACTOR
from chebubryator3000.core.risk import Effect
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.tools.base import ToolContext

log = get_logger("channels")
NAME = "telegram"
SECRET = "TELEGRAM_BOT_TOKEN"
TEST_TEXT = "Проверка канала Telegram: уведомления chebubryator3000 доставляются."


class TelegramConnector(Connector):
    name = NAME
    default_base_url = "https://api.telegram.org"
    actions = {
        "send": ConnectorAction(
            "send",
            Effect.ADDITIVE,
            "Отправить сообщение владельцу в Telegram — через аутбокс после гейта",
            (SECRET,),
            "telegram_send",
            {"type": "object", "properties": {"text": {"type": "string", "maxLength": 4000}}, "required": ["text"], "additionalProperties": False},
        ),
    }

    def token(self) -> str:
        return self.context.secrets.get(SECRET) or ""

    def url(self, path: str) -> str:
        return f"{self.context.setting('base_url', self.default_base_url).rstrip('/')}/bot{self.token()}/{path.lstrip('/')}"

    def host(self) -> str:
        return urlparse(self.context.setting("base_url", self.default_base_url)).netloc

    def missing(self) -> str:
        if not self.token() and not self.context.setting("chat_id"):
            return f"нужны ключ {SECRET} в «Секретах коннекторов» и chat_id в настройках канала"
        if not self.token():
            return f"нужен ключ {SECRET} в «Секретах коннекторов»"
        return "" if self.context.setting("chat_id") else "нужен chat_id в настройках канала"

    async def send(self, action: str, payload: dict[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        missing = self.missing()
        if missing:
            raise ConnectorError(f"Канал «{self.name}» не настроен: {missing}", code="connector.config")
        text = str(payload.get("text") or "").strip()
        if not text:
            raise ConnectorError("В действии telegram.send пуст текст (text)", code="connector.payload")
        body: dict[str, Any] = {"chat_id": self.context.setting("chat_id"), "text": text[:4000], "disable_web_page_preview": True}
        if self.context.setting("parse_mode") in ("HTML", "Markdown"):
            body["parse_mode"] = self.context.setting("parse_mode")
        try:
            response = await self.http.request("POST", self.url("sendMessage"), headers=self._headers(), json_body=body)
        except ConnectorError as exc:  # адрес запроса содержит ключ — в сообщении его быть не должно
            raise ConnectorError(f"уведомление Telegram: канал недоступен ({exc.code})", code=exc.code) from exc
        data = (check(response, "уведомление Telegram").json() or {}).get("result") or {}  # ответ Bot API: {ok, result}
        return {"message_id": data.get("message_id"), "chat": (data.get("chat") or {}).get("id")}

    async def chats(self) -> list[dict[str, Any]]:
        """Чаты, откуда бот уже получал сообщения: получателя выбирают из них, свой chat_id узнавать не нужно."""
        if not self.token():
            return []
        try:
            response = await self.http.request("GET", self.url("getUpdates"), params={"timeout": 0}, headers=self._headers())
        except ConnectorError as exc:  # адрес запроса содержит ключ
            raise ConnectorError(f"чаты Telegram недоступны ({exc.code})", code=exc.code) from exc
        seen: dict[str, dict[str, Any]] = {}
        for item in (check(response, "чаты Telegram").json() or {}).get("result") or []:
            chat = (item.get("message") or item.get("channel_post") or {}).get("chat") or {}
            if chat.get("id"):
                seen[str(chat["id"])] = {"chat_id": str(chat["id"]), "type": chat.get("type"), "title": chat.get("title") or chat.get("first_name") or "", "username": chat.get("username") or ""}
        return list(seen.values())


class ChannelDelivery:
    """Уведомления ядра — во внешние каналы (FR-UI-009)."""

    CHANNELS: tuple[str, ...] = (NAME,)

    def __init__(self, core: Any) -> None:
        self.core = core
        self._subscription: Any = None
        self._listener: Any = None

    def start(self) -> None:
        if self._subscription is None:
            self._subscription = self.core.bus.subscribe(lambda event: event.type == "notification" and bool(set(event.payload.get("deliver_to") or []) & set(self.CHANNELS)))
        if self._listener is None or self._listener.done():
            self._listener = asyncio.get_running_loop().create_task(self._listen())

    async def _listen(self) -> None:
        assert self._subscription is not None
        while True:
            event = await self._subscription.queue.get()
            try:
                await self.handle(event)
            except Exception:  # noqa: BLE001 - фон не должен ронять ядро
                log.exception("Доставка уведомления в канал упала", session_id=event.session_id)

    async def drain(self) -> int:
        """Доставить всё накопленное в шине сейчас (тесты, завершение работы)."""
        sent = 0
        if self._subscription is not None:
            while not self._subscription.queue.empty():
                sent += await self.handle(self._subscription.queue.get_nowait())
        return sent

    async def handle(self, event: Any) -> int:
        sent = 0
        payload = event.payload
        nid = str(payload.get("notification_id") or "")
        for channel in [name for name in self.CHANNELS if name in (payload.get("deliver_to") or [])]:
            if self.core.connectors is None or self.core.connectors.get(channel) is None:
                continue  # канал не настроен: уведомление осталось в ленте интерфейсов
            ctx = ToolContext(run_id="", session_id=event.session_id or "", task_id=event.task_id, cwd=self.core.home.root, actor=SYSTEM_ACTOR, services=self.core, step="notification")
            outcome = await self.core.outbox.submit(ctx, channel, "send", {"text": str(payload.get("text") or "")}, gate="auto", key=f"notification:{nid}:{channel}")
            if outcome.item.sent:
                self.core.notifications.mark_delivered(nid, channel)
                sent += 1
        return sent

    async def stop(self) -> None:
        if self._listener is not None and not self._listener.done():
            self._listener.cancel()
            await asyncio.gather(self._listener, return_exceptions=True)
        if self._subscription is not None:
            self.core.bus.unsubscribe(self._subscription)
        self._listener = self._subscription = None

    def describe(self) -> dict[str, Any]:
        """Состояние канала для интерфейса: настроен ли, чего не хватает, уходит ли туда каждое уведомление."""
        connector = self.core.connectors.get(NAME) if self.core.connectors is not None else None
        chat_id = str(connector.context.setting("chat_id") or "") if connector is not None else str(((self.core.config.connectors or {}).get(NAME) or {}).get("chat_id") or "")
        token_set = bool(self.core.secrets.get(SECRET))
        absent = [text for text, missing in ((f"ключ {SECRET} в «Секретах коннекторов»", not token_set), ("получатель chat_id", not chat_id)) if missing]
        return {"name": NAME, "title": "Telegram", "ready": not absent, "missing": ("нужны " if len(absent) > 1 else "нужен ") + " и ".join(absent) if absent else "", "chat_id": chat_id, "token_set": token_set, "mirror": NAME in self.core.notifications.mirror}

    async def _connector(self) -> TelegramConnector:
        """Коннектор канала — подключается при первом обращении: настройка из интерфейса не ждёт перезапуска ядра."""
        if self.core.connectors.get(NAME) is None:
            self.core.connectors.register(TelegramConnector(self.core.connectors.context((self.core.config.connectors or {}).get(NAME) or {})))
            self.core.connectors.declare(self.core.procedures.actions)
            for tool in self.core.connectors.tools():
                if self.core.registry.get(tool.name) is None:
                    self.core.registry.register(tool)
        return self.core.connectors.get(NAME)

    async def chats(self) -> dict[str, Any]:
        """Чаты, откуда боту уже писали: получателя выбирают из них."""
        return {"chats": await (await self._connector()).chats()}

    async def test(self, by: Any) -> dict[str, Any]:
        """Отправить проверочное сообщение (FR-UI-026): тем же путём, что и уведомления, — через аутбокс."""
        await self._connector()
        ctx = ToolContext(run_id="", session_id="", task_id=None, cwd=self.core.home.root, actor=by, services=self.core, interface="web", step="channel-test")
        outcome = await self.core.outbox.submit(ctx, NAME, "send", {"text": TEST_TEXT}, gate="auto", key=f"channel-test:{time.time_ns()}")
        item = outcome.item
        return {"sent": item.sent, "status": item.status, "error": item.error, "response": item.response, "channel": self.describe()}

    async def enable(self, chat_id: str, *, mirror: bool | None = None) -> dict[str, Any]:
        """Задать получателя и включить канал сразу — без перезапуска ядра; ``mirror`` — пускать туда каждое уведомление."""
        section = {"chat_id": chat_id}
        if mirror is not None:
            self.core.notifications.mirror = [NAME] if mirror else []
            channels = list(self.core.notifications.mirror)

        def mutate(config: dict[str, Any]) -> None:
            config.setdefault("connectors", {})[NAME] = {**(config.get("connectors", {}).get(NAME) or {}), **section}
            if mirror is not None:
                config["notifications"] = {**(config.get("notifications") or {}), "channels": channels}

        _save_config(self.core, mutate)
        self.core.config.connectors = {**(self.core.config.connectors or {}), NAME: {**((self.core.config.connectors or {}).get(NAME) or {}), **section}}
        if mirror is not None:
            self.core.config.notifications = {**(self.core.config.notifications or {}), "channels": channels}
        (await self._connector()).context.config.update(section)
        return self.describe()


def _save_config(core: Any, mutate: Any) -> None:
    from chebubryator3000.core.admin import _write_config  # импорт по требованию: admin знает ядро, ядро — его

    _write_config(core, mutate)


__all__ = ["ChannelDelivery", "TelegramConnector"]
