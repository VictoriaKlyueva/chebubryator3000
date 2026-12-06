"""Shell-инструмент с профилями ОС: PowerShell 7+, bash, zsh (FR-CORE-019, NFR-001).

Одинаковый структурированный результат на всех профилях (контракт один — различается профиль). Команда исполняется
только в песочнице (I-02): нет песочницы — отказ «закрыто». ``cd`` сохраняется только для успешных foreground-команд.
Фоновые команды возвращают идентификатор задания; вывод читается инструментом ``shell_output``.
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
    },
    "required": ["command"],
    "additionalProperties": False,
}

OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "job_id": {"type": "string", "description": "Идентификатор фоновой команды"},
        "wait": {"type": "number", "description": "Сколько секунд ждать завершения (0 — только текущий вывод)"},
    },
    "required": ["job_id"],
    "additionalProperties": False,
}


class Shell(Tool):
    name = "shell"
    description = (
        "Исполнить команду в изолированной песочнице (pwsh / bash / zsh). Возвращает stdout, stderr и код выхода."
        " Сеть по умолчанию запрещена; запись — только в рабочую область. Для длинных процессов — background=true."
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
        файл сценария — чтобы смотреть в ``bash x.sh`` и ``psql -f x.sql``."""
        from chebubryator3000.core.policy.commands import classify

        aspects = super().aspects(args, ctx)
        command = str(args.get("command", ""))
        verdict = classify(command, workspace=ctx.root, read_file=lambda path: _read_script(path, ctx))
        aspects.command = command
        aspects.effect = verdict.effect
        aspects.risk_level = verdict.level
        return aspects

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        sandbox = getattr(ctx.services, "sandbox", None) if ctx.services is not None else None
        if sandbox is None:
            return ToolResult.failure("Песочница недоступна: команда не выполняется (fail-closed)", code="sandbox.unavailable")
        command = str(args["command"])
        if not command.strip():
            return ToolResult.failure("Пустая команда", next_step="Передайте command")
        cwd = ctx.resolve(str(args.get("cwd") or ".")) if args.get("cwd") else _session_cwd(sandbox, ctx)
        request = sandbox.request(
            command,
            profile=str(args.get("profile") or "auto"),
            cwd=cwd,
            timeout_s=float(args.get("timeout") or 0) or None,
            background=bool(args.get("background")),
            step=ctx.step,
        )
        return await sandbox.run_tool(request, ctx)


class ShellOutput(Tool):
    name = "shell_output"
    description = "Прочитать вывод фоновой команды и её статус; wait — сколько секунд ждать завершения."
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
        return await sandbox.output_tool(str(args["job_id"]), ctx, wait_s=float(args.get("wait") or 0))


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
