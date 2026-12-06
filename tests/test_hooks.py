"""Хуки событий (FR-EXT-005, FR-FW-020): блокировка вызова инструмента, контекст из вывода хука, Stop возвращает ход
на доработку, доверие к хукам проекта по хэшу файла, декларативные хуки фреймворка по событиям журнала."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import HumanOnly, NotFound
from chebubryator3000.core.events import Actor
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.hooks import fingerprint, hooks_from_file, journal_name, shell_command
from chebubryator3000.core.sandbox import LocalRuntime, sandbox_env
from chebubryator3000.core.tasks import TaskStatus
from chebubryator3000.core.tools.base import ToolContext
from tests.support import async_test, write
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish
from tests.test_procedures import answer_all, installed, manifest_of, run_of, settle, start

SCRIPT = Path(__file__).with_name("hook_script.py")
ARGV = [sys.executable, str(SCRIPT)]
AGENT = Actor("agent", "pr_main", "chebubryator3000")


async def make(isolated_home: Any, *replies: dict[str, Any], hooks: dict[str, Any] | None = None, runtime: Any = None, profile: str = "") -> tuple[CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.enqueue(*replies)
    data = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}, "hooks": hooks or {}}
    if profile:
        data["sandbox"] = {"shell_profile": profile}
    return CoreServices.create(CoreConfig.from_dict(data, home=isolated_home), runtime=runtime or LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG)), server


class EchoRuntime(LocalRuntime):
    """Рантайм с bash внутри, как у WSL на хосте Windows: команду не исполняет, а печатает её собранной."""

    def profile(self, requested: str) -> str:
        return "bash" if requested == "pwsh" else requested

    def build(self, spec: Any) -> tuple[list[str], Path | None, dict[str, str]]:
        return [sys.executable, "-c", "import sys; print(sys.argv[1])", spec.command], spec.cwd, sandbox_env(spec.env, local=True, windows=self.windows)


def context(core: CoreServices, workdir: Path, session: Any) -> ToolContext:
    return ToolContext(run_id="", session_id=session.id, task_id=None, cwd=workdir, actor=AGENT, services=core, interface="cli")


def texts(core: CoreServices, session_id: str) -> list[str]:
    return [str(event.payload.get("text") or "") for event in core.events.list(session_id, types=("message",))]


def results(core: CoreServices, session_id: str) -> list[dict[str, Any]]:
    return [event.payload for event in core.events.list(session_id, types=("tool_result",))]


def ran_hooks(core: CoreServices, session_id: str) -> list[tuple[str, Any]]:
    return [(str(event.payload["event"]), event.payload.get("exit_code")) for event in core.events.list(session_id, types=("hook",))]


# --- хуки цикла: инструменты, контекст, Stop -------------------------------------------------------------------------------


@async_test
async def test_pre_tool_use_blocks_the_call_and_post_tool_use_and_prompt_submit_add_context(isolated_home, workdir):
    hooks = {"PreToolUse": [{"matcher": "fs_*", "argv": ARGV}], "PostToolUse": [{"argv": ARGV}], "UserPromptSubmit": [{"argv": ARGV}]}
    core, server = await make(isolated_home, gw.tool_calls(("fs_write", {"path": "src/a.py", "content": "x = 1"}), ("fs_write", {"path": "notes.txt", "content": "заметка"})), gw.text("Готово"), hooks=hooks)
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        result = await core.loop.run(RunRequest(session_id=session.id, text="Запиши файлы", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and result.text == "Готово"
        outcomes = results(core, session.id)
        assert outcomes[0]["ok"] is False and outcomes[0]["code"] == "hook.blocked" and "Запись в src запрещена хуком" in outcomes[0]["text"]  # код 2: вызов не исполнен, модель видит причину
        assert outcomes[1]["ok"] is True and not (workdir / "src" / "a.py").exists() and (workdir / "notes.txt").read_text("utf-8") == "заметка"
        assert any(text.startswith("Контекст хука user.prompt:\nНапоминание: сегодня релиз") for text in texts(core, session.id))  # вывод UserPromptSubmit — дополнительный контекст
        assert any(text.startswith("Заметка хука PostToolUse:\nфайл записан: notes.txt") for text in texts(core, session.id))
        assert "Напоминание: сегодня релиз" in json.dumps(server.requests[0]["messages"], ensure_ascii=False)  # контекст ушёл модели до первого ответа
        assert "Заметка хука PostToolUse" in json.dumps(server.requests[1]["messages"], ensure_ascii=False)
        assert sorted(ran_hooks(core, session.id)) == [("tool.post", 0), ("tool.pre", 0), ("tool.pre", 2), ("user.prompt", 0)]
    finally:
        await finish(core, server)


@async_test
async def test_stop_hook_returns_the_run_for_rework_until_the_remark_is_resolved(isolated_home, workdir):
    write(workdir / "stop_blocks.txt", "1\n")  # хук блокирует первый выход, второй — пропускает
    core, server = await make(isolated_home, gw.text("Сделал"), gw.text("Попросил человека проверить"), hooks={"Stop": [{"argv": ARGV}]})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        result = await core.loop.run(RunRequest(session_id=session.id, text="Сделай", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and result.text == "Попросил человека проверить" and result.steps == 2  # первый выход возвращён, второй — принят
        assert any(text.startswith("Хук Stop запретил завершение: Сначала попроси человека проверить результат") for text in texts(core, session.id))
        assert "Сначала попроси человека проверить результат" in json.dumps(server.requests[1]["messages"], ensure_ascii=False)
    finally:
        await finish(core, server)


@async_test
async def test_a_stop_hook_that_never_yields_gives_up_after_three_blocks(isolated_home, workdir):
    write(workdir / "stop_blocks.txt", "9\n")
    core, server = await make(isolated_home, gw.text("1"), gw.text("2"), gw.text("3"), gw.text("4"), gw.text("5"), hooks={"Stop": [{"argv": ARGV}]})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        result = await core.loop.run(RunRequest(session_id=session.id, text="Сделай", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and result.text == "4" and result.steps == 4  # три возврата — и ход завершается: хук не зацикливает ядро
    finally:
        await finish(core, server)


@async_test
async def test_hook_command_runs_in_the_sandbox_and_gets_its_input_by_argument_and_variable(isolated_home, workdir):
    core, server = await make(isolated_home, hooks={"SessionStart": [{"argv": ARGV}], "PostToolUse": [{"command": "echo $CHEBUBRYATOR3000_HOOK_INPUT"}]})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        verdict = await core.hooks.run("session.start", {"prompt": "x"}, context(core, workdir, session))
        assert verdict.ran == 1 and not verdict.blocked and verdict.results[0] == {"source": "config", "event": "session.start", "exit_code": 0, "timed_out": False}
        logged = core.db.query("SELECT command, sandbox FROM exec_log")
        assert len(logged) == 1 and SCRIPT.name in logged[0]["command"] and json.loads(logged[0]["sandbox"])["phase"] == "agent"  # исполнение хука — в журнале песочницы
        assert not list((workdir / ".chebubryator3000" / "hooks").glob("*.json"))  # вход удалён после исполнения
        echoed = await core.hooks.run("tool.post", {"tool": "fs_read", "args": {"path": "a.txt"}}, context(core, workdir, session))
        path = echoed.results[0]["context"]
        assert path.startswith(".chebubryator3000/hooks/hook_") and path.endswith(".json")  # путь от корня рабочей области — одинаков на хосте и в контейнере
    finally:
        await finish(core, server)


@async_test
async def test_hook_command_is_quoted_for_the_shell_inside_the_sandbox(isolated_home, workdir):
    """На хосте Windows с WSL внутри песочницы bash: команда хука собирается для него, а не для pwsh хоста
    (FR-EXT-005, FR-SBX-010) — иначе блокирующий хук падает с кодом 2 и блокирует всё подряд."""
    hooks = {"SessionStart": [{"argv": ["python", "hook's.py"]}]}
    core, server = await make(isolated_home, hooks=hooks, runtime=EchoRuntime(), profile="pwsh")
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        verdict = await core.hooks.run("session.start", {"prompt": "x"}, context(core, workdir, session))
        composed = verdict.results[0]["context"]  # рантайм напечатал собранную команду
        assert composed.startswith("'python' 'hook'\\''s.py' '.chebubryator3000/hooks/hook_") and composed.endswith(".json'") and "&" not in composed
        assert await core.sandbox.command_profile() == "bash" and core.sandbox.shell_profile() == "pwsh"  # на хосте — pwsh, внутри — bash
    finally:
        await finish(core, server)
    core, server = await make(isolated_home, hooks=hooks, profile="pwsh")
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        verdict = await core.hooks.run("session.start", {"prompt": "x"}, context(core, workdir, session))
        logged = core.db.query("SELECT command FROM exec_log")  # рантайм без замены: команда собрана для pwsh хоста
        assert any(row["command"].startswith("& 'python' 'hook''s.py' ") for row in logged)
    finally:
        await finish(core, server)


@async_test
async def test_only_a_human_approves_project_hooks_through_the_admin_operation(isolated_home, workdir):
    """Опасная операция передаёт субъекту службы, а не подставляет владельца: агент не одобряет хуки за человека (I-05)."""
    from chebubryator3000.core.admin import call

    core, server = await make(isolated_home)
    try:
        write(workdir / ".chebubryator3000" / "hooks.json", json.dumps({"hooks": {"Stop": [{"command": "echo stop"}]}}))
        with pytest.raises(HumanOnly):
            await call(core, "hook", "approve_project", {"root": str(workdir)}, actor=AGENT)
        assert await call(core, "hook", "approve_project", {"root": str(workdir)}, actor=OWNER) == {"hash": fingerprint(workdir)}
    finally:
        await finish(core, server)


@async_test
async def test_pre_compact_hook_can_postpone_compaction(isolated_home, workdir):
    core, server = await make(isolated_home, hooks={"PreCompact": [{"argv": ARGV}]})
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        assert await core.loop._hooked("pre.compact", {"used": 10, "budget": 5}, context(core, workdir, session), True)
        assert ran_hooks(core, session.id) == [("pre.compact", 2)]
    finally:
        await finish(core, server)


# --- хуки проекта: доверие по хэшу ------------------------------------------------------------------------------------------


@async_test
async def test_project_hooks_run_only_in_a_trusted_folder_with_an_approved_fingerprint(isolated_home, workdir):
    hook_file = workdir / ".chebubryator3000" / "hooks.json"
    core, server = await make(isolated_home, gw.tool_calls(("fs_write", {"path": "src/b.py", "content": "y = 2"})), gw.text("Готово"))
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        ctx = context(core, workdir, session)
        payload = {"tool": "fs_write", "args": {"path": "src/a.py"}}
        with pytest.raises(NotFound):
            core.hooks.approve_project(workdir, OWNER)  # файла хуков ещё нет
        write(hook_file, json.dumps({"hooks": {"PreToolUse": [{"matcher": "fs_write", "hooks": [{"argv": ARGV}]}]}}))
        assert not (await core.hooks.run("tool.pre", payload, ctx, root=workdir, trusted=False)).ran  # папка не доверенная — проектные хуки не действуют
        assert not (await core.hooks.run("tool.pre", payload, ctx, root=workdir, trusted=True)).ran  # доверенная, но файл ещё не одобрен человеком
        with pytest.raises(HumanOnly):
            core.hooks.approve_project(workdir, AGENT)  # агент не одобряет хуки за человека
        digest = core.hooks.approve_project(workdir, OWNER)
        verdict = await core.hooks.run("tool.pre", payload, ctx, root=workdir, trusted=True)
        assert verdict.blocked and "Запись в src запрещена хуком" in verdict.reason
        assert [(hook.source, hook.event, hook.matcher, hook.argv) for hook in core.hooks.definitions(session.id, root=workdir, trusted=True)] == [("project", "tool.pre", "fs_write", ARGV)]
        core.projects.register(workdir, name="proj", trusted=True)
        await core.loop.run(RunRequest(session_id=session.id, text="Запиши", actor=OWNER, interface="cli", workspace_root=workdir))
        assert results(core, session.id)[0]["code"] == "hook.blocked" and not (workdir / "src" / "b.py").exists()  # и в цикле: хук проекта сработал
        write(hook_file, json.dumps({"hooks": {"PreToolUse": [{"matcher": "fs_read", "hooks": [{"argv": ARGV}]}]}}))
        assert core.hooks.definitions(session.id, root=workdir, trusted=True) == [] and not (await core.hooks.run("tool.pre", payload, ctx, root=workdir, trusted=True)).ran  # файл изменился — нужно новое одобрение
        assert core.hooks.approve_project(workdir, OWNER) != digest
    finally:
        await finish(core, server)


# --- декларативные хуки фреймворка по событиям журнала -------------------------------------------------------------------------


@async_test
async def test_framework_hooks_react_to_journal_events(isolated_home, workdir):
    procedure = {
        "inputs": ["goal"],
        "nodes": {
            "check": {"kind": "gate", "validator": "broken"},
            "check2": {"kind": "gate", "validator": "broken"},
            "confirm": {"kind": "hitl", "request": "approval", "role": "reviewer", "question": "Принять работу?"},
            "final": {"kind": "gate", "validator": "ok"},
        },
        "edges": [{"from": "check", "to": "check2", "when": "failed"}, {"from": "check2", "to": "confirm", "when": "failed"}, {"from": "confirm", "to": "final", "when": "approved"}, {"from": "confirm", "to": "check", "when": "rejected"}],
    }
    hooks = [
        {"on": "gate.failed", "notify": ["web"], "include": ["report"], "text": "Гейт «{node}» упал в задаче «{task}»: {report}"},
        {"on": "gate.failed", "notify": ["web"], "after": 2, "text": "Второй раз подряд: {node}"},
        {"on": "task.awaiting_human", "notify": ["web"]},
        {"on": "node.confirm.approved", "outbox": {"connector": "notify", "action": "send", "text": "Человек подтвердил: {task}"}},
        {"on": "task.blocked", "create_task": {"kind": "investigation", "title": "Разобраться: {task}"}},
    ]
    core, server = await make(isolated_home)
    try:
        session = await installed(core, manifest_of(procedures={"ask": procedure}, resources={"connectors": ["notify"]}, hooks=hooks), workdir)
        core.hooks.attach()  # без фонового слушателя: события обрабатываются здесь же, через drain()
        task, first = await start(core, session, workdir, "ask", "Спросить", wait=False)
        run = run_of(core, task)
        assert run.status == "waiting" and await core.hooks.drain() > 0
        notes = core.notifications.list(limit=100)
        assert [(note.text, note.delivered_to) for note in notes if note.data.get("hook") == "task.awaiting_human"] == [("Событие task.awaiting_human", ["web"])]
        reported = [note.text for note in notes if note.data.get("hook") == "gate.failed" and note.text.startswith("Гейт «")]
        assert len(reported) == 2 and {text.split(" упал")[0] for text in reported} == {"Гейт «check»", "Гейт «check2»"} and all("код выхода: 3" in text for text in reported)  # отчёт — доказательство гейта (код выхода)
        assert [note.text for note in notes if note.text.startswith("Второй раз подряд")] == ["Второй раз подряд: check2"]  # after: 2 — со второго случая подряд
        await answer_all(core, session, {"decision": "allow"})
        assert (await settle(core, run.id)).status == "completed" and await core.hooks.drain() > 0
        await core.outbox.flush()
        items = core.outbox.list()
        assert len(items) == 1 and items[0].status == "sent" and items[0].payload["text"] == "Человек подтвердил: Спросить"  # хук фреймворка ушёл через аутбокс
        assert core.tasks.get(task.id).status == TaskStatus.DONE

        flaky, _ = await start(core, session, workdir, "retry", "Проверить повторами")  # дважды не пройден — задача заблокирована
        await core.loop.run(RunRequest(session_id=session.id, task_id=flaky.id, text="Проверить повторами", actor=OWNER, interface="cli", workspace_root=workdir))
        assert core.tasks.get(flaky.id).status == TaskStatus.BLOCKED and await core.hooks.drain() > 0
        investigations = [item for item in core.tasks.children(flaky.id) if item.kind == "investigation"]
        assert len(investigations) == 1 and investigations[0].title == "Разобраться: Проверить повторами" and investigations[0].parent_id == flaky.id  # хук создал подзадачу человеку
        assert len([note for note in core.notifications.list(limit=100) if note.text.startswith("Второй раз подряд: flaky")]) == 4  # счётчик не сбрасывается: со второго случая подряд хук срабатывает каждый раз
    finally:
        await finish(core, server)


def test_hook_file_parsing_and_command_quoting():
    parsed = hooks_from_file({"hooks": {"PreToolUse": [{"matcher": "fs_*", "hooks": [{"argv": ["python", "lint.py"]}]}], "Stop": [{"command": "echo stop"}], "PostToolUse": []}}, "project")
    assert [(hook.event, hook.matcher, hook.argv, hook.command) for hook in parsed] == [("tool.pre", "fs_*", ["python", "lint.py"], ""), ("stop", "", [], "echo stop")]
    assert shell_command(["python", "hook's.py"], "bash", "in.json") == "'python' 'hook'\\''s.py' 'in.json'"
    assert shell_command(["python", "hook's.py"], "pwsh", "in.json") == "& 'python' 'hook''s.py' 'in.json'"
    assert shell_command("echo $CHEBUBRYATOR3000_HOOK_INPUT", "bash", "in.json") == "echo $CHEBUBRYATOR3000_HOOK_INPUT 'in.json'"

    class E:
        type = "procedure"
        payload = {"kind": "node_finished", "node_kind": "hitl", "node": "confirm", "verdict": "approved"}

    assert journal_name(E()) == "node.confirm.approved"  # type: ignore[arg-type]
    E.payload = {"kind": "node_finished", "node_kind": "gate", "verdict": "pass"}
    assert journal_name(E()) == "gate.passed"  # type: ignore[arg-type]
    E.type, E.payload = "task", {"kind": "gate_passed"}
    assert journal_name(E()) == "task.done"  # type: ignore[arg-type]
