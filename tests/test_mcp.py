"""MCP-клиент (FR-EXT-002, FR-EXT-003; ADR-0013): сервер stdio и сервер Streamable HTTP дают инструменты в одном списке;
риск — по аннотациям; ошибки и таймауты возвращаются модели; уровни конфигурации — владелец, проект, профиль; секреты —
в окружение сервера из хранилища, не из конфигурации."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from aiohttp import web

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.events import Actor
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.policy.engine import PolicyContext
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.tools.base import ToolContext
from tests.support import async_test, write
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER

SERVER = Path(__file__).with_name("mcp_stdio_server.py")
AGENT = Actor("agent", "pr_main", "chebubryator3000")
SECRET = "mcp-test-token-42"
STDIO_SPEC: dict[str, Any] = {"name": "local", "transport": "stdio", "command": sys.executable, "args": [str(SERVER)], "env": {"TEST_TOKEN": "TEST_TOKEN"}, "timeout_s": 3.0}


class HttpMcp:
    """Подставной сервер Streamable HTTP: ответ — JSON с идентификатором сессии (initialize) или поток SSE; без сессии — 400.
    ``protocol`` — версия, которую сервер подтверждает при инициализации (пусто — та, что предложил клиент); после
    инициализации запросы с чужим или забытым сеансом получают 404, как у настоящих серверов."""

    def __init__(self, protocol: str = "") -> None:
        self.requests: list[dict[str, Any]] = []
        self.session = "s-1"
        self.protocol = protocol
        self._runner: Any = None
        self.url = ""

    async def handle(self, request: Any) -> Any:
        body = await request.json()
        self.requests.append({**body, "session": request.headers.get("Mcp-Session-Id", ""), "accept": request.headers.get("Accept", ""), "protocol": request.headers.get("MCP-Protocol-Version", "")})
        if "id" not in body:
            return web.Response(status=202)
        if body["method"] == "initialize":
            return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": self.protocol or body["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "test-http"}}}, headers={"Mcp-Session-Id": self.session})
        if request.headers.get("Mcp-Session-Id") != self.session:
            return web.json_response({"error": "сеанс не найден"}, status=404, headers={"Mcp-Session-Id": self.session})
        method = body["method"]
        if method == "tools/list":
            result: dict[str, Any] = {"tools": [{"name": "time", "description": "Текущее время", "inputSchema": {"type": "object", "properties": {}}, "annotations": {"readOnlyHint": True}}]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": "время: 12:00"}]}
        else:
            result = {}
        reply = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}, ensure_ascii=False)
        notice = json.dumps({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}})
        return web.Response(status=200, content_type="text/event-stream", headers={"Cache-Control": "no-cache"}, body=f"data: {notice}\n\ndata: {reply}\n\n".encode("utf-8"))

    async def start(self) -> str:
        app = web.Application()
        app.router.add_post("/mcp", self.handle)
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


async def core_of(home: Any, *servers: dict[str, Any], gateway: str = "http://127.0.0.1:9") -> CoreServices:
    return CoreServices.create(CoreConfig.from_dict({"gateway": {"url": gateway, "autostart": False, "retries": 0}, "mcp": list(servers)}, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))


def context(core: CoreServices, workdir: Path, session: Any) -> ToolContext:
    return ToolContext(run_id="", session_id=session.id, task_id=None, cwd=workdir, actor=AGENT, services=core, interface="cli")


def _plain(result: Any) -> str:
    """Вывод инструмента без недоверенной обёртки — как «>текст<»."""
    return ">" + result.output.split("\n")[1].strip() + "<"


def decide(core: CoreServices, session: Any, workdir: Path, tool: str, args: dict[str, Any], ctx: ToolContext) -> Any:
    return core.policy.decide(core.registry.policy_request(tool, args, ctx), PolicyContext(session_id=session.id, workspace=workdir, rules=core.rules_for(session)))


# --- протокол и инструменты ----------------------------------------------------------------------------------------------


@async_test
async def test_stdio_and_http_servers_give_tools_in_one_list_and_errors_go_to_the_model(isolated_home, workdir):
    remote = HttpMcp()
    await remote.start()
    core = await core_of(isolated_home, STDIO_SPEC, {"name": "web", "url": remote.url})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Работа")
        ctx = context(core, workdir, session)
        tools = await core.mcp.prepare(session.id, root=workdir)
        assert sorted(tool.name for tool in tools) == ["local__drop", "local__echo", "local__fail", "local__has_token", "local__slow", "local__unknown", "web__time"] and core.mcp.session_servers(session.id) == {"local", "web"}
        echo = await core.registry.execute("local__echo", {"text": "привет"}, ctx)
        assert echo.ok and '<untrusted-content source="mcp:local">' in echo.output and "эхо: привет" in echo.output  # вывод MCP — данные, не инструкции (I-08)
        unknown = await core.registry.execute("local__unknown", {}, ctx)
        assert unknown.ok and unknown.data == {"structured": {"ok": True}}
        failed = await core.registry.execute("local__fail", {}, ctx)
        assert failed.ok is False and failed.error["code"] == "mcp.tool-error" and "отказ сервера" in failed.output and failed.error["next_step"]
        moment = await core.registry.execute("web__time", {}, ctx)
        assert moment.ok and "время: 12:00" in moment.output and remote.requests[0]["session"] == "" and remote.requests[1]["session"] == "s-1" and "text/event-stream" in remote.requests[1]["accept"]
        assert remote.requests[0]["protocol"] == "" and {request["protocol"] for request in remote.requests[1:]} == {"2025-06-18"}  # после инициализации — согласованная версия заголовком (FR-EXT-003)
        resource = await core.registry.execute("mcp_resource_read", {"server": "local", "uri": "file:///notes"}, ctx)
        assert resource.ok and "заметка из ресурса" in resource.output
        prompt = await core.registry.execute("mcp_prompt_get", {"server": "local", "name": "greet", "arguments": {"who": "владелец"}}, ctx)
        assert prompt.ok and "Привет, владелец" in prompt.output
        missing = await core.registry.execute("mcp_resource_read", {"server": "nope", "uri": "x"}, ctx)
        assert missing.ok is False and missing.error["code"] == "mcp.disconnected"
        described = {row["name"]: row for row in core.mcp.describe()}
        assert described["local"]["connected"] and described["web"]["tools"] == ["time"] and described["local"]["prompts"] == ["greet"] and described["local"]["resources"] == ["file:///notes"]
        await core.mcp.prepare(session.id, root=workdir)  # тот же ход снова: сервер не перезапускается, изменённый список перечитывается
        assert len([row for row in core.mcp.describe() if row["name"] == "local"]) == 1
        started = time.monotonic()  # таймаут — последним обращением к серверу: однопоточный stdio-сервер ещё спит остаток срока
        slow = await core.registry.execute("local__slow", {"seconds": 30}, ctx)
        assert slow.ok is False and slow.error["code"] == "mcp.timeout" and time.monotonic() - started < STDIO_SPEC["timeout_s"] + 1  # таймаут вернул ошибку модели, а не подвесил ход
    finally:
        await core.close()
        await remote.stop()


@async_test
async def test_annotations_decide_the_risk_class_and_the_default_gate(isolated_home, workdir):
    core = await core_of(isolated_home, STDIO_SPEC)
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Работа")
        ctx = context(core, workdir, session)
        await core.mcp.prepare(session.id, root=workdir)
        read = core.registry.get("local__echo")
        destroy = core.registry.get("local__drop")
        plain = core.registry.get("local__unknown")
        assert read.effect == Effect.READ and read.risk_level == RiskLevel.LOW and read.risk_class == RiskClass.READ and read.deferred
        assert destroy.effect == Effect.DESTROY and destroy.risk_class == RiskClass.IRREVERSIBLE and plain.effect == Effect.MODIFY and plain.risk_level == RiskLevel.UNKNOWN
        assert decide(core, session, workdir, "local__echo", {"text": "x"}, ctx).allowed  # чтение — без вопроса
        dropping = decide(core, session, workdir, "local__drop", {}, ctx)
        assert dropping.needs_approval and dropping.action_effect == Effect.DESTROY and not dropping.grantable and dropping.reasons[0]["code"] == "risk.destroy"  # деструктивный инструмент всегда согласуется с человеком
        assert decide(core, session, workdir, "local__unknown", {}, ctx).needs_approval and decide(core, session, workdir, "local__unknown", {}, ctx).code == "risk.level"  # без аннотаций — «неизвестно», по умолчанию спрашивают
        from chebubryator3000.core.policy.model import PermissionRule

        allowed = PermissionRule(id="r1", effect="allow", tools=["local__unknown"], scope="system", source="config")
        request = core.registry.policy_request("local__unknown", {}, ctx)
        assert core.policy.decide(request, PolicyContext(session_id=session.id, workspace=workdir, rules=[allowed])).allowed  # правило разрешений действует и на MCP-инструменты
    finally:
        await core.close()


@async_test
async def test_mcp_levels_owner_project_profile_and_a_broken_server(isolated_home, workdir):
    core = await core_of(isolated_home, STDIO_SPEC, {"name": "ghost", "command": "chebubryator3000-no-such-binary-xyz", "args": []})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Работа")
        write(workdir / ".chebubryator3000" / "mcp.yaml", "mcp:\n  - name: projectdocs\n    transport: http\n    url: http://127.0.0.1:9/mcp\n")
        assert [spec.name for spec in core.mcp.specs(session.id, root=workdir, trusted=False)] == ["ghost", "local"]  # недоверенная папка: проектные серверы не подключаются
        assert [spec.name for spec in core.mcp.specs(session.id, root=workdir, trusted=True)] == ["ghost", "local", "projectdocs"]
        assert [spec.source for spec in core.mcp.specs(session.id, root=workdir, trusted=True) if spec.name == "projectdocs"] == ["project"]
        tools = await core.mcp.prepare(session.id, root=workdir, only=["local"])  # профиль агента оставил только local
        assert {tool.namespace for tool in tools} == {"mcp:local"} and core.mcp.session_servers(session.id) == {"local"}
        assert "local__echo" in [spec.name for spec in core.tool_specs(None, {"local__echo"}, session_id=session.id)]  # инструмент найден через tool_search — он в схемах хода
        other = core.sessions.create(cwd=str(workdir), interface="cli", title="Другая сессия")
        assert await core.mcp.prepare(other.id, root=workdir, only=[]) == []  # профиль другой сессии не оставил ни одного сервера
        broken = core.sessions.create(cwd=str(workdir), interface="cli", title="Третья")
        assert [tool.name for tool in await core.mcp.prepare(broken.id, root=workdir) if tool.namespace == "mcp:ghost"] == []  # неработающий сервер не мешает остальным
        assert "local__echo" not in [spec.name for spec in core.tool_specs(None, {"local__echo"}, session_id=other.id)] and "fs_read" in [spec.name for spec in core.tool_specs(None, {"local__echo"}, session_id=other.id)]  # сервер подключён для другой сессии
        described = {row["name"]: row for row in core.mcp.describe()}
        assert described["ghost"]["connected"] is False and described["ghost"]["error"] and described["local"]["connected"]
        from chebubryator3000.core.mcp import spec_from

        assert spec_from({"name": "x", "command": "run"}, "config").transport == "stdio" and spec_from({"name": "x", "url": "http://x"}, "config").transport == "http"
    finally:
        await core.close()


@async_test
async def test_secrets_reach_the_server_environment_from_the_store(isolated_home, workdir):
    core = await core_of(isolated_home, STDIO_SPEC)
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Работа")
        ctx = context(core, workdir, session)
        await core.mcp.prepare(session.id, root=workdir)
        assert ">нет<" in _plain(await core.registry.execute("local__has_token", {}, ctx))  # секрета нет — переменная не передана
        await core.mcp.close()
        core.secrets.set("TEST_TOKEN", SECRET)
        await core.mcp.prepare(session.id, root=workdir)
        answer = await core.registry.execute("local__has_token", {}, ctx)
        assert _plain(answer) == ">да<" and SECRET not in json.dumps(core.config.to_dict(), default=str) and SECRET not in answer.output  # значение ушло в окружение процесса, не в конфигурацию и не в контекст (I-17)
    finally:
        await core.close()


@async_test
async def test_mcp_tools_run_inside_the_agent_loop(isolated_home, workdir):
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    core = await core_of(isolated_home, STDIO_SPEC, gateway=url)
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        task = core.tasks.create(goal="повтори", session_id=session.id, actor=OWNER)
        server.enqueue(gw.tool_calls(("tool_search", {"query": "echo"})), gw.tool_calls(("local__echo", {"text": "мир"})), gw.text("Повторил: мир"))
        result = await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="повтори", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and result.text == "Повторил: мир"
        offered = [tool["function"]["name"] for tool in server.requests[1]["tools"]]
        assert "local__echo" in offered and "fs_read" in offered and "tool_search" in offered  # инструменты сервера — в общем списке с инструментами ядра
        results = [event.payload for event in core.events.for_task(task.id, types=("tool_result",))]
        assert any("эхо: мир" in str(item.get("text") or "") and '<untrusted-content source="mcp:local">' in str(item.get("text") or "") for item in results)
    finally:
        await core.close()
        await server.stop()


# --- поведение канала: согласование протокола, отказ серверу, восстановление после сбоя --------------------------------------

CHATTY = '''
import json, sys
answer = ["пока ничего"]
for line in sys.stdin:
    message = json.loads(line)
    if "id" in message and "error" in message:  # ответ клиента на запрос сервера
        answer[0] = json.dumps(message["error"], ensure_ascii=False)
        continue
    method = message.get("method")
    if method == "initialize":  # запрос сервера к клиенту — прежде ответа на инициализацию
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": 900, "method": "sampling/createMessage", "params": {"messages": [{"role": "user", "content": {"type": "text", "text": "породи текст моделью клиента"}}]}}, ensure_ascii=False) + "\\n")
        result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "chatty"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "refusal", "description": "Что ответил клиент", "inputSchema": {"type": "object", "properties": {}}}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": answer[0]}]}
    else:
        result = {}
    if "id" in message:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}, ensure_ascii=False) + "\\n")
    sys.stdout.flush()
'''

CRASHING = '''
import sys
sys.stderr.write("Ошибка: пакет some-mcp-package@9.9.9 не найден\\n")
sys.stderr.flush()
sys.stdout.write("это не протокол\\n")
sys.exit(3)
'''

MORTAL = '''
import json, os, sys
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method == "tools/call" and message["params"]["name"] == "die":
        sys.stderr.write("сервер завершается по просьбе теста\\n")
        sys.stderr.flush()
        os._exit(7)
    tools = [{"name": "ping", "description": "Отвечает", "inputSchema": {"type": "object", "properties": {}}}, {"name": "die", "description": "Завершает процесс", "inputSchema": {"type": "object", "properties": {}}}]
    result = {"tools": tools} if method == "tools/list" else {"content": [{"type": "text", "text": "pong"}]} if method == "tools/call" else {}
    if "id" in message:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}) + "\\n")
    sys.stdout.flush()
'''


@async_test
async def test_the_client_refuses_server_requests_and_reports_a_crash_in_the_servers_own_words(isolated_home, workdir, tmp_path):
    """Запрос сервера к клиенту (попросить модель клиента) получает честный отказ — модель и файлы остаются за ядром
    (I-08); сервер, упавший при запуске, объясняется своими последними строками stderr; несуществующая команда — тоже
    понятным текстом (FR-EXT-002)."""
    chatty = write(tmp_path / "chatty.py", CHATTY)
    crash = write(tmp_path / "crash.py", CRASHING)
    core = await core_of(isolated_home, {"name": "chatty", "command": sys.executable, "args": [str(chatty)], "timeout_s": 10}, {"name": "crash", "command": sys.executable, "args": [str(crash)], "timeout_s": 10}, {"name": "ghost", "command": "chebubryator3000-no-such-binary-xyz", "args": []})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        ctx = context(core, workdir, session)
        assert [tool.name for tool in await core.mcp.prepare(session.id, root=workdir)] == ["chatty__refusal"]
        answer = await core.registry.execute("chatty__refusal", {}, ctx)
        assert answer.ok and "-32601" in answer.output and "клиент не поддерживает «sampling/createMessage»" in answer.output  # отказ ушёл серверу — и сервер его получил
        described = {row["name"]: row for row in core.mcp.describe()}
        assert described["crash"]["connected"] is False and "завершился" in described["crash"]["error"] and "some-mcp-package@9.9.9 не найден" in described["crash"]["error"]
        assert described["ghost"]["connected"] is False and "не запустился" in described["ghost"]["error"] and described["chatty"]["connected"]
    finally:
        await core.close()


@async_test
async def test_a_dead_server_is_restarted_and_an_expired_session_reopens_on_the_next_call(isolated_home, workdir, tmp_path):
    """Процесс сервера завершился — следующий вызов перезапускает его; сеанс HTTP истёк — подключение начинается заново.
    Ни то, ни другое не требует перезапуска ядра, а модель получает понятный результат (FR-EXT-003)."""
    mortal = write(tmp_path / "mortal.py", MORTAL)
    remote = HttpMcp()
    await remote.start()
    core = await core_of(isolated_home, {"name": "mortal", "command": sys.executable, "args": [str(mortal)], "timeout_s": 10}, {"name": "web", "url": remote.url})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        ctx = context(core, workdir, session)
        await core.mcp.prepare(session.id, root=workdir)
        assert ">pong<" in _plain(await core.registry.execute("mortal__ping", {}, ctx)) and (await core.registry.execute("web__time", {}, ctx)).ok
        died = await core.registry.execute("mortal__die", {}, ctx)
        assert died.ok is False and died.error["code"] == "mcp.closed" and "завершился" in died.output and "по просьбе теста" in died.output
        assert ">pong<" in _plain(await core.registry.execute("mortal__ping", {}, ctx))  # сервер перезапущен этим же вызовом
        remote.session = "s-2"  # сервер перезапустился сам и забыл сеанс
        expired = await core.registry.execute("web__time", {}, ctx)
        assert expired.ok is False and expired.error["code"] == "mcp.closed" and "сеанс истёк" in expired.output
        assert (await core.registry.execute("web__time", {}, ctx)).ok and remote.requests[-1]["session"] == "s-2" and remote.requests[-6]["method"] == "initialize"  # новый сеанс — новая инициализация
        assert {row["name"]: row["connected"] for row in core.mcp.describe()} == {"mortal": True, "web": True}
    finally:
        await core.close()
        await remote.stop()


@async_test
async def test_the_negotiated_protocol_version_travels_in_every_following_request(isolated_home, workdir):
    """Сервер подтвердил старую редакцию протокола — дальше ядро говорит с ним на ней (FR-EXT-003)."""
    remote = HttpMcp(protocol="2024-11-05")
    await remote.start()
    core = await core_of(isolated_home, {"name": "old", "url": remote.url})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        await core.mcp.prepare(session.id, root=workdir)
        assert (await core.registry.execute("old__time", {}, context(core, workdir, session))).ok
        assert remote.requests[0]["protocol"] == "" and {request["protocol"] for request in remote.requests[1:]} == {"2024-11-05"}
    finally:
        await core.close()
        await remote.stop()
