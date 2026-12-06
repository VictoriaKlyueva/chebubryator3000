"""Клиент MCP (Model Context Protocol; ADR-0013, FR-EXT-002): JSON-RPC 2.0 поверх stdio (NDJSON) и Streamable HTTP.

Клиент сам пишет протокол — без SDK: инициализация с версией протокола, списки инструментов/ресурсов/промптов со
страничной навигацией, вызовы с таймаутом. Уведомления сервера (например, список инструментов изменился) не мешают
ответам; запросы сервера к клиенту (sampling, roots) получают честный отказ, а не тичину. Любая ошибка транспорта и
протокола — ``McpError``: её текст возвращается модели как результат инструмента.

Согласовано с настоящими серверами на официальном SDK (stdio и Streamable HTTP): после инициализации каждый запрос
несёт согласованную версию протокола заголовком ``MCP-Protocol-Version`` и сеанс заголовком ``Mcp-Session-Id``.
"""

from __future__ import annotations

import asyncio
import collections
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from chebubryator3000.core.errors import McpError
from chebubryator3000.core.http import Http
from chebubryator3000.core.telemetry import get_logger

log = get_logger("mcp")

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO: dict[str, str] = {"name": "chebubryator3000", "version": "1.0.0"}
DEFAULT_TIMEOUT_S = 60.0
CONNECT_TIMEOUT_S = 8.0  # предел на установку соединения с сервером по адресу; медленный ответ считает DEFAULT_TIMEOUT_S
CLOSE_TIMEOUT_S = 5.0
_ConnectionTimeout = getattr(aiohttp, "ConnectionTimeoutError", asyncio.TimeoutError)  # aiohttp < 3.10 различия не делает
STDIO = "stdio"
HTTP = "http"
TRANSPORTS: tuple[str, ...] = (STDIO, HTTP)
STDERR_TAIL = 12  # сколько последних строк stderr сервера помнить для объяснения сбоя
STDERR_WAIT_S = 1.0  # сколько после конца потока ждать, пока сервер допишет в stderr


class StdioTransport:
    """Сервер как дочерний процесс: запрос — строка JSON в stdin, ответ — строка JSON из stdout."""

    kind = STDIO

    def __init__(self, command: str, args: list[str] | None = None, env: dict[str, str] | None = None) -> None:
        self.command = command
        self.args = list(args or [])
        self.env = dict(env or {})
        self.process: asyncio.subprocess.Process | None = None
        self._incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._reader: asyncio.Task[None] | None = None
        self._drain: asyncio.Task[None] | None = None
        self.stderr_tail: collections.deque[str] = collections.deque(maxlen=STDERR_TAIL)  # почему сервер не запустился

    def resolve(self) -> str:
        """Исполняемый файл команды: на Windows ``npx`` и ``uvx`` — это ``npx.cmd`` и ``uvx.exe`` в PATH, а запуск без
        расширения не находит их. Найденный путь и возвращается; отсутствующая команда — как была (падение при запуске
        объяснит текст ошибки)."""
        return shutil.which(self.command) or self.command

    @property
    def ref(self) -> str:
        return f"{self.command} {' '.join(self.args)}".strip()

    async def start(self) -> None:
        if self.process is not None:
            return
        try:
            self.process = await asyncio.create_subprocess_exec(
                self.resolve(),
                *self.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, **self.env} if self.env else os.environ,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,  # без лишнего окна консоли
            )
        except OSError as exc:
            raise McpError(f"MCP-сервер «{self.ref}» не запустился: {exc}", code="mcp.spawn") from exc
        self._reader = asyncio.get_running_loop().create_task(self._read())
        self._drain = asyncio.get_running_loop().create_task(self._drain_stderr())

    async def _read(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            while line := await self.process.stdout.readline():
                try:
                    message = json.loads(line.decode("utf-8", errors="replace").strip() or "null")
                except ValueError:
                    continue  # посторонний вывод сервера в stdout — не протокол
                if isinstance(message, dict):
                    self._incoming.put_nowait(message)
        except Exception:  # noqa: BLE001 - процесс закрыт: читатель заканчивает
            pass
        self._incoming.put_nowait({})  # конец потока будит ждущих

    async def _drain_stderr(self) -> None:
        """Stderr сервера читается всегда: непрочитанный канал заполняется, и сервер повисает. Последние строки — в
        ``stderr_tail``: они объясняют сбой запуска (нет пакета, отказ входа, занят порт)."""
        assert self.process is not None and self.process.stderr is not None
        try:
            while line := await self.process.stderr.readline():
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    self.stderr_tail.append(text)
                    log.debug("MCP-сервер stderr", server=self.ref, line=text[:500])
        except Exception:  # noqa: BLE001 - процесс закрыт
            pass

    def failure(self) -> str:
        tail = "; ".join(self.stderr_tail) if self.stderr_tail else ""
        return f"MCP-сервер «{self.ref}» завершился" + (f": {tail[-600:]}" if tail else "")

    async def drained(self) -> None:
        """После конца выходного потока дочитать stderr: последние строки объясняют, почему сервер вышел."""
        if self._drain is not None and not self._drain.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._drain), STDERR_WAIT_S)
            except asyncio.TimeoutError:
                pass  # сервер ещё пишет в stderr — не ждём

    async def send(self, message: dict[str, Any]) -> None:
        assert self.process is not None and self.process.stdin is not None
        if self.process.returncode is not None:
            await self.drained()  # объяснение сбоя в stderr сервер дописал перед выходом
            raise McpError(self.failure(), code="mcp.closed")
        self.process.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.process.stdin.drain()

    async def receive(self) -> dict[str, Any]:
        return await self._incoming.get()

    async def close(self) -> None:
        for task in (self._reader, self._drain):
            if task is not None and not task.done():
                task.cancel()
        if self.process is not None and self.process.returncode is None:
            try:
                if self.process.stdin is not None:
                    self.process.stdin.close()
                await asyncio.wait_for(self.process.wait(), CLOSE_TIMEOUT_S)
            except Exception:  # noqa: BLE001 - закрытие не должно мешать завершению
                self.process.kill()
        self.process = None


class HttpTransport:
    """Streamable HTTP: запрос — POST JSON; ответ — JSON или поток SSE (читается до ответа на запрос)."""

    kind = HTTP

    def __init__(self, http: Http, url: str, headers: dict[str, str] | None = None) -> None:
        self.http = http
        self.url = url
        self.headers = dict(headers or {})
        self.session_id: str | None = None
        self.protocol_version: str = ""  # согласована при инициализации; дальше — заголовком в каждом запросе

    def _auth_hint(self, status: int, body: str) -> str:
        """Отказ доступа (401/403) словами владельца: что случилось и что делать. Ответ сервера — одной короткой строкой
        (``error_description`` из JSON или первая строка тела), а не сырым телом."""
        detail = self._server_detail(body)
        if status == 401:
            return f"MCP-сервер {self.url}: нужен вход — сервер не принимает обращение без действующих учётных данных (HTTP 401{detail}). Задайте ключ в заголовке (секрет ${{ИМЯ}} из хранилища) или войдите через браузер (OAuth)"
        if status == 403:
            return f"MCP-сервер {self.url}: ключ не подходит или не даёт доступа к этому серверу — либо сервер закрыт для этой сети или региона (HTTP 403{detail})"
        return ""

    @staticmethod
    def _server_detail(body: str) -> str:
        data: Any = None
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        text = str(data.get("error_description") or data.get("error") or data.get("message") or "").strip() if isinstance(data, dict) else ""
        if not text:
            text = " ".join(body.split())[:160]
        return f" · {text}" if text else ""

    @property
    def ref(self) -> str:
        return self.url

    async def start(self) -> None:
        return None

    async def exchange(self, message: dict[str, Any], *, timeout_s: float) -> dict[str, Any] | None:
        """Один запрос — один POST. Ответ приходит JSON или потоком SSE: поток читается до ответа на наш запрос (сервер
        вправе не закрывать его), после чего соединение закрывается. Истёкший сеанс (404 с ``Mcp-Session-Id``) сбрасывается —
        следующее обращение начнёт новый сеанс."""
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **self.headers}
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        try:
            async with self.http.stream("POST", self.url, json_body=message, headers=headers, timeout=timeout_s, sock_read=timeout_s, sock_connect=min(timeout_s, CONNECT_TIMEOUT_S)) as response:
                status = response.status
                session_id = response.headers.get("Mcp-Session-Id") or response.headers.get("mcp-session-id")
                content_type = str(response.headers.get("Content-Type") or "")
                if status == 202:
                    return None  # уведомление принято без ответа
                if status >= 400:
                    body = (await response.read()).decode("utf-8", errors="replace")
                    if status == 404 and self.session_id:
                        self.session_id = None  # сеанс истёк (сервер его забыл): канал считается закрытым — следующее обращение подключится заново
                        raise McpError(f"MCP-сервер {self.url}: сеанс истёк — следующее обращение подключится заново", code="mcp.closed")
                    hint = self._auth_hint(status, body)
                    if hint:
                        raise McpError(hint, code=f"mcp.http.{status}", details={"auth_required": True})
                    raise McpError(f"MCP-сервер {self.url}: HTTP {status}: {body[:300]}", code=f"mcp.http.{status}")
                if session_id:
                    self.session_id = session_id
                if "text/event-stream" in content_type:
                    parser = SseParser(message.get("id"))
                    async for line in response.content:
                        found = parser.feed(line.decode("utf-8", errors="replace"))
                        if found is not None:
                            return found
                    return parser.finish()
                body = await response.read()
        except McpError:
            raise
        except _ConnectionTimeout as exc:  # адрес не отвечает на подключение — не ждать общий лимит и не винить сервер в молчании
            raise McpError(f"MCP-сервер {self.url} не отвечает на подключение ({min(timeout_s, CONNECT_TIMEOUT_S):g} с) — проверьте адрес и сеть", code="mcp.timeout") from exc
        except asyncio.TimeoutError:
            raise
        except Exception as exc:  # noqa: BLE001 - транспорт упал: модель получает понятную ошибку
            raise McpError(f"MCP-сервер {self.url} недоступен: {type(exc).__name__}: {exc}", code="mcp.transport") from exc
        try:
            return json.loads(body.decode("utf-8")) if body else None
        except ValueError as exc:
            raise McpError(f"MCP-сервер {self.url}: ответ — не JSON", code="mcp.protocol") from exc

    async def send(self, message: dict[str, Any]) -> None:
        """Уведомление (без ``id``): сервер отвечает 202 без тела."""
        await self.exchange(message, timeout_s=DEFAULT_TIMEOUT_S)

    async def close(self) -> None:
        return None


class SseParser:
    """Разбор SSE построчно: событие — строки ``data:`` до пустой строки; ответ на наш запрос возвращается, уведомления
    сервера пропускаются."""

    def __init__(self, request_id: Any) -> None:
        self.request_id = request_id
        self._data: list[str] = []

    def feed(self, raw: str) -> dict[str, Any] | None:
        if not raw.strip():
            return self._flush()
        if raw.startswith("data:"):
            self._data.append(raw[5:].lstrip())
        return None

    def finish(self) -> dict[str, Any] | None:
        return self._flush()

    def _flush(self) -> dict[str, Any] | None:
        data, self._data = self._data, []
        if not data:
            return None
        try:
            message = json.loads("\n".join(data))
        except ValueError:
            return None
        if isinstance(message, dict) and message.get("id") == self.request_id:
            return message
        return None


@dataclass
class McpClient:
    """Один сервер: инициализация, списки, вызовы. ``notifications`` — счётчик уведомлений (список изменился)."""

    name: str
    transport: Any
    timeout_s: float = DEFAULT_TIMEOUT_S
    info: dict[str, Any] = field(default_factory=dict)
    closed: bool = False  # канал закрыт: клиент непригоден, сервер перезапустится при следующем подключении
    changed: bool = False  # сервер сообщил, что его списки изменились — перечитать при следующем prepare
    _next_id: int = 0
    _pending: dict[int, asyncio.Future[Any]] = field(default_factory=dict)
    _pump: asyncio.Task[None] | None = None

    async def start(self) -> dict[str, Any]:
        await self.transport.start()
        if self.transport.kind == STDIO and self._pump is None:
            self._pump = asyncio.get_running_loop().create_task(self._pump_stdio())
        result = await self.request(
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": dict(CLIENT_INFO)},
            what="инициализация",
        )
        self.info = result if isinstance(result, dict) else {}
        version = str(self.info.get("protocolVersion") or "")
        if version and hasattr(self.transport, "protocol_version"):
            self.transport.protocol_version = version  # дальше сервер ждёт эту версию в заголовке
        await self.notify("notifications/initialized", {})
        return self.info

    async def _pump_stdio(self) -> None:
        while True:
            message = await self.transport.receive()
            if not message:
                self.closed = True
                if hasattr(self.transport, "drained"):
                    await self.transport.drained()
                reason = self.transport.failure() if hasattr(self.transport, "failure") else f"MCP-сервер «{self.name}» закрыл канал"
                for future in list(self._pending.values()):
                    if not future.done():
                        future.set_exception(McpError(reason, code="mcp.closed"))
                self._pending.clear()
                return
            if "id" in message and "method" in message:  # запрос сервера к клиенту (sampling, roots, elicitation)
                await self._refuse(message)  # честный отказ: иначе сервер ждёт ответа
                continue
            if "id" not in message:  # уведомление сервера: нас интересует только «список изменился»
                if str(message.get("method") or "").endswith("list_changed"):
                    self.changed = True
                continue
            future = self._pending.pop(int(message["id"]), None)
            if future is not None and not future.done():
                future.set_result(message)

    async def _refuse(self, message: dict[str, Any]) -> None:
        """Ответ на запрос сервера: клиент не выполняет запросы сервера (модель и файлы остаются за ядром, I-08)."""
        try:
            await self.transport.send({"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32601, "message": f"клиент не поддерживает «{message.get('method')}»"}})
        except McpError:
            pass  # канал уже закрыт

    async def request(self, method: str, params: dict[str, Any], *, what: str = "") -> Any:
        self._next_id += 1
        message_id = self._next_id
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": message_id, "method": method, "params": params}
        try:
            if self.transport.kind == STDIO:
                future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
                self._pending[message_id] = future
                await self.transport.send(message)
                response = await asyncio.wait_for(asyncio.shield(future), self.timeout_s)
            else:
                response = await self.transport.exchange(message, timeout_s=self.timeout_s)
        except asyncio.TimeoutError:
            self._pending.pop(message_id, None)
            raise McpError(f"MCP-сервер «{self.name}» не ответил за {self.timeout_s:g} с ({what or method})", code="mcp.timeout") from None
        except McpError:
            raise
        except Exception as exc:  # noqa: BLE001 - транспорт упал: модель получает понятную ошибку
            self._pending.pop(message_id, None)
            raise McpError(f"MCP-сервер «{self.name}» недоступен ({what or method}): {type(exc).__name__}: {exc}", code="mcp.transport") from exc
        if not isinstance(response, dict):
            raise McpError(f"MCP-сервер «{self.name}» не вернул ответ на {what or method}", code="mcp.protocol")
        if "error" in response:
            error = response["error"] or {}
            raise McpError(f"MCP-сервер «{self.name}»: {error.get('message') or 'ошибка протокола'}", code=f"mcp.rpc.{error.get('code', 'unknown')}")
        return response.get("result")

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self.transport.send({"jsonrpc": "2.0", "method": method, "params": params})

    async def _paged(self, method: str, key: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(100):  # страниц больше не бывает — защита от зациклившего курсора
            params: dict[str, Any] = {"cursor": cursor} if cursor else {}
            page = await self.request(method, params, what=method.rsplit("/", 1)[-1])
            page = page if isinstance(page, dict) else {}
            items.extend(item for item in page.get(key) or [] if isinstance(item, dict))
            cursor = page.get("nextCursor")
            if not cursor:
                return items
        return items

    async def list_tools(self) -> list[dict[str, Any]]:
        return await self._paged("tools/list", "tools")

    async def list_resources(self) -> list[dict[str, Any]]:
        return await self._paged("resources/list", "resources")

    async def list_prompts(self) -> list[dict[str, Any]]:
        return await self._paged("prompts/list", "prompts")

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await self.request("tools/call", {"name": name, "arguments": arguments}, what=f"инструмент {name}")
        return result if isinstance(result, dict) else {"content": [], "isError": True}

    async def read_resource(self, uri: str) -> dict[str, Any]:
        result = await self.request("resources/read", {"uri": uri}, what=f"ресурс {uri}")
        return result if isinstance(result, dict) else {"contents": []}

    async def get_prompt(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        result = await self.request("prompts/get", {"name": name, "arguments": arguments or {}}, what=f"промпт {name}")
        return result if isinstance(result, dict) else {"messages": []}

    async def close(self) -> None:
        self.closed = True
        if self._pump is not None and not self._pump.done():
            self._pump.cancel()
        await self.transport.close()


__all__ = ["HTTP", "PROTOCOL_VERSION", "STDIO", "TRANSPORTS", "McpClient", "McpError", "SseParser", "StdioTransport", "HttpTransport"]
