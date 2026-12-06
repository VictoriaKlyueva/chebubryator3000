"""Иерархическое чтение структуры каталога: дерево с глубиной, лимитом записей, размерами, учётом ``.gitignore`` и
ленивым раскрытием подкаталогов (FR-CORE-020): в репозитории с 10⁴ файлов первый вызов возвращает верхний уровень,
подкаталог раскрывается отдельным вызовом.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.tools.base import Tool, ToolContext, ToolResult, relative_to_root
from chebubryator3000.core.tools.gitignore import GitIgnore

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Каталог (по умолчанию — корень рабочей области)"},
        "depth": {"type": "integer", "description": "Глубина раскрытия (1–6, по умолчанию 2)"},
        "max_entries": {"type": "integer", "description": "Не более N записей в ответе (по умолчанию 200)"},
        "show_sizes": {"type": "boolean", "description": "Показывать размер файлов (по умолчанию false)"},
    },
    "additionalProperties": False,
}


class FsTree(Tool):
    name = "fs_tree"
    description = (
        "Дерево каталога: каталоги и файлы до заданной глубины, с учётом .gitignore. Если записей больше лимита,"
        " подкаталог помечается как раскрываемый — вызовите fs_tree с его path."
    )
    parameters = SCHEMA
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW
    untrusted_output = True
    untrusted_source = "file system"

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        base = ctx.resolve(str(args.get("path") or "."))
        if not base.exists():
            return ToolResult.failure(f"Каталог не найден: {args.get('path')}", next_step="Проверьте путь или вызовите fs_tree без аргументов")
        if not base.is_dir():
            return ToolResult.failure(f"{args.get('path')} — файл", next_step="fs_tree раскрывает каталоги; для файла — fs_read", code="tool.not-directory")
        depth = max(1, min(6, int(args.get("depth") or 2)))
        max_entries = max(1, min(5000, int(args.get("max_entries") or 200)))
        show_sizes = bool(args.get("show_sizes"))
        ignore = GitIgnore(ctx.root)
        lines: list[str] = [f"[{relative_to_root(base, ctx.root) or '.'}]"]
        shown = 0
        skipped = 0

        def walk(directory: Path, prefix: str, level: int) -> bool:
            """True — записи исчерпаны лимитом, дальше не идём."""
            nonlocal shown, skipped
            try:
                entries = [e for e in directory.iterdir() if e.name != ".git"]
            except OSError as exc:
                lines.append(f"{prefix}[нет доступа: {exc.strerror or exc}]")
                return False
            dirs = sorted((e for e in entries if e.is_dir()), key=lambda p: p.name.lower())
            files = sorted((e for e in entries if not e.is_dir()), key=lambda p: p.name.lower())
            entries = dirs + files
            index = 0
            while index < len(entries):
                entry = entries[index]
                last = index == len(entries) - 1
                branch = "└── " if last else "├── "
                if shown >= max_entries:
                    lines.append(f"{prefix}└── … ещё записей: {len(entries) - index} (увеличьте max_entries или раскройте {relative_to_root(directory, ctx.root)})")
                    skipped += len(entries) - index
                    return True
                if ignore.is_ignored(entry):
                    index += 1
                    continue
                label = entry.name + ("/" if entry.is_dir() else "")
                if show_sizes and entry.is_file():
                    try:
                        label += f"  ({entry.stat().st_size} Б)"
                    except OSError:
                        pass
                lines.append(f"{prefix}{branch}{label}")
                shown += 1
                if entry.is_dir():
                    if level < depth:
                        if walk(entry, prefix + ("    " if last else "│   "), level + 1):
                            return True
                    else:
                        try:
                            inside = sum(1 for _ in entry.iterdir())
                        except OSError:
                            inside = 0
                        if inside:
                            lines.append(f"{prefix}{'    ' if last else '│   '}└── … ({inside} записей; раскройте: path={relative_to_root(entry, ctx.root)})")
                index += 1
            return False

        await _to_thread(walk, base, "", 1)
        head = [f"{relative_to_root(base, ctx.root) or '.'}/ — записей показано: {shown}"]
        if skipped:
            head.append(f"[Лимит {max_entries} достигнут; не показано: {skipped}. Раскройте нужный каталог отдельным вызовом.]")
        return ToolResult.success("\n".join(head + lines[1:]), data={"shown": shown, "skipped": skipped, "truncated": skipped > 0}, truncated=skipped > 0)


async def _to_thread(fn: Any, *args: Any) -> Any:
    import asyncio

    return await asyncio.to_thread(fn, *args)
