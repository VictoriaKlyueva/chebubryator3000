"""CoreApi — единый контракт «ядро ↔ интерфейс» (FR-UI-004, ADR-0002) и его локальная реализация.

Команды внутрь: сообщение, ответ на вопрос, одобрение/отказ, отмена, коррекция, выбор сессии, задачи, фреймворки.
События наружу: журнал сессии и живой поток (статус, текст, вызовы инструментов, вопросы, запросы одобрения,
уведомления) — ``stream``. Все методы асинхронные и возвращают JSON-примитивы: ``RemoteCore`` повторяет тот же
набор методов через HTTP к демону, поэтому интерфейс не знает, в процессе он или далеко (FR-UI-003).

Субъект команд — владелец (человек): интерфейс действует от его имени, поэтому одобрения, смена режима и доверие
к проекту проходят как решение человека, а агент из песочницы до этого API не дотягивается (I-05).
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import Counter
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from chebubryator3000 import NAME, TAGLINE, __version__
from chebubryator3000.core import admin
from chebubryator3000.core.agent.support import RunRequest
from chebubryator3000.core.errors import Chebubryator3000Error, NotFound, ValidationError
from chebubryator3000.core.events import Actor, SYSTEM_ACTOR
from chebubryator3000.core.identity import OWNER_ID
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.jsonutil import to_jsonable
from chebubryator3000.core.runs import COMPLETED, INTERRUPTED, PROCEDURE_PROFILE, RUNNING
from chebubryator3000.core.tasks import STEP_TASK
from chebubryator3000.core.telemetry import get_logger, render_tree

START_TIMEOUT_S = 10.0
STATUS_WAIT_S = 0.6  # сколько снимок состояния ждёт проверку шлюза; дольше — «проверяется»
_STARTED = time.time()
_log = get_logger("core.api")


def finished(event: dict[str, Any]) -> bool:
    """Событие «ход завершён» — граница потока для интерфейса, ждущего конец хода."""
    return event.get("type") == "run" and (event.get("payload") or {}).get("kind") == "finished"


def _brief(payload: dict[str, Any]) -> dict[str, Any]:
    """Полезная нагрузка события для просмотра трассы: длинные строки обрезаны, аргументы вызовов — кратко."""
    brief = {key: value[:600] if isinstance(value, str) and len(value) > 600 else value for key, value in payload.items()}
    if isinstance(brief.get("calls"), list):
        brief["calls"] = [{**call, "args": dict(list(call.get("args", {}).items())[:12])} if isinstance(call, dict) else call for call in brief["calls"]]
    return brief


class CoreApi:
    """Локальная реализация контракта поверх собранного ядра (``CoreServices``)."""

    def __init__(self, core: Any) -> None:
        self.core = core
        self._runs: dict[str, asyncio.Task] = {}  # run_id → задача хода: ждём конец, не теряем исключения
        self._queued: dict[str, list[dict[str, Any]]] = {}  # session_id → сообщения, ждущие конца хода (FR-CORE-029)
        self._drains: set[asyncio.Task[None]] = set()

    # --- служебное -------------------------------------------------------------------------------------------------------

    def actor(self) -> Actor:
        return self.core.identity.owner().actor()

    def _principal(self) -> Any:
        return self.core.identity.owner()

    def _notice(self, session_id: str, text: str) -> None:
        """Служебная реплика в журнал сессии — её увидят все каналы."""
        try:
            self.core.events.append("message", session_id, SYSTEM_ACTOR, {"kind": "notice", "text": text, "source": "queue"})
        except Exception:  # noqa: BLE001 - журнал закрывается при остановке ядра: очередь уже никому не нужна
            _log.warning("Очередь сообщений: журнал недоступен")

    async def status(self, *, wait: bool = False) -> dict[str, Any]:
        """Состояние ядра одним снимком: имя, шлюз, песочница, планировщик, ожидающие запросы (FR-UI-014). Снимок
        отвечает сразу: проверки шлюза и рантайма, которые не успели, продолжаются в фоне, а ``None`` на их месте
        страница перечитает следующим опросом. ``wait=True`` — дождаться настоящего ответа: так спрашивают клиенты
        командной строки и диагностика, которым «проверяется» ничего не скажет."""
        core = self.core
        health = asyncio.ensure_future(core.gateway.health())
        try:
            gateway: bool | None = await asyncio.wait_for(asyncio.shield(health), None if wait else STATUS_WAIT_S)
        except asyncio.TimeoutError:
            gateway = None  # проверка ещё идёт
        except Exception:  # noqa: BLE001 - недоступный шлюз — состояние, а не падение снимка
            gateway = False
        return {
            "name": NAME,
            "tagline": TAGLINE,
            "version": __version__,
            "home": str(core.home.root),
            "pid": os.getpid(),
            "gateway": {"ok": gateway, "url": core.config.gateway.url, "alias": core.config.default_alias},
            "sandbox": await core.sandbox.state(quick=not wait),
            "scheduler": {"running": core.scheduler is not None and core.scheduler.running},
            "pending": len(core.interactions.pending()),
            "notifications_unread": len(core.notifications.list(unread=True, limit=500)),
            "started_at": _STARTED,
            "uptime_s": round(time.time() - _STARTED, 1),
        }

    async def dashboard(self, *, days: int = 7, project_id: str | None = None) -> dict[str, Any]:
        """Дашборд: расход за период, задачи по статусам, ожидающие запросы, бюджеты (FR-OBS-005, FR-UI-014)."""
        core = self.core
        tasks = core.tasks.list(project_id=project_id, hidden=False, limit=500)
        return {
            "usage": core.usage.dashboard(days=days, project_id=project_id),
            "tasks": dict(Counter(task.status for task in tasks)),
            "pending": len(core.interactions.pending()),
            "notifications_unread": len(core.notifications.list(unread=True, limit=500)),
            "budgets": [status.to_dict() for status in core.budgets.all_limits()],
            "runs_active": len(core.runs.list(status="running", limit=100)),
        }

    # --- сессии ----------------------------------------------------------------------------------------------------------

    def session(self, session_id: str) -> dict[str, Any]:
        core = self.core
        session = core.sessions.require(session_id)
        data = dict(session.to_dict())
        last = core.runs.last_active(session_id)
        interrupted = last if last is not None and last.status == INTERRUPTED and last.profile != PROCEDURE_PROFILE else None
        data["effective_mode"] = core.effective_mode(session)
        data["busy"] = last is not None
        data["interrupted"] = to_jsonable(interrupted.to_dict()) if interrupted is not None else None  # ход прерван перезапуском: ждёт решения человека (NFR-004)
        data["last_seq"] = core.events.last_seq(session_id)  # отсюда интерфейс продолжает поток без повтора истории
        data["pending"] = [item.to_dict() for item in core.interactions.pending(session_id)]
        data["frameworks"] = [item.ref for item in core.frameworks.effective(session_id)] if core.frameworks is not None else []
        return to_jsonable(data)

    async def create_session(self, *, cwd: str = "", title: str = "", interface: str = "cli", mode: str = "default", task_id: str | None = None) -> dict[str, Any]:
        core = self.core
        root = (Path(cwd).resolve() if cwd else Path.cwd())
        if not root.is_dir():
            raise NotFound(f"Папка {root} не существует", code="project.missing")
        project = core.projects.resolve(root)
        session = core.sessions.create(project_id=project.id if project else None, task_id=task_id, cwd=str(root), interface=interface, title=title, mode=mode)
        core.sessions.attach(session.id, interface)
        return self.session(session.id)

    async def list_sessions(self, *, status: str | None = "active", limit: int = 50, project_id: str | None = None) -> list[dict[str, Any]]:
        rows = []
        for session in self.core.sessions.list(status=status, project_id=project_id, limit=limit):
            row = dict(session.to_dict())
            last = self.core.runs.last_active(session.id)
            row["busy"] = last is not None
            row["interrupted"] = last is not None and last.status == INTERRUPTED and last.profile != PROCEDURE_PROFILE  # прерван перезапуском, а не идёт (NFR-004)
            row["pending"] = len(self.core.interactions.pending(session.id))
            rows.append(to_jsonable(row))
        return rows

    async def get_session(self, session_id: str) -> dict[str, Any]:
        return self.session(session_id)

    async def set_mode(self, session_id: str, mode: str, *, interface: str | None = None) -> dict[str, Any]:
        """Сменить режим сессии может только человек (FR-ROLE-008): API зовёт человек, субъект — владелец."""
        self.core.sessions.set_mode(session_id, mode, by=self._principal())
        if interface:
            self.core.sessions.attach(session_id, interface)
        return self.session(session_id)

    async def close_session(self, session_id: str) -> dict[str, Any]:
        return to_jsonable(self.core.sessions.close(session_id).to_dict())

    async def history(self, session_id: str, *, after: int = 0, types: tuple[str, ...] | None = None, limit: int | None = None, raw: bool = False) -> list[dict[str, Any]]:
        """История сессии, которую показывает интерфейс при подключении (FR-UI-003: начатое в одном канале видно в
        другом): действующие события — без отменённых откатами реплик; ``raw=True`` — журнал целиком (I-06)."""
        return [to_jsonable(event.to_dict()) for event in self._replay(session_id, after, types, limit, raw)]

    def _replay(self, session_id: str, after: int, types: tuple[str, ...] | None, limit: int | None, raw: bool) -> list[Any]:
        core = self.core
        if raw:
            return core.events.list(session_id, after=after, types=types, limit=limit)
        events = [event for event in core.conversation.events(session_id) if event.seq > after and (not types or event.type in types)]
        return events[:limit] if limit else events

    # --- сообщения и поток событий ---------------------------------------------------------------------------------------

    async def submit_message(
        self,
        session_id: str,
        text: str,
        *,
        interface: str = "cli",
        task_id: str | None = None,
        resume_run_id: str | None = None,
        profile: str | None = None,
        alias: str | None = None,
        attachments: list[str] | None = None,
        meta: dict[str, Any] | None = None,
        queue: bool = False,
    ) -> dict[str, Any]:
        """Сообщение в сессию → ход агента в фоне. Приложения — пути файлов рабочей области: агент прочитает их
        инструментами, в контекст попадает только перечень. В занятой сессии сообщение — ошибка: ждите, отмените
        ход или отправьте коррекцию (``steer``); с ``queue=True`` оно встанет в очередь и уйдёт после конца хода
        (FR-CORE-029): коррекция встраивается в идущий ход, очередь — следующий; tool-вызовы не прерываются.
        Ход, прерванный перезапуском или сбоем ядра, сессию не занимает: новое сообщение продолжает разговор с
        последнего события, а без текста продолжается сам прерванный ход (NFR-004)."""
        core = self.core
        session = core.sessions.require(session_id)
        active = core.runs.last_active(session_id)
        interrupted = active if active is not None and active.status == INTERRUPTED else None
        if interrupted is not None and interrupted.profile == PROCEDURE_PROFILE:
            raise ValidationError("Процедура в этой сессии прервана перезапуском ядра и ждёт решения: продолжите её или отмените — «Разработка → процедуры»", code="session.busy", details={"session_id": session_id, "procedure_run": (interrupted.meta or {}).get("procedure_run", "")})
        if active is not None and interrupted is None:
            if queue:
                if not text.strip():
                    raise ValidationError("Сообщение пустое", code="message.empty")
                items = self._queued.setdefault(session_id, [])
                horizon = time.time() - 3600
                items[:] = [item for item in items if item["state"] == "waiting" or item["added_at"] > horizon]  # ушедшие хранятся час — интерфейс успеет узнать итог
                item = {"id": new_id("msg"), "text": text.strip(), "interface": interface, "attachments": attachments or [], "added_at": time.time(), "state": "waiting", "run_id": "", "detail": ""}
                items.append(item)
                position = sum(1 for known in items if known["state"] == "waiting")
                self._notice(session_id, f"Сообщение поставлено в очередь ({position}): {item['text'][:200]}")
                return {"run_id": "", "session_id": session_id, "status": "queued", "position": position, "queue_id": item["id"]}
            raise ValidationError("В этой сессии уже идёт ход: дождитесь конца, отмените ход или отправьте коррекцию", code="session.busy", details={"session_id": session_id})
        root = Path(session.cwd) if session.cwd else Path.cwd()
        if not root.is_dir():
            raise NotFound(f"Папка сессии недоступна: {root}", code="project.missing")
        body = text.strip()
        if interrupted is not None:
            resume_run_id = resume_run_id or interrupted.id  # разговор продолжается с последнего события прерванного хода
        if not body and not resume_run_id:
            raise ValidationError("Сообщение пустое", code="message.empty")
        known = {run.id for run in core.runs.list(session_id=session_id, limit=5)}
        task = core.loop.spawn(
            RunRequest(
                session_id=session_id,
                text=body,
                actor=self.actor(),
                task_id=task_id,
                cwd=root,
                workspace_root=root,
                interface=interface,
                alias=alias,
                profile_name=profile,
                resume_run_id=resume_run_id,
                meta={"interface": interface, "attachments": attachments or [], **(meta or {})},
            )
        )
        task.add_done_callback(self._done)
        run = await self._await_run(session_id, known, task)
        if not task.done():
            self._runs[run.id] = task
        core.sessions.attach(session_id, interface)
        return {"run_id": run.id, "session_id": session_id, "status": run.status}

    def _done(self, task: asyncio.Task) -> None:
        for run_id, known in list(self._runs.items()):
            if known is task:
                del self._runs[run_id]
        if task.cancelled():
            self._drop_queued("ход отменён")
            return
        failure = task.exception()
        if failure is not None:  # исключение хода не должно теряться молча
            _log.error("Ход упал с исключением", exc_info=failure)
            self._drop_queued("ход прерван ошибкой")
            return
        if not self._queued:
            return
        result = task.result()
        if result.run.status != COMPLETED:  # остановлен (бюджет, отмена, сбой) — очередь не запускаем сами
            self._drop_queued(f"ход остановлен ({result.run.status})")
            return
        for session_id in list(self._queued):
            if self.core.runs.last_active(session_id) is None and any(item["state"] == "waiting" for item in self._queued[session_id]):
                self._spawn(self._drain(session_id))

    def _spawn(self, coroutine: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.ensure_future(coroutine)
        self._drains.add(task)  # ссылка живёт до конца задачи — иначе сборщик мусора может забрать выполняющуюся
        task.add_done_callback(self._drains.discard)

    def _drop_queued(self, reason: str) -> None:
        """Ход не завершился нормально: ждущие сообщения не теряются молча — канал получает их списком."""
        for session_id, items in list(self._queued.items()):
            waiting = [item for item in items if item["state"] == "waiting"]
            for item in waiting:
                item.update(state="dropped", detail=reason)
            if waiting:
                listing = "\n".join(f"• {item['text'][:200]}" for item in waiting)
                self._notice(session_id, f"Очередь сообщений сброшена ({reason}). Отправьте заново, если нужно:\n{listing}")

    async def _drain(self, session_id: str) -> None:
        """После нормального конца хода — следующее сообщение из очереди; порядок сохраняется. Одно сообщение за
        вызов: цепочку продолжает конец запущенного хода. Сообщение помечается ``starting`` до отправки — иначе
        очень быстрый ход успеет запустить второй слив очереди, и то же сообщение уйдёт дважды."""
        await asyncio.sleep(0)  # событие конца хода уходит в каналы раньше начала следующего
        if self.core.runs.last_active(session_id) is not None:
            return
        waiting = [item for item in self._queued.get(session_id) or [] if item["state"] == "waiting"]
        if not waiting:
            return
        item = waiting[0]
        item.update(state="starting", run_id="")
        try:
            started = await self.submit_message(session_id, item["text"], interface=item["interface"], attachments=item["attachments"])
        except Chebubryator3000Error as exc:
            item.update(state="dropped", detail=str(exc))
            self._notice(session_id, f"Сообщение из очереди не отправлено: {exc}")
            self._spawn(self._drain(session_id))
            return
        item.update(state="running", run_id=started["run_id"])
        if self.core.runs.last_active(session_id) is None and any(known["state"] == "waiting" for known in self._queued.get(session_id) or []):
            self._spawn(self._drain(session_id))  # ход успел закончиться до возврата из отправки: его callback уже отработал и не увидит «running»

    async def queued(self, session_id: str) -> list[dict[str, Any]]:
        """Сообщения, ждущие конца хода в сессии."""
        self.core.sessions.require(session_id)
        return [dict(item) for item in self._queued.get(session_id) or [] if item["state"] == "waiting"]

    async def queue_status(self, session_id: str, queue_id: str) -> dict[str, Any]:
        """Состояние сообщения из очереди: ``waiting`` → ``running`` (с ``run_id``) или ``dropped`` (с причиной)."""
        self.core.sessions.require(session_id)
        for item in self._queued.get(session_id) or []:
            if item["id"] == queue_id:
                return {**item, "state": "waiting"} if item["state"] == "starting" else dict(item)  # отправка ещё идёт — для канала это всё ещё «в очереди»
        raise NotFound(f"Сообщение {queue_id} не найдено в очереди", code="queue.missing")

    async def _await_run(self, session_id: str, known: set[str], task: asyncio.Task) -> Any:
        for _ in range(int(START_TIMEOUT_S * 100)):
            for run in self.core.runs.list(session_id=session_id, limit=5):
                if run.id not in known:
                    return run
            if task.done():
                break
            await asyncio.sleep(0.01)
        raise Chebubryator3000Error("Ядро не успело начать ход", code="run.not-started", details={"session_id": session_id})

    async def active_run(self, session_id: str) -> dict[str, Any]:
        """Идущий ход сессии — сразу, без ожидания конца (интерфейс подключается к идущему ходу, FR-UI-003)."""
        run = self.core.runs.last_active(session_id)
        if run is None:
            raise NotFound("Активного хода нет", code="run.inactive")
        return {**to_jsonable(run.to_dict()), "text": "", "agency": (run.meta or {}).get("agency")}

    async def wait_run(self, run_id: str, *, timeout_s: float | None = None) -> dict[str, Any]:
        """Дождаться конца хода и вернуть итог: статус, текст ответа, расход, гейт."""
        core = self.core
        run = core.runs.require(run_id)
        task = self._runs.get(run_id)
        if task is not None and run.status == RUNNING:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
            except asyncio.TimeoutError as exc:
                raise Chebubryator3000Error(f"Ход {run_id} не закончился за {timeout_s} с", code="run.timeout") from exc
        run = core.runs.require(run_id)
        return {**to_jsonable(run.to_dict()), "text": str((run.meta or {}).get("answer") or ""), "agency": (run.meta or {}).get("agency")}

    async def stream(self, session_id: str | None = None, *, after: int = 0, run_id: str | None = None, keepalive_s: float = 15.0) -> Any:
        """События наружу: сначала журнал сессии после ``after``, затем живые — в том числе переходные (поток текста,
        статус инструмента, заполненность контекста), которые в журнал не попадают. С ``run_id`` поток
        заканчивается сообщением о завершении этого хода."""
        core = self.core
        subscription = core.bus.subscribe(filter_fn=lambda event: not session_id or event.session_id == session_id)
        closing = asyncio.ensure_future(core.closing.wait())
        seen = after
        getter: asyncio.Future | None = None
        try:
            if session_id:
                for event in self._replay(session_id, after, None, None, False):
                    seen = max(seen, event.seq)
                    data = to_jsonable(event.to_dict())
                    yield data
                    if run_id and finished(data) and event.run_id == run_id:
                        return
            while True:
                getter = asyncio.ensure_future(subscription.queue.get())
                done, _pending = await asyncio.wait({getter, closing}, timeout=keepalive_s, return_when=asyncio.FIRST_COMPLETED)
                if closing in done:  # ядро останавливается или перезапускается: поток заканчивается сам (FR-UI-020)
                    yield {"type": "closing", "time": time.time(), "payload": {"kind": "shutdown"}}
                    return
                if getter not in done:
                    getter.cancel()  # пауза без событий — пинг; ждём дальше новым ожиданием
                    getter = None
                    yield {"type": "ping", "time": time.time(), "payload": {}}
                    continue
                event = getter.result()
                if event.seq and event.seq <= seen:  # уже отдано из журнала
                    continue
                seen = max(seen, event.seq)
                data = to_jsonable(event.to_dict())
                yield data
                if run_id and finished(data) and event.run_id == run_id:
                    return
        finally:
            closing.cancel()
            if getter is not None and not getter.done():
                getter.cancel()
            core.bus.unsubscribe(subscription)

    async def steer(self, run_id: str, text: str, *, interface: str = "cli") -> dict[str, Any]:
        """Коррекция во время хода: сообщение встроится перед следующим вызовом модели, инструменты не прерывает."""
        if not self.core.loop.steer(run_id, text, self.actor()):
            raise NotFound(f"Ход {run_id} не активен: коррекция не принята", code="run.inactive")
        return {"run_id": run_id, "queued": True}

    async def cancel_run(self, run_id: str, *, interface: str = "cli") -> dict[str, Any]:
        if self.core.loop.cancel(run_id, self.actor()):
            return {"run_id": run_id, "cancelled": True}
        stalled = self.core.runs.get(run_id)  # ход прерван перезапуском и ждёт решения: «стоп» его отменяет, сессия свободна (NFR-004)
        if stalled is not None and stalled.status == INTERRUPTED and stalled.profile != PROCEDURE_PROFILE:
            self.core.loop.resolve_interrupted(stalled.session_id, actor=self.actor(), cancelled=stalled)
            return {"run_id": run_id, "cancelled": True, "interrupted": True}
        raise NotFound(f"Ход {run_id} не активен", code="run.inactive")

    # --- ожидающие запросы (FR-UI-005, FR-UI-013) ------------------------------------------------------------------------

    async def pending(self, session_id: str | None = None) -> list[dict[str, Any]]:
        """Ожидающие запросы — с названием и папкой сессии: во «Входящих» видно, из какого диалога вопрос (FR-UI-005)."""
        items = []
        for item in self.core.interactions.pending(session_id):
            data = to_jsonable(item.to_dict())
            owner = self.core.sessions.get(item.session_id) if item.session_id else None
            data["session_title"] = owner.title if owner else ""
            data["cwd"] = owner.cwd if owner else ""
            items.append(data)
        return items

    async def wait_pending(self, session_id: str | None = None, *, timeout_s: float = 30.0) -> dict[str, Any]:
        """Дождаться первого ожидающего запроса (вопрос, одобрение): интерфейс показывает его, как только он возник."""
        deadline = time.monotonic() + timeout_s
        while True:
            waiting = self.core.interactions.pending(session_id)
            if waiting:
                return to_jsonable(waiting[0].to_dict())
            if time.monotonic() >= deadline:
                raise NotFound("Ожидающих запросов нет", code="interaction.none")
            await asyncio.sleep(0.02)

    async def answer(self, interaction_id: str, answer: dict[str, Any], *, interface: str = "cli") -> dict[str, Any]:
        """Ответ на вопрос, одобрение, чек-лист или ревью — из любого канала."""
        item = self.core.interactions.answer(interaction_id, answer, by=self.actor(), interface=interface)
        return to_jsonable(item.to_dict())

    async def approve(self, interaction_id: str, decision: str, *, comment: str = "", interface: str = "cli") -> dict[str, Any]:
        """Одобрение: ``allow`` | ``allow_session`` | ``deny`` (таймаут и недоступность — тоже отказ)."""
        return await self.answer(interaction_id, {"decision": decision, "comment": comment}, interface=interface)

    async def interactions(self, session_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        return [to_jsonable(item.to_dict()) for item in self.core.interactions.history(session_id, limit=limit)]

    # --- задачи ----------------------------------------------------------------------------------------------------------

    async def create_task(self, goal: str, *, title: str = "", kind: str = "free_request", session_id: str = "", project_id: str | None = None, description: str = "", priority: str | None = None, hidden: bool = False, assignee: str = "", parent: str = "", role: str = "") -> dict[str, Any]:
        """Создать задачу; ``assignee`` — идентификатор человека: задача попадает в его очередь с уведомлением (FR-TASK-007).
        С ``parent`` — подзадача: человек разбивает задачу независимо от режима декомпозиции (FR-FLOW-006); ``role`` —
        роль-исполнитель из фреймворка (FR-FLOW-007)."""
        actor = self.actor()
        if parent:
            task = self.core.orchestration.create_children(parent_id=parent, session_id=session_id, actor=actor, by="human", children=[{"goal": goal, "kind": kind, "title": title or None, "description": description, "hidden": hidden, "priority": priority or "normal", "role": role or None, "human": bool(assignee)}])[0]
            return await self.get_task(task.id)
        fields: dict[str, Any] = {"priority": priority} if priority else {}
        task = self.core.tasks.create(goal=goal, session_id=session_id, actor=actor, kind=kind, title=title or None, project_id=project_id, description=description, hidden=hidden, assignee=(None, "human", assignee) if assignee else (None, "agent", None), **fields)
        return await self.get_task(task.id)

    async def update_task(self, task_id: str, **fields: Any) -> dict[str, Any]:
        """Изменить задачу: приоритет, срок, описание, исполнитель (``assignee`` — идентификатор человека, пустая строка — агенту)."""
        allowed = ("priority", "deadline", "description", "goal", "title")
        assignee = fields.pop("assignee", None)
        fields = {key: value for key, value in fields.items() if key in allowed}
        extra: dict[str, Any] = {} if assignee is None else {"assignee_kind": "human" if assignee else "agent", "assignee_id": assignee or None, "assignee_role": None}
        return to_jsonable(self.core.tasks.update(task_id, self.actor(), **fields, **extra).to_dict())

    async def list_tasks(self, *, status: str | None = None, project_id: str | None = None, kind: str | None = None, limit: int = 100, hidden: bool = False, assignee: str | None = None) -> list[dict[str, Any]]:
        return [to_jsonable(task.to_dict()) for task in self.core.tasks.list(status=status, project_id=project_id, kind=kind, hidden=hidden, limit=limit, assignee_id=assignee)]

    async def get_task(self, task_id: str) -> dict[str, Any]:
        core = self.core
        task = core.tasks.require(task_id)
        data = to_jsonable(task.to_dict())
        data["criteria"] = [to_jsonable(criterion.to_dict()) for criterion in core.tasks.criteria(task_id)]
        data["comments"] = core.tasks.comments(task_id)
        data["history"] = core.tasks.history(task_id)
        data["children"] = [child.id for child in core.tasks.children(task_id)]
        data["subtasks"] = [{"id": child.id, "title": child.title, "status": child.status, "assignee_kind": child.assignee_kind, "assignee_role": child.assignee_role} for child in core.tasks.children(task_id) if child.kind != STEP_TASK]
        data["gate_results"] = core.tasks.gate_results(task_id)
        return data

    async def transition_task(self, task_id: str, target: str, *, reason: str = "", session_id: str = "") -> dict[str, Any]:
        self.core.tasks.transition(task_id, target, self.actor(), session_id=session_id, reason=reason)
        return await self.get_task(task_id)

    async def comment_task(self, task_id: str, body: str) -> dict[str, Any]:
        return to_jsonable(self.core.tasks.add_comment(task_id, body, self.actor()))

    async def board(self, project_id: str | None = None) -> dict[str, list[dict[str, Any]]]:
        return to_jsonable(self.core.tasks.board(project_id))

    # --- разговор (FR-CORE-030) ------------------------------------------------------------------------------------------

    async def turns(self, session_id: str) -> list[dict[str, Any]]:
        return [to_jsonable(turn.to_dict()) for turn in self.core.conversation.turns(session_id)]

    async def rewind(self, session_id: str, turns: int = 1) -> dict[str, Any]:
        return to_jsonable(self.core.conversation.rewind(session_id, turns, by=self.actor()))

    async def retry(self, session_id: str, *, interface: str = "cli") -> dict[str, Any]:
        result = await self.core.conversation.retry(session_id, by=self.actor(), interface=interface)
        return {"run_id": result.run.id, "session_id": session_id, "text": result.text, "status": result.status, "usage": result.usage}

    async def branch(self, session_id: str, turns: int = 0, *, title: str = "") -> dict[str, Any]:
        return self.session(self.core.conversation.branch(session_id, turns, title=title, by=self.actor()).id)

    async def restore(self, session_id: str, snapshot_id: str) -> dict[str, Any]:
        return to_jsonable(await self.core.conversation.restore(session_id, snapshot_id, by=self.actor()))

    # --- объяснение (FR-UI-016) ------------------------------------------------------------------------------------------

    async def why(self, session_id: str, *, run_id: str | None = None) -> dict[str, Any]:
        return to_jsonable(self.core.explain.run(session_id, run_id))

    async def rules(self, session_id: str, *, tool: str | None = None) -> list[dict[str, Any]]:
        return to_jsonable(self.core.explain.rules(session_id, tool=tool))

    # --- уведомления (FR-UI-006) -----------------------------------------------------------------------------------------

    async def notifications(self, *, unread: bool | None = None, kind: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return [to_jsonable(item.to_dict()) for item in self.core.notifications.list(unread=unread, kind=kind, limit=limit)]

    async def mark_read(self, ids: list[str] | None = None) -> dict[str, Any]:
        return {"read": self.core.notifications.mark_read(ids)}

    async def notify(self, kind: str, text: str, *, session_id: str | None = None) -> dict[str, Any]:
        return to_jsonable(self.core.notifications.notify(kind, text, session_id=session_id).to_dict())

    # --- фреймворки, проекты, планировщик ---------------------------------------------------------------------------------

    async def frameworks(self, session_id: str | None = None) -> list[dict[str, Any]]:
        core = self.core
        installed = {(item.framework_id, item.version) for item in core.frameworks.installations()}
        rows = []
        for framework in core.frameworks.list():
            row = dict(framework.to_dict())
            row["active"] = framework.is_active
            row["installed"] = (framework.id, framework.current_version) in installed
            rows.append(to_jsonable(row))
        if session_id:
            effective = {item.ref.split("@", 1)[0] for item in core.frameworks.effective(session_id)}
            for row in rows:
                row["effective"] = row["id"] in effective
        return rows

    async def install_framework(self, framework_id: str, *, scope: str, scope_ref: str = "", params: dict[str, Any] | None = None) -> dict[str, Any]:
        core = self.core
        item = core.frameworks.install(framework_id, scope=scope, scope_ref=scope_ref, params=params, by=self.actor())
        if scope == "session" and scope_ref:
            core.frameworks.refresh(scope_ref)
        return to_jsonable(item.to_dict())

    async def uninstall_framework(self, installation_id: str) -> dict[str, Any]:
        core = self.core
        item = core.frameworks.installation(installation_id)
        core.frameworks.uninstall(installation_id, by=self.actor())
        if item is not None and item.scope == "session" and item.scope_ref:
            core.frameworks.refresh(item.scope_ref)
        return {"uninstalled": installation_id}

    async def activate_framework(self, framework_id: str) -> dict[str, Any]:
        return to_jsonable(self.core.frameworks.activate(framework_id, by=self.actor()).to_dict())

    async def trust_project(self, root: str, trusted: bool) -> dict[str, Any]:
        """Доверие к папке проекта — решение человека: включаются её инструкции, навыки, хуки и MCP."""
        core = self.core
        path = Path(root).resolve()
        project = core.projects.resolve(path) or core.projects.register(path)
        return to_jsonable(core.projects.set_trusted(project.id, trusted, by=OWNER_ID).to_dict())

    async def jobs(self, *, kind: str | None = None, only_enabled: bool = False) -> list[dict[str, Any]]:
        return [to_jsonable(job.to_dict()) for job in self.core.scheduler.list(kind=kind, only_enabled=only_enabled)]

    async def run_job(self, job_id: str) -> dict[str, Any]:
        return {"id": await self.core.scheduler.run_now(job_id)}

    async def set_job_enabled(self, job_id: str, enabled: bool) -> dict[str, Any]:
        return to_jsonable(self.core.scheduler.set_enabled(job_id, enabled, by=self.actor()).to_dict())

    # --- наблюдаемость ---------------------------------------------------------------------------------------------------

    async def export(self, session_id: str = "", *, task_id: str = "") -> dict[str, Any]:
        """Журнал, ходы, запросы и трассы сессии или задачи одним пакетом — для отладки и приложений к отчёту
        (FR-OBS-007). Внутри только то, что уже в журнале: секреты в него не попадают (I-17)."""
        core = self.core
        if not session_id and not task_id:
            raise ValidationError("Нужна сессия или задача", code="export.target")
        session = core.sessions.require(session_id) if session_id else None
        task = await self.get_task(task_id) if task_id else None
        events = core.events.list(session_id) if session else core.events.for_task(task_id)
        scope = {"session_id": session_id} if session else {"task_id": task_id}
        runs = core.runs.list(session_id=session_id or None, task_id=task_id or None, limit=1000)
        return to_jsonable(
            {
                "format": "chebubryator3000.export",
                "version": 1,
                "exported_at": time.time(),
                "core": {"name": NAME, "version": __version__},
                "session": session.to_dict() if session else None,
                "task": task,
                "events": [event.to_dict() for event in events],
                "runs": [run.to_dict() for run in runs],
                "interactions": [item.to_dict() for item in core.interactions.history(session_id, limit=1000)] if session else [],
                "traces": [span.to_dict() for span in core.tracer.recent(100_000, **scope)],
            }
        )

    async def audit(self, *, action: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return to_jsonable(self.core.audit.find(action=action, limit=limit))

    async def traces(self, *, trace_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        core = self.core
        spans = core.tracer.spans_of(trace_id) if trace_id else core.tracer.recent(limit)
        return [to_jsonable(span.to_dict()) for span in spans]

    async def trace_view(self, trace_id: str) -> dict[str, Any]:
        """Трасса для просмотра (FR-OBS-004): дерево спанов со временем и стоимостью, привязка к сессии, ходу и задаче,
        события журнала с этим ``trace_id`` — ввод и вывод модели и инструментов (длинные тексты обрезаны)."""
        core = self.core
        spans = core.tracer.spans_of(trace_id)
        root = spans[0] if spans else None
        task_id = root.attributes.get("task_id") if root is not None else None
        task = core.tasks.get(task_id) if task_id else None
        return to_jsonable(
            {
                "trace_id": trace_id,
                "session_id": root.attributes.get("session_id") if root else None,
                "run_id": root.attributes.get("run_id") if root else None,
                "task": {"id": task.id, "title": task.title, "status": task.status} if task is not None else None,
                "duration_ms": root.duration_ms if root else 0.0,
                "cost": round(sum(float(span.attributes["cost"]) for span in spans if isinstance(span.attributes.get("cost"), (int, float))), 6),
                "cost_unknown": sum(1 for span in spans if span.name == "model.call" and not isinstance(span.attributes.get("cost"), (int, float))),
                "tree": render_tree(spans),
                "spans": [span.to_dict() for span in spans],
                "events": [
                    {"seq": event.seq, "type": event.type, "kind": event.payload.get("kind"), "time": event.time, "actor": event.actor.to_dict(), "payload": _brief(event.payload)}
                    for event in core.events.for_trace(trace_id)
                ],
            }
        )

    async def projects(self) -> list[dict[str, Any]]:
        return to_jsonable([project.to_dict() for project in self.core.projects.list()])

    async def secrets(self) -> list[str]:
        """Только имена секретов: значения не покидают ядро (I-17)."""
        return sorted(self.core.secrets.names())

    async def automaton_table(self) -> list[dict[str, Any]]:
        return self.core.automaton().table()

    async def manifest(self) -> list[dict[str, Any]]:
        """Формы всех административных операций — по ним интерфейс строит консоль (FR-UI-018)."""
        return admin.manifest()

    async def admin(self, domain: str, operation: str, args: dict[str, Any] | None = None) -> Any:
        """Администрирование в процессе ядра — правила, секреты, MCP, расписание, оценка и т. д. (таблица в core.admin)."""
        return to_jsonable(await admin.call(self.core, domain, operation, dict(args or {}), actor=self.actor()))


__all__ = ["CoreApi", "finished"]
