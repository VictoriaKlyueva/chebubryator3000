"""Код-режим (FR-CORE-016): Python REPL в песочнице — переменные переживают вызовы, ошибка сохраняет состояние,
reset очищает его; вызов идёт через обычную политику (код виден классификатору), вывод — недоверенный; после хода
состояние убирается."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.events import Actor
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.risk import RiskClass
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.tools.base import ToolContext
from chebubryator3000.core.tools.code import cleanup, wrap
from tests.support import async_test, write
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish

AGENT = Actor("agent", "pr_main", "chebubryator3000")


async def make(home: Any, *replies: dict[str, Any], **config: Any) -> tuple[CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.enqueue(*replies)
    data: dict[str, Any] = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    data.update(config)
    return CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG)), server


def context(core: CoreServices, root: Path, session: Any, run_id: str = "run_test") -> ToolContext:
    return ToolContext(run_id=run_id, session_id=session.id, task_id=None, cwd=root, actor=AGENT, services=core, interface="cli", workspace_root=root)


# --- ячейки --------------------------------------------------------------------------------------------------------------


@async_test
async def test_cells_share_state_inside_the_sandbox_and_an_error_keeps_it(isolated_home, workdir):
    core, server = await make(isolated_home, sandbox={"python": sys.executable})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        ctx = context(core, workdir, session)
        write(workdir / "data.txt", "1 2 3")
        first = await core.registry.execute("code", {"code": "from pathlib import Path\nnums = [int(x) for x in Path('data.txt').read_text().split()]\ntotal = sum(nums)\nprint('сумма', total)"}, ctx)
        assert first.ok and "сумма 6" in first.output and '<untrusted-content source="code">' in first.output  # вывод исполнения — недоверенный (I-08)
        second = await core.registry.execute("code", {"code": "print('удвоенная', total * 2)\nPath('out.txt').write_text(str(total))"}, ctx)
        assert second.ok and "удвоенная 12" in second.output and (workdir / "out.txt").read_text(encoding="utf-8") == "6"  # переменные прежней ячейки видны, файлы — в рабочей области
        broken = await core.registry.execute("code", {"code": "half = total / 0"}, ctx)
        assert not broken.ok and "ZeroDivisionError" in broken.output and "half = total / 0" in broken.output  # ошибка — с трассировкой и строкой кода
        after = await core.registry.execute("code", {"code": "print('total всё ещё', total)"}, ctx)
        assert after.ok and "total всё ещё 6" in after.output  # состояние пережило ошибку
        lost = await core.registry.execute("code", {"code": "import os\nhandle = open('data.txt')\nhandle.close()"}, ctx)
        assert lost.ok and "не сохранено в состоянии" in lost.output and "handle" in lost.output  # несериализуемое — не сохраняется, с пояснением
        reset = await core.registry.execute("code", {"code": "print(total)", "reset": True}, ctx)
        assert not reset.ok and "NameError" in reset.output  # reset — чистое состояние
        assert (workdir / ".chebubryator3000" / "repl" / "run_test" / "state.pkl").is_file() and cleanup(workdir, "run_test") is None and not (workdir / ".chebubryator3000" / "repl" / "run_test").exists()

        tool = core.registry.get("code")
        aspects = tool.aspects({"code": "print(1)"}, ctx)
        assert aspects.command == "print(1)" and aspects.effect == "modify" and tool.untrusted_output and tool.risk_class == RiskClass.EXECUTE and tool.sandbox_required  # код виден политике как команда сценария
        assert "__source = '.chebubryator3000/repl/r/cell_src.py'" in wrap("x = 1", ".chebubryator3000/repl/r/state.pkl", ".chebubryator3000/repl/r/cell_src.py")
    finally:
        await finish(core, server)


# --- в ходе -------------------------------------------------------------------------------------------------------------


@async_test
async def test_in_a_run_the_cell_passes_the_policy_and_its_state_is_removed_after_the_run(isolated_home, workdir):
    core, server = await make(isolated_home, gw.tool_calls(("code", {"code": "answer = 6 * 7\nprint(answer)"})), gw.text("Получилось 42"), sandbox={"python": sys.executable})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        result = await core.loop.run(RunRequest(session_id=session.id, text="Сколько будет 6×7?", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and result.text == "Получилось 42"
        assert "42" in [event.payload for event in core.events.list(session.id, types=("tool_result",))][0]["text"]
        policy = next(event.payload for event in core.events.list(session.id, types=("decision",)) if event.payload.get("kind") == "policy" and event.payload.get("tool") == "code")
        assert policy["point"] == "D8" and policy["action"] == "allow" and policy["decider"] == "code"  # как shell-команда «python сценарий»: код в песочнице, средний риск
        assert "code" in [spec["function"]["name"] for spec in server.requests[0]["tools"]]
        assert not (workdir / ".chebubryator3000" / "repl").exists() or not list((workdir / ".chebubryator3000" / "repl").iterdir())  # состояние хода убрано
    finally:
        await finish(core, server)
