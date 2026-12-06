"""Служба календаря (FR-AST-003, FR-AST-004): единый список событий личного календаря и внешних подписок,
запись — в личный календарь напрямую, в Google и CalDAV — через аутбокс (внешняя запись всегда идёт очередью
«предложено → гейт → отправлено», FR-TEAM-009). Подписки (ICS-ссылка, HTML-расписание) только читаются и кэшируются.
"""

from __future__ import annotations

import base64
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from chebubryator3000.core.calendar.model import CalendarEvent
from chebubryator3000.core.calendar.providers import CalDAVCalendar, CalendarError, CalendarProvider, GoogleCalendar, HtmlSchedule, IcsSubscription, LocalCalendar
from chebubryator3000.core.connectors.base import Connector, ConnectorAction, ConnectorContext
from chebubryator3000.core.http import Http
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.risk import Effect
from chebubryator3000.core.scheduler.service import zone
from chebubryator3000.core.telemetry import get_logger

log = get_logger("calendar")

LOCAL, GOOGLE, CALDAV, ICS, HTML = "local", "google", "caldav", "ics", "html"
KINDS: tuple[str, ...] = (LOCAL, GOOGLE, CALDAV, ICS, HTML)
FIELDS = ("title", "start", "end", "all_day", "description", "location")


def slug(name: str) -> str:
    """Имя для коннектора и инструментов — только ASCII (имена функций для модели допускают латиницу и цифры);
    нелатинское имя заменяется устойчивым хэшем."""
    text = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return text or f"c{stable_hash(name, length=8)}"


def file_stem(name: str) -> str:
    """Имя файла календаря: буквы и цифры любого алфавита, прочее — подчёркиванием."""
    return re.sub(r"[^\w]+", "_", name.strip(), flags=re.UNICODE).strip("_") or "calendar"


def moment(value: Any, tz: Any = timezone.utc) -> datetime:
    """ISO 8601 (с зоной или в поясе владельца) → момент UTC; число — эпоха."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=tz)


def event_from(payload: dict[str, Any], calendar: str = "", tz: Any = timezone.utc) -> CalendarEvent:
    """Событие из полезной нагрузки аутбокса или аргументов инструмента (моменты — в поясе владельца, если без зоны)."""
    all_day = bool(payload.get("all_day"))
    start = moment(payload["start"], tz)
    end = moment(payload["end"], tz) if payload.get("end") else start
    if all_day and end <= start:
        end = start + timedelta(days=1)  # целый день заканчивается началом следующего
    return CalendarEvent(str(payload.get("id") or ""), str(payload.get("title") or "(без названия)"), start, end, calendar, all_day, str(payload.get("description") or ""), str(payload.get("location") or ""))


def changes_of(payload: dict[str, Any], tz: Any = timezone.utc) -> dict[str, Any]:
    """Что меняется в событии: только заданные поля; моменты — в UTC."""
    changes: dict[str, Any] = {}
    for key in FIELDS:
        if payload.get(key) is None:
            continue
        changes[key] = moment(payload[key], tz) if key in ("start", "end") else payload[key]
    return changes


class CalendarConnector(Connector):
    """Личный календарь во внешней системе (Google, CalDAV) как коннектор аутбокса: действия записи — события."""

    def __init__(self, context: ConnectorContext, provider: CalendarProvider, tz: Any = timezone.utc) -> None:
        super().__init__(context)
        self.provider = provider
        self.tz = tz
        self.name = f"calendar_{slug(provider.name)}"
        event = {"title": {"type": "string"}, "start": {"type": "string", "description": "Начало, ISO 8601 (без зоны — в поясе владельца)"}, "end": {"type": "string"}, "all_day": {"type": "boolean"}, "description": {"type": "string"}, "location": {"type": "string"}}
        identifier = {"type": "string", "description": "Идентификатор события"}
        self.actions = {
            "create_event": ConnectorAction("create_event", Effect.ADDITIVE, f"Создать событие в календаре «{provider.name}» — через аутбокс после гейта", (), f"{self.name}_create", {"type": "object", "properties": event, "required": ["title", "start"], "additionalProperties": False}),
            "update_event": ConnectorAction("update_event", Effect.MODIFY, f"Изменить событие в календаре «{provider.name}» — через аутбокс после гейта", (), f"{self.name}_update", {"type": "object", "properties": {"id": identifier, **event}, "required": ["id"], "additionalProperties": False}),
            "delete_event": ConnectorAction("delete_event", Effect.DESTROY, f"Удалить событие в календаре «{provider.name}» — через аутбокс после гейта", (), f"{self.name}_delete", {"type": "object", "properties": {"id": identifier}, "required": ["id"], "additionalProperties": False}),
        }

    def host(self) -> str:
        return self.provider.host if isinstance(self.provider, GoogleCalendar) else urlparse(getattr(self.provider, "url", "")).netloc

    async def send(self, action: str, payload: dict[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        if action == "create_event":
            return {"id": await self.provider.create(event_from(payload, self.provider.name, self.tz)), "calendar": self.provider.name}
        if action == "update_event":
            event = await self.provider.update(str(payload["id"]), changes_of(payload, self.tz))
            return {"id": event.id, "title": event.title, "status": "updated"}
        if action == "delete_event":
            await self.provider.delete(str(payload["id"]))
            return {"id": payload["id"], "status": "deleted"}
        raise CalendarError(f"У календаря «{self.provider.name}» нет действия «{action}»", code="calendar.action")


class CalendarService:
    def __init__(self, core: Any) -> None:
        self.core = core
        self._providers: dict[str, CalendarProvider] | None = None
        self.problems: dict[str, str] = {}  # какой календарь не ответил при последнем запросе

    @property
    def tz(self) -> Any:
        return zone(str(self.core.config.timezone or ""))

    # --- провайдеры ------------------------------------------------------------------------------------------------------
    def providers(self) -> dict[str, CalendarProvider]:
        """Календари из ``assistant.calendars``; без настройки — личный файл ICS."""
        if self._providers is None:
            self._providers = self._build()
        return self._providers

    def _http(self) -> Http:
        http = getattr(self.core.connectors, "http", None) if self.core.connectors is not None else None
        return http or Http(timeout_s=30.0)

    def _build(self) -> dict[str, CalendarProvider]:
        entries = list((self.core.config.assistant or {}).get("calendars") or []) or [{"name": "личный", "type": LOCAL}]
        found: dict[str, CalendarProvider] = {}
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("name"):
                continue
            name, kind = str(entry["name"]), str(entry.get("type") or LOCAL)
            try:
                found[name] = self._one(name, kind, entry)
            except Exception as exc:  # noqa: BLE001 - неработающий календарь не должен мешать остальным
                log.warning("Календарь не подключён", calendar=name, error=str(exc))
        return found

    def _one(self, name: str, kind: str, entry: dict[str, Any]) -> CalendarProvider:
        tz = self.tz
        http = self._http()
        secrets = self.core.secrets
        if kind == LOCAL:
            return LocalCalendar(name, self.core.home.root / "calendar" / f"{file_stem(name)}.ics", tz)
        if kind == GOOGLE:
            return GoogleCalendar(name, http, secrets.require(str(entry.get("token_secret") or "GOOGLE_CALENDAR_TOKEN")), tz, calendar_id=str(entry.get("calendar_id") or "primary"), base_url=str(entry.get("base_url") or ""))
        if kind == CALDAV:
            headers: dict[str, str] = {}
            if entry.get("user"):  # базовая аутентификация: пароль — секрет, в конфигурации только его имя
                password = secrets.require(str(entry.get("password_secret") or "CALDAV_PASSWORD"))
                headers["Authorization"] = "Basic " + base64.b64encode(f"{entry['user']}:{password}".encode()).decode()
            elif entry.get("token_secret"):
                headers["Authorization"] = f"Bearer {secrets.require(str(entry['token_secret']))}"
            if not entry.get("url"):
                raise CalendarError(f"CalDAV-календарю «{name}» нужен url", code="calendar.config")
            return CalDAVCalendar(name, http, str(entry["url"]), tz, headers=headers)
        if kind == ICS:
            source = str(entry.get("url") or entry.get("path") or "")
            if not source:
                raise CalendarError(f"Подписке «{name}» нужна url или path", code="calendar.config")
            return IcsSubscription(name, source, tz, self.core.db, http=http if source.startswith("http") else None, ttl_s=float(entry.get("ttl_s") or 3600))
        if kind == HTML:
            return HtmlSchedule(name, str(entry.get("url") or ""), tz, self.core.db, http=http, ttl_s=float(entry.get("ttl_s") or 3600))
        raise CalendarError(f"Неизвестный тип календаря «{kind}»: {', '.join(KINDS)}", code="calendar.config")

    def get(self, name: str | None) -> CalendarProvider:
        providers = self.providers()
        if name:
            found = providers.get(name)
            if found is None:
                raise CalendarError(f"Календаря «{name}» нет: {', '.join(providers) or 'календари не настроены'}", code="calendar.unknown")
            return found
        for provider in providers.values():
            if provider.writable:  # запись по умолчанию — в первый личный календарь
                return provider
        raise CalendarError("Нет календаря, в который можно писать: добавьте календарь типа local в assistant.calendars", code="calendar.read-only")

    def status(self) -> list[dict[str, Any]]:
        return [{**provider.describe(), "writable": provider.writable} for provider in self.providers().values()]

    # --- чтение ---------------------------------------------------------------------------------------------------------
    async def events(self, start: datetime, end: datetime, *, calendars: list[str] | None = None) -> list[CalendarEvent]:
        """События всех (или названных) календарей в полуинтервале ``[start, end)``, по времени начала."""
        self.problems = {}
        chosen = [self.get(name) for name in calendars] if calendars else list(self.providers().values())
        found: list[CalendarEvent] = []
        for provider in chosen:
            try:
                found.extend(await provider.events(start, end))
            except Exception as exc:  # noqa: BLE001 - один календарь не должен закрывать остальные
                self.problems[provider.name] = str(exc)
                log.warning("Календарь не ответил", calendar=provider.name, error=str(exc))
        return sorted(found, key=lambda event: (event.start, event.title))

    async def find(self, event_id: str, calendar: str | None = None) -> CalendarEvent | None:
        """Событие по идентификатору: в названном календаре или во всех (окно — год назад и год вперёд)."""
        today = datetime.now(timezone.utc)
        providers = [self.get(calendar)] if calendar else list(self.providers().values())
        for provider in providers:
            try:
                for event in await provider.events(today - timedelta(days=365), today + timedelta(days=365)):
                    if event.id == event_id:
                        return event
            except Exception as exc:  # noqa: BLE001 - неответивший календарь не мешает остальным
                self.problems[provider.name] = str(exc)
        return None

    async def refresh(self, name: str) -> int:
        count = await self.get(name).refresh()
        return int(count or 0)

    # --- запись ---------------------------------------------------------------------------------------------------------
    async def write(self, action: str, payload: dict[str, Any], calendar: str | None = None) -> tuple[CalendarProvider, dict[str, Any] | None]:
        """Запись в календарь: личный файл — сразу (это хранилище владельца), Google и CalDAV — через аутбокс (тогда
        результат ``None``, и вызывающий делает предложение в очередь). Возвращает провайдер и результат или ``None``."""
        provider = self.get(calendar or payload.get("calendar"))
        if not provider.writable:
            raise CalendarError(f"Календарь «{provider.name}» только для чтения", code="calendar.read-only")
        if not isinstance(provider, LocalCalendar):
            if self.core.connectors is None or not self.core.connectors.has(f"calendar_{slug(provider.name)}"):
                raise CalendarError(f"Календарь «{provider.name}» не подключён для записи", code="calendar.read-only")
            return provider, None
        if action == "create_event":
            return provider, {"id": await provider.create(event_from(payload, provider.name, self.tz)), "status": "created"}
        if action == "update_event":
            event = await provider.update(str(payload["id"]), changes_of(payload, self.tz))
            return provider, {"id": event.id, "status": "updated"}
        if action == "delete_event":
            await provider.delete(str(payload["id"]))
            return provider, {"id": payload["id"], "status": "deleted"}
        raise CalendarError(f"Неизвестное действие «{action}»", code="calendar.action")

    def register_connectors(self) -> list[str]:
        """Внешние календари с записью — коннекторы аутбокса (действия create/update/delete event)."""
        names = []
        if self.core.connectors is None:
            return names
        for provider in self.providers().values():
            if provider.writable and not isinstance(provider, LocalCalendar):
                self.core.connectors.register(CalendarConnector(self.core.connectors.context(), provider, self.tz))
                names.append(provider.name)
        return names


__all__ = ["CalendarConnector", "CalendarService", "KINDS", "changes_of", "event_from", "file_stem", "moment", "slug"]
