"""Именованные действия кода для шагов ``executor: code, action: <имя>`` (ADR-0018, ступень D3 «преобразователь»).

Действие — функция ядра с типизированным выходом: запускается самим ядром (не текстом модели), журналируется в шаг
процедуры и может обращаться к службам ядра. Коннекторы и расширения регистрируют свои действия при подключении;
ссылка манифеста на неизвестное действие не проходит валидацию. Новое действие или вид узла добавляются реестром
и исполнителем движка — цикл агента не меняется (NFR-010).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.risk import Effect
from chebubryator3000.core.tools.base import ToolContext

ActionHandler = Callable[[ToolContext, dict[str, Any], Any], Awaitable[dict[str, Any]]]

# Действия, которые ядро и коннекторы регистрируют при сборке; манифест ссылается только на них.
KNOWN_ACTIONS: tuple[str, ...] = (
    "workspace.branch",
    "git.branch",
    "workspace.snapshot",
    "workspace.restore",
    "workspace.status",
    "outbox.enqueue",
    "github.create_issue",
    "github.open_pr",
    "github.push_branch",
    "github.merge_pr",
    "github.comment",
    "jira.create_issue",
    "jira.transition",
    "jira.comment",
    "confluence.upsert_page",
    "notify.send",
    "telegram.send",
    "task.create",
    "openspec.validate",
    "openspec.trace",
    "openspec.parse_tasks",
    "openspec.tick_task",
    "openspec.tasks_complete",
    "openspec.specs_untouched",
    "openspec.archive",
)


@dataclass(slots=True)
class Action:
    name: str
    handler: ActionHandler
    effect: str = Effect.ADDITIVE
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "effect": self.effect, "description": self.description}


class ActionRegistry:
    def __init__(self) -> None:
        self._items: dict[str, Action] = {}

    def register(self, name: str, handler: ActionHandler, *, effect: str = Effect.ADDITIVE, description: str = "") -> Action:
        if name not in KNOWN_ACTIONS:
            raise Chebubryator3000Error(f"Действие «{name}» не входит в известные ядру ({', '.join(KNOWN_ACTIONS)})", code="action.unknown")
        action = Action(name, handler, effect, description)
        self._items[name] = action
        return action

    def get(self, name: str) -> Action | None:
        return self._items.get(name)

    def names(self) -> list[str]:
        return sorted(self._items)

    def to_dict(self) -> list[dict[str, Any]]:
        return [self._items[name].to_dict() for name in self.names()]


__all__ = ["KNOWN_ACTIONS", "Action", "ActionRegistry", "ActionHandler"]
