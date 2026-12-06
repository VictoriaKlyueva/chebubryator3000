"""Файловые инструменты: чтение, запись, точная замена (FR-CORE-017), контекстный патч с авто-линтом (FR-CORE-018).

Правила: ``old_string`` уникален (иначе отказ с числом совпадений); правка — только после чтения в этом ходе;
большой файл читается частями с лимитом токенов (FR-CTX-011). Путь — только внутри рабочей области.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from chebubryator3000.core.context.tokens import estimate_chars
from chebubryator3000.core.paths import secret_tier
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.tools.base import CallAspects, Tool, ToolContext, ToolResult, relative_to_root

READ_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Путь к файлу (относительно рабочей области или абсолютный)"},
        "offset": {"type": "integer", "description": "Номер первой строки (с 1), по умолчанию 1"},
        "limit": {"type": "integer", "description": "Сколько строк прочитать"},
        "max_tokens": {"type": "integer", "description": "Лимит токенов на чтение (по умолчанию 25000)"},
    },
    "required": ["path"],
    "additionalProperties": False,
}

EDIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "old_string": {"type": "string", "description": "Точный фрагмент, который нужно заменить (должен встречаться один раз)"},
        "new_string": {"type": "string"},
        "replace_all": {"type": "boolean", "description": "Заменить все совпадения (по умолчанию false)"},
    },
    "required": ["path", "old_string", "new_string"],
    "additionalProperties": False,
}

WRITE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
    "required": ["path", "content"],
    "additionalProperties": False,
}

PATCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "patch": {
            "type": "string",
            "description": "Контекстный патч без номеров строк: строки с пробелом — контекст, '-' — удалить, '+' — добавить, '@@' — якорь",
        },
    },
    "required": ["path", "patch"],
    "additionalProperties": False,
}


def _is_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def _read_bytes(path: Path) -> bytes:
    return path.read_bytes()


def _eol_of(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _normalize(text: str, eol: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", eol)


def _decode(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    return data.decode("utf-8", errors="replace")


def _note_read(ctx: ToolContext, path: Path) -> None:
    try:
        stat = path.stat()
        ctx.read_paths[str(path)] = (stat.st_mtime, stat.st_size)
    except OSError:
        ctx.read_paths[str(path)] = (0.0, -1)


def _fresh_read(ctx: ToolContext, path: Path) -> str | None:
    """Файл прочитан в этом ходе и не менялся с тех пор; иначе — текст причины отказа."""
    mark = ctx.read_paths.get(str(path))
    if mark is None:
        return "Сначала прочитайте файл инструментом fs_read в этом ходе — правка без чтения отклоняется."
    try:
        stat = path.stat()
    except OSError:
        return "Файл больше не существует."
    if abs(stat.st_mtime - mark[0]) > 1e-6 or stat.st_size != mark[1]:
        return "Файл изменился после чтения — перечитайте его и повторите правку."
    return None


def _secret_problem(path: Path) -> ToolResult | None:
    """Второй барьер после политики: файл-секрет не читается и не правится агентом (I-17)."""
    if secret_tier(path.name) == "deny":
        return ToolResult.failure(
            f"{path.name} — файл с секретами: чтение и правка агентом запрещены (I-17)",
            next_step="Не читайте секреты: ключи передаются инструментам коннекторов, а не модели",
            code="policy.secrets",
        )
    return None


class FsRead(Tool):
    name = "fs_read"
    description = (
        "Прочитать текстовый файл с номерами строк. Большой файл читается частями: offset — первая строка, limit — число строк;"
        " при превышении лимита токенов чтение останавливается и подсказывается продолжение."
    )
    parameters = READ_SCHEMA
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        path = ctx.resolve(str(args["path"]))
        blocked = _secret_problem(path)
        if blocked is not None:
            return blocked
        if not path.exists():
            return ToolResult.failure(f"Файл не найден: {args['path']}", next_step="Проверьте путь (glob/fs_tree) или создайте файл")
        if path.is_dir():
            return ToolResult.failure(f"{args['path']} — каталог", next_step="Используйте fs_tree или glob", code="tool.is-directory")
        data = await _io(_read_bytes, path)
        if _is_binary(data):
            return ToolResult.failure("Файл бинарный", next_step="Используйте shell-инструмент для его обработки", code="tool.binary")
        text = _decode(data)
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        offset = max(1, int(args.get("offset") or 1))
        limit = args.get("limit")
        default_max = getattr(ctx.services, "read_max_tokens", 25_000) if ctx.services is not None else 25_000
        max_tokens = int(args.get("max_tokens") or default_max)
        width = max(3, len(str(len(lines))))
        out: list[str] = []
        used = 0
        last = offset - 1
        for number in range(offset, len(lines) + 1):
            if limit is not None and number - offset >= int(limit):
                break
            line = lines[number - 1].rstrip("\r")
            cost = estimate_chars(line) + 3
            if used + cost > max_tokens and out:
                break
            out.append(f"{str(number).rjust(width)}→{line}")
            used += cost
            last = number
        _note_read(ctx, path)
        if not out:
            return ToolResult.failure(
                f"Строки с {offset} не найдены: в файле {len(lines)} строк(и)",
                next_step=f"Читайте с offset=1 (всего строк: {len(lines)})",
                code="tool.range",
            )
        notes: list[str] = [f"[{relative_to_root(path, ctx.root)} — строки {offset}–{last} из {len(lines)}]"]
        if last < len(lines):
            notes.append(f"[Файл прочитан не полностью: продолжите с offset={last + 1}]")
        return ToolResult.success("\n".join(notes + out), data={"path": str(path), "from": offset, "to": last, "total_lines": len(lines)})


class FsWrite(Tool):
    name = "fs_write"
    description = "Записать файл целиком (создаёт каталоги). Существующий файл нужно прочитать в этом ходе перед перезаписью."
    parameters = WRITE_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.MODIFY
    risk_level = RiskLevel.LOW  # запись внутри рабочей области поглощается песочницей workspace-write

    def aspects(self, args: dict[str, Any], ctx: ToolContext) -> CallAspects:
        aspects = super().aspects(args, ctx)
        try:
            path = ctx.resolve(str(args["path"]))
            aspects.effect = Effect.ADDITIVE if not path.exists() else Effect.MODIFY
        except Exception:  # noqa: BLE001
            pass
        return aspects

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        path = ctx.resolve(str(args["path"]), write=True)
        blocked = _secret_problem(path)
        if blocked is not None:
            return blocked
        content = str(args["content"])
        exists = path.exists()
        if exists and path.is_dir():
            return ToolResult.failure(f"{args['path']} — каталог", next_step="Укажите путь к файлу", code="tool.is-directory")
        if exists:
            problem = _fresh_read(ctx, path)
            if problem:
                return ToolResult.failure(problem, next_step="fs_read, затем fs_write", code="tool.read-before-write")
            if _is_binary(_read_bytes(path)):
                return ToolResult.failure("Файл бинарный — перезапись отменена", code="tool.binary")
        before = _read_bytes(path) if exists else None
        path.parent.mkdir(parents=True, exist_ok=True)
        if exists:
            eol = _eol_of(_decode(before or b""))
            content = _normalize(content, eol)
        await _io(path.write_bytes, content.encode("utf-8"))
        _note_read(ctx, path)
        lint = await maybe_lint(ctx, path, before)
        if lint is not None:
            return lint
        return ToolResult.success(
            f"{'Файл обновлён' if exists else 'Файл создан'}: {relative_to_root(path, ctx.root)} ({len(content.splitlines())} строк)",
            data={"path": str(path), "created": not exists},
        )


class FsEdit(Tool):
    name = "fs_edit"
    description = (
        "Точная замена фрагмента в файле: old_string должен встречаться ровно один раз (или замените все через replace_all)."
        " Файл должен быть прочитан в этом ходе."
    )
    parameters = EDIT_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.MODIFY
    risk_level = RiskLevel.LOW

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        path = ctx.resolve(str(args["path"]), write=True)
        blocked = _secret_problem(path)
        if blocked is not None:
            return blocked
        if not path.exists():
            return ToolResult.failure(f"Файл не найден: {args['path']}", next_step="Создайте его через fs_write")
        problem = _fresh_read(ctx, path)
        if problem:
            return ToolResult.failure(problem, next_step="fs_read, затем fs_edit", code="tool.read-before-edit")
        before = _read_bytes(path)
        if _is_binary(before):
            return ToolResult.failure("Файл бинарный", code="tool.binary")
        text = _decode(before)
        had_bom = before.startswith(b"\xef\xbb\xbf")
        eol = _eol_of(text)
        old = _normalize(str(args["old_string"]), eol)
        new = _normalize(str(args["new_string"]), eol)
        count = text.count(old)
        if count == 0:
            return ToolResult.failure(
                "Строка не найдена в файле",
                next_step="Перечитайте файл и скопируйте фрагмент точно, включая отступы",
                code="tool.edit-not-found",
            )
        if count > 1 and not args.get("replace_all"):
            return ToolResult.failure(
                f"Строка неоднозначна: найдено совпадений: {count}",
                next_step="Увеличьте фрагмент, чтобы он был уникальным, или укажите replace_all=true",
                code="tool.edit-ambiguous",
            )
        updated = text.replace(old, new) if args.get("replace_all") else text.replace(old, new, 1)
        await _io(path.write_bytes, (b"\xef\xbb\xbf" if had_bom else b"") + updated.encode("utf-8"))
        _note_read(ctx, path)
        lint = await maybe_lint(ctx, path, before)
        if lint is not None:
            return lint
        replaced = count if args.get("replace_all") else 1
        return ToolResult.success(
            f"Заменено фрагментов: {replaced} в {relative_to_root(path, ctx.root)}",
            data={"path": str(path), "replacements": replaced},
        )


class FsPatch(Tool):
    name = "fs_patch"
    description = (
        "Контекстный патч без номеров строк (устойчив к дрейфу строк). Формат: '@@ контекст' — якорь,"
        " ' строка' — контекст, '-строка' — удалить, '+строка' — добавить. После правки — авто-линт с откатом."
    )
    parameters = PATCH_SCHEMA
    risk_class = RiskClass.WRITE
    effect = Effect.MODIFY
    risk_level = RiskLevel.LOW

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        path = ctx.resolve(str(args["path"]), write=True)
        blocked = _secret_problem(path)
        if blocked is not None:
            return blocked
        if not path.exists():
            return ToolResult.failure(f"Файл не найден: {args['path']}", next_step="Создайте его через fs_write")
        problem = _fresh_read(ctx, path)
        if problem:
            return ToolResult.failure(problem, next_step="fs_read, затем fs_patch", code="tool.read-before-edit")
        before = _read_bytes(path)
        text = _decode(before)
        lines = text.split("\n")
        try:
            updated, applied = apply_context_patch(lines, str(args["patch"]))
        except ValueError as exc:
            return ToolResult.failure(str(exc), next_step="Сверьте контекст патча с текущим содержимым файла", code="tool.patch-not-applied")
        await _io(path.write_bytes, "\n".join(updated).encode("utf-8"))
        _note_read(ctx, path)
        lint = await maybe_lint(ctx, path, before)
        if lint is not None:
            return lint
        return ToolResult.success(f"Патч применён: {relative_to_root(path, ctx.root)} (ханков: {applied})", data={"path": str(path), "hunks": applied})


def apply_context_patch(lines: list[str], patch: str) -> tuple[list[str], int]:
    """Применить ханки к списку строк (без завершающего пустого элемента). Возвращает новые строки и число ханков."""
    hunks = parse_patch(patch)
    if not hunks:
        raise ValueError("В патче нет ханков")
    result = list(lines)
    applied = 0
    for anchor, ops in hunks:
        wanted = [text.strip() for kind, text in ops if kind in (" ", "-")]
        start = _find_block(result, wanted, anchor)
        if start is None:
            raise ValueError("Контекст ханка не найден (возможно, файл изменился)")
        new_block: list[str] = []
        for kind, text in ops:
            if kind in (" ", "+"):
                new_block.append(text)
        result[start : start + len(wanted)] = new_block
        applied += 1
    return result, applied


def parse_patch(patch: str) -> list[tuple[str | None, list[tuple[str, str]]]]:
    hunks: list[tuple[str | None, list[tuple[str, str]]]] = []
    anchor: str | None = None
    ops: list[tuple[str, str]] = []
    for raw in patch.splitlines():
        if raw.startswith("@@"):
            if ops:
                hunks.append((anchor, ops))
            anchor = raw[2:].strip() or None
            ops = []
        elif raw[:1] in (" ", "-", "+"):
            ops.append((raw[0], raw[1:]))
        elif raw.strip() == "" and ops:
            ops.append((" ", ""))
    if ops:
        hunks.append((anchor, ops))
    return hunks


def _find_block(lines: list[str], wanted: list[str], anchor: str | None) -> int | None:
    """Найти блок по контексту (сравнение по ``strip``); якорь задаёт место, с которого ищем в первую очередь."""
    if not wanted:
        return None
    starts: list[int] = []
    if anchor:
        starts += [index for index, line in enumerate(lines) if anchor in line]
    starts += list(range(len(lines)))
    for start in starts:
        if start + len(wanted) > len(lines):
            continue
        if all(lines[start + i].strip() == wanted[i] for i in range(len(wanted))):
            return start
    return None


async def maybe_lint(ctx: ToolContext, path: Path, before: bytes | None) -> ToolResult | None:
    """Авто-линт после правки (FR-CORE-018): команда линтера из blueprint/настроек проекта; неудача — откат правки."""
    command = getattr(ctx.services, "lint_command", None) if ctx.services else None
    if not command or ctx.services is None or getattr(ctx.services, "sandbox", None) is None:
        return None
    sandbox = ctx.services.sandbox
    try:
        outcome = await sandbox.run_command(str(command).replace("${file}", f'"{path.name}"'), ctx, step="lint")
    except Exception:  # noqa: BLE001 - линт недоступен (например, нет песочницы) — не мешаем правке
        return None
    if outcome.ok:
        return None
    if before is not None:
        await _io(path.write_bytes, before)
    _note_read(ctx, path)
    return ToolResult.failure(
        "Линтер не прошёл после правки — правка откатана",
        next_step="Исправьте синтаксис и повторите; вывод линтера — в stderr",
        code="tool.lint-failed",
        stderr=outcome.stderr[-3000:],
        stdout=outcome.stdout[-2000:],
        exit_code=outcome.exit_code,
    )


async def _io(fn: Any, *args: Any) -> Any:
    import asyncio

    return await asyncio.to_thread(fn, *args)


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


__all__ = ["FsRead", "FsWrite", "FsEdit", "FsPatch", "apply_context_patch", "parse_patch", "file_digest"]
