"""Готовность окружения (FR-CORE-023, ADR-0022): blueprint проекта, initialize с кэшем, smoke-тест до работы агента,
ограниченный ремонт, падение останавливает задачу до первого изменения файлов, недоверенная папка — без исполнения."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.blueprint import BlueprintError, blueprint_from_dict, load_blueprint
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.tasks import TaskStatus
from chebubryator3000.core.tools.base import ToolContext
from tests.support import async_test, write
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish

BLUEPRINT = """initialize: echo init > .env-ready.txt
verify: cat .smoke-ok.txt
repair:
  - echo fixed > .smoke-ok.txt
knowledge: [NOTES.md]
smoke_on: {smoke_on}
"""


def project(path: Path, *, text: str = BLUEPRINT.format(smoke_on="task"), notes: str = "Заметки проекта: запуск через chebubryator3000 run.") -> Path:
    write(path / ".chebubryator3000" / "blueprint.yaml", text)
    write(path / "NOTES.md", notes)
    return path


async def make(home: Any, *replies: dict[str, Any]) -> tuple[CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.enqueue(*replies)
    data: dict[str, Any] = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    return CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG)), server


async def ask(core: CoreServices, session: Any, root: Path, text: str) -> Any:
    return await core.loop.run(RunRequest(session_id=session.id, text=text, actor=OWNER, interface="cli", workspace_root=root))


def stages(core: CoreServices, session_id: str) -> list[list[str]]:
    return [[step["stage"] for step in event.payload.get("steps") or []] for event in core.events.list(session_id, types=("blueprint",))]


def body(path: Path) -> str:
    """Файл, который мог записать и PowerShell (UTF-16), и POSIX shell."""
    raw = path.read_bytes()
    return (raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8", errors="replace")).strip()


def test_blueprint_is_parsed_looked_up_and_validated(tmp_path):
    plan = blueprint_from_dict(yaml.safe_load(BLUEPRINT.format(smoke_on="session")))
    assert plan.initialize == "echo init > .env-ready.txt" and plan.verify == "cat .smoke-ok.txt" and plan.repair == ["echo fixed > .smoke-ok.txt"] and plan.knowledge == ["NOTES.md"]
    assert plan.smoke_on == "session" and plan.smoke_enabled and plan.timeout_s == 600.0
    assert load_blueprint(tmp_path) is None  # проекта без blueprint проверять нечего
    root = project(tmp_path / "site", text="verify: pytest\nsmoke_on: manual\n")
    manual = load_blueprint(root)
    assert manual is not None and manual.source.endswith("blueprint.yaml") and not manual.smoke_enabled  # manual — только по команде человека
    assert blueprint_from_dict({"verify": "pytest", "repair": ["a"]}).key != blueprint_from_dict({"verify": "pytest"}).key  # сменились команды — кэш не действует
    for data, expected in (({"smoke_on": "always"}, "blueprint.smoke_on"), ({"init": "x"}, "blueprint.field"), ({"repair": [1]}, "blueprint.field")):
        with pytest.raises(BlueprintError) as error:
            blueprint_from_dict(data)
        assert error.value.code == expected
    assert (root / "NOTES.md").is_file()


@async_test
async def test_smoke_test_runs_before_the_agent_repairs_the_environment_and_caches_initialize(isolated_home, tmp_path):
    site = project(tmp_path / "site", text=BLUEPRINT.format(smoke_on="session"))
    core, server = await make(isolated_home, gw.text("Всё готово."), gw.text("Ещё раз готово."), gw.text("Третий раз готово."))
    try:
        core.projects.register(site, trusted=True)
        session = core.sessions.create(cwd=str(site), interface="cli", title="Работа")
        result = await ask(core, session, site, "Приступай")
        assert result.ok and result.text == "Всё готово." and (site / ".smoke-ok.txt").is_file()
        check = core.events.list(session.id, types=("blueprint",))[0].payload
        assert check["ok"] and check["scope"] == session.id and [step["stage"] for step in check["steps"]] == ["initialize", "verify", "repair", "verify"]  # smoke упал → ремонт → пройден
        assert [step["ok"] for step in check["steps"]] == [True, False, True, True] and check["message"] == "Окружение готово: smoke-тест пройден"
        sent = str(server.requests[0]["messages"])
        assert "Заметки проекта" in sent and "smoke-тест пройден" in sent  # knowledge и итог проверки — агенту в контексте
        await ask(core, session, site, "Ещё")
        assert stages(core, session.id) == [["initialize", "verify", "repair", "verify"]]  # по сессии — один раз
        other = core.sessions.create(cwd=str(site), interface="cli", title="Новая сессия")
        await ask(core, other, site, "Снова")
        again = core.events.list(other.id, types=("blueprint",))[0].payload
        assert [step["stage"] for step in again["steps"]] == ["verify"] and again["initialized_from_cache"] and "init" in body(site / ".env-ready.txt")  # initialize выполнен один раз на проект
    finally:
        await finish(core, server)


@async_test
async def test_a_failing_smoke_test_stops_the_task_before_the_agent_touches_anything(isolated_home, tmp_path):
    site = project(tmp_path / "site", text="verify: cat .never.txt\n")
    core, server = await make(isolated_home, gw.text("Не должен был запуститься."))
    try:
        registered = core.projects.register(site, trusted=False)
        session = core.sessions.create(cwd=str(site), interface="cli", title="Работа")
        result = await ask(core, session, site, "Приступай")
        assert result.ok and core.events.list(session.id, types=("blueprint",)) == [] and "не доверенная" in str(server.requests[0]["messages"])  # команды проекта — только в доверенной папке
        core.projects.set_trusted(registered.id, True)
        blocked = core.sessions.create(cwd=str(site), interface="cli", title="Работа")
        asked = len(server.requests)
        result = await ask(core, blocked, site, "Приступай")
        assert result.stop_reason == "environment" and result.run.status == "stopped" and len(server.requests) == asked  # агент не вызван ни разу
        task = core.tasks.get(result.run.task_id)
        assert task.status == TaskStatus.CREATED and not (site / ".never.txt").exists()  # задача не началась, файлы не тронуты
        check = core.events.list(blocked.id, types=("blueprint",))[0].payload
        assert not check["ok"] and [step["stage"] for step in check["steps"]] == ["verify"] and check["steps"][0]["exit_code"] != 0
        note = core.notifications.list(kind="environment_unready")[0]
        assert note.task_id == task.id and "не пройден" in note.text

        ctx = ToolContext(run_id="", session_id=blocked.id, task_id=None, cwd=site, actor=OWNER, services=core, interface="cli")
        plan = load_blueprint(site)
        assert plan is not None
        plan.repair = ["echo fixed > .never.txt"]
        fixed = await core.readiness.check(site, ctx, blueprint=plan)
        assert fixed.ok and [step.stage for step in fixed.steps] == ["verify", "repair", "verify"] and (site / ".never.txt").is_file()  # ручная проверка с ремонтом
    finally:
        await finish(core, server)
