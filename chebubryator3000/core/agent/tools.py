"""Инструменты цикла: порождение субагентов (FR-CORE-010), поиск инструментов (FR-CORE-016, FR-EXT-007), файл прогресса
(FR-CORE-026) и инструмент задачи для модели (FR-FLOW-010). Все операции журналируются и проверяются правами."""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.context.handoff import ProgressFile, read_progress, write_progress
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.tools.base import Tool, ToolContext, ToolResult

AGENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "task": {"type": "string", "description": "Задание субагенту: цель, ограничения, что вернуть"},
        "instructions": {"type": "string", "description": "Роль и правила субагента (профиль)"},
        "profile": {"type": "string", "description": "Имя готового профиля агента — роль с ограничениями инструментов и прав"},
        "tools": {"type": "array", "items": {"type": "string"}, "description": "Ограничение инструментов (пусто — наследует)"},
        "max_steps": {"type": "integer", "description": "Лимит шагов субагента"},
        "title": {"type": "string"},
    },
    "required": ["task"],
    "additionalProperties": False,
}

SEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"query": {"type": "string", "description": "Что нужно сделать — по этим словам ищутся инструменты"}},
    "required": ["query"],
    "additionalProperties": False,
}

PROGRESS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "add": {"type": "array", "items": {"type": "string"}, "description": "Новые шаги (в конце списка)"},
        "start": {"type": "string", "description": "Шаг, который берёте в работу"},
        "note": {"type": "string", "description": "Заметка о текущем шаге"},
    },
    "additionalProperties": False,
}


class SubagentTool(Tool):
    """Порождение субагента: дочерний ход со своим контекстом; родителю возвращается только итоговый отчёт."""

    name = "agent"
    description = (
        "Породить субагента с отдельным контекстом для самостоятельной подзадачи. Родитель увидит только итоговый отчёт."
        " Лимиты глубины, числа и бюджета — у ядра; отмена родителем отменяет дочерний ход."
    )
    parameters = AGENT_SCHEMA
    risk_class = RiskClass.EXECUTE
    effect = Effect.ADDITIVE
    risk_level = RiskLevel.MEDIUM
    timeout_s = 3600.0

    def __init__(self, loop: Any) -> None:
        self.loop = loop

    def matcher(self, args: dict[str, Any]) -> str:
        return "agent"

    def action_for_hash(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"tool": self.name, "args": {"task": args.get("task")}}

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        problem = self.loop.can_spawn(ctx)
        if problem:
            return ToolResult.failure(problem, next_step="Выполните подзадачу сами или дождитесь окончания других субагентов", code="agent.limit")
        request = self.loop.subagent_request(ctx, task=str(args["task"]), instructions=str(args.get("instructions") or ""), tools=args.get("tools") or None, max_steps=args.get("max_steps"), title=str(args.get("title") or ""), profile=str(args.get("profile") or "") or None)
        result = await self.loop.run(request)
        report = result.text.strip() or f"(субагент завершился без текста: {result.run.stop_reason})"
        head = f"[Отчёт субагента {result.run.id}: шагов {result.steps}, стоп-причина {result.run.stop_reason}]\n"
        return ToolResult(ok=result.run.status == "completed", output=head + report, data={"run_id": result.run.id, "steps": result.steps, "stop_reason": result.run.stop_reason}, error=None if result.run.status == "completed" else {"code": "agent.failed", "message": f"Субагент остановлен: {result.run.stop_reason}", "next_step": None})


class ToolSearchTool(Tool):
    """Поиск инструментов при десятках схем: найденные схемы попадают в следующий запрос (отложенная загрузка)."""

    name = "tool_search"
    description = "Найти инструмент по описанию задачи, если нужного нет в списке: вернутся имена и описания, схемы подключатся."
    parameters = SEARCH_SCHEMA
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW

    def __init__(self, registry: Any) -> None:
        self.registry = registry

    def matcher(self, args: dict[str, Any]) -> str:
        return "tool_search"

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        hits = self.registry.search(str(args["query"]), limit=8)
        if not hits:
            return ToolResult.failure("Инструменты не найдены", next_step="Переформулируйте запрос или используйте базовые инструменты", code="tool.not-found")
        lines = [f"- {hit['name']}: {hit['description']}" for hit in hits]
        return ToolResult.success("Найдены инструменты (схемы подключены):\n" + "\n".join(lines), data={"activated": [hit["name"] for hit in hits]})


class ProgressTool(Tool):
    """Файл прогресса: агент ведёт список шагов; «пройдено» ставит только проверка или человек."""

    name = "progress"
    description = (
        "Вести файл прогресса долгной задачи: добавить шаги, взять шаг в работу. Пометить шаг «пройдено» нельзя — это делает"
        " только проверка (гейт) или человек. Файл переживает сжатие контекста."
    )
    parameters = PROGRESS_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.ADDITIVE
    risk_level = RiskLevel.LOW

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        loop = getattr(ctx.services, "loop", None) if ctx.services is not None else None
        if loop is None or not ctx.task_id:
            return ToolResult.failure("Файл прогресса ведётся только внутри явной задачи", next_step="Работайте без файла прогресса", code="progress.no-task")
        directory = loop.progress_dir(ctx)
        progress = read_progress(directory, ctx.task_id) or ProgressFile(ctx.task_id)
        changed = False
        for text in args.get("add") or []:
            progress.add(str(text))
            changed = True
        if args.get("start"):
            index = next((i for i, step in enumerate(progress.steps) if step.text == str(args["start"]) and step.status != "done"), None)
            if index is None:
                return ToolResult.failure(f"Шаг «{args['start']}» не найден в файле прогресса", next_step="Сначала добавьте шаг через add", code="progress.unknown-step")
            progress.start(index)
            changed = True
        if changed:
            write_progress(directory, progress)
        nxt = progress.next_step()
        head = f"Прогресс сохранён: {len(progress)} шагов; следующий: {progress.steps[nxt].text if nxt is not None else 'все пройдены'}"
        return ToolResult.success(head + "\n" + progress.render().rstrip(), data={"steps": len(progress), "next": nxt})


__all__ = ["ProgressTool", "SubagentTool", "ToolSearchTool"]
