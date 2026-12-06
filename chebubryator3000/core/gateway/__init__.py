"""Шлюз: клиент, каталог моделей, бюджеты, учёт расхода (ADR-0012, ADR-0026)."""

from chebubryator3000.core.gateway.budgets import BudgetCheck, BudgetManager, BudgetStatus
from chebubryator3000.core.gateway.catalog import AliasSpec, ModelCatalog, ModelProfile, ToolCallingTraits
from chebubryator3000.core.gateway.client import GatewayClient, redact
from chebubryator3000.core.gateway.types import CallMeta, ChatResult, FunctionCall, Pricing, ToolSpec, Usage
from chebubryator3000.core.gateway.usage import UsageService

__all__ = [
    "AliasSpec",
    "BudgetCheck",
    "BudgetManager",
    "BudgetStatus",
    "CallMeta",
    "ChatResult",
    "FunctionCall",
    "GatewayClient",
    "ModelCatalog",
    "ModelProfile",
    "Pricing",
    "ToolCallingTraits",
    "ToolSpec",
    "Usage",
    "UsageService",
    "redact",
]
