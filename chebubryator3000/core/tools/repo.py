"""Инструменты карты репозитория (FR-CORE-024): навигация по коду через символы и ссылки, без embeddings.
Вывод — содержимое файлов проекта, поэтому недоверенный (FR-CTX-008)."""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.repo_map import build_map
from chebubryator3000.core.tools.base import Tool, ToolContext, ToolResult

QUERY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Подстрока имени символа (пусто — самые используемые)"},
        "kind": {"type": "string", "description": "Только этот вид: function, method, class, enum, type, macro"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
    },
    "additionalProperties": False,
}
PATH_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"path": {"type": "string", "description": "Файл проекта"}}, "required": ["path"], "additionalProperties": False}
NAME_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"name": {"type": "string", "description": "Имя символа (для метода — имя без класса)"}}, "required": ["name"], "additionalProperties": False}
LIMIT = 40


def _rows(rows: list[dict[str, Any]]) -> str:
    lines = [f"{row['refs']:>4}  {row['kind']:<8} {row['qualified']} — {row['path']}:{row['line']}" + (f"  {row['doc']}" if row.get("doc") else "") for row in rows]
    return "\n".join(lines) if lines else "Ничего не найдено."


class RepoMapTool(Tool):
    name = "repo_map"
    description = "Карта репозитория: символы (функции, классы, методы) с местом определения, ранжированные по числу файлов, которые их используют. Навигация по коду без чтения всех файлов."
    parameters = QUERY_SCHEMA
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW
    deferred = True
    untrusted_output = True
    untrusted_source = "repo"

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        repo = build_map(ctx.root)
        rows = repo.find(str(args.get("query") or ""), limit=int(args.get("limit") or LIMIT), kind=str(args.get("kind") or ""))
        head = f"{repo.files} файлов, {len(repo.symbols)} символов; refs — скольким файлам нужен символ."
        return ToolResult.success("\n".join([head, _rows(rows)]), data={"symbols": rows, **repo.to_dict()})


class RepoOutline(Tool):
    name = "repo_outline"
    description = "Структура одного файла проекта: что в нём определено, построчно (классы, методы, функции)."
    parameters = PATH_SCHEMA
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW
    deferred = True
    untrusted_output = True
    untrusted_source = "repo"

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        repo = build_map(ctx.root)
        symbols = repo.outline(str(args["path"]))
        lines = [f"{'    ' if symbol.parent else ''}{symbol.line:>5}  {symbol.kind:<8} {symbol.name}" + (f"  ({symbol.end_line - symbol.line + 1} стр.)" if symbol.end_line > symbol.line else "") for symbol in symbols]
        return ToolResult.success("\n".join(lines) or "В файле нет определений (или язык без грамматики).", data={"symbols": [symbol.to_dict() for symbol in symbols]})


class RepoCallers(Tool):
    name = "repo_callers"
    description = "Кто использует символ: где он определён (все места) и в каких файлах употреблено его имя."
    parameters = NAME_SCHEMA
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW
    deferred = True
    untrusted_output = True
    untrusted_source = "repo"

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        repo = build_map(ctx.root)
        found = repo.callers(str(args["name"]))
        if not found["definitions"]:
            return ToolResult.failure(f"Символ «{args['name']}» в проекте не определён", next_step="Поищите подстрокой через repo_map", code="repo.unknown")
        lines = [f"{symbol['kind']:<8} {symbol['qualified']} — {symbol['path']}:{symbol['line']}" for symbol in found["definitions"]]
        lines.append("Употреблено в: " + (", ".join(found["referenced_in"]) if found["referenced_in"] else "ничем вне определений"))
        return ToolResult.success("\n".join(lines), data=found)


def repo_tools() -> tuple[Tool, ...]:
    return (RepoMapTool(), RepoOutline(), RepoCallers())


__all__ = ["RepoCallers", "RepoMapTool", "RepoOutline", "repo_tools"]
