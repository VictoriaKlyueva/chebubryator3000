"""Валидаторы манифеста → проверки GateRunner (ADR-0018, ступень D1; FR-FW-017).

Валидатор в манифесте — именованная проверка: ``command`` (код выхода, отчёт JSON, условие над отчётом), ``lint``,
``file_exists``, ``schema`` (JSON/YAML-файл по JSON Schema), ``regex`` (образец должен или не должен быть в файле),
``checklist`` (человек). Гейт и HITL-узел ссылаются на валидатор по имени; здесь он превращается в словарь GateRunner
и дополняется условием ``ok_when`` — выражением над разобранным отчётом.
"""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.frameworks import expressions as ex
from chebubryator3000.core.gates import GateOutcome


def verifier_of(manifest: dict[str, Any], name: str) -> dict[str, Any]:
    """Словарь валидатора манифеста в виде, который понимает GateRunner (плюс ``ok_when`` и имя)."""
    validator = dict((manifest.get("validators") or {}).get(name) or {})
    if not validator:
        raise Chebubryator3000Error(f"Валидатор «{name}» не определён в манифесте", code="procedure.validator-not-found")
    return {
        "kind": validator.get("type"),
        "name": name,
        "command": validator.get("run") or validator.get("command"),
        "timeout_s": validator.get("timeout") or validator.get("timeout_s") or 300,
        "ok_exit": validator.get("ok_exit", 0),
        "report": validator.get("report") or "",
        "ok_when": validator.get("ok_when"),
        "paths": validator.get("paths"),
        "path": validator.get("path"),
        "schema": validator.get("schema"),
        "schema_file": validator.get("schema_file"),
        "pattern": validator.get("pattern"),
        "forbidden": validator.get("forbidden"),
        "items": validator.get("items"),
        "action": validator.get("action"),
        "args": validator.get("args"),
    }


def checklist_items(manifest: dict[str, Any], name: str) -> list[dict[str, Any]]:
    """Пункты чек-листа для HITL-узла: текст, обязательность, комментарий."""
    validator = (manifest.get("validators") or {}).get(name) or {}
    if validator.get("type") != "checklist":
        raise Chebubryator3000Error(f"«{name}» — не чек-лист", code="procedure.not-checklist")
    return [{"text": str(item.get("text") or ""), "required": bool(item.get("required", True))} for item in validator.get("items") or []]


def apply_condition(outcome: GateOutcome, verifier: dict[str, Any]) -> GateOutcome:
    """Условие над отчётом (``ok_when``): числа — от внешней команды, решение — в коде."""
    condition = verifier.get("ok_when")
    if not condition:
        return outcome
    report = outcome.detail.get("report")
    scope = {"report": report, **(report if isinstance(report, dict) else {})}
    if not outcome.passed or not ex.truthy(str(condition), scope):
        outcome.passed = False
        outcome.detail["ok_when"] = condition
        outcome.evidence += f"\nУсловие «{condition}» не выполнено"
    return outcome


__all__ = ["apply_condition", "checklist_items", "verifier_of"]
