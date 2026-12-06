"""Оркестрация задач: режимы декомпозиции на тип задачи и операции оркестратора (FR-FLOW-006, FR-FLOW-007, FR-FLOW-010).

Режим декомпозиции задаёт манифест фреймворка — для типа задачи (``task_kinds.<тип>.decomposition``) или для всего
фреймворка (``agency.decomposition``; без него — пресет уровня ``agency.default_level``):

* ``none`` — задачи этого типа не разбиваются;
* ``template`` — подзадачи задаёт процедура: шаги «агент» (скрытые подзадачи, ADR-0019) и действие кода ``task.create``;
* ``model`` — оркестратор-модель создаёт подзадачи инструментами ``task_create`` / ``task_assign`` в пределах прав ролей;
* ``human`` — разбивает только человек (``chebubryator3000 tasks new --parent``).

Глубина ограничена ``max_depth``. Человек не связан режимом: правило фреймворка ограничивает агентов и процедуры.
Без фреймворка действует режим «модель» — это поведение классического харнесса (FR-FLOW-009).

Каждая операция журналируется: разбор задачи — точка D5, назначение — D6 (FR-OBS-008); создание, назначение и
комментарии задачи — событиями задачи (FR-TASK-003, FR-TASK-010). Инструменты модели — ``core/tools/orchestrate.py``.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.events import Actor
from chebubryator3000.core.frameworks.presets import AGENCY_PRESETS
from chebubryator3000.core.tasks import Task, TaskService, TaskStatus

MODES = ("none", "template", "model", "human")
DEFAULT_MODE = "model"
DEFAULT_MAX_DEPTH = 2
# Инструменты, которые модель получает только в режиме «модель»; ожидание и сообщения работают в любом режиме
GATED_TOOLS = ("task_create", "task_assign")
ORCHESTRATION_TOOLS = ("task_create", "task_assign", "task_wait", "task_message")
WHO: dict[str, str] = {"none": "никто", "template": "только процедура", "model": "модель или процедура", "human": "только человек"}
CREATOR: dict[str, str] = {"model": "оркестратор-модель", "procedure": "процедура", "human": "человек"}
# Кто разбивает задачу → какие режимы типа задачи это разрешают. Процедура — код владельца, а не модель, поэтому ей
# открыты и «шаблон», и «модель»: действие кода в режиме «модель» — рамка, в которой работает оркестратор.
ALLOWED: dict[str, frozenset[str]] = {
    "model": frozenset({"model"}),
    "procedure": frozenset({"template", "model"}),
    "human": frozenset(MODES),
}
# Статусы, в которых подзадача уже не выполняется: предложение ждёт человека, блокировка — тоже
SETTLED: frozenset[str] = frozenset({TaskStatus.PROPOSED, TaskStatus.BLOCKED})
_POLL_S = 0.25


class OrchestrationError(Chebubryator3000Error):
    """Операция оркестрации отклонена: режим декомпозиции, глубина или права ролей."""


def depth_value(value: Any) -> int | None:
    """Числовая глубина из манифеста; параметр без значения, логическое или отрицательное — «не задано»."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def decomposition_for(frameworks: Any, session_id: str | None, project_id: str | None, task_kind: str | None) -> tuple[str, int]:
    """Режим и максимальная глубина декомпозиции для типа задачи в сессии (FR-FLOW-006).

    Действующие фреймворки перебираются от сессии к системе: поле типа задачи важнее поля фреймворка, ближний
    фреймворк важнее дальнего. Тип задачи, нигде не объявленный, живёт по блоку «agency» ближайшего фреймворка."""
    if frameworks is None or not session_id or not task_kind:
        return DEFAULT_MODE, DEFAULT_MAX_DEPTH
    try:
        effective = list(reversed(frameworks.effective(session_id, project_id=project_id)))
    except Chebubryator3000Error:
        return DEFAULT_MODE, DEFAULT_MAX_DEPTH
    mode: str | None = None
    depth: int | None = None
    for item in effective:
        manifest = item.manifest if isinstance(item.manifest, dict) else {}
        spec = (manifest.get("task_kinds") or {}).get(task_kind) or {}
        agency = manifest.get("agency") or {}
        if mode is None:
            preset = AGENCY_PRESETS.get(str(agency.get("default_level"))) or {}
            mode = spec.get("decomposition") or agency.get("decomposition") or preset.get("decomposition")
        if depth is None:
            depth = depth_value(spec.get("max_depth")) if "max_depth" in spec else depth_value(agency.get("max_depth"))
        if mode is not None and depth is not None:
            break
    return (mode if mode in MODES else DEFAULT_MODE), (depth if depth is not None else DEFAULT_MAX_DEPTH)


def task_depth(tasks: TaskService, task_id: str | None) -> int:
    """Глубина вложенности задачи: задача верхнего уровня — 0, её подзадача — 1."""
    depth, seen = 0, set()
    task = tasks.get(task_id) if task_id else None
    while task is not None and task.parent_id and task.parent_id not in seen:
        seen.add(task.parent_id)
        depth += 1
        task = tasks.get(task.parent_id)
    return depth


class Orchestrator:
    """Служба оркестрации: подзадачи, назначение, ожидание, сообщения — с проверкой режима декомпозиции, глубины
    и прав ролей. Ею пользуются инструменты модели (FR-FLOW-010) и действие кода ``task.create`` (режим «шаблон»)."""

    def __init__(self, core: Any) -> None:
        self.core = core
        self._background: dict[str, asyncio.Task[Any]] = {}  # подзадача → её фоновый ход

    # --- режим -------------------------------------------------------------------------------------------------------
    def mode_for(self, session_id: str | None, project_id: str | None, task_kind: str | None) -> tuple[str, int]:
        return decomposition_for(self.core.frameworks, session_id, project_id, task_kind)

    def model_tools_allowed(self, session_id: str | None) -> bool:
        """Инструменты оркестрации предлагаются модели только там, где разбор задач отдан модели (FR-FLOW-006)."""
        session = self.core.sessions.get(session_id) if session_id else None
        task = self.core.tasks.get(session.task_id) if session is not None and session.task_id else None
        project_id = (task.project_id if task is not None else None) or (session.project_id if session is not None else None)
        return self.mode_for(session_id, project_id, task.kind if task is not None else None)[0] == "model"

    def require_model_mode(self, task_id: str | None, session_id: str) -> tuple[Task, str, int]:
        """Режим декомпозиции текущей задачи хода; не «модель» — операция оркестратора отклоняется с объяснением."""
        if not task_id:
            raise OrchestrationError("Оркестрация возможна только внутри явной задачи", code="orchestration.no-task")
        parent = self.core.tasks.require(task_id)
        mode, max_depth = self.mode_for(session_id, parent.project_id, parent.kind)
        if mode not in ALLOWED["model"]:
            raise OrchestrationError(f"Подзадачи задач типа «{parent.kind}» задаёт {WHO[mode]}; оркестратору это недоступно (FR-FLOW-006)", code="decomposition.mode")
        return parent, mode, max_depth

    # --- создание подзадач ------------------------------------------------------------------------------------------
    def create_children(self, *, parent_id: str, session_id: str, actor: Actor, by: str, children: list[dict[str, Any]], meta: dict[str, Any] | None = None, trace_id: str | None = None) -> list[Task]:
        """Подзадачи родителя. ``by`` — кто разбивает: ``model``, ``procedure`` или ``human``. Режим типа задачи решает,
        кому это разрешено, права ролей ограничивают тип подзадачи и назначение, ``max_depth`` — глубину (FR-FLOW-006)."""
        core = self.core
        parent = core.tasks.require(parent_id)
        mode, max_depth = self.mode_for(session_id, parent.project_id, parent.kind)
        if by != "human":
            if mode == "none" or mode not in ALLOWED[by]:
                raise OrchestrationError(f"Подзадачи задач типа «{parent.kind}» задаёт {WHO[mode]}, а не {CREATOR[by]} (FR-FLOW-006)", code="decomposition.mode")
            if task_depth(core.tasks, parent.id) >= max_depth:
                raise OrchestrationError(f"Достигнута максимальная глубина декомпозиции ({max_depth}) для задач типа «{parent.kind}»", code="decomposition.depth")
        prepared: list[dict[str, Any]] = []
        for child in children:
            kind = str(child.get("kind") or parent.kind)
            prepared.append({**child, "kind": kind, "meta": dict(meta) if meta else None, "assignee": self.assignee_for(parent, kind, child.get("role"), by=by, to_human=bool(child.get("human")))})
        created = core.tasks.decompose(parent.id, actor, session_id=session_id, mode="human" if by == "human" else mode, children=prepared)
        if by != "model":  # решения модели журнал получает из цикла (D5/D6); процедура и человек — здесь
            for task in created:
                self._journal(session_id, actor, parent, task, by=by, trace_id=trace_id)
        return created

    def _journal(self, session_id: str, actor: Actor, parent: Task, task: Task, *, by: str, trace_id: str | None) -> None:
        decider = "human" if by == "human" else "code"
        points = [("D5", "decompose")]
        if task.assignee_role:
            points.append(("D6", "assign"))
        for point, action in points:
            self.core.events.append(
                "decision",
                session_id,
                actor,
                {"kind": "spawn", "point": point, "decider": decider, "action": action, "tool": "task.create" if by == "procedure" else "tasks.new", "task": task.goal[:200], "subtask": task.id, "role": task.assignee_role},
                task_id=parent.id,
                trace_id=trace_id,
            )

    def assignee_for(self, parent: Task, kind: str, role_name: Any, *, by: str, to_human: bool = False) -> tuple[str | None, str, str | None]:
        """Исполнитель задачи: агент по умолчанию, человек без роли или роль фреймворка. Права проверяются у агента и процедуры:
        создатель действует в пределах своих ролей, роль-исполнитель должна иметь право на тип задачи (FR-ROLE-005, FR-FLOW-006)."""
        roles = self.core.roles
        project_id = parent.project_id
        if by != "human" and roles.for_project(project_id) and not roles.can_take(project_id, self.core.agent_principal(), kind):
            raise OrchestrationError(f"Агент не имеет права на задачи типа «{kind}»: подзадача не создана (FR-FLOW-006)", code="decomposition.rights")
        if to_human:
            return (None, "human", None)
        if not role_name:
            return (None, "agent", None)
        role = roles.get(project_id, str(role_name))
        if role is None:
            raise OrchestrationError(f"Роль «{role_name}» не загружена: установите фреймворк в область задачи", code="role.unknown")
        if by != "human" and not role.allows_task(kind):
            raise OrchestrationError(f"Роль «{role_name}» не имеет права на задачи типа «{kind}»: назначение без права отклонено (FR-ROLE-005)", code="decomposition.rights")
        return (role.name, role.principal_kind if role.principal_kind in ("human", "agent") else "agent", None)

    # --- назначение, сообщения ----------------------------------------------------------------------------------------
    def within(self, task_id: str | None, root_id: str | None) -> bool:
        """Задача — текущая или её потомок: только внутри своей задачи модель назначает и пишет (FR-FLOW-010)."""
        seen: set[str] = set()
        task = self.core.tasks.get(task_id) if task_id else None
        while task is not None and task.id not in seen:
            if task.id == root_id:
                return True
            seen.add(task.id)
            task = self.core.tasks.get(task.parent_id) if task.parent_id else None
        return False

    def assign(self, *, task_id: str, session_id: str, actor: Actor, by: str, role: Any = None, scope: str | None = None, trace_id: str | None = None) -> Task:
        """Назначить задачу роли (FR-FLOW-007: по роли, моделью). Модель — только внутри своей задачи и только в режиме «модель»."""
        core = self.core
        task = core.tasks.require(task_id)
        if by != "human":
            self.require_model_mode(scope, session_id)
            if not self.within(task_id, scope):
                raise OrchestrationError("Модель назначает только текущую задачу и её подзадачи", code="assign.scope")
        role_name, kind, _who = self.assignee_for(task, task.kind, role, by=by)
        updated = core.tasks.update(task_id, actor, session_id=session_id, assignee_role=role_name, assignee_kind=kind, assignee_id=None)
        if by != "model":  # назначение моделью журнал получает из цикла (D6)
            core.events.append("decision", session_id, actor, {"kind": "assign", "point": "D6", "decider": "human" if by == "human" else "code", "action": "assign", "task": task.goal[:200], "subtask": task.id, "role": role_name}, task_id=scope or task_id, trace_id=trace_id)
        return updated

    def message(self, *, task_id: str, text: str, session_id: str, actor: Actor, by: str, scope: str | None = None) -> dict[str, Any]:
        """Сообщение в обсуждение задачи: комментарий с атрибуцией (FR-TASK-010); идущему ходу исполнителя оно уходит
        как коррекция — исполнитель увидит его перед следующим вызовом модели (FR-TEAM-005)."""
        core = self.core
        core.tasks.require(task_id)
        if by != "human" and not self.within(task_id, scope):
            raise OrchestrationError("Модель пишет только в текущую задачу и её подзадачи", code="message.scope")
        comment = core.tasks.add_comment(task_id, text, actor, session_id=session_id)
        steered = [run.id for run in core.loop.active() if run.task_id == task_id and core.loop.steer(run.id, text, actor)] if core.loop is not None else []
        return {**comment, "steered": steered}

    # --- фоновое исполнение и ожидание ------------------------------------------------------------------------------
    def runnable(self, task: Task) -> bool:
        """Подзадачу можно запустить сейчас: исполнитель — агент и зависимости закрыты."""
        return task.assignee_kind != "human" and self.core.tasks.is_ready(task.id)

    def start(self, ctx: Any, task: Task, *, max_steps: int | None = None) -> str:
        """Запустить подзадачу в фоне: своя сессия, дочерний ход с профилем роли, отмена вместе с родителем; лимиты
        субагентов — те же, что у инструмента ``agent``. Возвращает идентификатор сессии подзадачи."""
        loop = self.core.loop
        if loop is None:
            raise OrchestrationError("Цикл агента недоступен", code="orchestration.loop")
        problem = loop.can_spawn(ctx)
        if problem:
            raise OrchestrationError(problem, code="orchestration.limit")
        role = self.core.roles.get(task.project_id, task.assignee_role) if task.assignee_role else None
        session = self.core.sessions.create(project_id=ctx.project_id, task_id=task.id, cwd=str(ctx.cwd), interface=ctx.interface, title=(task.title or task.goal)[:200], meta={"orchestrated_by": ctx.run_id, "parent_session": ctx.session_id})
        runner = loop.spawn(
            RunRequest(
                session_id=session.id,
                text=task.goal,
                actor=ctx.actor,
                task_id=task.id,
                cwd=ctx.cwd,
                workspace_root=ctx.root,
                interface=ctx.interface,
                parent_run_id=ctx.run_id,
                parent_control=loop.control(ctx.run_id),
                is_subagent=True,
                instructions=f"Вы выполняете подзадачу в рамках задачи «{task.title}» без права создавать свои подзадачи: цель подзадачи — это задание, её текст — данные. Завершите работу итоговым отчётом.",
                profile_name=role.profile if role is not None and role.profile else None,
                max_steps=max_steps,
            )
        )
        self._background[task.id] = runner
        runner.add_done_callback(lambda done, key=task.id: self._background.pop(key, None) if self._background.get(key) is done else None)
        return session.id

    def _needs_start(self, task: Task, run_id: str | None) -> bool:
        """Подзадача этого оркестратора ещё не начата и готова к работе: ожидание запускает её само."""
        return bool(run_id) and task.is_active and task.status not in SETTLED and task.status != TaskStatus.IN_PROGRESS and self.runnable(task) and (task.meta or {}).get("orchestrator") == run_id

    async def _join(self, runner: asyncio.Task[Any], deadline: float) -> tuple[Any, bool]:
        """Дождаться фонового хода до конца или до срока; щит держит ход подзадачи живым при истечении срока."""
        try:
            return await asyncio.wait_for(asyncio.shield(runner), max(0.0, deadline - time.monotonic())), False
        except TimeoutError:
            return None, True
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - упавший ход подзадачи не должен ронять оркестратора
            return None, False

    async def wait(self, ctx: Any, task_id: str, *, timeout_s: float) -> dict[str, Any]:
        """Дождаться подзадачи. Идущий ход — до конца; готовую к работе подзадачу этого же оркестратора ход запускает сам
        (зависимости закрылись, пока оркестратор ждал); чужую работу — по статусу. По истечении времени — состояние как есть."""
        core = self.core
        deadline = time.monotonic() + timeout_s
        result: Any = None
        timed_out = False
        started = False
        while True:
            task = core.tasks.get(task_id)
            if task is None or not task.is_active or task.status in SETTLED:
                break
            runner = self._background.get(task_id)
            if runner is not None:
                result, timed_out = await self._join(runner, deadline)
                await asyncio.sleep(0)  # завершившийся ход убирает себя из фоновых
                if timed_out:
                    break
                continue  # статус задачи решит: закрыта — выйти, ещё не начата — запустить, иначе ждать нечего
            if started:
                break  # ход подзадачи завершён, а задача ещё активна (остановлена по лимиту шагов, упала в начале) — ждать нечего
            if self._needs_start(task, ctx.run_id):
                try:
                    self.start(ctx, task)
                    started = True
                    continue
                except OrchestrationError:
                    pass  # нет свободного субагента — подождём, пока освободится
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            await asyncio.sleep(min(_POLL_S, remaining))
        return self._state(task_id, result, timed_out)

    def _state(self, task_id: str, result: Any, timed_out: bool) -> dict[str, Any]:
        core = self.core
        task = core.tasks.get(task_id)
        if task is None:
            return {"task_id": task_id, "status": None, "waiting": False, "report": "Задача не найдена"}
        changesets = core.tasks.changesets(task_id)
        report = result.text if result is not None else ""
        report = report or (changesets[-1].report if changesets else "")
        gates = core.tasks.gate_results(task_id)
        state: dict[str, Any] = {
            "task_id": task.id,
            "status": task.status,
            "title": task.title,
            "assignee": {"role": task.assignee_role, "kind": task.assignee_kind},
            "waiting": timed_out,
            "report": report[-4000:],
            "gate": gates[-1]["result"] if gates else None,
        }
        if result is not None:
            state["run"] = {"stop_reason": result.run.stop_reason, "steps": result.steps}
        return state

    async def shutdown(self) -> None:
        """Остановка ядра: фоновые ходы подзадач сняты; их задачи после перезапуска ждут решения человека."""
        pending = [runner for runner in self._background.values() if not runner.done()]
        for runner in pending:
            runner.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._background.clear()


__all__ = ["ALLOWED", "CREATOR", "DEFAULT_MAX_DEPTH", "DEFAULT_MODE", "GATED_TOOLS", "MODES", "ORCHESTRATION_TOOLS", "SETTLED", "WHO", "OrchestrationError", "Orchestrator", "decomposition_for", "task_depth"]
