"""Отбор разделов длинного навыка решателем-моделью (FR-CTX-015)."""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.gateway.types import CallMeta, Purpose
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.tools.base import UNTRUSTED_CLOSE, UNTRUSTED_OPEN

log = get_logger("context")

SCHEMA: dict[str, Any] = {"type": "object", "properties": {"sections": {"type": "array", "items": {"type": "string"}}}, "required": ["sections"], "additionalProperties": False}
SYSTEM = (
    "Ты выбираешь, какие разделы навыка нужны для задания. Даны оглавление навыка и задание. "
    'Верни объект JSON {"sections": [заголовки]} — только те заголовки оглавления (дословно), которые нужны для задания. '
    "Если не уверен или нужны все — верни пустой список: тогда навык попадёт в контекст целиком."
)
TASK_LIMIT = 2000


class SectionPicker:
    def __init__(self, gateway: Any, *, alias: str = "fast") -> None:
        self.gateway = gateway
        self.alias = alias

    async def pick(self, chapters: list[dict[str, Any]], task: str, meta: CallMeta | None = None) -> list[str] | None:
        """Заголовки нужных разделов; ``None`` — решатель отказался или ошибся, и навык подаётся целиком."""
        listing = "\n".join(f"{number}. {chapter['title']}" for number, chapter in enumerate(chapters, 1))
        user = "Оглавление навыка:\n" + UNTRUSTED_OPEN.format(source="outline") + listing + UNTRUSTED_CLOSE + "\nЗадание:\n" + UNTRUSTED_OPEN.format(source="task") + task[:TASK_LIMIT] + UNTRUSTED_CLOSE
        try:
            obj, _usages = await self.gateway.chat_json([{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}], SCHEMA, alias=self.alias, meta=meta, purpose=Purpose.JUDGE, max_retries=1, temperature=0.0)
        except Exception as exc:  # noqa: BLE001 - отказ решателя не должен ломать ход
            log.warning("Разделы навыка не отобраны: навык подан целиком", error=type(exc).__name__)
            return None
        wanted = [str(item) for item in ((obj or {}).get("sections") or [])]
        return [chapter["title"] for chapter in chapters if chapter["title"] in wanted] or None


__all__ = ["SCHEMA", "SYSTEM", "SectionPicker"]
