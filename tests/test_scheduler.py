"""Планировщик и напоминания (FR-TASK-008, FR-AST-002): cron с поясом, разовые запуски, работа при закрытых интерфейсах,
политика пропуска, инструменты агента, подтверждение получения — только человеком."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import HumanOnly, ValidationError
from chebubryator3000.core.events import Actor
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.scheduler import Cron
from chebubryator3000.core.tasks import TaskStatus
from chebubryator3000.core.timeutil import now
from chebubryator3000.core.tools.base import ToolContext
from tests.support import async_test
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish

AGENT = Actor("agent", "pr_main", "chebubryator3000")
MOSCOW = ZoneInfo("Europe/Moscow")


async def make(home: Any, *replies: dict[str, Any], assistant: dict[str, Any] | None = None) -> tuple[CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.enqueue(*replies)
    data: dict[str, Any] = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    if assistant:
        data["assistant"] = assistant
    return CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG)), server


def context(core: CoreServices, workdir: Path, session: Any) -> ToolContext:
    return ToolContext(run_id="", session_id=session.id, task_id=None, cwd=workdir, actor=AGENT, services=core, interface="cli")


def schedule_events(core: CoreServices) -> list[str]:
    return [str(event.payload.get("kind")) for event in core.events.list("", types=("schedule",))]


def make_late(core: CoreServices, job_id: str, seconds: float) -> None:
    """Имитировать простой: момент запуска задания — ``seconds`` назад."""
    core.db.execute("UPDATE schedule_jobs SET at = ?, next_run = ? WHERE id = ?", (now() - seconds, now() - seconds, job_id))


# --- cron -----------------------------------------------------------------------------------------------------------------


def test_cron_parses_fields_and_finds_the_next_moment_in_the_job_timezone():
    utc = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)  # пятница
    assert Cron.parse("0 9 * * 1-5").next_after(utc) == utc.replace(day=7, hour=9, minute=0)  # понедельник 9:00
    assert Cron.parse("*/15 9-17 * * *").next_after(utc.replace(minute=7)) == utc.replace(minute=15)
    assert Cron.parse("30 2 29 2 *").next_after(utc) == utc.replace(year=2028, month=2, day=29, hour=2, minute=30)  # високосный год
    assert Cron.parse("0 9 1 JAN MON").next_after(utc) == utc.replace(year=2027, month=1, day=1, hour=9, minute=0)  # 1 января 2027 — пятница: день месяца или день недели
    assert Cron.parse("0 0 31 2 *").next_after(utc) is None  # 31 февраля не бывает — горизонт исчерпан
    assert Cron.parse("5/15 8 * * *").minutes == frozenset({5, 20, 35, 50})  # от 5 до конца диапазона с шагом 15
    moscow = Cron.parse("0 9 * * *").next_after(datetime(2026, 12, 3, 23, 30, tzinfo=timezone.utc).astimezone(MOSCOW))
    assert moscow.utcoffset() == timedelta(hours=3) and moscow.astimezone(timezone.utc) == datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc)  # 9:00 по Москве = 6:00 UTC
    for bad, word in (("0 9 * *", "5 полей"), ("61 9 * * *", "0–59"), ("0 25 * * *", "0–23"), ("0 9 * * FOO", "день недели"), ("*/0 * * * *", "положительным")):
        with pytest.raises(ValidationError) as error:
            Cron.parse(bad)
        assert word in str(error.value), bad


# --- напоминания ---------------------------------------------------------------------------------------------------------


@async_test
async def test_reminder_fires_while_the_interfaces_are_closed_and_only_a_human_acknowledges(isolated_home, workdir):
    core, server = await make(isolated_home, assistant={"default_channel": "telegram"})
    try:
        job = core.scheduler.add(kind="notify", action={"text": "Позвонить маме"}, at=now() + 0.05, tz="Europe/Moscow", by=OWNER)
        assert job.next_run == job.at and job.describe().startswith("однократно ") and schedule_events(core) == ["added"]
        await asyncio.sleep(0.1)
        counts = await core.scheduler.tick()  # CLI закрыт: тик в процессе ядра всё равно доставит
        done = core.scheduler.get(job.id)
        assert counts["fired"] == 1 and done.enabled is False and done.runs == 1  # однократное задание исполнено и погашено
        note = core.notifications.list(kind="reminder")[0]
        assert note.text == "Позвонить маме" and note.delivered_to == ["telegram"] and note.data == {"job_id": job.id, "ack_required": True}
        with pytest.raises(HumanOnly):
            core.notifications.ack(note.id, AGENT, "cli")  # агент не подтверждает получение за владельца
        acknowledged = core.notifications.ack(note.id, OWNER, "cli")
        assert acknowledged.ack["by"] == OWNER.to_dict() and acknowledged.ack["channel"] == "cli" and acknowledged.read_at is not None
        assert schedule_events(core) == ["added", "fired"]
        weekly = core.scheduler.add(kind="notify", action={"text": "Полить цветы", "ack": False, "deliver_to": ["web", "cli"]}, cron="0 10 * * 6", tz="Europe/Moscow", by=OWNER)
        assert weekly.channels([]) == ["web", "cli"] and weekly.describe().startswith("по расписанию")
        assert datetime.fromtimestamp(weekly.next_run, tz=timezone.utc).astimezone(MOSCOW).weekday() == 5  # суббота 10:00
    finally:
        await finish(core, server)


@async_test
async def test_misfire_is_skipped_or_caught_up_by_the_job_policy(isolated_home, workdir):
    core, server = await make(isolated_home)
    try:
        skipped = core.scheduler.add(kind="notify", action={"text": "пропустить"}, at=now() + 60, by=OWNER)
        caught = core.scheduler.add(kind="notify", action={"text": "догнать"}, at=now() + 60, misfire="catch_up", by=OWNER)
        on_time = core.scheduler.add(kind="notify", action={"text": "почти вовремя"}, at=now() + 60, by=OWNER)
        make_late(core, skipped.id, 3600)  # ядро не работало: момент настал час назад
        make_late(core, caught.id, 3600)
        make_late(core, on_time.id, 100)  # а это опоздало меньше погрешности (300 с) — пропуском не считается
        assert {job.id for job in core.scheduler.due()} == {skipped.id, caught.id, on_time.id}
        counts = await core.scheduler.tick()
        assert counts == {"fired": 2, "skipped": 1, "expired": 0, "inbound": 0}  # опрос внешних систем тем же тиком — источников нет
        texts = [note.text for note in core.notifications.list(limit=10)]
        assert "догнать" in texts and "почти вовремя" in texts and "пропустить" not in texts
        assert "пропущено" in core.scheduler.get(skipped.id).last_error and core.scheduler.get(skipped.id).enabled is False and core.scheduler.get(caught.id).enabled is False
        with pytest.raises(ValidationError):
            core.scheduler.add(kind="notify", action={"text": "x"}, at=now() + 60, misfire="whenever", by=OWNER)
        with pytest.raises(ValidationError):
            core.scheduler.add(kind="notify", action={"text": "x"}, cron="0 0 31 2 *", by=OWNER)  # ни одного запуска в горизонте
    finally:
        await finish(core, server)


@async_test
async def test_core_start_catches_up_after_downtime_and_expires_overdue_requests(isolated_home, workdir):
    core, server = await make(isolated_home)
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        job = core.scheduler.add(kind="notify", action={"text": "за время простоя"}, cron="*/5 * * * *", misfire="catch_up", grace_s=0, by=OWNER)
        make_late(core, job.id, 3600)
        stale = core.interactions.open_request("question", "Подтвердить?", {"options": ["да", "нет"]}, session_id=session.id, actor=AGENT, timeout_s=0.01)
        await asyncio.sleep(0.05)
        report = await core.start()  # старт процесса: первый тик — сразу, не через 15 с; просроченные запросы закрыты восстановлением
        assert report["scheduler"]["fired"] == 1 and core.interactions.get(stale).state == "expired"
        assert core.notifications.list(kind="reminder")[0].text == "за время простоя" and core.interactions.pending(session.id) == []
        fresh = core.interactions.open_request("question", "Ещё?", {"options": ["да"]}, session_id=session.id, actor=AGENT, timeout_s=0.01)
        await asyncio.sleep(0.05)
        assert (await core.scheduler.tick())["expired"] == 1 and core.interactions.get(fresh).state == "expired"  # пока ядро работает, сроки закрывает каждый тик
        moved = core.scheduler.reschedule(job.id, at="+2h")  # перенос на разовый момент превращает повтор в однократный запуск
        assert moved.cron == "" and moved.next_run == moved.at and moved.enabled
        assert core.scheduler.set_enabled(job.id, False).enabled is False and core.scheduler.due() == []
    finally:
        await finish(core, server)


@async_test
async def test_scheduled_task_runs_in_the_background_with_the_trigger_recorded(isolated_home, workdir):
    core, server = await make(isolated_home, gw.text("Новости кратко: всё спокойно."))
    try:
        job = core.scheduler.add(kind="task", title="Утренний обзор", action={"text": "Кратко перескажи новости", "cwd": str(workdir)}, cron="0 9 * * 1-5", tz="Europe/Moscow", by=OWNER)
        next_run = datetime.fromtimestamp(job.next_run, tz=timezone.utc).astimezone(MOSCOW)
        assert next_run.strftime("%H:%M") == "09:00" and next_run.weekday() < 5
        task_id = await core.scheduler.run_now(job.id)
        await core.scheduler.wait()
        task = core.tasks.get(task_id)
        assert task.status == TaskStatus.PROPOSED and task.trigger == {"kind": "schedule", "job": job.id, "title": "Утренний обзор"} and not task.hidden  # без автоматических проверок задача остаётся предложенной человеку (I-03); источник записан (FR-TASK-005)
        assert [item.interface for item in core.sessions.list()] == ["cron"] and "Кратко перескажи новости" in str(server.requests[0]["messages"])
        note = core.notifications.list(kind="task_needs_human")[0]  # интерфейсы закрыты — результат приходит уведомлением
        assert note.text == "«Утренний обзор»: Новости кратко: всё спокойно." and note.task_id == task_id and note.delivered_to == ["web"]
        done = core.scheduler.get(job.id)
        assert done.runs == 1 and done.last_task_id == task_id and done.last_error == "" and done.enabled and done.next_run > now()
    finally:
        await finish(core, server)


@async_test
async def test_agent_tools_manage_reminders_and_schedules(isolated_home, workdir):
    core, server = await make(isolated_home)
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        ctx = context(core, workdir, session)
        created = await core.registry.execute("reminder_create", {"text": "Через полчаса позвонить", "at": "+30m"}, ctx)
        job_id = created.data["id"]
        assert created.ok and "сработает" in created.output and abs(core.scheduler.get(job_id).at - now() - 1800) < 5
        listed = await core.registry.execute("reminder_list", {}, ctx)
        assert listed.ok and "Через полчаса позвонить" in listed.output
        moved = await core.registry.execute("reminder_move", {"id": job_id, "at": "+2h"}, ctx)
        assert moved.ok and abs(core.scheduler.get(job_id).at - now() - 7200) < 5
        both = await core.registry.execute("reminder_create", {"text": "x", "at": "+1h", "cron": "0 9 * * *"}, ctx)
        assert both.ok is False and both.error["code"] == "reminder.invalid" and both.error["next_step"]
        past = await core.registry.execute("reminder_create", {"text": "x", "at": "2020-01-01T10:00"}, ctx)
        assert past.ok is False and "уже прошёл" in past.output
        bad_tz = await core.registry.execute("reminder_create", {"text": "x", "at": "+1h", "timezone": "Mars/Olympus"}, ctx)
        assert bad_tz.ok is False and "Mars/Olympus" in bad_tz.output
        scheduled = await core.registry.execute("schedule_create", {"title": "Ночной отчёт", "text": "Собери отчёт за день", "cron": "0 23 * * *", "cwd": str(workdir)}, ctx)
        assert scheduled.ok and core.scheduler.get(scheduled.data["id"]).kind == "task"
        jobs = await core.registry.execute("schedule_list", {}, ctx)
        assert jobs.ok and "Ночной отчёт" in jobs.output
        cancelled = await core.registry.execute("schedule_cancel", {"id": scheduled.data["id"]}, ctx)
        removed = await core.registry.execute("reminder_delete", {"id": job_id}, ctx)
        assert cancelled.ok and removed.ok and core.scheduler.find(job_id) is None and core.scheduler.list() == []
        missing = await core.registry.execute("reminder_delete", {"id": "job_nope"}, ctx)
        assert missing.ok is False and missing.error["code"] == "reminder.not-found"
    finally:
        await finish(core, server)
