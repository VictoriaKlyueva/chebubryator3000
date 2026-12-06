"""Инструменты памяти для агента (FR-MEM-004): сохранить, найти, прочитать, обновить, забыть.

Каждая операция журналируется службой памяти; доступ ограничен пространствами (личное, проект, задача) и правами:
агент правит и забывает только свои записи. Секреты в память не попадают.
"""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.gateway.types import CallMeta, Purpose
from chebubryator3000.core.memory import NAMESPACES, PERSONAL, TYPES, TYPE_TITLES, MemoryHit, MemoryRecord, MemoryScope, MemoryService
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.tools.base import Tool, ToolContext, ToolResult

TYPE_HELP = " | ".join(f"{name} — {title}" for name, title in TYPE_TITLES.items())
NAMESPACE_HELP = "personal — память владельца (видна везде) | project — память текущего проекта | task — память текущей задачи"

SAVE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "content": {"type": "string", "description": "Что запомнить: короткая самостоятельная запись без секретов"},
        "type": {"type": "string", "enum": list(TYPES), "description": TYPE_HELP},
        "namespace": {"type": "string", "enum": list(NAMESPACES), "description": NAMESPACE_HELP},
    },
    "required": ["content"],
    "additionalProperties": False,
}

SEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Что вспомнить — по смыслу и по словам"},
        "type": {"type": "string", "enum": list(TYPES), "description": "Фильтр по типу записи"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 10, "description": "Сколько записей вернуть (по умолчанию 5)"},
    },
    "required": ["query"],
    "additionalProperties": False,
}

READ_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"id": {"type": "string", "description": "Идентификатор записи (mem_…)"}}, "required": ["id"], "additionalProperties": False}

UPDATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "Идентификатор записи"},
        "content": {"type": "string", "description": "Новый текст записи"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1, "description": "Уверенность в записи"},
    },
    "required": ["id"],
    "additionalProperties": False,
}

FORGET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"id": {"type": "string", "description": "Идентификатор записи"}, "reason": {"type": "string", "description": "Почему запись больше не нужна"}},
    "required": ["id"],
    "additionalProperties": False,
}


def _memory(ctx: ToolContext) -> MemoryService | None:
    memory = getattr(ctx.services, "memory", None) if ctx.services is not None else None
    return memory if memory is not None and memory.enabled else None


def _meta(ctx: ToolContext) -> CallMeta:
    return CallMeta(project_id=ctx.project_id, task_id=ctx.task_id, run_id=ctx.run_id, step=ctx.step, role="memory", interface=ctx.interface, purpose=Purpose.EMBEDDING, trace_id=ctx.trace_id)


def _failure(exc: Chebubryator3000Error, next_step: str) -> ToolResult:
    return ToolResult.failure(str(exc), next_step=next_step, code=exc.code)


def _line(record: MemoryRecord, chars: int = 200) -> str:
    who = record.author.name or record.author.id
    return f"- {record.id} [{record.title}; {record.namespace}; автор: {who}; уверенность {record.confidence:g}]\n  {record.preview(chars)}"


def _hits(hits: list[MemoryHit]) -> str:
    lines = []
    for hit in hits:
        found = [f"по смыслу #{hit.vector_rank}" if hit.vector_rank else "", f"по словам #{hit.lexical_rank}" if hit.lexical_rank else ""]
        lines.append(_line(hit.record) + (f"\n  найдено: {', '.join(part for part in found if part)}" if any(found) else ""))
    return "\n".join(lines)


class MemorySave(Tool):
    name = "memory_save"
    description = (
        "Сохранить в долговременную память то, что должно пережить сессию: предпочтения и обратную связь владельца,"
        " факты о проекте, справку. Не сохраняйте секреты и одноразовые детали."
    )
    parameters = SAVE_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.ADDITIVE
    risk_level = RiskLevel.LOW

    def matcher(self, args: dict[str, Any]) -> str:
        return str(args.get("type") or "")

    def action_for_hash(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"tool": self.name, "args": {"type": args.get("type"), "namespace": args.get("namespace")}}

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        memory = _memory(ctx)
        if memory is None:
            return ToolResult.failure("Память выключена", next_step="Работайте без долговременной памяти", code="memory.disabled")
        try:
            record = await memory.save(
                str(args["content"]),
                actor=ctx.actor,
                type=str(args.get("type") or "feedback"),
                namespace=str(args.get("namespace") or PERSONAL),
                project_id=ctx.project_id,
                task_id=ctx.task_id,
                scope=MemoryScope.of(ctx),
                session_id=ctx.session_id,
                run_id=ctx.run_id,
                call_meta=_meta(ctx),
            )
        except Chebubryator3000Error as exc:
            return _failure(exc, "Скорректируйте запись и попробуйте снова")
        return ToolResult.success(f"Сохранено в память: {record.title}, пространство «{record.namespace}»\n{record.preview(300)}", data={"id": record.id, "namespace": record.namespace, "type": record.type})


class MemorySearch(Tool):
    name = "memory_search"
    description = "Найти записи в долговременной памяти по смыслу и по словам; можно отфильтровать по типу."
    parameters = SEARCH_SCHEMA
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW

    def matcher(self, args: dict[str, Any]) -> str:
        return "search"

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        memory = _memory(ctx)
        if memory is None:
            return ToolResult.failure("Память выключена", next_step="Работайте без долговременной памяти", code="memory.disabled")
        hits = await memory.search(str(args["query"]), scope=MemoryScope.of(ctx), limit=int(args.get("limit") or 5), types=(str(args["type"]),) if args.get("type") else None, meta=_meta(ctx))
        if not hits:
            return ToolResult.success("В памяти ничего не найдено", data={"hits": []})
        return ToolResult.success(f"Найдено записей: {len(hits)}\n{_hits(hits)}", data={"hits": [hit.to_dict() for hit in hits]})


class MemoryRead(Tool):
    name = "memory_read"
    description = "Прочитать запись памяти целиком по идентификатору."
    parameters = READ_SCHEMA
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW

    def matcher(self, args: dict[str, Any]) -> str:
        return "read"

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        memory = _memory(ctx)
        if memory is None:
            return ToolResult.failure("Память выключена", next_step="Работайте без долговременной памяти", code="memory.disabled")
        record = memory.get(str(args["id"]), scope=MemoryScope.of(ctx))
        if record is None:
            return ToolResult.failure(f"Запись {args['id']} не найдена", next_step="Найдите запись через memory_search", code="memory.not-found")
        links = f"\nСвязи: {', '.join(record.links)}" if record.links else ""
        return ToolResult.success(f"{record.title}; пространство «{record.namespace}»; автор: {record.author.name or record.author.id}; уверенность {record.confidence:g}\n{record.content}{links}", data=record.to_dict())


class MemoryUpdate(Tool):
    name = "memory_update"
    description = "Обновить текст или уверенность записи памяти. Агент меняет только свои записи."
    parameters = UPDATE_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.MODIFY
    risk_level = RiskLevel.MEDIUM

    def matcher(self, args: dict[str, Any]) -> str:
        return str(args.get("id") or "")

    def action_for_hash(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"tool": self.name, "args": {"id": args.get("id")}}

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        memory = _memory(ctx)
        if memory is None:
            return ToolResult.failure("Память выключена", next_step="Работайте без долговременной памяти", code="memory.disabled")
        try:
            record = await memory.update(str(args["id"]), actor=ctx.actor, content=args.get("content"), confidence=args.get("confidence"), session_id=ctx.session_id, run_id=ctx.run_id, call_meta=_meta(ctx))
        except Chebubryator3000Error as exc:
            return _failure(exc, "Попросите человека изменить эту запись")
        return ToolResult.success(f"Запись обновлена: {record.preview(300)}", data={"id": record.id, "updated_at": record.updated_at})


class MemoryForget(Tool):
    name = "memory_forget"
    description = "Забыть запись памяти: она перестаёт попадать в контекст и поиск. Требует подтверждения человека."
    parameters = FORGET_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.MODIFY  # запись гаснет, но остаётся в журнале владельца; вернуть её может только человек
    risk_level = RiskLevel.HIGH

    def matcher(self, args: dict[str, Any]) -> str:
        return str(args.get("id") or "")

    def action_for_hash(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"tool": self.name, "args": {"id": args.get("id")}}

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        memory = _memory(ctx)
        if memory is None:
            return ToolResult.failure("Память выключена", next_step="Работайте без долговременной памяти", code="memory.disabled")
        try:
            record = memory.forget(str(args["id"]), actor=ctx.actor, session_id=ctx.session_id, run_id=ctx.run_id, reason=str(args.get("reason") or ""))
        except Chebubryator3000Error as exc:
            return _failure(exc, "Попросите человека удалить эту запись")
        return ToolResult.success(f"Запись забыта: {record.preview(120)}", data={"id": record.id, "active": False})


MEMORY_TOOLS: tuple[Tool, ...] = (MemorySave(), MemorySearch(), MemoryRead(), MemoryUpdate(), MemoryForget())

__all__ = ["MEMORY_TOOLS", "MemoryForget", "MemoryRead", "MemorySave", "MemorySearch", "MemoryUpdate"]
