"""Цикл агента (FR-CORE-001, FR-CORE-002, FR-CORE-003, FR-CORE-004, FR-CORE-008, FR-CORE-009, FR-CORE-010, FR-CORE-012,
FR-CORE-014): сборка контекста → вызов модели → обработка ответа → исполнение инструментов →
проверка условия остановки. Без агентных библиотек (NFR-002): нативный tool calling по OpenAI-совместимому протоколу шлюза.

Порядок внутри цикла:
1. Контекст — проекция журнала (ADR-0003); при заполненности ≥ порога — ступенчатая компакция (FR-CTX-004).
2. Системный промпт компилируется из частей с границей кэша; каждый вызов несёт метаданные (FR-LLM-002).
3. Вызов модели со стримингом: текст идёт интерфейсам по мере поступления (FR-CORE-003).
4. Каждый вызов инструмента проходит цепочку «правила → (судья) → политика → песочница» (ADR-0011); ask — вопрос человеку.
5. Read-only вызовы исполняются параллельно, записи — последовательно в порядке вызова (FR-CORE-008).
6. Стоп-условия: финальный ответ, отмена, жёсткий бюджет, стоп-правила, Stop-гейт с ограниченными возвратами (FR-CORE-004).
Каждое решение — событие журнала с точкой решений и решателем (FR-OBS-003).
Ход — корневой спан трассы: под ним вызовы модели, инструменты, решения и гейты; записи лога внутри хода
несут сессию, ход, задачу, шаг, субъект и ``trace_id`` (FR-OBS-001, FR-OBS-002).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from chebubryator3000.core.agent.support import AGENT_KEY, AGENT_NAME, SYSTEM_ACTOR, LoopStop, RunControl, RunRequest, RunResult, last_plan, pinned_items, status_for, transient
from chebubryator3000.core.automaton import PREFIX, STOP_PHRASE, check_reply
from chebubryator3000.core.context.agents import InstructionTracker
from chebubryator3000.core.context.items import MEMORY, Item, items_tokens, live_events, to_openai
from chebubryator3000.core.decisions.registry import CODE, MODEL
from chebubryator3000.core.errors import BudgetExceeded, Chebubryator3000Error, GatewayError, InvalidTransition
from chebubryator3000.core.events import Actor, Event
from chebubryator3000.core.gateway.types import CallMeta, Purpose
from chebubryator3000.core.gates import automatic
from chebubryator3000.core.identity import OWNER_ID
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.policy.engine import PolicyContext, PolicyDecision
from chebubryator3000.core.policy.model import MODE_AUTOMATON, MODE_PLAN
from chebubryator3000.core.policy.scope import WRITE_TOOLS, describe, scope_check
from chebubryator3000.core.profiles import apply_to_request, mode_ceiling
from chebubryator3000.core.risk import Effect
from chebubryator3000.core.runs import FAILED, INTERRUPTED, PROCEDURE_PROFILE, RUNNING, STOPPED, Run, RunService
from chebubryator3000.core.tasks import TaskStatus
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.telemetry.context import bind as ctx_bind
from chebubryator3000.core.telemetry.context import current as log_context
from chebubryator3000.core.tools.base import ToolContext, ToolResult, sanitize_untrusted
from chebubryator3000.core.tools.code import cleanup as repl_cleanup

log = get_logger("agent.loop")

INTERRUPTED_REASON = "ход прерван перезапуском ядра"
RESUMED_NOTE = "Ход прерван перезапуском ядра — продолжен с последнего события"
SUPERSEDED_NOTE = "Ход прерван перезапуском ядра — разговор продолжен новым сообщением"
DISMISSED_NOTE = "Ход прерван перезапуском ядра — отменён человеком"

PARALLEL_READS = 4
MAX_CHILDREN = 4
STOP_HOOK_BLOCKS = 3  # хук Stop возвращает ход на доработку не более стольких раз за ход
MAX_DEPTH = 2
SUBAGENT_HINT = "Вы субагент: работайте только по заданию и верните итоговый отчёт; промежуточные вызовы родитель не видит."
AUTOMATON_PROMPT = (  # персона эталонного автомата — для необязательного шага модели; ответ всё равно проверяет код
    "Вы — chebubryator3000, диалоговый автомат в эталонном режиме. Отвечайте на сообщение человека одним-двумя короткими предложениями на русском языке."
    f" Ответ обязан начинаться со слова «{PREFIX}». Никаких инструментов, планов, кода, требований и цитат; ничего не выполняйте."
    f" Если человек просит остановиться, ответьте ровно: «{STOP_PHRASE}»."
)
FILE_TOOLS: frozenset[str] = frozenset({"fs_read", "fs_write", "fs_edit", "fs_patch", "fs_tree"})
Emitter = Callable[..., Event]


@dataclass(slots=True)
class _State:
    steps: int = 0
    tool_calls: int = 0
    gate_returns: int = 0
    stop_blocks: int = 0  # сколько раз хук Stop вернул ход на доработку (не более STOP_HOOK_BLOCKS)
    usage: dict[str, Any] = field(default_factory=dict)
    active_tools: set[str] = field(default_factory=set)
    repeated: deque = field(default_factory=lambda: deque(maxlen=16))
    nudged: set[str] = field(default_factory=set)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    answer: str = ""
    gate: dict[str, Any] = field(default_factory=dict)
    memory: list[Item] = field(default_factory=list)  # вспомненное в начале хода — дословно после компакции (FR-MEM-005)
    profile: Any = None  # профиль агента хода (FR-ROLE-011): ограничения уже прав сессии
    ceiling: dict[str, Any] = field(default_factory=dict)  # потолки профиля разрешений — в движок политики (FR-ROLE-016)
    automaton: bool = False  # ход вёл эталонный автомат: остановку тоже решил код (FR-UI-011)
    scope: dict[str, Any] | None = None  # правки за рамками задачи — предупреждение, не запрет (FR-CORE-028)


class AgentLoop:
    def __init__(self, core: Any) -> None:
        self.core = core
        self._active: dict[str, RunControl] = {}
        self._trackers: dict[str, InstructionTracker] = {}
        self.max_children = MAX_CHILDREN
        self.max_depth = MAX_DEPTH

    # --- управление ходами --------------------------------------------------------------------------------------
    def active(self, session_id: str | None = None) -> list[Run]:
        runs = [self.core.runs.get(run_id) for run_id in self._active]
        return [run for run in runs if run is not None and run.status == RUNNING and (session_id is None or run.session_id == session_id)]

    def is_running(self, session_id: str) -> bool:
        return bool(self.active(session_id))

    def control(self, run_id: str) -> RunControl | None:
        return self._active.get(run_id)

    def cancel(self, run_id: str, actor: Actor | None = None) -> bool:
        """Отмена из любого интерфейса: останавливает ход, команды в песочнице и ожидающие запросы (FR-CORE-009)."""
        control = self._active.get(run_id)
        if control is None:
            return False
        control.cancel.set()
        control.signal.set()
        self.core.sandbox.cancel_run(run_id, actor=actor)
        try:
            self.core.interactions.cancel_run(run_id, actor or SYSTEM_ACTOR)
        except Exception:  # noqa: BLE001 - отмена не должна падать из-за запросов
            pass
        for child in list(control.children):
            self.cancel(child, actor)
        return True

    def steer(self, run_id: str, text: str, actor: Actor) -> bool:
        """Коррекция во время хода: сообщение встраивается перед следующим вызовом модели; tool-вызовы не прерывает. (FR-CORE-029)"""
        control = self._active.get(run_id)
        if control is None or control.cancelled:
            return False
        control.queue.append((text, actor))
        return True

    def spawn(self, request: RunRequest) -> asyncio.Task:
        return asyncio.get_running_loop().create_task(self.run(request))

    def progress_dir(self, ctx: ToolContext) -> Path:
        return ctx.root / ".chebubryator3000" / "progress"

    def can_spawn(self, ctx: ToolContext) -> str | None:
        if _depth(self.core.runs, ctx.run_id) >= self.max_depth:
            return f"Достигнута максимальная глубина субагентов ({self.max_depth})"
        parent = self._active.get(ctx.run_id)
        if parent is not None and len([child for child in parent.children if child in self._active]) >= self.max_children:
            return f"Превышено число одновременных субагентов ({self.max_children})"
        return None

    def subagent_request(self, ctx: ToolContext, *, task: str, instructions: str, tools: list[str] | None, max_steps: int | None, title: str, profile: str | None = None) -> RunRequest:
        """Дочерний ход: своя сессия и контекст, задача родителя, отмена вместе с родителем."""
        child = self.core.sessions.create(project_id=ctx.project_id, task_id=ctx.task_id, cwd=str(ctx.cwd), interface=ctx.interface, title=title or f"Субагент: {task[:60]}", meta={"subagent_of": ctx.run_id})
        return RunRequest(
            session_id=child.id,
            text=task,
            actor=ctx.actor,
            task_id=None,
            cwd=ctx.cwd,
            workspace_root=ctx.root,
            interface=ctx.interface,
            allowed_tools=tools,
            max_steps=max_steps,
            parent_run_id=ctx.run_id,
            parent_control=self._active.get(ctx.run_id),
            is_subagent=True,
            instructions=instructions,
            profile_name=profile,
        )

    async def recover(self) -> list[Run]:
        """После падения или перезапуска процесса: ходы «running» помечаются прерванными, а ожидающие запросы ходов
        агента закрываются — ответ на них уже некому прочитать; продолжение предлагает человек (NFR-004)."""
        before = self.core.runs.mark_interrupted()
        for run in self.core.runs.interrupted():
            if run.profile == PROCEDURE_PROFILE:
                continue  # запрос процедуры живёт до её продолжения (ADR-0006)
            try:
                self.core.interactions.cancel_run(run.id, SYSTEM_ACTOR, reason=INTERRUPTED_REASON)
            except Exception:  # noqa: BLE001 - восстановление не должно падать из-за одного запроса
                pass
        return before

    def resolve_interrupted(self, session_id: str, *, actor: Actor, resumed: Run | None = None, cancelled: Run | None = None) -> list[Run]:
        """Прерванный перезапуском или сбоем ход разрешён человеком (NFR-004): продолжён новым ходом (``resumed``),
        заслонён новым сообщением (``superseded``) или отменён (``cancelled``). Прерванный ход закрывается событием
        журнала, его ожидающие запросы — тоже: ответ на них уже некому прочитать. Ходы процедур не трогает — их
        продолжает и отменяет движок процедур. Новый ход зовёт это до своего события «ход начат», чтобы закрытие
        осталось в прежней части журнала."""
        core = self.core
        resolved: list[Run] = []
        for stale in core.runs.interrupted(session_id):
            if stale.profile == PROCEDURE_PROFILE:
                continue
            continued = resumed is not None and stale.id == resumed.id
            dismissed = cancelled is not None and stale.id == cancelled.id
            reason = "resumed" if continued else "cancelled" if dismissed else "superseded"
            note = RESUMED_NOTE if continued else DISMISSED_NOTE if dismissed else SUPERSEDED_NOTE
            try:
                core.interactions.cancel_run(stale.id, actor, reason=INTERRUPTED_REASON)
            except Exception:  # noqa: BLE001 - закрытие запроса не должно мешать продолжению
                pass
            core.runs.finish(stale.id, status=STOPPED, stop_reason=reason, meta={**stale.meta, "interruption": note})
            core.events.append("run", session_id, actor, {"kind": "finished", "status": STOPPED, "stop_reason": reason, "steps": (stale.usage or {}).get("steps"), "usage": stale.usage, "message": note}, task_id=stale.task_id, run_id=stale.id)
            core.bus.publish(transient(session_id, stale.id, actor, "run", {"kind": "finished", "status": STOPPED, "stop_reason": reason}))
            resolved.append(core.runs.get(stale.id) or stale)
        return resolved

    def pending_resume(self, session_id: str) -> Run | None:
        return self.core.runs.last_active(session_id)

    # --- основной цикл ------------------------------------------------------------------------------------------
    @contextmanager
    def _traced(self, session: Any, run: Run, task: Any, agent: Actor, interface: str | None) -> Iterator[None]:
        """Ход — корневой спан трассы (FR-OBS-002): под ним — вызовы модели, инструменты, решения и гейты. Внутри
        хода каждая запись лога несёт сессию, ход, задачу, субъект и ``trace_id`` (FR-OBS-001, NFR-012)."""
        tracer = self.core.tracer
        subagent = bool(run.meta.get("subagent")) if isinstance(run.meta, dict) else False
        span = tracer.start_span(
            "agent.run",
            {"session_id": session.id, "run_id": run.id, "task_id": task.id if task else None, "principal": agent.id, "principal_kind": agent.kind, "interface": interface, "subagent": subagent, "parent_run_id": run.parent_run_id, "alias": run.model_alias, "mode": self.core.effective_mode(session)},
            trace_id=run.trace_id,
        )
        leave = tracer.enter(span, session_id=session.id, run_id=run.id, task_id=task.id if task else None, principal=agent.id, interface=interface)
        log.info("Ход начат", alias=run.model_alias, subagent=subagent)
        try:
            yield
        finally:
            row = self.core.runs.get(run.id)
            failed = row is not None and row.status in (FAILED, INTERRUPTED)
            tracer.end_span(span, status="error" if failed else None, message=(row.stop_reason or "") if failed else "")
            log.info("Ход завершён", status=row.status if row else None, stop_reason=row.stop_reason if row else None, steps=(row.usage or {}).get("steps") if row else None, seconds=(row.usage or {}).get("seconds") if row else None)
            leave()

    async def run(self, request: RunRequest) -> RunResult:
        core = self.core
        session = core.sessions.require(request.session_id)
        resumed = core.runs.get(request.resume_run_id) if request.resume_run_id else None
        if not request.is_subagent:
            self.resolve_interrupted(session.id, actor=request.actor or SYSTEM_ACTOR, resumed=resumed)  # прерванный раньше ход закрыт до начала нового (NFR-004)
        bound = self._bound_task(session, request)
        target_id = request.task_id or (bound.id if bound is not None else None)
        if target_id and not request.is_subagent and core.procedures is not None:
            existing = core.tasks.get(target_id)
            if existing is not None and core.procedures.handles(session, existing):  # у типа задачи есть процедура — ведёт её движок
                return await core.procedures.run_task(task_id=existing.id, session_id=session.id, actor=request.actor or SYSTEM_ACTOR, interface=request.interface, inputs={"request": request.text} if request.text else None, workspace_root=request.workspace_root, wait=request.wait)
        if request.resume_run_id is None and self.is_running(session.id):
            raise Chebubryator3000Error("В этой сессии уже идёт ход: коррекция — через steer, а не второй ход", code="run.busy")
        root = (request.workspace_root or Path(session.cwd or Path.cwd())).resolve()
        cwd = (request.cwd or root).resolve()
        project = core.projects.resolve(root)
        trusted = bool(project and project.trusted)
        task = core.tasks.get(request.task_id) if request.task_id else bound
        resumed = core.runs.get(request.resume_run_id) if request.resume_run_id else None
        if task is None and resumed is not None and resumed.task_id:
            task = core.tasks.get(resumed.task_id)
        if task is None and not request.is_subagent:
            task = self._free_task(session, request, project)
        if task is not None and not request.is_subagent and not task.hidden and session.task_id != task.id:
            core.sessions.update(session.id, task_id=task.id)  # сессия привязывается к явной задаче (FR-TASK-006)
        profile = core.profile_for(request.profile_name, session, project)  # профиль агента: инструкции, инструменты, лимиты (FR-ROLE-011)
        request = apply_to_request(profile, request, session_mode=core.effective_mode(session))
        agent = core.identity.create_agent(AGENT_NAME, key=AGENT_KEY).actor()
        alias = request.alias or core.config.default_alias
        run = core.runs.create(
            session_id=session.id,
            actor=agent,
            task_id=task.id if task else None,
            parent_run_id=request.parent_run_id,
            model_alias=alias,
            profile=request.profile_name,
            status=RUNNING,
            meta={**request.meta, "interface": request.interface, "mode": session.mode, "resumed_from": resumed.id if resumed else None, "subagent": request.is_subagent},
        )
        control = RunControl(run.id, session.id, asyncio.Event(), asyncio.Event())
        self._active[run.id] = control
        parent_control = request.parent_control
        if parent_control is not None:
            parent_control.children.append(run.id)
            if parent_control.cancelled:
                control.cancel.set()
        ctx = ToolContext(
            run_id=run.id,
            session_id=session.id,
            task_id=task.id if task else None,
            cwd=cwd,
            actor=agent,
            services=core,
            project_id=project.id if project else None,
            interface=request.interface,
            trace_id=run.trace_id,
            workspace_root=root,
            read_roots=[core.home.root.resolve()],
            signal=control.signal,
            estimator=core.gateway.estimator,
            step=request.step,
        )
        if resumed is not None:
            saved, _extra = core.runs.state(resumed.id)
            ctx.read_paths = {key: tuple(value) for key, value in saved.items()}
        state = _State()
        state.profile = profile
        state.ceiling = core.merge_ceilings(session.id, profile.permissions.ceilings() if profile is not None and profile.permissions is not None else None, request.allowed_tools)
        emit = self._emitter(session.id, run, task)
        started = time.monotonic()
        reason, message = "error", ""
        had_runs = bool(core.events.list(session.id, types=("run",), limit=1))  # до события «ход начат»: первый ли это ход сессии
        with self._traced(session, run, task, agent, request.interface):
            try:
                mode = self._mode(session, state)
                emit("run", {"kind": "started", "interface": request.interface, "mode": mode, "subagent": request.is_subagent}, SYSTEM_ACTOR)
                if request.text:  # новый ход: состояние файлов до него — для отката разговора
                    await self._turn_snapshot(root, ctx, run)
                if request.text:
                    emit("message", {"kind": "human", "text": sanitize_untrusted(request.text), "interface": request.interface}, request.actor or SYSTEM_ACTOR)
                await self._resume_dangling(emit, resumed)
                await self._ready(request, session, root, ctx, trusted, emit)  # окружение готово — только затем агент трогает файлы (FR-CORE-023)
                self._start_task(task, agent, session.id)
                core.apply_framework_limits(session.id, run_id=run.id, task_id=task.id if task else None)  # потолки фреймворков — до первого вызова
                if profile is not None:
                    core.apply_profile_limits(profile, run_id=run.id)
                core.apply_decisions(session.id)
                state.memory = await self._recall(request, task, ctx, emit)
                if core.hooks is not None and not request.is_subagent:  # SessionStart и UserPromptSubmit: вывод хука — дополнительный контекст (FR-EXT-005)
                    openings = ([("session.start", {})] if not had_runs else []) + ([("user.prompt", {"prompt": request.text})] if request.text else [])
                    for name, payload in openings:
                        opening = await core.hooks.run(name, payload, ctx, root=root, trusted=trusted)
                        if opening.context:
                            emit("message", {"kind": "notice", "text": f"Контекст хука {name}:\n{opening.context[:4000]}", "source": "hook"}, SYSTEM_ACTOR)
                while True:
                    if control.cancelled or (parent_control is not None and parent_control.cancelled):
                        raise LoopStop("cancelled", message="Ход отменён человеком")
                    self._drain(control, emit)
                    with ctx_bind(step=str(state.steps + 1)):  # номер шага — в записях лога шага (FR-OBS-001)
                        reason = await self._step(request, session, task, ctx, control, state, emit, project)
                    if reason:
                        break
            except LoopStop as stop:
                reason, message = stop.reason, stop.message
            except BudgetExceeded as exc:
                reason, message = "budget", str(exc)
                self._block_task(task, agent, session.id, reason, message)
            except GatewayError as exc:
                reason, message = "error", f"Ошибка шлюза: {exc}"
            except asyncio.CancelledError:
                core.runs.finish(run.id, status=INTERRUPTED, stop_reason="interrupted", usage=state.usage)
                raise
            except Exception as exc:  # noqa: BLE001 - падение цикла не должно ронять ядро
                log.exception("Ход упал", run_id=run.id)
                reason, message = "error", f"Внутренняя ошибка: {type(exc).__name__}: {exc}"
            finally:
                self._active.pop(run.id, None)
                self._trackers.pop(run.id, None)
                repl_cleanup(ctx.root, run.id)  # состояние код-режима — временное
                if parent_control is not None and run.id in parent_control.children:
                    parent_control.children.remove(run.id)
            state.decisions.append({"point": "D3", "decider": MODEL if reason in ("final", "gate_passed", "answered") and not state.automaton else CODE, "action": reason, "mode": "live"})
            emit("decision", {"kind": "stop", "point": "D3", "decider": state.decisions[-1]["decider"], "action": reason, "message": message[-500:]}, SYSTEM_ACTOR)
            usage = {**state.usage, "steps": state.steps, "tool_calls": state.tool_calls, "seconds": round(time.monotonic() - started, 3)}
            agency = _agency(state.decisions)
            finished = core.runs.finish(run.id, status=status_for(reason), stop_reason=reason, usage=usage, meta={**run.meta, "agency": agency, "answer": state.answer[-4000:]})
            emit("run", {"kind": "finished", "status": finished.status, "stop_reason": reason, "steps": state.steps, "usage": usage, "message": message[-1000:]}, SYSTEM_ACTOR)
            core.bus.publish(transient(session.id, run.id, SYSTEM_ACTOR, "run", {"kind": "finished", "status": finished.status, "stop_reason": reason}))
            core.runs.save_state(run.id, read_paths={key: list(value) for key, value in ctx.read_paths.items()}, state={"steps": state.steps, "active_tools": sorted(state.active_tools)})
            return RunResult(finished, state.answer, state.steps, usage, state.gate)

    async def _automaton(self, request: RunRequest, session: Any, task: Any, ctx: ToolContext, state: _State, emit: Emitter) -> str:
        """Эталонный диалоговый автомат (FR-UI-011): один шаг кода по таблице реплик, без модели и инструментов.
        Шаг модели включается только алиасом в таблице владельца, и его ответ показывает лишь прошедший проверку
        кодом (нет кода, планов, требований и цитат; начинается с «Chebubryator3000») — иначе реплика таблицы."""
        core = self.core
        table = core.automaton()
        state.automaton = True
        expected = table.answer(request.text)
        state.steps += 1
        state.decisions.append({"point": "D4", "decider": CODE, "action": "offer", "mode": "live"})
        emit("decision", {"kind": "tools", "point": "D4", "decider": CODE, "action": "offer", "count": 0, "tools": []}, SYSTEM_ACTOR)
        text = expected
        if table.model:  # «L1 с жёстким валидатором»: слово модели — только после проверки кодом
            text, problem = await self._automaton_model(request, ctx, table, expected, state)
            state.decisions.append({"point": "D1", "decider": MODEL, "action": "automaton", "mode": "live", "validated": problem is None})
            emit("decision", {"kind": "point", "point": "D1", "decider": MODEL, "action": "automaton", "validated": problem is None, "problem": problem}, SYSTEM_ACTOR)
            if problem:
                emit("message", {"kind": "notice", "text": f"Ответ модели не прошёл проверку автомата ({problem}): показана реплика таблицы.", "source": "automaton"}, SYSTEM_ACTOR)
        else:
            state.decisions.append({"point": "D1", "decider": CODE, "action": "automaton", "mode": "live"})
            emit("decision", {"kind": "point", "point": "D1", "decider": CODE, "action": "automaton", "chars": len(text)}, SYSTEM_ACTOR)
        emit("message", {"kind": "assistant", "text": text, "alias": "automaton"}, ctx.actor)
        return await self._finish(session, task, ctx, state, emit, ctx.actor, text)

    async def _automaton_model(self, request: RunRequest, ctx: ToolContext, table: Any, expected: str, state: _State) -> tuple[str, str | None]:
        """Ответ модели для автомата и результат проверки (``None`` — годится). Ошибка шлюза или бюджета не ломает
        автомат: отвечает таблица."""
        core = self.core
        meta = CallMeta(owner_id=OWNER_ID, project_id=ctx.project_id, task_id=ctx.task_id, run_id=ctx.run_id, step="1", role="agent", interface=request.interface, purpose=Purpose.GENERATION, trace_id=ctx.trace_id)
        try:
            core.budgets.ensure(meta, new_step=True)
            result = await core.gateway.chat([{"role": "system", "content": AUTOMATON_PROMPT}, *to_openai([Item("user", request.text)])], alias=table.model, tools=[], meta=meta, purpose=Purpose.GENERATION)
            core.budgets.bump_step(ctx.run_id)
        except (GatewayError, BudgetExceeded) as exc:
            return expected, f"модель недоступна: {exc}"
        _add_usage(state, result.usage, result.model)
        if not result.content.strip() or result.tool_calls:
            return expected, "пустой ответ или вызов инструмента"
        problem = check_reply(result.content, table.stop, original=request.text)
        return (result.content.strip(), None) if problem is None else (expected, problem)

    async def _ready(self, request: RunRequest, session: Any, root: Path, ctx: ToolContext, trusted: bool, emit: Emitter) -> None:
        """Blueprint проекта (ADR-0022): документы ``knowledge`` — в контекст хода; smoke-тест — до начала работы
        (по задаче или по сессии). Падение останавливает ход до того, как агент что-либо изменил; в недоверенной
        папке команды проекта не исполняются."""
        core = self.core
        if request.is_subagent or core.readiness is None or not root.is_dir():
            return
        plan = core.readiness.blueprint(root)
        if plan is None:
            return
        for name, text in core.readiness.knowledge(root, plan):
            emit("message", {"kind": "instruction", "text": text, "source": f"blueprint:{name}", "trusted": trusted}, SYSTEM_ACTOR)
        if not plan.smoke_enabled:
            return
        if not trusted:
            emit("message", {"kind": "notice", "text": "Blueprint проекта не исполняется: папка не доверенная. Проверить окружение можно вручную: chebubryator3000 blueprint check.", "source": "system"}, SYSTEM_ACTOR)
            return
        scope = ctx.task_id if plan.smoke_on == "task" and ctx.task_id else session.id
        if core.readiness.checked(scope, root, plan):
            return
        ready = await core.readiness.check(root, ctx, blueprint=plan)
        core.readiness.mark_checked(scope, root, plan, ready)
        emit("blueprint", {"kind": "check", "ok": ready.ok, "scope": scope, **ready.to_dict()}, SYSTEM_ACTOR)
        if ready.ok:
            emit("message", {"kind": "notice", "text": f"{ready.message}.", "source": "blueprint"}, SYSTEM_ACTOR)
            return
        core.notifications.notify("environment_unready", f"Окружение проекта не готово: {ready.message}", session_id=session.id, task_id=ctx.task_id, data={"steps": [step.to_dict() for step in ready.steps]})
        raise LoopStop("environment", message=ready.message)

    async def _turn_snapshot(self, root: Path, ctx: ToolContext, run: Run) -> None:
        """Снимок рабочей области перед новым ходом — разговор можно откатить вместе с файлами (FR-CORE-030).
        По умолчанию — только для git-репозиториев (дёшево: дерево объектов); ``always`` — и для папок без git."""
        core = self.core
        policy = str(core.config.context.turn_snapshots or "git")
        if core.workspace is None or policy == "off" or not root.is_dir():
            return
        if policy == "git" and core.workspace.detect(root) != "git":
            return
        try:
            await core.workspace.snapshot(root, task_id=ctx.task_id, run_id=run.id, project_id=ctx.project_id, label="turn")
        except Exception as exc:  # noqa: BLE001 - снимок — необязательное удобство: ход без него продолжается
            log.warning("Снимок перед ходом не удался", run_id=run.id, error=str(exc))

    # --- один шаг цикла -----------------------------------------------------------------------------------------
    async def _step(self, request: RunRequest, session: Any, task: Any, ctx: ToolContext, control: RunControl, state: _State, emit: Emitter, project: Any) -> str:
        """Возвращает причину остановки (пусто — продолжать)."""
        core = self.core
        trusted = bool(project and project.trusted)
        if self._mode(session, state) == MODE_AUTOMATON:
            return await self._automaton(request, session, task, ctx, state, emit)  # эталонный автомат: без модели и инструментов
        events = core.events.list(session.id)
        plan = last_plan(live_events(events))
        rules = core.rules_for(session)
        pinned = [*pinned_items(rules, [(c.description, c.verifier) for c in core.tasks.criteria(task.id)] if task else [], plan, task_ref=task.id if task else ""), *state.memory]
        items = core.context.build(events, pinned)
        used = items_tokens(items, core.gateway.estimator)
        budget = core.window_for(request.alias or core.config.default_alias) - 8_000
        fill = core.context.fill(used, budget)
        core.bus.publish(transient(session.id, run_id=ctx.run_id, actor=SYSTEM_ACTOR, type_="status", payload={"kind": "context", **fill.to_dict(), "step": state.steps}))
        if core.context.should_compact(used, budget) and not await self._hooked("pre.compact", {"used": used, "budget": budget}, ctx, trusted):
            used = await self._compact(session, ctx, items, used, budget, pinned, emit)  # хук PreCompact может отложить сжатие
            fill = core.context.fill(used, budget)
        hints: list[str] = []
        if fill.hint():
            hints.append(fill.hint())
        if request.is_subagent:
            hints.append(SUBAGENT_HINT)
        mode = self._mode(session, state)
        if mode == MODE_PLAN:
            hints.append("Режим «план»: только чтение и поиск. Правки и команды запрещены политикой; результат — план на одобрение человека.")
        if not trusted:
            hints.append("Папка проекта не подтверждена владельцем: проектные инструкции, навыки, хуки и MCP не действуют, пока человек не подтвердит доверие.")
        sandbox_state = await core.sandbox.state()
        if not sandbox_state["sandbox_available"]:
            hints.append("Песочница недоступна: shell-команды не исполняются (fail-closed). Скажите владельцу, что нужно запустить Docker Desktop / WSL2.")
        prompt = core.compiler.compile(
            env=core.environment(session, ctx.root, ctx.cwd, project, request.alias or core.config.default_alias, sandbox_state),
            chain=core.instructions_chain(session, ctx.root, ctx.cwd, trusted),
            role=request.instructions,
            role_name=request.profile_name or "agent",
            framework=core.framework_instructions(session, task),
            rules=rules_block(rules),
            skills_index=core.skills_index(session, ctx.root, trusted, only=state.profile.skills if state.profile is not None else None),
            memory_index=await core.memory_index(ctx, task),
            hints=tuple(hints),
        )
        meta = CallMeta(owner_id=OWNER_ID, project_id=ctx.project_id, task_id=ctx.task_id, run_id=ctx.run_id, step=str(state.steps + 1), role="agent", interface=request.interface, purpose=Purpose.GENERATION, trace_id=ctx.trace_id)
        core.budgets.ensure(meta, new_step=True)
        if core.mcp is not None and state.steps == 0:  # серверы сессии подключаются один раз за ход (FR-EXT-002)
            await core.mcp.prepare(session.id, root=ctx.root, trusted=trusted, only=list(state.profile.mcp) if state.profile is not None and state.profile.mcp else None)
        tools = core.tool_specs(request.allowed_tools, state.active_tools, session_id=session.id)
        if state.steps == 0:
            # Какие шаги и инструменты существуют, решает код: реестр предлагает набор, модель выбирает внутри него (D4)
            state.decisions.append({"point": "D4", "decider": CODE, "action": "offer", "mode": "live"})
            emit("decision", {"kind": "tools", "point": "D4", "decider": CODE, "action": "offer", "count": len(tools), "tools": [spec.name for spec in tools][:60]}, SYSTEM_ACTOR)
        messages = to_openai([Item("system", prompt.text), *items])
        state.steps += 1
        log.info("Шаг", number=state.steps, tools=len(tools), context_tokens=used, context_budget=budget)  # сессия, ход, задача и шаг — из контекста (FR-OBS-001)
        result = await core.gateway.chat(messages, alias=request.alias or core.config.default_alias, tools=tools, meta=meta, purpose=Purpose.GENERATION, on_delta=self._delta(session.id, ctx.run_id, ctx.actor))
        core.budgets.bump_step(ctx.run_id)
        _add_usage(state, result.usage, result.model)
        state.decisions.append({"point": "D1", "decider": MODEL, "action": "answer", "mode": "live"})
        emit("decision", {"kind": "point", "point": "D1", "decider": MODEL, "action": "answer", "chars": len(result.content)}, SYSTEM_ACTOR)
        if result.content.strip():
            emit("message", {"kind": "assistant", "text": result.content, "alias": result.model}, ctx.actor)
        if control.cancelled:
            raise LoopStop("cancelled", message="Ход отменён человеком")
        if not result.tool_calls:
            if core.hooks is not None and not request.is_subagent and state.stop_blocks < STOP_HOOK_BLOCKS:  # Stop: код 2 возвращает ход на доработку
                verdict = await core.hooks.run("stop", {"text": result.content[-2000:]}, ctx, root=ctx.root, trusted=trusted)
                if verdict.blocked:
                    state.stop_blocks += 1
                    emit("message", {"kind": "notice", "text": f"Хук Stop запретил завершение: {verdict.reason}. Продолжите работу и устраните замечание."}, SYSTEM_ACTOR)
                    return ""
            return await self._finish(session, task, ctx, state, emit, ctx.actor, result.content)
        state.decisions.append({"point": "D2", "decider": MODEL, "action": "next_tool", "mode": "live"})
        emit("decision", {"kind": "point", "point": "D2", "decider": MODEL, "action": "next_tool", "tools": [call.name for call in result.tool_calls]}, SYSTEM_ACTOR)
        # Ответ модели журналируется целиком, до авторизации: отклонённый вызов тоже остаётся в контексте со своим результатом
        emit("tool_call", {"kind": "batch", "calls": [{"id": call.id, "name": call.name, "args": _args(call)} for call in result.tool_calls]}, ctx.actor)
        if self._stop_rules(state, result.tool_calls, emit, session.id):
            return "stop_rule"
        await self._execute(result.tool_calls, ctx, control, state, emit, session)
        ceiling = int(core.stop_rules(session.id).get("max_steps") or 10_000)
        if state.steps >= min(request.max_steps or 10_000, ceiling):
            return "max_steps"
        return ""

    async def _recall(self, request: RunRequest, task: Any, ctx: ToolContext, emit: Emitter) -> list[Item]:
        """Релевантные записи памяти при сборке контекста (FR-MEM-005): событие «вспомнил» в журнале и дословная
        реинжекция после компакции. Содержимое памяти — недоверенные данные с маркером источника (FR-CTX-008)."""
        memory = self.core.memory
        query = (request.text or (task.goal if task is not None else "") or "").strip()
        if memory is None or not query or not self.core.config.memory.get("auto_recall", True):
            return []
        meta = CallMeta(project_id=ctx.project_id, task_id=ctx.task_id, run_id=ctx.run_id, step="recall", role="memory", interface=ctx.interface, purpose=Purpose.EMBEDDING, trace_id=ctx.trace_id)
        try:
            hits = await memory.recall(query, scope=self.core.memory_scope(ctx, task), meta=meta)
        except Exception as exc:  # noqa: BLE001 - память не должна ронять ход
            log.warning("Вспоминание не удалось", run_id=ctx.run_id, error=str(exc))
            return []
        if not hits:
            return []
        text = memory.format_hits(hits)
        emit("message", {"kind": "memory_recall", "text": text, "source": "memory", "hits": [{"id": hit.record.id, "type": hit.record.type, "score": round(hit.score, 4)} for hit in hits]}, SYSTEM_ACTOR)
        return [Item(MEMORY, text, source="memory", trusted=False, pinned=True)]

    # --- завершение хода: Stop-гейт (FR-FLOW-004) --------------------------------------------------------------
    async def _finish(self, session: Any, task: Any, ctx: ToolContext, state: _State, emit: Emitter, agent: Actor, answer: str) -> str:
        """Финальный ответ. Явная задача: гейт decides — пройден → «Выполнена», нет → возврат на доработку (не более N раз);
        без автоматической проверки задача остаётся «предложена» до решения человека. Свободный запрос закрывается ответом."""
        core = self.core
        state.answer = answer
        if task is not None and (beyond := scope_check(task.goal, self._written(session.id, ctx.run_id))) is not None:
            state.scope = beyond  # правки за рамками задачи — предупреждение в журнале, решение за человеком (FR-CORE-028)
            emit("message", {"kind": "notice", "text": f"Правки за рамками задачи ({describe(beyond)}). В задании они не упомянуты — проверьте на ревью, что без них не обойтись.", "source": "scope", "scope": beyond}, SYSTEM_ACTOR)
        if task is None:
            return "final"
        if task.hidden:
            self._close_free_request(task, agent, session.id, ctx.run_id, answer)
            return "answered"
        criteria = [criterion for criterion in core.tasks.criteria(task.id) if automatic(criterion.verifier)]
        if not criteria:
            # автоматических проверок нет, процедуры с гейтом тоже: уговоры агента гейт не заменят — предложение уходит человеку (I-03)
            checks: list[dict[str, Any]] = []
            state.gate = {"kind": "stop_gate", "passed": False, "checks": checks, "reason": "no-criteria"}
            emit("gate", {"kind": "stop_gate", "task_id": task.id, "passed": False, "checks": checks, "reason": "no-criteria"}, SYSTEM_ACTOR)
            core.tasks.propose(task.id, agent, session_id=session.id, report=answer[-4000:], adapter="answer", status=TaskStatus.IN_PROGRESS)
            return "gate_failed"
        outcomes = [(criterion, await core.gates.run(criterion.verifier, ctx, node_id=f"stop_gate:{criterion.id}")) for criterion in criteria]
        evidence = "\n\n".join(f"[{criterion.description}]\n{outcome.evidence}" for criterion, outcome in outcomes)
        passed = bool(outcomes) and all(outcome.passed for _, outcome in outcomes)
        checks = [{"criterion": criterion.description, **outcome.to_dict()} for criterion, outcome in outcomes]
        state.gate = {"kind": "stop_gate", "passed": passed, "checks": checks}
        emit("gate", {"kind": "stop_gate", "task_id": task.id, "passed": passed, "checks": checks}, SYSTEM_ACTOR)
        state.decisions.append({"point": "D7", "decider": CODE, "action": "pass" if passed else "fail", "mode": "live"})
        emit("decision", {"kind": "gate", "point": "D7", "decider": CODE, "action": "pass" if passed else "fail", "returns": state.gate_returns}, SYSTEM_ACTOR)
        report = (answer[:4000] + "\n\n" + evidence)[-8000:]
        if passed:
            _task, changeset = core.tasks.propose(task.id, agent, session_id=session.id, report=report, status=TaskStatus.IN_PROGRESS)
            try:
                core.tasks.apply_gate_result(task.id, passed=True, verifier={"kind": "stop_gate", "checks": checks}, actor=SYSTEM_ACTOR, session_id=session.id, node_id="stop_gate", run_id=ctx.run_id, changeset_id=changeset.id)
            except InvalidTransition as exc:
                # гейт пройден, но открыты подзадачи: задача остаётся «предложена» и закроется, когда они выполнятся (FR-TASK-004)
                emit("message", {"kind": "notice", "text": f"Задача не закрывается, пока открыты подзадачи: {exc}. Дождитесь их через task_wait."}, SYSTEM_ACTOR)
                return "children_open"
            return "gate_passed"
        state.gate_returns += 1
        if state.gate_returns > int(core.stop_rules(session.id).get("gate_returns", 2)):
            core.tasks.propose(task.id, agent, session_id=session.id, report=report, status=TaskStatus.IN_PROGRESS)
            return "gate_failed"
        emit("message", {"kind": "notice", "text": "Стоп-гейт не пройден. Задача не считается выполненной, пока проверка не пройдёт. Вывод проверки:\n" + evidence}, SYSTEM_ACTOR)
        return ""

    def _written(self, session_id: str, run_id: str | None) -> list[str]:
        """Пути, изменённые инструментами записи за этот ход (по журналу)."""
        paths: list[str] = []
        for event in self.core.events.list(session_id, types=("tool_call",)):
            if event.run_id != run_id:
                continue
            calls = event.payload.get("calls") if isinstance(event.payload.get("calls"), list) else [event.payload]
            paths.extend(str(call.get("args", {}).get("path") or "") for call in calls if call.get("name") in WRITE_TOOLS)
        return paths

    def _close_free_request(self, task: Any, agent: Actor, session_id: str, run_id: str | None, answer: str) -> None:
        """Свободный запрос закрывается ответом: скрытая задача проходит тот же путь «предложено → гейт → выполнено».
        Гейт здесь детерминированный — «ответ дан»; пустой ответ задачу не закрывает."""
        core = self.core
        try:
            current = core.tasks.get(task.id) or task
            if current.status != TaskStatus.IN_PROGRESS:
                core.tasks.start(task.id, agent, session_id=session_id)
            _task, changeset = core.tasks.propose(task.id, agent, session_id=session_id, report=answer[-4000:], adapter="answer", status=TaskStatus.IN_PROGRESS)
            if answer.strip():
                core.tasks.apply_gate_result(task.id, passed=True, verifier={"kind": "answer", "note": "свободный запрос: дан ответ"}, actor=SYSTEM_ACTOR, session_id=session_id, node_id="stop_gate", run_id=run_id, changeset_id=changeset.id)
        except (InvalidTransition, Chebubryator3000Error) as exc:
            log.info("Свободная задача не закрыта", task=task.id, error=str(exc))

    def _bound_task(self, session: Any, request: RunRequest) -> Any:
        """Задача, к которой привязана сессия (FR-TASK-006): сообщение без явной задачи продолжает её — из любого интерфейса,
        с тем же статусом и историей, — пока задача открыта и не ждёт решения человека."""
        if request.task_id or request.is_subagent or not session.task_id:
            return None
        bound = self.core.tasks.get(session.task_id)
        return bound if bound is not None and not bound.hidden and bound.is_active and bound.status != TaskStatus.BLOCKED else None

    def _free_task(self, session: Any, request: RunRequest, project: Any) -> Any:
        """Каждый запрос — задача: свободный запрос получает скрытую задачу «вопрос — ответ» (FR-TASK-001)."""
        goal = (request.text or "").strip() or "Продолжение диалога"
        return self.core.tasks.create(goal=goal[:2000], session_id=session.id, actor=request.actor or SYSTEM_ACTOR, hidden=True, project_id=project.id if project else None)  # каждое обращение — задача, по умолчанию скрытая (FR-TASK-012)

    # --- исполнение инструментов ---------------------------------------------------------------------------------
    async def _execute(self, calls: list[Any], ctx: ToolContext, control: RunControl, state: _State, emit: Emitter, session: Any) -> None:
        """Политика — по каждому вызову до исполнения; чтения параллельно, записи и команды — последовательно (FR-CORE-008)."""
        approved = await self._authorize_all(calls, ctx, state, emit, session)
        reads = [entry for entry in approved if entry[1].effect == Effect.READ and not entry[1].sandbox_required]
        writes = [entry for entry in approved if entry not in reads]
        if reads:
            semaphore = asyncio.Semaphore(PARALLEL_READS)

            async def guarded(call: Any, tool: Any, args: dict[str, Any]) -> None:
                async with semaphore:
                    await self._run_one(call, tool, args, ctx, state, emit)

            await asyncio.gather(*(guarded(*entry) for entry in reads))
        for index, (call, tool, args) in enumerate(writes):
            if control.cancelled:
                for skipped, _tool, _args in writes[index:]:  # у каждого вызова — результат, даже не исполнявшегося
                    emit("tool_result", {"id": skipped.id, "name": skipped.name, "ok": False, "text": "Ход отменён: вызов не исполнялся.", "trusted": True, "code": "run.cancelled"}, SYSTEM_ACTOR)
                break
            await self._run_one(call, tool, args, ctx, state, emit)

    async def _authorize_all(self, calls: list[Any], ctx: ToolContext, state: _State, emit: Emitter, session: Any) -> list[tuple[Any, Any, dict[str, Any]]]:
        core = self.core
        approved: list[tuple[Any, Any, dict[str, Any]]] = []
        for call in calls:
            try:
                args = call.parsed()
            except ValueError as exc:
                emit("tool_result", {"id": call.id, "name": call.name, "ok": False, "text": f"Ошибка: аргументы вызова не разобрались ({exc})", "trusted": True}, SYSTEM_ACTOR)
                continue
            if not isinstance(args, dict):
                args = {}
            tool = core.registry.get(call.name)
            if tool is None:
                emit("tool_result", {"id": call.id, "name": call.name, "ok": False, "text": ToolResult.failure(f"Инструмент «{call.name}» не зарегистрирован", next_step="Найдите инструмент через tool_search", code="tool.unknown").to_model(), "trusted": True}, SYSTEM_ACTOR)
                continue
            if await self._authorize(call, tool, args, ctx, state, emit, session):
                approved.append((call, tool, args))
        return approved

    def _mode(self, session: Any, state: _State) -> str:
        """Режим хода: режим сессии с потолками фреймворков, пониженный профилем агента (I-09)."""
        return mode_ceiling(self.core.effective_mode(session), state.profile.permission_mode if state.profile is not None else None)

    async def _authorize(self, call: Any, tool: Any, args: dict[str, Any], ctx: ToolContext, state: _State, emit: Emitter, session: Any) -> bool:
        """Цепочка «правила → (судья) → политика → песочница» (ADR-0011); ask — вопрос человеку из любого интерфейса."""
        core = self.core
        request = core.registry.policy_request(call.name, args, ctx)
        sandbox_state = await core.sandbox.policy_state()
        pctx = PolicyContext(session_id=session.id, workspace=ctx.root, mode=self._mode(session, state), rules=core.rules_for(session), step=ctx.step, read_roots=list(ctx.read_roots), cwd=ctx.cwd, project_id=ctx.project_id, run_id=ctx.run_id, task_id=ctx.task_id, trace_id=ctx.trace_id, interface=ctx.interface, ceilings=state.ceiling or core.policy_ceilings(session.id), **sandbox_state)
        decision = await core.policy.review(request, core.policy.decide(request, pctx), pctx)
        decider = MODEL if decision.judge and decision.judge.get("mode") == "active" else CODE
        state.decisions.append({"point": "D8", "decider": decider, "action": decision.effect, "mode": "live", "tool": call.name})
        emit("decision", {"kind": "policy", "point": "D8", "tool": call.name, "decider": decider, "action": decision.effect, "code": decision.code, "explanation": decision.explain()}, SYSTEM_ACTOR)
        if decision.denied:
            explanation = decision.explain()
            if explanation.startswith("Запрещено: "):  # объяснение уже начинается с вердикта — не повторять его дважды
                explanation = explanation[len("Запрещено: ") :]
            emit("tool_result", {"id": call.id, "name": call.name, "ok": False, "text": f"Запрещено политикой: {explanation}", "trusted": True, "code": decision.code}, SYSTEM_ACTOR)
            return False
        if decision.needs_approval:
            if session.meta.get("unattended"):  # прогон без человека (eval): вопрос некому задать — отказ, а не вечное ожидание
                emit("tool_result", {"id": call.id, "name": call.name, "ok": False, "text": f"Действие требует подтверждения человека, а ход идёт без человека: не выполнено ({decision.code})", "trusted": True, "code": "policy.unattended"}, SYSTEM_ACTOR)
                return False
            return await self._ask_approval(call, tool, args, decision, ctx, state, emit, session)
        return True

    async def _ask_approval(self, call: Any, tool: Any, args: dict[str, Any], decision: PolicyDecision, ctx: ToolContext, state: _State, emit: Emitter, session: Any) -> bool:
        """Одобрение привязано к хэшу аргументов и субъекту; даёт только человек, владелец — если решает политика (I-05)."""
        core = self.core
        action = tool.action_for_hash(args)
        action_hash = stable_hash(action)
        try:
            answer = await core.interactions.request_approval(
                session.id,
                action=action,
                reason=decision.explain(),
                run_id=ctx.run_id,
                task_id=ctx.task_id,
                actor=ctx.actor,
                title=f"Одобрение: {call.name}",
                risk={"effect": decision.action_effect, "level": decision.risk_level, "approver": decision.approver},
                allow_session=decision.grantable,
                interface=ctx.interface,
            )
        except Chebubryator3000Error as exc:
            emit("tool_result", {"id": call.id, "name": call.name, "ok": False, "text": f"Одобрение недоступно: {exc}", "trusted": True}, SYSTEM_ACTOR)
            return False
        by = answer.get("by") or {}
        granted = answer["decision"] in ("allow", "allow_session")
        comment = str(answer.get("comment") or "")
        if granted and decision.approver == "owner" and by.get("id") != OWNER_ID:
            granted, comment = False, "это действие одобряет только владелец"
        if granted:
            ctx.approvals[action_hash] = answer  # ответ человека на это действие дойдёт до гейта аутбокса: второго вопроса не будет
        who = Actor(str(by.get("kind", "system")), str(by.get("id", "pr_system")), str(by.get("name") or ""))
        verb = "одобрил(а)" if granted else "отклонил(а)"
        text = f"Человек {who.name or who.id} {verb} действие: {call.name} {json.dumps(action.get('args', {}), ensure_ascii=False)[:300]}" + (f" — «{comment}»" if comment else "")
        emit("approval", {"kind": "approval", "tool": call.name, "decision": answer["decision"], "text": text, "action_hash": action_hash}, who)
        state.decisions.append({"point": "D8", "decider": "human", "action": "allow" if granted else "deny", "mode": "live", "tool": call.name})
        emit("decision", {"kind": "approval", "point": "D8", "tool": call.name, "decider": "human", "action": "allow" if granted else "deny"}, who)
        if not granted:
            emit("tool_result", {"id": call.id, "name": call.name, "ok": False, "text": f"Человек отклонил действие ({call.name}). Не повторяйте его без новых оснований.", "trusted": True, "code": "policy.denied-by-human"}, SYSTEM_ACTOR)
        return bool(granted)

    async def _hooked(self, event: str, payload: dict[str, Any], ctx: ToolContext, trusted: bool) -> bool:
        """Заблокировал ли хук действие (PreCompact и подобные точки без последующего контекста)."""
        verdict = await self.core.hooks.run(event, payload, ctx, root=ctx.root, trusted=trusted)
        return bool(verdict.blocked)

    async def _run_one(self, call: Any, tool: Any, args: dict[str, Any], ctx: ToolContext, state: _State, emit: Emitter) -> None:
        """Вызов инструмента — под спаном ``tool.<имя>`` (FR-OBS-002): время и шаг — в трассе, неудача помечает спан."""
        context = log_context()
        with self.core.tracer.span("tool." + call.name, {"tool_name": call.name, "call_id": call.id, "run_id": ctx.run_id, "task_id": ctx.task_id, "session_id": ctx.session_id, "step": context.step}):
            await self._invoke(call, tool, args, ctx, state, emit)

    async def _invoke(self, call: Any, tool: Any, args: dict[str, Any], ctx: ToolContext, state: _State, emit: Emitter) -> None:
        core = self.core
        self._agency_points(call, args, state, emit, ctx.actor)
        if core.hooks is not None:  # PreToolUse: код 2 — вызов не исполняется, модель видит причину (FR-EXT-005)
            before = await core.hooks.run("tool.pre", {"tool": call.name, "args": args}, ctx, root=ctx.root, trusted=bool(core.projects.get(ctx.project_id) and core.projects.get(ctx.project_id).trusted))
            if before.blocked:
                core.bus.publish(transient(ctx.session_id, run_id=ctx.run_id, actor=ctx.actor, type_="tool", payload={"kind": "finished", "id": call.id, "name": call.name, "ok": False}))
                state.tool_calls += 1
                emit("tool_result", {"id": call.id, "name": call.name, "ok": False, "text": f"Вызов заблокирован хуком: {before.reason}", "trusted": True, "code": "hook.blocked"}, SYSTEM_ACTOR)
                return
        core.bus.publish(transient(ctx.session_id, run_id=ctx.run_id, actor=ctx.actor, type_="tool", payload={"kind": "started", "id": call.id, "name": call.name}))
        state.tool_calls += 1
        state.repeated.append(_signature(call))
        try:
            result = await core.registry.execute(call.name, args, ctx)
        except Exception as exc:  # noqa: BLE001 - у каждого вызова должен быть результат, иначе контекст станет некорректным
            log.exception("Инструмент упал", tool=call.name, run_id=ctx.run_id)
            result = ToolResult.failure(f"Инструмент упал: {type(exc).__name__}: {exc}", code="tool.crash")
        if result.data.get("activated"):
            state.active_tools.update(result.data["activated"])
        trusted = bool(getattr(tool, "trusted_output", False) and (result.extra or {}).get("trusted", True))
        # В журнал — то же, что увидит модель: при ошибке с причиной и следующим шагом (FR-CORE-025)
        text = result.to_model() if result.error is not None else result.text
        emit("tool_result", {"id": call.id, "name": call.name, "ok": result.ok, "text": text, "duration_ms": result.duration_ms, "trusted": trusted, "error": result.error, "code": (result.error or {}).get("code"), "truncated": result.truncated}, ctx.actor)
        log.info("Инструмент", tool=call.name, ok=result.ok, ms=result.duration_ms, code=(result.error or {}).get("code"))
        core.bus.publish(transient(ctx.session_id, run_id=ctx.run_id, actor=ctx.actor, type_="tool", payload={"kind": "finished", "id": call.id, "name": call.name, "ok": result.ok, "duration_ms": result.duration_ms}))
        if call.name in FILE_TOOLS and isinstance(args.get("path"), str):
            self._jit_instructions(args["path"], ctx, emit)
        if core.hooks is not None:  # PostToolUse: вывод хука — заметка для модели
            after = await core.hooks.run("tool.post", {"tool": call.name, "args": args, "ok": result.ok, "output": text[-2000:]}, ctx, root=ctx.root, trusted=bool(core.projects.get(ctx.project_id) and core.projects.get(ctx.project_id).trusted))
            if after.context:
                emit("message", {"kind": "notice", "text": f"Заметка хука PostToolUse:\n{after.context[:4000]}", "source": "hook"}, SYSTEM_ACTOR)
        core.runs.save_state(ctx.run_id, read_paths={key: list(value) for key, value in ctx.read_paths.items()})

    def _agency_points(self, call: Any, args: dict[str, Any], state: _State, emit: Emitter, actor: Actor) -> None:
        """Точки агентности в цикле: план — предложение модели (D5); порождение субагента и инструменты оркестрации —
        модель сама разбила задачу и назначила исполнителя (D5, D6 — уровень L5; FR-FLOW-010). Фактический уровень
        считается по этим событиям (FR-OBS-008)."""
        if call.name in ("agent", "task_create", "task_assign"):
            task_text = str(args.get("task") or args.get("task_id") or "; ".join(str(child.get("goal") or "") for child in args.get("subtasks") or [] if isinstance(child, dict)))[:200]
            decisions: list[dict[str, str]] = []
            if call.name != "task_assign":
                decisions.append({"point": "D5", "decider": MODEL, "action": "decompose", "mode": "live", "tool": call.name})
            if call.name != "task_create" or any(isinstance(child, dict) and child.get("role") for child in args.get("subtasks") or []):
                decisions.append({"point": "D6", "decider": MODEL, "action": "assign", "mode": "live", "tool": call.name})
            state.decisions.extend(decisions)
            for decision in decisions:
                emit("decision", {"kind": "spawn", **decision, "task": task_text}, actor)
        elif call.name == "plan":
            state.decisions.append({"point": "D5", "decider": MODEL, "action": "propose", "mode": "proposal"})
            emit("decision", {"kind": "plan", "point": "D5", "decider": MODEL, "action": "propose", "steps": len(args.get("steps") or [])}, actor)

    def _jit_instructions(self, path: str, ctx: ToolContext, emit: Emitter) -> None:
        """Вложенные AGENTS.md подгружаются при обращении к файлам поддерева — один раз за каталог (FR-CTX-002)."""
        tracker = self._trackers.get(ctx.run_id)
        if tracker is None:
            tracker = InstructionTracker(ctx.root, ctx.cwd, trusted=bool(self.core.projects.get(ctx.project_id) and self.core.projects.get(ctx.project_id).trusted))
            self._trackers[ctx.run_id] = tracker
        text = tracker.note_path(path)
        if text:
            emit("message", {"kind": "instruction", "text": text, "source": "file:AGENTS.md", "trusted": tracker.trusted}, SYSTEM_ACTOR)

    def _stop_rules(self, state: _State, calls: list[Any], emit: Emitter, session_id: str) -> bool:
        """N одинаковых вызовов подряд — предупреждение модели, M — остановка (FR-CORE-004). Серия считается вместе
        с текущим ответом: вызов, оказавшийся M-м, не исполняется."""
        rules = self.core.stop_rules(session_id)
        nudge_after = int(rules.get("nudge_after", 3))
        stop_after = int(rules.get("stop_after", 6))
        series = [*state.repeated, *(_signature(call) for call in calls)]
        if not series:
            return False
        last = series[-1]
        streak = 0
        for signature in reversed(series):
            if signature != last:
                break
            streak += 1
        if streak >= stop_after:
            emit("decision", {"kind": "stop_rule", "point": "D3", "decider": CODE, "action": "stop", "streak": streak, "tool": calls[-1].name if calls else ""}, SYSTEM_ACTOR)
            return True
        if streak >= nudge_after and last not in state.nudged:
            state.nudged.add(last)
            emit("message", {"kind": "notice", "text": f"Вы {streak} раза подряд вызываете одно и то же с теми же аргументами. Измените подход: прочитайте результат иначе, сузьте задачу или спросите человека."}, SYSTEM_ACTOR)
        return False

    async def _compact(self, session: Any, ctx: ToolContext, items: list[Item], used: int, budget: int, pinned: list[Item], emit: Emitter) -> int:
        core = self.core

        async def save(item: Item) -> str | None:
            path = core.registry.save_output(item.text, item.name or "tool", ctx, suffix=".folded.txt")
            return str(path) if path else None

        meta = CallMeta(owner_id=OWNER_ID, project_id=ctx.project_id, task_id=ctx.task_id, run_id=ctx.run_id, step="compaction", role="compactor", interface=ctx.interface, purpose=Purpose.SUMMARIZATION, trace_id=ctx.trace_id)
        result = await core.context.compact(items, tokens=used, window=budget, pinned=pinned, gateway=core.gateway, meta=meta, save=save)
        emit("compaction", result.tombstone, SYSTEM_ACTOR)
        emit("decision", {"kind": "compaction", "point": "D9", "decider": CODE, "action": result.stage, **result.to_dict()}, SYSTEM_ACTOR)
        core.bus.publish(transient(session.id, run_id=ctx.run_id, actor=SYSTEM_ACTOR, type_="compaction", payload=result.to_dict()))
        return result.after_tokens

    # --- вспомогательное ----------------------------------------------------------------------------------------
    def _emitter(self, session_id: str, run: Run, task: Any) -> Emitter:
        def emit(type_: str, payload: dict[str, Any], actor: Actor) -> Event:
            return self.core.events.append(type_, session_id, actor, payload, task_id=task.id if task else None, run_id=run.id, trace_id=run.trace_id)

        return emit

    def _delta(self, session_id: str, run_id: str, actor: Actor) -> Callable[[str], Awaitable[None]]:
        bus = self.core.bus

        async def on_delta(text: str) -> None:
            bus.publish(transient(session_id, run_id=run_id, actor=actor, type_="delta", payload={"text": text}))

        return on_delta

    def _drain(self, control: RunControl, emit: Emitter) -> None:
        while control.queue:
            text, actor = control.queue.pop(0)
            emit("message", {"kind": "human", "text": sanitize_untrusted(text), "steer": True}, actor)

    def _start_task(self, task: Any, agent: Actor, session_id: str) -> None:
        if task is None or task.status not in (TaskStatus.CREATED, TaskStatus.CLARIFIED, TaskStatus.PLANNED, TaskStatus.ASSIGNED):
            return
        try:
            self.core.tasks.start(task.id, agent, session_id=session_id)
        except (InvalidTransition, Chebubryator3000Error) as exc:
            log.info("Задача не взята в работу", task=task.id, error=str(exc))

    def _block_task(self, task: Any, agent: Actor, session_id: str, reason: str, message: str) -> None:
        """Жёсткий бюджет исчерпан: ход останавливается, задача переходит к человеку (FR-LLM-005, I-18)."""
        if task is None or task.hidden:
            return
        current = self.core.tasks.get(task.id) or task  # статус свежий: задача взята в работу уже после создания хода
        if current.status != TaskStatus.IN_PROGRESS:
            return
        try:
            self.core.tasks.transition(task.id, TaskStatus.BLOCKED, agent, session_id=session_id, reason=reason, detail={"message": message})
        except (InvalidTransition, Chebubryator3000Error):
            return
        try:
            self.core.notifications.notify("budget", f"Задача «{task.title}» остановлена: {message}. Нужен человек.", task_id=task.id)
        except Exception:  # noqa: BLE001 - уведомление не должно мешать остановке
            pass

    async def _resume_dangling(self, emit: Emitter, resumed: Run | None) -> None:
        """Продолжение после сбоя (FR-CORE-014): вызовы без результата не повторяются вслепую."""
        if resumed is None:
            return
        pending: dict[str, tuple[str, dict[str, Any]]] = {}
        for event in self.core.events.list(resumed.session_id):
            if event.run_id != resumed.id:
                continue
            if event.type == "tool_call":
                batch = event.payload.get("calls")
                calls = batch if isinstance(batch, list) else [{"id": event.payload.get("id"), "name": event.payload.get("name"), "args": event.payload.get("args")}]
                for call in calls:
                    pending[str(call.get("id"))] = (str(call.get("name")), dict(call.get("args") or {}))
            elif event.type == "tool_result":
                pending.pop(str(event.payload.get("id")), None)
        for call_id, (name, _args) in pending.items():
            emit("tool_result", {"id": call_id, "name": name, "ok": False, "text": "Прервано перезапуском ядра: результат неизвестен. Не считайте действие выполненным.", "trusted": True, "code": "run.interrupted"}, SYSTEM_ACTOR)
        if pending:
            listing = ", ".join(f"{name} {json.dumps(args, ensure_ascii=False)[:160]}" for name, args in pending.values())
            emit("message", {"kind": "notice", "text": f"Ход был прерван. Эти действия запускались, но их результат неизвестен: {listing}. Действия с побочными эффектами не повторяются вслепую: сверьтесь с состоянием файлов и при необходимости выполните заново."}, SYSTEM_ACTOR)


def rules_block(rules: list[Any]) -> str:
    from chebubryator3000.core.agent.support import rules_text

    return rules_text(rules)


def _args(call: Any) -> dict[str, Any]:
    try:
        parsed = call.parsed()
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _signature(call: Any) -> str:
    return f"{call.name}:{json.dumps(_args(call), sort_keys=True, ensure_ascii=False)[:400]}"


def _agency(decisions: list[dict[str, Any]]) -> dict[str, Any]:
    from chebubryator3000.core.decisions.registry import actual_agency

    return actual_agency(decisions)


def _add_usage(state: _State, usage: Any, model: str) -> None:
    data = usage.to_dict()
    for key in ("input_tokens", "output_tokens", "cache_read", "cache_write", "reasoning"):
        state.usage[key] = state.usage.get(key, 0) + int(data.get(key) or 0)
    state.usage["cost"] = round(state.usage.get("cost", 0.0) + float(data.get("cost") or 0.0), 6)
    state.usage["model_calls"] = state.usage.get("model_calls", 0) + 1
    state.usage["model"] = model


def _depth(runs: RunService, run_id: str | None) -> int:
    depth = 0
    seen: set[str] = set()
    while run_id and run_id not in seen and depth < 16:
        seen.add(run_id)
        run = runs.get(run_id)
        if run is None or not run.parent_run_id:
            break
        depth += 1
        run_id = run.parent_run_id
    return depth


__all__ = ["AgentLoop"]
