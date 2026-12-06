"""Вход к MCP-серверу через браузер по OAuth (FR-EXT-002, FR-UI-026): обнаружение способа входа, регистрация клиента,
PKCE и состояние запроса, ключи — только в хранилище секретов (I-17), обновление по refresh-токену, отказ на каждом
шаге — с именем шага. Сервер, сервер авторизации и согласие владельца — подставные: настоящий браузер не открывается.
Схема имитации сверена с опубликованным описанием Atlassian (Jira, Confluence)."""

from __future__ import annotations

import asyncio
import json
import time
import urllib.parse
from typing import Any

import aiohttp
import pytest

from chebubryator3000.core.api import CoreApi
from chebubryator3000.core.errors import NotFound
from chebubryator3000.core.http import Http
from chebubryator3000.core.mcp import oauth, service
from chebubryator3000.core.mcp.oauth import McpAuthError
from tests.mcp_oauth_server import OAuthMcpServer, RefusingMcp, pkce_challenge, tokens_of
from tests.support import async_test
from tests.test_mcp import context, core_of

TOKENS = oauth.secret_name("cloud", "TOKENS")
CLIENT = oauth.secret_name("cloud", "CLIENT")


async def started(server: OAuthMcpServer) -> OAuthMcpServer:
    await server.start()
    return server


def consenter(monkeypatch: pytest.MonkeyPatch, server: OAuthMcpServer, *, state: str | None = None, cancel: bool = False) -> list[str]:
    """Заглушка браузера владельца: открывает страницу входа, затем «даёт согласие» — обратный адрес получает код
    (``cancel`` — владелец отказал, ``state`` — подмена состояния запроса). Возвращает тексты показанных страниц."""
    pages: list[str] = []

    async def owner(url: str) -> None:
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        async with aiohttp.ClientSession() as browser:
            async with browser.get(url) as page:
                pages.append(f"страница входа: {page.status}")
            answer = {"error": "access_denied"} if cancel else {"code": server.issue(url, state=state), "state": server.last_state}
            async with browser.get(query["redirect_uri"], params=answer) as back:
                pages.append(await back.text())

    def open_browser(url: str) -> bool:
        asyncio.get_running_loop().create_task(owner(url))
        return True

    monkeypatch.setattr(service.webbrowser, "open", open_browser)
    return pages


async def cloud_tools(core: Any, session: Any, workdir: Any) -> list[str]:
    return [tool.name for tool in await core.mcp.prepare(session.id, root=workdir) if tool.namespace == "mcp:cloud"]


# --- вход целиком ---------------------------------------------------------------------------------------------------------


@async_test
async def test_login_goes_through_the_browser_and_keeps_the_keys_only_in_the_secret_store(isolated_home, workdir, monkeypatch):
    """Без ключа сервер отказывает и называет способ входа; ядро регистрирует публичный клиент с PKCE, открывает
    владельцу страницу входа, принимает код на петлю и меняет его на ключи. Ключи живут в хранилище секретов и уходят
    наружу только заголовком запроса к серверу (I-17); согласие даёт человек на странице сервера (I-05)."""
    server = await started(OAuthMcpServer(issuer_path="/idp"))  # описание ресурса названо в заголовке, сервер авторизации — на своём пути
    core = await core_of(isolated_home)
    try:
        api = CoreApi(core)
        added = await api.admin("mcp", "add", {"server": {"name": "cloud", "url": server.url, "auth": "oauth"}})
        assert added["connected"] is False and added["logged_in"] is False and added["has_refresh"] is False and "требует входа" in added["error"]
        pages = consenter(monkeypatch, server)
        result = await api.admin("mcp", "login", {"name": "cloud", "browser": True})
        assert result["ok"] and result["name"] == "cloud" and result["tools"] == ["whoami"] and result["error"] == "" and result["login_url"].startswith(server.origin + "/authorize?")
        assert pages == ["страница входа: 200", oauth.DONE_PAGE]
        assert server.seen[:2] == ["", ""] and set(server.seen[2:]) == {"Bearer acc-1"}  # без ключа: подключение после добавления и обнаружение; затем — только с ключом
        assert [message["method"] for message in server.mcp_requests] == ["initialize", "notifications/initialized", "tools/list", "resources/list", "prompts/list"]  # как положено по протоколу
        (registration,) = server.registrations
        assert registration["client_name"] == "chebubryator3000" and registration["token_endpoint_auth_method"] == "none" and registration["grant_types"] == ["authorization_code", "refresh_token"] and registration["response_types"] == ["code"]
        redirect = registration["redirect_uris"][0]
        assert urllib.parse.urlsplit(redirect).hostname == "127.0.0.1" and urllib.parse.urlsplit(redirect).path == "/callback"  # адрес возврата — петля, не наружу
        record = tokens_of(core.secrets.get(CLIENT))
        asked = server.authorize_hits[-1]
        assert asked["response_type"] == "code" and asked["client_id"] == record["client"]["client_id"] and asked["redirect_uri"] == redirect and asked["resource"] == server.url
        assert asked["code_challenge_method"] == "S256" and len(asked["code_challenge"]) == 43 and len(asked["state"]) >= 32  # PKCE и непредсказуемое состояние запроса
        (exchange,) = server.token_requests
        assert exchange["grant_type"] == "authorization_code" and exchange["code"] == "code-1" and exchange["client_id"] == record["client"]["client_id"] and exchange["redirect_uri"] == redirect and exchange["resource"] == server.url
        assert len(exchange["code_verifier"]) >= 43 and pkce_challenge(exchange["code_verifier"]) == asked["code_challenge"] and "client_secret" not in exchange  # сервер сверил verifier с challenge
        tokens = tokens_of(core.secrets.get(TOKENS))
        assert tokens["access_token"] == "acc-1" and tokens["refresh_token"] == "ref-1" and oauth.valid(tokens) and tokens["expires_at"] > time.time() + 3500
        assert record["issuer"] == server.issuer and record["port"] == urllib.parse.urlsplit(redirect).port and record["resource"] == server.url and record["authorization_server"]["token_endpoint"] == server.origin + "/token"
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        for shown in (isolated_home.config_file.read_text("utf-8"), json.dumps(await api.admin("mcp", "servers")), json.dumps(await api.admin("config", "get")), json.dumps(await api.audit(limit=50), default=str), json.dumps(await api.history(session.id, raw=True), default=str)):
            assert "acc-1" not in shown and "ref-1" not in shown, shown[:200]  # ключи не попадают ни в конфигурацию, ни в интерфейс, ни в аудит, ни в журнал (I-17)
        row = {item["name"]: item for item in await api.admin("mcp", "servers")}["cloud"]
        assert row["connected"] and row["logged_in"] and row["has_refresh"] and row["tools"] == ["whoami"] and row["error"] == ""
        assert await cloud_tools(core, session, workdir) == ["cloud__whoami"]
        answer = await core.registry.execute("cloud__whoami", {}, context(core, workdir, session))
        assert answer.ok and "вошёл как владелец-1" in answer.output and '<untrusted-content source="mcp:cloud">' in answer.output and "acc-1" not in answer.output  # вывод сервера — недоверенные данные (I-08)

        again = await api.admin("mcp", "login", {"name": "cloud"})  # повторный вход: та же регистрация, тот же обратный адрес
        assert again["ok"] and len(server.registrations) == 1 and tokens_of(core.secrets.get(CLIENT))["port"] == record["port"] and tokens_of(core.secrets.get(TOKENS))["access_token"] == "acc-2"
        server.issuer_path = "/idp2"  # сервер сменил сервер авторизации — регистрацию пройти заново
        moved = await api.admin("mcp", "login", {"name": "cloud"})
        assert moved["ok"] and len(server.registrations) == 2 and tokens_of(core.secrets.get(CLIENT))["issuer"] == server.issuer and tokens_of(core.secrets.get(TOKENS))["access_token"] == "acc-3"
        assert await api.admin("mcp", "logout", {"name": "cloud"}) == {"name": "cloud", "forgotten": True}
        assert core.secrets.get(TOKENS) is None and tokens_of(core.secrets.get(CLIENT))["client"] and [row["connected"] for row in await api.admin("mcp", "servers") if row["name"] == "cloud"] == [False]
        assert await api.admin("mcp", "logout", {"name": "cloud"}) == {"name": "cloud", "forgotten": False}
    finally:
        await core.close()
        await server.stop()


@async_test
async def test_an_expired_key_is_renewed_by_the_refresh_token_and_a_revoked_one_asks_to_log_in_again(isolated_home, workdir, monkeypatch):
    """Схема как у Atlassian: без описания ресурса, сервер авторизации — тот же адрес, конечные точки под своим
    префиксом. Срок ключа вышел — обновление по refresh-токену и один повтор; заранее — без отказа сервера; refresh
    отозван — ключи забываются и владелец видит, что нужно войти снова."""
    server = await started(OAuthMcpServer(mcp_path="/v1/mcp", api_path="/v1", named_metadata=False))
    core = await core_of(isolated_home)
    try:
        api = CoreApi(core)
        await api.admin("mcp", "add", {"server": {"name": "cloud", "url": server.url, "auth": "oauth"}})
        consenter(monkeypatch, server)
        first = await api.admin("mcp", "login", {"name": "cloud"})
        assert first["ok"] and tokens_of(core.secrets.get(CLIENT))["authorization_server"]["token_endpoint"] == server.origin + "/v1/token" and tokens_of(core.secrets.get(CLIENT))["resource"] == server.url
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        assert await cloud_tools(core, session, workdir) == ["cloud__whoami"]

        server.expire()  # срок ключа на сервере вышел; refresh ещё действует
        await core.mcp.forget("cloud")
        used = server.seen.count("Bearer acc-1")
        assert await cloud_tools(core, session, workdir) == ["cloud__whoami"]
        fresh = tokens_of(core.secrets.get(TOKENS))
        assert fresh["access_token"] == "acc-2" and fresh["refresh_token"] == "ref-2" and server.token_requests[-1]["grant_type"] == "refresh_token" and server.token_requests[-1]["refresh_token"] == "ref-1"
        assert server.seen.count("Bearer acc-1") == used + 1 and server.seen.count("Bearer acc-2") >= 4  # один отказ со старым ключом, затем инициализация и списки с новым

        core.secrets.set(TOKENS, json.dumps({**fresh, "expires_at": time.time() - 5}))  # срок истёк по времени ядра — обновляется заранее
        await core.mcp.forget("cloud")
        used = server.seen.count("Bearer acc-2")
        assert await cloud_tools(core, session, workdir) == ["cloud__whoami"] and server.token_requests[-1]["refresh_token"] == "ref-2"
        assert tokens_of(core.secrets.get(TOKENS))["access_token"] == "acc-3" and server.seen.count("Bearer acc-2") == used and server.seen.count("Bearer acc-3") >= 4  # со старым ключом к серверу не ходили

        server.refresh_ok = False
        server.expire()  # сервер отозвал refresh: вход нужно повторить
        await core.mcp.forget("cloud")
        assert await cloud_tools(core, session, workdir) == []
        assert core.secrets.get(TOKENS) is None and tokens_of(core.secrets.get(CLIENT))["client"]
        row = {item["name"]: item for item in await api.admin("mcp", "servers")}["cloud"]
        assert row["connected"] is False and row["logged_in"] is False and row["has_refresh"] is False and "требует входа" in row["error"]
        consenter(monkeypatch, server)
        server.refresh_ok = True
        assert (await api.admin("mcp", "login", {"name": "cloud"}))["ok"] and await cloud_tools(core, session, workdir) == ["cloud__whoami"] and len(server.registrations) == 1
    finally:
        await core.close()
        await server.stop()


@async_test
async def test_login_failures_are_named_and_leave_no_half_finished_login(isolated_home, monkeypatch):
    """Отказ владельца, подмена состояния, так и не открытая страница, сломанный обмен, недоступная регистрация,
    отсутствие описания входа, занятый обратный адрес — каждый назван своим кодом; ключей наполовину не бывает."""
    server = await started(OAuthMcpServer())
    core = await core_of(isolated_home)
    try:
        api = CoreApi(core)
        await api.admin("mcp", "add", {"server": {"name": "cloud", "url": server.url, "auth": "oauth"}})
        consenter(monkeypatch, server, state="подменённое-состояние")
        forged = await api.admin("mcp", "login", {"name": "cloud"})
        assert forged["ok"] is False and "состояние запроса не совпало" in forged["error"] and server.token_requests == [] and core.secrets.get(TOKENS) is None
        pages = consenter(monkeypatch, server, cancel=True)
        refused = await api.admin("mcp", "login", {"name": "cloud"})
        assert refused["ok"] is False and "не вернул код" in refused["error"] and oauth.FAILED_PAGE in pages and server.token_requests == [] and core.secrets.get(TOKENS) is None
        late = await core.mcp.login("cloud", timeout_s=0.3, open_browser=False)
        assert late == {"ok": False, "name": "cloud", "login_url": late["login_url"], "browser": False, "error": "Вход не завершён за 0.3 с. Откройте ссылку ещё раз и войдите."} and late["login_url"].startswith(server.origin + "/authorize?")
        consenter(monkeypatch, server)  # обратный адрес после таймаута свободен — вход проходит
        server.token_status = 500
        with pytest.raises(McpAuthError) as broken:
            await api.admin("mcp", "login", {"name": "cloud"})
        assert broken.value.code == "mcp.auth.token" and "сервер авторизации сломался" in str(broken.value) and core.secrets.get(TOKENS) is None
        server.token_status = 200
        assert (await api.admin("mcp", "login", {"name": "cloud"}))["ok"] and tokens_of(core.secrets.get(TOKENS))["access_token"] == "acc-1"

        for variant, note in (("rejected", "Регистрация клиента не удалась"), ("unsupported", "не принимает регистрацию клиентов")):
            other = await started(OAuthMcpServer(registration=variant, mcp_path="/other/mcp"))
            try:
                await api.admin("mcp", "add", {"server": {"name": f"srv-{variant}", "url": other.url, "auth": "oauth"}})
                with pytest.raises(McpAuthError) as unregistered:
                    await core.mcp.login(f"srv-{variant}", open_browser=False)
                assert unregistered.value.code == "mcp.auth.registration" and note in str(unregistered.value) and core.secrets.get(oauth.secret_name(f"srv-{variant}", "CLIENT")) is None
            finally:
                await other.stop()
        silent = RefusingMcp(401, 'Bearer realm="OAuth", error="invalid_token"')
        await silent.start()
        try:
            await api.admin("mcp", "add", {"server": {"name": "mute", "url": silent.url, "auth": "oauth"}})
            with pytest.raises(McpAuthError) as undescribed:
                await core.mcp.login("mute", open_browser=False)
            assert undescribed.value.code == "mcp.auth.discovery" and "не опубликовал описание" in str(undescribed.value)
        finally:
            await silent.stop()
        taken = oauth.CallbackServer(0)
        await taken.start()
        try:
            record = tokens_of(core.secrets.get(CLIENT))
            core.secrets.set(CLIENT, json.dumps({**record, "port": taken.port}))
            with pytest.raises(McpAuthError) as busy:
                await core.mcp.login("cloud", open_browser=False)
            assert busy.value.code == "mcp.auth.port" and "занят другим процессом" in str(busy.value)
        finally:
            await taken.stop()
        with pytest.raises(NotFound) as wrong:
            await core.mcp.login("no-such-server", open_browser=False)
        assert wrong.value.code == "mcp.server-not-found"
    finally:
        await core.close()
        await server.stop()


# --- составные части схемы ------------------------------------------------------------------------------------------------


def test_oauth_primitives():
    assert oauth.secret_name("jira.cloud-prod", "TOKENS") == "MCP_OAUTH_JIRA_CLOUD_PROD_TOKENS" and oauth.LOGIN_WAIT_S == 300
    verifier, challenge = oauth.make_pkce()
    assert len(verifier) >= 43 and pkce_challenge(verifier) == challenge and oauth.make_pkce()[0] != verifier
    now = time.time()
    assert oauth.valid({"access_token": "a", "expires_at": now + 120}) and not oauth.valid({"access_token": "a", "expires_at": now + 30}) and not oauth.valid({"access_token": "a"}) and not oauth.valid(None) and not oauth.valid("не объект")
    url = oauth.authorization_url({"authorization_endpoint": "https://as.example/authorize"}, {"client_id": "cid"}, redirect_uri="http://127.0.0.1:1234/callback", state="st", verifier=verifier, resource="https://mcp.example/mcp")
    assert urllib.parse.urlsplit(url).netloc == "as.example" and dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query)) == {"response_type": "code", "client_id": "cid", "redirect_uri": "http://127.0.0.1:1234/callback", "state": "st", "code_challenge": challenge, "code_challenge_method": "S256", "resource": "https://mcp.example/mcp"}
    assert oauth.wait_text(300) == "5 мин" and oauth.wait_text(90) == "1 мин" and oauth.wait_text(0.5) == "0.5 с"
    assert "Вход выполнен" in oauth.DONE_PAGE and "Вход не удался" in oauth.FAILED_PAGE and "127.0.0.1" not in oauth.DONE_PAGE


@async_test
async def test_the_client_is_registered_the_way_the_server_accepts_and_the_exchange_carries_what_it_needs(isolated_home):
    """Публичный клиент с PKCE — если сервер его принимает; иначе — с общим секретом. Обмен кода подписывается verifier,
    обновление — refresh-токеном; секрет клиента уходит только confidential-клиентом."""
    http = Http()
    try:
        for methods, expected in ((["client_secret_basic", "client_secret_post", "none"], "none"), (["client_secret_basic", "client_secret_post"], "client_secret_post"), (["client_secret_basic"], "client_secret_basic"), ([], "none")):
            server = OAuthMcpServer()
            server.auth_methods = methods
            await server.start()
            try:
                record = await oauth.register(http, server.metadata, "http://127.0.0.1:4321/callback")
                assert record["method"] == expected and record["client_id"].startswith("cid-") and record["client_secret"] == "" and server.registrations[-1]["token_endpoint_auth_method"] == expected
            finally:
                await server.stop()
        server = await started(OAuthMcpServer())
        try:
            client = {"client_id": "cid-x", "client_secret": "sec-x", "method": "client_secret_post"}
            server.clients["cid-x"] = {"redirect_uris": ["http://127.0.0.1:4321/callback"]}
            verifier, _challenge = oauth.make_pkce()
            asked = oauth.authorization_url(server.metadata, client, redirect_uri="http://127.0.0.1:4321/callback", state="s", verifier=verifier, resource=server.url)
            tokens = await oauth.exchange(http, server.metadata, client, code=server.issue(asked), verifier=verifier, redirect_uri="http://127.0.0.1:4321/callback", resource=server.url)
            assert tokens["access_token"] in server.valid and server.token_requests[-1]["client_secret"] == "sec-x" and server.token_requests[-1]["resource"] == server.url
            renewed = await oauth.exchange(http, server.metadata, client, code="", verifier="", redirect_uri="", resource=server.url, refresh_token=tokens["refresh_token"])
            assert renewed["access_token"] != tokens["access_token"] and renewed["refresh_token"] != tokens["refresh_token"] and server.token_requests[-1]["grant_type"] == "refresh_token"
            with pytest.raises(McpAuthError) as reused:  # код одноразовый: второй раз тот же код не обменивается
                await oauth.exchange(http, server.metadata, client, code="code-1", verifier=verifier, redirect_uri="http://127.0.0.1:4321/callback", resource=server.url)
            assert reused.value.code == "mcp.auth.token" and "код не подходит" in str(reused.value)  # причина отказа сервера — в тексте ошибки
            server.refresh_ok = False
            with pytest.raises(McpAuthError) as revoked:
                await oauth.exchange(http, server.metadata, client, code="", verifier="", redirect_uri="", resource=server.url, refresh_token=renewed["refresh_token"])
            assert revoked.value.code == "mcp.auth.token" and "отозван" in str(revoked.value)
        finally:
            await server.stop()
        server = await started(OAuthMcpServer(mcp_path="/v1/mcp", api_path="/v1", named_metadata=False))
        try:
            found = await oauth.discover(http, server.url)
            assert found == {"resource": server.url, "server": server.metadata} and found["server"]["issuer"] == server.origin and found["server"]["authorization_endpoint"] == server.origin + "/v1/authorize"  # как у Atlassian: без описания ресурса
        finally:
            await server.stop()
    finally:
        await http.close()
