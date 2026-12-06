"""Инструменты календаря (FR-AST-003, FR-AST-004): расписание, создание, перенос и удаление событий, обновление
подписок. Личный календарь меняется сразу — это хранилище владельца; Google и CalDAV — предложением в аутбокс:
наружу событие уходит только после гейта (FR-TEAM-009)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from chebubryator3000.core.calendar.model import WEEKDAYS
from chebubryator3000.core.calendar.service import CalendarService, moment, slug
from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.scheduler.service import local_time
from chebubryator3000.core.tools.base import Tool, ToolContext, ToolResult

WHEN = {"type": "string", "description": "Момент, ISO 8601: 2026-12-03T18:00 (без зоны — в поясе владельца); для целого дня — 2026-12-03"}
CALENDAR = {"type": "string", "description": "Имя календаря (по умолчанию — личный)"}
LIST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"from": WHEN, "to": WHEN, "days": {"type": "integer", "minimum": 1, "maximum": 62, "description": "Сколько дней вперёд, если не задан конец (по умолчанию 7)"}, "calendars": {"type": "array", "items": {"type": "string"}, "description": "Какие календари показать (по умолчанию все)"}},
    "additionalProperties": False,
}
CREATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Название события"},
        "start": WHEN,
        "end": {**WHEN, "description": "Окончание, ISO 8601 (если не задано — start + duration_minutes)"},
        "duration_minutes": {"type": "integer", "minimum": 1, "maximum": 43200, "description": "Длительность в минутах (по умолчанию 60)"},
        "all_day": {"type": "boolean", "description": "Событие на весь день"},
        "description": {"type": "string"},
        "location": {"type": "string"},
        "calendar": CALENDAR,
    },
    "required": ["title", "start"],
    "additionalProperties": False,
}
UPDATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "Идентификатор события (из calendar_list)"},
        "calendar": CALENDAR,
        "title": {"type": "string"},
        "start": WHEN,
        "end": WHEN,
        "shift_minutes": {"type": "integer", "description": "Перенести на столько минут вперёд (отрицательное — назад)"},
        "description": {"type": "string"},
        "location": {"type": "string"},
    },
    "required": ["id"],
    "additionalProperties": False,
}
ID_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"id": {"type": "string", "description": "Идентификатор события"}, "calendar": CALENDAR}, "required": ["id"], "additionalProperties": False}
REFRESH_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"calendar": {"type": "string", "description": "Имя подписки (ICS или HTML-расписание)"}}, "required": ["calendar"], "additionalProperties": False}


class _CalendarTool(Tool):
    def __init__(self, service: CalendarService) -> None:
        self.service = service

    @property
    def tz(self) -> Any:
        return self.service.tz

    def _start(self, args: dict[str, Any]) -> datetime:
        return moment(args["start"], self.tz)

    def _end(self, args: dict[str, Any], start: datetime) -> datetime:
        if args.get("end"):
            return moment(args["end"], self.tz)
        if args.get("all_day"):
            return start + timedelta(days=1)
        return start + timedelta(minutes=int(args.get("duration_minutes") or 60))

    async def _write(self, ctx: ToolContext, action: str, payload: dict[str, Any], calendar: str | None, verb: str) -> ToolResult:
        """Запись: личный календарь — сразу; внешний — предложение в аутбокс, наружу после гейта."""
        try:
            provider, done = await self.service.write(action, payload, calendar)
            if done is not None:
                return ToolResult.success(f"Событие {verb} в календаре «{provider.name}»: {done['id']}.", data=done)
            submission = await ctx.services.outbox.submit(ctx, f"calendar_{slug(provider.name)}", action, payload)
        except (Chebubryator3000Error, ValueError, KeyError) as exc:
            return ToolResult.failure(str(exc), next_step="Сверьте имя календаря и формат времени (ISO 8601)", code="calendar.invalid")
        output = ctx.services.outbox.output(submission.item)
        if output.get("waiting"):
            return ToolResult.success(f"Изменение календаря «{provider.name}» предложено и ждёт одобрения человека: наружу оно уйдёт после подтверждения.", data=output)
        if output.get("ok"):
            return ToolResult.success(f"Событие в календаре «{provider.name}» {verb}.", data=output)
        return ToolResult.failure(f"Изменение календаря «{provider.name}» не отправлено: {output.get('error')}", next_step="Обратитесь к человеку: агент не пишет в чужой календарь напрямую", code=f"outbox.{output.get('status')}", data=output)


class CalendarList(_CalendarTool):
    name = "calendar_list"
    description = "События календарей за период: личный, Google/CalDAV и внешние расписания (учёба, праздники) — из кэша с датой обновления."
    parameters = LIST_SCHEMA

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        tz = self.tz
        start = moment(args["from"], tz) if args.get("from") else datetime.now(timezone.utc)
        end = moment(args["to"], tz) if args.get("to") else start + timedelta(days=int(args.get("days") or 7))
        if end <= start:
            return ToolResult.failure("Конец периода раньше начала", code="calendar.range")
        events = await self.service.events(start, end, calendars=args.get("calendars") or None)
        lines = [f"{WEEKDAYS[event.start.astimezone(tz).weekday()]} {event.start.astimezone(tz).strftime('%d.%m')}: {event.when(tz)} — {event.title}" + (f" ({event.calendar})" if event.calendar else "") + (f", {event.location}" if event.location else "") for event in events]
        notes = [f"Расписание «{name}» получено {local_time(provider.fetched_at, tz)}" for name, provider in self.service.providers().items() if provider.fetched_at is not None]
        notes += [f"Календарь «{name}» не ответил: {problem}" for name, problem in self.service.problems.items()]
        body = ("Расписание:\n" + "\n".join(lines)) if lines else "В этот период событий нет."
        return ToolResult.success("\n".join([body, *notes]), data={"events": [event.to_dict(tz) for event in events], "problems": dict(self.service.problems)})


class CalendarCreate(_CalendarTool):
    name = "calendar_create"
    description = "Создать событие в календаре. Личный календарь — сразу; Google и CalDAV — через одобрение человеком."
    parameters = CREATE_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.ADDITIVE
    risk_level = RiskLevel.LOW

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        start = self._start(args)
        payload = {"title": args["title"], "start": start.isoformat(), "end": self._end(args, start).isoformat(), "all_day": bool(args.get("all_day"))}
        for key in ("description", "location"):
            if args.get(key):
                payload[key] = args[key]
        return await self._write(ctx, "create_event", payload, args.get("calendar"), "создано")


class CalendarUpdate(_CalendarTool):
    name = "calendar_update"
    description = "Изменить событие: перенести (новое начало, конец или сдвиг в минутах), переименовать, уточнить место."
    parameters = UPDATE_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.MODIFY
    risk_level = RiskLevel.MEDIUM

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        payload: dict[str, Any] = {"id": args["id"]}
        for key in ("title", "description", "location"):
            if args.get(key) is not None:
                payload[key] = args[key]
        if args.get("shift_minutes") is not None or args.get("start"):
            current = await self.service.find(args["id"], args.get("calendar"))  # перенос: нужна длительность события
            if current is None:
                return ToolResult.failure(f"Событие {args['id']} не найдено", next_step="Сверьте идентификатор по calendar_list", code="calendar.not-found")
            if args.get("start") and args.get("end"):
                payload["start"], payload["end"] = self._start(args).isoformat(), moment(args["end"], self.tz).isoformat()
            else:
                shift = timedelta(minutes=int(args.get("shift_minutes") or 0))
                length = current.end - current.start
                moved = (moment(args["start"], self.tz) if args.get("start") else current.start) + shift
                payload["start"], payload["end"] = moved.isoformat(), (moved + length).isoformat()
        elif args.get("end"):
            payload["end"] = moment(args["end"], self.tz).isoformat()
        if len(payload) == 1:
            return ToolResult.failure("Не задано, что менять", next_step="Укажите новое время, название, место или сдвиг", code="calendar.invalid")
        return await self._write(ctx, "update_event", payload, args.get("calendar"), "изменено")


class CalendarDelete(_CalendarTool):
    name = "calendar_delete"
    description = "Удалить событие календаря."
    parameters = ID_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.MODIFY  # в личном календаре событие можно поставить заново; удаление в Google/CalDAV идёт через аутбокс как необратимое
    risk_level = RiskLevel.MEDIUM

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await self._write(ctx, "delete_event", {"id": args["id"]}, args.get("calendar"), "удалено")


class CalendarRefresh(_CalendarTool):
    name = "calendar_refresh"
    description = "Обновить подписку (ICS-ссылку или HTML-расписание) из источника."
    parameters = REFRESH_SCHEMA

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            count = await self.service.refresh(str(args["calendar"]))
        except Chebubryator3000Error as exc:
            return ToolResult.failure(str(exc), next_step="Проверьте адрес подписки и доступ к сети", code="calendar.refresh")
        return ToolResult.success(f"Подписка «{args['calendar']}» обновлена: событий — {count}.", data={"count": count})


def calendar_tools(service: CalendarService) -> tuple[Tool, ...]:
    return (CalendarList(service), CalendarCreate(service), CalendarUpdate(service), CalendarDelete(service), CalendarRefresh(service))


__all__ = ["calendar_tools", "CalendarCreate", "CalendarDelete", "CalendarList", "CalendarRefresh", "CalendarUpdate"]
