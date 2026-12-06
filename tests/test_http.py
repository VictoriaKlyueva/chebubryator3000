"""Общий HTTP-клиент: исходящие запросы идут через прокси системы — как у браузера владельца; шлюз и локальные серверы на
этом узле — напрямую. Явная настройка ``proxy`` в конфигурации отменяет системную."""

from __future__ import annotations

from typing import Any

import chebubryator3000.core.http as http_module
from aiohttp import web

from chebubryator3000.core.http import Http
from tests.support import async_test


class Server:
    """Локальный сервер: как прокси он получает запрос с полным адресом, как свой узел — с путём."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.url = ""
        self._runner: Any = None

    async def handle(self, request: Any) -> Any:
        self.seen.append(str(request.url))
        return web.json_response({"ok": True, "result": {"saw": str(request.url)}})

    async def start(self) -> str:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"  # type: ignore[attr-defined]
        self._runner = runner
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


@async_test
async def test_requests_follow_the_system_proxy_and_never_go_through_it_to_the_core_own_host(monkeypatch):
    """Ядро работает там же, где браузер владельца (FR-UI-009 — так уведомление доходит до Telegram за прокси): внешний адрес
    идёт через прокси системы, адрес на этом узле — напрямую; ``proxy`` в конфигурации задаёт прокси явно, пустая строка — напрямую."""
    proxy, own = Server(), Server()
    proxy_url, own_url = await proxy.start(), await own.start()
    monkeypatch.setattr(http_module, "getproxies", lambda: {"http": proxy_url, "https": proxy_url})
    monkeypatch.setattr(http_module, "proxy_bypass", lambda host: False)
    http = Http(timeout_s=10.0)
    try:
        answer = (await http.request("GET", "http://example.invalid/data")).json()
        assert answer == {"ok": True, "result": {"saw": "http://example.invalid/data"}}  # адрес разрешает прокси, а не ядро
        await http.request("GET", own_url + "/v1/models")
        assert proxy.seen == ["http://example.invalid/data"] and own.seen == [own_url + "/v1/models"]  # шлюз на своём узле — напрямую
        assert Http()._proxy("https://api.telegram.org/x") == proxy_url and Http()._proxy("https://127.0.0.1:8443/x") is None and Http()._proxy("http://localhost:9/x") is None
        assert Http(proxy="")._proxy("https://api.telegram.org/x") is None and Http(proxy=own_url)._proxy("https://api.example.invalid/x") == own_url
    finally:
        await http.close()
        await proxy.stop()
        await own.stop()


@async_test
async def test_a_proxy_the_client_cannot_speak_is_ignored(monkeypatch):
    """Системный прокси, с которым клиент не умеет говорить (socks), в запрос не подставляется: иначе каждый запрос падал бы ошибкой клиента."""
    monkeypatch.setattr(http_module, "getproxies", lambda: {"https": "socks4://127.0.0.1:1080", "http": "http://127.0.0.1:8443"})
    monkeypatch.setattr(http_module, "proxy_bypass", lambda host: False)
    assert Http()._proxy("https://api.telegram.org/x") is None and Http()._proxy("http://api.telegram.org/x") == "http://127.0.0.1:8443"
