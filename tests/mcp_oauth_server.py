"""Подставной MCP-сервер с входом по OAuth и его сервер авторизации — имитация в процессе теста.

Схема — как у настоящих серверов с входом через браузер (сверена с опубликованным описанием Atlassian): без ключа
сервер отвечает 401 и называет способ входа в ``WWW-Authenticate``; описание защищённого ресурса лежит по адресу из
``resource_metadata`` (или его нет — тогда сервер авторизации ищут по адресу самого сервера); клиент регистрируется
динамически, код подписывается PKCE (S256), токены обмениваются и обновляются. Согласие владельца в тесте даёт сам
тест: он открывает обратный адрес с кодом — как страница входа перенаправляла бы браузер.
"""

from __future__ import annotations

import base64
import hashlib
import json
import urllib.parse
from typing import Any

from aiohttp import web


class OAuthMcpServer:
    """Один aiohttp-сервер: MCP по адресу ``mcp_path`` (по ключу), описание ресурса, сервер авторизации, регистрация."""

    def __init__(self, *, mcp_path: str = "/mcp", named_metadata: bool = True, issuer_path: str = "", api_path: str = "", registration: str = "open", expires_in: int = 3600) -> None:
        self.mcp_path = mcp_path
        self.named_metadata = named_metadata  # есть ли описание защищённого ресурса (у Atlassian его нет)
        self.issuer_path = issuer_path  # сервер авторизации на своём пути (/idp; тест может сменить его на /idp2) или на том же адресе
        self.api_path = api_path  # конечные точки входа под своим префиксом (у Atlassian — /v1)
        self.registration = registration  # open | rejected | unsupported
        self.auth_methods = ["none", "client_secret_post"]  # способы проверки клиента на обмене кода (в порядке предпочтения)
        self.expires_in = expires_in
        self.valid: set[str] = set()  # действующие ключи доступа
        self.issued: dict[str, int] = {}  # ключ → номер: инструмент сервера называет владельца по номеру, не по ключу
        self.refresh_ok = True
        self.token_status = 200
        self.registrations: list[dict[str, Any]] = []
        self.token_requests: list[dict[str, str]] = []
        self.codes: dict[str, str] = {}  # код → challenge (S256)
        self.clients: dict[str, dict[str, Any]] = {}
        self.seen: list[str] = []  # заголовки Authorization запросов к MCP
        self.mcp_requests: list[dict[str, Any]] = []
        self.authorize_hits: list[dict[str, str]] = []
        self._runner: Any = None
        self.origin = ""
        self.url = ""
        self._clients = 0
        self._grants = 0
        self._last_state = ""
        self._last_refresh = ""

    # --- адреса ------------------------------------------------------------------------------------------------------------

    @property
    def issuer(self) -> str:
        return self.origin + self.issuer_path

    @property
    def metadata(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "issuer": self.issuer,
            "authorization_endpoint": self.origin + self.api_path + "/authorize",
            "token_endpoint": self.origin + self.api_path + "/token",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": list(self.auth_methods),
            "code_challenge_methods_supported": ["S256", "plain"],
            "scopes_supported": ["read:jira", "read:confluence"],
        }
        if self.registration != "unsupported":
            data["registration_endpoint"] = self.origin + self.api_path + "/register"
        return data

    # --- жизненный цикл ----------------------------------------------------------------------------------------------------

    async def start(self) -> str:
        app = web.Application()
        app.router.add_post(self.mcp_path, self._mcp)
        app.router.add_get(self.mcp_path, self._mcp)  # Streamable HTTP разрешает GET (поток сервера) — без ключа тоже 401
        app.router.add_get("/.well-known/oauth-protected-resource" + self.mcp_path, self._resource)
        for path in ("/idp/.well-known/oauth-authorization-server", "/.well-known/oauth-authorization-server/idp", "/idp2/.well-known/oauth-authorization-server", "/.well-known/oauth-authorization-server/idp2", "/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"):
            app.router.add_get(path, self._metadata)
        app.router.add_post(self.api_path + "/register", self._register)
        app.router.add_get(self.api_path + "/authorize", self._authorize)
        app.router.add_post(self.api_path + "/token", self._token)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self._runner = runner
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[attr-defined]
        self.origin = f"http://127.0.0.1:{port}"
        self.url = self.origin + self.mcp_path
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # --- действия теста «от имени страницы входа» ---------------------------------------------------------------------------

    def issue(self, authorize_url: str, *, state: str | None = None) -> str:
        """«Владелец согласился»: сервер входа выдаёт код для запроса с этим challenge. ``state`` подменяет состояние
        запроса — так проверяется защита от подмены."""
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(authorize_url).query))
        code = f"code-{len(self.codes) + 1}"
        self.codes[code] = query.get("code_challenge", "")
        self._last_state = query.get("state", "") if state is None else state
        return code

    def expire(self) -> None:
        """Сервер отозвал ключи доступа (refresh остаётся действующим) — как по истечении их срока."""
        self.valid.clear()

    @property
    def last_state(self) -> str:
        return self._last_state

    # --- обработчики -------------------------------------------------------------------------------------------------------

    def _challenge(self) -> str:
        resource = self.origin + "/.well-known/oauth-protected-resource" + self.mcp_path
        return f'Bearer realm="OAuth", error="invalid_token", error_description="Missing or invalid access token"' + (f', resource_metadata="{resource}"' if self.named_metadata else "")

    async def _mcp(self, request: web.Request) -> web.Response:
        header = str(request.headers.get("Authorization") or "")
        self.seen.append(header)
        token = header[7:] if header.startswith("Bearer ") else ""
        if token not in self.valid:
            return web.json_response({"error": "invalid_token", "error_description": "Missing or invalid access token"}, status=401, headers={"WWW-Authenticate": self._challenge()})
        if request.method == "GET":
            return web.Response(status=405)
        body = await request.json()
        self.mcp_requests.append(body)
        method = str(body.get("method") or "")
        if "id" not in body:
            return web.Response(status=202)
        result: dict[str, Any] = {}
        if method == "initialize":
            result = {"protocolVersion": body["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "oauth-test", "version": "1.0"}}
            return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": result}, headers={"Mcp-Session-Id": "sess-1"})
        if method == "tools/list":
            result = {"tools": [{"name": "whoami", "description": "Каким ключом пришли", "inputSchema": {"type": "object", "properties": {}}, "annotations": {"readOnlyHint": True}}]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": f"вошёл как владелец-{self.issued[token]}"}]}
        return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": result})

    async def _resource(self, request: web.Request) -> web.Response:
        if not self.named_metadata:
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response({"resource": self.url, "authorization_servers": [self.issuer], "scopes_supported": ["read:jira"], "bearer_methods_supported": ["header"]})

    async def _metadata(self, request: web.Request) -> web.Response:
        wanted = request.path
        mine = "/.well-known/oauth-authorization-server" if not self.issuer_path else f"{self.issuer_path}/.well-known/oauth-authorization-server"
        alt = "/.well-known/oauth-authorization-server" + self.issuer_path if self.issuer_path else ""
        if wanted not in (mine, alt):
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response(self.metadata)

    async def _register(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.registrations.append(body)
        if self.registration == "rejected":
            return web.json_response({"error": "invalid_client_metadata", "error_description": "клиент отклонён"}, status=400)
        self._clients += 1
        client_id = f"cid-{self._clients}"
        self.clients[client_id] = {"redirect_uris": list(body.get("redirect_uris") or [])}
        return web.json_response({"client_id": client_id, "client_id_issued_at": 1, "redirect_uris": body.get("redirect_uris"), "token_endpoint_auth_method": body.get("token_endpoint_auth_method"), "grant_types": body.get("grant_types")})

    async def _authorize(self, request: web.Request) -> web.Response:
        self.authorize_hits.append(dict(request.query))
        return web.Response(text="страница входа подставного сервера", content_type="text/plain")

    async def _token(self, request: web.Request) -> web.Response:
        data = dict(urllib.parse.parse_qsl(await request.text()))
        self.token_requests.append(data)
        if self.token_status != 200:
            return web.json_response({"error": "server_error", "error_description": "сервер авторизации сломался"}, status=self.token_status)
        grant = data.get("grant_type")
        if data.get("client_id") not in self.clients:
            return web.json_response({"error": "invalid_client", "error_description": "клиент не зарегистрирован"}, status=400)
        if grant == "authorization_code":
            code = data.get("code", "")
            challenge = self.codes.pop(code, None)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data.get("code_verifier", "").encode("ascii")).digest()).decode("ascii").rstrip("=")
            if challenge is None or challenge != digest or data.get("redirect_uri") not in self.clients[data["client_id"]]["redirect_uris"]:  # код одноразовый, verifier подписан challenge, возврат — на зарегистрированный адрес
                return web.json_response({"error": "invalid_grant", "error_description": "код не подходит к challenge или адрес возврата иной"}, status=400)
            return self._issued()
        if grant == "refresh_token":
            if not self.refresh_ok or data.get("refresh_token") != self._last_refresh:
                return web.json_response({"error": "invalid_grant", "error_description": "refresh-токен отозван"}, status=400)
            return self._issued()
        return web.json_response({"error": "unsupported_grant_type"}, status=400)

    def _issued(self) -> web.Response:
        """Новая пара ключей: номер ключа растёт, refresh-токен меняется (ротация)."""
        self._grants += 1
        access = f"acc-{self._grants}"
        self.valid.add(access)
        self.issued[access] = self._grants
        self._last_refresh = f"ref-{self._grants}"
        return web.json_response({"access_token": access, "token_type": "Bearer", "expires_in": self.expires_in, "refresh_token": self._last_refresh, "scope": "read:jira"})


class RefusingMcp:
    """Сервер, который всегда отвечает отказом — с пояснением в заголовке или без него (как сервер без входа по OAuth).
    ``body`` — ответ сервера (по умолчанию без пояснения)."""

    def __init__(self, status: int = 401, challenge: str = "", body: dict[str, Any] | None = None) -> None:
        self.status = status
        self.challenge = challenge
        self.body = body if body is not None else {"error": "nope"}
        self.requests: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self._runner: Any = None
        self.url = ""

    async def _handle(self, request: web.Request) -> web.Response:
        self.requests.append(await request.json())
        self.headers.append({name: value for name, value in request.headers.items() if name.lower() in ("authorization", "mcp-protocol-version", "mcp-session-id")})
        headers = {"WWW-Authenticate": self.challenge} if self.challenge else {}
        return web.json_response(self.body, status=self.status, headers=headers)

    async def start(self) -> str:
        app = web.Application()
        app.router.add_post("/mcp", self._handle)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self._runner = runner
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/mcp"  # type: ignore[attr-defined]
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")


def tokens_of(raw: str | None) -> dict[str, Any]:
    return json.loads(raw) if raw else {}
