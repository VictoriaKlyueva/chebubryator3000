"""Инструменты: файлы (чтение, запись, точная замена, патч, авто-линт), дерево, поиск, реестр, shell, вопросы, план."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chebubryator3000.core.events import Actor, Event
from chebubryator3000.core.policy.commands import classify
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.tools.base import Tool, ToolContext, ToolResult
from chebubryator3000.core.tools.code import Code
from chebubryator3000.core.tools.fs import FsEdit, FsPatch, FsRead, FsWrite, apply_context_patch
from chebubryator3000.core.tools.gitignore import GitIgnore
from chebubryator3000.core.tools.registry import ToolRegistry
from chebubryator3000.core.tools.search import Glob, Grep
from chebubryator3000.core.tools.shell import Shell
from chebubryator3000.core.tools.ask import AskUser, Plan
from chebubryator3000.core.tools.tree import FsTree
from tests.support import async_test, write

AGENT = Actor("agent", "pr_agent", "Агент")


def mk_ctx(workdir: Path, services: Any = None, **extra: Any) -> ToolContext:
    base: dict[str, Any] = {"run_id": "run_tools", "session_id": "ses_tools", "task_id": None, "cwd": workdir, "actor": AGENT, "services": services}
    base.update(extra)
    return ToolContext(**base)


def registry(services: Any = None, artifacts: Path | None = None) -> ToolRegistry:
    reg = ToolRegistry(artifacts_dir=artifacts)
    for tool in (FsRead(), FsWrite(), FsEdit(), FsPatch(), FsTree(), Glob(), Grep(), Shell()):
        reg.register(tool)
    return reg


def test_code_cell_starts_with_python3_when_the_distro_has_no_python(workdir):
    """В дистрибутиве песочницы бывает только ``python3``: ячейка ищет интерпретатор перед запуском, иначе инструмент
    «код» всегда падал с «python: command not found» (FR-CORE-016)."""
    class Fake:
        isolated = True
        profile = staticmethod(lambda requested: requested)
        shell_profile = staticmethod(lambda: "auto")

    ctx = mk_ctx(workdir, SimpleNamespace(config=SimpleNamespace(sandbox=SimpleNamespace(python="python"))))
    command = Code()._command(ctx, Fake(), Fake(), "cell.py")
    assert command == "if command -v 'python' >/dev/null 2>&1; then 'python' 'cell.py'; else python3 'cell.py'; fi"
    assert classify(command, workspace=workdir).level == RiskLevel.MEDIUM  # обычная команда, а не «неизвестный риск»


# --- файловые инструменты (FR-CORE-017, FR-CORE-018, FR-CTX-011) ---------------------------------------------


@async_test
async def test_write_read_edit_flow_with_safety_rules(workdir):
    reg = registry()
    ctx = mk_ctx(workdir)
    created = await reg.execute("fs_write", {"path": "src/app.py", "content": "def a():\n    return 1\n\ndef b():\n    return a()\n"}, ctx)
    assert created.ok and created.data["created"]
    read = await reg.execute("fs_read", {"path": "src/app.py"}, ctx)
    assert read.ok and "  1→def a():" in read.output and "[src/app.py — строки 1–5 из 5]" in read.output
    write(workdir / "README.md", "# demo\n")
    missing_file = await reg.execute("fs_edit", {"path": "nope.py", "old_string": "a", "new_string": "b"}, ctx)
    assert not missing_file.ok and "не найден" in missing_file.error["message"]
    stale = await reg.execute("fs_edit", {"path": "README.md", "old_string": "demo", "new_string": "b"}, ctx)  # файл не читали
    assert stale.error["code"] == "tool.read-before-edit" and "fs_read" in stale.error["next_step"]
    ambiguous = await reg.execute("fs_edit", {"path": "src/app.py", "old_string": "a()", "new_string": "c()"}, ctx)
    assert ambiguous.error["code"] == "tool.edit-ambiguous" and "совпадений: 2" in ambiguous.error["message"]
    not_found = await reg.execute("fs_edit", {"path": "src/app.py", "old_string": "zzz", "new_string": "b"}, ctx)
    assert not_found.error["code"] == "tool.edit-not-found" and not_found.error["next_step"]
    once = await reg.execute("fs_edit", {"path": "src/app.py", "old_string": "return a()", "new_string": "return a() + 1"}, ctx)
    assert once.ok and once.data["replacements"] == 1
    every = await reg.execute("fs_edit", {"path": "src/app.py", "old_string": "return", "new_string": "yield", "replace_all": True}, ctx)
    assert every.ok and every.data["replacements"] == 2
    assert (workdir / "src" / "app.py").read_text("utf-8") == "def a():\n    yield 1\n\ndef b():\n    yield a() + 1\n"


@async_test
async def test_rewrite_requires_fresh_read_and_paths_stay_inside(workdir):
    reg = registry()
    ctx = mk_ctx(workdir)
    write(workdir / "a.txt", "старое\n")
    blind = await reg.execute("fs_write", {"path": "a.txt", "content": "новое"}, ctx)
    assert blind.error["code"] == "tool.read-before-write"
    await reg.execute("fs_read", {"path": "a.txt"}, ctx)
    assert (await reg.execute("fs_write", {"path": "a.txt", "content": "новое"}, ctx)).ok
    assert (workdir / "a.txt").read_text("utf-8") == "новое"
    outside = workdir.parent / "outside.txt"
    for name, args in (("fs_read", {"path": str(outside)}), ("fs_write", {"path": "../outside.txt", "content": "x"})):
        result = await reg.execute(name, args, ctx)
        assert result.error["code"] == "tool.path-outside-workspace"
    assert not outside.exists()
    allowed = mk_ctx(workdir, read_roots=[outside.parent])
    outside.write_text("рядом", encoding="utf-8")
    assert (await reg.execute("fs_read", {"path": str(outside)}, allowed)).ok
    assert (await reg.execute("fs_write", {"path": str(outside), "content": "x"}, allowed)).error["code"] == "tool.path-outside-workspace"


@async_test
async def test_read_is_limited_by_tokens_and_continues_by_offset(workdir):
    reg = registry()
    ctx = mk_ctx(workdir)
    write(workdir / "big.txt", "\n".join(f"строка {i} с не очень длинным текстом" for i in range(1, 2001)))
    first = await reg.execute("fs_read", {"path": "big.txt", "max_tokens": 400}, ctx)
    assert first.ok and first.data["to"] < first.data["total_lines"] == 2000
    assert f"продолжите с offset={first.data['to'] + 1}" in first.output
    second = await reg.execute("fs_read", {"path": "big.txt", "offset": first.data["to"] + 1, "limit": 5}, ctx)
    assert second.ok and second.data["from"] == first.data["to"] + 1 and second.data["to"] - second.data["from"] == 4
    beyond = await reg.execute("fs_read", {"path": "big.txt", "offset": 5000}, ctx)
    assert beyond.error["code"] == "tool.range"
    limited = await reg.execute("fs_read", {"path": "big.txt", "limit": 3}, mk_ctx(workdir, services=type("S", (), {"read_max_tokens": 50})()))
    assert limited.ok and limited.data["to"] <= 3


@async_test
async def test_secret_files_are_refused_by_tools(workdir):
    reg = registry()
    ctx = mk_ctx(workdir)
    write(workdir / ".env", "TOKEN=secret-value\n")
    write(workdir / ".env.example", "TOKEN=\n")
    read = await reg.execute("fs_read", {"path": ".env"}, ctx)
    assert read.error["code"] == "policy.secrets" and "TOKEN" not in read.to_model()
    assert (await reg.execute("fs_write", {"path": ".env", "content": "x"}, ctx)).error["code"] == "policy.secrets"
    assert (workdir / ".env").read_text("utf-8") == "TOKEN=secret-value\n"
    assert (await reg.execute("fs_read", {"path": ".env.example"}, ctx)).ok


@async_test
async def test_context_patch_and_lint_rollback(workdir):
    reg = registry()
    ctx = mk_ctx(workdir)
    write(workdir / "m.py", "import os\n\ndef f():\n    return os\n")
    await reg.execute("fs_read", {"path": "m.py"}, ctx)
    patch = "@@ def f\n def f():\n-    return os\n+    return os.getcwd()\n+\n+\n+def g():\n+    return 1\n"
    applied = await reg.execute("fs_patch", {"path": "m.py", "patch": patch}, ctx)
    assert applied.ok and applied.data["hunks"] == 1
    assert (workdir / "m.py").read_text("utf-8") == "import os\n\ndef f():\n    return os.getcwd()\n\n\ndef g():\n    return 1\n"
    failed = await reg.execute("fs_patch", {"path": "m.py", "patch": "@@\n нет такой строки\n"}, ctx)
    assert failed.error["code"] == "tool.patch-not-applied"
    assert apply_context_patch(["a", "b", "c"], "@@\n-a\n+B\n") == (["B", "b", "c"], 1)

    class LintSandbox:
        def __init__(self) -> None:
            self.commands: list[str] = []

        async def run_command(self, command: str, ctx: ToolContext, step: str | None = None) -> Any:
            self.commands.append(command)
            return type("Out", (), {"ok": False, "stdout": "", "stderr": "SyntaxError: bad", "exit_code": 1})()

    sandbox = LintSandbox()
    linting = mk_ctx(workdir, services=type("S", (), {"lint_command": "ruff check ${file}", "sandbox": sandbox})())
    linting.read_paths = dict(ctx.read_paths)
    before = (workdir / "m.py").read_bytes()
    broken = await reg.execute("fs_edit", {"path": "m.py", "old_string": "return 1", "new_string": "return ("}, linting)
    assert broken.error["code"] == "tool.lint-failed" and "SyntaxError" in broken.stderr
    assert (workdir / "m.py").read_bytes() == before  # откат
    assert sandbox.commands and sandbox.commands[-1].endswith('m.py"')


# --- дерево и поиск (FR-CORE-020, FR-CORE-021) -----------------------------------------------------------------


@async_test
async def test_tree_depth_limits_and_gitignore(workdir):
    reg = registry()
    for name in ("a.py", "b.py", "c.py"):
        write(workdir / "src" / name, "x = 1\n")
    write(workdir / "build" / "out.txt", "ignored\n")
    write(workdir / ".gitignore", "build/\n")
    write(workdir / "README.md", "# demo\n")
    top = await reg.execute("fs_tree", {"depth": 1}, mk_ctx(workdir))
    assert top.ok and "src/" in top.output and "README.md" in top.output and "build" not in top.output
    assert "раскройте: path=src" in top.output and "a.py" not in top.output  # ленивое раскрытие
    deep = await reg.execute("fs_tree", {"path": "src", "show_sizes": True}, mk_ctx(workdir))
    assert deep.ok and "a.py" in deep.output and " Б)" in deep.output
    limited = await reg.execute("fs_tree", {"max_entries": 1}, mk_ctx(workdir))
    assert limited.truncated and limited.data["skipped"] == 3 and "Лимит 1 достигнут" in limited.output
    assert (await reg.execute("fs_tree", {"path": "README.md"}, mk_ctx(workdir))).error["code"] == "tool.not-directory"


@async_test
async def test_glob_and_grep_limits_and_secret_skip(workdir):
    reg = registry()
    for index in range(5):
        write(workdir / "pkg" / f"m{index}.py", f"VALUE = {index}\nneedle here\n")
    write(workdir / "pkg" / "notes.txt", "needle in text\n")
    write(workdir / ".env", "needle=secret\n")
    glob = await reg.execute("glob", {"pattern": "**/*.py", "max_results": 2}, mk_ctx(workdir))
    assert glob.ok and glob.data == {"count": 2, "skipped": 3} and glob.truncated
    everything = await reg.execute("glob", {"pattern": "**/*"}, mk_ctx(workdir))
    assert ".env" not in everything.output and "pkg/notes.txt" in everything.output
    grep = await reg.execute("grep", {"pattern": "needle", "max_results": 2}, mk_ctx(workdir))
    assert grep.data == {"count": 2, "skipped": 4} and "pkg/m0.py:2:needle here" in grep.output
    assert "secret" not in grep.output
    narrowed = await reg.execute("grep", {"pattern": "VALUE = 3", "path": "pkg", "context_lines": 1}, mk_ctx(workdir))
    assert narrowed.ok and "pkg/m3.py:1:VALUE = 3" in narrowed.output and "pkg/m3.py-2-needle here" in narrowed.output
    bad = await reg.execute("grep", {"pattern": "([unclosed"}, mk_ctx(workdir))
    assert bad.error["code"] == "tool.bad-regex" and bad.error["next_step"]


def test_gitignore_matcher_semantics(workdir):
    write(workdir / ".gitignore", "*.log\nbuild/\n!keep.log\n")
    write(workdir / "sub" / ".gitignore", "!*.log\n")
    ignore = GitIgnore(workdir)
    assert ignore.is_ignored(workdir / "x.log") and ignore.is_ignored(workdir / "a" / "b.log")
    assert ignore.is_ignored(workdir / "build" / "x.txt", is_dir=False)
    assert not ignore.is_ignored(workdir / "sub" / "y.log")  # более глубокий .gitignore побеждает
    assert not ignore.is_ignored(workdir / "keep.log")


# --- реестр (FR-CORE-006, FR-CORE-007, FR-CORE-025) -----------------------------------------------------------


class Echo(Tool):
    name = "echo"
    description = "Повторить текст"
    parameters = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"], "additionalProperties": False}
    risk_class = RiskClass.READ
    untrusted_output = True

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult.success(args["text"])


class Sleeper(Tool):
    name = "sleeper"
    description = "Спит дольше таймаута"
    parameters = {"type": "object", "properties": {}}
    risk_class = RiskClass.READ
    timeout_s = 0.2

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        await asyncio.sleep(5)
        return ToolResult.success("проснулся")


class Unsafe(Tool):
    name = "unsafe"
    description = "Без класса риска"
    parameters = {"type": "object", "properties": {}}
    risk_class = ""

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult.success("x")


class OwnerOnly(Tool):
    name = "owner_tool"
    description = "Только человеку"
    parameters = {"type": "object", "properties": {}}
    risk_class = RiskClass.WRITE
    human_only = True

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult.success("секрет")


@async_test
async def test_registry_contract_limits_and_tool_hygiene(isolated_home):
    """Реестр инструментов: единый контракт, лимиты, гигиена схем; новый инструмент подключается без изменения цикла (FR-CORE-006, NFR-010)."""
    artifacts = isolated_home.root / "artifacts"
    reg = ToolRegistry(max_output_chars=200, artifacts_dir=artifacts, preview_chars=40)
    for tool in (Echo(), Sleeper(), Unsafe(), OwnerOnly()):
        reg.register(tool)
    assert reg.names() == ["echo", "owner_tool", "sleeper", "unsafe"]  # детерминированный порядок
    assert [s.name for s in reg.schemas()] == ["echo", "owner_tool", "sleeper"]  # без класса риска — не в запросе
    assert reg.schemas()[0].fingerprint() == reg.schemas()[0].fingerprint()
    invalid = await reg.execute("echo", {}, mk_ctx(isolated_home.root))
    assert invalid.error["code"] == "tool.invalid-args" and "text" in invalid.error["message"]
    unknown = await reg.execute("nope", {}, mk_ctx(isolated_home.root))
    assert unknown.error["code"] == "tool.unknown" and "tool_search" in unknown.error["next_step"]
    timed_out = await reg.execute("sleeper", {}, mk_ctx(isolated_home.root))
    assert timed_out.error["code"] == "tool.timeout" and timed_out.duration_ms >= 150
    big = await reg.execute("echo", {"text": "a" * 5000 + "<!-- скрыто -->"}, mk_ctx(isolated_home.root))
    assert big.ok and big.truncated and big.full_output_path
    assert len(big.output) < 600 and "полный вывод сохранён" in big.output and "<!--" not in big.output
    assert Path(big.full_output_path).read_text("utf-8").startswith("aaaa") and Path(big.full_output_path).parent.name == "run_tools"
    marked = await reg.execute("echo", {"text": "чистый текст"}, mk_ctx(isolated_home.root))
    assert marked.output.startswith('<untrusted-content source="tool">\n') and marked.output.rstrip().endswith("</untrusted-content>")
    forbidden = await reg.execute("owner_tool", {}, mk_ctx(isolated_home.root))
    assert forbidden.error["code"] == "policy.human-only"
    assert (await reg.execute("owner_tool", {}, mk_ctx(isolated_home.root, actor=Actor("human", "pr_owner", "Владелец")))).ok
    with pytest.raises(ValueError):
        reg.register(Echo(), replace=False)
    assert reg.validate(Echo(), {"text": 1}) and not reg.validate(Echo(), {"text": "ok"})


def test_tool_search_defers_non_core_schemas():
    reg = ToolRegistry()
    reg.register(Echo())
    reg.register(FsRead())
    reg.defer_threshold = 0
    assert [s.name for s in reg.schemas()] == ["fs_read"]  # ядро + активированные
    assert reg.is_deferred("echo") and not reg.is_deferred("echo", {"echo"})
    assert [s.name for s in reg.schemas(include_deferred=True)] == ["echo", "fs_read"]
    assert [hit["name"] for hit in reg.search("echo repeat")] == ["echo"]


# --- shell, вопросы, план (FR-CORE-019, FR-CORE-011, FR-CORE-012) ----------------------------------------------


@async_test
async def test_shell_is_fail_closed_and_classified_against_workspace(workdir):
    shell = Shell()
    ctx = mk_ctx(workdir)
    closed = await shell.execute({"command": "ls"}, ctx)
    assert closed.error["code"] == "sandbox.unavailable" and not closed.ok
    assert shell.aspects({"command": "rm -rf build"}, ctx).effect == Effect.MODIFY
    assert shell.aspects({"command": "rm -rf ../build"}, ctx).effect == Effect.DESTROY
    assert shell.aspects({"command": "ls -la"}, ctx).risk_level == RiskLevel.LOW
    assert shell.aspects({"command": "cat .env"}, ctx).command == "cat .env"
    calls: list[dict[str, Any]] = []

    class Sandbox:
        def request(self, command: str, **kw: Any) -> dict[str, Any]:
            calls.append({"command": command, **kw})
            return {"command": command}

        async def run_tool(self, request: dict[str, Any], ctx: ToolContext) -> ToolResult:
            return ToolResult.success(request["command"], stdout=request["command"], exit_code=0, duration_ms=3)

        async def output_tool(self, job_id: str, ctx: ToolContext, wait_s: float = 0) -> ToolResult:
            return ToolResult.success(f"job {job_id} done", data={"job_id": job_id})

        async def input_tool(self, job_id: str, text: str, ctx: ToolContext, *, eof: bool = False) -> ToolResult:
            return ToolResult.success("ввод отправлен", data={"job_id": job_id, "text": text, "eof": eof})

    served = mk_ctx(workdir, services=type("S", (), {"sandbox": Sandbox()})())
    done = await shell.execute({"command": "echo hi", "profile": "bash", "timeout": 30, "cwd": "sub"}, served)
    assert done.ok and done.exit_code == 0 and calls[-1]["profile"] == "bash" and calls[-1]["timeout_s"] == 30.0
    assert calls[-1]["cwd"] == (workdir / "sub").resolve()
    background = await shell.execute({"command": "sleep 100", "background": True}, served)
    assert background.ok and calls[-1]["background"] is True and calls[-1]["timeout_s"] is None
    assert (await shell.execute({"command": "   "}, served)).error["message"] == "Пустая команда"
    assert (await shell.execute({}, served)).error["message"] == "Пустая команда"


@async_test
async def test_interactive_session_is_started_in_background_and_fed_through_the_same_tool(workdir):
    """Интерактивная программа запускается как фоновое задание с ``tty``, ввод дозаписывается тем же инструментом и
    проходит его политику (FR-CORE-027)."""
    shell = Shell()
    calls: list[dict[str, Any]] = []

    class Sandbox:
        def request(self, command: str, **kw: Any) -> dict[str, Any]:
            calls.append({"command": command, **kw})
            return {"command": command}

        async def run_tool(self, request: dict[str, Any], ctx: ToolContext) -> ToolResult:
            return ToolResult.success("запущено", data={"job_id": "job_1"})

        async def input_tool(self, job_id: str, text: str, ctx: ToolContext, *, eof: bool = False) -> ToolResult:
            return ToolResult.success("ввод отправлен", data={"job_id": job_id, "text": text, "eof": eof})

    served = mk_ctx(workdir, services=type("S", (), {"sandbox": Sandbox()})())
    assert (await shell.execute({"command": "python3 -i", "tty": True}, served)).data == {"job_id": "job_1"}
    assert calls[-1]["tty"] is True and calls[-1]["background"] is True and calls[-1]["timeout_s"] is None
    line = await shell.execute({"job_id": "job_1", "input": "print(1)"}, served)
    assert line.ok and line.data == {"job_id": "job_1", "text": "print(1)\n", "eof": False}
    raw = await shell.execute({"job_id": "job_1", "input": "y", "raw": True}, served)
    assert raw.data["text"] == "y" and (await shell.execute({"job_id": "job_1", "input": "да\n"}, served)).data["text"] == "да\n"
    closed = await shell.execute({"job_id": "job_1", "eof": True}, served)
    assert closed.ok and closed.data == {"job_id": "job_1", "text": "", "eof": True}
    mixed = await shell.execute({"command": "ls", "job_id": "job_1", "input": "y"}, served)
    assert mixed.error["code"] == "tool.invalid-args" and calls[-1]["command"] == "python3 -i"  # смешанный вызов до песочницы не дошёл
    assert (await shell.execute({"job_id": "job_1"}, served)).error["message"] == "Пустой ввод"
    assert shell.aspects({"job_id": "job_1", "input": "rm -rf ../build"}, served).effect == Effect.DESTROY
    assert shell.aspects({"job_id": "job_1", "input": "import os"}, served).risk_level == RiskLevel.UNKNOWN


@async_test
async def test_ask_user_pauses_for_answer_and_plan_emits_event(isolated_home):
    class Interactions:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def ask_question(self, session_id: str, **kw: Any) -> list[dict[str, Any]]:
            self.calls.append({"session_id": session_id, **kw})
            return [{"header": "БД", "text": "PostgreSQL"}, {"header": "Миграции", "text": ""}]

    class Events:
        def __init__(self) -> None:
            self.appended: list[tuple[str, str, dict[str, Any]]] = []

        def append(self, type_: str, session_id: str, actor: Actor, payload: dict[str, Any], **kw: Any) -> Event:
            self.appended.append((type_, session_id, payload))
            return Event(seq=1, session_id=session_id, type=type_, actor=actor, time=0.0, payload=payload)

    interactions, events = Interactions(), Events()
    ctx = mk_ctx(isolated_home.root, services=type("S", (), {"interactions": interactions, "events": events})())
    alone = await AskUser().execute({"questions": [{"header": "БД", "question": "Какая СУБД?", "options": ["PostgreSQL", "SQLite"]}]}, ctx.child(services=None))
    assert alone.error["code"] == "interaction.unavailable" and "допущении" in alone.error["next_step"]
    invalid = await AskUser().execute({"questions": [{"header": "X", "question": "Один вариант", "options": ["a"]}]}, ctx)
    assert invalid.error["code"] == "tool.invalid-args"
    answered = await AskUser().execute({"questions": [{"header": "БД", "question": "Какая СУБД?", "options": ["PostgreSQL", "SQLite"], "default": "PostgreSQL"}], "timeout": 10}, ctx)
    assert answered.ok and "БД: PostgreSQL" in answered.output and "действуйте по умолчанию" in answered.output
    assert interactions.calls[0]["timeout_s"] == 10.0 and interactions.calls[0]["run_id"] == "run_tools"
    two = await Plan().execute({"steps": [{"step": "a", "status": "in_progress"}, {"step": "b", "status": "in_progress"}]}, ctx)
    assert two.error["code"] == "tool.invalid-args"
    plan = await Plan().execute({"steps": [{"step": "анализ", "status": "completed"}, {"step": "правка", "status": "in_progress"}, {"step": "проверка", "status": "pending"}]}, ctx)
    assert plan.ok and "[x] анализ" in plan.output and "[>] правка" in plan.output and "[ ] проверка" in plan.output
    assert events.appended[0][0] == "plan" and events.appended[0][2]["kind"] == "updated"
