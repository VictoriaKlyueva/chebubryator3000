"""Коннекторы — единственный путь записи во внешний мир (ADR-0023, FR-FW-021, FR-TEAM-009).

Коннектор читает (инструменты агента — через обычную цепочку политики) и отправляет подготовленное предложение
аутбокса. Отправка идемпотентна: вместе с полезной нагрузкой приходит ключ идемпотентности, и коннектор прежде чем
создать объект ищет уже созданный с этим ключом — повтор после сбоя сети не даёт дубля. Значение секрета читается
только внутри коннектора — в момент построения заголовка запроса.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import urlparse

from chebubryator3000.core.errors import ConnectorError
from chebubryator3000.core.http import Http, HttpResponse
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.secrets import SecretStore
from chebubryator3000.core.timeutil import parse_iso
from chebubryator3000.core.tools.base import CallAspects, Tool, ToolContext, ToolResult, wrap_untrusted

MARKER_PREFIX = "chebubryator3000:"
OUTPUT_LIMIT = 12_000
RETRIABLE_STATUSES: frozenset[int] = frozenset({408, 500, 502, 503, 504, 520, 521, 522, 524})


class RateLimited(ConnectorError):
    """HTTP 429: повторить через ``retry_after`` секунд (``Retry-After``), иначе экспоненциальная пауза (FR-TEAM-011)."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message, code="connector.rate-limited")
        self.retry_after = retry_after
        self.status = 429


class Conflict(ConnectorError):
    """HTTP 409: чужая правка или рассинхронизация версий — задача человеку (FR-TEAM-012)."""

    code = "connector.conflict"


class AuthFailed(ConnectorError):
    """401/403: учётные данные не годятся — повторять бессмысленно, нужен человек."""

    code = "connector.auth"


class Rejected(ConnectorError):
    """Прочий 4xx: запрос неверен, повторять бессмысленно."""

    code = "connector.rejected"


def retry_after_of(response: HttpResponse | None) -> float | None:
    raw = ""
    if response is not None:
        headers = response.headers or {}
        raw = headers.get("Retry-After") or headers.get("retry-after") or ""
    try:
        return max(1.0, float(raw)) if raw else None
    except ValueError:
        return None


def check(response: HttpResponse, what: str) -> HttpResponse:
    """Статус внешней системы → типизированная ошибка: 429 и 5xx повторяются, остальные 4xx — нет. У ошибки есть ``status``."""
    if response.ok:
        return response
    status = int(response.status)
    body = response.text()[:300]
    if status == 429:
        error: ConnectorError = RateLimited(f"{what}: внешний API просит притормозить (429): {body}", retry_after_of(response))
    elif status == 409:
        error = Conflict(f"{what}: конфликт (409): {body}")
    elif status in (401, 403):
        error = AuthFailed(f"{what}: внешняя система не приняла учётные данные ({status})")
    elif status in RETRIABLE_STATUSES:
        error = ConnectorError(f"{what}: внешний API недоступен ({status}): {body}", code=f"connector.http.{status}")
    else:
        error = Rejected(f"{what}: внешний API отклонил запрос ({status}): {body}")
    error.status = status
    raise error


@dataclass(slots=True)
class ConnectorAction:
    """Действие записи: эффект по шкале, нужные секреты, инструмент агента (пустое имя — только из процедуры)."""

    name: str
    effect: str = Effect.ADDITIVE
    description: str = ""
    secrets: tuple[str, ...] = ()
    tool: str = ""
    parameters: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    prepare: Callable[[dict[str, Any], ToolContext], dict[str, Any]] | None = None  # полезная нагрузка из рабочей области — в момент предложения
    request_key: str = ""  # поле нагрузки, которым человек одобрил действие в цикле агента (пусто — вся нагрузка)

    def hash_args(self, payload: dict[str, Any]) -> dict[str, Any]:
        return payload.get(self.request_key, payload) if self.request_key else payload


@dataclass(slots=True)
class ConnectorContext:
    """Обстановка отправки: HTTP-клиент, хранилище секретов, раздел коннектора из ``config.yaml``."""

    http: Http
    secrets: SecretStore
    config: dict[str, Any] = field(default_factory=dict)
    services: Any = None  # службы ядра — для коннекторов, которым нужны они (уведомления), а не HTTP

    def setting(self, key: str, default: str = "") -> str:
        value = self.config.get(key)
        return str(value) if value not in (None, "") else default

    def secret(self, name: str) -> str:
        return self.secrets.require(name)


def marker(key: str) -> str:
    return MARKER_PREFIX + key


def hidden_marker(key: str) -> str:
    """Невидимая в разметке метка ключа идемпотентности (HTML-комментарий)."""
    return f"<!-- {marker(key)} -->"


def header_of(headers: Mapping[str, str] | None, name: str) -> str:
    """Заголовок без учёта регистра имени (словарь или ``CIMultiDict``)."""
    if not headers:
        return ""
    value = headers.get(name)
    if value is None:
        wanted = name.lower()
        value = next((item for key, item in headers.items() if key.lower() == wanted), "")
    return str(value or "")


def window_minutes(since: str, margin: int = 1) -> int:
    """Сколько минут назад начался период опроса — для относительных дат внешних API (JQL ``updated >= -N m``)."""
    try:
        return max(1, int((time.time() - parse_iso(since)) // 60) + margin)
    except (TypeError, ValueError):
        return 1


ParsedEvent = tuple[str, str, dict[str, Any]]
"""Разобранное событие: (идентификатор доставки или объекта с отметкой времени, вид, данные)."""


class Connector:
    """Базовый класс коннектора: действия записи, инструменты агента, ``send`` — единственная запись наружу."""

    name: str = ""
    default_base_url: str = ""
    actions: dict[str, ConnectorAction] = {}

    def __init__(self, context: ConnectorContext) -> None:
        self.context = context
        self.http = context.http

    @property
    def ref(self) -> str:
        return f"connector.{self.name}"

    def url(self, path: str) -> str:
        base = self.context.setting("base_url", self.default_base_url).rstrip("/")
        return base + ("" if path.startswith("/") else "/") + path

    def host(self) -> str:
        return urlparse(self.url("")).netloc

    def action(self, name: str) -> ConnectorAction:
        found = self.actions.get(name)
        if found is None:
            raise ConnectorError(f"У коннектора «{self.name}» нет действия «{name}»", code="connector.action")
        return found

    async def send(self, action: str, payload: dict[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        """Отправить действие записи и вернуть подтверждение — идентификаторы внешней системы."""
        raise NotImplementedError  # pragma: no cover - интерфейс

    # --- входящие события (FR-AST-005, FR-TEAM-011) ---------------------------------------------------------------------
    def webhook_event(self, payload: dict[str, Any], headers: Mapping[str, str] | None) -> ParsedEvent | None:
        """Сырой вебхук → (идентификатор доставки, вид, данные); ``None`` — событие не распознано."""
        return None

    async def triggers(self, since: str, *, filter: str = "") -> list[ParsedEvent]:
        """События, появившиеся с момента ``since`` (ISO 8601, UTC), с фильтром источника (JQL, CQL) — для опроса."""
        return []

    def tools(self) -> list[Tool]:
        return []

    async def close(self) -> None:
        return None

    def auth_headers(self) -> dict[str, str]:
        return {}

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Accept": "application/json", **self.auth_headers()}
        headers.update(extra or {})
        return headers

    async def _call(self, method: str, path: str, *, what: str, headers: dict[str, str] | None = None, json_body: Any = None, params: dict[str, Any] | None = None) -> HttpResponse:
        response = await self.http.request(method, self.url(path), headers=self._headers(headers), json_body=json_body, params=params)
        return check(response, what)

    async def _json(self, method: str, path: str, *, what: str, headers: dict[str, str] | None = None, json_body: Any = None, params: dict[str, Any] | None = None) -> Any:
        response = await self._call(method, path, what=what, headers=headers, json_body=json_body, params=params)
        try:
            return response.json() if response.body else {}
        except ValueError:
            raise Rejected(f"{what}: внешний API вернул не JSON") from None


# --- инструменты агента ---------------------------------------------------------------------------------------


class OutboxWriteTool(Tool):
    """Инструмент записи: агент формирует предложение в аутбоксе, отправляет коннектор — после гейта."""

    def __init__(self, connector: str, spec: ConnectorAction, *, host_name: str = "") -> None:
        self.connector = connector
        self.spec_action = spec
        self.host_name = host_name
        self.name = spec.tool
        self.description = spec.description
        self.parameters = spec.parameters
        self.risk_class = RiskClass.EXTERNAL
        self.effect = spec.effect
        self.risk_level = RiskLevel.HIGH if spec.effect != Effect.READ else RiskLevel.LOW
        self.deferred = True  # схема не посылается, пока агент не найдёт инструмент через tool search (FR-CORE-016)
        self.namespace = connector

    def aspects(self, args: dict[str, Any], ctx: ToolContext) -> CallAspects:
        return CallAspects(effect=self.effect, risk_level=self.risk_level, domains=[self.host_name] if self.host_name else [])

    def action_for_hash(self, args: dict[str, Any]) -> dict[str, Any]:
        """Одобрение привязано к той же записи, что ляжет в аутбокс: коннектор, действие, полезная нагрузка."""
        return {"tool": f"{self.connector}.{self.spec_action.name}", "args": args}

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        outbox = ctx.services.outbox if ctx.services is not None else None
        if outbox is None or not outbox.connectors.has(self.connector):
            return ToolResult.failure(f"Коннектор «{self.connector}» не подключён: добавьте его раздел в config.yaml", next_step="Укажите адрес и учётные данные коннектора", code="connector.missing")
        prepare = self.spec_action.prepare
        payload = prepare(args, ctx) if prepare is not None else {key: value for key, value in args.items() if key not in ("gate", "key")}
        approved = ctx.approvals.get(stable_hash(self.action_for_hash(args)))
        outcome = await outbox.submit(ctx, self.connector, self.spec_action.name, payload, preapproval=approved)
        item = outcome.item
        if outcome.waiting:
            return ToolResult.success("Предложение поставлено в очередь и ждёт одобрения человека: наружу оно уйдёт только после гейта.", data={"item": item.id, "status": item.status, "gate": "human"})
        if item.sent:
            return ToolResult.success(f"Отправлено: {self.spec_action.name} (ключ идемпотентности {item.idempotency_key}).", data={"item": item.id, "response": item.response})
        return ToolResult.failure(
            f"Не отправлено: {outcome.error or item.error or 'гейт аутбокса не пройден'}",
            next_step="Измените предложение или обратитесь к человеку: агент не отправляет наружу напрямую",
            code=f"outbox.{item.status}",
            data={"item": item.id, "status": item.status},
        )


class ConnectorReadTool(Tool):
    """Инструмент чтения внешней системы: ответ — недоверенный контент (FR-CTX-008)."""

    def __init__(self, connector: str, name: str, description: str, parameters: dict[str, Any], handler: Any, *, host_name: str = "") -> None:
        self.connector = connector
        self.name = name
        self.description = description
        self.parameters = parameters
        self.handler = handler
        self.host_name = host_name
        self.risk_class = RiskClass.EXTERNAL
        self.effect = Effect.READ
        self.risk_level = RiskLevel.LOW
        self.deferred = True
        self.untrusted_output = True
        self.untrusted_source = connector
        self.namespace = connector

    def aspects(self, args: dict[str, Any], ctx: ToolContext) -> CallAspects:
        return CallAspects(effect=Effect.READ, risk_level=RiskLevel.LOW, domains=[self.host_name] if self.host_name else [])

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            data = await self.handler(args)
        except ConnectorError as exc:
            return ToolResult.failure(str(exc), next_step="Проверьте адрес и учётные данные коннектора", code=exc.code)
        return ToolResult.success(wrap_untrusted(json.dumps(data, ensure_ascii=False, indent=1, default=str)[:OUTPUT_LIMIT], self.untrusted_source))


__all__ = [
    "MARKER_PREFIX",
    "AuthFailed",
    "check",
    "Conflict",
    "Connector",
    "ConnectorAction",
    "ConnectorContext",
    "ConnectorReadTool",
    "ParsedEvent",
    "header_of",
    "hidden_marker",
    "marker",
    "window_minutes",
    "OutboxWriteTool",
    "RateLimited",
    "Rejected",
    "retry_after_of",
]
