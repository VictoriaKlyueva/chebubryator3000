"""Коннекторы — внешний мир для ядра: чтение инструментами, запись через аутбокс (ADR-0023, FR-FW-021)."""

from __future__ import annotations

from chebubryator3000.core.connectors.base import (
    AuthFailed,
    Conflict,
    Connector,
    ConnectorAction,
    ConnectorContext,
    ConnectorReadTool,
    OutboxWriteTool,
    RateLimited,
    Rejected,
    check,
    hidden_marker,
    marker,
)
from chebubryator3000.core.connectors.confluence import ConfluenceConnector
from chebubryator3000.core.connectors.github import GitHubConnector
from chebubryator3000.core.connectors.jira import JiraConnector
from chebubryator3000.core.connectors.notify import NotifyConnector
from chebubryator3000.core.connectors.registry import BUILTINS, ConnectorRegistry

__all__ = [
    "AuthFailed",
    "BUILTINS",
    "Conflict",
    "ConfluenceConnector",
    "Connector",
    "ConnectorAction",
    "ConnectorContext",
    "ConnectorReadTool",
    "ConnectorRegistry",
    "GitHubConnector",
    "JiraConnector",
    "NotifyConnector",
    "OutboxWriteTool",
    "RateLimited",
    "Rejected",
    "check",
    "hidden_marker",
    "marker",
]
