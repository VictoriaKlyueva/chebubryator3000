"""Код-режим (FR-CORE-016): Python REPL в песочнице — агент пишет код вместо десятков вызовов инструментов.

Каждый вызов — ячейка: она исполняется интерпретатором внутри песочницы, и переменные, функции и импорты прежних
ячеек этого хода в ней видны. Состояние — файл в рабочей области (``.chebubryator3000/repl/<ход>/state.pkl``): пролог ячейки
поднимает его, эпилог сохраняет всё, что поддаётся сериализации; каталог хода убирается в конце хода.
Права — как у shell: вызов проходит цепочку политики, классификатор команд смотрит в код (что он читает и меняет).
Интерпретатор — ``sandbox.python`` из конфигурации; если он не найден на этом хосте без изоляции — интерпретатор ядра,
в дистрибутиве песочницы без ``python`` — ``python3``.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.hooks import shell_command
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.sandbox.service import SandboxUnavailable
from chebubryator3000.core.shellquote import quote, shell_command
from chebubryator3000.core.tools.base import CallAspects, Tool, ToolContext, ToolResult

CODE_LIMIT = 60_000
STATE_FILE = "state.pkl"
CELL_FILE = "cell.py"
SOURCE_FILE = "cell_src.py"  # код ячейки дословно: по нему трассировка показывает строки
REPL_DIR = ".chebubryator3000/repl"
STD_MODULES = ("os", "pickle", "sys", "traceback")

CODE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "code": {"type": "string", "description": "Код Python (тело ячейки): вычисления, обработка данных, пакеты операций над файлами. Вывод print — в результате; переменные, функции и импорты доступны в следующих ячейках этого хода."},
        "reset": {"type": "boolean", "description": "Начать с чистого состояния: забыть переменные прежних ячеек"},
    },
    "required": ["code"],
    "additionalProperties": False,
}

PRELUDE = """import os, pickle, sys, traceback
__state = {state!r}
__source = {source!r}
if os.path.exists(__state):
    with open(__state, "rb") as __f:
        try:
            globals().update({{k: v for k, v in pickle.load(__f).items() if not k.startswith("_")}})
        except Exception as __e:
            print("[состояние прежних ячеек не восстановлено:", __e, "]")
__error = None
try:
    with open(__source, encoding="utf-8") as __f:
        exec(compile(__f.read(), __source, "exec"), globals())
except SystemExit as __e:
    print("[SystemExit остановил ячейку: код выхода", __e.code, "]")
except BaseException:
    traceback.print_exc()
    __error = True
__keep, __lost = {{}}, []
for __name, __value in list(globals().items()):
    if __name.startswith("_") or __name in {modules!r}:
        continue
    try:
        pickle.dumps(__value)
        __keep[__name] = __value
    except Exception:
        __lost.append(__name)
with open(__state, "wb") as __f:
    pickle.dump(__keep, __f)
if __lost:
    print("[не сохранено в состоянии (не сериализуется):", ", ".join(__lost), "]")
if __error:
    sys.exit(1)
"""


def wrap(code: str, state: str, source: str) -> str:
    """Ячейка → сценарий: пролог поднимает состояние, код исполняется с трассировкой ошибки, эпилог сохраняет состояние."""
    return PRELUDE.format(state=state, source=source, modules=STD_MODULES)


class Code(Tool):
    name = "code"
    description = (
        "Исполнить Python в песочнице с состоянием, переживающим вызовы (REPL): вычисления, преобразование данных,"
        " пакеты операций над файлами — одним вызовом вместо многих. Переменные, функции и импорты видны в следующих"
        " ячейках; вывод print возвращается. Ошибка — с трассировкой, состояние при этом сохраняется."
    )
    parameters = CODE_SCHEMA
    risk_class = RiskClass.EXECUTE
    effect = Effect.MODIFY
    risk_level = RiskLevel.HIGH
    sandbox_required = True
    untrusted_output = True
    untrusted_source = "code"
    timeout_s = 300.0

    def aspects(self, args: dict[str, Any], ctx: ToolContext) -> CallAspects:
        """Классификатор команд смотрит в код ячейки как в сценарий; сам код — «команда» для правил и поиска секретов."""
        from chebubryator3000.core.policy.commands import classify

        code = str(args.get("code", ""))
        aspects = super().aspects(args, ctx)
        verdict = classify(f"python {self._cell(ctx)}", workspace=ctx.root, read_file=lambda path: code)
        aspects.command = code
        aspects.effect = verdict.effect
        aspects.risk_level = verdict.level
        return aspects

    def _cell(self, ctx: ToolContext) -> str:
        return f"{REPL_DIR}/{ctx.run_id or 'manual'}/{CELL_FILE}"

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        sandbox = ctx.services.sandbox if ctx.services is not None else None
        if sandbox is None:
            return ToolResult.failure("Песочница недоступна: код не исполняется (fail-closed)", code="sandbox.unavailable")
        code = str(args.get("code") or "")
        if not code.strip():
            return ToolResult.failure("Пустая ячейка", next_step="Передайте code", code="code.empty")
        if len(code) > CODE_LIMIT:
            return ToolResult.failure(f"Ячейка слишком велика (больше {CODE_LIMIT} знаков): разбейте на несколько", code="code.limit")
        try:
            runtime, _detail = await sandbox.resolve()
        except (SandboxUnavailable, Chebubryator3000Error) as exc:
            return ToolResult.failure(str(exc), code="sandbox.unavailable")
        folder = ctx.root / REPL_DIR / (ctx.run_id or "manual")
        folder.mkdir(parents=True, exist_ok=True)
        state = folder / STATE_FILE
        if args.get("reset") and state.exists():
            state.unlink()
        cell = self._cell(ctx)
        folder_name = f"{REPL_DIR}/{ctx.run_id or 'manual'}"
        (ctx.root / cell).write_text(wrap(code, f"{folder_name}/{STATE_FILE}", f"{folder_name}/{SOURCE_FILE}"), encoding="utf-8", newline="\n")
        (ctx.root / folder_name / SOURCE_FILE).write_text(code, encoding="utf-8", newline="\n")
        command = self._command(ctx, runtime, sandbox, cell)
        request = sandbox.request(command, cwd=ctx.root, timeout_s=self.timeout_s, env={"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}, step=ctx.step)
        return await sandbox.run_tool(request, ctx)

    def _command(self, ctx: ToolContext, runtime: Any, sandbox: Any, cell: str) -> str:
        """Команда ячейки в shell рантайма (в WSL — bash); в дистрибутиве бывает только ``python3`` — тогда он и запускается."""
        profile = runtime.profile(sandbox.shell_profile())
        interpreter = self._python(ctx, runtime.isolated)
        if profile == "pwsh":
            return shell_command([interpreter, cell], profile)
        found = f"if command -v {quote(interpreter, profile)} >/dev/null 2>&1; then {shell_command([interpreter, cell], profile)}; else python3 {quote(cell, profile)}; fi"
        return found

    def _python(self, ctx: ToolContext, isolated: bool) -> str:
        configured = str(ctx.services.config.sandbox.python or "python")
        if configured == "python" and not isolated and shutil.which("python") is None:
            return sys.executable  # тот же хост без изоляции: подходит интерпретатор самого ядра
        return configured

def cleanup(root: Path, run_id: str) -> None:
    """Состояние REPL хода — временное: убрать в конце хода."""
    shutil.rmtree(root / REPL_DIR / run_id, ignore_errors=True)


__all__ = ["CELL_FILE", "SOURCE_FILE", "CODE_LIMIT", "REPL_DIR", "STATE_FILE", "Code", "cleanup", "wrap"]
