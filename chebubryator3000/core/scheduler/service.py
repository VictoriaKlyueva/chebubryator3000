"""Планировщик (FR-TASK-008) и напоминания на нём (FR-AST-002): cron с часовым поясом и разовые запуски задач и
уведомлений — тик в процессе ядра, поэтому работают при закрытых интерфейсах.

Задание (``schedule_jobs``) бывает ``task`` — создать задачу и запустить агента в фоне — и ``notify`` — выдать
уведомление-напоминание (с подтверждением получения). Повтор — cron из пяти полей; разовый запуск — момент ``at``.
Поведение при пропуске (ядро не работало, когда наступил момент) — у задания: ``skip`` пропустить и идти дальше,
``catch_up`` догнать одним запуском; запаздывание меньше ``grace_s`` пропуском не считается. Каждый тик планировщик
заодно закрывает просроченные ожидающие запросы (таймауты одобрений).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.errors import Chebubryator3000Error, NotFound, ValidationError
from chebubryator3000.core.events import Actor, SCHEDULER_ACTOR
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.scheduler.cron import Cron
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.tasks import FREE_REQUEST, TaskStatus
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.timeutil import now

log = get_logger("scheduler")

TASK, NOTIFY = "task", "notify"
KINDS: tuple[str, ...] = (TASK, NOTIFY)
SKIP, CATCH_UP = "skip", "catch_up"
MISFIRE_POLICIES: tuple[str, ...] = (SKIP, CATCH_UP)
CHANNELS: tuple[str, ...] = ("web", "cli", "telegram")
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
UNITS = {"m": 60.0, "h": 3600.0, "d": 86400.0}


class ScheduleError(Chebubryator3000Error):
    """Задание планировщика не создалось или не исполнилось."""

    code = "schedule.error"


def zone(name: str) -> Any:
    """Часовой пояс задания: имя IANA (``Europe/Moscow``) или зона хоста, если не задана."""
    if not name:
        return datetime.now().astimezone().tzinfo
    try:
        return ZoneInfo(name)
    except Exception as exc:  # noqa: BLE001 - у zoneinfo разные подклассы ошибок в зависимости от сборки
        raise ValidationError(f"Неизвестный часовой пояс «{name}» (нужно имя IANA, например Europe/Moscow)", details={"timezone": name}) from exc


def parse_moment(value: Any, tz: Any) -> float:
    """Момент запуска (эпоха, UTC): число; ISO 8601 — с зоной или в поясе задания; «+45m», «+2h», «+3d» — от текущего времени."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value or "").strip()
    if text.startswith("+") and len(text) > 2 and text[-1] in UNITS:
        try:
            return now() + float(text[1:-1]) * UNITS[text[-1]]
        except ValueError as exc:
            raise ValidationError(f"Относительный момент «{value}» не понят: например, «+45m», «+2h», «+3d»", details={"at": value}) from exc
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError(f"Момент «{value}» не понят: укажите ISO 8601 (2026-12-03T18:00), «+45m», «+2h», «+3d» или время эпохи", details={"at": value}) from exc
    return (moment if moment.tzinfo is not None else moment.replace(tzinfo=tz)).timestamp()


def local_time(epoch: float | None, tz: Any) -> str:
    """Момент в поясе задания — строкой для человека: «чт 03.12.2026 18:00»."""
    if epoch is None:
        return "—"
    moment = datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone(tz)
    return f"{WEEKDAYS[moment.weekday()]} {moment.strftime('%d.%m.%Y %H:%M')}"


@dataclass(slots=True)
class ScheduleJob:
    id: str
    kind: str
    title: str
    cron: str
    at: float | None
    tz: str
    action: dict[str, Any]
    misfire: str
    enabled: bool
    next_run: float | None
    last_run: float | None
    created_by: tuple[str, str]
    meta: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    runs: int = 0
    last_task_id: str = ""
    last_error: str = ""

    @property
    def zone(self) -> Any:
        return zone(self.tz)

    @property
    def grace_s(self) -> float:
        return float(self.meta.get("grace_s") or 0.0)

    def channels(self, default: list[str]) -> list[str]:
        chosen = self.action.get("deliver_to") or self.action.get("channels") or default
        return [str(item) for item in chosen]

    def describe(self) -> str:
        """Когда сработает — по-человечески."""
        if self.cron:
            return f"по расписанию «{self.cron}» (пояс {self.tz or 'хоста'}), ближайший — {local_time(self.next_run, self.zone)}"
        return f"однократно {local_time(self.at, self.zone)}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "cron": self.cron,
            "at": self.at,
            "at_text": local_time(self.at, self.zone) if self.at else "",
            "tz": self.tz,
            "action": dict(self.action),
            "misfire": self.misfire,
            "enabled": self.enabled,
            "next_run": self.next_run,
            "next_text": local_time(self.next_run, self.zone) if self.next_run else "",
            "last_run": self.last_run,
            "runs": self.runs,
            "last_task_id": self.last_task_id,
            "last_error": self.last_error,
            "created_by": list(self.created_by),
        }


class SchedulerService:
    def __init__(self, core: Any) -> None:
        self.core = core
        self.db: Database = core.db
        self._ticker: asyncio.Task[None] | None = None
        self._runs: set[asyncio.Task[Any]] = set()

    # --- настройки ----------------------------------------------------------------------------------------------------
    def _setting(self, key: str, fallback: Any) -> Any:
        return (self.core.config.scheduler or {}).get(key, fallback)

    def default_channels(self) -> list[str]:
        """Канал напоминаний по умолчанию — из конфигурации ассистента (FR-AST-002: по умолчанию мессенджер)."""
        return [str((self.core.config.assistant or {}).get("default_channel") or "web")]

    # --- управление заданиями ------------------------------------------------------------------------------------------
    def add(
        self,
        *,
        kind: str,
        action: dict[str, Any] | None = None,
        title: str = "",
        cron: str = "",
        at: Any = None,
        tz: str = "",
        misfire: str = "",
        grace_s: float | None = None,
        by: Actor = SCHEDULER_ACTOR,
    ) -> ScheduleJob:
        """Добавить задание: повторяющееся (``cron``) или разовое (``at``). Проверка cron, пояса и момента — при создании."""
        if kind not in KINDS:
            raise ValidationError(f"Вид задания «{kind}» неизвестен: {', '.join(KINDS)}", details={"kind": kind})
        if bool(cron) == (at is not None):
            raise ValidationError("Нужен либо cron (повторяется), либо момент at (однократно) — ровно одно из двух")
        policy = misfire or str(self._setting("misfire", SKIP))
        if policy not in MISFIRE_POLICIES:
            raise ValidationError(f"Поведение при пропуске «{policy}» неизвестно: {', '.join(MISFIRE_POLICIES)}")
        zone_name = tz or str(self.core.config.timezone or "")
        moment_zone = zone(zone_name)
        if cron:
            Cron.parse(cron)
        moment = now()
        at_epoch = parse_moment(at, moment_zone) if at is not None else None
        if at_epoch is not None and at_epoch < moment:
            raise ValidationError(f"Момент {local_time(at_epoch, moment_zone)} уже прошёл", details={"at": at})
        meta = {"grace_s": float(grace_s if grace_s is not None else self._setting("grace_s", 300.0))}
        job = ScheduleJob(new_id("job"), kind, title or str((action or {}).get("text") or ""), cron, at_epoch, zone_name, dict(action or {}), policy, True, None, None, (by.kind, by.id), meta, moment)
        job.next_run = self._following(job, moment)
        if job.next_run is None:
            raise ValidationError(f"Cron «{cron}» не задаёт ни одного запуска в ближайшие годы", details={"cron": cron})
        self.db.execute(
            "INSERT INTO schedule_jobs (id, cron, at, tz, action, kind, misfire, enabled, next_run, last_run, created_by_kind, created_by_id, title, meta, created_at, runs, last_task_id, last_error, grace_s)"
            " VALUES (?,?,?,?,?,?,?,1,?,NULL,?,?,?,?,?,0,'','',?)",
            (job.id, job.cron, job.at, job.tz, json.dumps(job.action, ensure_ascii=False), job.kind, job.misfire, job.next_run, by.kind, by.id, job.title, json.dumps(meta, ensure_ascii=False), moment, meta["grace_s"]),
        )
        self.core.audit.record("schedule.added", actor=by, object=job.id, detail={"kind": kind, "title": job.title, "cron": cron, "at": at_epoch, "misfire": policy})
        self._emit("added", job)
        return job

    def get(self, job_id: str) -> ScheduleJob:
        row = self.db.one("SELECT * FROM schedule_jobs WHERE id = ?", (str(job_id or ""),))
        if row is None:
            raise NotFound(f"Задание планировщика {job_id} не найдено", code="schedule.not-found")
        return _job(row)

    def find(self, job_id: str) -> ScheduleJob | None:
        row = self.db.one("SELECT * FROM schedule_jobs WHERE id = ?", (str(job_id or ""),))
        return _job(row) if row else None

    def list(self, *, kind: str | None = None, only_enabled: bool = True) -> list[ScheduleJob]:
        """Задания по ближайшему запуску; по умолчанию — только действующие."""
        clauses, params = [], []
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if only_enabled:
            clauses.append("enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return [_job(row) for row in self.db.query(f"SELECT * FROM schedule_jobs {where} ORDER BY next_run, created_at", params)]

    def remove(self, job_id: str, *, by: Actor = SCHEDULER_ACTOR) -> ScheduleJob:
        job = self.get(job_id)
        self.db.execute("DELETE FROM schedule_jobs WHERE id = ?", (job.id,))
        self.core.audit.record("schedule.removed", actor=by, object=job.id, detail={"title": job.title})
        self._emit("removed", job)
        return job

    def set_enabled(self, job_id: str, enabled: bool, *, by: Actor = SCHEDULER_ACTOR) -> ScheduleJob:
        job = self.get(job_id)
        moment = now()
        following = self._following(job, moment) if enabled and job.cron else job.next_run
        self.db.execute("UPDATE schedule_jobs SET enabled = ?, next_run = ? WHERE id = ?", (1 if enabled else 0, following, job.id))
        self.core.audit.record("schedule.enabled" if enabled else "schedule.disabled", actor=by, object=job.id)
        return self.get(job_id)

    def reschedule(self, job_id: str, *, at: Any = None, cron: str | None = None, tz: str | None = None, by: Actor = SCHEDULER_ACTOR) -> ScheduleJob:
        """Перенести: новый момент (повтор становится однократным), новое расписание или новый пояс; остальное — как было."""
        job = self.get(job_id)
        if at is not None and cron is not None:
            raise ValidationError("Новый момент и новый cron вместе не задают — что-то одно")
        zone_name = tz or job.tz
        new_cron, at_epoch = job.cron, job.at
        if at is not None:
            new_cron, at_epoch = "", parse_moment(at, zone(zone_name))
        elif cron is not None:
            new_cron, at_epoch = str(cron), None
            if new_cron:
                Cron.parse(new_cron)
        moment = now()
        following = _next_moment(new_cron, at_epoch, zone(zone_name), moment)
        if following is None:
            raise ValidationError(f"Момент {local_time(at_epoch, zone(zone_name)) if at_epoch is not None else 'расписания'} уже прошёл или не наступит", details={"at": at, "cron": new_cron})
        self.db.execute("UPDATE schedule_jobs SET cron = ?, at = ?, tz = ?, next_run = ?, enabled = 1 WHERE id = ?", (new_cron, at_epoch, zone_name, following, job.id))
        self.core.audit.record("schedule.rescheduled", actor=by, object=job.id, detail={"cron": new_cron, "at": at_epoch, "tz": zone_name})
        return self.get(job_id)

    async def run_now(self, job_id: str) -> str:
        """Исполнить сейчас, не дожидаясь момента (проверка задания); возвращает идентификатор задачи или уведомления."""
        return await self.fire(self.get(job_id))

    # --- исполнение -----------------------------------------------------------------------------------------------------
    def due(self, moment: float | None = None) -> list[ScheduleJob]:
        """Действующие задания, чей момент настал."""
        moment = now() if moment is None else moment
        return [_job(row) for row in self.db.query("SELECT * FROM schedule_jobs WHERE enabled = 1 AND next_run IS NOT NULL AND next_run <= ? ORDER BY next_run", (moment,))]

    async def tick(self) -> dict[str, int]:
        """Один проход: исполнить наступившие, пропустить опоздавшие сверх погрешности, закрыть просроченные запросы."""
        moment = now()
        counts = {"fired": 0, "skipped": 0, "expired": 0}
        for job in self.due(moment):
            late = moment - float(job.next_run or moment)
            if late > job.grace_s and job.misfire == SKIP:
                self._advance(job, moment, "", f"пропущено: момент настал {int(late)} с назад, а ядро не работало")
                self._emit("skipped", job)
                counts["skipped"] += 1
                continue
            await self.fire(job, moment)
            counts["fired"] += 1
        counts["expired"] = self.core.interactions.expire_due()
        counts["inbound"] = await self.core.triggers.tick() if self.core.triggers is not None else 0  # опрос внешних систем — тем же тиком
        return counts

    async def fire(self, job: ScheduleJob, moment: float | None = None) -> str:
        """Исполнить задание; возвращает идентификатор задачи или уведомления. Плановый запуск идёт сразу, даже с опозданием."""
        moment = now() if moment is None else moment
        try:
            reference = self._start_task(job) if job.kind == TASK else self._notify(job)
            self._advance(job, moment, reference if job.kind == TASK else "", "")
        except Chebubryator3000Error as exc:
            self._advance(job, moment, "", str(exc))
            raise
        self._emit("fired", job, reference)
        return reference

    def _notify(self, job: ScheduleJob) -> str:
        action = job.action
        note = self.core.notifications.notify(
            "reminder",
            str(action.get("text") or job.title),
            deliver_to=job.channels(self.default_channels()),
            data={"job_id": job.id, "ack_required": bool(action.get("ack", True))},
        )
        return note.id

    def _start_task(self, job: ScheduleJob) -> str:
        action = job.action
        cwd = Path(str(action.get("cwd") or self.core.home.root))
        actor = Actor(job.created_by[0], job.created_by[1], "")
        session = self.core.sessions.create(cwd=str(cwd), interface="cron", title=f"Расписание: {job.title or 'задача'}", project_id=action.get("project_id") or None)
        task = self.core.tasks.create(
            goal=str(action.get("goal") or action.get("text") or job.title),
            session_id=session.id,
            actor=actor,
            kind=str(action.get("kind") or FREE_REQUEST),
            title=job.title or None,
            project_id=action.get("project_id") or None,
            trigger={"kind": "schedule", "job": job.id, "title": job.title},
            hidden=False,
            meta=action.get("meta") or None,
        )
        request = RunRequest(session_id=session.id, task_id=task.id, text=str(action.get("text") or task.goal), actor=actor, interface="cron", workspace_root=cwd)
        runner = asyncio.get_running_loop().create_task(self._run(job, request))
        self._runs.add(runner)
        runner.add_done_callback(self._done)
        return task.id

    async def _run(self, job: ScheduleJob, request: RunRequest) -> None:
        try:
            result = await self.core.loop.run(request)
        except Exception:  # noqa: BLE001 - фоновый запуск не должен ронять планировщик
            log.exception("Запуск по расписанию упал", job=job.id)
            return
        task = self.core.tasks.get(request.task_id) if request.task_id else None
        closed = task is not None and task.status == TaskStatus.DONE
        answer = result.text.strip() or ("задача выполнена" if closed else "агент не оставил текстового ответа")
        self.core.notifications.notify(  # интерфейсы закрыты: результат приходит уведомлением
            "task_done" if closed else "task_needs_human",
            f"«{job.title or 'задача по расписанию'}»: {answer}"[:2000],
            task_id=request.task_id,
            deliver_to=job.channels(self.default_channels()),
            data={"job_id": job.id, "run_id": result.run.id},
        )

    def _advance(self, job: ScheduleJob, moment: float, task_id: str, error: str) -> None:
        following = self._following(job, moment)
        self.db.execute(
            "UPDATE schedule_jobs SET next_run = ?, last_run = ?, runs = runs + 1, last_task_id = ?, last_error = ?, enabled = ? WHERE id = ?",
            (following, moment, task_id, error[:500], 1 if job.cron else 0, job.id),
        )

    def _following(self, job: ScheduleJob, moment: float) -> float | None:
        return _next_moment(job.cron, job.at, job.zone, moment)

    def _emit(self, kind: str, job: ScheduleJob, reference: str = "") -> None:
        self.core.events.append("schedule", "", SCHEDULER_ACTOR, {"kind": kind, "job": job.id, "job_kind": job.kind, "title": job.title, "reference": reference, "next_run": job.next_run, "misfire": job.misfire})

    def _done(self, task: asyncio.Task[Any]) -> None:
        self._runs.discard(task)

    # --- фон -----------------------------------------------------------------------------------------------------------
    @property
    def running(self) -> bool:
        """Тик планировщика идёт в фоне этого процесса."""
        return self._ticker is not None and not self._ticker.done()

    def start(self) -> None:
        """Тик в фоне процесса ядра — задания исполняются и при закрытых интерфейсах (FR-TASK-008)."""
        if self._ticker is None or self._ticker.done():
            self._ticker = asyncio.get_running_loop().create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(float(self._setting("tick_s", 15.0)))
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - фон не должен ронять ядро
                log.exception("Тик планировщика упал")

    async def wait(self) -> None:
        """Дождаться фоновых запусков, начатых планировщиком (завершение работы, проверки)."""
        if self._runs:
            await asyncio.gather(*self._runs, return_exceptions=True)

    async def stop(self) -> None:
        if self._ticker is not None and not self._ticker.done():
            self._ticker.cancel()
            await asyncio.gather(self._ticker, return_exceptions=True)
        self._ticker = None
        await self.wait()


def _job(row: Any) -> ScheduleJob:
    return ScheduleJob(
        id=str(row["id"]),
        kind=str(row["kind"] or TASK),
        title=str(row["title"] or ""),
        cron=str(row["cron"] or ""),
        at=float(row["at"]) if row["at"] is not None else None,
        tz=str(row["tz"] or ""),
        action=_json(row["action"]),
        misfire=str(row["misfire"] or SKIP),
        enabled=bool(row["enabled"]),
        next_run=float(row["next_run"]) if row["next_run"] is not None else None,
        last_run=float(row["last_run"]) if row["last_run"] is not None else None,
        created_by=(str(row["created_by_kind"] or ""), str(row["created_by_id"] or "")),
        meta={**_json(row["meta"]), "grace_s": float(row["grace_s"] or 0.0)},
        created_at=float(row["created_at"] or 0),
        runs=int(row["runs"] or 0),
        last_task_id=str(row["last_task_id"] or ""),
        last_error=str(row["last_error"] or ""),
    )


def _next_moment(cron: str, at: float | None, tz: Any, moment: float) -> float | None:
    """Следующий момент после ``moment``: по cron — или сам разовый момент, если он ещё впереди."""
    if cron:
        following = Cron.parse(cron).next_after(datetime.fromtimestamp(moment, tz=tz))
        return following.timestamp() if following else None
    return at if at is not None and at > moment else None


def _json(text: Any) -> dict[str, Any]:
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


__all__ = ["CATCH_UP", "CHANNELS", "KINDS", "MISFIRE_POLICIES", "NOTIFY", "SKIP", "TASK", "ScheduleError", "ScheduleJob", "SchedulerService", "local_time", "parse_moment", "zone"]
