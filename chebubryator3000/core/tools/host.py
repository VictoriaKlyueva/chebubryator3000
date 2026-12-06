"""Хост-брокер: нативные инструменты хоста вне Linux-контейнера (ADR-0015, п. 4).

Инструмент ``host_shell`` исполняет команду на хосте (реестр Windows, COM, установленные приложения). Это возможно только
при трёх условиях, которые проверяет политика: явное правило ``host_tool`` фреймворка, профиль изоляции ``full`` и одобрение
владельца на каждый запуск; каждое выполнение пишется в аудит. По умолчанию выключен.
"""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.tools.base import Tool, ToolContext, ToolResult

HOST_SHELL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "description": "Команда для shell хоста"},
        "profile": {"type": "string", "enum": ["auto", "pwsh", "bash", "zsh"]},
        "timeout": {"type": "number", "description": "Секунд на выполнение"},
        "reason": {"type": "string", "description": "Зачем нужен именно хост: какое нативное средство вызывается"},
    },
    "required": ["command", "reason"],
    "additionalProperties": False,
}


class HostShell(Tool):
    name = "host_shell"
    description = (
        "Исполнить команду на хосте вне песочницы — только для нативных средств ОС (реестр Windows, COM, установленные"
        " приложения). Требует правило host_tool, изоляцию full и одобрение владельца на каждый запуск."
    )
    parameters = HOST_SHELL_SCHEMA
    risk_class = RiskClass.EXECUTE
    effect = Effect.MODIFY
    risk_level = RiskLevel.HIGH
    host = True
    untrusted_output = True
    untrusted_source = "host shell"
    timeout_s = 300.0

    def aspects(self, args: dict[str, Any], ctx: ToolContext) -> Any:
        from chebubryator3000.core.policy.commands import classify

        aspects = super().aspects(args, ctx)
        verdict = classify(str(args.get("command", "")))
        aspects.command = str(args.get("command", ""))
        aspects.effect = verdict.effect if verdict.effect != Effect.READ else Effect.MODIFY  # на хосте даже чтение — доступ к системе
        aspects.risk_level = RiskLevel.HIGH
        return aspects

    def action_for_hash(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"tool": self.name, "args": {"command": args.get("command"), "profile": args.get("profile"), "reason": args.get("reason")}}

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        sandbox = getattr(ctx.services, "sandbox", None) if ctx.services is not None else None
        if sandbox is None:
            return ToolResult.failure("Хост-брокер недоступен", code="sandbox.unavailable")
        request = sandbox.request(
            str(args["command"]),
            profile=str(args.get("profile") or "auto"),
            cwd=ctx.cwd,
            timeout_s=float(args.get("timeout") or 0) or None,
            step=ctx.step,
            label=str(args.get("reason") or "")[:200],
        )
        outcome = await sandbox.run_host(request, ctx)
        ok = outcome.ok
        error = None if ok else {"code": "host.nonzero", "message": f"Команда хоста завершилась с кодом {outcome.exit_code}", "next_step": None}
        text = outcome.stdout + (("\n[stderr]\n" + outcome.stderr) if outcome.stderr.strip() else "")
        return ToolResult(
            ok=ok,
            output=text,
            stdout=outcome.stdout,
            stderr=outcome.stderr,
            exit_code=outcome.exit_code,
            duration_ms=outcome.duration_ms,
            error=error,
            data={"runtime": "host", "reason": args.get("reason")},
        )


__all__ = ["HostShell"]
