"""Оркестрация задач (FR-FLOW-006, FR-FLOW-007, FR-FLOW-010): режимы декомпозиции на тип задачи, инструменты модели
(создать подзадачи, назначить, дождаться, отправить сообщение), права ролей и глубина, родитель с открытыми подзадачами
(FR-TASK-004), действие кода ``task.create`` и разбор человеком."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.agent.support import AGENT_KEY, AGENT_NAME
from chebubryator3000.core.api import CoreApi
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import Chebubryator3000Error, InvalidTransition
from chebubryator3000.core.events import Actor
from chebubryator3000.core.frameworks import validate
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.orchestration import decomposition_for, task_depth
from chebubryator3000.core.tasks import STEP_TASK, TaskStatus
from chebubryator3000.core.tools.base import ToolContext
from tests.support import async_test, write
from tests.test_frameworks import core_of
from tests.test_loop import OWNER, finish
from tests.test_procedures import installed, manifest_of, merged

GATED = frozenset({"task_create", "task_assign"})


def flow_manifest() -> dict[str, Any]:
    """Фреймворк с режимами декомпозиции на каждый тип задачи и ролями с разными правами (FR-FLOW-006, FR-ROLE-005)."""
    return {
        "id": "orchestration",
        "name": "Оркестрация",
        "version": "1.0.0",
        "description": "Проверки оркестрации задач.",
        "allowed_scopes": ["session", "project"],
        "agency": {"default_level": "L5", "decomposition": "model", "subagents": {"max_depth": 2}},
        "control": {"level": "C2", "permissions": {"sandbox": "workspace-write", "network": "none"}, "budgets": {"tokens_per_task": 500_000}},
        "roles": {
            "writer": {"principal": "agent", "may": ["work"], "task_kinds": ["epic", "part", "templated"]},
            "auditor": {"principal": "agent", "may": ["audit"], "task_kinds": ["audit"]},
            "reviewer": {"principal": "human", "may": ["review"], "task_kinds": ["review"]},
        },
        "task_kinds": {
            "epic": {"title": "Эпик", "procedure": "free", "decomposition": "model", "max_depth": 2},
            "part": {"title": "Часть", "procedure": "free", "decomposition": "model"},
            "locked": {"title": "Закрытый тип", "procedure": "free", "decomposition": "none"},
            "templated": {"title": "Шаблонный тип", "procedure": "split", "decomposition": "template"},
            "manual": {"title": "Ручной тип", "procedure": "free", "decomposition": "human"},
        },
        "procedures": {
            "split": {
                "nodes": {"plan": {"kind": "step", "executor": "code", "run": "echo planned"}, "check": {"kind": "gate", "validator": "ok"}},
                "edges": [{"from": "plan", "to": "check"}],
            },
        },
        "validators": {"ok": {"type": "command", "run": "echo ok", "ok_exit": 0}},
        "rules": [],
    }


def agent_of(core: CoreServices) -> Actor:
    return core.identity.create_agent(AGENT_NAME, key=AGENT_KEY).actor()


def context(core: CoreServices, session: Any, task_id: str | None, workdir: Path, *, run_id: str = "run_orch") -> ToolContext:
    return ToolContext(run_id=run_id, session_id=session.id, task_id=task_id, cwd=workdir, actor=agent_of(core), services=core, interface="cli", workspace_root=workdir)


def offered(core: CoreServices, session: Any) -> set[str]:
    return {spec.name for spec in core.tool_specs(None, set(), session_id=session.id)}


def use_task(core: CoreServices, session: Any, kind: str, text: str = "цель") -> Any:
    """Задача этого типа становится текущей для сессии: режим декомпозиции ищется по ней."""
    task = core.tasks.create(goal=text, session_id=session.id, actor=OWNER, kind=kind)
    core.sessions.update(session.id, task_id=task.id)
    return task


def decisions(core: CoreServices, session_id: str) -> list[tuple[str, str, str]]:
    """Журнал решений сессии: (точка, решатель, действие)."""
    return [(str(e.payload.get("point")), str(e.payload.get("decider")), str(e.payload.get("action"))) for e in core.events.list(session_id, types=("decision",))]


# --- режим декомпозиции (FR-FLOW-006) ------------------------------------------------------------------------------


@async_test
async def test_decomposition_mode_follows_the_task_kind_and_decides_who_may_split(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        assert decomposition_for(None, "s", None, "epic") == ("model", 2)  # без фреймворка — классический харнесс (FR-FLOW-009)
        session = await installed(core, flow_manifest(), workdir)
        use_task(core, session, "epic")
        assert GATED <= offered(core, session) and {"task_wait", "task_message"} <= offered(core, session)  # режим «модель»: инструменты оркестратора предлагаются
        locked = use_task(core, session, "locked")
        names = offered(core, session)
        assert not GATED & names and {"task_wait", "task_message"} <= names  # режим «нет»: создание и назначение изъяты
        found = {hit["name"] for hit in core.registry.search("подзадачи")}
        assert "task_create" not in found and "task_wait" in found  # изъятый инструмент не находится поиском, остальные — находятся
        problem = await core.registry.get("task_create").execute({"subtasks": [{"goal": "Часть"}]}, context(core, session, locked.id, workdir))
        assert not problem.ok and problem.error["code"] == "decomposition.mode" and "никто" in problem.text and core.tasks.children(locked.id) == []  # прямой вызов отклонён ядром
        use_task(core, session, "templated")
        assert not GATED & offered(core, session)  # «шаблон»: подзадачи задаёт процедура
        use_task(core, session, "manual")
        assert not GATED & offered(core, session)  # «человек»
    finally:
        await finish(core, server)


def test_decomposition_mode_and_depth_come_from_the_kind_then_the_framework_then_the_preset():
    class Framework:
        def __init__(self, agency: dict[str, Any], kinds: dict[str, Any]) -> None:
            self.manifest = {"agency": agency, "task_kinds": kinds}

    class Registry:
        def __init__(self, items: list[Framework]) -> None:
            self.items = items

        def effective(self, session_id: str, *, project_id: str | None = None, refresh: bool = False) -> list[Framework]:
            return list(self.items)

    assert decomposition_for(Registry([Framework({"default_level": "L3"}, {})]), "s", None, "epic") == ("template", 2)  # пресет уровня
    assert decomposition_for(Registry([Framework({"decomposition": "human"}, {"epic": {}})]), "s", None, "epic") == ("human", 2)  # поле фреймворка
    assert decomposition_for(Registry([Framework({"decomposition": "none"}, {"epic": {"decomposition": "model", "max_depth": 1}})]), "s", None, "epic") == ("model", 1)  # поле типа задачи важнее
    assert decomposition_for(Registry([Framework({}, {"epic": {"max_depth": 0}})]), "s", None, "epic") == ("model", 0)  # глубина «0» — не «не задано»


@async_test
async def test_depth_of_decomposition_is_limited_per_task_kind(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, flow_manifest(), workdir)
        chain = [use_task(core, session, "epic")]
        for _ in range(2):  # max_depth = 2: подзадача и подзадача подзадачи
            chain.append(core.orchestration.create_children(parent_id=chain[-1].id, session_id=session.id, actor=agent_of(core), by="model", children=[{"goal": "ниже"}])[0])
        assert task_depth(core.tasks, chain[1].id) == 1 and task_depth(core.tasks, chain[2].id) == 2
        with pytest.raises(Chebubryator3000Error) as denied:
            core.orchestration.create_children(parent_id=chain[2].id, session_id=session.id, actor=agent_of(core), by="model", children=[{"goal": "ещё ниже"}])
        assert denied.value.code == "decomposition.depth" and "глубина" in str(denied.value)
        assert core.tasks.children(chain[2].id) == []
    finally:
        await finish(core, server)


@async_test
async def test_model_cannot_assign_a_subtask_to_a_role_without_the_right(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, flow_manifest(), workdir)
        root = use_task(core, session, "epic")
        split = core.orchestration.create_children
        with pytest.raises(Chebubryator3000Error) as denied:  # критерий FR-FLOW-006: роль без права на тип задачи
            split(parent_id=root.id, session_id=session.id, actor=agent_of(core), by="model", children=[{"goal": "на ревью", "role": "reviewer"}])
        assert denied.value.code == "decomposition.rights" and "назначение без права" in str(denied.value)
        with pytest.raises(Chebubryator3000Error) as foreign:  # оркестратор действует в пределах своих ролей: тип задачи агентов закрыт
            split(parent_id=root.id, session_id=session.id, actor=agent_of(core), by="model", children=[{"goal": "на ревью", "kind": "review"}])
        assert foreign.value.code == "decomposition.rights" and "не имеет права" in str(foreign.value)
        with pytest.raises(Chebubryator3000Error) as unknown:
            split(parent_id=root.id, session_id=session.id, actor=agent_of(core), by="model", children=[{"goal": "часть", "role": "nobody"}])
        assert unknown.value.code == "role.unknown" and core.tasks.children(root.id) == []  # отказ в одном элементе не создаёт остальных
        part, audit = split(parent_id=root.id, session_id=session.id, actor=agent_of(core), by="model", children=[{"goal": "часть", "kind": "part", "role": "writer"}, {"goal": "аудит", "kind": "audit", "role": "auditor"}])
        assert (part.assignee_role, part.assignee_kind) == ("writer", "agent") and (audit.assignee_role, audit.assignee_kind) == ("auditor", "agent")
        assert {task.id for task in core.tasks.open_children(root.id)} == {part.id, audit.id} and core.tasks.get(root.id).meta["children"] == [part.id, audit.id]
        again = split(parent_id=root.id, session_id=session.id, actor=agent_of(core), by="model", children=[{"goal": "ещё часть"}])[0]  # повторный разбор дополняет список детей
        assert core.tasks.get(root.id).meta["children"] == [part.id, audit.id, again.id]
    finally:
        await finish(core, server)


# --- инструменты оркестрации (FR-FLOW-010) -------------------------------------------------------------------------


@async_test
async def test_model_decomposes_a_task_into_background_subtasks_and_waits_for_them(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, flow_manifest(), workdir)
        parent = use_task(core, session, "epic", "Собрать отчёт")
        state = {"parent": 0}

        async def route(body: dict[str, Any]) -> dict[str, Any]:  # кто спрашивает: родитель или исполнитель подзадачи
            questions = [str(m["content"]) for m in body["messages"] if m.get("role") == "user"]
            if any("Собрать цифры" in q for q in questions):
                return gw.text("Цифры собраны")
            if any("Написать выводы" in q for q in questions):
                return gw.text("Выводы готовы")
            state["parent"] += 1
            if state["parent"] == 1:
                return gw.tool_calls(("task_create", {"subtasks": [{"goal": "Собрать цифры"}, {"goal": "Написать выводы", "role": "writer"}]}))
            return gw.text("Жду подзадачи")

        server.fallback = gw.handler(route)
        result = await core.loop.run(RunRequest(session_id=session.id, task_id=parent.id, text="Собрать отчёт", actor=OWNER, interface="cli", workspace_root=workdir))
        by_goal = {task.goal: task for task in core.tasks.children(parent.id)}
        first, second = by_goal["Собрать цифры"], by_goal["Написать выводы"]
        assert len(by_goal) == 2 and all(task.parent_id == parent.id and task.kind == "epic" for task in (first, second))
        assert all(task.trigger["kind"] == "decomposition" and task.trigger["mode"] == "model" for task in (first, second))  # источник задачи — декомпозиция моделью (FR-TASK-005)
        assert second.assignee_role == "writer" and first.assignee_role is None
        runs = [run for run in core.runs.list() if run.parent_run_id == result.run.id]
        assert len(runs) == 2 and {run.task_id for run in runs} == {first.id, second.id} and all(run.session_id != session.id for run in runs)  # каждый исполнитель — свой ход в своей сессии
        assert result.run.meta["agency"]["level"] == "L5" and ("D5", "model", "decompose") in decisions(core, session.id) and ("D6", "model", "assign") in decisions(core, session.id)
        ctx = context(core, session, parent.id, workdir, run_id=result.run.id)
        waited = await core.registry.get("task_wait").execute({"task_id": second.id, "timeout_s": 5}, ctx)
        assert waited.ok and waited.data["status"] == TaskStatus.PROPOSED and "Выводы готовы" in waited.text and waited.data["gate"] is None  # без автоматических критериев работа ждёт человека
        assert core.tasks.get(parent.id).status == TaskStatus.PROPOSED and len(core.tasks.open_children(parent.id)) == 2  # родитель не закрыт, пока открыты подзадачи (FR-TASK-004)
        assigned = await core.registry.get("task_assign").execute({"task_id": first.id, "role": "writer"}, ctx)
        assert assigned.ok and core.tasks.get(first.id).assignee_role == "writer" and core.tasks.get(first.id).assignee_kind == "agent"
        stranger = core.tasks.create(goal="чужая", session_id=session.id, actor=OWNER, kind="part")
        outside = await core.registry.get("task_assign").execute({"task_id": stranger.id, "role": "writer"}, ctx)
        assert not outside.ok and outside.error["code"] == "assign.scope" and core.tasks.get(stranger.id).assignee_role is None  # назначать можно только внутри своей задачи
        note = await core.registry.get("task_message").execute({"task_id": first.id, "text": "Цифры — за 2025 год"}, ctx)
        assert note.ok and note.data["steered"] == [] and core.tasks.comments(first.id)[0]["body"] == "Цифры — за 2025 год"
    finally:
        await finish(core, server)


@async_test
async def test_message_reaches_the_running_executor_as_a_correction(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, flow_manifest(), workdir)
        parent = use_task(core, session, "epic", "Собрать отчёт")
        messaged = asyncio.Event()
        state = {"parent": 0}

        async def route(body: dict[str, Any]) -> dict[str, Any]:
            if any(m.get("role") == "user" and "Собрать цифры" in str(m["content"]) for m in body["messages"]):
                await asyncio.wait_for(messaged.wait(), 10)  # исполнитель ждёт, пока оркестратор отправит сообщение
                if any("инфляцию" in json.dumps(m, ensure_ascii=False) for m in body["messages"]):
                    return gw.text("Учёл замечание")
                return gw.tool_calls(("glob", {"pattern": "*.txt"}))
            state["parent"] += 1
            if state["parent"] == 1:
                return gw.tool_calls(("task_create", {"subtasks": [{"goal": "Собрать цифры"}]}))
            if state["parent"] == 2:
                child = core.db.one("SELECT id FROM tasks WHERE parent_id = ?", (parent.id,))
                return gw.tool_calls(("task_message", {"task_id": child["id"], "text": "Учти инфляцию"}))
            messaged.set()
            return gw.text("Готово")

        server.fallback = gw.handler(route)
        await core.loop.run(RunRequest(session_id=session.id, task_id=parent.id, text="Собрать отчёт", actor=OWNER, interface="cli", workspace_root=workdir))
        child = core.tasks.children(parent.id)[0]
        state = await core.orchestration.wait(context(core, session, parent.id, workdir), child.id, timeout_s=5)  # исполнитель дочитывает коррекцию и заканчивает
        assert state["run"]["stop_reason"] == "gate_failed" and state["report"] == "Учёл замечание"
        comment = core.tasks.comments(child.id)[0]
        assert comment["body"] == "Учти инфляцию" and comment["author_kind"] == "agent"  # комментарий с атрибуцией (FR-TASK-010)
        child_requests = [body for body in server.requests if any(m.get("role") == "user" and "Собрать цифры" in str(m["content"]) for m in body["messages"])]
        assert len(child_requests) == 2 and any("Учти инфляцию" in str(m["content"]) for m in child_requests[1]["messages"] if m.get("role") == "user")  # коррекция увидена до следующего шага (FR-TEAM-005)
        assert any(note.kind == "task_comment" for note in core.notifications.list(kind="task_comment"))  # владельцу — в ленту
    finally:
        await finish(core, server)


@async_test
async def test_parent_stays_open_until_every_subtask_is_done(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Работа")
        parent = core.tasks.create(goal="эпик", session_id=session.id, actor=OWNER, kind="epic")
        child, hidden_step = core.tasks.decompose(parent.id, OWNER, session_id=session.id, mode="model", children=[{"goal": "часть"}, {"goal": "шаг процедуры", "kind": STEP_TASK, "hidden": True}])
        assert core.tasks.aggregate_status(parent.id) == TaskStatus.IN_PROGRESS and hidden_step.kind == STEP_TASK and hidden_step not in core.tasks.open_children(parent.id)
        for task in (child, hidden_step):
            core.tasks.transition(task.id, TaskStatus.CANCELLED, OWNER, session_id=session.id)
        assert core.tasks.aggregate_status(parent.id) == TaskStatus.FAILED and core.tasks.open_children(parent.id) == []
        holder = core.tasks.create(goal="эпик 2", session_id=session.id, actor=OWNER, kind="epic")
        open_child = core.tasks.decompose(holder.id, OWNER, session_id=session.id, mode="model", children=[{"goal": "часть"}])[0]
        for task in (holder, open_child):
            core.tasks.start(task.id, OWNER, session_id=session.id)
            core.tasks.propose(task.id, OWNER, session_id=session.id, report="отчёт")
        with pytest.raises(InvalidTransition) as held:  # свой гейт пройден, но подзадача открыта
            core.tasks.apply_gate_result(holder.id, passed=True, verifier={"kind": "stop_gate"}, actor=OWNER, session_id=session.id)
        assert held.value.code == "task.open-children" and core.tasks.get(holder.id).status == TaskStatus.PROPOSED
        assert core.tasks.gate_results(holder.id)[0]["result"] == "pass"  # пройденный гейт записан и дождётся подзадач
        core.tasks.apply_gate_result(open_child.id, passed=True, verifier={"kind": "stop_gate"}, actor=OWNER, session_id=session.id)
        assert core.tasks.get(open_child.id).status == TaskStatus.DONE and core.tasks.get(holder.id).status == TaskStatus.DONE  # последняя подзадача закрыла родителя
    finally:
        await finish(core, server)



@async_test
async def test_a_passed_gate_leaves_the_parent_open_while_subtasks_are_open(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        write(workdir / "ok.txt", "готово")
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Работа")
        parent = core.tasks.create(goal="эпик", session_id=session.id, actor=OWNER, kind="epic")
        core.tasks.set_criteria(parent.id, [{"description": "Есть ok.txt", "verifier": {"kind": "file_exists", "paths": ["ok.txt"]}}], core.identity.owner().actor())
        server.enqueue(gw.tool_calls(("task_create", {"subtasks": [{"goal": "часть"}], "run": False})), gw.text("Готово"))
        result = await core.loop.run(RunRequest(session_id=session.id, task_id=parent.id, text="Собрать отчёт", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.stop_reason == "children_open" and result.run.status == "stopped" and core.tasks.get(parent.id).status == TaskStatus.PROPOSED
        assert core.tasks.gate_results(parent.id)[0]["result"] == "pass"  # пройденный гейт не потерян
        assert any(e.payload.get("kind") == "notice" and "открыты подзадачи" in e.payload.get("text", "") for e in core.events.list(session.id, types=("message",)))
        child = core.tasks.children(parent.id)[0]
        core.tasks.transition(child.id, TaskStatus.CANCELLED, OWNER, session_id=session.id)
        assert core.tasks.get(parent.id).status == TaskStatus.PROPOSED  # отменённая подзадача родителя не закрывает — решение за человеком
        core.tasks.transition(parent.id, TaskStatus.DONE, OWNER, session_id=session.id)
        assert core.tasks.get(parent.id).status == TaskStatus.DONE  # человек закрывает: свежий пройденный гейт есть
    finally:
        await finish(core, server)

# --- шаблон и человек (FR-FLOW-006) ---------------------------------------------------------------------------------


@async_test
async def test_procedure_and_human_split_a_task_where_the_mode_allows_it(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, flow_manifest(), workdir)
        action = core.procedures.actions.get("task.create")
        locked = use_task(core, session, "locked")
        denied = await action.handler(context(core, session, locked.id, workdir), {"goal": "Часть"}, core)
        assert denied["ok"] is False and denied["code"] == "decomposition.mode" and core.tasks.children(locked.id) == []
        templated = use_task(core, session, "templated")
        created = await action.handler(context(core, session, templated.id, workdir), {"goal": "Часть А", "role": "writer"}, core)
        child = core.tasks.get(created["task"])
        assert created["ok"] and child.parent_id == templated.id and child.kind == "templated" and child.trigger == {"kind": "decomposition", "mode": "template", "parent": templated.id} and child.assignee_role == "writer"
        journal = decisions(core, session.id)
        assert ("D5", "code", "decompose") in journal and ("D6", "code", "assign") in journal  # разбор процедурой журналируется (FR-FLOW-010)
        standalone = await action.handler(context(core, session, templated.id, workdir), {"goal": "Отдельная задача", "child": False}, core)
        assert standalone["ok"] and core.tasks.get(standalone["task"]).parent_id is None
        manual = use_task(core, session, "manual")
        refused = await core.registry.get("task_create").execute({"subtasks": [{"goal": "Часть"}]}, context(core, session, manual.id, workdir))
        assert not refused.ok and refused.error["code"] == "decomposition.mode" and "только человек" in refused.text
        api = CoreApi(core)
        made = await api.create_task("Часть вручную", parent=manual.id, kind="part", session_id=session.id)
        assert made["parent_id"] == manual.id and made["trigger"]["mode"] == "human" and ("D5", "human", "decompose") in decisions(core, session.id)
        view = await api.get_task(manual.id)
        assert [s["id"] for s in view["subtasks"]] == [made["id"]] and view["children"] == [made["id"]]
    finally:
        await finish(core, server)


def test_validator_requires_an_agent_step_for_model_decomposition():
    library = manifest_of()
    kinds = {**library["task_kinds"], "solo": {"title": "solo", "procedure": "report", "decomposition": "model"}}
    violations = {str(v) for v in validate(merged(library, {"task_kinds": kinds}))}
    assert any("/task_kinds/solo/decomposition" in v and "шаг «агент»" in v for v in violations)  # оркестратор — модель внутри агентного шага
    assert validate(merged(library, {"task_kinds": {**kinds, "solo": {"title": "solo", "procedure": "change", "decomposition": "model"}}})) == []
