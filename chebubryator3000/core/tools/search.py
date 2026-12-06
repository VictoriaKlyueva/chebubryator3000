"""Поиск: glob по именам и grep по содержимому — собственные инструменты с лимитами вывода (FR-CORE-021):
не более N совпадений и число пропущенных. Учитывают ``.gitignore``, пропускают бинарные и огромные файлы.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from chebubryator3000.core.paths import secret_tier
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.tools.base import Tool, ToolContext, ToolResult, relative_to_root
from chebubryator3000.core.tools.gitignore import GitIgnore, _translate

MAX_FILE_BYTES = 2 * 1024 * 1024

GLOB_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "pattern": {"type": "string", "description": "Шаблон имени: '**/*.py', 'src/*.ts', 'config.?ml'"},
        "path": {"type": "string", "description": "Где искать (по умолчанию — рабочая область)"},
        "max_results": {"type": "integer", "description": "Не более N результатов (по умолчанию 100)"},
    },
    "required": ["pattern"],
    "additionalProperties": False,
}

GREP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "pattern": {"type": "string", "description": "Регулярное выражение Python (re)"},
        "path": {"type": "string", "description": "Где искать (файл, каталог; по умолчанию — рабочая область)"},
        "glob": {"type": "string", "description": "Шаблон файлов, например '*.py'"},
        "case_insensitive": {"type": "boolean"},
        "max_results": {"type": "integer", "description": "Не более N совпадений (по умолчанию 100)"},
        "context_lines": {"type": "integer", "description": "Строк контекста до и после (0–3)"},
    },
    "required": ["pattern"],
    "additionalProperties": False,
}


def _iter_files(base: Path, ctx: ToolContext, ignore: GitIgnore) -> list[Path]:
    """Файлы под ``base`` без игнорируемых каталогов, ``.git`` и секретов (I-17: секреты не попадают в контекст модели)."""
    out: list[Path] = []
    for path in sorted(base.rglob("*")):
        if any(part == ".git" for part in path.relative_to(base).parts):
            continue
        if ignore.is_ignored(path):
            continue
        if path.is_file():
            if secret_tier(path.name):
                continue
            out.append(path)
    return out


class Glob(Tool):
    name = "glob"
    description = "Найти файлы по шаблону имени ('**/*.py'). Учитывает .gitignore; результат ограничен max_results."
    parameters = GLOB_SCHEMA
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW
    untrusted_output = True
    untrusted_source = "file system"

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        pattern = str(args["pattern"])
        base = ctx.resolve(str(args.get("path") or "."))
        if not base.exists():
            return ToolResult.failure(f"Путь не найден: {args.get('path')}", next_step="Проверьте путь")
        limit = max(1, min(10_000, int(args.get("max_results") or 100)))
        regex = re.compile("(?:" + _translate(pattern) + ")$")
        if base.is_dir():
            files = await _to_thread(_iter_files, base, ctx, GitIgnore(ctx.root))
        else:
            files = [base]
        matches: list[str] = []
        skipped = 0
        search_root = base if base.is_dir() else base.parent
        for path in files:
            relative = relative_to_root(path, search_root).replace("\\", "/")
            if regex.search(relative):
                if len(matches) < limit:
                    matches.append(relative_to_root(path, ctx.root).replace("\\", "/"))
                else:
                    skipped += 1
        if not matches:
            return ToolResult.success(f"Ничего не найдено по шаблону {pattern} в {relative_to_root(base, ctx.root)}")
        note = f"\n[совпадений: {len(matches)}" + (f"; пропущено: {skipped} — сузьте шаблон]" if skipped else "]")
        return ToolResult.success("\n".join(sorted(matches)) + note, data={"count": len(matches), "skipped": skipped}, truncated=skipped > 0)


class Grep(Tool):
    name = "grep"
    description = (
        "Поиск по содержимому файлов (регулярное выражение). Возвращает path:строка: текст; при превышении max_results"
        " показывает число пропущенных совпадений."
    )
    parameters = GREP_SCHEMA
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW
    untrusted_output = True
    untrusted_source = "file system"

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            flags = re.IGNORECASE if args.get("case_insensitive") else 0
            regex = re.compile(str(args["pattern"]), flags)
        except re.error as exc:
            return ToolResult.failure(f"Неверное регулярное выражение: {exc}", next_step="Исправьте pattern (синтаксис Python re)", code="tool.bad-regex")
        base = ctx.resolve(str(args.get("path") or "."))
        if not base.exists():
            return ToolResult.failure(f"Путь не найден: {args.get('path')}", next_step="Проверьте путь или найдите его через glob")
        limit = max(1, min(10_000, int(args.get("max_results") or 100)))
        context = max(0, min(3, int(args.get("context_lines") or 0)))
        file_glob = re.compile("(?:" + _translate(str(args["glob"])) + ")$") if args.get("glob") else None
        if base.is_dir():
            files = await _to_thread(_iter_files, base, ctx, GitIgnore(ctx.root))
        else:
            files = [base]
        matches = await _to_thread(_grep_files, files, regex, limit, file_glob, ctx.root, context)
        if not matches.found:
            return ToolResult.success(f"Ничего не найдено по шаблону в {relative_to_root(base, ctx.root)}")
        note = f"\n[совпадений: {len(matches.found)}" + (f"; пропущено: {matches.skipped} — сузьте поиск]" if matches.skipped else "]")
        return ToolResult.success("\n".join(matches.found) + note, data={"count": len(matches.found), "skipped": matches.skipped}, truncated=matches.skipped > 0)


class _Matches:
    def __init__(self) -> None:
        self.found: list[str] = []
        self.skipped = 0


def _grep_files(files: list[Path], regex: re.Pattern[str], limit: int, file_glob: re.Pattern[str] | None, root: Path, context: int) -> _Matches:
    out = _Matches()
    for path in files:
        if file_glob is not None and not file_glob.search(path.name):
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:8192]:
            continue
        lines = data.decode("utf-8", errors="replace").split("\n")
        last_printed = -1
        for number, line in enumerate(lines, start=1):
            if not regex.search(line.rstrip("\r")):
                continue
            if len(out.found) >= limit:
                out.skipped += 1
                continue
            rel = relative_to_root(path, root)
            for offset in range(-context, context + 1):
                target = number + offset
                if offset and (target < 1 or target > len(lines) or target <= last_printed):
                    continue
                mark = ":" if offset == 0 else "-"
                out.found.append(f"{rel}{mark}{target}{mark}{lines[target - 1].rstrip(chr(13))[:400]}")
                last_printed = target
    return out


async def _to_thread(fn: Any, *args: Any) -> Any:
    import asyncio

    return await asyncio.to_thread(fn, *args)
