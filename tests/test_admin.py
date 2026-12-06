"""Администрирование через контракт (core.admin): операции выполняются в процессе ядра и доступны тонкому клиенту
по тому же адресу; секреты наружу не читаются; неизвестная операция — ошибка с перечнем."""

from __future__ import annotations

import warnings

from aiohttp.test_utils import TestClient, TestServer

import pytest

from chebubryator3000.core.admin import domains
from chebubryator3000.core.api import CoreApi
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import NotFound
from chebubryator3000.core.evals import BoundaryShiftDenied
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.web.server import create_app
from tests.support import async_test
from tests.test_gateway import CATALOG
from tests.test_loop import finish

TOKEN = "токен"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


async def make(home) -> tuple[CoreApi, CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    data = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    core = CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    return CoreApi(core), core, server


@async_test
async def test_admin_operations_run_inside_the_core(isolated_home, workdir):
    api, core, server = await make(isolated_home)
    try:
        assert {"rule", "secret", "schedule", "decision", "config", "sandbox", "memory", "skill", "profile", "framework", "budget", "workspace", "blueprint", "eval", "plugin", "mcp", "hook", "calendar", "trigger", "procedure", "openspec", "outbox"} <= set(domains())
        session = await api.create_session(cwd=str(workdir))
        rule = await api.admin("rule", "add", {"rule": {"kind": "permission", "effect": "deny", "title": "Никаких пушей", "tools": ["shell"], "match": ["git push*"]}, "scope": "session", "session_id": session["id"]})
        assert rule["title"] == "Никаких пушей" and rule["scope"] == "session" and [item["id"] for item in await api.admin("rule", "list")] == [rule["id"]]
        assert (await api.admin("rule", "remove", {"rule_id": rule["id"]}))["id"] == rule["id"] and await api.admin("rule", "list") == []
        assert await api.admin("secret", "set", {"name": "GITHUB_TOKEN", "value": "ghp_секрет"}) == {"name": "GITHUB_TOKEN", "saved": True}
        assert core.secrets.get("GITHUB_TOKEN") == "ghp_секрет" and await api.secrets() == ["GITHUB_TOKEN"]  # значение наружу не отдаётся — только имя (I-17)
        assert await api.admin("secret", "remove", {"name": "GITHUB_TOKEN"}) == {"removed": True} and (await api.admin("secret", "status"))["encrypted"] in (True, False)
        job = await api.admin("schedule", "add", {"kind": "notify", "title": "Встать", "cron": "0 9 * * *", "action": {"text": "Пора"}})
        assert job["title"] == "Встать" and job["cron"] == "0 9 * * *" and [item["id"] for item in await api.jobs()] == [job["id"]]
        await api.admin("schedule", "remove", {"job_id": job["id"]})
        assert await api.jobs() == []
        assert "D1" in str(await api.admin("decision", "list")) and (await api.admin("identity", "whoami"))["kind"] == "human"
        assert "code" in str(await api.admin("decision", "bind", {"point": "D8", "decider": "code", "scope": "system"}))
        with pytest.raises(BoundaryShiftDenied):  # границу к «модель» сдвигают только с отчётом оценки (FR-FW-013)
            await api.admin("decision", "bind", {"point": "D4", "decider": "model", "scope": "system"})
        config = await api.admin("config", "get")
        assert config["gateway"]["url"].startswith("http://127.0.0.1") and await api.admin("config", "set", {"key": "timezone", "value": "Europe/Berlin"}) == {"key": "timezone", "value": "Europe/Berlin", "restart": True}
        assert (await api.admin("config", "set", {"key": "web.port", "value": "4100"}))["value"] == 4100  # тип берётся у прежнего значения
        saved = isolated_home.config_file.read_text(encoding="utf-8")
        assert "Europe/Berlin" in saved and "port: 4100" in saved  # правки накапливаются, а не затирают друг друга
        assert (await api.admin("sandbox", "status"))["available"] is True and isinstance(await api.admin("memory", "stats"), dict)
        assert isinstance(await api.admin("skill", "list"), dict) and await api.admin("profile", "list") == [] and "notify" in await api.admin("connector", "names")
        assert await api.admin("framework", "validate", {"framework_id": "classic-agent"}) == [] and len(await api.admin("framework", "versions", {"framework_id": "classic-agent"})) == 1
        assert (await api.admin("framework", "installations")) == [] and (await api.admin("budget", "status")) == [] and await api.admin("workspace", "detect", {"root": str(workdir)}) == "file"  # без git — файловый адаптер
        ready = await api.admin("blueprint", "check", {"root": str(workdir)})
        assert ready["ok"] is True and ready["blueprint"] is None and ready["steps"] == []
        assert isinstance(await api.admin("log", "tail", {"lines": 5}), list)
    finally:
        await finish(core, server)


@async_test
async def test_unknown_operations_are_named_and_admin_is_reachable_over_http(isolated_home):
    """Неизвестная область и операция называются по имени (FR-UI-018); по HTTP тело запроса доходит до операции в любом
    виде — прямо или завёрнутое в «args», отказ операции — ответом с кодом. Запрос с телом через настоящий сервер не
    рождает предупреждений сервера."""
    api, core, server = await make(isolated_home)
    client = TestClient(TestServer(create_app(api, token=TOKEN)))
    try:
        await client.start_server()
        with pytest.raises(NotFound) as domain:
            await api.admin("нет-такого", "list")
        assert domain.value.code == "admin.domain" and "secret" in domain.value.details["domains"]
        with pytest.raises(NotFound) as operation:
            await api.admin("rule", "нет-такого")
        assert operation.value.code == "admin.operation"
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            added = await client.post("/api/admin/rule/add", json={"rule": {"kind": "permission", "effect": "deny", "title": "Только чтение", "tools": ["fs_write"]}, "scope": "system"}, headers=AUTH)
            assert added.status == 200 and (await added.json())["title"] == "Только чтение"
            wrapped = await client.post("/api/admin/rule/list", json={"args": {"active": True}}, headers=AUTH)  # аргументы можно завернуть в "args"
            assert [item["title"] for item in await wrapped.json()] == ["Только чтение"]
            failure = await client.post("/api/admin/config/set", json={"key": "web.port", "value": "не число"}, headers=AUTH)
            assert failure.status == 400 and (await failure.json())["error"]["code"] == "config.value"
            unknown = await client.post("/api/admin/config/set", json={"key": "нет.такого", "value": 1}, headers=AUTH)
            assert unknown.status == 404
        noisy = [f"{type(item.message).__name__}: {item.message}" for item in caught if type(item.message).__name__ in ("NotAppKeyWarning", "RuntimeWarning")]
        assert noisy == []  # тело разбиралось один раз и читалось обработчиками типизированным ключом
    finally:
        await client.close()
        await finish(core, server)
