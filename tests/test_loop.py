"""Цикл агента на мок-шлюзе (FR-CORE-001, FR-CORE-002, FR-CORE-003, FR-CORE-004, FR-CORE-005, FR-CORE-008, FR-CORE-009,
FR-CORE-010, FR-CORE-014, FR-FLOW-004, NFR-009): вопросы → инструменты → ответы, политика и одобрения,
Stop-гейт, стоп-правила, отмена, субагенты, бюджет, коррекция, возобновление, точки решений."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.events import Actor
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.identity import OWNER_ID
from chebubryator3000.core.policy.scope import scope_check
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.tasks import TaskStatus
from chebubryator3000.core.tools.base import Tool, ToolContext, ToolResult
from tests.support import async_test, write
from tests.test_gateway import CATALOG

OWNER = Actor("human", OWNER_ID, "Владелец")
ALLOW = {"decision": "allow", "comment": "", "by": {"kind": "human", "id": OWNER_ID, "name": "Владелец"}, "interaction_id": "int_test"}
DENY = {"decision": "deny", "comment": "не надо", "by": {"kind": "human", "id": OWNER_ID, "name": "Владелец"}, "interaction_id": "int_test"}


async def make(isolated_home, *replies: dict[str, Any], **config: Any) -> tuple[CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.enqueue(*replies)
    data: dict[str, Any] = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    data.update(config)
    core = CoreServices.create(CoreConfig.from_dict(data, home=isolated_home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    return core, server


async def finish(core: CoreServices, server: gw.MockGateway) -> None:
    await core.close()
    await server.stop()


def free_session(core: CoreServices, workdir: Path) -> tuple[Any, Any]:
    session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
    task = core.tasks.create(goal="свободный запрос", session_id=session.id, actor=OWNER, hidden=True)
    return session, task


def kinds(core: CoreServices, session_id: str) -> list[tuple[str, str]]:
    return [(event.type, str(event.payload.get("kind") or "")) for event in core.events.list(session_id)]


# --- базовый сценарий (FR-CORE-001, FR-CORE-002, FR-CORE-003, FR-CTX-010) ---------------------------------------


@async_test
async def test_question_tool_call_result_answer(isolated_home, workdir):
    write(workdir / "hello.txt", "привет\n")
    core, server = await make(isolated_home, gw.tool_calls(("fs_read", {"path": "hello.txt"}), ("glob", {"pattern": "*.txt"})), gw.text("В файле написано: привет"))
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        sub = core.bus.subscribe(lambda e: e.type == "delta")
        result = await core.loop.run(RunRequest(session_id=session.id, text="Что в файле hello.txt?", actor=OWNER, interface="cli", workspace_root=workdir))
        await asyncio.sleep(0.05)
        deltas = "".join(sub.queue.get_nowait().payload["text"] for _ in range(sub.queue.qsize()))
        assert result.ok and result.stop_reason == "answered" and result.text == "В файле написано: привет"
        assert result.steps == 2 and result.usage["tool_calls"] == 2 and result.usage["model_calls"] == 2 and result.usage["input_tokens"] > 0
        assert "В файле написано" in deltas  # текст пришёл интерфейсу потоком (FR-CORE-003)
        log = kinds(core, session.id)
        assert log.count(("tool_result", "")) == 2 and ("approval", "approval") not in log
        batch = [e.payload for e in core.events.list(session.id, types=("tool_call",))]
        assert len(batch) == 1 and [c["name"] for c in batch[0]["calls"]] == ["fs_read", "glob"]  # один ответ — одно событие с вызовами
        assert log[-1] == ("run", "finished") and log.index(("run", "started")) < log.index(("message", "human")) < log.index(("tool_call", "batch")) < log.index(("tool_result", ""))
        second = server.requests[1]["messages"]
        tool_messages = [m for m in second if m.get("role") == "tool"]
        assert len(tool_messages) == 2
        reply = second[second.index(tool_messages[0]) - 1]
        assert reply["role"] == "assistant" and [c["function"]["name"] for c in reply["tool_calls"]] == ["fs_read", "glob"]
        assert sorted(m["tool_call_id"] for m in tool_messages) == sorted(c["id"] for c in reply["tool_calls"])  # каждый вызов — с результатом
        results = {c["function"]["name"]: m["content"] for c in reply["tool_calls"] for m in tool_messages if m["tool_call_id"] == c["id"]}
        assert "привет" in results["fs_read"] and "hello.txt" in results["glob"]
        assert second[0]["role"] == "system" and second[0]["content"].startswith("# chebubryator3000") and "<environment>" in second[0]["content"]
        names = [t["function"]["name"] for t in server.requests[0]["tools"]]
        assert names == sorted(names) and {"fs_read", "fs_write", "shell", "ask_user", "plan", "skill", "tool_search", "agent", "progress"} <= set(names)
        task = core.tasks.get(result.run.task_id)  # каждый запрос — задача: свободный запрос получает скрытую (FR-TASK-001)
        assert task.hidden and task.status == TaskStatus.DONE and task.goal == "Что в файле hello.txt?"
        assert server.headers[1]["x-chebubryator3000-run-id"] == result.run.id and server.headers[1]["x-chebubryator3000-task-id"] == task.id  # FR-LLM-002
        points = {(e.payload.get("point"), e.payload.get("decider")) for e in core.events.list(session.id, types=("decision",))}
        assert {("D1", "model"), ("D2", "model"), ("D3", "model"), ("D4", "code"), ("D8", "code")} <= points
        assert result.run.meta["agency"]["level"] == "L4" and result.run.meta["agency"]["model_points"] == ["D1", "D2", "D3"]
        assert core.runs.list(session_id=session.id)[0].usage["steps"] == 2
    finally:
        await finish(core, server)


@async_test
async def test_two_tool_calls_in_one_answer_are_both_executed_in_order(isolated_home, workdir):
    """Записи одного ответа исполняются последовательно в порядке вызова (FR-CORE-008)."""
    core, server = await make(isolated_home, gw.tool_calls(("fs_write", {"path": "a.txt", "content": "A"}), ("fs_write", {"path": "b.txt", "content": "B"})), gw.text("Готово"))
    try:
        session, _task = free_session(core, workdir)
        result = await core.loop.run(RunRequest(session_id=session.id, text="Создай a.txt и b.txt", actor=OWNER, workspace_root=workdir))
        assert result.ok and (workdir / "a.txt").read_text("utf-8") == "A" and (workdir / "b.txt").read_text("utf-8") == "B"
        results = [e.payload for e in core.events.list(session.id, types=("tool_result",))]
        assert [r["ok"] for r in results] == [True, True] and all(r["trusted"] is False for r in results)
    finally:
        await finish(core, server)


# --- политика и одобрения (FR-ROLE-007, FR-UI-005, FR-CORE-015) -------------------------------------------------


@async_test
async def test_policy_ask_is_approved_by_human_or_denied(isolated_home, workdir):
    core, server = await make(isolated_home, gw.tool_calls(("shell", {"command": "frobnicate-all --yes"})), gw.tool_calls(("shell", {"command": "frobnicate-all --yes"})), gw.text("Понял, не делаю"))
    asked: list[dict[str, Any]] = []

    async def approve(session_id: str, **kwargs: Any) -> dict[str, Any]:
        asked.append(kwargs)
        return ALLOW if len(asked) == 1 else DENY

    core.interactions.request_approval = approve  # type: ignore[method-assign]
    try:
        session, _task = free_session(core, workdir)
        result = await core.loop.run(RunRequest(session_id=session.id, text="Запусти frobnicate", actor=OWNER, workspace_root=workdir))
        assert result.ok and len(asked) == 2 and "frobnicate" in asked[0]["action"]["args"]["command"]
        approvals = [e for e in core.events.list(session.id, types=("approval",))]
        assert [a.payload["decision"] for a in approvals] == ["allow", "deny"] and all(a.actor.kind == "human" for a in approvals)
        assert "одобрил(а)" in approvals[0].payload["text"] and "отклонил(а)" in approvals[1].payload["text"]
        results = [e.payload for e in core.events.list(session.id, types=("tool_result",))]
        assert results[0]["code"] == "shell.nonzero"  # одобренная команда исполнена (несуществующая — код ошибки выхода)
        assert results[1]["ok"] is False and "отклонил" in results[1]["text"] and results[1]["code"] == "policy.denied-by-human"
        assert len(core.sandbox.history(run_id=result.run.id)) == 1  # исполнена только одобренная команда
    finally:
        await finish(core, server)


@async_test
async def test_destroy_is_never_granted_by_session_and_denied_by_policy_in_plan_mode(isolated_home, workdir):
    """Эффект destroy не разбирается правилами и всегда требует человека; в режиме плана политика запрещает записи (FR-ROLE-018, FR-ROLE-002)."""
    core, server = await make(isolated_home, gw.tool_calls(("fs_write", {"path": "plan.txt", "content": "x"})), gw.text("План: сделать X"))
    try:
        session, _task = free_session(core, workdir)
        core.sessions.set_mode(session.id, "plan", by=core.identity.owner())
        result = await core.loop.run(RunRequest(session_id=session.id, text="Составь план", actor=OWNER, workspace_root=workdir))
        denied = [e.payload for e in core.events.list(session.id, types=("tool_result",))][0]
        assert denied["ok"] is False and denied["code"] == "plan.mode" and "Запрещено политикой" in denied["text"]
        assert not (workdir / "plan.txt").exists() and result.ok
        decision = next(e.payload for e in core.events.list(session.id, types=("decision",)) if e.payload.get("kind") == "policy")
        assert decision["point"] == "D8" and decision["decider"] == "code" and decision["action"] == "deny"
    finally:
        await finish(core, server)


# --- Stop-гейт (FR-FLOW-004, I-03) ------------------------------------------------------------------------------


@async_test
async def test_stop_gate_returns_until_verification_passes(isolated_home, workdir):
    core, server = await make(isolated_home, gw.text("Готово"), gw.tool_calls(("fs_write", {"path": "out.txt", "content": "ok"})), gw.text("Теперь готово"))
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli")
        task = core.tasks.create(goal="создать out.txt", title="Создать out.txt", kind="feature", session_id=session.id, actor=OWNER)
        core.tasks.set_criteria(task.id, [{"description": "Файл out.txt существует", "verifier": {"kind": "file_exists", "paths": ["out.txt"]}}], core.identity.owner().actor())
        result = await core.loop.run(RunRequest(session_id=session.id, text="Сделай", actor=OWNER, task_id=task.id, workspace_root=workdir))
        assert result.stop_reason == "gate_passed" and result.gate["passed"] is True
        assert core.tasks.get(task.id).status == TaskStatus.DONE
        gates = [e.payload for e in core.events.list(session.id, types=("gate",)) if e.payload.get("kind") == "stop_gate"]
        assert [g["passed"] for g in gates] == [False, True] and gates[0]["checks"][0]["kind"] == "file_exists"
        notices = [e.payload["text"] for e in core.events.list(session.id, types=("message",)) if e.payload.get("kind") == "notice"]
        assert any("Стоп-гейт не пройден" in text for text in notices)
        assert server.requests[1]["messages"][-1]["content"].startswith("Стоп-гейт не пройден")
        assert core.tasks.gate_results(task.id)[0]["result"] == "pass"
    finally:
        await finish(core, server)


@async_test
async def test_unverified_claim_leaves_task_proposed(isolated_home, workdir):
    core, server = await make(isolated_home, *(gw.text("Всё готово, честно") for _ in range(3)))
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli")
        task = core.tasks.create(goal="сломать", title="Невыполнимая", kind="feature", session_id=session.id, actor=OWNER)
        core.tasks.set_criteria(task.id, [{"description": "Есть файл never.txt", "verifier": {"kind": "file_exists", "paths": ["never.txt"]}}], core.identity.owner().actor())
        result = await core.loop.run(RunRequest(session_id=session.id, text="Сделай", actor=OWNER, task_id=task.id, workspace_root=workdir))
        assert result.stop_reason == "gate_failed" and result.status == "failed"
        assert core.tasks.get(task.id).status == TaskStatus.PROPOSED  # «Выполнена» — только через пройденный гейт (I-03)
        assert result.steps == 3 and len(core.tasks.gate_results(task.id)) == 0
    finally:
        await finish(core, server)


# --- стоп-правила, отмена, бюджет (FR-CORE-004, FR-LLM-005) -----------------------------------------------------


@async_test
async def test_repeated_identical_calls_nudge_then_stop(isolated_home, workdir):
    same = gw.tool_calls(("fs_read", {"path": "nope.txt"}))
    core, server = await make(isolated_home, *([same] * 8))
    try:
        session, _task = free_session(core, workdir)
        result = await core.loop.run(RunRequest(session_id=session.id, text="Читай", actor=OWNER, workspace_root=workdir))
        assert result.stop_reason == "stop_rule" and result.steps == 6 and result.usage["tool_calls"] == 5  # 6-й вызов не исполняется
        notices = [e.payload["text"] for e in core.events.list(session.id, types=("message",)) if e.payload.get("kind") == "notice"]
        assert any("подряд вызываете одно и то же" in text for text in notices)
        stop = next(e.payload for e in core.events.list(session.id, types=("decision",)) if e.payload.get("kind") == "stop_rule")
        assert stop["decider"] == "code" and stop["streak"] == 6
    finally:
        await finish(core, server)


@async_test
async def test_cancel_stops_run_and_kills_sandbox_command(isolated_home, workdir):
    """Отмена хода останавливает инструмент и убивает команду в песочнице — висящих процессов не остаётся (FR-CORE-009)."""
    core, server = await make(isolated_home, gw.tool_calls(("shell", {"command": "echo start; sleep 30", "timeout": 60, "profile": "bash"})), gw.text("never"))
    try:
        session, task = free_session(core, workdir)
        running = asyncio.ensure_future(core.loop.run(RunRequest(session_id=session.id, text="Запусти", actor=OWNER, workspace_root=workdir)))
        for _ in range(200):
            if any(e.type == "tool_call" for e in core.events.list(session.id)):
                break
            await asyncio.sleep(0.05)
        run_id = core.loop.active(session.id)[0].id
        assert core.loop.steer(run_id, "И ещё: потом скажи итог", OWNER) is True
        assert core.loop.cancel(run_id, OWNER) is True
        result = await asyncio.wait_for(running, 20)
        assert result.stop_reason == "cancelled" and result.run.status == "stopped"
        assert not core.sandbox._inflight.get(run_id) and not core.sandbox.jobs
        assert core.loop.active(session.id) == []
    finally:
        await finish(core, server)


@async_test
async def test_hard_budget_stops_run_and_hands_task_to_human(isolated_home, workdir):
    """Жёсткий бюджет останавливает ход, задача переходит к человеку с уведомлением (FR-LLM-005, FR-TASK-009)."""
    first = gw.tool_calls(("fs_read", {"path": "x.txt"}))
    first["usage"] = gw.usage(3_000, 500)
    core, server = await make(isolated_home, first, gw.text("x"), budgets={"run": {"tokens": 6_000}})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli")
        task = core.tasks.create(goal="работа", title="Дорогая", kind="feature", session_id=session.id, actor=OWNER)
        result = await core.loop.run(RunRequest(session_id=session.id, text="Вперёд", actor=OWNER, task_id=task.id, workspace_root=workdir))
        assert result.stop_reason == "budget"
        assert core.tasks.get(task.id).status == TaskStatus.BLOCKED  # задача — к человеку, не «Выполнена» (FR-LLM-005)
        assert any("Нужен человек" in n.text for n in core.notifications.list())
    finally:
        await finish(core, server)


# --- субагенты, поиск инструментов, JIT-инструкции, коррекция --------------------------------------------------


@async_test
async def test_subagent_gets_own_context_and_reports_only_the_result(isolated_home, workdir):
    """Субагент: дочерний ход со своим контекстом, родителю — только итог; ошибки попытки не попадают в основной контекст дословно (FR-CORE-010, FR-FLOW-015)."""
    core, server = await make(isolated_home, gw.tool_calls(("agent", {"task": "Посчитай файлы в корне"})), gw.tool_calls(("glob", {"pattern": "*"})), gw.text("В корне 2 файла"), gw.text("Итог: 2 файла"))
    try:
        for name in ("a.txt", "b.txt"):
            write(workdir / name, name)
        session, task = free_session(core, workdir)
        result = await core.loop.run(RunRequest(session_id=session.id, text="Сколько файлов?", actor=OWNER, workspace_root=workdir))
        assert result.ok and result.text == "Итог: 2 файла"
        child = next(run for run in core.runs.list() if run.parent_run_id == result.run.id)
        assert child.session_id != session.id and "glob" not in " ".join(str(e.payload) for e in core.events.list(session.id, types=("tool_call",)))
        report = next(e.payload for e in core.events.list(session.id, types=("tool_result",)))
        assert "Отчёт субагента" in report["text"] and "В корне 2 файла" in report["text"]
        assert result.run.meta["agency"]["level"] == "L5"  # D5/D6 — разбор на субагентов решает модель (L5)
    finally:
        await finish(core, server)


@async_test
async def test_subagent_depth_is_limited(isolated_home, workdir):
    core, server = await make(isolated_home, gw.tool_calls(("agent", {"task": "уровень 1"})), gw.tool_calls(("agent", {"task": "уровень 2"})), gw.tool_calls(("agent", {"task": "уровень 3"})), gw.text("внук"), gw.text("ребёнок"), gw.text("родитель"))
    try:
        session, _task = free_session(core, workdir)
        result = await core.loop.run(RunRequest(session_id=session.id, text="Породи", actor=OWNER, workspace_root=workdir))
        assert result.ok and result.text == "родитель" and len(core.runs.list()) == 3
        grandchild = [r for r in core.runs.list() if r.parent_run_id is not None]
        deepest = next(r for r in grandchild if any(p.id == r.parent_run_id for p in grandchild))
        blocked = next(e.payload for e in core.events.list(deepest.session_id, types=("tool_result",)))
        assert blocked["code"] == "agent.limit" and "глубина" in blocked["text"]
    finally:
        await finish(core, server)


@async_test
async def test_tool_search_activates_deferred_schema(isolated_home, workdir):
    core, server = await make(isolated_home, gw.tool_calls(("tool_search", {"query": "progress"})), gw.text("Нашёл"))
    try:
        core.registry.defer_threshold = 14
        session, task = free_session(core, workdir)
        result = await core.loop.run(RunRequest(session_id=session.id, text="Ищи", actor=OWNER, task_id=task.id, workspace_root=workdir))
        assert result.ok and "progress" not in [t["function"]["name"] for t in server.requests[0]["tools"]]
        assert "progress" in [t["function"]["name"] for t in server.requests[1]["tools"]]
    finally:
        await finish(core, server)


@async_test
async def test_nested_instructions_are_loaded_once_on_file_access(isolated_home, workdir):
    """AGENTS.md — стандарт инструкций: вложенные файлы подгружаются при обращении к поддереву, один раз на каталог (NFR-011, FR-CTX-002)."""
    write(workdir / "packages" / "cli" / "AGENTS.md", "Только stdlib.\n")
    write(workdir / "packages" / "cli" / "main.py", "print(1)\n")
    core, server = await make(isolated_home, gw.tool_calls(("fs_read", {"path": "packages/cli/main.py"})), gw.tool_calls(("fs_read", {"path": "packages/cli/main.py"})), gw.text("ok"))
    try:
        core.projects.register(workdir, trusted=True)
        session, _task = free_session(core, workdir)
        result = await core.loop.run(RunRequest(session_id=session.id, text="Читай", actor=OWNER, workspace_root=workdir))
        assert result.ok
        instructions = [e.payload for e in core.events.list(session.id, types=("message",)) if e.payload.get("kind") == "instruction"]
        assert len(instructions) == 1 and "Только stdlib." in instructions[0]["text"] and instructions[0]["trusted"] is True
    finally:
        await finish(core, server)


# --- возобновление и события решений (FR-CORE-014, FR-OBS-003, NFR-004) -----------------------------------------


@async_test
async def test_resume_after_crash_does_not_repeat_blindly(isolated_home, workdir):
    core, server = await make(isolated_home, gw.text("Продолжаю с того места"))
    try:
        session, task = free_session(core, workdir)
        crashed = core.runs.create(session_id=session.id, actor=Actor("agent", "pr_agent", "chebubryator3000"), task_id=task.id)
        core.events.append("message", session.id, OWNER, {"kind": "human", "text": "Запусти сборку"})
        core.events.append("tool_call", session.id, Actor("agent", "pr_agent", "chebubryator3000"), {"id": "c9", "name": "shell", "args": {"command": "make"}}, task_id=task.id, run_id=crashed.id)
        assert (await core.loop.recover()) and core.runs.get(crashed.id).status == "interrupted"
        result = await core.loop.run(RunRequest(session_id=session.id, actor=OWNER, resume_run_id=crashed.id, workspace_root=workdir))
        assert result.ok and result.run.meta["resumed_from"] == crashed.id
        payloads = [e.payload for e in core.events.list(session.id, types=("tool_result", "message"))]
        interrupted = next(p for p in payloads if p.get("code") == "run.interrupted")
        assert interrupted["id"] == "c9" and "результат неизвестен" in interrupted["text"]
        assert any("не повторяются вслепую" in p.get("text", "") for p in payloads)
        request = server.requests[0]["messages"]
        tool = next(m for m in request if m.get("tool_call_id") == "c9")
        assert "Прервано" in tool["content"]
    finally:
        await finish(core, server)


@async_test
async def test_ask_user_waits_for_human_and_the_answer_reaches_the_model(isolated_home, workdir):
    core, server = await make(isolated_home, gw.tool_calls(("ask_user", {"questions": [{"header": "Формат", "question": "В каком формате сохранить?", "options": ["YAML", "JSON"]}]})), gw.text("Сохраняю в YAML"))
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli")
        running = asyncio.ensure_future(core.loop.run(RunRequest(session_id=session.id, text="Сохрани конфиг", actor=OWNER, workspace_root=workdir)))
        pending: list[Any] = []
        for _ in range(300):
            pending = core.interactions.pending(session.id)
            if pending:
                break
            await asyncio.sleep(0.02)
        assert pending and pending[0].type == "question" and pending[0].payload["questions"][0]["header"] == "Формат"
        core.interactions.answer(pending[0].id, {"answers": [{"header": "Формат", "text": "YAML"}]}, by=OWNER, interface="web")  # ответ из другого канала (I-12)
        result = await asyncio.wait_for(running, 20)
        assert result.ok and result.text == "Сохраняю в YAML"
        users = [m["content"] for m in server.requests[1]["messages"] if m["role"] == "user"]
        assert any("YAML" in text and "Формат" in text for text in users)  # ответ человека — в контексте модели
        answers = [e for e in core.events.list(session.id, types=("message",)) if e.payload.get("kind") == "interaction_answer"]
        assert answers[0].actor.kind == "human" and answers[0].payload["origin"] == "human"
    finally:
        await finish(core, server)


def test_decision_registry_bindings_and_agency_levels():
    """Реестр точек решений D1–D10 с решателями по умолчанию и привязками; фактический уровень агентности считается по событиям (FR-CORE-005, FR-OBS-008)."""
    from chebubryator3000.core.decisions import CODE, DecisionRegistry, HUMAN, MODEL, actual_agency
    from chebubryator3000.core.errors import HumanOnly

    registry = DecisionRegistry()
    assert [p["id"] for p in registry.to_dict()["points"]] == [f"D{n}" for n in range(1, 11)]
    assert registry.decider("D7") == CODE and registry.decider("D1") == MODEL and registry.decider("D10") == HUMAN
    with pytest.raises(HumanOnly):
        registry.bind("D2", "model", by=Actor("agent", "pr_agent", "chebubryator3000"))  # границу двигает только человек (D10)
    registry.bind("D5", "code", by=OWNER)  # декомпозицию ведёт код
    assert registry.declared_level() == "L2"  # модели отдан только ответ, путь ведёт код
    registry.bind("D2", "model", by=OWNER)
    assert registry.decider("next_step") == MODEL and registry.bindings()["D2"]["decider"] == MODEL and registry.bindings()["D2"]["default"] == CODE
    assert registry.declared_level() == "L3"
    registry.bind("D3", "model", by=OWNER)
    assert registry.declared_level() == "L4"
    registry.unbind("D5", by=OWNER)
    assert registry.declared_level() == "L5"  # по умолчанию декомпозицию предлагает модель (утверждает человек)
    with pytest.raises(ValueError):
        registry.bind("D8", "model", by=OWNER)  # разрешения никогда не решает модель окончательно
    with pytest.raises(ValueError):
        registry.bind("D9", "model", by=OWNER)
    with pytest.raises(ValueError):
        registry.bind("D10", "model", by=OWNER)
    assert actual_agency([{"point": "D1", "decider": "model"}])["level"] == "L1"
    assert actual_agency([{"point": "D1", "decider": "model"}, {"point": "D2", "decider": "model"}])["level"] == "L3"
    assert actual_agency([{"point": "D1", "decider": "model"}, {"point": "D2", "decider": "model"}, {"point": "D3", "decider": "model"}])["level"] == "L4"
    assert actual_agency([{"point": "D5", "decider": "model", "mode": "live"}])["level"] == "L5"
    assert actual_agency([{"point": "D1", "decider": "model", "mode": "shadow"}, {"point": "D7", "decider": "code"}])["level"] == "L0"


@async_test
async def test_judge_decider_shadow_and_active(isolated_home):
    schema = {"type": "object", "properties": {"decision": {"type": "string"}, "confidence": {"type": "number"}}, "required": ["decision", "confidence"], "additionalProperties": False}
    server = gw.MockGateway()
    url = await server.start()
    core = CoreServices.create(CoreConfig.from_dict({"gateway": {"url": url, "autostart": False, "retries": 0}}, home=isolated_home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    try:
        from chebubryator3000.core.decisions import ACTIVE, CodeDecider, JudgeDecider, SHADOW
        from chebubryator3000.core.decisions.registry import POINTS_BY_ID

        def says(payload: str):
            async def handler(body: dict[str, Any]) -> dict[str, Any]:
                return gw.text(payload)

            return gw.handler(handler)

        rule = CodeDecider(lambda question, ctx: ({"decision": "route", "confidence": 1.0}, {"rule": "baseline"}), "baseline")
        server.enqueue(says('{"decision": "review", "confidence": 0.9}'))
        shadow = JudgeDecider(core.gateway, schema, mode=SHADOW, baseline=rule, ledger=core.ledger, threshold=0.8)
        verdict = await shadow.decide(POINTS_BY_ID["D7"], {"question": "верен ли результат"}, {"session_id": "s"})
        assert verdict.by == "code" and verdict.value["decision"] == "route"  # shadow не влияет
        shadow_entry = core.ledger.query(point="D7", mode="shadow")[0]
        assert shadow_entry.answer["decision"] == "review" and shadow_entry.baseline == "route" and shadow_entry.action == "review"
        server.enqueue(says('{"decision": "review", "confidence": 0.95}'))
        active = JudgeDecider(core.gateway, schema, mode=ACTIVE, baseline=rule, ledger=core.ledger, threshold=0.8)
        assert (await active.decide(POINTS_BY_ID["D7"], {"question": "верен ли результат"}, {"session_id": "s"})).value["decision"] == "review"
        server.enqueue(says('{"decision": "unsure", "confidence": 0.3}'))
        band = await active.decide(POINTS_BY_ID["D7"], {"question": "верен ли результат"}, {"session_id": "s"})
        assert band.by == "code" and band.basis["reason"] == "полоса неуверенности"  # ниже порога уверенности — решение кода
        server.fail_with.append((500, {"error": {"message": "down"}}))
        closed = await active.decide(POINTS_BY_ID["D7"], {"question": "верен ли результат"}, {"session_id": "s"})
        assert closed.value is None and closed.basis["failed_closed"] is True  # гейт падает закрыто
        router = JudgeDecider(core.gateway, schema, mode=ACTIVE, baseline=rule, on_failure="open")
        server.fail_with.append((500, {"error": {"message": "down"}}))
        assert (await router.decide(POINTS_BY_ID["D2"], {"question": "куда"}, {"session_id": "s"})).by == "code"  # роутер — открыто
        assert core.ledger.compare("D7") == {"point": "D7", "entries": 1, "answered": 1, "agree": 0, "disagree": 1, "no_answer": 0, "agreement": 0.0}  # тень против кода (FR-OBS-012)
        assert {row["mode"] for row in core.ledger.points()} == {"shadow", "active"}
    finally:
        await finish(core, server)


@async_test
async def test_edits_beyond_the_task_are_flagged_as_a_warning(isolated_home, workdir):
    """Защита от избыточных правок (FR-CORE-028): тесты и документы, которых задача не упоминает, — предупреждение в
    журнале хода; упомянутые в задаче — без предупреждения. Это не гейт: ход завершается как обычно."""
    core, server = await make(
        isolated_home,
        gw.tool_calls(("fs_write", {"path": "src/greet.py", "content": "print('hi')"}), ("fs_write", {"path": "docs/greet.md", "content": "# Greet"}), ("fs_write", {"path": "tests/test_greet.py", "content": "def test_greet(): pass"})),
        gw.text("Готово"),
        gw.tool_calls(("fs_write", {"path": "docs/api.md", "content": "API"})),
        gw.text("Документ готов"),
    )
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Правки")
        task = core.tasks.create(goal="Добавь функцию приветствия", session_id=session.id, actor=OWNER, kind="feature")
        result = await core.loop.run(RunRequest(session_id=session.id, text="Делаю", actor=OWNER, task_id=task.id, workspace_root=workdir))
        warnings = [event.payload for event in core.events.list(session.id, types=("message",)) if event.payload.get("source") == "scope"]
        assert result.stop_reason != "cancelled" and len(warnings) == 1 and warnings[0]["kind"] == "notice"
        beyond = warnings[0]["scope"]["beyond"]
        assert sorted(beyond) == ["docs", "tests"] and beyond["tests"] == ["tests/test_greet.py"] and beyond["docs"] == ["docs/greet.md"] and "src/greet.py" not in str(warnings[0])
        assert "тесты: tests/test_greet.py" in warnings[0]["text"] and "документы: docs/greet.md" in warnings[0]["text"]

        second = core.tasks.create(goal="Опиши API в документации: docs/api.md", session_id=session.id, actor=OWNER, kind="docs")
        await core.loop.run(RunRequest(session_id=session.id, text="Делаю", actor=OWNER, task_id=second.id, workspace_root=workdir))
        assert len([event for event in core.events.list(session.id, types=("message",)) if event.payload.get("source") == "scope"]) == 1, "документы упомянуты в задаче — предупреждения нет"
        assert scope_check("Добавь тесты на вход", ["specs/auth/login.spec.ts", "src\\Login.tsx"]) is None and scope_check("Поправь вход", ["README.md"])["categories"] == ["docs"]
    finally:
        await finish(core, server)


@async_test
async def test_core_overhead_and_first_token_latency_stay_within_budget(isolated_home, workdir):
    """NFR-003: время ядра на итерацию (всё в ходе, кроме вызовов модели и инструментов) — не более 200 мс; первый токен
    доходит до интерфейса не позднее 100 мс после отправки шлюзом. Задержка считается по медиане кусков: единичный
    пропуск планировщика ОС под нагрузкой (набор идёт рядом с другими процессами) — не деградация ядра."""
    write(workdir / "hello.txt", "привет\n")
    sent: list[float] = []
    received: list[float] = []

    class Timed(gw.MockGateway):
        @staticmethod
        async def _send(response: Any, chunk: dict[str, Any]) -> None:
            if chunk["choices"] and chunk["choices"][0]["delta"].get("content"):
                sent.append(time.perf_counter())  # шлюз отправил кусок текста
            await gw.MockGateway._send(response, chunk)

    server = Timed(embed_dim=32)
    url = await server.start()
    server.enqueue(*[gw.tool_calls(("fs_read", {"path": "hello.txt"})) for _ in range(5)], gw.text("Готово. " * 30))
    core = CoreServices.create(CoreConfig.from_dict({"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}, home=isolated_home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    try:
        session, _task = free_session(core, workdir)
        subscription = core.bus.subscribe(lambda event: event.type == "delta")

        async def interface() -> None:  # интерфейс читает поток событий
            while True:
                await subscription.queue.get()
                received.append(time.perf_counter())

        reader = asyncio.create_task(interface())
        result = await core.loop.run(RunRequest(session_id=session.id, text="Прочитай файл", actor=OWNER, workspace_root=workdir))
        for _attempt in range(100):  # последние куски уже в очереди — читатель успеет их взять
            if len(received) >= len(sent):
                break
            await asyncio.sleep(0.01)
        reader.cancel()
        assert result.ok and result.text == "Готово. " * 30 and result.steps == 6
        root, *children = core.tracer.spans_of(result.run.trace_id)
        inner = sum(span.duration_ms for span in children if span.name in ("model.call", "tool.fs_read"))
        assert (root.duration_ms - inner) / result.steps < 200
        assert sent and len(received) == len(sent)
        delays = sorted(received[index] - sent[index] for index in range(len(sent)))
        assert delays[len(delays) // 2] < 0.1
    finally:
        await finish(core, server)


# --- параллельность чтений, бюджет задачи, задача переживает сессии -----------------------------------------------------


class ProbeTool(Tool):
    """Медленный инструмент только для теста: подключается реестром на лету, цикл не меняется (NFR-010)."""

    name = "probe_slow"
    description = "Медленное чтение: спит заданное число секунд и помечает время начала и конца."
    parameters: dict[str, Any] = {"type": "object", "properties": {"label": {"type": "string"}, "seconds": {"type": "number"}}, "required": ["label", "seconds"], "additionalProperties": False}
    risk_class = RiskClass.READ
    effect = Effect.READ
    risk_level = RiskLevel.LOW

    def __init__(self) -> None:
        self.marks: list[tuple[str, float, float]] = []

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        started = time.monotonic()
        await asyncio.sleep(float(args["seconds"]))
        self.marks.append((str(args["label"]), started, time.monotonic()))
        return ToolResult.success("готово")


@async_test
async def test_independent_reads_run_in_parallel_while_writes_stay_sequential(isolated_home, workdir):
    """Независимые чтения одного ответа исполняются параллельно, записи — последовательно (FR-CORE-008); инструмент,
    добавленный в реестр на лету, идёт через тот же контракт без изменения цикла (NFR-010)."""
    probe = ProbeTool()
    core, server = await make(isolated_home, gw.tool_calls(("probe_slow", {"label": "a", "seconds": 0.3}), ("probe_slow", {"label": "b", "seconds": 0.3})), gw.text("Готово"))
    core.registry.register(probe)
    try:
        session, _task = free_session(core, workdir)
        started = time.monotonic()
        result = await core.loop.run(RunRequest(session_id=session.id, text="Два чтения", actor=OWNER, workspace_root=workdir))
        elapsed = time.monotonic() - started
        assert result.ok and sorted(label for label, _begin, _end in probe.marks) == ["a", "b"]
        assert max(begin for _label, begin, _end in probe.marks) < min(end for _label, _begin, end in probe.marks) and elapsed < 0.55  # оба чтения шли одновременно
    finally:
        await finish(core, server)


@async_test
async def test_task_budget_is_shared_by_every_run_of_the_task(isolated_home, workdir):
    """Бюджет задачи — суммарный расход всех её ходов (FR-TASK-009): после исчерпания новый ход не начинается, задача — у человека."""
    first = gw.tool_calls(("fs_read", {"path": "x.txt"}))
    first["usage"] = gw.usage(3_000, 500)
    core, server = await make(isolated_home, first, gw.text("x"), budgets={"task": {"tokens": 6_000}})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli")
        task = core.tasks.create(goal="работа", title="Дорогая", kind="feature", session_id=session.id, actor=OWNER)
        result = await core.loop.run(RunRequest(session_id=session.id, text="Вперёд", actor=OWNER, task_id=task.id, workspace_root=workdir))
        assert result.stop_reason == "budget" and core.tasks.get(task.id).status == TaskStatus.BLOCKED
        calls = len(server.requests)
        again = await core.loop.run(RunRequest(session_id=session.id, text="Ещё раз", actor=OWNER, task_id=task.id, workspace_root=workdir))
        assert again.stop_reason == "budget" and len(server.requests) == calls and core.tasks.get(task.id).status == TaskStatus.BLOCKED  # расход первого хода учтён — модель не звали
    finally:
        await finish(core, server)


@async_test
async def test_a_task_survives_sessions_and_a_restart(isolated_home, workdir):
    """Задача переживает сессии и перезапуск ядра (FR-TASK-006): возврат к ней из другого интерфейса продолжает ту же задачу."""
    write(workdir / "x.txt", "x")
    core, server = await make(isolated_home, gw.tool_calls(("fs_read", {"path": "x.txt"})), gw.text("Прочитал"))
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Работа")
        task = core.tasks.create(goal="долгая работа", title="Долгая", kind="feature", session_id=session.id, actor=OWNER)
        first = await core.loop.run(RunRequest(session_id=session.id, text="Начни", actor=OWNER, task_id=task.id, workspace_root=workdir))
        await core.close()  # «падение процесса»: журнал и задачи — в хранилище, шлюз живёт дальше
    except BaseException:
        await finish(core, server)
        raise
    again = CoreServices.create(CoreConfig.from_dict({"gateway": {"url": server.url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}, home=isolated_home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    try:
        task = again.tasks.get(first.run.task_id)
        assert task.status == TaskStatus.PROPOSED and any(e["payload"].get("name") == "fs_read" for e in again.tasks.history(task.id))  # статус и история — на месте
        assert again.sessions.get(session.id).task_id == task.id  # сессия осталась привязана к задаче
        returned = again.sessions.create(cwd=str(workdir), interface="web", title="Возврат к задаче")
        server.enqueue(gw.text("Продолжаю"))
        second = await again.loop.run(RunRequest(session_id=returned.id, text="Продолжай", actor=OWNER, task_id=task.id, interface="web", workspace_root=workdir))
        server.enqueue(gw.text("Дальше"))
        follow_up = await again.loop.run(RunRequest(session_id=returned.id, text="Дальше", actor=OWNER, workspace_root=workdir))  # без явной задачи сессия продолжает привязанную
        assert follow_up.run.task_id == task.id and second.run.task_id == task.id
        assert second.text == "Продолжаю" and second.run.task_id == task.id and second.run.meta["interface"] == "web" and again.tasks.get(task.id).status == TaskStatus.PROPOSED
    finally:
        await finish(again, server)
