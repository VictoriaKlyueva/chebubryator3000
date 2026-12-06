"""OpenSpec (FR-FW-024, FR-FW-025, FR-FW-026, FR-FW-027, FR-TASK-013, FR-TASK-014; ADR-0024): детерминированный парсер,
типизированный отчёт проверки, гейт трассируемости, задачи из tasks.md и отметка «пройдено» только после проверки, архив
под блокировкой с откатом."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.events import SYSTEM_ACTOR, Actor
from chebubryator3000.core.frameworks import merge_manifests
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.procedures import COMPLETED
from chebubryator3000.core.procedures import openspec as osm
from chebubryator3000.core.tasks import TaskStatus
from tests.support import async_test, write
from tests.test_frameworks import activated, core_of
from tests.test_loop import OWNER, finish

AGENT = Actor("agent", "pr_main", "chebubryator3000")

PROPOSAL = "## Why\nПользователям нужен вход по почте.\n\n## What Changes\n- Возможность auth: вход по почте, таймаут сессии, восстановление пароля\n"
DESIGN = "## Context\nВход только по логину.\n\n## Goals / Non-Goals\nЦель — почта; вне рамок — SSO.\n"
SPEC_AUTH = """## ADDED Requirements

### Requirement: Email login
The system SHALL let a user sign in with email and password.

#### Scenario: Sign in with valid credentials
- **WHEN** the user submits a valid email and password
- **THEN** the session starts

## MODIFIED Requirements

### Requirement: Session timeout
The system SHALL end an idle session after 30 minutes.

#### Scenario: Idle session
- **WHEN** the user is idle for 30 minutes
- **THEN** the session ends

## RENAMED Requirements

- **FROM**: `Password reset`
- **TO**: `Password recovery`
"""
TASKS = """## 1. Backend

- [ ] 1.1 Добавить вход по почте → Email login
- [ ] 1.2 Обновить таймаут сессии → Session timeout
- [x] 1.3 Переименовать сброс пароля → Password recovery
"""
MAIN_AUTH = """# auth Specification

## Purpose
Аутентификация пользователей.

## Requirements

### Requirement: Session timeout
The system SHALL end an idle session after 20 minutes.

#### Scenario: Idle session
- **WHEN** the user is idle for 20 minutes
- **THEN** the session ends

### Requirement: Password reset
The system SHALL reset a password by email link.

#### Scenario: Reset by link
- **WHEN** the user opens a reset link
- **THEN** a new password is set

### Requirement: Logout
The system SHALL end the session on logout.

#### Scenario: Logout
- **WHEN** the user clicks logout
- **THEN** the session ends
"""


def make_change(root: Path, name: str = "login", *, spec: str = SPEC_AUTH, tasks: str = TASKS, proposal: str = PROPOSAL) -> Path:
    path = root / "openspec" / "changes" / name
    write(path / "proposal.md", proposal)
    write(path / "design.md", DESIGN)
    write(path / "tasks.md", tasks)
    write(path / "specs" / "auth" / "spec.md", spec)
    return path


def make_main(root: Path) -> Path:
    path = root / "openspec" / "specs" / "auth" / "spec.md"
    write(path, MAIN_AUTH)
    return path


def codes(report: dict[str, Any], severity: str = "errors") -> list[str]:
    return sorted(item["code"] for item in report[severity])


# --- парсер --------------------------------------------------------------------------------------------------------------


def test_parser_reads_requirements_scenarios_deltas_and_tasks():
    """Парсер OpenSpec: детерминированный разбор proposal, design, tasks с иерархическими чекбоксами и дельт (FR-FW-025)."""
    items = osm.parse_requirements(SPEC_AUTH)
    assert [(operation, requirement.name) for operation, requirement in items] == [("ADDED", "Email login"), ("MODIFIED", "Session timeout")]
    login = items[0][1]
    assert login.testable and login.text == "The system SHALL let a user sign in with email and password." and login.scenarios[0].complete and login.scenarios[0].text == "- **WHEN** the user submits a valid email and password\n- **THEN** the session starts"
    assert osm.parse_renamed(SPEC_AUTH) == [("Password reset", "Password recovery")]
    deltas = osm.parse_delta_file(SPEC_AUTH, "auth")
    assert [(delta.operation, delta.requirement.name, delta.renamed_from) for delta in deltas] == [("ADDED", "Email login", None), ("MODIFIED", "Session timeout", None), ("RENAMED", "Password recovery", "Password reset")]
    # основная спека: только раздел Requirements, без операций
    main = osm.parse_requirements(MAIN_AUTH, section="Requirements")
    assert [requirement.name for _operation, requirement in main] == ["Session timeout", "Password reset", "Logout"] and {operation for operation, _requirement in main} == {None}
    assert "## Purpose" not in main[0][1].text
    tasks = osm.parse_tasks(TASKS)
    assert [(task.id, task.done, task.group) for task in tasks] == [("1.1", False, "1. Backend"), ("1.2", False, "1. Backend"), ("1.3", True, "1. Backend")] and tasks[0].text == "Добавить вход по почте → Email login"
    assert osm.parse_proposal(PROPOSAL) == {"Why": "Пользователям нужен вход по почте.", "What Changes": "- Возможность auth: вход по почте, таймаут сессии, восстановление пароля"}


# --- проверка -----------------------------------------------------------------------------------------------------------


def test_validation_report_is_typed_and_strict_mode_turns_warnings_into_errors(workdir):
    """Отчёт проверки — типизированный; строгий режим превращает предупреждения в ошибки (FR-FW-025)."""
    make_change(workdir)
    make_main(workdir)
    report = osm.validate_change(workdir, "login")
    assert report["valid"] and report["errors"] == [] and report["warnings"] == [] and report["totals"] == {"requirements": 3, "scenarios": 2, "tasks": 3, "deltas": 3}
    no_scenario = "#### Scenario: Sign in with valid credentials\n- **WHEN** the user submits a valid email and password\n- **THEN** the session starts\n"
    broken = SPEC_AUTH.replace(no_scenario, "").replace("## MODIFIED Requirements", "## CHANGED Requirements")
    make_change(workdir, "broken", spec=broken, proposal="## Why\nНужно.\n")
    report = osm.validate_change(workdir, "broken")
    assert not report["valid"] and codes(report) == ["proposal_section_missing", "scenario_missing", "section_unknown"]
    assert {(item["code"], item["path"]) for item in report["errors"] if item["code"] == "scenario_missing"} == {("scenario_missing", "openspec/changes/broken/specs/auth/spec.md")}
    lenient = osm.validate_change(workdir, "broken", strict=False)
    assert not lenient["valid"] and codes(lenient) == ["scenario_missing", "section_unknown"] and codes(lenient, "warnings") == ["proposal_section_missing"]  # без сценария — ошибка даже без strict
    # конфликты с основной спекой: MODIFIED и REMOVED должны существовать, ADDED и новое имя RENAMED — нет
    make_change(workdir, "conflict", spec=SPEC_AUTH.replace("### Requirement: Session timeout", "### Requirement: Logout timeout"))
    assert codes(osm.validate_change(workdir, "conflict")) == ["modified_missing"]
    make_change(workdir, "removed", spec=SPEC_AUTH.replace("## ADDED Requirements", "## REMOVED Requirements").replace("Email login", "Logout").replace(no_scenario, ""))
    assert codes(osm.validate_change(workdir, "removed")) == []  # REMOVED существующего требования: сценарий не нужен
    make_change(workdir, "ghost", spec="## REMOVED Requirements\n\n### Requirement: NoSuchRequirement\n")
    assert codes(osm.validate_change(workdir, "ghost")) == ["removed_missing"]
    make_change(workdir, "renamed", spec=SPEC_AUTH.replace("Password recovery", "Logout"))
    assert codes(osm.validate_change(workdir, "renamed")) == ["renamed_to_exists"]
    make_change(workdir, "renamed_from", spec=SPEC_AUTH.replace("`Password reset`", "`NoSuchRequirement`"))
    assert codes(osm.validate_change(workdir, "renamed_from")) == ["renamed_from_missing"]
    make_change(workdir, "added", spec="## ADDED Requirements\n\n### Requirement: Logout\nThe system SHALL end the session.\n\n#### Scenario: s\n- **WHEN** a\n- **THEN** b\n")
    assert codes(osm.validate_change(workdir, "added")) == ["added_exists"]
    make_change(workdir, "vague", spec=SPEC_AUTH.replace("The system SHALL let", "The system lets"))
    assert "shall_missing" in codes(osm.validate_change(workdir, "vague")) and "shall_missing" not in codes(osm.validate_change(workdir, "vague", strict=False)) and "shall_missing" in codes(osm.validate_change(workdir, "vague", strict=False), "warnings")
    minimal = make_change(workdir, "minimal", proposal="## Why\nНужно.\n")
    assert osm.validate_change(workdir, "minimal")["valid"] is False and "proposal_section_missing" in codes(osm.validate_change(workdir, "minimal"))  # строго: без «## What Changes» — ошибка
    assert osm.validate_change(workdir, "minimal", strict=False)["valid"] is True
    missing = osm.validate_change(workdir, "absent")
    assert not missing["valid"] and codes(missing) == ["change_missing"]
    with pytest.raises(Chebubryator3000Error):
        osm.validate_change(workdir, "../etc")


def test_traceability_gate_fails_when_a_requirement_has_no_task_or_check(workdir):
    """Гейт трассируемости: изменённое требование имеет задачу и проверку; отчёт о покрытии (FR-FW-026)."""
    make_change(workdir)
    report = osm.traceability(workdir, "login")
    assert report["valid"] and report["coverage"] == {"total": 3, "covered": 3, "percent": 100}
    by_name = {row["requirement"]: row for row in report["requirements"]}
    assert by_name["Email login"]["tasks"] == ["1.1"] and by_name["Email login"]["checks"] == 1 and by_name["Password recovery"]["tasks"] == ["1.3"]
    uncovered = TASKS.replace(" → Email login", "")
    make_change(workdir, "gaps", tasks=uncovered)
    report = osm.traceability(workdir, "gaps")
    by_name = {row["requirement"]: row for row in report["requirements"]}
    assert not report["valid"] and by_name["Email login"]["problems"] == ["нет задачи"] and report["coverage"] == {"total": 3, "covered": 2, "percent": 67}
    make_change(workdir, "nocheck", spec=SPEC_AUTH.replace("- **WHEN** the user is idle for 30 minutes\n", ""))
    by_name = {row["requirement"]: row for row in osm.traceability(workdir, "nocheck")["requirements"]}
    assert by_name["Session timeout"]["problems"] == ["нет проверки (сценария WHEN/THEN)"]


# --- задачи из tasks.md и отметка «пройдено» ----------------------------------------------------------------------------


@async_test
async def test_tasks_md_becomes_core_tasks_and_a_manual_tick_is_journaled_not_believed(isolated_home, workdir):
    path = make_change(workdir)
    core, server = await core_of(isolated_home)
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="SDD")
        change_task = core.tasks.create(goal="login", session_id=session.id, actor=OWNER, kind="openspec.change")
        first = core.openspec.sync_tasks(workdir, "login", session_id=session.id, actor=OWNER, parent_id=change_task.id)
        assert first["created"] == 3 and first["claimed"] == 1 and first["ticked"] == 0 and set(first["tasks"]) == {"1.1", "1.2", "1.3"}
        created = sorted(core.tasks.list(parent_id=change_task.id, hidden=False), key=lambda task: task.title)
        assert [(task.kind, task.title, task.status) for task in created] == [("openspec.task", "1.1. Добавить вход по почте → Email login", TaskStatus.CREATED), ("openspec.task", "1.2. Обновить таймаут сессии → Session timeout", TaskStatus.CREATED), ("openspec.task", "1.3. Переименовать сброс пароля → Password recovery", TaskStatus.CREATED)]
        events = [(e.payload["kind"], e.payload.get("item")) for e in core.events.list(session.id, types=("openspec",))]
        assert events.count(("task_created", "1.1")) == 1 and ("manual_tick", "1.3") in events  # «[x]» от человека — заявление в журнале, а не «выполнено» (FR-TASK-014)
        assert [n.kind for n in core.notifications.list()] == ["openspec.manual_tick"] and "- [x] 1.3" in (path / "tasks.md").read_text(encoding="utf-8")
        # повторная синхронизация идемпотентна; правка текста в файле обновляет задачу
        again = core.openspec.sync_tasks(workdir, "login", session_id=session.id, actor=OWNER)
        assert (again["created"], again["updated"], again["claimed"]) == (0, 0, 1)
        write(path / "tasks.md", TASKS.replace("Обновить таймаут сессии", "Обновить таймаут сессии до 30 минут"))
        edited = core.openspec.sync_tasks(workdir, "login", session_id=session.id, actor=OWNER)
        assert edited["updated"] == 1 and core.tasks.get(first["tasks"]["1.2"]).goal.endswith("до 30 минут → Session timeout")
        # задача закрыта гейтом ядра — чекбокс в файле ставит само ядро
        item = first["tasks"]["1.1"]
        core.tasks.start(item, OWNER, session_id=session.id)
        _task, changeset = core.tasks.propose(item, OWNER, session_id=session.id)
        core.tasks.apply_gate_result(item, passed=True, verifier={"kind": "test"}, actor=OWNER, session_id=session.id, changeset_id=changeset.id)
        synced = core.openspec.sync_tasks(workdir, "login", session_id=session.id, actor=OWNER)
        assert synced["ticked"] == 1 and "- [x] 1.1" in (path / "tasks.md").read_text(encoding="utf-8") and "- [ ] 1.2" in (path / "tasks.md").read_text(encoding="utf-8")
        # индекс: требование ↔ изменение ↔ задача ↔ проверка (FR-FW-024)
        core.openspec.index(workdir, "login", actor=OWNER)
        history = core.openspec.history("Email login")
        assert history[0]["change"] == "login" and {link["link_kind"] for link in history[0]["links"]} == {"task", "check"}
    finally:
        await finish(core, server)


@async_test
async def test_resync_diffs_requirements_against_tasks(isolated_home, workdir):
    """Пересинхронизация (FR-FW-029): детерминированный diff «требование ↔ задача»; закрытое гейтом остаётся
    проверенным кодом, изменившееся требование получает задачу перепроверки, исчезнувшее — попадает в отчёт."""
    path = make_change(workdir)
    core, server = await core_of(isolated_home)
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="SDD")
        parent = core.tasks.create(goal="login", session_id=session.id, actor=OWNER, kind="openspec.change")
        mapping = core.openspec.sync_tasks(workdir, "login", session_id=session.id, actor=OWNER, parent_id=parent.id)["tasks"]
        core.openspec.index(workdir, "login", actor=OWNER)
        item = mapping["1.1"]
        core.tasks.start(item, OWNER, session_id=session.id)
        _task, changeset = core.tasks.propose(item, OWNER, session_id=session.id)
        core.tasks.apply_gate_result(item, passed=True, verifier={"type": "command", "run": "pytest"}, actor=SYSTEM_ACTOR, session_id=session.id, changeset_id=changeset.id)

        baseline = core.openspec.resync(workdir, "login", session_id=session.id, actor=OWNER)
        states = {row["requirement"]: (row["state"], row["action"]) for row in baseline["requirements"]}
        assert states == {"Email login": ("unchanged", "verified"), "Session timeout": ("unchanged", "keep"), "Password recovery": ("unchanged", "keep")} and baseline["summary"] == {"unchanged": 3, "modified": 0, "added": 0, "removed": 0}
        assert baseline["verified"] == [{"requirement": "Email login", "task": item}] and core.tasks.get(item).meta["openspec"]["verified"]["by"] == "gate", "закрытое гейтом отмечено как проверенное кодом"
        assert baseline["reverify"] == [] and baseline["synced"]["created"] == 0

        edited = SPEC_AUTH.replace("email and password.", "email, password and a one-time code.").replace("## RENAMED Requirements\n\n- **FROM**: `Password reset`\n- **TO**: `Password recovery`", "## REMOVED Requirements\n\n### Requirement: Password reset")
        assert edited != SPEC_AUTH and "REMOVED" in edited
        write(path / "specs" / "auth" / "spec.md", edited)
        after = core.openspec.resync(workdir, "login", session_id=session.id, actor=OWNER)
        states = {row["requirement"]: (row["state"], row["action"]) for row in after["requirements"]}
        assert states == {"Email login": ("modified", "reverify"), "Session timeout": ("unchanged", "keep"), "Password reset": ("added", "create")}
        assert after["summary"] == {"unchanged": 1, "modified": 1, "added": 1, "removed": 1} and after["removed"] == ["Password recovery"], "переименование ушло из изменения — его требование исчезло"
        check = core.tasks.get(after["reverify"][0]["task"])
        assert after["reverify"][0]["of"] == item and check.kind == "openspec.task" and check.status == TaskStatus.CREATED and check.parent_id == parent.id and check.meta["openspec"]["reverify_of"] == item and "Email login" in check.goal
        links = {link["target_id"] for entry in core.openspec.history("Email login") for link in entry["links"] if link["link_kind"] == "task"}
        assert {item, check.id} <= links, "задача перепроверки связана с требованием в индексе"
        assert len(core.notifications.list(kind="openspec.resync")) == 2 and "resynced" in {e.payload["kind"] for e in core.events.list(session.id, types=("openspec",))}
    finally:
        await finish(core, server)


# --- процедуры с действиями OpenSpec ------------------------------------------------------------------------------------


def manifest_of(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "sdd-test",
        "name": "SDD",
        "version": "1.0.0",
        "description": "Проверки OpenSpec в процедурах.",
        "allowed_scopes": ["session"],
        "agency": {"default_level": "L4"},
        "control": {"level": "C2", "budgets": {"tokens_per_task": 100_000}},
        "roles": {"engineer": {"principal": "agent", "may": ["implement"]}},
        "task_kinds": {"check": {"title": "Проверка изменения", "procedure": "check"}, "ship": {"title": "Архив", "procedure": "ship"}, "item": {"title": "Пункт", "procedure": "item"}},
        "validators": {
            "openspec_strict": {"type": "action", "action": "openspec.validate", "args": {"change": "{change}", "strict": True}},
            "openspec_trace": {"type": "action", "action": "openspec.trace", "args": {"change": "{change}"}},
            "tasks_complete": {"type": "action", "action": "openspec.tasks_complete", "args": {"change": "{change}"}},
            "ok": {"type": "command", "run": "echo ok"},
        },
        "procedures": {
            "check": {
                "inputs": ["change"],
                "nodes": {"validate": {"kind": "gate", "validator": "openspec_strict"}, "cover": {"kind": "gate", "validator": "openspec_trace"}},
                "edges": [{"from": "validate", "to": "cover", "when": "passed"}],
            },
            "ship": {
                "inputs": ["change"],
                "nodes": {
                    "done": {"kind": "gate", "validator": "tasks_complete"},
                    "archive": {"kind": "step", "executor": "code", "action": "openspec.archive", "change": "{change}", "lock": ["openspec/specs"], "rollback_on_error": True},
                },
                "edges": [{"from": "done", "to": "archive", "when": "passed"}],
            },
            "item": {
                "inputs": ["item", "change"],
                "nodes": {
                    "implement": {"kind": "step", "executor": "agent", "role": "engineer", "prompt": "Реализуй пункт {item} изменения {change}"},
                    "tests": {"kind": "gate", "validator": "ok"},
                    "tick": {"kind": "step", "executor": "code", "action": "openspec.tick_task", "change": "{change}", "item": "{item}"},
                },
                "edges": [{"from": "implement", "to": "tests"}, {"from": "tests", "to": "tick", "when": "passed"}],
            },
        },
        "rules": [],
    }
    return merge_manifests(base, overrides) if overrides else base


async def installed(core: Any, manifest: dict[str, Any], workdir: Path) -> Any:
    activated(core.frameworks, {**manifest, "id": manifest["id"], "name": manifest["name"], "version": manifest["version"]})
    session = core.sessions.create(cwd=str(workdir), interface="cli", title="SDD")
    core.frameworks.install(manifest["id"], scope="session", scope_ref=session.id, by=OWNER)
    return session


def run_of(core: Any, task: Any) -> Any:
    return core.procedures.get(core.tasks.get(task.id).procedure_run_id)


@async_test
async def test_action_validators_gate_a_procedure_and_the_typed_report_reaches_the_step(isolated_home, workdir):
    """Именованное действие-валидатор гейтит процедуру; типизированный отчёт доходит до шага (FR-FW-017)."""
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        make_change(workdir)
        make_main(workdir)
        task = core.tasks.create(goal="login", session_id=session.id, actor=OWNER, kind="check", meta={"inputs": {"change": "login"}})
        result = await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="login", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and core.tasks.get(task.id).status == TaskStatus.DONE and server.requests == []  # ни одного вызова модели: спеки, задачи и проверки — детерминированы
        steps = core.procedures.steps(run_of(core, task).id)
        assert [step["node_id"] for step in steps] == ["validate", "cover"] and steps[0]["outputs"]["passed"] is True and steps[0]["outputs"]["report"]["totals"]["requirements"] == 3
        assert steps[1]["outputs"]["report"]["coverage"]["percent"] == 100 and core.tasks.gate_results(task.id)[0]["node_id"] == "cover"
        # непокрытое требование: гейт трассируемости падает с типизированным отчётом, задача — в доработку
        make_change(workdir, "gaps", tasks=TASKS.replace(" → Email login", ""))
        task = core.tasks.create(goal="gaps", session_id=session.id, actor=OWNER, kind="check", meta={"inputs": {"change": "gaps"}})
        result = await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="gaps", actor=OWNER, interface="cli", workspace_root=workdir))
        assert core.tasks.get(task.id).status == TaskStatus.REWORK and "нет задачи" in result.text
        report = core.procedures.steps(run_of(core, task).id)[1]["outputs"]["report"]
        assert not report["valid"] and [row["requirement"] for row in report["requirements"] if not row["covered"]] == ["Email login"]
    finally:
        await finish(core, server)


@async_test
async def test_an_item_procedure_marks_the_checkbox_only_after_its_gate(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        path = make_change(workdir)
        make_main(workdir)
        task = core.tasks.create(goal="login", session_id=session.id, actor=OWNER, kind="check")
        mapping = core.openspec.sync_tasks(workdir, "login", session_id=session.id, actor=OWNER, parent_id=task.id, kind="item")
        item = core.tasks.get(mapping["tasks"]["1.1"])
        server.enqueue(gw.text("Готово"))
        result = await core.loop.run(RunRequest(session_id=session.id, task_id=item.id, text="пункт 1.1", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and core.tasks.get(item.id).status == TaskStatus.DONE
        tasks_text = (path / "tasks.md").read_text(encoding="utf-8")
        assert "- [x] 1.1" in tasks_text and "- [ ] 1.2" in tasks_text  # вводы change и item пришли из метаданных задачи (ADR-0024)
        assert "Реализуй пункт 1.1 изменения login" in server.requests[0]["messages"][-1]["content"]
        # отметка без пройденной проверки невозможна
        with pytest.raises(Chebubryator3000Error) as caught:
            await core.procedures.actions.get("openspec.tick_task").handler(_ctx(core, session, task, workdir), {"change": "login", "item": "1.2"}, core)
        assert caught.value.code == "openspec.tick-unverified" and "- [ ] 1.2" in (path / "tasks.md").read_text(encoding="utf-8")
    finally:
        await finish(core, server)


def _ctx(core: Any, session: Any, task: Any, workdir: Path) -> Any:
    from chebubryator3000.core.tools.base import ToolContext

    return ToolContext(run_id="run_none", session_id=session.id, task_id=task.id, cwd=workdir, actor=OWNER, services=core, interface="cli")


@async_test
async def test_archive_step_runs_under_lock_and_rolls_the_specs_back_on_failure(isolated_home, workdir, monkeypatch):
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        path = make_change(workdir)
        main = make_main(workdir)
        before = main.read_text(encoding="utf-8")
        # все пункты отмечены — архив сливает дельты в основную спеку и убирает изменение в архив
        write(path / "tasks.md", TASKS.replace("- [ ]", "- [x]"))
        task = core.tasks.create(goal="login", session_id=session.id, actor=OWNER, kind="ship", meta={"inputs": {"change": "login"}})
        result = await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="login", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and core.tasks.get(task.id).status == TaskStatus.DONE and not path.exists() and [item["archived"] for item in osm.list_changes(workdir)] == [True]
        merged = main.read_text(encoding="utf-8")
        assert "### Requirement: Email login" in merged and "after 30 minutes" in merged and "### Requirement: Password recovery" in merged and "Password reset" not in merged and "### Requirement: Logout" in merged
        archived = core.procedures.steps(run_of(core, task).id)[1]["outputs"]
        assert archived["merged"] == {"auth": 3} and core.workspace.locks(root=workdir) == []
        # архив падает на полпути: спеки возвращаются к исходному состоянию, задача — человеку (FR-FW-027)
        write(main, before)
        path = make_change(workdir, "second")
        write(path / "tasks.md", TASKS.replace("- [ ]", "- [x]"))
        with monkeypatch.context() as patched:
            patched.setattr(osm.shutil, "move", lambda *_args, **_kw: (_ for _ in ()).throw(OSError("диск занят")))
            task = core.tasks.create(goal="second", session_id=session.id, actor=OWNER, kind="ship", meta={"inputs": {"change": "second"}})
            result = await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="second", actor=OWNER, interface="cli", workspace_root=workdir))
        assert main.read_text(encoding="utf-8") == before and path.exists()
        step = core.procedures.steps(run_of(core, task).id)[1]
        assert step["outputs"]["rolled_back"] and "диск занят" in step["outputs"]["error"] and core.tasks.get(task.id).status == TaskStatus.BLOCKED and core.workspace.locks(root=workdir) == []
    finally:
        await finish(core, server)
