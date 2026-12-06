"""MCP-серверы ядра (FR-EXT-002, FR-EXT-003, NFR-011): конфигурация на уровнях владелец → проект → фреймворк → профиль.

Владелец задаёт серверы в ``config.yaml`` (``mcp: […]``), проект — в ``.chebubryator3000/mcp.yaml`` (только в доверенной папке),
фреймворк — ресурсом ``resources.mcp`` манифеста (доверение — при активации), профиль агента сужает набор именами.
Инструменты сервера попадают в общий реестр как ``сервер__инструмент``: схема — от сервера, класс риска — по аннотациям
(``readOnlyHint`` — чтение; ``destructiveHint`` — необратимое, всегда человек; без аннотаций — «неизвестно», по умолчанию
с вопросом), вывод — недоверенный контент. Значения секретов (переменные окружения, заголовки) берутся из хранилища
ядра в момент подключения и в конфигурации не хранятся (I-17).

Серверы уровня владельца добавляются, проверяются и удаляются из интерфейса (FR-UI-026): проверка подключается
один раз и ничего не сохраняет. Для серверов с входом через браузер (``auth: oauth``) ядро проводит вход по OAuth
(``core/mcp/oauth.py``), вставляет действующий ключ в заголовок и обновляет его, когда срок вышел.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
import webbrowser
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from chebubryator3000.core.errors import McpError, NotFound, ValidationError
from chebubryator3000.core.http import Http
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.mcp import oauth
from chebubryator3000.core.mcp.client import DEFAULT_TIMEOUT_S, HTTP, STDIO, HttpTransport, McpClient, StdioTransport
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.tools.base import CallAspects, Tool, ToolContext, ToolResult

log = get_logger("mcp")

PROJECT_FILE = ".chebubryator3000/mcp.yaml"
OAUTH = "oauth"  # сервер с входом через браузер: ключ ядро получает и обновляет само
AUTH_KINDS: tuple[str, ...] = ("", OAUTH)
GENERIC: tuple[tuple[str, str, str], ...] = (("resource", "mcp_resource_read", "Прочитать ресурс подключённого MCP-сервера"), ("prompt", "mcp_prompt_get", "Получить готовый промпт MCP-сервера"))
_NAME = re.compile(r"[^A-Za-z0-9_]+")
_SECRET_REF = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")
_NEXT_STEP: dict[str, str] = {
    "mcp.timeout": "MCP-сервер не ответил вовремя: не повторяйте вызов сразу, сообщите владельцу",
    "mcp.transport": "MCP-сервер недоступен: вызов не исполнен, сообщите владельцу",
    "mcp.closed": "MCP-сервер закрыл канал: он перезапустится при следующем подключении",
}


@dataclass(slots=True)
class McpServerSpec:
    name: str
    transport: str
    source: str  # config | project | framework:<id>@<version>
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)  # переменная → имя секрета (значение — в хранилище, не здесь)
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)  # значение может ссылаться на секрет: ${ИМЯ}
    timeout_s: float = DEFAULT_TIMEOUT_S
    auth: str = ""  # "" | oauth: вход через браузер, ключ хранится в хранилище секретов

    @property
    def key(self) -> str:
        """Одинаково описанные серверы делят одного клиента (одно подключение на процесс ядра)."""
        data = asdict(self)
        data.pop("source")
        return stable_hash(data, length=24)

    @property
    def ref(self) -> str:
        return self.url if self.transport == HTTP else " ".join([self.command, *self.args])

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "transport": self.transport, "source": self.source, "ref": self.ref}


def spec_from(data: dict[str, Any], source: str) -> McpServerSpec:
    """Описание сервера из конфигурации или манифеста: транспорт выводится из полей, если не задан."""
    name = str(data.get("name") or "").strip()
    if not name:
        raise McpError("У MCP-сервера нет имени (name)", code="mcp.config")
    command = str(data.get("command") or "")
    url = str(data.get("url") or "")
    transport = str(data.get("transport") or (STDIO if command else HTTP))
    if transport not in (STDIO, HTTP):
        raise McpError(f"У MCP-сервера «{name}» неизвестный транспорт «{transport}»: stdio или http", code="mcp.config")
    if transport == STDIO and not command:
        raise McpError(f"У MCP-сервера «{name}» (stdio) не задана команда", code="mcp.config")
    if transport == HTTP and not url:
        raise McpError(f"У MCP-сервера «{name}» (http) не задан адрес (url)", code="mcp.config")
    auth = str(data.get("auth") or "")
    if auth not in AUTH_KINDS:
        raise McpError(f"У MCP-сервера «{name}» неизвестный способ входа «{auth}»: пусто или oauth", code="mcp.config")
    if auth == OAUTH and transport != HTTP:
        raise McpError(f"У MCP-сервера «{name}» вход через браузер (oauth) возможен только для сервера по адресу (http)", code="mcp.config")
    try:
        timeout_s = float(data.get("timeout_s") or DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError) as exc:
        raise McpError(f"У MCP-сервера «{name}» timeout_s — не число", code="mcp.config") from exc
    return McpServerSpec(
        name,
        transport,
        source,
        command=command,
        args=[str(item) for item in data.get("args") or []],
        env={str(key): str(value) for key, value in (data.get("env") or {}).items()},
        url=url,
        headers={str(key): str(value) for key, value in (data.get("headers") or {}).items()},
        timeout_s=timeout_s,
        auth=auth,
    )


# --- инструменты ---------------------------------------------------------------------------------------------------------


def _content_text(content: list[Any]) -> str:
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "")
        if "text" in item:  # текст инструмента или ресурс (contents: uri, mimeType, text)
            parts.append(str(item.get("text") or ""))
        else:
            parts.append(f"[{kind}: {item.get('uri') or item.get('mimeType') or item.get('data') or ''}]")
    return "\n".join(part for part in parts if part)


class McpTool(Tool):
    """Инструмент MCP-сервера в общем реестре: ``сервер__инструмент``, риск по аннотациям, вывод недоверенный."""

    def __init__(self, service: Any, server: str, remote: dict[str, Any]) -> None:
        self.service = service
        self.server = server
        self.remote_name = str(remote.get("name") or "")
        self.name = _NAME.sub("_", f"{server}__{self.remote_name}")
        self.description = f"[mcp:{server}] {str(remote.get('description') or self.remote_name)[:1000]}"
        self.parameters = remote.get("inputSchema") if isinstance(remote.get("inputSchema"), dict) else {"type": "object", "properties": {}}
        annotations = remote.get("annotations") if isinstance(remote.get("annotations"), dict) else {}
        self.destructive = annotations.get("destructiveHint") is True
        self.read_only = annotations.get("readOnlyHint") is True and not self.destructive
        self.effect = Effect.DESTROY if self.destructive else Effect.READ if self.read_only else Effect.MODIFY
        self.risk_level = RiskLevel.HIGH if self.destructive else RiskLevel.LOW if self.read_only else RiskLevel.UNKNOWN
        self.risk_class = RiskClass.IRREVERSIBLE if self.destructive else RiskClass.READ if self.read_only else RiskClass.EXTERNAL
        self.sandbox_required = False
        self.deferred = True
        self.untrusted_output = True
        self.untrusted_source = f"mcp:{server}"
        self.namespace = f"mcp:{server}"

    def aspects(self, args: dict[str, Any], ctx: ToolContext) -> CallAspects:
        host = self.service.host_of(self.server)
        return CallAspects(effect=self.effect, risk_level=self.risk_level, domains=[host] if host else [])

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        result = await self.service.call(self.server, self.remote_name, args, ctx)
        text = _content_text(result.get("content") or [])
        if result.get("isError") or result.get("error"):
            code = str(result.get("error") or "mcp.tool-error")
            return ToolResult.failure(text or f"MCP-сервер «{self.server}»: инструмент {self.remote_name} вернул ошибку", next_step=_NEXT_STEP.get(code, "Сообщите об ошибке MCP-сервера; не повторяйте вызов без новых оснований"), code=code)
        structured = result.get("structuredContent")
        return ToolResult.success(text, data={"structured": structured} if isinstance(structured, (dict, list)) else {})  # недоверенная обёртка — у реестра (untrusted_output)


class McpGenericTool(Tool):
    """Ресурсы и промпты серверов — через общие инструменты ``mcp_resource_read`` и ``mcp_prompt_get``."""

    def __init__(self, service: Any, kind: str, name: str, description: str) -> None:
        self.service = service
        self.kind = kind
        self.name = name
        self.description = description
        self.parameters = {
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "Имя подключённого MCP-сервера"},
                "uri": {"type": "string", "description": "URI ресурса"},
                "name": {"type": "string", "description": "Имя промпта"},
                "arguments": {"type": "object", "description": "Аргументы промпта"},
            },
            "required": ["server"],
            "additionalProperties": True,
        }
        self.risk_class = RiskClass.READ
        self.effect = Effect.READ
        self.deferred = True
        self.untrusted_output = True
        self.untrusted_source = "mcp"

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        server = str(args.get("server") or "")
        try:
            if self.kind == "resource":
                result = await self.service.read_resource(server, str(args.get("uri") or ""), ctx)
                text = _content_text(result.get("contents") or [])
            else:
                result = await self.service.get_prompt(server, str(args.get("name") or ""), args.get("arguments") or {}, ctx)
                text = "\n\n".join(f"[{message.get('role')}] {_content_text([message.get('content')]) if not isinstance(message.get('content'), str) else message['content']}" for message in result.get("messages") or [])
        except McpError as exc:
            return ToolResult.failure(str(exc), next_step="Проверьте имя сервера и адрес ресурса", code=exc.code)
        return ToolResult.success(text, data={"server": server})


# --- служба --------------------------------------------------------------------------------------------------------------


class McpService:
    def __init__(self, core: Any) -> None:
        self.core = core
        self.http = Http(timeout_s=DEFAULT_TIMEOUT_S, proxy=getattr(core.config, "proxy", None))
        self._clients: dict[str, McpClient] = {}  # ключ описания → клиент
        self._by_name: dict[str, str] = {}  # имя сервера → ключ описания
        self._specs: dict[str, McpServerSpec] = {}  # имя сервера → описание последней попытки подключения
        self._errors: dict[str, str] = {}
        self._catalog: dict[str, dict[str, Any]] = {}
        self._hosts: dict[str, str] = {}
        self._sessions: dict[str, set[str]] = {}

    # --- конфигурация уровней -------------------------------------------------------------------------------
    def specs(self, session_id: str, *, root: Path | None = None, trusted: bool = False, only: list[str] | None = None) -> list[McpServerSpec]:
        """Серверы сессии: владелец → расширения → доверенный проект → действующие фреймворки; профиль агента сужает именами.
        Одно имя в двух уровнях — два разных сервера не нужно: остаётся более близкий к владельцу."""
        specs: dict[str, McpServerSpec] = {}

        def add(data: dict[str, Any], source: str) -> None:
            try:
                spec = spec_from(data, source)
            except McpError as exc:
                log.warning("MCP-сервер не подключён", source=source, error=str(exc))
                return
            specs.setdefault(spec.name, spec)

        for data in self.core.config.mcp or []:
            if isinstance(data, dict):
                add(data, "config")
        plugins = getattr(self.core, "plugins", None)
        if plugins is not None:  # серверы установленных расширений — уровень владельца
            for tag, data in plugins.mcp_specs():
                add(data, tag)
        if root is not None and trusted:
            specs_from_file(root, add)
        if session_id:
            for item in self.core.frameworks.effective(session_id, project_id=self.core.project_id_of(session_id)):
                for data in (item.manifest.get("resources") or {}).get("mcp") or []:
                    if isinstance(data, dict):
                        add(data, f"framework:{item.ref}")
        return sorted((spec for spec in specs.values() if only is None or spec.name in only), key=lambda spec: spec.name)

    # --- подключение ------------------------------------------------------------------------------------------
    def host_of(self, server: str) -> str:
        return self._hosts.get(server, "")

    def session_servers(self, session_id: str) -> set[str] | None:
        """Серверы сессии; ``None`` — MCP для неё не готовился, инструменты серверов скрыты."""
        return self._sessions.get(session_id)

    async def prepare(self, session_id: str, *, root: Path | None, trusted: bool = False, only: list[str] | None = None) -> list[Tool]:
        """Подключить серверы сессии и зарегистрировать их инструменты; уже подключённые не перезапускаются."""
        tools: list[Tool] = []
        names: set[str] = set()
        for spec in self.specs(session_id, root=root, trusted=trusted, only=only):
            client = await self._connect(spec)
            if client is None:
                continue
            names.add(spec.name)
            if client.changed:
                await self._load(spec.name, client)
                client.changed = False
            tools.extend(McpTool(self, spec.name, remote) for remote in self._catalog[spec.name]["tools"])
        self._sessions[session_id] = names
        for tool in tools:
            self.core.registry.register(tool)
        if names:
            for kind, name, description in GENERIC:
                self.core.registry.register(McpGenericTool(self, kind, name, description))
        return tools

    async def connect(self, spec: McpServerSpec) -> bool:
        """Подключить сервер сейчас — после добавления или входа; состояние — в ``state(spec)``."""
        return await self._connect(spec) is not None

    async def _connect(self, spec: McpServerSpec) -> McpClient | None:
        self._specs[spec.name] = spec  # по нему вызов переподключится, если канал закроется
        client = self._clients.get(spec.key)
        if client is not None and not client.closed:
            self._by_name[spec.name] = spec.key
            return client
        transport = await self._transport(spec)
        client = McpClient(spec.name, transport, timeout_s=spec.timeout_s)
        try:
            await client.start()
            await self._load(spec.name, client)
        except McpError as exc:
            if (exc.details or {}).get("auth_required") and spec.auth == OAUTH and await self._renew(spec):
                client = McpClient(spec.name, await self._transport(spec), timeout_s=spec.timeout_s)  # ключ обновлён — одна повторная попытка
                try:
                    await client.start()
                    await self._load(spec.name, client)
                except ClientError as again:
                    return await self._failed(client, spec, self._auth_text(spec, again))
                except Exception as inner:  # noqa: BLE001 - чужой сервер падает как угодно
                    return await self._failed(client, spec, f"{type(inner).__name__}: {inner}")
            elif (exc.details or {}).get("auth_required") and spec.auth == OAUTH:
                return await self._failed(client, spec, self._auth_text(spec, exc))
            else:
                return await self._failed(client, spec, str(exc) + self._stderr_note(transport))
        except Exception as exc:  # noqa: BLE001 - чужой сервер падает как угодно: это его ошибка, не ядра
            return await self._failed(client, spec, f"{type(exc).__name__}: {exc}" + self._stderr_note(transport))
        self._errors.pop(spec.name, None)
        previous = self._clients.get(spec.key)
        if previous is not None and previous is not client:
            await previous.close()  # закрытый клиент того же описания освобождает процесс
        self._clients[spec.key] = client
        self._by_name[spec.name] = spec.key
        self._hosts[spec.name] = urlparse(spec.url).netloc if spec.transport == HTTP else ""
        return client

    async def _transport(self, spec: McpServerSpec) -> Any:
        """Транспорт с учётными данными из хранилища секретов; для сервера с входом по OAuth ключ обновляется заранее,
        если срок вышел, а refresh-токен ещё есть."""
        secrets = self.core.secrets
        if spec.transport == STDIO:
            env = {name: secrets.get(secret) or "" for name, secret in spec.env.items()}
            return StdioTransport(spec.command, spec.args, {name: value for name, value in env.items() if value})
        headers = {name: _SECRET_REF.sub(lambda match: secrets.get(match.group(1)) or "", value) for name, value in spec.headers.items()}
        if spec.auth == OAUTH:
            tokens = self._tokens(spec.name)
            if not oauth.valid(tokens) and tokens and tokens.get("refresh_token"):
                await self._renew(spec)
                tokens = self._tokens(spec.name)
            if oauth.valid(tokens):
                headers["Authorization"] = "Bearer " + str(tokens["access_token"])  # тип: dict[str, Any] после valid()
        return HttpTransport(self.http, spec.url, headers)

    @staticmethod
    def _stderr_note(transport: Any) -> str:
        tail = getattr(transport, "stderr_tail", None)
        if not tail:
            return ""
        return "; последние строки stderr сервера: " + " | ".join(list(tail)[-3:])[-500:]

    @staticmethod
    def _auth_text(spec: McpServerSpec, exc: Exception) -> str:
        """Отказ сервера с входом по OAuth: что делать владельцу."""
        return f"MCP-сервер «{spec.name}» требует входа ({exc}). Войдите через браузер: Фреймворки → MCP → «Войти»."

    # --- управление серверами владельца (FR-UI-026) ------------------------------------------------------------

    def owner_specs(self) -> list[McpServerSpec]:
        """Серверы уровня владельца из конфигурации (без проекта и фреймворков); неразборчивые записи пропускаются."""
        specs: list[McpServerSpec] = []
        for data in self.core.config.mcp or []:
            if isinstance(data, dict):
                try:
                    specs.append(spec_from(data, "config"))
                except McpError:
                    continue
        return sorted(specs, key=lambda spec: spec.name)

    def states(self, session_id: str = "", root: Path | None = None, trusted: bool = False) -> list[dict[str, Any]]:
        """Серверы владельца, а для сессии — ещё проекта и фреймворков: источник, состояние, инструменты, вход."""
        rows: dict[str, dict[str, Any]] = {}
        for spec in self.specs(session_id, root=root, trusted=trusted):
            rows.setdefault(spec.name, self.state(spec))
        for spec in self.owner_specs():
            rows.setdefault(spec.name, self.state(spec))
        return list(rows.values())

    def _tokens(self, name: str) -> dict[str, Any] | None:
        raw = self.core.secrets.get(oauth.secret_name(name, "TOKENS")) if self.core.secrets is not None else None
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = None
        return data if isinstance(data, dict) else None

    def _client_record(self, name: str) -> dict[str, Any] | None:
        raw = self.core.secrets.get(oauth.secret_name(name, "CLIENT")) if self.core.secrets is not None else None
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = None
        return data if isinstance(data, dict) else None

    def state(self, spec: McpServerSpec) -> dict[str, Any]:
        """Одна строка таблицы серверов: описание без секретов (в конфигурации их и нет — только ссылки), состояние."""
        client = self._client(spec.name)
        catalog = self._catalog.get(spec.name) or {}
        tokens = self._tokens(spec.name) if spec.auth == OAUTH else None
        return {
            **spec.to_dict(),
            "command": spec.command,
            "args": list(spec.args),
            "env": dict(spec.env),
            "headers": dict(spec.headers),
            "timeout_s": spec.timeout_s,
            "auth": spec.auth,
            "connected": client is not None and not client.closed,
            "tools": [str(tool.get("name")) for tool in catalog.get("tools") or []],
            "error": self._errors.get(spec.name, ""),
            "logged_in": oauth.valid(tokens) if spec.auth == OAUTH else None,
            "has_refresh": bool(tokens and tokens.get("refresh_token")) if spec.auth == OAUTH else None,
            "editable": spec.source == "config",
        }

    async def probe(self, spec: McpServerSpec) -> dict[str, Any]:
        """Проверка подключения: один раз подключиться, прочитать списки, закрыть. Ничего не сохраняет и не меняет."""
        transport = await self._transport(spec)
        client = McpClient(spec.name, transport, timeout_s=spec.timeout_s)
        started = time.monotonic()
        try:
            await client.start()
            tools = await client.list_tools()
            resources = await client.list_resources()
            prompts = await client.list_prompts()
        except McpError as exc:
            return {"ok": False, "name": spec.name, "code": exc.code, "error": str(exc) + self._stderr_note(transport), "auth_required": bool((exc.details or {}).get("auth_required")), "duration_ms": int((time.monotonic() - started) * 1000)}
        except Exception as exc:  # noqa: BLE001 - чужой сервер падает как угодно
            return {"ok": False, "name": spec.name, "code": "mcp.transport", "error": f"{type(exc).__name__}: {exc}" + self._stderr_note(transport), "auth_required": False, "duration_ms": int((time.monotonic() - started) * 1000)}
        finally:
            await client.close()
        info = client.info if isinstance(client.info, dict) else {}
        return {
            "ok": True,
            "name": spec.name,
            "server": info.get("serverInfo"),
            "protocol": info.get("protocolVersion"),
            "tools": [{"name": str(tool.get("name")), "description": str(tool.get("description") or "")[:160], "read_only": bool((tool.get("annotations") or {}).get("readOnlyHint")), "destructive": bool((tool.get("annotations") or {}).get("destructiveHint"))} for tool in tools],
            "resources": [str(item.get("uri")) for item in resources],
            "prompts": [str(item.get("name")) for item in prompts],
            "duration_ms": int((time.monotonic() - started) * 1000),
        }

    async def forget(self, name: str) -> None:
        """Закрыть подключение сервера и забыть всё, что о нём известно (инструменты, ошибку): следующее обращение
        подключится заново — с новым ключом или описанием, а убранный сервер не остаётся в списках."""
        key = self._by_name.pop(name, None)
        self._catalog.pop(name, None)
        self._errors.pop(name, None)
        client = self._clients.pop(key, None) if key else None
        if client is not None:
            await client.close()

    async def drop(self, name: str) -> None:
        """Сервер убран из конфигурации: закрыть подключение и забыть всё о нём — его инструменты больше не переподключатся."""
        self._specs.pop(name, None)
        self._by_name.pop(name, None)
        await self.forget(name)

    async def _renew(self, spec: McpServerSpec) -> bool:
        """Обновить ключ входа по refresh-токену и сохранённой регистрации клиента. Отказ сервера — вход надо повторить."""
        tokens, record = self._tokens(spec.name), self._client_record(spec.name)
        if not tokens or not record or not tokens.get("refresh_token") or not record.get("client"):
            return False
        try:
            fresh = await oauth.exchange(self.http, record.get("authorization_server") or {}, record["client"], code="", verifier="", redirect_uri="", resource=str(record.get("resource") or spec.url), refresh_token=str(tokens["refresh_token"]))
        except oauth.McpAuthError as exc:
            log.warning("Ключ входа MCP-сервера не обновился — нужен новый вход", server=spec.name, error=str(exc))
            self.logout(spec.name)
            return False
        self.core.secrets.set(oauth.secret_name(spec.name, "TOKENS"), json.dumps(fresh))
        await self.forget(spec.name)
        return True

    def logout(self, name: str) -> bool:
        """Забыть ключи входа сервера (регистрация клиента остаётся — следующий вход пройдёт на тот же адрес)."""
        return self.core.secrets.delete(oauth.secret_name(name, "TOKENS"))

    async def login(self, name: str, *, timeout_s: float = oauth.LOGIN_WAIT_S, open_browser: bool = True) -> dict[str, Any]:
        """Вход через браузер (OAuth): описание способа входа → регистрация клиента → страница входа владельца → код на
        локальный адрес → токены в хранилище секретов → подключение. Согласие даёт только человек в своём браузере (I-05).
        Не дождавшись входа, возвращает ссылку — по ней можно войти позже, вызвав вход снова."""
        spec = next((item for item in self.owner_specs() if item.name == name), None)
        if spec is None:
            raise NotFound(f"MCP-сервер «{name}» не найден среди серверов владельца", code="mcp.server-not-found")
        if spec.auth != OAUTH or spec.transport != HTTP:
            raise ValidationError(f"Серверу «{name}» не нужен вход через браузер: он локальный или принимает ключ в заголовке", code="mcp.auth")
        found = await oauth.discover(self.http, spec.url)
        record = self._client_record(name)
        callback = oauth.CallbackServer(int(record.get("port") or 0) if record else 0)  # тот же обратный адрес, что при регистрации
        await callback.start()
        url = ""
        try:
            same_server = bool(record and record.get("client") and record.get("issuer") == str(found["server"].get("issuer") or ""))
            if not same_server:
                registered = await oauth.register(self.http, found["server"], callback.redirect_uri)
                record = {"client": registered, "issuer": str(found["server"].get("issuer") or ""), "authorization_server": found["server"], "resource": found["resource"], "port": callback.port}
                self.core.secrets.set(oauth.secret_name(name, "CLIENT"), json.dumps(record))
            verifier, _challenge = oauth.make_pkce()
            nonce = secrets.token_urlsafe(24)
            resource = str(record.get("resource") or found["resource"])
            url = oauth.authorization_url(found["server"], record["client"], redirect_uri=callback.redirect_uri, state=nonce, verifier=verifier, resource=resource)
            opened = webbrowser.open(url) if open_browser else False
            try:
                code, returned = await callback.wait(timeout_s)
            except asyncio.TimeoutError:
                return {"ok": False, "name": name, "login_url": url, "browser": opened, "error": f"Вход не завершён за {oauth.wait_text(timeout_s)}. Откройте ссылку ещё раз и войдите."}
            if not code or returned != nonce:
                return {"ok": False, "name": name, "login_url": url, "browser": opened, "error": "Сервер авторизации не вернул код: вход отменён или состояние запроса не совпало"}
            tokens = await oauth.exchange(self.http, found["server"], record["client"], code=code, verifier=verifier, redirect_uri=callback.redirect_uri, resource=resource)
            self.core.secrets.set(oauth.secret_name(name, "TOKENS"), json.dumps(tokens))
        finally:
            await callback.stop()
        await self.forget(name)
        connected = await self._connect(spec)
        status = self.state(spec)
        return {"ok": connected is not None, "name": name, "login_url": url, "tools": status["tools"], "error": status["error"]}

    async def _failed(self, client: McpClient, spec: McpServerSpec, error: str) -> None:
        self._errors[spec.name] = error
        log.warning("MCP-сервер не запустился", server=spec.name, error=error)
        self._by_name.setdefault(spec.name, spec.key)
        await client.close()
        return None

    async def _load(self, name: str, client: McpClient) -> None:
        self._catalog[name] = {"tools": await client.list_tools(), "resources": await client.list_resources(), "prompts": await client.list_prompts()}

    def _client(self, server: str) -> McpClient | None:
        key = self._by_name.get(server)
        return self._clients.get(key) if key else None

    # --- вызовы -------------------------------------------------------------------------------------------------
    async def _live(self, server: str) -> McpClient | None:
        """Живой клиент сервера; закрытый (процесс сервера завершился, сеанс истёк) или так и не подключившийся —
        подключить заново: инструменты сервера не остаются сломанными до перезапуска ядра."""
        client = self._client(server)
        if client is not None and not client.closed:
            return client
        spec = self._specs.get(server)
        return await self._connect(spec) if spec is not None else None

    async def call(self, server: str, tool: str, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        """Вызов инструмента: любая ошибка — структурированный ответ ``isError`` (модель его видит, ядро не падает)."""
        client = await self._live(server)
        if client is None:
            return {"isError": True, "error": "mcp.disconnected", "content": [{"type": "text", "text": f"MCP-сервер «{server}» не подключён"}]}
        try:
            return await client.call_tool(tool, arguments)
        except McpError as exc:
            if exc.code in ("mcp.closed", "mcp.transport"):
                client.closed = True
            return {"isError": True, "error": exc.code, "content": [{"type": "text", "text": str(exc)}]}

    async def read_resource(self, server: str, uri: str, ctx: ToolContext) -> dict[str, Any]:
        client = await self._live(server)
        if client is None:
            raise McpError(f"MCP-сервер «{server}» не подключён", code="mcp.disconnected")
        return await client.read_resource(uri)

    async def get_prompt(self, server: str, name: str, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        client = await self._live(server)
        if client is None:
            raise McpError(f"MCP-сервер «{server}» не подключён", code="mcp.disconnected")
        return await client.get_prompt(name, arguments)

    def describe(self) -> list[dict[str, Any]]:
        """Серверы для CLI и веба: состояние, инструменты, ресурсы, промпты, ошибка подключения."""
        rows: list[dict[str, Any]] = []
        for name, key in sorted(self._by_name.items()):
            catalog = self._catalog.get(name) or {}
            rows.append(
                {
                    "name": name,
                    "connected": key in self._clients and not self._clients[key].closed,
                    "tools": [str(tool.get("name")) for tool in catalog.get("tools") or []],
                    "resources": [str(item.get("uri")) for item in catalog.get("resources") or []],
                    "prompts": [str(item.get("name")) for item in catalog.get("prompts") or []],
                    "error": self._errors.get(name, ""),
                }
            )
        return rows

    async def close(self) -> None:
        for client in list(self._clients.values()):
            await client.close()
        self._clients.clear()
        await self.http.close()


def owner_entry(data: dict[str, Any]) -> dict[str, Any]:
    """Запись сервера уровня владельца для ``config.yaml``: известные поля, пустые опущены. Секретов здесь нет — только
    ссылки на них (``${ИМЯ}`` в заголовках, имя секрета в ``env``); описание проверяется ``spec_from``."""
    spec = spec_from(data, "config")
    entry: dict[str, Any] = {"name": spec.name, "transport": spec.transport}
    for key, value in (("command", spec.command), ("args", spec.args), ("env", spec.env), ("url", spec.url), ("headers", spec.headers), ("auth", spec.auth)):
        if value:
            entry[key] = value
    if spec.timeout_s != DEFAULT_TIMEOUT_S:
        entry["timeout_s"] = spec.timeout_s
    return entry


def specs_from_file(root: Path, add: Any) -> None:
    """``.chebubryator3000/mcp.yaml`` доверенного проекта: ``mcp: [{name, transport, command, args, url}]``."""
    path = root / PROJECT_FILE
    if not path.is_file():
        return
    try:
        data = yaml.safe_load(path.read_text("utf-8")) or {}
    except yaml.YAMLError as exc:
        log.warning("mcp.yaml не разбирается", path=str(path), error=str(exc))
        return
    for item in data.get("mcp") or []:
        if isinstance(item, dict):
            add(item, "project")


__all__ = ["GENERIC", "OAUTH", "McpServerSpec", "McpService", "McpTool", "owner_entry", "spec_from", "specs_from_file"]
