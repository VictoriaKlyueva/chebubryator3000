"""Объяснение хода (FR-UI-016, FR-FW-011, FR-OBS-003, FR-OBS-008): ``/why`` показывает решения с решателями, правило
с источником и фактический уровень агентности; «почему нельзя push» считается без исполнения и без записи в журнал."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import NotFound
from chebubryator3000.core.events import Actor
from chebubryator3000.core.explain import source_name
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.sandbox import LocalRuntime
from tests.support import async_test, write
from tests.test_gateway import CATALOG
from tests.test_loop import ALLOW, DENY, OWNER, finish

PUSH = {"effect": "deny", "tools": ["shell"], "commands": ["git push*"], "title": "Никогда не push"}
ASK_WRITE = {"effect": "ask", "tools": ["fs_write"], "title": "Правки — с вопроса"}


async def make(home: Any, *replies: dict[str, Any], rules: list[dict[str, Any]] | None = None) -> tuple[CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.enqueue(*replies)
    data: dict[str, Any] = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    if rules:
        data["permissions"] = {"rules": rules}
    return CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG)), server


def test_rule_sources_are_named_in_plain_words():
    assert source_name("framework:strict-gitflow@1.2.0") == "фреймворк strict-gitflow, версия 1.2.0"
    assert source_name("framework:review-flow") == "фреймворк review-flow" and source_name("config") == "конфиг владельца (config.yaml)" and source_name("custom") == "custom"


@async_test
async def test_why_explains_the_last_run_with_deciders_rules_and_the_actual_agency_level(isolated_home, workdir):
    core, server = await make(isolated_home, gw.tool_calls(("fs_read", {"path": "a.txt"}), ("fs_write", {"path": "b.txt", "content": "B"})), gw.text("Прочитал и записал"), rules=[PUSH, ASK_WRITE])
    asked: list[dict[str, Any]] = []

    async def approve(_session_id: str, **kwargs: Any) -> dict[str, Any]:
        asked.append(kwargs)
        return ALLOW if len(asked) == 1 else DENY

    core.interactions.request_approval = approve  # type: ignore[method-assign]
    try:
        write(workdir / "a.txt", "привет")
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        with pytest.raises(NotFound) as error:
            core.explain.run(session.id)
        assert error.value.code == "explain.not-found"  # ходов ещё не было
        result = await core.loop.run(RunRequest(session_id=session.id, text="Что в a.txt? Запиши b.txt", actor=OWNER, interface="cli", workspace_root=workdir))
        explained = core.explain.run(session.id)
        assert explained["run"]["id"] == result.run.id and explained["tools"] == ["fs_read", "fs_write"]
        decisions = {(item["point"], item["decider"], item["action"]): item for item in explained["decisions"]}
        policy = decisions[("D8", "code", "ask")]
        assert policy["tool"] == "fs_write" and "«Правки — с вопроса»" in policy["text"] and policy["question"] == "Разрешить ли действие"
        assert decisions[("D8", "human", "allow")]["tool"] == "fs_write" and decisions[("D8", "human", "allow")]["by"]["kind"] == "human"  # одобрение дал человек
        assert ("D1", "model", "answer") in decisions and ("D3", "model", "answered") in decisions
        assert explained["agency"] == {"actual": result.run.meta["agency"], "declared": None} and explained["agency"]["actual"]["level"] == "L4"
        assert "D8 «Разрешить ли действие» — человек: allow (fs_write)" in explained["text"] and "D1 «Что ответить на шаге (текст, класс, число)» — модель: answer" in explained["text"] and "фактически L4" in explained["text"]
        assert [rule["title"] for rule in explained["rules"]] == ["Никогда не push", "Правки — с вопроса"] and {rule["source_title"] for rule in explained["rules"]} == {"конфиг владельца (config.yaml)"}
        assert explained["journal"][-1]["type"] == "run" and "finished" in explained["journal"][-1]["text"]

        journal = len(core.events.list(session.id))
        push = await core.explain.tool(session.id, "shell", {"command": "git push origin main"})
        assert push["effect"] == "deny" and "«Никогда не push»" in push["text"] and [rule["title"] for rule in push["rules"]] == ["Никогда не push"]  # «почему агент не может push»: правило и его источник
        assert push["rules"][0]["commands"] == ["git push*"] and "deny shell git push*" in push["rules"][0]["text"] and push["rules"][0]["source_title"] == "конфиг владельца (config.yaml)"
        assert (await core.explain.tool(session.id, "fs_read", {"path": "a.txt"}))["effect"] == "allow" and (await core.explain.tool(session.id, "fs_write", {"path": "c.txt", "content": "x"}))["effect"] == "ask"
        assert len(core.events.list(session.id)) == journal  # объяснение ничего не записывает и ничего не исполняет
        assert core.explain.rules(session.id, tool="fs_read") == [] and [rule["title"] for rule in core.explain.rules(session.id, tool="shell")] == ["Никогда не push"]
        with pytest.raises(NotFound):
            await core.explain.tool(session.id, "нет-такого-инструмента")

        agency = core.explain.agency(result.run.task_id)
        assert agency["declared"] is None and agency["actual"]["level"] == "L4" and agency["actual"]["model_points"] == ["D1", "D2", "D3"] and agency["runs"][0]["run"] == result.run.id  # фактический уровень — из событий решений (FR-OBS-008)
    finally:
        await finish(core, server)
