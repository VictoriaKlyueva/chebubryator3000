"""Инструменты оркестрации для модели (FR-FLOW-010): создать подзадачи, назначить, дождаться, отправить сообщение.

Создание и назначение предлагаются только в режиме декомпозиции «модель» (FR-FLOW-006); каждая операция идёт через
службу оркестрации — режим, глубина и права ролей проверяются ядром, отказ возвращается модели с объяснением. Разбор
задачи и назначение — решения модели в точках D5/D6 (FR-OBS-008). Исполнитель подзадачи работает дочерним ходом:
своя сессия, отмена вместе с родителем, родителю возвращается только итог (FR-FLOW-015).
"""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.errors import NotFound
from chebubryator3000.core.orchestration import OrchestrationError
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.tools.base import CallAspects, Tool, ToolContext, ToolResult

MAX_WAIT_S = 3600.0

_SUBTASK: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["goal"],
    "properties": {
        "goal": {"type": "string", "minLength": 1, "maxLength": 4000, "description": "Цель подзадачи — самостоятельное задание исполнителю"},
        "title": {"type": "string", "maxLength": 200},
        "kind": {"type": "string", "maxLength": 64, "description": "Тип подзадачи из фреймворка проекта; по умолчанию — как у текущей задачи"},
        "role": {"type": "string", "maxLength": 64, "description": "Роль-исполнитель из фреймворка проекта; без роли — агент"},
        "blocked_by": {"type": "array", "items": {"type": "string", "maxLength": 64}, "description": "Задачи, которые должны быть выполнены раньше"},
    },
}


def _who(kind: str | None, role: str | None) -> str:
    """Исполнитель одним словом для ответа модели."""
    if kind == "human":
        return "человек" + (f" с ролью «{role}»" if role else "")
    return f"роль «{role}»" if role else "агент"


def _denied(exc: Exception) -> ToolResult:
    code = exc.code
    step = "Разбейте работу иначе: выполните часть сами или через инструмент agent" if code.startswith("decomposition") else "Укажите существующую задачу внутри текущей"
    return ToolResult.failure(str(exc), next_step=step, code=code)


class TaskCreateTool(Tool):
    """Подзадачи текущей задачи: создаёт служба оркестрации — с проверкой режима, глубины и прав ролей (FR-FLOW-006, FR-FLOW-010)."""

    name = "task_create"
    description = (
        "Разбить текущую задачу на подзадачи: цель, тип, роль-исполнитель, зависимости. С run=true (по умолчанию) каждая готовая"
        " к работе подзадача сразу выполняется в фоне отдельным агентом — дождитесь итога через task_wait. Зависимая подзадача"
        " стартует, когда выполнены её зависимости. Доступно, только если разбор задач этого типа отдан модели."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["subtasks"],
        "properties": {
            "subtasks": {"type": "array", "minItems": 1, "maxItems": 8, "items": _SUBTASK},
            "run": {"type": "boolean", "description": "Сразу выполнить подзадачи в фоне (по умолчанию true)"},
            "max_steps": {"type": "integer", "minimum": 1, "maximum": 200, "description": "Лимит шагов одного исполнения подзадачи"},
        },
    }
    risk_class = RiskClass.EXECUTE
    effect = Effect.ADDITIVE
    risk_level = RiskLevel.MEDIUM
    timeout_s = 60.0

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def matcher(self, args: dict[str, Any]) -> str:
        return self.name

    def action_for_hash(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"tool": self.name, "args": {"subtasks": args.get("subtasks"), "run": args.get("run", True)}}

    def aspects(self, args: dict[str, Any], ctx: ToolContext) -> CallAspects:
        """Только записать подзадачи — низкий риск; запустить исполнителей — как порождение субагента."""
        aspects = super().aspects(args, ctx)
        if not args.get("run", True):
            aspects.risk_level = RiskLevel.LOW
        return aspects

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        run = bool(args.get("run", True))
        max_steps = int(args["max_steps"]) if args.get("max_steps") else None
        try:
            created = self.orchestrator.create_children(parent_id=ctx.task_id, session_id=ctx.session_id, actor=ctx.actor, by="model", children=[dict(child) for child in args["subtasks"]], meta={"orchestrator": ctx.run_id}, trace_id=ctx.trace_id)
        except (OrchestrationError, NotFound) as exc:
            return _denied(exc)
        lines: list[str] = []
        started: list[str] = []
        for task in created:
            line = f"- {task.id} · {task.title} · {_who(task.assignee_kind, task.assignee_role)}"
            if run and self.orchestrator.runnable(task):
                try:
                    self.orchestrator.start(ctx, task, max_steps=max_steps)
                    started.append(task.id)
                    line += " · запущена в фоне"
                except OrchestrationError as exc:
                    line += f" · не запущена: {exc}"
            elif run:
                line += " · не запущена: исполнитель — человек или есть незакрытые зависимости"
            lines.append(line)
        head = f"Создано подзадач: {len(created)}; запущено в фоне: {len(started)}. Итог каждой — task_wait(идентификатор)."
        return ToolResult.success("\n".join([head, *lines]), data={"tasks": [task.id for task in created], "started": started})


class TaskAssignTool(Tool):
    """Назначение по роли — решение модели (D6), в пределах прав ролей (FR-FLOW-007, FR-ROLE-005, FR-FLOW-010)."""

    name = "task_assign"
    description = "Назначить текущую задачу или её подзадачу роли проекта: агент с этой ролью возьмёт её сам, человек получит уведомление. Без роли — вернуть агенту."
    parameters: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["task_id"],
        "properties": {"task_id": {"type": "string", "minLength": 1, "maxLength": 64}, "role": {"type": "string", "maxLength": 64, "description": "Имя роли из фреймворка проекта"}},
    }
    risk_class = RiskClass.WRITE
    effect = Effect.ADDITIVE
    risk_level = RiskLevel.LOW

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def matcher(self, args: dict[str, Any]) -> str:
        return self.name

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            task = self.orchestrator.assign(task_id=str(args["task_id"]), session_id=ctx.session_id, actor=ctx.actor, by="model", role=args.get("role") or None, scope=ctx.task_id, trace_id=ctx.trace_id)
        except (OrchestrationError, NotFound) as exc:
            return _denied(exc)
        return ToolResult.success(f"Задача {task.id} назначена: {_who(task.assignee_kind, task.assignee_role)}", data={"task": task.id, "role": task.assignee_role, "kind": task.assignee_kind})


class TaskWaitTool(Tool):
    """Ожидание подзадачи: итог дочернего хода и статус задачи; по истечении времени — состояние как есть."""

    name = "task_wait"
    description = "Дождаться подзадачи: статус, отчёт исполнителя и результат гейта. Ждёт до timeout_s секунд; если время вышло — возвращает текущее состояние."
    parameters: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["task_id"],
        "properties": {"task_id": {"type": "string", "minLength": 1, "maxLength": 64}, "timeout_s": {"type": "number", "minimum": 1, "maximum": MAX_WAIT_S, "description": "Сколько ждать (по умолчанию 600)"}},
    }
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW
    timeout_s = MAX_WAIT_S + 60.0

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def matcher(self, args: dict[str, Any]) -> str:
        return self.name

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        state = await self.orchestrator.wait(ctx, str(args["task_id"]), timeout_s=float(args.get("timeout_s") or 600))
        if state.get("status") is None:
            return ToolResult.failure(str(state.get("report") or "Задача не найдена"), next_step="Укажите идентификатор из результата task_create", code="task.unknown")
        assignee = state.get("assignee") or {}
        head = f"Задача {state['task_id']}: статус «{state['status']}» · исполнитель: {_who(assignee.get('kind'), assignee.get('role'))}"
        if state.get("waiting"):
            head += " · время ожидания истекло, работа продолжается"
        run = state.get("run")
        if run:
            head += f" · ход: {run['stop_reason']}, шагов {run['steps']}"
        lines = [head]
        if state.get("report"):
            lines.append("Отчёт исполнителя:\n" + str(state["report"]).strip())
        if state.get("gate") is not None:
            lines.append(f"Гейт: {'пройден' if state['gate'] == 'pass' else 'не пройден'}")
        return ToolResult.success("\n".join(lines), data=state)


class TaskMessageTool(Tool):
    """Сообщение в обсуждение задачи: комментарий с атрибуцией, идущему исполнителю — коррекция (FR-TASK-010, FR-TEAM-005)."""

    name = "task_message"
    description = "Отправить сообщение в обсуждение текущей задачи или её подзадачи: комментарий с вашим именем; идущему исполнителю он придёт как коррекция перед следующим шагом."
    parameters: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["task_id", "text"],
        "properties": {"task_id": {"type": "string", "minLength": 1, "maxLength": 64}, "text": {"type": "string", "minLength": 1, "maxLength": 4000}},
    }
    risk_class = RiskClass.WRITE
    effect = Effect.ADDITIVE
    risk_level = RiskLevel.LOW

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def matcher(self, args: dict[str, Any]) -> str:
        return self.name

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            comment = self.orchestrator.message(task_id=str(args["task_id"]), text=str(args["text"]), session_id=ctx.session_id, actor=ctx.actor, by="model", scope=ctx.task_id)
        except (OrchestrationError, NotFound) as exc:
            return _denied(exc)
        return ToolResult.success("Комментарий добавлен" + ("; исполнитель получит его перед следующим шагом" if comment["steered"] else ""), data={"comment": comment["id"], "steered": comment["steered"]})


def orchestration_tools(orchestrator: Any) -> list[Tool]:
    return [TaskCreateTool(orchestrator), TaskAssignTool(orchestrator), TaskWaitTool(orchestrator), TaskMessageTool(orchestrator)]


__all__ = ["TaskAssignTool", "TaskCreateTool", "TaskMessageTool", "TaskWaitTool", "orchestration_tools"]
