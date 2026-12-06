"""Shell-инструмент с профилями ОС: PowerShell 7+, bash, zsh (FR-CORE-019, NFR-001).

Одинаковый структурированный результат на всех профилях (контракт один — различается профиль). Команда исполняется
только в песочнице (I-02): нет песочницы — отказ «закрыто». ``cd`` сохраняется только для успешных foreground-команд.
Фоновые команды возвращают идентификатор задания; вывод читается инструментом ``shell_output``. Интерактивная
команда (``tty``) запускается в фоне с открытым вводом; ввод дозаписывается этим же инструментом (``job_id`` и ``input``)
и политика проверяет его как команду (FR-CORE-027).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from chebubryator3000.core.errors import ToolError
from chebubryator3000.core.paths import secret_tier
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.tools.base import CallAspects, Tool, ToolContext, ToolResult

SHELL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "description": "Команда(ы) для shell внутри песочницы"},
        "profile": {"type": "string", "enum": ["auto", "pwsh", "bash", "zsh"], "description": "Профиль shell (auto — по хосту)"},
        "timeout": {"type": "number", "description": "Секунд на выполнение (по умолчанию 120)"},
        "background": {"type": "boolean", "description": "Запустить в фоне и не ждать завершения"},
        "cwd": {"type": "string", "description": "Рабочий каталог внутри рабочей области"},
        "tty": {"type": "boolean", "description": "Интерактивная программа: запустить в фоне с терминалом и открытым вводом"},
        "job_id": {"type": "string", "description": "Интерактивная команда, в которую пишется ввод (вместо command)"},
        "input": {"type": "string", "description": "Строка ввода; перевод строки добавляется, если его нет"},
        "eof": {"type": "boolean", "description": "Закрыть ввод команды (Ctrl+D)"},
        "raw": {"type": "boolean", "description": "Не добавлять перевод строки к input"},
    },
    "additionalProperties": False,
}

OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "job_id": {"type": "string", "description": "Идентификатор фоновой команды"},
        "wait": {"type": "number", "description": "Сколько секунд ждать завершения (0 — только текущий вывод)"},
        "cursor": {"type": "integer", "description": "С какой позиции вывода читать (cursor из прошлого ответа): вернётся только новый вывод"},
    },
    "required": ["job_id"],
    "additionalProperties": False,
}


class Shell(Tool):
    name = "shell"
    description = (
        "Исполнить команду в изолированной песочнице (pwsh / bash / zsh). Возвращает stdout, stderr и код выхода."
        " Сеть по умолчанию запрещена; запись — только в рабочую область. Для длинных процессов — background=true."
        " Интерактивная программа — tty=true: она запускается в фоне, ввод дозаписывается сюда же (job_id и input),"
        " вывод читается shell_output."
    )
    parameters = SHELL_SCHEMA
    risk_class = RiskClass.EXECUTE
    effect = Effect.MODIFY
    risk_level = RiskLevel.MEDIUM
    sandbox_required = True
    untrusted_output = True
    untrusted_source = "shell"

    def aspects(self, args: dict[str, Any], ctx: ToolContext) -> CallAspects:
        """Эффект команды определяет классификатор (он видит сквозь ``bash -c``, ``python -c``, ``psql -f`` и т. п.).
        Рабочая область нужна ему, чтобы отличать удаление внутри неё (``modify``) от удаления вне её (``destroy``);
        файл сценария — чтобы смотреть в ``bash x.sh`` и ``psql -f x.sql``. Ввод в интерактивную сессию
        классифицируется как команда: запреты правил действуют и внутри сессии (FR-CORE-027, I-09)."""
        from chebubryator3000.core.policy.commands import classify

        aspects = super().aspects(args, ctx)
        command = str(args.get("command") or args.get("input") or "")
        verdict = classify(command, workspace=ctx.root, read_file=lambda path: _read_script(path, ctx))
        aspects.command = command
        aspects.effect = verdict.effect
        aspects.risk_level = verdict.level
        return aspects

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        sandbox = getattr(ctx.services, "sandbox", None) if ctx.services is not None else None
        if sandbox is None:
            return ToolResult.failure("Песочница недоступна: команда не выполняется (fail-closed)", code="sandbox.unavailable")
        if args.get("job_id") is not None or args.get("eof") or args.get("input") is not None:
            return await _send_input(args, sandbox, ctx)
        command = str(args.get("command") or "")
        if not command.strip():
            return ToolResult.failure("Пустая команда", next_step="Передайте command")
        cwd = ctx.resolve(str(args.get("cwd") or ".")) if args.get("cwd") else _session_cwd(sandbox, ctx)
        tty = bool(args.get("tty"))
        request = sandbox.request(
            command,
            profile=str(args.get("profile") or "auto"),
            cwd=cwd,
            timeout_s=float(args.get("timeout") or 0) or None,
            background=bool(args.get("background")) or tty,
            step=ctx.step,
            tty=tty,
        )
        return await sandbox.run_tool(request, ctx)


async def _send_input(args: dict[str, Any], sandbox: Any, ctx: ToolContext) -> ToolResult:
    if args.get("command"):
        return ToolResult.failure("Для ввода в запущенную команду передайте job_id и input без command", code="tool.invalid-args")
    text = str(args.get("input") or "").replace("\x00", "")
    eof = bool(args.get("eof"))
    if not text and not eof:
        return ToolResult.failure("Пустой ввод", next_step="Передайте input или eof=true")
    if text and not eof and not args.get("raw") and not text.endswith("\n"):
        text += "\n"
    return await sandbox.input_tool(str(args["job_id"]), text, ctx, eof=eof)


class ShellOutput(Tool):
    name = "shell_output"
    description = "Прочитать вывод фоновой команды и её статус; wait — сколько секунд ждать завершения; cursor — читать только вывод, появившийся после прошлого чтения (FR-CORE-027)."
    parameters = OUTPUT_SCHEMA
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW
    untrusted_output = True
    untrusted_source = "shell"

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        sandbox = getattr(ctx.services, "sandbox", None) if ctx.services is not None else None
        if sandbox is None:
            return ToolResult.failure("Песочница недоступна", code="sandbox.unavailable")
        return await sandbox.output_tool(str(args["job_id"]), ctx, wait_s=float(args.get("wait") or 0), cursor=int(args.get("cursor") or 0))


SCRIPT_LIMIT = 256_000


def _session_cwd(sandbox: Any, ctx: ToolContext) -> Path:
    """Каталог сессии, сохранённый успешным ``cd``; без такой службы у песочницы — исходный каталог."""
    cwd_for = getattr(sandbox, "cwd_for", None)
    return cwd_for(ctx.session_id, ctx.cwd) if callable(cwd_for) else ctx.cwd


def _read_script(path: str, ctx: ToolContext) -> str | None:
    """Содержимое файла сценария для классификатора — только из рабочей области и не секрет (I-17)."""
    try:
        resolved = ctx.resolve(str(path))
        if secret_tier(resolved.name) or not resolved.is_file() or resolved.stat().st_size > SCRIPT_LIMIT:
            return None
        return resolved.read_text("utf-8", errors="replace")
    except (ToolError, OSError, ValueError):
        return None
