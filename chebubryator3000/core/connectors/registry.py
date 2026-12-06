"""Реестр коннекторов: сборка по разделам ``config.yaml``, инструменты агента, действия кода (FR-FW-021).

Коннектор — ресурс фреймворка: манифест объявляет нужные в ``resources.connectors``, а инструменты коннектора
попадают в запрос модели по общим правилам набора инструментов (``ns:jira`` или ``jira_*`` в allow/deny).
"""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.connectors.base import Connector, ConnectorContext, OutboxWriteTool
from chebubryator3000.core.connectors.channels import TelegramConnector
from chebubryator3000.core.connectors.confluence import ConfluenceConnector
from chebubryator3000.core.connectors.github import GitHubConnector
from chebubryator3000.core.connectors.jira import JiraConnector
from chebubryator3000.core.connectors.notify import NotifyConnector
from chebubryator3000.core.http import Http
from chebubryator3000.core.paths import Home
from chebubryator3000.core.secrets import SecretStore
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.tools.base import Tool, ToolContext

log = get_logger("connectors")

BUILTINS: dict[str, type[Connector]] = {
    "github": GitHubConnector,
    "jira": JiraConnector,
    "confluence": ConfluenceConnector,
    "notify": NotifyConnector,
    "telegram": TelegramConnector,
}


class ConnectorRegistry:
    def __init__(self, *, http: Http | None = None, secrets: SecretStore | None = None, services: Any = None) -> None:
        home = Home.default()
        self.http = http or Http(timeout_s=30.0)
        self.secrets = secrets or SecretStore(home.secrets_file, home.secrets_key_file)
        self.services = services
        self._items: dict[str, Connector] = {}

    def context(self, config: dict[str, Any] | None = None) -> ConnectorContext:
        return ConnectorContext(self.http, self.secrets, dict(config or {}), services=self.services)

    # --- сборка -------------------------------------------------------------------------------------------------
    def load(self, config: dict[str, Any] | None) -> list[str]:
        """Подключить коннекторы из ``config.yaml``: ``connectors: {jira: {base_url: …, project: …}}``."""
        for name, section in (config or {}).items():
            kind = BUILTINS.get(name)
            if kind is None:
                log.warning("Неизвестный коннектор в config.yaml — пропущен", connector=name)
                continue
            if name in self._items:
                continue
            self.register(kind(self.context(section if isinstance(section, dict) else {})))
        return self.names()

    def register(self, connector: Connector) -> Connector:
        if connector.context.services is None:
            connector.context.services = self.services
        self._items[connector.name] = connector
        return connector

    def get(self, name: str | None) -> Connector | None:
        return self._items.get(str(name or ""))

    def has(self, name: str) -> bool:
        return name in self._items

    def names(self) -> list[str]:
        return sorted(self._items)

    def own(self, action: str) -> tuple[Connector, str] | None:
        """Действие кода ``jira.create_issue`` → (коннектор, действие записи); не коннекторное — ``None``."""
        connector, _, name = str(action or "").partition(".")
        found = self._items.get(connector)
        if found is None or not name or name not in found.actions:
            return None
        return found, name

    def owns(self, action: str) -> bool:
        return self.own(action) is not None

    # --- инструменты и действия ---------------------------------------------------------------------------------
    def tools(self) -> list[Tool]:
        """Инструменты всех коннекторов: чтение — напрямую, запись — через аутбокс (по одному на действие с именем инструмента)."""
        items: list[Tool] = []
        for name in self.names():
            connector = self._items[name]
            items.extend(connector.tools())
            items.extend(OutboxWriteTool(name, spec, host_name=connector.host()) for spec in connector.actions.values() if spec.tool)
        return items

    def declare(self, actions: Any) -> list[str]:
        """Зарегистрировать действия записи в реестре действий кода: каждое идёт через аутбокс."""
        registered: list[str] = []
        for connector in self.names():
            for action, spec in self._items[connector].actions.items():
                full = f"{connector}.{action}"
                registered.append(full)
                actions.register(full, _outbox_handler(connector, action), effect=spec.effect, description=spec.description)
        return registered

    async def close(self) -> None:
        for name in self.names():
            await self._items[name].close()
        await self.http.close()


def _outbox_handler(connector: str, action: str) -> Any:
    async def handler(ctx: ToolContext, args: dict[str, Any], services: Any) -> dict[str, Any]:
        payload = {key: value for key, value in args.items() if key not in ("gate", "key")}
        return await services.outbox.enqueue_step(ctx, connector, action, payload, gate=args.get("gate"), key=args.get("key"))

    return handler


__all__ = ["BUILTINS", "ConnectorRegistry"]
