"""Вход к удалённому MCP-серверу по OAuth (FR-EXT-002): обнаружение сервера авторизации, регистрация клиента, PKCE,
локальный обратный адрес, обмен кода и обновление токена.

Схема авторизации MCP (редакция протокола 2025-06-18): сервер без действующего ключа отвечает 401 и может назвать в
``WWW-Authenticate`` адрес описания защищённого ресурса; из него берётся сервер авторизации, его описание — по
``/.well-known/oauth-authorization-server``. Если сервер описания ресурса не называет (так отвечает Atlassian) — описание
сервера авторизации ищется по стандартным путям узла сервера. Клиент регистрируется динамически (RFC 7591), запрос кода
подписывается PKCE (S256), код приходит на локальный адрес ``127.0.0.1`` — страницу входа открывает браузер владельца, и
согласие даёт только человек (I-05). Клиент и токены хранятся в хранилище секретов ядра по одной записи на сервер и наружу
не отдаются (I-17): ядро лишь вставляет действующий ключ в заголовок и обновляет его, когда срок вышел.

Что проверено на настоящих системах (2026-12-05 — 06): настоящий сервер Atlassian без ключа отвечает 401; обнаружение
доведено до его настоящего описания сервера авторизации (адреса авторизации, обмена и регистрации, PKCE S256). Сам вход —
согласие в браузере владельца, обмен кода и обновление токена — на настоящем сервере не выполнялся: эти шаги проверены
тестами на имитации.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import secrets
import socket
import time
import urllib.parse
from typing import Any

from aiohttp import web

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.http import Http, HttpError

CLIENT_NAME = "chebubryator3000"
CALLBACK_PATH = "/callback"
LOGIN_WAIT_S = 300.0
DISCOVERY_TIMEOUT_S = 20.0
DONE_PAGE = "<!doctype html><html lang=ru><meta charset=utf-8><title>chebubryator3000</title><style>body{font:15px/1.6 system-ui,sans-serif;max-width:46ch;margin:12vh auto;padding:0 20px;color:#e6e6e6;background:#161616}b{color:#fff}</style><body><p><b>Вход выполнен.</b> Можно вернуться в chebubryator3000 — эта вкладка больше не нужна.</p></body></html>"
FAILED_PAGE = "<!doctype html><html lang=ru><meta charset=utf-8><title>chebubryator3000</title><style>body{font:15px/1.6 system-ui,sans-serif;max-width:46ch;margin:12vh auto;padding:0 20px;color:#e6e6e6;background:#161616}</style><body><p>Вход не удался. Вернитесь в chebubryator3000 и повторите.</p></body></html>"


class McpAuthError(Chebubryator3000Error):
    """Вход к MCP-серверу не состоялся: сервер не описывает способ входа, регистрация или обмен кода отклонены."""

    code = "mcp.auth"


def secret_name(server: str, kind: str) -> str:
    """Имя записи в хранилище секретов: ``MCP_OAUTH_<сервер>_TOKENS`` или ``…_CLIENT``."""
    stem = re.sub(r"[^A-Z0-9]+", "_", server.upper()).strip("_")
    return f"MCP_OAUTH_{stem}_{kind}"


def make_pkce() -> tuple[str, str]:
    """``(verifier, challenge)``: S256."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _bearer(challenge: str) -> str:
    """Адрес описания защищённого ресурса из ``WWW-Authenticate``."""
    match = re.search(r'resource_metadata="([^"]+)"', challenge) or re.search(r"resource_metadata=([^,\s]+)", challenge)
    return match.group(1) if match else ""


async def _metadata(http: Http, url: str) -> dict[str, Any]:
    try:
        response = await http.request("GET", url, headers={"Accept": "application/json"}, timeout=DISCOVERY_TIMEOUT_S)
    except HttpError as exc:
        raise McpAuthError(f"Описание авторизации недоступно: {url}: HTTP {exc.status}", code="mcp.auth.discovery") from exc
    except Chebubryator3000Error as exc:
        raise McpAuthError(f"Описание авторизации недоступно: {url}: {exc}", code="mcp.auth.discovery") from exc
    if response.status >= 400:
        raise McpAuthError(f"Описание авторизации недоступно: {url}: HTTP {response.status}", code="mcp.auth.discovery")
    try:
        data = json.loads(response.body) if response.body else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise McpAuthError(f"По адресу {url} — не описание авторизации (JSON-объект)", code="mcp.auth.discovery")
    return data


async def discover(http: Http, server_url: str) -> dict[str, Any]:
    """Способ входа: описание ресурса и описание сервера авторизации (с его конечными точками).

    Сервер сам называет описание ресурса в ``WWW-Authenticate``; не называет — описание ищут по стандартным адресам.
    Описания может не быть вовсе (так устроены многие настоящие серверы, в том числе Atlassian) — тогда сервером
    авторизации считается адрес самого сервера, а описание его конечных точек ищут по нему."""
    parts = urllib.parse.urlsplit(server_url)
    origin = f"{parts.scheme}://{parts.netloc}"
    challenge = ""
    try:  # без ключа сервер сам называет описание ресурса; если не называет — стандартные адреса описания
        await http.request("POST", server_url, json_body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": CLIENT_NAME, "version": "1.0.0"}}}, headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}, timeout=DISCOVERY_TIMEOUT_S)
    except HttpError as exc:
        challenge = str(exc.response.headers.get("WWW-Authenticate") or "")
    except Chebubryator3000Error:
        challenge = ""
    named = _bearer(challenge)
    path = parts.path.rstrip("/")
    candidates = ([named] if named else []) + ([f"{origin}/.well-known/oauth-protected-resource{path}"] if path else []) + [f"{origin}/.well-known/oauth-protected-resource"]
    resource: dict[str, Any] = {}
    for url in candidates:
        try:
            resource = await _metadata(http, url)
            break
        except McpAuthError:
            continue  # описания здесь нет — следующий адрес, а нет нигде — сервер авторизации ищут по адресу сервера
    servers = [str(item).rstrip("/") for item in resource.get("authorization_servers") or []] or [origin]
    for issuer in servers:
        base = urllib.parse.urlsplit(issuer)
        root = f"{base.scheme}://{base.netloc}"
        suffix = base.path.rstrip("/")
        for url in (f"{root}/.well-known/oauth-authorization-server{suffix}", f"{issuer}/.well-known/oauth-authorization-server", f"{issuer}/.well-known/openid-configuration"):
            try:
                metadata = await _metadata(http, url)
            except McpAuthError:
                continue
            if str(metadata.get("authorization_endpoint") or "") and str(metadata.get("token_endpoint") or ""):
                return {"resource": str(resource.get("resource") or server_url), "server": metadata}
    raise McpAuthError("Сервер авторизации не опубликовал описание конечных точек входа", code="mcp.auth.discovery")


def wait_text(seconds: float) -> str:
    """Сколько ждать входа — словами: «5 мин» или «30 с»."""
    return f"{int(seconds // 60)} мин" if seconds >= 60 else f"{seconds:g} с"


async def register(http: Http, server: dict[str, Any], redirect_uri: str) -> dict[str, Any]:
    """Динамическая регистрация клиента: публичный клиент с PKCE, если сервер их принимает."""
    endpoint = str(server.get("registration_endpoint") or "")
    if not endpoint:
        raise McpAuthError("Сервер авторизации не принимает регистрацию клиентов: у него нет registration_endpoint", code="mcp.auth.registration")
    methods = [str(item) for item in server.get("token_endpoint_auth_methods_supported") or []]
    method = "none" if not methods or "none" in methods else "client_secret_post" if "client_secret_post" in methods else methods[0]
    body = {"client_name": CLIENT_NAME, "redirect_uris": [redirect_uri], "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], "token_endpoint_auth_method": method}
    try:
        response = await http.request("POST", endpoint, json_body=body, headers={"Accept": "application/json"}, timeout=DISCOVERY_TIMEOUT_S)
    except Chebubryator3000Error as exc:
        raise McpAuthError(f"Регистрация клиента не удалась: {exc}", code="mcp.auth.registration") from exc
    if response.status >= 400:
        raise McpAuthError(f"Регистрация клиента не удалась: HTTP {response.status}: {response.text()[:200]}", code="mcp.auth.registration")
    data = response.json() if response.body else None
    if not isinstance(data, dict) or not data.get("client_id"):
        raise McpAuthError("Регистрация клиента не удалась: сервер не вернул client_id", code="mcp.auth.registration")
    return {"client_id": str(data["client_id"]), "client_secret": str(data.get("client_secret") or ""), "method": method}


def authorization_url(server: dict[str, Any], client: dict[str, Any], *, redirect_uri: str, state: str, verifier: str, resource: str) -> str:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    params = {"response_type": "code", "client_id": client["client_id"], "redirect_uri": redirect_uri, "state": state, "code_challenge": challenge, "code_challenge_method": "S256", "resource": resource}
    return str(server["authorization_endpoint"]) + "?" + urllib.parse.urlencode(params)


class CallbackServer:
    """Локальный обратный адрес: ждёт код от сервера авторизации на ``127.0.0.1`` (петля, не наружу). ``port`` можно
    задать заранее — тогда слушается он (клиент зарегистрирован на этот адрес), иначе система выберет свободный."""

    def __init__(self, port: int = 0) -> None:
        self.port = port
        self._runner: web.AppRunner | None = None
        self._result: asyncio.Future[tuple[str, str]] | None = None

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.port}{CALLBACK_PATH}"

    async def start(self) -> None:
        if not self.port:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:  # свободный порт выбирает система
                probe.bind(("127.0.0.1", 0))
                self.port = int(probe.getsockname()[1])
        app = web.Application()
        app.router.add_get(CALLBACK_PATH, self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        try:
            await web.TCPSite(self._runner, "127.0.0.1", self.port).start()
        except OSError as exc:
            await self._runner.cleanup()
            self._runner = None
            raise McpAuthError(f"Локальный адрес входа http://127.0.0.1:{self.port} занят другим процессом", code="mcp.auth.port") from exc
        self._result = asyncio.get_running_loop().create_future()

    async def wait(self, timeout_s: float) -> tuple[str, str]:
        """``(код, state)``; пустой код — вход отменён или состояние запроса не совпало."""
        assert self._result is not None
        return await asyncio.wait_for(asyncio.shield(self._result), timeout_s)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
        self._runner = None

    async def _handle(self, request: web.Request) -> web.Response:
        assert self._result is not None
        query = request.query
        if query.get("error") or not query.get("code"):
            if not self._result.done():
                self._result.set_result(("", ""))
            return web.Response(text=FAILED_PAGE, content_type="text/html")
        if not self._result.done():
            self._result.set_result((str(query.get("code") or ""), str(query.get("state") or "")))
        return web.Response(text=DONE_PAGE, content_type="text/html")


async def exchange(http: Http, server: dict[str, Any], client: dict[str, Any], *, code: str, verifier: str, redirect_uri: str, resource: str, refresh_token: str = "") -> dict[str, Any]:
    """Код на токены или обновление по refresh-токену; возвращается запись ``{access_token, refresh_token, expires_at}``."""
    data: dict[str, str] = {"grant_type": "refresh_token" if refresh_token else "authorization_code", "client_id": client["client_id"], "resource": resource}
    if refresh_token:
        data["refresh_token"] = refresh_token
    else:
        data.update(code=code, code_verifier=verifier, redirect_uri=redirect_uri)
    if client.get("client_secret") and client.get("method") != "none":
        data["client_secret"] = str(client["client_secret"])
    try:
        response = await http.request("POST", str(server["token_endpoint"]), data=urllib.parse.urlencode(data), headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, timeout=DISCOVERY_TIMEOUT_S)
    except Chebubryator3000Error as exc:
        raise McpAuthError(f"Обмен кода на токены не удался: {exc}", code="mcp.auth.token") from exc
    if response.status >= 400:
        detail = ""
        try:
            body = response.json() if response.body else {}
            detail = str((body or {}).get("error_description") or (body or {}).get("error") or "")
        except ValueError:
            detail = response.text()[:200]
        raise McpAuthError("Обмен кода на токены не удался" + (f": {detail[:200]}" if detail else f": HTTP {response.status}"), code="mcp.auth.token")
    tokens = response.json() if response.body else None
    if not isinstance(tokens, dict) or not tokens.get("access_token"):
        raise McpAuthError("Сервер авторизации не вернул токен доступа", code="mcp.auth.token")
    return {"access_token": str(tokens["access_token"]), "refresh_token": str(tokens.get("refresh_token") or refresh_token), "expires_at": time.time() + int(tokens.get("expires_in") or 3600)}


def valid(tokens: dict[str, Any] | None, *, margin_s: float = 60.0) -> bool:
    """Токен доступа действует ещё как бы ``margin_s`` секунд; испорченная запись — как отсутствие токена."""
    if not isinstance(tokens, dict):
        return False
    return bool(tokens.get("access_token") and float(tokens.get("expires_at") or 0) > time.time() + margin_s)


__all__ = ["CALLBACK_PATH", "LOGIN_WAIT_S", "CallbackServer", "McpAuthError", "authorization_url", "discover", "exchange", "make_pkce", "register", "secret_name", "valid", "wait_text"]
