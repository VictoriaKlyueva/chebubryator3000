"""Общий HTTP-клиент ядра (aiohttp): одна сессия на процесс, таймауты, повтор на 429/5xx.

Используют его шлюз, коннекторы, веб-чтение и MCP over HTTP. Адреса API провайдеров моделей этот модуль не знает
никогда — их знает только пакет шлюза (I-01; проверка — tests/test_architecture.py): в режиме ``direct`` шлюз
заходит отсюда на адрес провайдера, в режиме ``litellm`` — на адрес LiteLLM Proxy.
"""

from __future__ import annotations

import asyncio
import base64
import json
import random
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse
from urllib.request import getproxies, proxy_bypass

import aiohttp

from chebubryator3000.core.errors import ConnectorError
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.telemetry.context import traceparent

log = get_logger("http")

RETRY_STATUSES: frozenset[int] = frozenset({408, 409, 425, 429, 500, 502, 503, 504})


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    url: str = ""
    elapsed_ms: int = 0

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.body) if self.body else None

    @property
    def ok(self) -> bool:
        return self.status < 400

    def raise_for_status(self) -> HttpResponse:
        if self.status >= 400:
            raise HttpError(self)
        return self


class HttpError(ConnectorError):
    """HTTP-ответ с ошибкой (≥ 400); ``status`` и тело доступны для разбора."""

    def __init__(self, response: HttpResponse) -> None:
        super().__init__(f"HTTP {response.status}: {response.text()[:300]}", code=f"http.{response.status}")
        self.response = response
        self.status = response.status


class Http:
    def __init__(self, *, timeout_s: float = 30.0, headers: dict[str, str] | None = None, max_connections: int = 32, proxy: str | None = None) -> None:
        self.timeout_s = timeout_s
        self.headers = headers or {}
        self.max_connections = max_connections
        self.proxy = proxy  # None — как у системы, "" — напрямую, иначе адрес прокси
        self._session: aiohttp.ClientSession | None = None
        self.trace_headers: bool = True

    def _proxy(self, url: str) -> str | None:
        """Прокси запроса: по умолчанию — как у системы (переменные окружения, на Windows — её настройка), поэтому ядро
        работает там же, где и браузер владельца. Адреса на этом узле — всегда напрямую: шлюз и локальные серверы
        через прокси недоступны."""
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if host in ("localhost", "::1") or host.startswith("127."):
            return None
        if self.proxy is None:
            try:
                if proxy_bypass(host):
                    return None
                found = getproxies().get(parsed.scheme) or ""
            except Exception:  # noqa: BLE001 - настройка системы не читается: напрямую, как и без неё
                return None
            return found if found.partition("://")[0] in ("http", "https") else None
        return self.proxy or None

    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=self.max_connections, ssl=None)
            self._session = aiohttp.ClientSession(connector=connector)
        return self._session

    def _headers(self, headers: dict[str, str] | None) -> dict[str, str]:
        merged = dict(self.headers)
        if self.trace_headers:
            tp = traceparent()
            if tp:
                merged.setdefault("traceparent", tp)
        merged.update(headers or {})
        return merged

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        data: bytes | str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> HttpResponse:
        started = time.monotonic()
        try:
            async with self.session().request(
                method,
                url,
                params=params,
                json=json_body,
                data=data,
                headers=self._headers(headers),
                timeout=aiohttp.ClientTimeout(total=timeout or self.timeout_s),
                proxy=self._proxy(url),
            ) as resp:
                body = await resp.read()
                return HttpResponse(
                    resp.status,
                    {k: v for k, v in resp.headers.items()},
                    body,
                    str(resp.url),
                    int((time.monotonic() - started) * 1000),
                )
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise ConnectorError(f"{method} {url}: {type(exc).__name__}: {exc}", code="http.transport") from exc

    async def json(self, method: str, url: str, **kwargs: Any) -> tuple[int, Any]:
        """Запрос с JSON-ответом: ``(status, body)``; недокументированный ответ — пустой объект."""
        resp = await self.request(method, url, **kwargs)
        try:
            return resp.status, resp.json()
        except json.JSONDecodeError:
            return resp.status, {}

    def stream(
        self,
        method: str,
        url: str,
        *,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        sock_read: float | None = None,
        sock_connect: float | None = None,
    ) -> Any:
        """Контекстный менеджер потокового ответа: ``async with http.stream(...) as resp``. ``sock_connect`` — предел на
        установку соединения (по умолчанию 15 с): неработающий адрес не должен ждать общий лимит запроса."""
        return self.session().request(
            method,
            url,
            json=json_body,
            headers=self._headers(headers),
            timeout=aiohttp.ClientTimeout(total=timeout, sock_connect=sock_connect if sock_connect is not None else 15, sock_read=sock_read),
            proxy=self._proxy(url),
        )

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()


async def with_retries(
    do: Any,
    *,
    retries: int = 3,
    backoff_s: float = 1.0,
    max_backoff_s: float = 30.0,
    retry_statuses: frozenset[int] = RETRY_STATUSES,
    retry_after_header: str | None = "Retry-After",
    on_retry: Any = None,
) -> HttpResponse:
    """Повторять запрос при 429/5xx с экспоненциальной паузой; ``Retry-After`` уважается (FR-TEAM-011)."""
    attempt = 0
    while True:
        resp = await do()
        if resp.status not in retry_statuses or attempt >= retries:
            return resp
        delay = min(max_backoff_s, backoff_s * (2**attempt)) * (0.8 + random.random() * 0.4)
        if retry_after_header:
            raw = resp.headers.get(retry_after_header) or resp.headers.get(retry_after_header.lower())
            if raw:
                try:
                    delay = max(delay, float(raw))
                except ValueError:
                    pass
        attempt += 1
        if on_retry is not None:
            on_retry(resp, attempt, delay)
        await asyncio.sleep(delay)


def basic_auth(user: str, token: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{token}".encode("utf-8")).decode("ascii")


def bearer(token: str) -> str:
    return f"Bearer {token}"


__all__ = ["Http", "HttpResponse", "HttpError", "with_retries", "basic_auth", "bearer", "RETRY_STATUSES"]
