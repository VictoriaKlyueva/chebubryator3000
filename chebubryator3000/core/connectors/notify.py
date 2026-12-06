"""Сообщения владельцу — тоже внешняя запись: через аутбокс (FR-TEAM-009 «сообщения», FR-FW-020, FR-UI-006).

Доставка — уведомлением ядра в ленту интерфейсов с перечнем каналов (web, cli, позже telegram). Подключён всегда:
конфигурации не нужно. Повтор с тем же ключом не плодит уведомления.
"""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.connectors.base import Connector, ConnectorAction
from chebubryator3000.core.errors import ConnectorError
from chebubryator3000.core.notifications import NotificationService
from chebubryator3000.core.risk import Effect

CHANNELS: tuple[str, ...] = ("web", "cli", "telegram")  # внешний канал — коннектор channels.py (FR-UI-009)
SCAN_LIMIT = 300


class NotifyConnector(Connector):
    name = "notify"
    actions = {
        "send": ConnectorAction(
            "send",
            Effect.ADDITIVE,
            "Отправить уведомление владельцу в каналы интерфейсов — через аутбокс после гейта",
            (),
            "notify_send",
            {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "maxLength": 2000},
                    "kind": {"type": "string", "description": "Вид уведомления: info, reminder, task_done, review_requested"},
                    "channels": {"type": "array", "items": {"type": "string", "enum": list(CHANNELS)}},
                },
                "required": ["text"],
                "additionalProperties": False,
            },
        ),
    }

    def host(self) -> str:
        return "notify"

    async def send(self, action: str, payload: dict[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        notifications: NotificationService = self.context.services.notifications
        existing = next((note for note in notifications.list(limit=SCAN_LIMIT) if note.data.get("idempotency_key") == idempotency_key), None)
        if existing is not None:
            return {"id": existing.id, "existed": True}
        text = str(payload.get("text") or "").strip()
        if not text:
            raise ConnectorError("В действии notify.send пуст текст (text)", code="connector.payload")
        kind = str(payload.get("kind") or "info")
        if kind not in NotificationService.KINDS:
            kind = "info"
        channels = [str(channel) for channel in payload.get("channels") or ["web", "cli"]]
        note = notifications.notify(kind, text[:2000], session_id=payload.get("session_id") or None, task_id=payload.get("task_id") or None, deliver_to=channels, data={"idempotency_key": idempotency_key})
        return {"id": note.id, "channels": channels, "kind": kind}


__all__ = ["CHANNELS", "NotifyConnector"]
