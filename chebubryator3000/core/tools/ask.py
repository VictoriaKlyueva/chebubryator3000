"""Инструменты человека и плана: «Вопрос пользователю» (FR-CORE-011) и «План/шаги» (FR-CORE-012)."""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.interactions import Question
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.tools.base import Tool, ToolContext, ToolResult

log = get_logger("tools.hitl")

ASK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "questions": {
            "type": "array",
            "minItems": 1,
            "maxItems": 4,
            "items": {
                "type": "object",
                "properties": {
                    "header": {"type": "string", "description": "Короткий заголовок (до 12 символов)"},
                    "question": {"type": "string"},
                    "options": {"type": "array", "minItems": 2, "maxItems": 4, "items": {"type": "string"}},
                    "free_text": {"type": "boolean"},
                    "default": {"type": "string", "description": "Ответ по умолчанию при таймауте"},
                },
                "required": ["header", "question"],
                "additionalProperties": False,
            },
        },
        "timeout": {"type": "number", "description": "Секунд ожидания ответа (по умолчанию 300)"},
    },
    "required": ["questions"],
    "additionalProperties": False,
}


class AskUser(Tool):
    name = "ask_user"
    description = (
        "Задать человеку 1–4 вопроса с вариантами (2–4) и/или свободным ответом. Ход ждёт ответа из любого интерфейса;"
        " по таймауту подставляется default."
    )
    parameters = ASK_SCHEMA
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW
    timeout_s = 4000.0

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            questions = [Question.from_dict(q) for q in args["questions"]]
            for question in questions:
                question.validate()
        except ValueError as exc:
            return ToolResult.failure(str(exc), next_step="Исправьте вопросы: 1–4 вопроса, по 2–4 варианта или free_text=true", code="tool.invalid-args")
        interactions = getattr(ctx.services, "interactions", None) if ctx.services is not None else None
        if interactions is None:
            return ToolResult.failure("Взаимодействие с человеком недоступно", next_step="Действуйте по умолчанию и сообщите о допущении", code="interaction.unavailable")
        timeout_s = float(args.get("timeout") or 0) or None
        try:
            answers = await interactions.ask_question(ctx.session_id, questions=questions, run_id=ctx.run_id, task_id=ctx.task_id, actor=ctx.actor, interface=ctx.interface, timeout_s=timeout_s)
        except Chebubryator3000Error as exc:
            return ToolResult.failure(str(exc), code=exc.code)
        text = "\n".join(f"{a.get('header', '')}: {a.get('text') or '—'}" for a in answers)
        if any(not a.get("text") for a in answers):
            text += "\n(на часть вопросов ответа не было — действуйте по умолчанию)"
        return ToolResult.success(text, data={"answers": answers})


PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "step": {"type": "string"},
                    "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
                },
                "required": ["step", "status"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["steps"],
    "additionalProperties": False,
}


class Plan(Tool):
    name = "plan"
    description = "Показать человеку план: список шагов, ровно один из которых «в работе». План виден во всех интерфейсах и сохраняется при сжатии контекста."

    parameters = PLAN_SCHEMA
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        steps = args.get("steps") or []
        active = [s for s in steps if s.get("status") == "in_progress"]
        if len(active) > 1:
            return ToolResult.failure("В плане может быть только один шаг «в работе»", next_step="Оставьте один in_progress, остальные — pending", code="tool.invalid-args")
        events = getattr(ctx.services, "events", None) if ctx.services is not None else None
        if events is not None:
            events.append(
                "plan",
                ctx.session_id,
                ctx.actor,
                {"kind": "updated", "steps": steps},
                task_id=ctx.task_id,
                run_id=ctx.run_id,
                trace_id=ctx.trace_id,
            )
        marks = {"completed": "x", "in_progress": ">", "pending": " "}
        text = "\n".join(f"[{marks.get(s.get('status', 'pending'), ' ')}] {s['step']}" for s in steps) or "(пустой план)"
        return ToolResult.success(f"План обновлён ({len(steps)} шагов)\n{text}", data={"steps": steps})
