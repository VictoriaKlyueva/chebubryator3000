"""Инструменты напоминаний и расписаний (FR-AST-002, FR-TASK-008): модель создаёт, переносит и удаляет напоминания и
запланированные задачи — текст из естественного языка она разбирает сама, инструмент проверяет формат и пояс.
Подтверждение получения напоминания — за человеком (интерфейс); агент его не ставит (I-05).
"""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.scheduler.service import CHANNELS, NOTIFY, TASK, SchedulerService, local_time
from chebubryator3000.core.tools.base import Tool, ToolContext, ToolResult

WHEN: dict[str, Any] = {
    "at": {"type": "string", "description": "Когда однократно: ISO 8601 (2026-12-03T18:00; без зоны — в поясе владельца) или относительно — «+45m», «+2h», «+3d»"},
    "cron": {"type": "string", "description": "Когда повторяется: cron из пяти полей «минута час день месяц день_недели», например «0 9 * * 1-5» — каждый будний день в 9:00"},
}
TIMEZONE = {"type": "string", "description": "Пояс задания — имя IANA (Europe/Moscow); по умолчанию пояс владельца"}

CREATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "text": {"type": "string", "description": "Текст напоминания — что и когда, одним предложением"},
        **WHEN,
        "deliver_to": {"type": "array", "items": {"type": "string", "enum": list(CHANNELS)}, "description": "Каналы доставки (по умолчанию — канал ассистента)"},
        "ack": {"type": "boolean", "description": "Нужно ли подтверждение получения (по умолчанию — да)"},
        "timezone": TIMEZONE,
    },
    "required": ["text"],
    "additionalProperties": False,
}
ID_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"id": {"type": "string", "description": "Идентификатор (job_…)"}}, "required": ["id"], "additionalProperties": False}
MOVE_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"id": {"type": "string", "description": "Идентификатор (job_…)"}, **WHEN, "timezone": TIMEZONE}, "required": ["id"], "additionalProperties": False}
TASK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Название задачи"},
        "text": {"type": "string", "description": "Что сделать агенту — задание словами владельца"},
        **WHEN,
        "cwd": {"type": "string", "description": "Папка проекта, в которой работать (по умолчанию — дом владельца)"},
        "kind": {"type": "string", "description": "Тип задачи (процедура фреймворка); по умолчанию — свободный запрос"},
        "timezone": TIMEZONE,
    },
    "required": ["title", "text"],
    "additionalProperties": False,
}


def _scheduler(ctx: ToolContext) -> SchedulerService:
    scheduler = ctx.services.scheduler if ctx.services is not None else None
    if scheduler is None:
        raise Chebubryator3000Error("Планировщик недоступен в этой сборке ядра", code="schedule.unavailable")
    return scheduler


def _when(args: dict[str, Any]) -> dict[str, Any]:
    """Аргументы момента для планировщика: ровно один из ``at`` / ``cron``."""
    at, cron = args.get("at"), args.get("cron")
    if bool(at) == bool(cron):
        raise ValueError("задайте ровно одно из полей: at (однократно) или cron (повторяется)")
    return {"at": at} if at else {"cron": cron}


class ReminderCreate(Tool):
    name = "reminder_create"
    description = "Поставить напоминание владельцу: однократно (at) или повторяющиеся (cron). Доставка — уведомлением в выбранный канал, с подтверждением получения."
    parameters = CREATE_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.ADDITIVE
    risk_level = RiskLevel.LOW

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            when = _when(args)
            action: dict[str, Any] = {"text": args["text"], "ack": bool(args.get("ack", True))}
            if args.get("deliver_to"):
                action["deliver_to"] = args["deliver_to"]
            job = _scheduler(ctx).add(kind=NOTIFY, title=str(args["text"])[:200], action=action, tz=str(args.get("timezone") or ""), by=ctx.actor, **when)
        except (ValueError, Chebubryator3000Error) as exc:
            return ToolResult.failure(str(exc), next_step="Уточните время: ISO 8601, «+45m» или cron из пяти полей", code="reminder.invalid")
        return ToolResult.success(f"Напоминание поставлено: {job.id}, сработает {local_time(job.next_run, job.zone)}.", data=job.to_dict())


class ReminderList(Tool):
    name = "reminder_list"
    description = "Действующие напоминания: идентификатор, текст, когда сработает."
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        jobs = _scheduler(ctx).list(kind=NOTIFY)
        if not jobs:
            return ToolResult.success("Напоминаний нет.")
        lines = [f"{job.id} — {job.title} — {job.describe()}" for job in jobs]
        return ToolResult.success("Напоминания:\n" + "\n".join(lines), data={"reminders": [job.to_dict() for job in jobs]})


class ReminderMove(Tool):
    name = "reminder_move"
    description = "Перенести напоминание на другое время (at) или сделать повторяющимся (cron)."
    parameters = MOVE_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.MODIFY
    risk_level = RiskLevel.MEDIUM

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            job = _scheduler(ctx).reschedule(str(args["id"]), tz=str(args.get("timezone") or ""), by=ctx.actor, **_when(args))
        except (ValueError, Chebubryator3000Error) as exc:
            return ToolResult.failure(str(exc), next_step="Сверьте идентификатор (reminder_list) и время", code="reminder.invalid")
        return ToolResult.success(f"Напоминание {job.id} перенесено: {job.describe()}.", data=job.to_dict())


class ReminderDelete(Tool):
    name = "reminder_delete"
    description = "Удалить напоминание."
    parameters = ID_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.MODIFY  # запись расписания гаснет, но остаётся в журнале; поставить заново может и агент
    risk_level = RiskLevel.MEDIUM

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        job = _scheduler(ctx).find(str(args["id"]))
        if job is None or job.kind != NOTIFY:
            return ToolResult.failure(f"Напоминание {args['id']} не найдено", next_step="Сверьте идентификатор по reminder_list", code="reminder.not-found")
        _scheduler(ctx).remove(job.id, by=ctx.actor)
        return ToolResult.success(f"Напоминание {job.id} удалено («{job.title}»).", data={"id": job.id})


class ScheduleCreate(Tool):
    name = "schedule_create"
    description = "Запланировать задачу агенту: однократно (at) или по расписанию (cron). В момент запуска создаётся задача и агент работает в фоне — интерфейсы могут быть закрыты."
    parameters = TASK_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.ADDITIVE
    risk_level = RiskLevel.MEDIUM  # запуск агента без человека рядом — трата бюджета; по правилам сессии может спрашивать

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            action: dict[str, Any] = {"text": args["text"]}
            for key in ("cwd", "kind"):
                if args.get(key):
                    action[key] = args[key]
            if ctx.project_id:
                action["project_id"] = ctx.project_id
            job = _scheduler(ctx).add(kind=TASK, title=str(args["title"])[:200], action=action, tz=str(args.get("timezone") or ""), by=ctx.actor, **_when(args))
        except (ValueError, Chebubryator3000Error) as exc:
            return ToolResult.failure(str(exc), next_step="Уточните время: ISO 8601, «+45m» или cron из пяти полей", code="schedule.invalid")
        return ToolResult.success(f"Задача запланирована: {job.id}, запуск {local_time(job.next_run, job.zone)}.", data=job.to_dict())


class ScheduleList(Tool):
    name = "schedule_list"
    description = "Запланированные задачи агента: название, когда запуск, сколько раз исполнено."
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        jobs = _scheduler(ctx).list(kind=TASK)
        if not jobs:
            return ToolResult.success("Запланированных задач нет.")
        return ToolResult.success("Задачи по расписанию:\n" + "\n".join(f"{job.id} — {job.title} — {job.describe()}; исполнено {job.runs}" for job in jobs), data={"jobs": [job.to_dict() for job in jobs]})


class ScheduleCancel(Tool):
    name = "schedule_cancel"
    description = "Отменить запланированную задачу."
    parameters = ID_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.MODIFY
    risk_level = RiskLevel.MEDIUM

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        job = _scheduler(ctx).find(str(args["id"]))
        if job is None or job.kind != TASK:
            return ToolResult.failure(f"Задание {args['id']} не найдено", next_step="Сверьте идентификатор по schedule_list", code="schedule.not-found")
        _scheduler(ctx).remove(job.id, by=ctx.actor)
        return ToolResult.success(f"Задание {job.id} отменено («{job.title}»).", data={"id": job.id})


SCHEDULER_TOOLS: tuple[Tool, ...] = (ReminderCreate(), ReminderList(), ReminderMove(), ReminderDelete(), ScheduleCreate(), ScheduleList(), ScheduleCancel())

__all__ = ["SCHEDULER_TOOLS", "ReminderCreate", "ReminderDelete", "ReminderList", "ReminderMove", "ScheduleCancel", "ScheduleCreate", "ScheduleList"]
