"""Ошибки ядра: у каждой есть код — его видят интерфейсы, модель и журнал."""

from __future__ import annotations

from typing import Any


class Chebubryator3000Error(Exception):
    """Базовая ошибка: ``code`` — стабильный машинный код, ``message`` — для человека."""

    code: str = "internal"

    def __init__(self, message: str = "", *, code: str | None = None, details: dict[str, Any] | None = None) -> None:
        super().__init__(message or self.__class__.__name__)
        if code is not None:
            self.code = code
        self.details: dict[str, Any] = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), "details": self.details}


class ConfigError(Chebubryator3000Error):
    code = "config"


class StorageError(Chebubryator3000Error):
    code = "storage"


class AppendOnlyViolation(StorageError):
    """Попытка изменить или удалить запись в append-only журнале (I-06)."""

    code = "append-only-violation"


class PolicyDenied(Chebubryator3000Error):
    """Действие запрещено политикой; агенты не обходят это через промпт."""

    code = "policy.denied"


class PolicyAskRequired(Chebubryator3000Error):
    """Требуется одобрение человека."""

    code = "policy.ask"


class HumanOnly(PolicyDenied):
    """Возможность, доступная только человеку (I-05, FR-ROLE-002)."""

    code = "policy.human-only"


class BudgetExceeded(Chebubryator3000Error):
    """Исчерпан жёсткий бюджет (FR-LLM-005, I-18)."""

    code = "budget.exceeded"


class SandboxUnavailable(Chebubryator3000Error):
    """Песочница недоступна — отказ «закрыто» (fail-closed, I-02)."""

    code = "sandbox.unavailable"


class GatewayError(Chebubryator3000Error):
    """Ошибка LLM-шлюза."""

    code = "gateway.error"


class GatewayBudgetLocked(GatewayError):
    """Шлюз сообщает, что бюджет исчерпан."""

    code = "gateway.budget"


class InvalidTransition(Chebubryator3000Error):
    """Недопустимый переход статуса (FR-TASK-003)."""

    code = "task.invalid-transition"


class NotFound(Chebubryator3000Error):
    code = "not-found"


class ValidationError(Chebubryator3000Error):
    """Ошибки валидации: ``details["errors"]`` — список нарушений с местом."""

    code = "validation"


class FrameworkError(Chebubryator3000Error):
    code = "framework"


class ProcedureError(Chebubryator3000Error):
    code = "procedure"


class GateFailed(ProcedureError):
    code = "gate.failed"


class ExpressionError(ProcedureError):
    code = "expression"


class RunCancelled(Chebubryator3000Error):
    """Ход отменён человеком из любого интерфейса (FR-CORE-004)."""

    code = "run.cancelled"


class RunStopped(Chebubryator3000Error):
    """Ход остановлен стоп-правилом, бюджетом или гейтом."""

    code = "run.stopped"

    def __init__(self, reason: str, **kwargs: Any) -> None:
        super().__init__(reason, code=f"run.stopped.{reason}", **kwargs)
        self.reason = reason


class InteractionExpired(Chebubryator3000Error):
    """Истёк срок ожидания ответа человека — применено значение по умолчанию (FR-UI-013)."""

    code = "interaction.expired"


class ToolError(Chebubryator3000Error):
    """Ошибка инструмента: причина и следующий шаг возвращаются модели как подсказка (FR-CORE-025)."""

    code = "tool.error"

    def __init__(self, message: str, *, next_step: str | None = None, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        if next_step:
            self.details.setdefault("next_step", next_step)


class McpError(Chebubryator3000Error):
    code = "mcp.error"


class ConnectorError(Chebubryator3000Error):
    code = "connector.error"
    status: int | None = None  # HTTP-статус ответа внешней системы


class HookBlocked(Chebubryator3000Error):
    """Хук вернул код 2 — действие заблокировано."""

    code = "hook.blocked"
