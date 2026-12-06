"""Веб-инструменты ассистента (FR-AST-001): поиск со ссылками и сниппетами у трёх провайдеров, чтение страницы с
извлечением текста, недоверенный вывод, защита от обращений в частные сети; вызовы внутри цикла агента."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aiohttp import web

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.events import Actor
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.tools import web as web_tools
from chebubryator3000.core.tools.base import ToolContext
from tests.support import async_test
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish

AGENT = Actor("agent", "pr_main", "chebubryator3000")
PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Релиз chebubryator3000</title><style>body{}</style></head>
<body><nav>Меню Разделы</nav><script>track()</script>
<main><h1>Релиз chebubryator3000</h1><p>Первая&nbsp;версия вышла.</p><p>В ней есть планировщик.</p></main>
<footer>© 2026</footer></body></html>"""
DDG = """<html><body><div class="result">
<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Frelease&amp;rut=abc">Релиз&nbsp;версии</a>
<a class="result__snippet" href="//duckduckgo.com/l/?uddg=x">Вышла <b>новая</b> версия.</a></div>
<div class="result"><a class="result__a" href="https://example.org/second">Вторая ссылка</a>
<a class="result__snippet" href="y">Сниппет второй.</a></div></body></html>"""


class Site:
    """Подставной сайт: страница, поисковые ответы, учёт запросов."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.url = ""
        self._runner: Any = None

    async def handle(self, request: Any) -> Any:
        self.requests.append({"path": request.path, "query": request.query_string, "headers": dict(request.headers)})
        if request.path == "/page":
            return web.Response(body=PAGE.encode("utf-8"), content_type="text/html")
        if request.path == "/big":
            return web.Response(body=("<html><head><title>Длинная</title></head><body><p>" + "слово " * 5000 + "</p></body></html>").encode("utf-8"), content_type="text/html")
        if request.path == "/image":
            return web.Response(body=b"\x89PNG", content_type="image/png")
        if request.path == "/missing":
            raise web.HTTPNotFound()
        if request.path == "/search":  # SearXNG
            return web.json_response({"results": [{"title": "Заголовок A", "url": "https://a.example/x", "content": "Сниппет A"}, {"title": "Заголовок B", "url": "https://b.example/y", "content": "Сниппет B"}]})
        if request.path == "/ddg":
            return web.Response(body=DDG.encode("utf-8"), content_type="text/html")
        if request.path == "/brave":
            return web.json_response({"web": {"results": [{"title": "Brave A", "url": "https://brave.example/a", "description": "Описание A"}]}})
        return web.HTTPNotFound()

    async def start(self) -> str:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self._runner = runner
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"  # type: ignore[attr-defined]
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


async def core_of(home: Any, *replies: dict[str, Any], assistant: dict[str, Any] | None = None) -> tuple[CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.enqueue(*replies)
    data: dict[str, Any] = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    if assistant:
        data["assistant"] = assistant
    return CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG)), server


def context(core: CoreServices, workdir: Path, session: Any) -> ToolContext:
    return ToolContext(run_id="", session_id=session.id, task_id=None, cwd=workdir, actor=AGENT, services=core, interface="cli")


def test_text_extraction_and_address_guard():
    title, text = web_tools.extract_text(PAGE)
    assert title == "Релиз chebubryator3000" and text == "Релиз chebubryator3000\n\nПервая версия вышла.\n\nВ ней есть планировщик."  # без меню, скриптов и подвала; сущности раскрыты
    assert web_tools.is_public_host("example.com") and not web_tools.is_public_host("localhost")
    for host in ("127.0.0.1", "10.0.0.5", "172.16.1.2", "192.168.0.1", "169.254.169.254", "printer.local", "a.localhost"):
        assert not web_tools.is_public_host(host), host


@async_test
async def test_page_is_read_as_untrusted_text_and_private_networks_stay_closed(isolated_home, workdir):
    site = Site()
    base = await site.start()
    core, server = await core_of(isolated_home)
    closed, server2 = await core_of(isolated_home, assistant={"web": {"allow_private": True}})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        ctx = context(core, workdir, session)
        blocked = await core.registry.execute("web_fetch", {"url": f"{base}/page"}, ctx)
        assert blocked.ok is False and blocked.error["code"] == "web.fetch" and "частную или служебную сеть" in blocked.output and site.requests == []  # SSRF: петля закрыта по умолчанию
        for bad in ("file:///C:/Windows/win.ini", "ftp://example.com/x", "not a url"):
            refused = await core.registry.execute("web_fetch", {"url": bad}, ctx)
            assert refused.ok is False and "http или https" in refused.output
        other = closed.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        allowed = await closed.registry.execute("web_fetch", {"url": f"{base}/page"}, context(closed, workdir, other))
        assert allowed.ok and '<untrusted-content source="web">' in allowed.output and "Релиз chebubryator3000" in allowed.output and "track()" not in allowed.output  # содержимое страницы — данные, не инструкции (I-08)
        assert site.requests[-1]["headers"]["User-Agent"].startswith("chebubryator3000/")
        big = await closed.registry.execute("web_fetch", {"url": f"{base}/big", "max_chars": 500}, context(closed, workdir, other))
        assert big.ok and big.truncated and big.data["chars"] > 25000 and len(big.output) < 700
        image = await closed.registry.execute("web_fetch", {"url": f"{base}/image"}, context(closed, workdir, other))
        assert image.ok is False and "не текст" in image.output
        missing = await closed.registry.execute("web_fetch", {"url": f"{base}/missing"}, context(closed, workdir, other))
        assert missing.ok is False and "HTTP 404" in missing.output
        request = closed.registry.policy_request("web_fetch", {"url": f"{base}/page"}, context(closed, workdir, other))
        assert request.aspects.domains == ["127.0.0.1"] and request.aspects.risk_level == 2  # правило по доменам может запретить чтение
    finally:
        await finish(core, server)
        await finish(closed, server2)
        await site.stop()


@async_test
async def test_search_providers_return_links_and_snippets(isolated_home, workdir, monkeypatch):
    site = Site()
    base = await site.start()
    monkeypatch.setattr(web_tools, "DDG_URL", f"{base}/ddg")
    monkeypatch.setattr(web_tools, "BRAVE_URL", f"{base}/brave")
    core, server = await core_of(isolated_home, assistant={"search": {"provider": "searxng", "url": f"{base}"}})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        ctx = context(core, workdir, session)
        found = await core.registry.execute("web_search", {"query": "релиз chebubryator3000", "limit": 5}, ctx)
        assert found.ok and '<untrusted-content source="web">' in found.output and "1. Заголовок A\n   https://a.example/x\n   Сниппет A" in found.output and "format=json" in site.requests[-1]["query"] and "q=" in site.requests[-1]["query"]
        core.config.assistant["search"] = {"provider": "duckduckgo"}
        ddg = await core.registry.execute("web_search", {"query": "release", "limit": 1}, ctx)
        assert ddg.data["hits"] == [{"title": "Релиз версии", "url": "https://example.com/release", "snippet": "Вышла новая версия."}] and "duckduckgo.com/l/" not in ddg.output  # ссылка через редирект развёрнута, разметка сниппета снята, лимит соблюдён
        core.config.assistant["search"] = {"provider": "brave"}
        no_token = await core.registry.execute("web_search", {"query": "x"}, ctx)
        assert no_token.ok is False and "BRAVE_API_KEY" in no_token.output  # секрета нет — понятный отказ, ключ не в конфигурации
        core.secrets.set("BRAVE_API_KEY", "brave-test-token-123")
        brave = await core.registry.execute("web_search", {"query": "x"}, ctx)
        assert brave.ok and brave.data["hits"][0]["url"] == "https://brave.example/a" and site.requests[-1]["headers"]["X-Subscription-Token"] == "brave-test-token-123" and "brave-test-token-123" not in brave.output
        empty = await core.registry.execute("web_search", {"query": "  "}, ctx)
        assert empty.ok is False and empty.error["code"] == "web.query"
    finally:
        await finish(core, server)
        await site.stop()


@async_test
async def test_web_tools_work_inside_the_agent_loop(isolated_home, workdir):
    site = Site()
    base = await site.start()
    core, server = await core_of(isolated_home, gw.tool_calls(("web_fetch", {"url": f"{base}/page"})), gw.text("На странице: вышла первая версия."), assistant={"web": {"allow_private": True}})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        task = core.tasks.create(goal="что нового", session_id=session.id, actor=OWNER, hidden=True)
        result = await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="Что нового на странице?", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and result.text == "На странице: вышла первая версия."
        assert "web_search" in [tool["function"]["name"] for tool in server.requests[0]["tools"]] and "web_fetch" in [tool["function"]["name"] for tool in server.requests[0]["tools"]]
        results = [event.payload for event in core.events.for_task(task.id, types=("tool_result",))]
        assert results[0]["ok"] and results[0]["trusted"] is False and "планировщик" in results[0]["text"]  # журнал: страница прочтена как недоверенные данные
    finally:
        await finish(core, server)
        await site.stop()
