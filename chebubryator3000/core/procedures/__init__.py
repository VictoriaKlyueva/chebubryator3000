"""Процедуры (ADR-0006): движок графа процедуры, валидаторы манифеста, решатели-модели и оценщик завершения,
действия кода и поддержка OpenSpec (спецификации как файлы репозитория).

Экспорт ленивый: валидатор манифестов импортирует список действий отсюда, а движок — реестр фреймворков."""

from __future__ import annotations

from typing import Any

_EXPORTS = {
    "ACTIVE": "chebubryator3000.core.procedures.engine",
    "Action": "chebubryator3000.core.procedures.actions",
    "ActionRegistry": "chebubryator3000.core.procedures.actions",
    "BLOCKED": "chebubryator3000.core.procedures.engine",
    "CANCELLED": "chebubryator3000.core.procedures.engine",
    "COMPLETED": "chebubryator3000.core.procedures.engine",
    "CompletionEvaluator": "chebubryator3000.core.procedures.deciders",
    "FAILED": "chebubryator3000.core.procedures.engine",
    "Facts": "chebubryator3000.core.procedures.deciders",
    "KNOWN_ACTIONS": "chebubryator3000.core.procedures.actions",
    "ModelDecider": "chebubryator3000.core.procedures.deciders",
    "OpenSpecService": "chebubryator3000.core.procedures.openspec",
    "ProcedureEngine": "chebubryator3000.core.procedures.engine",
    "ProcedureRun": "chebubryator3000.core.procedures.engine",
    "Verdict": "chebubryator3000.core.procedures.deciders",
    "register_openspec_actions": "chebubryator3000.core.procedures.openspec",
    "WAITING": "chebubryator3000.core.procedures.engine",
    "apply_condition": "chebubryator3000.core.procedures.validators",
    "checklist_items": "chebubryator3000.core.procedures.validators",
    "facts_of_events": "chebubryator3000.core.procedures.deciders",
    "merge3": "chebubryator3000.core.procedures.engine",
    "render_text": "chebubryator3000.core.procedures.engine",
    "verifier_of": "chebubryator3000.core.procedures.validators",
}


def __getattr__(name: str) -> Any:
    if name not in _EXPORTS:
        raise AttributeError(f"chebubryator3000.core.procedures не имеет атрибута «{name}»")
    import importlib

    return getattr(importlib.import_module(_EXPORTS[name]), name)


__all__ = sorted(_EXPORTS)
