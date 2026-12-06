"""Контекст: модель элементов и проекция журнала, инструкции AGENTS.md, навыки, компиляция промпта, компакция, передача
(ADR-0003, ADR-0019).

Подмодули импортируются по требованию: контекст стоит выше политики и инструментов, а те зависят от ``context.tokens``.
"""

from __future__ import annotations

import importlib
from typing import Any

from chebubryator3000.core.context.tokens import TokenEstimator, estimate_chars

_EXPORTS: dict[str, str] = {
    "AgentsChain": "chebubryator3000.core.context.agents",
    "AgentsFile": "chebubryator3000.core.context.agents",
    "InstructionTracker": "chebubryator3000.core.context.agents",
    "load_chain": "chebubryator3000.core.context.agents",
    "Item": "chebubryator3000.core.context.items",
    "from_events": "chebubryator3000.core.context.items",
    "items_tokens": "chebubryator3000.core.context.items",
    "to_openai": "chebubryator3000.core.context.items",
    "Environment": "chebubryator3000.core.context.prompt",
    "SystemPrompt": "chebubryator3000.core.context.prompt",
    "SystemPromptCompiler": "chebubryator3000.core.context.prompt",
    "Skill": "chebubryator3000.core.context.skills",
    "SkillIndex": "chebubryator3000.core.context.skills",
    "SkillReport": "chebubryator3000.core.context.skills",
    "SkillTool": "chebubryator3000.core.context.skills",
}

__all__ = [*_EXPORTS, "TokenEstimator", "estimate_chars"]


def __getattr__(name: str) -> Any:
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value
