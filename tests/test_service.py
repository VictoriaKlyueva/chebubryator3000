"""Процесс ядра и веб-адаптер (ADR-0002, FR-UI-004, FR-UI-014): HTTP/SSE поверх CoreApi, токен, файл конечной точки,
RemoteCore — тот же контракт через HTTP; страница, файлы артефактов, вебхуки."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from typing import Any

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from chebubryator3000.core.api import CoreApi
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import NotFound
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.remote import RemoteCore
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.service import CoreAlreadyRunning, CoreService, connect, read_endpoint, running_endpoint, stop_daemon
from chebubryator3000.web.page import HTML
from chebubryator3000.web.server import create_app
from tests.support import async_test, write
from tests.test_gateway import CATALOG
from tests.test_loop import finish

TOKEN = "секрет-ядра"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BUILTINS = {"classic-agent", "strict-gitflow", "personal-assistant", "reference-automaton"}


async def core_of(home, *replies: dict[str, Any]) -> tuple[CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.enqueue(*replies)
    data: dict[str, Any] = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    return CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG)), server


def config_of(url: str) -> dict[str, Any]:
    return {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}, "web": {"host": "127.0.0.1", "port": 0}}


# --- адаптер: токен, страница, SSE, файлы --------------------------------------------------------------------------------


@async_test
async def test_web_adapter_requires_a_token_streams_sse_and_serves_artifacts(isolated_home, workdir):
    """Веб — второй канал рядом с CLI: токен, поток событий SSE, выдача файлов и артефактов (FR-UI-001, FR-UI-007)."""
    core, server = await core_of(isolated_home, gw.tool_calls(("shell", {"command": "frobnicate-all --yes"})), gw.text("Не буду"))
    api = CoreApi(core)
    client = TestClient(TestServer(create_app(api, token=TOKEN)))
    try:
        await client.start_server()
        health = await client.get("/health")
        assert health.status == 200 and (await health.json())["name"] == "chebubryator3000"
        page = await client.get("/")
        text = await page.text()
        assert page.status == 200 and "<title>chebubryator3000" in text and ">chebubryator3000</h1>" in text  # имя — в заголовке и во вкладке (FR-UI-002)
        assert "Content-Security-Policy" in page.headers and "script-src 'self'" in page.headers["Content-Security-Policy"] and "<script type=\"module\" src=\"/static/app.js\">" in text  # без inline-скриптов (FR-UI-018)
        for asset in ("/static/app.css", "/static/app.js", "/static/lib.js", "/static/views/chat.js", "/static/favicon.svg", "/favicon.ico"):
            served = await client.get(asset)
            assert served.status == 200 and await served.read(), asset
        assert (await client.get("/static/app.css")).content_type == "text/css" and (await client.get("/static/views/chat.js")).content_type == "text/javascript"
        assert (await client.get("/static/app.js", headers={"If-None-Match": (await client.get("/static/app.js")).headers["ETag"]})).status == 304
        traversal = await client.get("/static/..%2F..%2Fpyproject.toml")
        assert traversal.status == 404 and (await traversal.json())["error"]["code"] == "static.missing"  # путь не выходит за каталог статики
        denied = await client.get("/api/status")
        assert denied.status == 401 and (await denied.json())["error"]["code"] == "auth.required"
        assert (await client.get("/api/status", headers={"Authorization": "Bearer не-тот"})).status == 401
        ok = await client.get("/api/status", headers=AUTH)
        assert ok.status == 200 and (await ok.json())["name"] == "chebubryator3000"
        assert (await (await client.get("/api/status?token=" + TOKEN)).json())["version"]  # EventSource не умеет заголовки: токен в адресе

        created = await client.post("/api/sessions", json={"cwd": str(workdir), "interface": "web", "title": "Веб"}, headers=AUTH)
        session = await created.json()
        assert created.status == 200 and session["title"] == "Веб"
        started = await (await client.post(f"/api/sessions/{session['id']}/messages", json={"text": "Запусти"}, headers=AUTH)).json()
        waiting = await (await client.get(f"/api/interactions/wait?session_id={session['id']}&token={TOKEN}")).json()
        assert waiting["type"] == "approval"
        decided = await client.post(f"/api/interactions/{waiting['id']}/approve", json={"decision": "deny", "interface": "web"}, headers=AUTH)
        assert decided.status == 200 and (await decided.json())["answer"]["decision"] == "deny"

        response = await client.get(f"/api/sessions/{session['id']}/events?run_id={started['run_id']}", headers=AUTH)
        assert response.status == 200 and response.content_type == "text/event-stream", await response.text()
        body = await response.text()
        events = [json.loads(line[6:]) for line in body.split("\n") if line.startswith("data: ")]
        assert events[-1]["type"] == "eof" and events[0]["type"] == "task" and events[-2]["type"] == "run" and events[-2]["payload"]["kind"] == "finished"
        assert any(event["type"] == "delta" for event in events) and "event: delta\n" in body  # поток текста — переходные события

        write(workdir / "report.html", "<script>alert(1)</script>")
        write(workdir / "notes.txt", "заметка")
        attachment = await client.get(f"/api/sessions/{session['id']}/files?path=report.html&token={TOKEN}")
        assert attachment.status == 200 and attachment.content_type == "application/octet-stream" and "attachment" in attachment.headers["Content-Disposition"]  # HTML рабочей области не исполнится на адресе интерфейса
        plain = await client.get(f"/api/sessions/{session['id']}/files?path=notes.txt&token={TOKEN}")
        assert await plain.read() == "заметка".encode("utf-8") and plain.headers["X-Content-Type-Options"] == "nosniff"
        outside = await client.get(f"/api/sessions/{session['id']}/files?path=..%2F..%2Fsecret.txt&token={TOKEN}")
        assert outside.status == 404 and (await outside.json())["error"]["code"] == "file.missing"  # путь не выходит за папку сессии
        uploaded = await client.put(f"/api/sessions/{session['id']}/files?name=входящий.txt&token={TOKEN}", data="привет".encode("utf-8"))
        assert uploaded.status == 200 and json.loads(await uploaded.text())["path"] == ".chebubryator3000/inbox/входящий.txt" and (workdir / ".chebubryator3000" / "inbox" / "входящий.txt").read_bytes() == "привет".encode("utf-8")

        missing = await client.get("/api/sessions/ses_нет", headers=AUTH)
        assert missing.status == 404 and "error" in await missing.json()
        broken = await client.post("/api/sessions", data="не json", headers={**AUTH, "Content-Type": "application/json"})
        assert broken.status == 400
        hook = await client.post("/hooks/github", json={"action": "opened"})  # без токена: подпись проверяет триггер
        assert hook.status in (404, 409) and (await hook.json())["error"]["code"] == "trigger.disabled"
    finally:
        await client.close()
        await finish(core, server)


def test_page_keeps_the_name_and_inserts_core_text_only_as_text():
    assert '<h1 class="brand">' in HTML and ">chebubryator3000</h1>" in HTML
    assert HTML.count("<script") == 1 and "<style" not in HTML and " onclick=" not in HTML and " onload=" not in HTML  # разметка страницы без inline-кода; текст ядра — через textContent


# --- процесс ядра и RemoteCore -------------------------------------------------------------------------------------------


def test_remote_core_repeats_every_method_of_the_contract():
    async_calls = lambda member: inspect.iscoroutinefunction(member) or inspect.isasyncgenfunction(member)  # noqa: E731 - поток событий — асинхронный генератор
    local = {name: inspect.signature(member) for name, member in inspect.getmembers(CoreApi, predicate=async_calls) if not name.startswith("_")}
    remote = {name: inspect.signature(member) for name, member in inspect.getmembers(RemoteCore, predicate=async_calls) if not name.startswith("_") and name != "close"}
    assert set(remote) - set(local) == {"shutdown"} and {name: remote[name] for name in local} == local  # новый интерфейс — тот же контракт (FR-UI-004)


@async_test
async def test_core_service_runs_the_daemon_endpoint_file_and_remote_client(isolated_home, workdir):
    mock = gw.MockGateway(embed_dim=32)
    url = await mock.start()
    try:
        assert read_endpoint(isolated_home) is None and await running_endpoint(isolated_home) is None
        with pytest.raises(NotFound) as offline:
            await connect(isolated_home, launch=False)
        assert offline.value.code == "core.offline"
        mock.enqueue(gw.text("Ответ из ядра"), gw.text("Есть"))
        service = CoreService(CoreConfig.from_dict(config_of(url), home=isolated_home), runtime=LocalRuntime())
        info = await service.start()
        try:
            assert info["url"].startswith("http://127.0.0.1:") and info["token"] and info["pid"] > 0 and "interrupted_runs" in info["recovered"]
            endpoint = read_endpoint(isolated_home)
            assert endpoint["url"] == info["url"] and endpoint["token"] == info["token"] and isolated_home.pid_file.read_text().strip() == str(info["pid"])
            with pytest.raises(CoreAlreadyRunning):  # второй экземпляр над тем же журналом не запускается
                await CoreService(CoreConfig.from_dict(config_of(url), home=isolated_home), runtime=LocalRuntime()).start()
            core = await connect(isolated_home, timeout_s=30.0)
            try:
                assert (await core.status())["name"] == "chebubryator3000" and await core.secrets() == []
                session = await core.create_session(cwd=str(workdir), interface="cli", title="Из CLI")
                started = await core.submit_message(session["id"], "Привет", interface="cli")
                events = [event async for event in core.stream(session["id"], run_id=started["run_id"])]
                final = await core.wait_run(started["run_id"], timeout_s=30)
                assert final["text"] == "Ответ из ядра" and events[-1]["type"] == "run" and events[-1]["payload"]["kind"] == "finished"  # после eof поток закончился сам
                history = await core.history(session["id"], types=("message",))
                assert [event["payload"]["text"] for event in history] == ["Привет", "Ответ из ядра"]  # удалённый клиент видит то же, что локальный
                with pytest.raises(NotFound) as missing:
                    await core.get_session("ses_нет")
                assert missing.value.code
                notification = await core.notify("reminder", "Пора", session_id=session["id"])
                assert notification["kind"] == "reminder" and (await core.notifications(unread=True))[0]["id"] == notification["id"]
                assert {row["id"] for row in await core.frameworks(session_id=session["id"])} == BUILTINS
                assert await core.dashboard(days=2) and await core.turns(session["id"]) and await core.rules(session["id"]) == [] and await core.projects() == []
                second = await core.submit_message(session["id"], "Ещё", interface="cli")
                assert (await core.wait_run(second["run_id"]))["text"] == "Есть"
                await core.shutdown()
            finally:
                await core.close()
            await asyncio.wait_for(service.wait(), 30)
        finally:
            await service.stop()
        assert read_endpoint(isolated_home) is None and not isolated_home.pid_file.exists()  # остановленное ядро не оставляет ложной конечной точки
        assert await stop_daemon(isolated_home) == {"stopped": False, "reason": "not-running"}
    finally:
        await mock.stop()


@async_test
async def test_endpoint_is_trusted_only_while_the_daemon_answers(isolated_home):
    write(isolated_home.endpoint_file, '{"url": "http://127.0.0.1:9/", "token": "старый", "pid": 1}')
    assert read_endpoint(isolated_home)["token"] == "старый" and await running_endpoint(isolated_home) is None  # файл остался, ядра нет
    write(isolated_home.endpoint_file, "{не json")
    assert read_endpoint(isolated_home) is None
