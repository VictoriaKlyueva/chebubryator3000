"""Гейты: детерминированные проверки результата (FR-FLOW-004, FR-FW-017).

Статус «готово» ставит только гейт; слова агента — не доказательство. Валидатор задаётся словарём (в критерии приёмки
или в узле процедуры): ``command`` — код выхода, ``lint``, ``file_exists``, ``schema`` — JSON-файл по JSON Schema,
``regex`` — выражение должно (или не должно) встречаться в файле. Команды исполняются только в песочнице; нет песочницы —
гейт не пройден (падает закрыто). Проверяющий получает минимальный контекст — только то, что указано в валидаторе.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from chebubryator3000.core.paths import secret_tier
from chebubryator3000.core.tools.base import ToolContext

COMMAND = "command"
ACTION = "action"
LINT = "lint"
FILE_EXISTS = "file_exists"
SCHEMA = "schema"
REGEX = "regex"
NONE = "none"
VERIFIER_KINDS: tuple[str, ...] = (COMMAND, ACTION, LINT, FILE_EXISTS, SCHEMA, REGEX, NONE)
EVIDENCE_TAIL = 2_000


@dataclass(slots=True)
class GateOutcome:
    passed: bool
    kind: str
    evidence: str
    detail: dict[str, Any] = field(default_factory=dict)
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "kind": self.kind, "evidence": self.evidence[-EVIDENCE_TAIL:], "detail": self.detail, "duration_ms": self.duration_ms}


def verifier_kind(verifier: dict[str, Any] | None) -> str:
    verifier = verifier or {}
    kind = str(verifier.get("kind") or (COMMAND if verifier.get("command") else NONE))
    return kind if kind in VERIFIER_KINDS else NONE


def automatic(verifier: dict[str, Any] | None) -> bool:
    """Проверку можно выполнить кодом без человека."""
    return verifier_kind(verifier) in (COMMAND, ACTION, LINT, FILE_EXISTS, SCHEMA, REGEX)


class GateRunner:
    def __init__(self, sandbox: Any = None) -> None:
        self.sandbox = sandbox

    async def run(self, verifier: dict[str, Any] | None, ctx: ToolContext, *, node_id: str | None = None) -> GateOutcome:
        kind = verifier_kind(verifier)
        verifier = verifier or {}
        started = time.monotonic()
        if kind in (COMMAND, LINT):
            outcome = await self._command(str(verifier.get("command") or verifier.get("run") or ""), ctx, timeout_s=float(verifier.get("timeout_s") or verifier.get("timeout") or 300.0), ok_exit=int(verifier.get("ok_exit") or 0), report=str(verifier.get("report") or ""))
        elif kind == ACTION:
            outcome = await self._action(verifier, ctx)
        elif kind == FILE_EXISTS:
            outcome = await self._files(verifier, ctx)
        elif kind == SCHEMA:
            outcome = await self._schema(verifier, ctx)
        elif kind == REGEX:
            outcome = await self._regex(verifier, ctx)
        else:
            outcome = GateOutcome(True, NONE, "Проверка не задана", {"automatic": False})
        outcome.duration_ms = int((time.monotonic() - started) * 1000)
        outcome.detail["node_id"] = node_id
        return outcome

    async def _command(self, command: str, ctx: ToolContext, *, timeout_s: float, ok_exit: int = 0, report: str = "") -> GateOutcome:
        """Команда в песочнице: пройдена, если код выхода равен ``ok_exit``. ``report: json`` разбирает вывод в объект —
        типизированный результат внешней проверки (например, ``openspec validate --json``)."""
        if not command.strip():
            return GateOutcome(False, COMMAND, "В гейте не задана команда", {"automatic": True})
        if self.sandbox is None or not await self.sandbox.available():
            return GateOutcome(False, COMMAND, "Песочница недоступна: гейт не исполнён и считается непройденным (fail-closed)", {"automatic": True})
        outcome = await self.sandbox.run_command(command, ctx, step="gate", timeout_s=timeout_s)
        text = (outcome.stdout + ("\n" + outcome.stderr if outcome.stderr.strip() else "")).strip()
        passed = (outcome.exit_code == ok_exit) and not outcome.timed_out
        detail: dict[str, Any] = {"automatic": True, "command": command, "exit_code": outcome.exit_code, "timed_out": outcome.timed_out}
        if report == "json":
            try:
                detail["report"] = json.loads(outcome.stdout or "null")
            except ValueError:
                detail["report"] = None
                detail["report_error"] = "вывод команды — не JSON"
                passed = False
        return GateOutcome(
            passed,
            COMMAND,
            f"$ {command}\n[код выхода: {outcome.exit_code}{' — таймаут' if outcome.timed_out else ''}]\n{text or '(без вывода)'}",
            detail,
        )

    async def _action(self, verifier: dict[str, Any], ctx: ToolContext) -> GateOutcome:
        """Именованное действие ядра как проверка: пройдено, если выход говорит ``valid`` (или ``ok``);
        выход целиком попадает в отчёт — условие ``ok_when`` и выражения рёбер читают его поля."""
        name = str(verifier.get("action") or "")
        services = ctx.services
        registry = services.actions if services is not None else None
        action = registry.get(name) if registry is not None else None
        if action is None:
            return GateOutcome(False, ACTION, f"Действие «{name}» не зарегистрировано: гейт не исполнен", {"automatic": True})
        try:
            output = await action.handler(ctx, dict(verifier.get("args") or {}), services)
        except Exception as exc:  # noqa: BLE001 - упавшее действие = непройденная проверка
            return GateOutcome(False, ACTION, f"{name}: {type(exc).__name__}: {exc}", {"automatic": True, "action": name})
        passed = output.get("valid", output.get("ok")) is True
        return GateOutcome(passed, ACTION, f"{name}: {'пройдено' if passed else 'не пройден'}\n{render_report(output)}", {"automatic": True, "action": name, "report": output})

    async def _files(self, verifier: dict[str, Any], ctx: ToolContext) -> GateOutcome:
        raw = verifier.get("paths") or verifier.get("path") or []  # одиночный «path» схема и проверка допускают — как у regex
        paths = [str(p) for p in (raw if isinstance(raw, list) else [raw])]
        if not paths:
            return GateOutcome(False, FILE_EXISTS, "В гейте не заданы пути", {"automatic": True})
        missing: list[str] = []
        for raw in paths:
            try:
                path = ctx.resolve(raw)
            except Exception:  # noqa: BLE001 - путь вне рабочей области считается отсутствующим
                missing.append(raw)
                continue
            if not path.exists():
                missing.append(raw)
        evidence = "Файлы на месте: " + ", ".join(paths) if not missing else "Отсутствуют: " + ", ".join(missing)
        return GateOutcome(not missing, FILE_EXISTS, evidence, {"automatic": True, "paths": paths, "missing": missing})

    async def _schema(self, verifier: dict[str, Any], ctx: ToolContext) -> GateOutcome:
        import jsonschema

        path = str(verifier.get("path") or "")
        try:
            data = _load_data(ctx.resolve(path))
            schema = verifier.get("schema")
            if not schema and verifier.get("schema_file"):
                schema = _load_data(ctx.resolve(str(verifier["schema_file"])))
            if not isinstance(schema, dict):
                return GateOutcome(False, SCHEMA, "В гейте не задана схема", {"automatic": True})
            errors = sorted(jsonschema.Draft202012Validator(schema).iter_errors(data), key=lambda e: list(e.absolute_path))
        except Exception as exc:  # noqa: BLE001 - любая ошибка чтения или разбора = гейт не пройден
            return GateOutcome(False, SCHEMA, f"{path}: {type(exc).__name__}: {exc}", {"automatic": True})
        if errors:
            text = "; ".join(f"{'/'.join(str(p) for p in e.absolute_path) or '(корень)'}: {e.message}" for e in errors[:8])
            return GateOutcome(False, SCHEMA, f"{path} не соответствует схеме: {text}", {"automatic": True, "errors": text})
        return GateOutcome(True, SCHEMA, f"{path} соответствует схеме", {"automatic": True})

    async def _regex(self, verifier: dict[str, Any], ctx: ToolContext) -> GateOutcome:
        pattern = str(verifier.get("pattern") or "")
        raw_paths = verifier.get("paths") or verifier.get("path") or []
        paths = [str(p) for p in (raw_paths if isinstance(raw_paths, list) else [raw_paths])]
        forbidden = bool(verifier.get("forbidden"))
        try:
            regex = re.compile(pattern, re.MULTILINE)
        except re.error as exc:
            return GateOutcome(False, REGEX, f"Неверное регулярное выражение в гейте: {exc}", {"automatic": True})
        hits: list[str] = []
        unreadable: list[str] = []
        for raw in paths:
            try:
                path = ctx.resolve(raw)
                if secret_tier(path.name):
                    unreadable.append(raw)
                    continue
                if regex.search(path.read_text("utf-8", errors="replace")):
                    hits.append(raw)
            except Exception:  # noqa: BLE001
                unreadable.append(raw)
        if forbidden:
            passed = not hits and not unreadable
            evidence = "Запрещённый текст не найден" if passed else f"Найдено: {', '.join(hits) or ''}{', не прочитано: ' + ', '.join(unreadable) if unreadable else ''}"
        else:
            passed = bool(paths) and not unreadable and len(hits) == len(paths)
            evidence = "Образец найден во всех файлах" if passed else f"Не найдено или не прочитано: {', '.join([p for p in paths if p not in hits])}"
        return GateOutcome(passed, REGEX, evidence, {"automatic": True, "pattern": pattern, "hits": hits, "unreadable": unreadable})


def render_report(output: dict[str, Any]) -> str:
    """Краткое доказательство для гейта по типизированному отчёту действия: ошибки и предупреждения построчно."""
    items = [item for item in [*output.get("errors", []), *output.get("warnings", [])] if isinstance(item, dict)]
    lines = [f"{item.get('code', 'error')}: {item.get('message', '')}" + (f" ({item['path']}:{item.get('line', 0)})" if item.get("path") else "") for item in items]
    if not lines:
        lines = [json.dumps({key: value for key, value in output.items() if key != "requirements"}, ensure_ascii=False, default=str)[:EVIDENCE_TAIL]]
    return "\n".join(lines)[-EVIDENCE_TAIL:]


def _load_data(path: Path) -> Any:
    text = path.read_text("utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        return yaml.safe_load(text)
    return json.loads(text)


__all__ = ["ACTION", "COMMAND", "FILE_EXISTS", "LINT", "NONE", "REGEX", "SCHEMA", "VERIFIER_KINDS", "GateOutcome", "GateRunner", "automatic", "render_report", "verifier_kind"]
