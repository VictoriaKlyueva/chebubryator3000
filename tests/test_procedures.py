"""Процедуры (FR-FLOW-001, FR-FLOW-003, FR-FLOW-004, FR-FLOW-005, FR-FLOW-009, FR-FLOW-011, FR-FLOW-012, FR-FLOW-013,
FR-FLOW-014, FR-FLOW-016; ADR-0006, ADR-0018, ADR-0019, ADR-0020, ADR-0021): движок графа на мок-шлюзе — код, модель
и агент, гейты с повторами, HITL, переживающий перезапуск, решатели с полосами и shadow-режимом, отбор кандидатов,
каскад моделей, оценщик завершения; «Выполнена» — только через терминальный гейт (I-03), ожидание человека — не сбой (I-04)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import Chebubryator3000Error, HumanOnly
from chebubryator3000.core.events import Actor
from chebubryator3000.core.frameworks import merge_manifests, validate
from chebubryator3000.core.gates import GateOutcome


def merged(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Манифест с заменами по разделам (имена узлов, ролей, процедур сливаются), идентичность сохраняется."""
    result = merge_manifests(base, override)
    result.update({key: base[key] for key in ("id", "name", "version", "description") if key in base})
    return result
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.procedures import BLOCKED, CANCELLED, COMPLETED, FAILED, WAITING
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.tasks import TaskStatus
from tests.support import async_test
from tests.test_frameworks import activated, core_of
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish

AGENT = Actor("agent", "pr_main", "chebubryator3000")


def manifest_of(**overrides: Any) -> dict[str, Any]:
    """Манифест с набором процедур: автомат, правка с откатом, гейт с повтором, изменение с ревью, отчёт модели, решатель,
    кандидаты, каскад, оценщик завершения, вопросы человеку."""
    base: dict[str, Any] = {
        "id": "flows",
        "name": "Процедуры",
        "version": "1.0.0",
        "description": "Проверки движка процедур.",
        "allowed_scopes": ["session", "project"],
        "parameters": {"attempts": {"type": "integer", "default": 1, "min": 0, "max": 5}},
        "agency": {"default_level": "L4", "decomposition": "template", "subagents": {"max_depth": 0}},
        "control": {"level": "C2", "permissions": {"sandbox": "workspace-write", "network": "none"}, "budgets": {"tokens_per_task": 500_000}},
        "roles": {"engineer": {"principal": "agent", "may": ["implement", "draft", "work"]}, "reviewer": {"principal": "human", "may": ["approve", "audit", "clarify", "review"]}},
        "task_kinds": {name: {"title": name, "procedure": name} for name in ("auto", "fix", "retry", "change", "report", "judge", "many", "cascade", "proof", "ask", "handoff")},
        "validators": {
            "exists": {"type": "file_exists", "paths": ["done.txt"]},
            "proof": {"type": "file_exists", "paths": ["proof.txt"]},
            "ok": {"type": "command", "run": "echo ok", "ok_exit": 0},
            "broken": {"type": "command", "run": "exit 3", "ok_exit": 0},
            "review": {"type": "checklist", "items": [{"text": "Тесты зелёные"}, {"text": "Документация обновлена", "required": False}]},
        },
        "deciders": {
            "judge": {"backend": "model", "alias": "fast", "question": "Работа готова?", "output_schema": "verdict", "thresholds": {"pass": "score >= 0.8", "fail": "score < 0.4", "review": "otherwise"}},
            "router": {"backend": "model", "alias": "fast", "question": "Куда идти?", "output_schema": "choice", "on_failure": "open"},
        },
        "schemas": {
            "verdict": {"type": "object", "properties": {"score": {"type": "number"}, "comment": {"type": "string"}}, "required": ["score"], "additionalProperties": False},
            "choice": {"type": "object", "properties": {"choice": {"type": "string"}}, "required": ["choice"], "additionalProperties": False},
            "estimate": {"type": "object", "properties": {"score": {"type": "number"}, "summary": {"type": "string"}}, "required": ["score", "summary"], "additionalProperties": False},
        },
        "procedures": {
            "auto": {
                "nodes": {"write": {"kind": "step", "executor": "code", "run": "echo done > done.txt"}, "check": {"kind": "gate", "validator": "exists"}},
                "edges": [{"from": "write", "to": "check"}],
            },
            "fix": {
                "nodes": {
                    "prepare": {"kind": "step", "executor": "code", "run": "echo v1 > state.txt"},
                    "broken": {"kind": "step", "executor": "code", "run": "echo broken > state.txt; exit 3", "lock": ["state.txt"], "rollback_on_error": True},
                    "check": {"kind": "gate", "validator": "exists"},
                },
                "edges": [{"from": "prepare", "to": "broken"}, {"from": "broken", "to": "check", "when": "failed"}],
            },
            "retry": {
                "nodes": {"prep": {"kind": "step", "executor": "code", "run": "echo prep > prep.txt"}, "flaky": {"kind": "gate", "validator": "broken", "retry_to": "prep", "retry": "${attempts}"}},
                "edges": [{"from": "prep", "to": "flaky"}, {"from": "flaky", "to": "prep"}],
            },
            "change": {
                "inputs": ["goal"],
                "nodes": {
                    "implement": {"kind": "step", "executor": "agent", "role": "engineer", "prompt": "Реализуй: {goal}"},
                    "tests": {"kind": "gate", "validator": "ok"},
                    "approve": {"kind": "hitl", "request": "approval", "role": "reviewer", "question": "Принять работу?"},
                    "merge": {"kind": "step", "executor": "code", "run": "echo merged > merged.txt"},
                },
                "edges": [{"from": "implement", "to": "tests"}, {"from": "tests", "to": "approve", "when": "passed"}, {"from": "tests", "to": "implement", "when": "failed"}, {"from": "approve", "to": "merge", "when": "approved"}],
            },
            "report": {
                "inputs": ["goal"],
                "nodes": {
                    "estimate": {"kind": "step", "executor": "model", "title": "Оценка задачи", "prompt": "Оцени задачу: {goal}", "output_schema": "estimate", "outputs": {"score": "number", "summary": "string"}, "alias": "fast"},
                    "route": {"kind": "decision"},
                    "publish": {"kind": "step", "executor": "code", "run": "echo high > done.txt"},
                    "draft": {"kind": "step", "executor": "code", "run": "echo low > done.txt"},
                    "check": {"kind": "gate", "validator": "exists"},
                },
                "edges": [{"from": "estimate", "to": "route"}, {"from": "route", "to": "publish", "when": "estimate.score >= 0.7"}, {"from": "route", "to": "draft"}, {"from": "publish", "to": "check"}, {"from": "draft", "to": "check"}],
            },
            "judge": {
                "nodes": {
                    "prep": {"kind": "step", "executor": "code", "run": "echo x > done.txt"},
                    "assess": {"kind": "gate", "decider": "judge", "band_to": "audit"},
                    "audit": {"kind": "hitl", "request": "question", "role": "reviewer", "question": "Проверите сами?"},
                    "finish": {"kind": "gate", "validator": "exists"},
                },
                "edges": [{"from": "prep", "to": "assess"}, {"from": "assess", "to": "finish", "when": "passed"}, {"from": "assess", "to": "audit", "when": "review"}, {"from": "audit", "to": "finish"}],
            },
            "many": {
                "nodes": {"fan": {"kind": "fanout", "candidates": 2, "procedure": "branch", "isolation": "copy"}, "pick": {"kind": "join", "policy": "first", "validator": "exists"}, "final": {"kind": "gate", "validator": "exists"}},
                "edges": [{"from": "fan", "to": "pick"}, {"from": "pick", "to": "final"}],
            },
            "branch": {
                "inputs": ["index"],
                "nodes": {
                    "route": {"kind": "decision"},
                    "write": {"kind": "step", "executor": "code", "run": "echo candidate > done.txt"},
                    "skip": {"kind": "step", "executor": "code", "run": "echo skipped > skip.txt"},
                    "verify": {"kind": "gate", "validator": "exists"},
                },
                "edges": [{"from": "route", "to": "write", "when": "index == 0"}, {"from": "route", "to": "skip"}, {"from": "write", "to": "verify"}, {"from": "skip", "to": "verify"}],
            },
            "cascade": {
                "inputs": ["goal"],
                "nodes": {"draft": {"kind": "step", "executor": "agent", "role": "engineer", "prompt": "Сделай: {goal}"}, "check": {"kind": "gate", "validator": "broken", "retry_to": "draft", "retry": 1}},
                "edges": [{"from": "draft", "to": "check"}, {"from": "check", "to": "draft"}],
            },
            "proof": {
                "inputs": ["goal"],
                "nodes": {"work": {"kind": "step", "executor": "agent", "role": "engineer", "prompt": "Сделай: {goal}", "completion": True}, "check": {"kind": "gate", "validator": "proof"}},
                "edges": [{"from": "work", "to": "check"}],
            },
            "ask": {
                "nodes": {
                    "clarify": {"kind": "hitl", "request": "question", "question": "Как назвать файл?"},
                    "review": {"kind": "hitl", "request": "checklist", "checklist": "review", "role": "reviewer"},
                    "write": {"kind": "step", "executor": "code", "run": "echo noted > done.txt"},
                    "check": {"kind": "gate", "validator": "exists"},
                },
                "edges": [{"from": "clarify", "to": "review"}, {"from": "review", "to": "write", "when": "approved"}, {"from": "write", "to": "check"}],
            },
            "handoff": {
                "nodes": {"prepare": {"kind": "step", "executor": "code", "run": "echo x > done.txt"}, "manual": {"kind": "step", "executor": "human", "prompt": "Проверьте файл"}, "check": {"kind": "gate", "validator": "exists"}},
                "edges": [{"from": "prepare", "to": "manual"}, {"from": "manual", "to": "check"}],
            },
        },
        "rules": [],
    }
    return merged(base, overrides) if overrides else base


async def reopen(home: Any, server: gw.MockGateway) -> CoreServices:
    """Ядро над тем же каталогом после «перезапуска процесса»."""
    data = {"gateway": {"url": server.url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    return CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))


async def installed(core: CoreServices, manifest: dict[str, Any], workdir: Path) -> Any:
    activated(core.frameworks, manifest)
    session = core.sessions.create(cwd=str(workdir), interface="cli", title="Работа")
    core.frameworks.install(manifest["id"], scope="session", scope_ref=session.id, by=OWNER)
    return session


async def start(core: CoreServices, session: Any, workdir: Path, kind: str, text: str = "Сделай", **request: Any) -> tuple[Any, Any]:
    task = core.tasks.create(goal=text, session_id=session.id, actor=OWNER, kind=kind)
    result = await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text=text, actor=OWNER, interface="cli", workspace_root=workdir, **request))
    return task, result


def run_of(core: CoreServices, task: Any) -> Any:
    return core.procedures.get(core.tasks.get(task.id).procedure_run_id)


async def settle(core: CoreServices, run_id: str, *statuses: str, timeout: float = 15.0) -> Any:
    """Дождаться в фоне, пока экземпляр покинет активные статусы (продолжение после ответа человека)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        run = core.procedures.get(run_id)
        if run.status not in ("running", WAITING) or run.status in statuses:
            return run
        if loop.time() > deadline:
            pytest.fail(f"Процедура {run_id} не завершилась: {run.status} {run.awaiting}")
        await asyncio.sleep(0.05)


async def answer_all(core: CoreServices, session: Any, answer: dict[str, Any]) -> None:
    """Ответить на все ожидающие запросы сессии (интерфейс человека)."""
    for interaction in core.interactions.pending(session.id):
        core.interactions.answer(interaction.id, answer, by=OWNER, interface="cli")


def events_of(core: CoreServices, task: Any, kind: str) -> list[dict[str, Any]]:
    return [e.payload for e in core.events.for_task(task.id, types=("procedure",)) if e.payload.get("kind") == kind]


def text_of(path: Path) -> str:
    """Текст файла, который мог записать и PowerShell (UTF-16), и POSIX shell."""
    raw = path.read_bytes()
    return (raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8", errors="replace")).strip()


# --- детерминированные процедуры -----------------------------------------------------------------------------------------


@async_test
async def test_code_steps_and_the_terminal_gate_close_the_task_without_a_single_model_call(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        task, result = await start(core, session, workdir, "auto")
        run = run_of(core, task)
        assert (workdir / "done.txt").exists() and result.ok and result.text == "Процедура «auto» завершена"
        assert run.status == COMPLETED and run.current_node is None and core.tasks.get(task.id).status == TaskStatus.DONE
        assert server.requests == []  # код и детерминированные проверки: ни одного вызова модели
        steps = core.procedures.steps(run.id)
        assert [(step["node_id"], step["kind"], step["status"]) for step in steps] == [("write", "step", "done"), ("check", "gate", "done")]
        assert steps[0]["outputs"]["ok"] is True and steps[1]["outputs"]["passed"] is True and "Файлы на месте" in steps[1]["outputs"]["evidence"]
        gate = core.tasks.gate_results(task.id)
        assert len(gate) == 1 and gate[0]["result"] == "pass" and gate[0]["node_id"] == "check" and gate[0]["actor_kind"] == "system"
        changeset = core.tasks.changesets(task.id)[0]
        assert changeset.adapter == "file" and "Узел «check»: pass" in changeset.report
        kinds = [e.payload["kind"] for e in core.events.for_task(task.id, types=("procedure",))]
        assert kinds[0] == "started" and kinds[-1] == "finished" and "node_started" in kinds and kinds.count("node_finished") == 2
        assert core.tasks.get(task.id).status == TaskStatus.DONE and core.procedures.get(run.id).to_dict()["status"] == COMPLETED
    finally:
        await finish(core, server)


@async_test
async def test_validator_paths_and_patterns_receive_the_inputs_of_the_procedure_and_the_installation_parameters(isolated_home, workdir):
    """Пути, образец и файл схемы валидатора получают вводы процедуры и параметры установки (FR-FW-017): на настоящей
    модели фреймворк по описанию писал specs/{change}/spec.md, а гейт «файл существует» трижды «не находил» его —
    искал файл с буквальными скобками в имени. Одиночный «path» — тоже путь: модель по описанию пишет его, проверка
    манифеста допускает, а гейт отвечал «не заданы пути»."""
    manifest = merged(manifest_of(), {
        "parameters": {"spec_dir": {"type": "string", "default": "specs"}},
        "task_kinds": {"spec": {"title": "Спецификация", "procedure": "spec"}},
        "validators": {
            "spec_file": {"type": "file_exists", "paths": ["${spec_dir}/{change}/spec.md"]},
            "spec_single": {"type": "file_exists", "path": "${spec_dir}/{change}/spec.md"},
            "spec_words": {"type": "regex", "pattern": "## Сценарии", "paths": ["${spec_dir}/{change}/spec.md"]},
        },
        "procedures": {"spec": {
            "inputs": ["change"],
            "nodes": {"file": {"kind": "gate", "validator": "spec_file"}, "single": {"kind": "gate", "validator": "spec_single"}, "words": {"kind": "gate", "validator": "spec_words"}},
            "edges": [{"from": "file", "to": "single", "when": "passed"}, {"from": "single", "to": "words", "when": "passed"}],
        }},
    })
    manifest.update(id="spec-flows", name="Спецификации")  # та же версия «flows» с другим содержимым не принимается
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest, workdir)
        (workdir / "specs" / "greet").mkdir(parents=True)
        (workdir / "specs" / "greet" / "spec.md").write_text("# Спецификация\n\n## Сценарии\n\n- имя задано\n", encoding="utf-8")
        for change, expected in (("greet", COMPLETED), ("missing", BLOCKED)):
            task = core.tasks.create(goal="Проверить спецификацию", session_id=session.id, actor=OWNER, kind="spec", meta={"inputs": {"change": change}})
            await core.procedures.run_task(task_id=task.id, session_id=session.id, actor=OWNER, interface="cli", workspace_root=workdir)
            run = run_of(core, task)
            steps = core.procedures.steps(run.id)
            assert run.status == expected, (change, run.status, run.awaiting)
            assert steps[0]["outputs"]["passed"] is (change == "greet") and change in steps[0]["outputs"]["evidence"] and "{change}" not in steps[0]["outputs"]["evidence"]
            if change == "greet":
                assert steps[1]["outputs"]["passed"] is True and change in steps[1]["outputs"]["evidence"] and "не заданы пути" not in steps[1]["outputs"]["evidence"]
        assert core.tasks.get(task.id).status == TaskStatus.BLOCKED and server.requests == []  # нет файла — задача возвращена человеку, модель не звалась
    finally:
        await finish(core, server)
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        task, result = await start(core, session, workdir, "fix")
        run = run_of(core, task)
        assert result.text.startswith("Терминальный гейт «check» не пройден: задача возвращена человеку (доработка)") and "код выхода: 3" not in result.text
        assert text_of(workdir / "state.txt") == "v1"  # откат к снимку, сделанному перед шагом
        broken = next(step for step in core.procedures.steps(run.id) if step["node_id"] == "broken")
        assert broken["status"] == "done" and broken["outputs"]["ok"] is False and broken["outputs"]["exit_code"] == 3 and broken["outputs"]["rolled_back"]
        assert core.workspace.get(broken["outputs"]["rolled_back"]) is not None and core.workspace.locks(root=workdir) == []
        assert run.status == COMPLETED and core.tasks.get(task.id).status == TaskStatus.REWORK and run.to_dict()["nodes"]["check"]["verdict"] == "fail"
        assert core.tasks.gate_results(task.id)[0]["result"] == "fail" and server.requests == []
    finally:
        await finish(core, server)


@async_test
async def test_gate_with_retries_returns_the_task_for_rework_and_then_blocks_with_a_notification(isolated_home, workdir):
    """Цикл доработки: непройденный гейт возвращает на шаг не более N раз, затем — блокировка с уведомлением (FR-FLOW-005)."""
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        task, first = await start(core, session, workdir, "retry")
        run = run_of(core, task)
        assert first.text.startswith("Терминальный гейт «flaky» не пройден: задача возвращена человеку (доработка)") and "$ exit 3" in first.text and run.status == COMPLETED  # доказательство — в результате
        assert core.tasks.get(task.id).status == TaskStatus.REWORK
        assert run.attempts == {"prep": 2, "flaky": 2} and [step["node_id"] for step in core.procedures.steps(run.id)] == ["prep", "flaky", "prep", "flaky"]
        assert core.procedures.steps(run.id)[1]["outputs"]["will_retry"] is True and core.procedures.steps(run.id)[3]["outputs"]["decided"] is True
        assert core.tasks.gate_results(task.id)[0]["result"] == "fail" and core.notifications.list(kind="procedure.blocked") == []
        second = await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="Сделай", actor=OWNER, interface="cli", workspace_root=workdir))  # человек вернул задачу в работу — новый экземпляр того же графа
        assert run_of(core, task).id != run.id and "(заблокирована)" in second.text.splitlines()[0]
        assert core.tasks.get(task.id).status == TaskStatus.BLOCKED and core.tasks.get(task.id).rework_count == 1
        assert [n.kind for n in core.notifications.list(kind="procedure.blocked")] == ["procedure.blocked"] and "flaky" in core.notifications.list(kind="procedure.blocked")[0].text
        assert events_of(core, task, "blocked")[-1]["node"] == "flaky"
    finally:
        await finish(core, server)


# --- человек в контуре ---------------------------------------------------------------------------------------------------


@async_test
async def test_hitl_approval_survives_a_restart_and_the_task_closes_only_after_the_closing_step(isolated_home, workdir):
    """Ожидание человека переживает перезапуск ядра; задача закрывается только после замыкающего шага (FR-FLOW-003)."""
    core, server = await core_of(isolated_home)
    core2 = None
    try:
        session = await installed(core, manifest_of(rules=[{"kind": "gate", "at": "merge", "require": "human", "passed_before": "approve"}]), workdir)
        server.enqueue(gw.text("Готово"))
        task, result = await start(core, session, workdir, "change", wait=False)
        run = run_of(core, task)
        assert run.status == WAITING and run.awaiting["kind"] == "hitl" and run.awaiting["node"] == "approve" and run.awaiting["request"] == "approval"
        assert "ждёт человека на узле «approve»" in result.text and core.tasks.get(task.id).status == TaskStatus.IN_PROGRESS  # слова агента задачу не закрыли (I-03)
        hidden = core.tasks.list(hidden=True, parent_id=task.id)
        assert len(hidden) == 1 and hidden[0].kind == "step" and hidden[0].status == TaskStatus.DONE and [item.id for item in core.tasks.list(hidden=False)] == [task.id]
        assert "Реализуй: Сделай" in server.requests[0]["messages"][-1]["content"] and len(server.requests) == 1
        interaction_id = run.awaiting["interaction_id"]
        with pytest.raises(HumanOnly):
            core.interactions.answer(interaction_id, {"decision": "allow"}, by=AGENT)  # агент не одобряет за человека (I-05)
        await core.close()  # процесс умер, пока экземпляр ждал ответа: ожидание переживает перезапуск (NFR-004)
        core2 = await reopen(isolated_home, server)
        recovered = await core2.start()
        assert recovered["resumed_procedures"] == [run.id] and core2.interactions.get(interaction_id).state == "pending"
        core2.interactions.answer(interaction_id, {"decision": "allow"}, by=OWNER, interface="web")  # из любого канала (FR-UI-013)
        settled = await settle(core2, run.id, COMPLETED, BLOCKED, FAILED)
        assert settled.status == COMPLETED and core2.tasks.get(task.id).status == TaskStatus.DONE and (workdir / "merged.txt").exists()
        assert [(step["node_id"], step["status"]) for step in core2.procedures.steps(run.id) if step["status"] == "done"] == [("implement", "done"), ("tests", "done"), ("approve", "done"), ("merge", "done")]  # ожидающий шаг закрыт как «waiting», после ответа исполнен заново
        gate = core2.tasks.gate_results(task.id)[-1]
        verifier = json.loads(gate["verifier"])
        assert gate["result"] == "pass" and gate["node_id"] == "approve" and verifier["human"] is True and verifier["node"] == "approve"
        assert events_of(core2, task, "waiting")[0]["interaction_id"] == interaction_id and events_of(core2, task, "answered")[-1]["verdict"] == "approved"
    finally:
        await finish(core2 or core, server)


@async_test
async def test_closing_step_requires_a_human_passed_gate_and_a_failed_one_blocks_the_task(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(rules=[{"kind": "gate", "at": "merge", "require": "human", "passed_before": "tests"}]), workdir)
        server.enqueue(gw.text("Готово"))
        task, _ = await start(core, session, workdir, "change", wait=False)
        run = run_of(core, task)
        core.interactions.answer(run.awaiting["interaction_id"], {"decision": "allow"}, by=OWNER)
        settled = await settle(core, run.id, COMPLETED, BLOCKED, FAILED)
        assert settled.status == BLOCKED and core.tasks.get(task.id).status == TaskStatus.BLOCKED and not (workdir / "merged.txt").exists()
        assert events_of(core, task, "blocked")[-1]["node"] == "merge" and "одобрения" not in events_of(core, task, "blocked")[-1]["reason"]
        assert "пройденного человеком узла «tests»" in events_of(core, task, "blocked")[-1]["reason"] and core.tasks.gate_results(task.id) == []
    finally:
        await finish(core, server)


@async_test
async def test_approval_needs_the_role_and_a_denial_returns_the_task_for_rework(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        guest = core.identity.create_human("Гость")
        server.enqueue(gw.text("Готово"), gw.text("Готово"))
        task, _ = await start(core, session, workdir, "change", wait=False)
        run = run_of(core, task)
        core.interactions.answer(run.awaiting["interaction_id"], {"decision": "allow"}, by=guest.actor())
        settled = await settle(core, run.id, COMPLETED, BLOCKED, FAILED)
        assert settled.status == COMPLETED and core.tasks.get(task.id).status == TaskStatus.REWORK and not (workdir / "merged.txt").exists()
        assert "без роли «reviewer»" in core.tasks.gate_results(task.id)[-1]["detail"]  # субъект без привязки не получает прав роли (FR-ROLE-004, I-10)
        second = await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="Сделай", actor=OWNER, interface="cli", workspace_root=workdir, wait=False))
        run2 = run_of(core, task)
        assert "ждёт человека" in second.text and core.tasks.get(task.id).status == TaskStatus.IN_PROGRESS
        core.interactions.answer(run2.awaiting["interaction_id"], {"decision": "deny", "comment": "Переделать"}, by=OWNER)
        settled = await settle(core, run2.id, COMPLETED, BLOCKED, FAILED)
        assert settled.status == COMPLETED and core.tasks.get(task.id).status == TaskStatus.REWORK and "Человек: deny — Переделать" in core.tasks.gate_results(task.id)[-1]["detail"]
    finally:
        await finish(core, server)


def with_node(manifest: dict[str, Any], procedure: str, node_id: str, **fields: Any) -> dict[str, Any]:
    current = manifest["procedures"][procedure]
    return merged(manifest, {"procedures": {procedure: {**current, "nodes": {**current["nodes"], node_id: {**current["nodes"][node_id], **fields}}}}})


@async_test
async def test_several_required_reviewers_approve_one_by_one_and_the_merge_waits_for_each(isolated_home, workdir):
    """Число обязательных ревьюеров — правилами фреймворка (FR-TEAM-006): слияние без требуемых ревью не проходит. Одобрение
    привязано к человеку (I-05): тот же человек второй раз не считается, отказ любого — отказ; список одобривших переживает
    перезапуск ядра."""
    core, server = await core_of(isolated_home)
    core2 = None
    try:
        gate = [{"kind": "gate", "at": "merge", "require": "human", "passed_before": "approve"}]
        manifest = with_node(manifest_of(parameters={"reviewers": {"type": "integer", "default": 2, "min": 1}}, rules=gate), "change", "approve", approvals="${reviewers}")
        assert validate(manifest) == []
        session = await installed(core, manifest, workdir)  # значения по умолчанию: нужно два одобрения
        guest = core.identity.create_human("Гость")
        core.roles.bind(session.project_id, guest, core.roles.get(session.project_id, "reviewer"))
        server.enqueue(gw.text("Готово"))
        task, _ = await start(core, session, workdir, "change", wait=False)
        run = run_of(core, task)
        first = run.awaiting["interaction_id"]
        core.interactions.answer(first, {"decision": "allow"}, by=OWNER)  # первое одобрение — мало
        await wait_until(lambda: run_of(core, task).awaiting.get("approved_by") == [["human", OWNER.id]])
        run = run_of(core, task)
        second = run.awaiting["interaction_id"]
        assert second != first and run.status == WAITING and "одобрило 1 из 2" in events_of(core, task, "waiting")[-1]["title"]
        assert not (workdir / "merged.txt").exists() and core.tasks.get(task.id).status == TaskStatus.IN_PROGRESS
        await core.close()  # перезапуск между двумя одобрениями: список одобривших переживает его (NFR-004)
        core2 = await reopen(isolated_home, server)
        recovered = await core2.start()
        assert recovered["resumed_procedures"] == [run.id] and core2.interactions.get(second).state == "pending"
        core2.interactions.answer(second, {"decision": "allow"}, by=OWNER)  # тот же человек — не второй ревьюер
        await wait_until(lambda: (run_of(core2, task).awaiting.get("interaction_id") or "") not in ("", second))
        third = run_of(core2, task).awaiting["interaction_id"]
        assert core2.interactions.get(third).state == "pending" and run_of(core2, task).awaiting["approved_by"] == [["human", OWNER.id]]
        core2.interactions.answer(third, {"decision": "allow"}, by=guest.actor())
        settled = await settle(core2, run.id, COMPLETED, BLOCKED, FAILED)
        assert settled.status == COMPLETED and core2.tasks.get(task.id).status == TaskStatus.DONE and (workdir / "merged.txt").exists()
        assert "Одобрили 2 из 2" in core2.tasks.gate_results(task.id)[-1]["detail"] and [event["verdict"] for event in events_of(core2, task, "answered")] == ["approved"] * 3
        server.enqueue(gw.text("Готово"))
        other, _ = await start(core2, session, workdir, "change", wait=False)  # отказ второго ревьюера — отказ
        run2 = run_of(core2, other)
        core2.interactions.answer(run2.awaiting["interaction_id"], {"decision": "allow"}, by=OWNER)
        await wait_until(lambda: len(run_of(core2, other).awaiting.get("approved_by") or []) == 1)
        core2.interactions.answer(run_of(core2, other).awaiting["interaction_id"], {"decision": "deny", "comment": "Переделать"}, by=guest.actor())
        settled = await settle(core2, run2.id, COMPLETED, BLOCKED, FAILED)
        assert settled.status == COMPLETED and core2.tasks.get(other.id).status == TaskStatus.REWORK and "Человек: deny — Переделать" in core2.tasks.gate_results(other.id)[-1]["detail"]
    finally:
        await finish(core2 or core, server)


@async_test
async def test_expired_approval_counts_as_a_denial(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, with_node(manifest_of(), "change", "approve", timeout_s=1), workdir)
        server.enqueue(gw.text("Готово"))
        task, _ = await start(core, session, workdir, "change", wait=False)
        run = run_of(core, task)
        interaction_id = run.awaiting["interaction_id"]
        assert core.interactions.get(interaction_id).timeout_at is not None
        settled = await settle(core, run.id, COMPLETED, BLOCKED, FAILED, timeout=10)
        assert settled.status == COMPLETED and core.tasks.get(task.id).status == TaskStatus.REWORK
        assert core.interactions.get(interaction_id).state == "expired" and "Срок ожидания истёк" in core.tasks.gate_results(task.id)[-1]["detail"]  # FR-UI-013
    finally:
        await finish(core, server)


@async_test
async def test_a_person_sees_the_inputs_of_the_procedure_in_the_title_of_the_request(isolated_home, workdir):
    """Заголовок запроса человеку получает вводы процедуры: «Утвердить изменение «login»», а не «{change}» (FR-FW-019)."""
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, with_node(manifest_of(), "change", "approve", title="Утвердить изменение «{change}»"), workdir)
        server.enqueue(gw.text("Готово"))
        task = core.tasks.create(goal="Сделай", session_id=session.id, actor=OWNER, kind="change", meta={"inputs": {"change": "login"}})
        await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="Сделай", actor=OWNER, interface="cli", workspace_root=workdir, wait=False))
        await wait_until(lambda: [item.type for item in core.interactions.pending(session.id)] == ["approval"], message="одобрение не открылось")
        assert core.interactions.pending(session.id)[0].title == "Утвердить изменение «login»"
    finally:
        await finish(core, server)


@async_test
async def test_a_rejected_checklist_carries_the_person_s_comment_to_the_one_who_reworks(isolated_home, workdir):
    """Человек отклонил чек-лист с комментарием — комментарий в результате узла: иначе дорабатывающий видит «Не отмечены
    обязательные пункты: []» без причины (FR-FW-019)."""
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        task, _ = await start(core, session, workdir, "ask", wait=False)
        run = run_of(core, task)
        core.interactions.answer(run.awaiting["interaction_id"], {"text": "done.txt"}, by=OWNER)
        await wait_until(lambda: [item.type for item in core.interactions.pending(session.id)] == ["checklist"])
        checklist = core.interactions.pending(session.id)[0]
        core.interactions.answer(checklist.id, {"decision": "reject", "items": [{"id": 0, "checked": True}, {"id": 1, "checked": True}], "comment": "Добавь пример использования"}, by=OWNER)
        settled = await settle(core, run.id, COMPLETED, BLOCKED, FAILED)
        assert settled.status == BLOCKED and settled.nodes["review"]["verdict"] == "rejected"
        assert settled.nodes["review"]["output"]["comment"] == "Добавь пример использования" and settled.nodes["review"]["output"]["evidence"] == "Человек: reject — Добавь пример использования"
    finally:
        await finish(core, server)


async def wait_until(predicate: Any, timeout: float = 15.0, message: str = "условие не наступило") -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            pytest.fail(message)
        await asyncio.sleep(0.05)


@async_test
async def test_questions_checklists_and_human_steps_pause_until_a_person_answers(isolated_home, workdir):
    """Вопросы, чек-листы и шаги «человек» ждут ответа; чек-лист — ручная валидация с атрибуцией (FR-FW-019, FR-FLOW-001)."""
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        task, _ = await start(core, session, workdir, "ask", wait=False)
        run = run_of(core, task)
        first = core.interactions.pending(session.id)
        assert len(first) == 1 and first[0].type == "question" and first[0].payload["questions"][0]["question"] == "Как назвать файл?"
        core.interactions.answer(first[0].id, {"text": "done.txt"}, by=OWNER)
        await wait_until(lambda: [item.type for item in core.interactions.pending(session.id)] == ["checklist"], message="чек-лист не открылся")
        checklist = core.interactions.pending(session.id)[0]
        assert [item["text"] for item in checklist.payload["items"]] == ["Тесты зелёные", "Документация обновлена"] and checklist.payload["items"][1]["required"] is False
        with pytest.raises(HumanOnly):
            core.interactions.answer(checklist.id, {"decision": "approve"}, by=AGENT)
        core.interactions.answer(checklist.id, {"decision": "approve", "items": [{"id": 0, "checked": True}, {"id": 1, "checked": False}]}, by=OWNER) # необязательный пункт не отмечен
        settled = await settle(core, run.id, COMPLETED, BLOCKED, FAILED)
        assert settled.status == COMPLETED and core.tasks.get(task.id).status == TaskStatus.DONE and (workdir / "done.txt").exists()
        # обязательный пункт не отмечен — чек-лист не пройден, исход без ребра: задача блокируется
        task, _ = await start(core, session, workdir, "ask", wait=False)
        run = run_of(core, task)
        core.interactions.answer(run.awaiting["interaction_id"], {"text": "done.txt"}, by=OWNER)
        await wait_until(lambda: [item.type for item in core.interactions.pending(session.id)] == ["checklist"])
        checklist = core.interactions.pending(session.id)[0]
        core.interactions.answer(checklist.id, {"decision": "approve", "items": [{"id": 0, "checked": False}]}, by=OWNER)
        settled = await settle(core, run.id, COMPLETED, BLOCKED, FAILED)
        assert settled.status == BLOCKED and core.tasks.get(task.id).status == TaskStatus.BLOCKED and "rejected" in events_of(core, task, "blocked")[-1]["reason"]
        # шаг «человек»: задание исполняет человек — вопрос ему, ответ в атрибутах шага
        (workdir / "done.txt").unlink()
        task, _ = await start(core, session, workdir, "handoff", wait=False)
        run = run_of(core, task)
        assert run.awaiting["node"] == "manual" and core.interactions.pending(session.id)[0].payload["questions"][0]["question"] == "Проверьте файл"
        core.interactions.answer(run.awaiting["interaction_id"], {"text": "Проверил"}, by=OWNER)
        settled = await settle(core, run.id, COMPLETED, BLOCKED, FAILED)
        manual = next(step for step in core.procedures.steps(run.id) if step["node_id"] == "manual" and step["status"] == "done")
        assert settled.status == COMPLETED and core.tasks.get(task.id).status == TaskStatus.DONE and manual["actor_id"] == OWNER.id and manual["outputs"]["answer"] == "Проверил"
    finally:
        await finish(core, server)


@async_test
async def test_cancel_stops_the_background_continuation_and_an_interrupted_run_waits_for_a_human(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    core2 = None
    try:
        session = await installed(core, manifest_of(), workdir)
        server.enqueue(gw.text("Готово"), gw.text("Готово"))
        task, _ = await start(core, session, workdir, "change", wait=False)
        run = run_of(core, task)
        interaction_id = run.awaiting["interaction_id"]
        cancelled = core.procedures.cancel(run.id, OWNER)
        assert cancelled.status == CANCELLED and core.tasks.get(task.id).status == TaskStatus.CANCELLED and core.interactions.pending(session.id) == []
        await asyncio.sleep(0.1)
        assert core.procedures.get(run.id).status == CANCELLED and core.interactions.get(interaction_id).state == "cancelled"
        with pytest.raises(Chebubryator3000Error):
            core.interactions.answer(interaction_id, {"decision": "allow"}, by=OWNER)  # запрос закрыт вместе с экземпляром
        task, _ = await start(core, session, workdir, "change", wait=False)
        run = run_of(core, task)
        core.db.execute("UPDATE procedure_runs SET status = 'running', awaiting = '{}' WHERE id = ?", (run.id,))  # процесс оборвал ход посреди узла: ожидание не успело сохраниться
        await core.close()
        core2 = await reopen(isolated_home, server)
        recovered = await core2.start()
        assert recovered["resumed_procedures"] == [] and core2.procedures.get(run.id).status == WAITING and core2.procedures.get(run.id).awaiting["kind"] == "interrupted"
        continued = await core2.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="Сделай", actor=OWNER, interface="cli", workspace_root=workdir, wait=False))  # человек продолжает прерванный экземпляр
        reopened = core2.procedures.get(run.id)
        assert "ждёт человека" in continued.text and reopened.id == run.id and reopened.awaiting["node"] == "approve" and reopened.awaiting["kind"] == "hitl"
        core2.interactions.answer(reopened.awaiting["interaction_id"], {"decision": "allow"}, by=OWNER)
        settled = await settle(core2, run.id, COMPLETED, BLOCKED, FAILED)
        assert settled.status == COMPLETED and core2.tasks.get(task.id).status == TaskStatus.DONE
    finally:
        await finish(core2 or core, server)


# --- модель в процедуре --------------------------------------------------------------------------------------------------


@async_test
async def test_model_step_returns_a_typed_output_and_expressions_route_the_branch(isolated_home, workdir):
    """Шаг «модель» с типизированным выводом и выражения над выходами узлов маршрутизируют ветвление — без модели в решении (FR-FW-017, FR-FW-018)."""
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        server.enqueue(gw.text(json.dumps({"score": 0.9, "summary": "Просто"})), gw.text(json.dumps({"score": 0.5, "summary": "Сложно"})))
        task, result = await start(core, session, workdir, "report", text="Оформи отчёт")
        assert result.ok and core.tasks.get(task.id).status == TaskStatus.DONE and text_of(workdir / "done.txt") == "high"
        request = server.requests[0]
        assert request["model"] == "fast" and "Оценка задачи" in request["messages"][0]["content"] and any("Оформи отчёт" in message["content"] for message in request["messages"])
        assert "json_schema" not in request  # профиль без json_schema: схема — в задании, ответ всё равно проверяется по ней
        estimate = next(step for step in core.procedures.steps(run_of(core, task).id) if step["node_id"] == "estimate")
        assert estimate["outputs"]["score"] == 0.9 and estimate["outputs"]["summary"] == "Просто" and core.procedures.steps(run_of(core, task).id)[1]["node_id"] == "route"
        (workdir / "done.txt").unlink()
        task, result = await start(core, session, workdir, "report", text="Оформи отчёт")
        assert result.ok and text_of(workdir / "done.txt") == "low" and len(server.requests) == 2  # выражение над типизированным выходом выбрало вторую ветку
    finally:
        await finish(core, server)


@async_test
async def test_model_decider_routes_and_falls_back_open_when_the_model_fails(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        procedure = {
            "inputs": ["goal"],
            "nodes": {
                "estimate": {"kind": "step", "executor": "model", "prompt": "Оцени задачу: {goal}", "output_schema": "estimate", "outputs": {"score": "number", "summary": "string"}, "alias": "fast"},
                "route": {"kind": "decision", "decider": "router", "options": ["publish", "draft"]},
                "publish": {"kind": "step", "executor": "code", "run": "echo high > done.txt"},
                "draft": {"kind": "step", "executor": "code", "run": "echo low > done.txt"},
                "check": {"kind": "gate", "validator": "exists"},
            },
            "edges": [{"from": "estimate", "to": "route"}, {"from": "route", "to": "publish"}, {"from": "route", "to": "draft"}, {"from": "publish", "to": "check"}, {"from": "draft", "to": "check"}],
        }
        session = await installed(core, merged(manifest_of(), {"procedures": {"report": procedure}}), workdir)
        server.enqueue(gw.text(json.dumps({"score": 0.9, "summary": "Сложно"})), gw.text(json.dumps({"choice": "draft"})))
        task, result = await start(core, session, workdir, "report")
        assert result.ok and text_of(workdir / "done.txt") == "low" and any("Куда идти?" in message["content"] for message in server.requests[1]["messages"]) and len(server.requests) == 2
        entry = core.ledger.query(point="procedure.decision:route")[0]
        assert entry.action == "route:draft" and entry.decider == "model:router" and entry.answer == {"choice": "draft"}
        (workdir / "done.txt").unlink()
        server.enqueue(gw.text(json.dumps({"score": 0.9, "summary": "Сложно"})))
        server.fail_with.append((500, {"error": {"message": "шлюз недоступен"}}))
        task, result = await start(core, session, workdir, "report")
        assert result.ok and text_of(workdir / "done.txt") == "high"  # роутер без ответа открыт: путь по умолчанию
        route = next(step for step in core.procedures.steps(run_of(core, task).id) if step["node_id"] == "route")
        assert route["outputs"]["fallback"] is True and "GatewayError" in route["outputs"]["error"]
        assert core.ledger.query(point="procedure.decision:route")[-1].mode == "active" and core.ledger.query(point="procedure.decision:route")[-1].answer == {}
    finally:
        await finish(core, server)


@async_test
async def test_decider_bands_decide_the_gate_and_the_uncertain_band_goes_to_a_human(isolated_home, workdir):
    """Полосы решателя: пройдено или нет решает код по порогам, полоса неуверенности уходит человеку — это не ошибка (FR-FW-018, FR-FW-028)."""
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        server.enqueue(gw.text(json.dumps({"score": 0.95})))
        task, result = await start(core, session, workdir, "judge")
        assert result.ok and core.tasks.get(task.id).status == TaskStatus.DONE
        server.enqueue(gw.text(json.dumps({"score": 0.5})))
        task, result = await start(core, session, workdir, "judge", wait=False)
        run = run_of(core, task)
        assert run.status == WAITING and run.awaiting["node"] == "audit" and core.interactions.pending(session.id)[0].type == "question"  # полоса неуверенности → человеку
        await answer_all(core, session, {"text": "Да, проверяю"})
        settled = await settle(core, run.id, COMPLETED, BLOCKED, FAILED)
        assert settled.status == COMPLETED and core.tasks.get(task.id).status == TaskStatus.DONE
        server.enqueue(gw.text(json.dumps({"score": 0.1})))
        task, result = await start(core, session, workdir, "judge")
        assert core.tasks.get(task.id).status == TaskStatus.BLOCKED and run_of(core, task).status == BLOCKED and "нет ребра" in result.text
        server.fail_with.append((500, {"error": {"message": "шлюз упал"}}))
        task, result = await start(core, session, workdir, "judge")
        assert core.tasks.get(task.id).status == TaskStatus.BLOCKED and "нет ребра" in result.text  # решатель не ответил — гейт падает закрыто
        entries = core.ledger.query(point="procedure.gate:assess")
        assert [entry.action for entry in entries] == ["pass", "review", "fail", "fail"] and [entry.mode for entry in entries] == ["active"] * 4 and entries[3].answer == {}
    finally:
        await finish(core, server)


@async_test
async def test_shadow_decider_is_recorded_but_never_decides(isolated_home, workdir):
    shadow = {"backend": "model", "alias": "fast", "question": "Работа готова?", "output_schema": "verdict", "thresholds": {"pass": "score >= 0.8", "fail": "score < 0.4", "review": "otherwise"}, "mode": "shadow"}
    judged = with_node(manifest_of(), "judge", "assess", validator="broken", decider="judge")
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, merged(judged, {"deciders": {"judge": shadow}}), workdir)
        server.enqueue(gw.text(json.dumps({"score": 0.99})))  # решатель «за», но в shadow
        task, result = await start(core, session, workdir, "judge")
        assert core.tasks.get(task.id).status == TaskStatus.BLOCKED and "нет ребра" in result.text  # детерминированная проверка не пройдена: shadow её не перекрывает
        entry = core.ledger.query(point="procedure.gate:assess")[0]
        assert entry.mode == "shadow" and entry.action == "pass"
    finally:
        await finish(core, server)
    assert any(v.code == "semantics" and v.path == "/procedures/judge/nodes/assess" for v in validate(with_node(manifest_of(deciders={"judge": shadow}), "judge", "assess", decider="judge")))  # гейт только на shadow-решателе не пройдёт проверку манифеста


# --- отбор, каскад, оценщик ----------------------------------------------------------------------------------------------


@async_test
async def test_fanout_runs_candidates_in_isolated_copies_and_the_join_applies_the_verified_one(isolated_home, workdir):
    """Разветвление: кандидаты в изолированных копиях, объединение применяет прошедшего верификатор (FR-FLOW-011)."""
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        task, result = await start(core, session, workdir, "many")
        run = run_of(core, task)
        assert result.ok and core.tasks.get(task.id).status == TaskStatus.DONE and text_of(workdir / "done.txt") == "candidate" and not (workdir / "skip.txt").exists()
        candidates = core.procedures.candidates(run.id)
        assert len(candidates) == 2 and sorted(item["status"] for item in candidates) == ["failed", "selected"] and len({item["workspace_ref"] for item in candidates}) == 2
        assert all(not Path(item["workspace_ref"]).exists() for item in candidates)  # временные области убраны
        pick = next(step for step in core.procedures.steps(run.id) if step["node_id"] == "pick")
        assert pick["outputs"]["selected"] == [item["id"] for item in candidates if item["status"] == "selected"] and (pick["outputs"]["passed"], pick["outputs"]["total"]) == (1, 2)
        assert server.requests == []
    finally:
        await finish(core, server)


@async_test
async def test_model_cascade_escalates_the_agent_step_after_the_first_failure(isolated_home, workdir):
    """Каскад моделей: шаг начинается с дешёвого алиаса и эскалирует после неудачи (FR-FLOW-013, FR-LLM-009)."""
    control = {"level": "C2", "permissions": {"sandbox": "workspace-write", "network": "none"}, "budgets": {"tokens_per_task": 500_000}, "cascade": {"from": "fast", "to": "strong", "after_failures": 1}}
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(control=control), workdir)
        server.enqueue(gw.text("Первая попытка"), gw.text("Вторая попытка"))
        task, result = await start(core, session, workdir, "cascade")
        run = run_of(core, task)
        assert [request["model"] for request in server.requests] == ["fast", "strong"] and run.attempts == {"draft": 2, "check": 2}
        assert "(доработка)" in result.text.splitlines()[0] and core.tasks.get(task.id).status == TaskStatus.REWORK
        repeated = str(server.requests[1]["messages"][-1]["content"])  # повторный шаг узнаёт, почему его вернули: иначе он вслепую повторяет то же самое
        assert "Шаг запущен повторно — узел «check» вернул работу на этот шаг" in repeated and "Сделай:" in repeated and "Шаг запущен повторно" not in str(server.requests[0]["messages"][-1]["content"])
    finally:
        await finish(core, server)


@async_test
async def test_completion_evaluator_returns_the_agent_until_facts_support_success(isolated_home, workdir):
    """Оценщик завершения по фактам хода на дешёвой модели; «достигнуто» без опоры на факты не принимается (FR-FLOW-014, FR-LLM-009)."""
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)

        async def latest_fact(_body: dict[str, Any]) -> dict[str, Any]:  # оценщик ссылается на реальный факт второго хода — id результата инструмента
            row = core.db.one("SELECT payload FROM events WHERE type = 'tool_result' ORDER BY seq DESC LIMIT 1")
            return gw.text(json.dumps({"verdict": "achieved", "evidence": [json.loads(row["payload"]).get("id")], "comment": "файл записан"}))

        server.enqueue(
            gw.text("Сделал"),  # ход 1: слова без действий
            gw.text(json.dumps({"verdict": "not_yet", "evidence": [], "comment": "нет доказательств"})),
            gw.tool_calls(("fs_write", {"path": "proof.txt", "content": "готово"})), gw.text("Записал файл"),  # ход 2
            gw.handler(latest_fact),
        )
        task, result = await start(core, session, workdir, "proof")
        run = run_of(core, task)
        assert result.ok and core.tasks.get(task.id).status == TaskStatus.DONE and (workdir / "proof.txt").exists()
        work = next(step for step in core.procedures.steps(run.id) if step["node_id"] == "work")
        assert work["outputs"]["completion"]["verdict"] == "achieved" and len(work["outputs"]["completion"]["evidence"]) == 1
        assert server.requests[1]["model"] == "fast"  # служебный вызов оценщика — дешёвая модель по умолчанию (FR-LLM-009)
        assert len(server.requests) == 5 and "Замечание оценщика к предыдущей попытке: нет доказательств" in server.requests[2]["messages"][-1]["content"]
        assert "Ты — оценщик завершения шага процедуры" in server.requests[1]["messages"][0]["content"] and not any("Сделал" in message["content"] for message in server.requests[1]["messages"])  # оценщик смотрит на факты, а не на слова исполнителя
        (workdir / "proof.txt").unlink()
        bogus = gw.text(json.dumps({"verdict": "achieved", "evidence": ["выдуманный-факт"], "comment": "готово"}))
        server.enqueue(gw.text("Сделал"), bogus, gw.text("Сделал"), bogus)
        task, result = await start(core, session, workdir, "proof")
        work = next(step for step in core.procedures.steps(run_of(core, task).id) if step["node_id"] == "work")
        assert work["outputs"]["completion"]["verdict"] == "not_yet" and core.tasks.get(task.id).status == TaskStatus.REWORK  # «достигнуто» без опоры на факты — не доказательство
    finally:
        await finish(core, server)


@async_test
async def test_a_task_kind_without_a_procedure_stays_with_the_free_agent(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        task = core.tasks.create(goal="Свободный запрос", session_id=session.id, actor=OWNER, kind="note")
        assert core.procedures.handles(session, task) is False
        with pytest.raises(Chebubryator3000Error) as caught:
            await core.procedures.run_task(task_id=task.id, session_id=session.id, actor=OWNER, workspace_root=workdir)
        assert caught.value.code == "procedure.not-found"
        server.enqueue(gw.text("Ответ"))
        result = await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="Привет", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.text == "Ответ" and result.stop_reason == "gate_failed" and len(server.requests) == 1
        assert core.tasks.get(task.id).status == TaskStatus.PROPOSED and core.procedures.list(task_id=task.id) == []  # без автоматических проверок — предложение человеку, а не «выполнена» (I-03)
    finally:
        await finish(core, server)


@async_test
async def test_risk_selective_verification_skips_the_model_for_read_only_steps(isolated_home, workdir):
    """FR-FLOW-016: с ``control.completion.selective: risk`` оценщик-модель зовётся только для шагов с рискованными
    или неудачными действиями; шаг из одних чтений проверит терминальный гейт."""
    core, server = await core_of(isolated_home)
    try:
        (workdir / "proof.txt").write_text("готово", encoding="utf-8")
        library = manifest_of()
        session = await installed(core, manifest_of(control={**library["control"], "completion": {"selective": "risk"}}), workdir)
        server.enqueue(gw.tool_calls(("fs_read", {"path": "proof.txt"})), gw.text("Прочитал"))
        task, result = await start(core, session, workdir, "proof")
        work = next(step for step in core.procedures.steps(run_of(core, task).id) if step["node_id"] == "work")
        assert result.ok and core.tasks.get(task.id).status == TaskStatus.DONE and work["outputs"]["completion"]["verdict"] == "not_checked"
        assert len(server.requests) == 2 and not any("оценщик завершения шага процедуры" in r["messages"][0]["content"] for r in server.requests)

        async def latest_fact(_body: dict[str, Any]) -> dict[str, Any]:
            row = core.db.one("SELECT payload FROM events WHERE type = 'tool_result' ORDER BY seq DESC LIMIT 1")
            return gw.text(json.dumps({"verdict": "achieved", "evidence": [json.loads(row["payload"]).get("id")], "comment": "файл записан"}))

        server.enqueue(gw.tool_calls(("fs_write", {"path": "extra.txt", "content": "x"})), gw.text("Писал"), gw.handler(latest_fact))
        task, result = await start(core, session, workdir, "proof")
        work = next(step for step in core.procedures.steps(run_of(core, task).id) if step["node_id"] == "work")
        assert result.ok and work["outputs"]["completion"]["verdict"] == "achieved" and len(server.requests) == 5 and (workdir / "extra.txt").exists()
        marks = [(e.payload.get("verified"), e.payload.get("selective")) for e in core.events.list(session.id, types=("procedure",)) if e.payload.get("kind") == "completion"]
        assert marks == [(False, "risk"), (True, "risk")]  # какие шаги проверяла модель — видно в журнале
    finally:
        await finish(core, server)


@async_test
async def test_twice_rule_rejects_a_check_that_does_not_hold_on_repeat(isolated_home, workdir, monkeypatch):
    """FR-FLOW-012: нестабильная проверка не принимается — гейт с «дважды» засчитывается, только если результат повторился."""
    core, server = await core_of(isolated_home)
    try:
        library = manifest_of()
        steady = {"nodes": {"prep": {"kind": "step", "executor": "code", "run": "echo x > done.txt"}, "check": {"kind": "gate", "validator": "ok", "twice": True}}, "edges": [{"from": "prep", "to": "check"}]}
        session = await installed(core, merged(library, {"procedures": {"steady": steady}, "task_kinds": {**library["task_kinds"], "steady": {"title": "steady", "procedure": "steady"}}}), workdir)
        script: list[bool] = []  # сценарий результатов валидатора: по одному на каждый запуск

        async def scripted(verifier: dict[str, Any], ctx: Any, node_id: str | None = None) -> GateOutcome:
            passed = script.pop(0)
            return GateOutcome(passed, "command", "пройдена" if passed else "не пройдена")

        monkeypatch.setattr(core.gates, "run", scripted)
        script.extend([True, False])  # первый раз — успех, на повторе — сбой
        task, result = await start(core, session, workdir, "steady")
        gate = next(step for step in core.procedures.steps(run_of(core, task).id) if step["node_id"] == "check")
        assert result.gate["passed"] is False and gate["outputs"]["passed"] is False and gate["outputs"]["evidence"].startswith("повторная проверка (не пройдена)") and core.tasks.get(task.id).status != TaskStatus.DONE
        script.extend([True, True])
        task, result = await start(core, session, workdir, "steady")
        gate = next(step for step in core.procedures.steps(run_of(core, task).id) if step["node_id"] == "check")
        assert result.ok and gate["outputs"]["passed"] is True and gate["outputs"]["evidence"].startswith("повторная проверка (пройдена)") and core.tasks.get(task.id).status == TaskStatus.DONE
    finally:
        await finish(core, server)
