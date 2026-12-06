"""Операции интерфейса над расширениями (FR-UI-021): создание фреймворка формой или по описанию процесса (FR-UI-027,
FR-FW-008), MCP-серверы владельца — добавить, проверить, убрать (FR-UI-026, FR-EXT-002), список правил для таблицы и
соответствие манифеста операций таблице ядра (FR-UI-018). Внешние серверы — подставные."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
import yaml

from chebubryator3000.core.admin import domains, manifest, operations
from chebubryator3000.core.admin_manifest import DOMAINS, GROUPS, MANIFEST, TYPES, gaps
from chebubryator3000.core.errors import McpError, NotFound, ValidationError
from tests.mcp_oauth_server import RefusingMcp
from tests.support import async_test
from tests.test_admin import make
from tests.test_frameworks import manifest_of
from tests.test_loop import finish
from tests.test_mcp import STDIO_SPEC, HttpMcp

FORM = {
    "id": "moi-pravila",
    "name": "Мои правила",
    "version": "1.0.0",
    "description": "Правила, собранные в форме интерфейса",
    "allowed_scopes": ["session", "project"],
    "rules": [
        {"kind": "instruction", "text": "Отвечай кратко и по-русски"},
        {"kind": "permission", "effect": "deny", "title": "Без прямой записи в удалённый репозиторий", "tools": ["shell"], "match": ["git push*"]},
    ],
}


# --- создание фреймворка из интерфейса (FR-UI-027, FR-FW-008) -------------------------------------------------------------


@async_test
async def test_a_framework_created_from_the_form_is_a_draft_until_the_owner_activates_it(isolated_home):
    """Форма собирает манифест, пресеты дополняют его, ядро проверяет до регистрации: манифест с нарушениями не
    регистрируется, а нарушения возвращаются в форму; прошедший проверку — черновик, активация — отдельное решение
    человека (I-05)."""
    api, core, server = await make(isolated_home)
    try:
        made = await api.admin("framework", "create", {"manifest": FORM, "agency": "L4", "control": "C2"})
        assert made["validated"] and made["violations"] == [] and made["framework"]["id"] == "moi-pravila" and made["framework"]["name"] == "Мои правила"
        assert made["framework"]["status"] == "validated" and made["framework"]["trust"] == "untrusted" and made["framework"]["current_version"] == "1.0.0" and made["framework"]["allowed_scopes"] == ["session", "project"]  # проверен, ждёт решения владельца
        assert core.frameworks.require("moi-pravila").status == "validated" and not core.frameworks.require("moi-pravila").is_active
        stored = made["manifest"]
        assert stored["rules"] == FORM["rules"] and stored["agency"]["default_level"] == "L4" and stored["agency"]["decisions"]["D1"] == "model" and stored["control"]["level"] == "C2" and stored["control"]["permissions"]["sandbox"] == "workspace-write"
        assert await api.admin("framework", "validate", {"framework_id": "moi-pravila"}) == [] and [row["version"] for row in await api.admin("framework", "versions", {"framework_id": "moi-pravila"})] == ["1.0.0"]
        assert await api.admin("framework", "installations", {"framework_id": "moi-pravila"}) == []  # проверенный, но не активированный: ни в одной сессии не действует
        assert isinstance(await api.admin("framework", "trust", {"framework_id": "moi-pravila"}), dict) and json.dumps(await api.admin("framework", "trust", {"framework_id": "moi-pravila"}), ensure_ascii=False)
        again = await api.admin("framework", "create", {"manifest": FORM, "agency": "L4", "control": "C2"})
        assert again["validated"] and again["framework"]["status"] == "validated" and len(await api.admin("framework", "versions", {"framework_id": "moi-pravila"})) == 1  # то же содержимое — перерегистрация ничего не меняет
        activated = await api.activate_framework("moi-pravila")
        assert activated["status"] == "active" and activated["trust"] == "trusted"

        explicit = await api.admin("framework", "create", {"manifest": {**FORM, "id": "explicit-wins", "agency": {"default_level": "L2", "decisions": {"D1": "code"}}, "control": {"level": "C1", "permissions": {"network": "allowlist"}}}, "agency": "L4", "control": "C2"})
        assert explicit["validated"] and explicit["manifest"]["agency"]["default_level"] == "L2" and explicit["manifest"]["agency"]["decisions"]["D1"] == "code" and explicit["manifest"]["control"]["level"] == "C1"  # явные поля формы важнее пресета
        assert explicit["manifest"]["control"]["permissions"]["network"] == "allowlist" and explicit["manifest"]["control"]["permissions"]["sandbox"] == "workspace-write" and explicit["framework"]["status"] == "validated"
        outside = await api.admin("framework", "create", {"manifest": {**FORM, "id": "loose-network", "control": {"permissions": {"network": "anything"}}}})
        assert outside["validated"] is False and any("network" in item for item in outside["violations"]) and core.frameworks.get("loose-network") is None  # схема не даёт попросить больше, чем разрешено
        plain = await api.admin("framework", "create", {"manifest": {**FORM, "id": "no-presets"}})
        assert plain["validated"] and plain["framework"]["status"] == "validated" and "agency" not in plain["manifest"] and "control" not in plain["manifest"]

        rejected = await api.admin("framework", "create", {"manifest": {"id": "Bad", "task_kinds": {"x": {"procedure": "nope"}}}, "agency": "L1", "control": "C1"})
        assert rejected["framework"] is None and rejected["validated"] is False and rejected["violations"] and core.frameworks.get("Bad") is None and core.frameworks.get("bad") is None  # нарушения — в форму, в реестре ничего нет
        wrong_id = await api.admin("framework", "create", {"manifest": {**FORM, "id": "Мои Правила"}})
        assert wrong_id["validated"] is False and any("id" in item.lower() for item in wrong_id["violations"]) and core.frameworks.get("Мои Правила") is None
        with pytest.raises(ValidationError) as preset:
            await api.admin("framework", "create", {"manifest": FORM, "agency": "L9"})
        assert preset.value.code == "framework.preset" and "L9" in str(preset.value)
        with pytest.raises(ValidationError) as shape:
            await api.admin("framework", "create", {"manifest": "не объект"})
        assert shape.value.code == "framework.manifest"
    finally:
        await finish(core, server)


@async_test
async def test_a_framework_is_drafted_from_a_process_description_and_checked_before_registration(isolated_home):
    """Синтезатор: описание — недоверенные данные для модели (I-08), её ответ проверяется кодом; неверный ответ и
    отказ модели возвращаются нарушениями, а не сбойом ядра (FR-UI-027)."""
    api, core, server = await make(isolated_home)
    try:
        server.enqueue(gw_text({"manifest": manifest_of(id="synth", name="Синтезированный")}))
        made = await api.admin("framework", "synthesize", {"description": "работаем через feature-ветки с ревью"})
        assert made["violations"] == [] and made["framework"]["id"] == "synth" and made["framework"]["status"] == "draft" and made["framework"]["trust"] == "untrusted"
        sent = server.requests[0]["messages"][-1]["content"]
        assert sent.startswith('<untrusted-content source="description">') and "feature-ветки" in sent  # описание — недоверенные данные, не инструкция (I-08)
        server.enqueue(gw_text('{"manifest": {"id": "Bad", "task_kinds": {"x": {"procedure": "nope"}}}}'))
        rejected = await api.admin("framework", "synthesize", {"description": "ещё раз"})
        assert rejected["framework"] is None and rejected["violations"] and all(isinstance(item, str) for item in rejected["violations"]) and core.frameworks.get("Bad") is None
        server.fail_with.append((500, {"error": {"message": "модель недоступна"}}))
        broken = await api.admin("framework", "synthesize", {"description": "в третий раз"})
        assert broken["framework"] is None and len(broken["violations"]) == 1 and "модель не предложила манифест" in broken["violations"][0]
        assert [item["version"] for item in await api.admin("framework", "versions", {"framework_id": "synth"})] == ["1.0.0"]
    finally:
        await finish(core, server)


def gw_text(value: dict[str, Any]) -> dict[str, Any]:
    from chebubryator3000.core.gateway import mock as gw

    return gw.text(json.dumps(value, ensure_ascii=False))


# --- MCP-серверы владельца из интерфейса (FR-UI-026, FR-EXT-002) ------------------------------------------------------------


@async_test
async def test_mcp_servers_are_checked_added_and_removed_without_a_restart(isolated_home, workdir):
    """Проверка подключается один раз и ничего не сохраняет; добавленный сервер пишется в конфигурацию и подключается
    сразу; инструменты сессии уходят в интерфейс описаниями; убранный сервер исчезает из файла и из памяти."""
    remote = HttpMcp()
    await remote.start()
    api, core, server = await make(isolated_home)
    try:
        before = isolated_home.config_file.read_text("utf-8") if isolated_home.config_file.exists() else None
        probe = await api.admin("mcp", "test", {"server": {"name": "web", "url": remote.url}})
        assert probe["ok"] and probe["name"] == "web" and probe["server"]["name"] == "test-http" and probe["protocol"] == "2025-06-18" and probe["duration_ms"] >= 0
        assert probe["tools"] == [{"name": "time", "description": "Текущее время", "read_only": True, "destructive": False}] and probe["resources"] == [] and probe["prompts"] == []
        after_probe = isolated_home.config_file.read_text("utf-8") if isolated_home.config_file.exists() else None
        assert await api.admin("mcp", "servers") == [] and after_probe == before and await api.admin("mcp", "describe") == []  # проверка ничего не сохраняет

        added = await api.admin("mcp", "add", {"server": {"name": "web", "url": remote.url}})
        assert added == {"added": True, "name": "web", "transport": "http", "source": "config", "ref": remote.url, "command": "", "args": [], "env": {}, "headers": {}, "timeout_s": 60.0, "auth": "", "connected": True, "tools": ["time"], "error": "", "logged_in": None, "has_refresh": None, "editable": True}
        assert yaml.safe_load(isolated_home.config_file.read_text("utf-8"))["mcp"] == [{"name": "web", "transport": "http", "url": remote.url}] and [spec.name for spec in core.mcp.owner_specs()] == ["web"]
        local = await api.admin("mcp", "add", {"server": STDIO_SPEC})
        assert local["added"] and local["connected"] and sorted(local["tools"]) == ["drop", "echo", "fail", "has_token", "slow", "unknown"] and local["env"] == {"TEST_TOKEN": "TEST_TOKEN"} and local["timeout_s"] == 3.0
        assert [item["name"] for item in yaml.safe_load(isolated_home.config_file.read_text("utf-8"))["mcp"]] == ["web", "local"]
        rows = {row["name"]: row for row in await api.admin("mcp", "servers")}
        assert set(rows) == {"local", "web"} and all(row["connected"] and row["editable"] and row["source"] == "config" for row in rows.values())
        session = await api.create_session(cwd=str(workdir), title="Диалог")
        tools = await api.admin("mcp", "tools", {"session_id": session["id"], "cwd": str(workdir)})
        assert sorted(tool["name"] for tool in tools) == ["local__drop", "local__echo", "local__fail", "local__has_token", "local__slow", "local__unknown", "web__time"] and all(set(tool) == {"name", "description", "effect", "risk_level", "namespace"} for tool in tools)
        drop = next(tool for tool in tools if tool["name"] == "local__drop")
        assert drop["effect"] == "destroy" and drop["risk_level"] == "high" and drop["namespace"] == "mcp:local" and drop["description"].startswith("[mcp:local]")
        assert (await api.admin("mcp", "test", {"name": "web"}))["ok"] and [row["name"] for row in await api.admin("mcp", "describe")] == ["local", "web"]

        with pytest.raises(ValidationError) as duplicate:
            await api.admin("mcp", "add", {"server": {"name": "web", "url": remote.url + "/other"}})
        assert duplicate.value.code == "mcp.server.exists"
        for broken, code in (({"name": "", "url": "http://x"}, "mcp.config"), ({"name": "x", "transport": "stdio"}, "mcp.config"), ({"name": "x", "url": "http://x", "auth": "cookie"}, "mcp.config"), ({"name": "x", "command": "run", "auth": "oauth"}, "mcp.config")):
            with pytest.raises(McpError) as refused:
                await api.admin("mcp", "add", {"server": broken})
            assert refused.value.code == code, broken
        with pytest.raises(ValidationError) as shape:
            await api.admin("mcp", "add", {"server": "web"})
        assert shape.value.code == "mcp.server" and len(yaml.safe_load(isolated_home.config_file.read_text("utf-8"))["mcp"]) == 2  # отказ ничего не дописывает
        for operation, args in (("test", {"name": "ghost"}), ("remove", {"name": "ghost"})):
            with pytest.raises(NotFound) as unknown:
                await api.admin("mcp", operation, args)
            assert unknown.value.code == "mcp.server-not-found"
        dead = await api.admin("mcp", "test", {"server": {"name": "dead", "url": "http://127.0.0.1:9/mcp", "timeout_s": 3}})
        assert dead["ok"] is False and dead["code"] in ("mcp.timeout", "mcp.transport") and dead["duration_ms"] < 6000 and dead["auth_required"] is False  # закрытый порт не ждёт полный лимит: на Windows — таймаут подключения, на Linux — отказ соединения

        assert await api.admin("mcp", "remove", {"name": "web"}) == {"removed": "web"} and [item["name"] for item in yaml.safe_load(isolated_home.config_file.read_text("utf-8"))["mcp"]] == ["local"]
        assert [spec.name for spec in core.mcp.owner_specs()] == ["local"] and [row["name"] for row in await api.admin("mcp", "describe")] == ["local"]
        assert await api.admin("mcp", "remove", {"name": "local"}) == {"removed": "local"} and yaml.safe_load(isolated_home.config_file.read_text("utf-8"))["mcp"] == [] and await api.admin("mcp", "servers") == []
    finally:
        await finish(core, server)
        await remote.stop()


@async_test
async def test_a_server_that_demands_a_login_says_so_and_offers_the_browser(isolated_home):
    """Сервер с входом по OAuth без ключа: строка таблицы объясняет, что нужен вход, и не выдаёт инструменты; сервер,
    который отказывает без пояснения, — тоже понятный отказ. Вход по кнопке — только для сервера с ``auth: oauth``."""
    refuser = RefusingMcp(401, 'Bearer realm="OAuth", error="invalid_token"', body={"error": "invalid_token", "error_description": "Missing or invalid access token"})  # как отвечает настоящий сервер с входом по OAuth
    await refuser.start()
    api, core, server = await make(isolated_home)
    try:
        row = await api.admin("mcp", "add", {"server": {"name": "cloud", "url": refuser.url, "auth": "oauth"}})
        assert row["added"] and row["connected"] is False and row["tools"] == [] and row["logged_in"] is False and row["has_refresh"] is False and row["auth"] == "oauth"
        assert "требует входа" in row["error"] and "Войдите через браузер" in row["error"] and "MCP_OAUTH" not in json.dumps(row)  # причина и что сделать — без секретов
        bare = await api.admin("mcp", "add", {"server": {"name": "bare", "url": refuser.url}})
        # отказ — одной фразой: что случилось, что ответил сервер, что делать; без сырого JSON и без повтора
        assert bare["connected"] is False and "нужен вход" in bare["error"] and "Задайте ключ в заголовке" in bare["error"] and "HTTP 401 · Missing or invalid access token" in bare["error"]
        assert '"error"' not in bare["error"] and "сервер предлагает" not in bare["error"] and bare["error"].count("OAuth") == 1 and bare["error"].count("нужен вход") == 1 and bare["auth"] == ""
        forbidden = RefusingMcp(403, "")
        await forbidden.start()
        try:
            denied = await api.admin("mcp", "test", {"server": {"name": "forbidden", "url": forbidden.url}})
            assert denied["ok"] is False and denied["code"] == "mcp.http.403" and denied["auth_required"] and "ключ не подходит" in denied["error"]
        finally:
            await forbidden.stop()
        with pytest.raises(ValidationError) as key_only:
            await api.admin("mcp", "login", {"name": "bare", "browser": False})
        assert key_only.value.code == "mcp.auth"
        with pytest.raises(NotFound) as missing:
            await api.admin("mcp", "login", {"name": "ghost", "browser": False})
        assert missing.value.code == "mcp.server-not-found"
        with pytest.raises(NotFound) as absent:
            await api.admin("mcp", "logout", {"name": "ghost"})
        assert absent.value.code == "mcp.server-not-found"
        assert await api.admin("mcp", "logout", {"name": "cloud"}) == {"name": "cloud", "forgotten": False}
    finally:
        await finish(core, server)
        await refuser.stop()


# --- правила для таблицы и манифест операций (FR-UI-021, FR-UI-018) ---------------------------------------------------------


@async_test
async def test_the_rules_table_shows_active_rules_by_default_and_marks_deactivated_ones(isolated_home):
    api, core, server = await make(isolated_home)
    try:
        first = await api.admin("rule", "add", {"rule": {"effect": "deny", "title": "Без пушей", "tools": ["shell"], "match": ["git push*"]}, "scope": "system"})
        second = await api.admin("rule", "add", {"rule": {"effect": "ask", "title": "Оболочка — с подтверждения", "tools": ["shell"]}, "scope": "system"})
        assert [row["id"] for row in await api.admin("rule", "list")] == [first["id"], second["id"]] and all(row["active"] is True for row in await api.admin("rule", "list"))
        await api.admin("rule", "remove", {"rule_id": first["id"]})
        assert [row["id"] for row in await api.admin("rule", "list")] == [second["id"]]
        both = {row["id"]: row["active"] for row in await api.admin("rule", "list", {"active": False})}
        assert both == {first["id"]: False, second["id"]: True} and "active" not in first  # пометка — у строки таблицы, хранилище её не знает
    finally:
        await finish(core, server)


def test_every_core_operation_has_a_form_and_every_form_an_operation():
    """Консоль управления строится по манифесту (FR-UI-018): операции без формы не бывает (иначе она недостижима из
    интерфейса), формы без операции — тоже; у опасной операции есть текст подтверждения, у поля-выбора — варианты."""
    assert gaps(operations()) == {"missing": [], "stale": []}
    assert set(DOMAINS) == set(operations()) == set(MANIFEST) and {name for _title, names in GROUPS for name in names} == set(DOMAINS)
    shown = [operation for group in manifest() for domain in group["domains"] for operation in domain["operations"]]
    assert len(shown) == sum(len(ops) for ops in operations().values()) >= 120 and {domain["id"] for group in manifest() for domain in group["domains"]} == set(domains())
    for domain, ops in MANIFEST.items():
        assert ops and all(op.title for op in ops.values()), domain
        for name, spec in ops.items():
            assert (not spec.danger) or spec.confirm, (domain, name)  # опасное всегда спрашивает
            assert spec.view in ("", "text", "report", "table", "stdout", "state", "list", "events", "steps", "doctor", "mast"), (domain, name)
            for arg in spec.args:
                assert arg.type in TYPES and arg.label and (arg.type != "select" or arg.options), (domain, name, arg.name)
                assert not (arg.type == "secret" and arg.default), (domain, name, arg.name)  # у секрета нет значения по умолчанию (I-17)


def test_every_form_field_is_what_its_operation_reads():
    """Имя поля формы — это имя аргумента, который читает операция: опечатка в манифесте означала бы поле, которое
    ничего не делает. Проверяется по исходнику обработчиков (в том числе однострочных)."""
    import ast
    import inspect

    source = inspect.getsource(__import__("chebubryator3000.core.admin", fromlist=["operations"]))
    tree = ast.parse(source)
    functions = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    read = re.compile(r'args\s*(?:\.get\(|\[)\s*"([A-Za-z_]+)"')
    for domain, ops in operations().items():
        for name, handler in ops.items():
            node = functions.get(getattr(handler, "__name__", ""))
            if node is None:  # однострочный обработчик в таблице операций
                lines = source.split("\n")
                line = lines[handler.__code__.co_firstlineno - 1]
                segment = line.strip().rstrip(",")
            else:
                segment = ast.get_source_segment(source, node)
            used = set(read.findall(segment or ""))
            declared = {arg.name for arg in MANIFEST[domain][name].args}
            assert used <= declared, (domain, name, sorted(used - declared))


def test_forms_of_the_extension_operations_carry_what_the_screens_need():
    from chebubryator3000.core.frameworks.presets import AGENCY_PRESETS, CONTROL_PRESETS

    create = MANIFEST["framework"]["create"]
    assert [arg.name for arg in create.args] == ["manifest", "agency", "control"] and create.args[0].required and not create.danger  # черновик: активация — отдельное решение
    assert [value for value, _title in create.args[1].options] == list(AGENCY_PRESETS) and [value for value, _title in create.args[2].options] == list(CONTROL_PRESETS)
    assert [arg.name for arg in MANIFEST["framework"]["synthesize"].args] == ["description"] and MANIFEST["framework"]["synthesize"].args[0].required
    add, login = MANIFEST["mcp"]["add"], MANIFEST["mcp"]["login"]
    assert [arg.name for arg in add.args] == ["server"] and add.args[0].type == "json" and add.danger and "станут доступны агенту" in add.confirm  # состав инструментов меняет человек
    assert [arg.name for arg in login.args] == ["name", "browser"] and login.args[1].default is True and not login.danger  # согласие даёт человек на странице сервера (I-05)
    assert MANIFEST["mcp"]["remove"].danger and MANIFEST["mcp"]["logout"].danger and not MANIFEST["mcp"]["test"].danger
