"""Фреймворки (FR-FW-001, FR-FW-002, FR-FW-003, FR-FW-004, FR-FW-005, FR-FW-006, FR-FW-007, FR-FW-008, FR-FW-009,
FR-FW-010, FR-FW-011, FR-FW-012, FR-FW-014, FR-FW-015, FR-FW-016, FR-FW-022): манифест и схема, семантическая проверка,
жизненный цикл, версии, установки по областям, параметры, эффективные правила с источниками, фиксация версий сессией,
extends, пресеты, выражения."""

from __future__ import annotations

import json
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.api import CoreApi
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import Chebubryator3000Error, HumanOnly
from chebubryator3000.core.events import Actor
import chebubryator3000.core.frameworks.registry as registry_module
from chebubryator3000.core.frameworks import AGENCY_PRESETS, CONTROL_PRESETS, FrameworkRegistry, apply_preset, builtin_manifests, merge_manifests, validate
from chebubryator3000.core.frameworks import expressions as ex
from chebubryator3000.core.frameworks.graph import build_graph, structural_level, ungated_paths
from chebubryator3000.core.frameworks.manifest import ManifestError, load_bundle, render, resolve_parameters, trust_summary
from chebubryator3000.core.frameworks.mast import CATEGORIES, MODES, checklist
from chebubryator3000.core.gates import GateOutcome
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.identity import OWNER_ID
from chebubryator3000.core.policy.engine import PolicyContext
from chebubryator3000.core.policy.model import PolicyRequest
from chebubryator3000.core.procedures.validators import apply_condition
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.tools.base import CallAspects, ToolContext
from tests.support import async_test, write
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish

AGENT = Actor("agent", "pr_main", "chebubryator3000")
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "sdd-openspec"  # пример из репозитория


def manifest_of(**overrides: Any) -> dict[str, Any]:
    """Манифест «изменение с ревью»: агент реализует, тесты проверяют, человек одобряет."""
    base: dict[str, Any] = {
        "id": "review-flow",
        "name": "Изменение с ревью",
        "version": "1.0.0",
        "description": "Реализация агентом, тесты, одобрение человеком.",
        "allowed_scopes": ["project", "session"],
        "parameters": {"test_command": {"type": "string", "default": "pytest -q"}, "attempts": {"type": "integer", "default": 2, "min": 1, "max": 5}, "model": {"type": "alias", "default": "standard"}, "reviewer": {"type": "string", "required": True}, "strict": {"type": "boolean", "default": False}},
        "agency": {"default_level": "L4", "decomposition": "template", "subagents": {"max_depth": 0}},
        "control": {"level": "C2", "permissions": {"sandbox": "workspace-write", "network": "none"}, "budgets": {"tokens_per_task": 100_000}, "stop_rules": {"identical_calls": {"nudge": 2, "stop": 4}, "failed_gates": 2}},
        "roles": {"engineer": {"principal": "agent", "may": ["implement"]}, "reviewer": {"principal": "human", "may": ["approve"], "separation_from": ["engineer"]}},
        "task_kinds": {"feature": {"title": "Функциональность", "procedure": "change", "agency": "L4", "control": "C2", "assign": {"implement": "engineer", "approve": "reviewer"}}},
        "validators": {"tests": {"type": "command", "run": "${test_command}", "ok_exit": 0, "timeout": 300}, "lint": {"type": "lint", "run": "ruff check ."}},
        "procedures": {
            "change": {
                "inputs": ["goal"],
                "nodes": {
                    "implement": {"kind": "step", "executor": "agent", "role": "engineer", "prompt": "Реализуй {goal}"},
                    "tests": {"kind": "gate", "validator": "tests", "retry_to": "implement", "retry": "${attempts}"},
                    "approve": {"kind": "hitl", "request": "approval", "role": "reviewer"},
                },
                "edges": [{"from": "implement", "to": "tests"}, {"from": "tests", "to": "approve", "when": "passed"}, {"from": "tests", "to": "implement", "when": "failed"}],
            }
        },
        "rules": [
            {"kind": "instruction", "scope": "task_kind", "for": ["feature"], "text": "Коммиты — по conventional commits."},
            {"kind": "instruction", "text": "Отвечай кратко."},
            {"kind": "permission", "effect": "deny", "title": "Прямая запись в main", "tools": ["shell"], "match": ["git push origin main*"], "except_steps": ["archive"]},
            {"kind": "limit", "scope": "project", "money_per_day": 30},
        ],
    }
    for key, value in overrides.items():
        if value is None:
            base.pop(key, None)
        elif isinstance(value, dict) and isinstance(base.get(key), dict) and key not in ("procedures", "task_kinds", "validators", "roles"):
            base[key] = {**base[key], **value}  # настройки сливаются по полю; именованные разделы заменяются целиком
        else:
            base[key] = value
    return base


async def core_of(isolated_home) -> tuple[CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    data = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    return CoreServices.create(CoreConfig.from_dict(data, home=isolated_home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG)), server


def activated(registry: FrameworkRegistry, manifest: dict[str, Any]) -> None:
    """Зарегистрировать, проверить и активировать — путь фреймворка до первой установки."""
    registry.register(manifest)
    assert registry.validate(manifest["id"]) == [], [str(v) for v in registry.validate(manifest["id"])]
    registry.activate(manifest["id"], by=OWNER)


def journal(core: CoreServices) -> list[tuple[str, str]]:
    """Журнал фреймворков: (фреймворк, событие)."""
    return [(str(e.payload.get("framework_id")), str(e.payload.get("kind"))) for e in core.events.list("", types=("framework",))]


def scratch_file(name: str, text: str) -> Path:
    path = Path(tempfile.mkdtemp(prefix="chebubryator3000_fw_")) / name
    path.write_text(text, encoding="utf-8")
    return path


# --- манифест: схема и параметры (FR-FW-001, FR-FW-022) ------------------------------------------------------------


def test_manifest_is_checked_against_schema_with_pointers():
    """Манифест проверяется схемой, у каждого нарушения — JSON pointer; грани фреймворка задаются декларативно (FR-FW-002, FR-FW-007)."""
    broken = manifest_of(id="Bad_ID", task_kinds={"feature": {"agency": "L9"}}, rules=[{"kind": "permission", "tools": ["shell"]}])
    violations = validate(broken)
    by_path = {v.path: v for v in violations}
    assert set(by_path) == {"/id", "/task_kinds/feature/agency", "/rules/0"}  # у каждого нарушения — JSON pointer
    assert "does not match" in by_path["/id"].message and "effect" in by_path["/rules/0"].message
    assert all(v.code == "schema" for v in violations) and validate(manifest_of()) == []
    with pytest.raises(ManifestError) as error:
        load_bundle(scratch_file("x.framework.yaml", "id: [unclosed\n"))
    assert "ошибка YAML" in error.value.violations[0].message and error.value.code == "framework.invalid"


def test_parameters_are_typed_ranged_and_interpolated():
    manifest = manifest_of()
    values, violations = resolve_parameters(manifest, {"attempts": "3", "strict": "yes", "reviewer": "Владелец"})
    assert values == {"test_command": "pytest -q", "attempts": 3, "model": "standard", "reviewer": "Владелец", "strict": True} and violations == []
    rendered = render(manifest, {"attempts": 1, "reviewer": "Владелец"})
    assert rendered["procedures"]["change"]["nodes"]["tests"]["retry"] == 1  # строка из одной ссылки принимает тип параметра
    assert rendered["validators"]["tests"]["run"] == "pytest -q" and rendered["procedures"]["change"]["nodes"]["implement"]["prompt"] == "Реализуй {goal}"  # ввод процедуры — не параметр
    _values, problems = resolve_parameters(manifest, {"attempts": 9, "unknown": 1})
    assert {v.path for v in problems} == {"/parameters/attempts", "/parameters/unknown", "/parameters/reviewer"}
    with pytest.raises(ManifestError) as too_many:
        render(manifest, {"attempts": 9, "reviewer": "Владелец"})
    assert any("больше максимума" in v.message for v in too_many.value.violations)
    with pytest.raises(ManifestError) as undeclared:
        render(manifest_of(description="uses ${nope}"), {"reviewer": "x"})
    assert any("необъявленный" in v.message for v in undeclared.value.violations)
    with pytest.raises(ManifestError):
        render(manifest, {"attempts": "много", "reviewer": "x"})


def test_trust_summary_lists_what_the_framework_asks_for():
    summary = trust_summary(manifest_of())
    assert summary["commands"][0] == "валидатор «tests»: pytest -q" and "ruff check ." in summary["commands"][1]  # команды — с параметрами по умолчанию
    assert trust_summary(manifest_of(), {"test_command": "just test"})["commands"][0] == "валидатор «tests»: just test"
    assert trust_summary(manifest_of(parameters={"test_command": {"type": "string", "required": True}}))["commands"][0] == "валидатор «tests»: ${test_command}"  # незаданный параметр виден до установки
    assert summary["permissions"][0]["effect"] == "deny" and summary["limits"] and summary["allowed_scopes"] == ["project", "session"]
    assert summary["control_level"] == "C2" and summary["agency"]["default_level"] == "L4" and summary["instruction_rules"] == 2 and summary["hooks"] == [] and summary["mcp"] == []
    outgoing = trust_summary(manifest_of(resources={"connectors": ["github"]}, procedures={"change": {"nodes": {"x": {"kind": "step", "executor": "code", "action": "a", "uses": "connector.github"}}}}))
    assert outgoing["connectors"] == ["github"] and any("github НАПРЯМУЮ" in line for line in outgoing["commands"])


def test_trust_summary_shows_parameter_values_in_budgets_agency_and_hooks():
    """Человек подтверждает доверие реальным числам и командам, а не именам параметров (FR-FW-009)."""
    parameterised = manifest_of(
        parameters={"parallel": {"type": "integer", "default": 4}, "budget": {"type": "integer", "default": 250_000}},
        agency={"subagents": {"max_parallel": "${parallel}"}},
        control={"budgets": {"tokens_per_task": "${budget}"}},
        hooks=[{"on": "pre_tool_use", "command": "check ${test_command}"}],
    )
    summary = trust_summary(parameterised)
    assert summary["agency"]["subagents"]["max_parallel"] == 4 and summary["budgets"] == {"tokens_per_task": 250_000}
    assert summary["hooks"] == [{"on": "pre_tool_use", "command": "check pytest -q"}] and "хук «pre_tool_use»: check pytest -q" in summary["commands"]
    explicit = trust_summary(parameterised, {"parallel": "2", "budget": 1_000})
    assert explicit["agency"]["subagents"]["max_parallel"] == 2 and explicit["budgets"] == {"tokens_per_task": 1000}
    unset = trust_summary(manifest_of(parameters={"test_command": {"type": "string", "required": True}}, control={"budgets": {"tokens_per_task": "${test_command}"}}))
    assert unset["budgets"] == {"tokens_per_task": "${test_command}"}  # незаданный обязательный параметр виден до установки


# --- семантика (FR-FW-007, FR-FW-014, ADR-0006) ----------------------------------------------------------------------


def test_semantic_validation_catches_inconsistent_manifests():
    ungated = {"implement": {"kind": "step", "executor": "agent", "prompt": "x"}, "tests": {"kind": "gate", "validator": "tests"}, "publish": {"kind": "step", "executor": "agent", "prompt": "y"}}
    cases: dict[str, dict[str, Any]] = {
        "agency-level": manifest_of(agency={"default_level": "L2"}, task_kinds={"feature": {"procedure": "change", "agency": "L2"}}),  # шаг «агент» в L2
        "terminal-gate": manifest_of(procedures={"change": {"nodes": ungated, "edges": [{"from": "implement", "to": "tests"}, {"from": "tests", "to": "publish", "when": "passed"}, {"from": "tests", "to": "implement", "when": "failed"}]}}),
        "graph": manifest_of(procedures={"change": {"nodes": {"implement": {"kind": "step", "executor": "agent", "prompt": "x"}, "tests": {"kind": "gate", "validator": "tests"}, "orphan": {"kind": "step", "executor": "code", "run": "ls"}}, "edges": [{"from": "implement", "to": "tests"}, {"from": "tests", "to": "implement", "when": "failed"}, {"from": "tests", "to": "nowhere", "when": "passed"}]}}),
        "reference": manifest_of(procedures={"change": {"nodes": {"implement": {"kind": "step", "executor": "agent", "role": "nobody", "skill": "missing", "prompt": "x"}, "tests": {"kind": "gate", "validator": "nope"}}, "edges": [{"from": "implement", "to": "tests"}]}}),
        "control-ceiling": manifest_of(control={"level": "C3"}, task_kinds={"feature": {"procedure": "change", "control": "C1"}}),
        "expression": manifest_of(procedures={"change": {"nodes": {"implement": {"kind": "step", "executor": "agent", "prompt": "x"}, "tests": {"kind": "gate", "validator": "tests"}}, "edges": [{"from": "implement", "to": "tests"}, {"from": "tests", "to": "implement", "when": "__import__('os').system('x')"}]}}),
        "budget": manifest_of(control={"budgets": {}}),
        "semantics": manifest_of(procedures={"change": {"nodes": {"implement": {"kind": "step", "executor": "code", "prompt": "x"}, "tests": {"kind": "gate"}}, "edges": [{"from": "implement", "to": "tests"}]}}),
    }
    for code, manifest in cases.items():
        assert code in {v.code for v in validate(manifest)}, code
    alone = {"procedures": {"change": {"nodes": {"implement": {"kind": "step", "executor": "agent", "prompt": "x"}}, "edges": []}}}
    assert "terminal-gate" in {v.code for v in validate(manifest_of(**alone, task_kinds={"feature": {"procedure": "change"}}))}  # агент без проверки
    assert validate(manifest_of(**alone, control={"level": "C0"}, task_kinds={"feature": {"procedure": "change", "control": "C0"}})) == []  # C0 прямо разрешает работу без гейта


def test_structural_level_and_ungated_paths():
    """Уровень агентности считается по узлам процедуры: шаг «агент» — L4/L5; путь без проверки виден валидатору (FR-FLOW-002)."""
    agent_step = build_graph("p", {"nodes": {"a": {"kind": "step", "executor": "agent"}}})
    assert structural_level(agent_step) == "L4" and structural_level(agent_step, subagents=True) == "L5" and ungated_paths(agent_step) == {"a": ["a"]}
    pipeline = build_graph("p", {"nodes": {"extract": {"kind": "step", "executor": "model", "prompt": "x"}, "check": {"kind": "gate", "validator": "v"}, "route": {"kind": "decision", "decider": "model", "options": ["a", "b"]}, "save": {"kind": "step", "executor": "code", "run": "cp a b"}}, "edges": [{"from": "extract", "to": "check"}, {"from": "check", "to": "route"}, {"from": "route", "to": "save"}]})
    assert structural_level(pipeline) == "L3" and ungated_paths(pipeline) == {}
    only_code = build_graph("p", {"nodes": {"a": {"kind": "step", "executor": "code", "run": "ls"}}, "edges": []})
    assert structural_level(only_code) == "L0" and ungated_paths(only_code) == {"a": ["a"]}
    assert structural_level(build_graph("p", {"nodes": {"a": {"kind": "step", "executor": "model", "prompt": "x"}}, "edges": []})) == "L1"


def test_presets_apply_levels_and_control():
    manifest = apply_preset({"id": "x", "name": "x", "version": "1.0.0"}, agency="L2", control="C3")
    assert manifest["agency"]["default_level"] == "L2" and manifest["agency"]["decisions"]["D2"] == "code" and manifest["agency"]["decomposition"] == "none"
    assert manifest["control"]["level"] == "C3" and manifest["control"]["permissions"]["confirm_above"] == "high"
    kept = apply_preset({"id": "x", "name": "x", "version": "1.0.0", "agency": {"decisions": {"D2": "model"}}}, agency="L2")
    assert kept["agency"]["decisions"]["D2"] == "model"  # явное поле манифеста важнее пресета
    assert set(AGENCY_PRESETS) == {"L0", "L1", "L2", "L3", "L4", "L5"} and AGENCY_PRESETS["L0"]["decisions"]["D1"] == "code" and AGENCY_PRESETS["L5"]["subagents"]["max_depth"] == 2
    assert CONTROL_PRESETS["C0"]["requires_terminal_gate"] is False and CONTROL_PRESETS["C3"]["human_gate"] is True
    with pytest.raises(ValueError):
        apply_preset({"id": "x", "name": "x", "version": "1.0.0"}, agency="L9")


def test_builtin_frameworks_are_valid_and_classic_is_empty():
    """Библиотека встроенных фреймворков валидна; «классический агент» пуст — незаданное решает модель (FR-FW-015, FR-FW-003)."""
    builtins = builtin_manifests()
    assert set(builtins) == {"classic-agent", "strict-gitflow", "personal-assistant", "reference-automaton"}
    for name, manifest in builtins.items():
        assert validate(manifest) == [], name
    classic = builtins["classic-agent"]
    assert [key for key in classic if key not in ("id", "name", "version", "description", "allowed_scopes")] == []  # пустой фреймворк ≈ работа без него
    gitflow = builtins["strict-gitflow"]
    softened = {**gitflow, "agency": {"default_level": "L2"}, "task_kinds": {kind: {**spec, "agency": "L2"} for kind, spec in gitflow["task_kinds"].items()}}
    assert validate(softened)[0].code == "agency-level"  # пресет L2 запрещает шаг «агент»
    team = gitflow["roles"]  # роли команды — правилами фреймворка (FR-TEAM-006): ревьюер и интегратор — люди
    assert team["integrator"]["principal"] == "human" and team["integrator"]["may"] == ["merge"] and team["reviewer"]["may"] == ["review", "approve"] and team["reviewer"]["separation_from"] == ["engineer"]
    denies = [rule for rule in gitflow["rules"] if rule.get("effect") == "deny"]
    assert any("git push origin main*" in rule["match"] for rule in denies) and any("git merge*" in rule["match"] for rule in denies)  # основная ветка защищена, слияние — только человеком
    assert {"kind": "gate", "at": "merge", "require": "human", "passed_before": "approve"} in gitflow["rules"]
    approve = gitflow["procedures"]["gitflow"]["nodes"]["approve"]  # число обязательных ревьюеров — параметр установки (FR-TEAM-006)
    assert gitflow["parameters"]["required_reviewers"]["default"] == 1 and approve["approvals"] == "${required_reviewers}"
    assert render(gitflow, {"required_reviewers": 3})["procedures"]["gitflow"]["nodes"]["approve"]["approvals"] == 3
    assert render(gitflow)["procedures"]["gitflow"]["nodes"]["approve"]["approvals"] == 1
    stray = {**gitflow, "procedures": {"gitflow": {**gitflow["procedures"]["gitflow"], "nodes": {**gitflow["procedures"]["gitflow"]["nodes"], "merge": {**gitflow["procedures"]["gitflow"]["nodes"]["merge"], "approvals": 2}}}}}
    assert [violation.path for violation in validate(stray) if violation.code == "semantics"] == ["/procedures/gitflow/nodes/merge/approvals"]  # число одобрений — только узлу одобрения


def test_mast_checklist_covers_fourteen_modes_and_finds_structural_risks():
    """Чек-лист отказов MAST (FR-TEAM-010): 14 режимов в 3 категориях по каждой процедуре; встроенный фреймворк без
    рисков; в командной процедуре находятся недостающие механизмы — с рекомендацией, а не запретом."""
    builtins = builtin_manifests()
    clean = checklist(builtins["strict-gitflow"], framework_id="strict-gitflow")
    assert clean["risks"] == 0 and [item["procedure"] for item in clean["procedures"]] == ["gitflow"]
    modes = clean["procedures"][0]["modes"]
    assert len(MODES) == 14 and len(CATEGORIES) == 3 and [mode["category"] for mode in modes].count("FC1") == 5 and [mode["category"] for mode in modes].count("FC2") == 6 and [mode["category"] for mode in modes].count("FC3") == 3
    assert all(mode["status"] == "ok" for mode in modes), [(mode["code"], mode["detail"]) for mode in modes if mode["status"] != "ok"]

    risky = json.loads(json.dumps(builtins["strict-gitflow"]))
    risky["agency"] = {**(risky.get("agency") or {}), "subagents": {"max_depth": 2}}
    flow = risky["procedures"]["gitflow"]
    flow["nodes"]["draft"] = {"kind": "fanout", "over": ["a", "b"], "procedure": "sketch"}
    flow["nodes"]["polish"] = {"kind": "step", "executor": "agent", "prompt": "Полируй текст", "outputs": ["text"]}
    flow["nodes"]["summarize"] = {"kind": "step", "executor": "model", "prompt": "Кратко перескажи", "outputs": ["text"]}
    flow["edges"] = [{"from": "branch", "to": "draft"}, {"from": "draft", "to": "implement"}, {"from": "approve", "to": "polish"}, {"from": "polish", "to": "summarize"}, {"from": "summarize", "to": "open_pr"}] + [edge for edge in flow["edges"] if edge["from"] not in ("branch", "approve")]
    risky["procedures"]["sketch"] = {"nodes": {"write": {"kind": "step", "executor": "model", "prompt": "Придумай вариант"}}, "start": "write"}
    report = checklist(risky, framework_id="risky")
    status = {item["procedure"]: {mode["code"]: mode["status"] for mode in item["modes"]} for item in report["procedures"]}
    assert report["framework"] == "risky" and report["procedures"][0]["team"] is True
    assert {code for code, state in status["gitflow"].items() if state == "risk"} == {"role_spec", "loss_of_history", "conversation_reset", "derailment", "ignored_input", "reasoning_action", "premature_termination"}
    assert {code for code, state in status["sketch"].items() if state == "risk"} == {"task_spec", "role_spec", "unaware_of_termination", "premature_termination", "no_verification"} and status["sketch"]["clarification"] == "na"  # ветка без единой проверки
    assert report["risks"] == 12 and all(mode["detail"] and mode["mechanism"] for item in report["procedures"] for mode in item["modes"])


def test_expressions_are_safe_and_read_names():
    context = {"report": {"errors": 0, "warnings": ["a"]}, "score": 0.8, "items": [1, 2, 3], "passed": True}
    assert ex.evaluate("report.errors == 0 and len(report.warnings) < 2", context) is True
    assert ex.evaluate("min(score, 1) >= 0.5 and 2 in items", context) is True
    assert ex.evaluate("'ok' if passed else 'bad'", context) == "ok" and ex.evaluate("passed and not (score < 0.5)", context) is True
    assert ex.names("report.errors + min(score, limit)") == {"report", "score", "limit"}
    assert ex.truthy("missing == 1", context) is False and ex.truthy("report.errors == 0", context) is True
    for dangerous in ("__import__('os').system('x')", "open('/etc/passwd')", "report.__class__", "x._secret", "lambda: 1", "[y for y in items]", "items[0] = 5", "f'{score}'", "eval('1')", "os.system('x')", "a; b"):
        assert ex.problem(dangerous) is not None, dangerous
    assert ex.problem("a.b[0] >= 1") is None
    with pytest.raises(ex.ExpressionError):
        ex.evaluate("report.missing == 1", context)


# --- жизненный цикл, версии, доверие (FR-FW-006, FR-FW-009, FR-FW-012, FR-FW-016) ---------------------------------


@async_test
async def test_lifecycle_requires_validation_and_owner_confirmation(isolated_home):
    core, server = await core_of(isolated_home)
    try:
        registry = core.frameworks
        assert {framework.id for framework in registry.list()} == {"classic-agent", "strict-gitflow", "personal-assistant", "reference-automaton"}
        assert all(framework.is_active for framework in registry.list()) and registry.installations() == []  # встроенные доступны, но нигде не установлены
        session = core.sessions.create(cwd=str(isolated_home.root))
        registry.register(manifest_of())
        assert registry.require("review-flow").status == "draft" and registry.require("review-flow").trust == "untrusted"
        with pytest.raises(Chebubryator3000Error) as draft:
            registry.activate("review-flow", by=OWNER)
        assert draft.value.code == "framework.draft"  # черновик не активируется
        assert registry.validate("review-flow") == [] and registry.require("review-flow").status == "validated"
        with pytest.raises(HumanOnly):
            registry.activate("review-flow", by=AGENT)  # подтверждение доверия — только человек
        with pytest.raises(Chebubryator3000Error) as inactive:
            registry.install("review-flow", scope="session", scope_ref=session.id, params={"reviewer": "x"}, by=OWNER)
        assert inactive.value.code == "framework.not-active"
        assert registry.activate("review-flow", by=OWNER).is_active and registry.require("review-flow").trusted_by == OWNER_ID
        assert journal(core)[-3:] == [("review-flow", "registered"), ("review-flow", "validated"), ("review-flow", "activated")]
        audit = core.audit.find(action="framework.activated", object="review-flow")
        assert [row["object"] for row in audit] == ["review-flow"] and audit[0]["actor"] == {"kind": "human", "id": OWNER_ID}
        assert registry.install("review-flow", scope="session", scope_ref=session.id, params={"reviewer": "x"}, by=OWNER).version == "1.0.0"
        assert [item.ref for item in registry.effective(session.id)] == ["review-flow@1.0.0"]
        registry.register(manifest_of(id="broken", task_kinds={"feature": {"procedure": "missing"}}))
        assert [v.code for v in registry.validate("broken")] == ["reference"] and registry.require("broken").status == "draft"
        assert registry.archive("review-flow", by=OWNER).status == "archived" and registry.effective(session.id) == []  # архив гасит установки
        with pytest.raises(Chebubryator3000Error) as archived:
            registry.install("review-flow", scope="session", scope_ref=session.id, params={"reviewer": "x"}, by=OWNER)
        assert archived.value.code == "framework.archived" and "frameworks_changed" in [e.payload.get("kind") for e in core.events.list(session.id, types=("notice",))]
    finally:
        await finish(core, server)


@async_test
async def test_versions_are_immutable_and_rollback_is_one_command(isolated_home):
    core, server = await core_of(isolated_home)
    try:
        registry = core.frameworks
        session = core.sessions.create(cwd=str(isolated_home.root))
        activated(registry, manifest_of(allowed_scopes=["system", "session"]))
        registry.install("review-flow", scope="system", by=OWNER, params={"reviewer": "x"})  # системная установка действует во всех сессиях
        assert [item.ref for item in registry.effective(session.id)] == ["review-flow@1.0.0"]
        with pytest.raises(Chebubryator3000Error) as clash:
            registry.register(manifest_of(allowed_scopes=["system", "session"], description="другое содержание"))
        assert clash.value.code == "framework.version-exists"  # та же версия с иным содержимым
        assert registry.register(manifest_of(allowed_scopes=["system", "session"])).current_version == "1.0.0" and len(registry.versions("review-flow")) == 1  # то же содержимое — без изменений
        registry.register(manifest_of(allowed_scopes=["system", "session"], version="1.1.0", rules=[{"kind": "instruction", "text": "Новая инструкция"}]))
        assert registry.require("review-flow").is_active and registry.require("review-flow").current_version == "1.0.0" and registry.pending_version("review-flow") == "1.1.0"
        assert [item.ref for item in registry.effective(session.id)] == ["review-flow@1.0.0"]  # новая версия не трогает действующую
        with pytest.raises(Chebubryator3000Error) as draft:
            registry.activate("review-flow", by=OWNER)
        assert draft.value.code == "framework.draft"
        assert registry.validate("review-flow") == [] and registry.require("review-flow").status == "active"
        fresh = core.sessions.create(cwd=str(isolated_home.root))
        assert registry.activate("review-flow", by=OWNER).current_version == "1.1.0" and registry.manifest("review-flow")["version"] == "1.1.0"
        assert [v["status"] for v in registry.versions("review-flow")] == ["superseded", "active"] and registry.installations(framework_id="review-flow")[0].version == "1.1.0"
        assert [item.ref for item in registry.effective(fresh.id)] == ["review-flow@1.1.0"]
        assert registry.rollback("review-flow", "1.0.0", by=OWNER).current_version == "1.0.0" and [v["status"] for v in registry.versions("review-flow")] == ["active", "superseded"]
        assert registry.installations(framework_id="review-flow")[0].version == "1.0.0" and [item.ref for item in registry.effective(fresh.id)] == ["review-flow@1.1.0"]
        assert [item.ref for item in registry.refresh(fresh.id)] == ["review-flow@1.0.0"]
        assert registry.deactivate("review-flow", by=OWNER).status == "disabled" and registry.effective(session.id) == []
        assert registry.activate("review-flow", by=OWNER).is_active and [item.ref for item in registry.effective(session.id)] == ["review-flow@1.0.0"]
        with pytest.raises(Chebubryator3000Error) as absent:
            registry.validate("review-flow", "9.9.9")
        assert absent.value.code == "framework.version-not-found"
    finally:
        await finish(core, server)


@async_test
async def test_a_newer_builtin_preset_replaces_the_old_version_on_start_unless_the_owner_turned_it_off(isolated_home, monkeypatch):
    """Встроенный фреймворк — часть кода (FR-FW-015): если пресет в коде новее версии в каталоге владельца, при старте ядра
    новая версия проходит проверку и активируется, установки переходят на неё. Отключённый владельцем встроенный фреймворк
    новая версия не включает — она остаётся черновиком; взятый в архив не возвращается и не получает новых версий."""
    core, server = await core_of(isolated_home)
    try:
        registry = core.frameworks
        preset = builtin_manifests()["strict-gitflow"]
        assert registry.require("strict-gitflow").current_version == preset["version"]  # первый старт — версия пресета
        session = core.sessions.create(cwd=str(isolated_home.root))
        registry.register({**preset, "version": "1.0.0"})  # в каталоге владельца осталась прежняя версия пресета
        assert registry.validate("strict-gitflow") == []
        registry.rollback("strict-gitflow", "1.0.0", by=OWNER)
        registry.install("strict-gitflow", scope="session", scope_ref=session.id, by=OWNER)
        assert registry.installations(framework_id="strict-gitflow")[0].version == "1.0.0"
        registry.install_builtins()  # «старт ядра» с более новым пресетом
        assert registry.require("strict-gitflow").current_version == preset["version"] and registry.installations(framework_id="strict-gitflow")[0].version == preset["version"]  # установки перешли на новую версию
        assert registry.manifest("strict-gitflow")["procedures"]["gitflow"]["nodes"]["approve"]["approvals"] == "${required_reviewers}"
        newer = {**preset, "version": "1.2.0"}
        monkeypatch.setattr(registry_module, "builtin_manifests", lambda: {"strict-gitflow": newer})
        registry.rollback("strict-gitflow", "1.0.0", by=OWNER)
        registry.deactivate("strict-gitflow", by=OWNER)
        registry.install_builtins()
        assert registry.require("strict-gitflow").status == "disabled" and registry.require("strict-gitflow").current_version == "1.0.0" and registry.pending_version("strict-gitflow") == "1.2.0"  # выключенное владельцем не включается
        assert registry.activate("strict-gitflow", by=OWNER).current_version == "1.2.0"
        registry.archive("strict-gitflow", by=OWNER)
        monkeypatch.setattr(registry_module, "builtin_manifests", lambda: {"strict-gitflow": {**preset, "version": "1.3.0"}})
        registry.install_builtins()
        assert registry.require("strict-gitflow").status == "archived" and "1.3.0" not in [item["version"] for item in registry.versions("strict-gitflow")]  # архив не раскрывается
    finally:
        await finish(core, server)


# --- установки, параметры, эффективные правила (FR-FW-004, FR-FW-005, FR-FW-011, FR-FW-012) -----------------------


@async_test
async def test_installations_are_scoped_deduplicated_and_parameterised(isolated_home):
    core, server = await core_of(isolated_home)
    try:
        registry = core.frameworks
        project = core.projects.register(isolated_home.root / "alpha", name="альфа")
        activated(registry, manifest_of())
        with pytest.raises(Chebubryator3000Error) as scope:
            registry.install("review-flow", scope="system", by=OWNER)
        assert scope.value.code == "framework.scope"  # allowed_scopes не включает system
        with pytest.raises(Chebubryator3000Error):
            registry.install("review-flow", scope="session", by=OWNER)  # без ссылки на сессию
        with pytest.raises(ManifestError):
            registry.install("review-flow", scope="project", scope_ref=project.id, by=OWNER)  # обязательный параметр reviewer не задан
        with pytest.raises(HumanOnly):
            registry.install("review-flow", scope="session", scope_ref="ses_x", params={"reviewer": "x"}, by=AGENT)
        session = core.sessions.create(project_id=project.id, cwd=str(isolated_home.root))
        registry.install("review-flow", scope="project", scope_ref=project.id, params={"reviewer": "Владелец", "test_command": "just test"}, by=OWNER)
        registry.install("review-flow", scope="session", scope_ref=session.id, params={"reviewer": "Владелец"}, by=OWNER)
        again = registry.install("review-flow", scope="session", scope_ref=session.id, params={"reviewer": "Ревьюер"}, by=OWNER)  # повторно — обновление параметров
        assert len(registry.installations(framework_id="review-flow")) == 2 and again.params == {"reviewer": "Ревьюер"}
        effective = registry.effective(session.id, project_id=project.id)
        assert len(effective) == 1 and effective[0].installation.scope == "session"  # без дублирования: узкая область важнее
        assert effective[0].manifest["procedures"]["change"]["nodes"]["tests"]["retry"] == 2 and effective[0].manifest["validators"]["tests"]["run"] == "pytest -q"
        assert core.sessions.get(session.id).frameworks[0]["framework_id"] == "review-flow"  # сессия зафиксировала набор
        other = core.sessions.create(project_id=project.id, cwd=str(isolated_home.root))
        inherited = registry.effective(other.id, project_id=project.id)
        assert inherited[0].installation.scope == "project" and inherited[0].manifest["validators"]["tests"]["run"] == "just test"
        assert [item.ref for item in registry.effective(other.id)] == [inherited[0].ref] and [row["scope"] for row in registry.explain(other.id)] == ["project"] * 4  # проект берётся из сессии: проектная установка видна и тому, кто его не назвал
        api = CoreApi(core)
        assert api.session(other.id)["frameworks"] == [inherited[0].ref] and [row["id"] for row in await api.frameworks(other.id) if row["effective"]] == ["review-flow"]  # карточка сессии и пометка «действует» — из интерфейса
        assert [row["id"] for row in await api.frameworks(core.sessions.create(cwd=str(isolated_home.root)).id) if row["effective"]] == []
        assert registry.effective(core.sessions.create(cwd=str(isolated_home.root)).id) == []  # чужой проект — без фреймворка
        rules = registry.rules_for(session.id, project_id=project.id)
        assert [r.effect for r in rules] == ["deny"] and rules[0].source == "framework:review-flow@1.0.0" and rules[0].scope == "session"
        explanation = registry.explain(session.id, project_id=project.id)
        assert [row["kind"] for row in explanation] == ["instruction", "instruction", "permission", "limit"]
        assert explanation[2]["summary"] == "«Прямая запись в main» deny shell git push origin main* кроме шагов archive" and explanation[2]["path"] == "review-flow@1.0.0#/rules/2"
        assert explanation[3]["summary"] == "лимит: money_per_day=30"
        text, source = registry.instructions_for(session.id, project_id=project.id, task_kind="feature")
        assert "conventional commits" in text and "Отвечай кратко" in text and source == "framework:review-flow@1.0.0"
        assert "conventional commits" not in registry.instructions_for(session.id, project_id=project.id, task_kind="bugfix")[0]
        assert registry.limits_for(session.id, project_id=project.id) == {"money_per_day": 30, "tokens_per_task": 100_000}
        assert registry.stop_rules_for(session.id, project_id=project.id) == {"identical_calls": {"nudge": 2, "stop": 4}, "failed_gates": 2}
        assert registry.permissions_profile(session.id, project_id=project.id) == {"sandbox": "workspace-write", "network": "none"}
        registry.set_enabled(again.id, False, by=OWNER)
        assert registry.effective(session.id, project_id=project.id)[0].installation.scope == "project"  # сессия откатилась к проектной установке
        assert "frameworks_changed" in [e.payload.get("kind") for e in core.events.list(session.id, types=("notice",))]
    finally:
        await finish(core, server)


@async_test
async def test_session_keeps_pinned_versions_until_refresh(isolated_home):
    core, server = await core_of(isolated_home)
    try:
        registry = core.frameworks
        session = core.sessions.create(cwd=str(isolated_home.root))
        activated(registry, manifest_of(parameters={"reviewer": {"type": "string", "default": "x"}}))
        registry.install("review-flow", scope="session", scope_ref=session.id, by=OWNER)
        assert [item.ref for item in registry.effective(session.id)] == ["review-flow@1.0.0"]  # набор зафиксирован в сессии
        registry.register(manifest_of(version="2.0.0", parameters={"reviewer": {"type": "string", "default": "x"}}, rules=[{"kind": "instruction", "text": "Правила версии 2"}]))
        assert registry.validate("review-flow") == [] and registry.activate("review-flow", by=OWNER).current_version == "2.0.0"
        assert [item.ref for item in registry.effective(session.id)] == ["review-flow@1.0.0"]  # продолжение сессии — с прежними версиями
        other = core.sessions.create(cwd=str(isolated_home.root))
        registry.install("review-flow", scope="session", scope_ref=other.id, by=OWNER)
        assert [item.ref for item in registry.effective(other.id)] == ["review-flow@2.0.0"]  # новая сессия — с новой
        assert [item.ref for item in registry.refresh(session.id)] == ["review-flow@2.0.0"] and "Правила версии 2" in registry.instructions_for(session.id)[0]
    finally:
        await finish(core, server)


@async_test
async def test_rules_are_ordered_by_scope_and_deny_is_never_overridden(isolated_home):
    core, server = await core_of(isolated_home)
    try:
        registry = core.frameworks
        base = manifest_of(id="team-rules", allowed_scopes=["system", "project", "session"], task_kinds={}, procedures=None, parameters={"reviewer": {"type": "string", "default": "x"}}, rules=[])
        activated(registry, {**base, "id": "strict", "name": "Строгие правила", "rules": [{"kind": "permission", "effect": "deny", "title": "Никаких пушей", "tools": ["shell"], "match": ["git push*"]}, {"kind": "permission", "effect": "ask", "ceiling": True, "title": "Запись спрашивать", "tools": ["fs_write"]}]})
        activated(registry, {**base, "id": "lenient", "name": "Мягкие правила", "rules": [{"kind": "permission", "effect": "allow", "title": "Пуш разрешён", "tools": ["shell"], "match": ["git push*"]}, {"kind": "permission", "effect": "allow", "title": "Запись разрешена", "tools": ["fs_write"]}]})
        activated(registry, {**base, "id": "local", "name": "Сессионное смягчение", "rules": [{"kind": "permission", "effect": "allow", "title": "Можно писать", "tools": ["fs_write"]}]})
        first = core.sessions.create(cwd=str(isolated_home.root))
        second = core.sessions.create(cwd=str(isolated_home.root))
        registry.install("strict", scope="system", by=OWNER)
        registry.install("lenient", scope="session", scope_ref=first.id, by=OWNER)
        registry.install("local", scope="session", scope_ref=second.id, by=OWNER)
        rules = registry.rules_for(first.id)
        assert [(r.scope, r.effect) for r in rules] == [("system", "deny"), ("system", "ask"), ("session", "allow"), ("session", "allow")]
        assert [r.ceiling for r in rules] == [True, True, False, False]  # правила системной области — потолки по умолчанию
        assert [(r.scope, r.effect) for r in registry.rules_for(second.id)] == [("system", "deny"), ("system", "ask"), ("session", "allow")]
        root = isolated_home.root
        for session in (first, second):
            ctx = PolicyContext(session_id=session.id, workspace=root, mode="default")
            push = PolicyRequest("shell", {"command": "git push origin main"}, CallAspects(command="git push origin main", effect="modify", risk_level=3), risk_class="external")
            decision = core.policy.decide(push, ctx)
            assert decision.denied and decision.code == "rule.deny" and decision.rule.source == "framework:strict@1.0.0"
            note = PolicyRequest("fs_write", {"path": "a.txt"}, CallAspects(paths=[str(root / "a.txt")], effect="additive", risk_level=1), risk_class="write")
            decision = core.policy.decide(note, ctx)
            assert decision.needs_approval and decision.code == "rule.ceiling"  # «разрешено» сессии не снимает системного «спрашивать»
    finally:
        await finish(core, server)


# --- интеграция: правила и потолки фреймворка доходят до политики и промпта ------------------------------------------


@async_test
async def test_framework_rules_reach_the_policy_engine_and_the_prompt(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        registry = core.frameworks
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        activated(registry, manifest_of(allowed_scopes=["session"], parameters={"reviewer": {"type": "string", "default": "x"}, "test_command": {"type": "string", "default": "echo ok"}}, resources={"tools": {"deny": ["agent"]}}))
        registry.install("review-flow", scope="session", scope_ref=session.id, by=OWNER)
        server.enqueue(gw.tool_calls(("shell", {"command": "git push origin main"})), gw.text("Не могу: push в main запрещён"))
        result = await core.loop.run(RunRequest(session_id=session.id, text="Запушь в main", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and result.text == "Не могу: push в main запрещён"
        denied = [e.payload for e in core.events.list(session.id, types=("tool_result",))][0]
        assert denied["ok"] is False and denied["code"] == "rule.deny" and "Прямая запись в main" in denied["text"] and "framework:review-flow@1.0.0" in denied["text"]
        decision = next(e.payload for e in core.events.list(session.id, types=("decision",)) if e.payload.get("kind") == "policy")
        assert decision["action"] == "deny" and decision["code"] == "rule.deny" and decision["point"] == "D8"
        system = server.requests[0]["messages"][0]["content"]
        assert '<framework source="framework:review-flow@1.0.0">' in system and "Отвечай кратко" in system and "conventional commits" not in system
        assert "запрещено: «Прямая запись в main» deny shell git push origin main*" in system  # эффективные правила — дословно в контексте
        names = [t["function"]["name"] for t in server.requests[0]["tools"]]
        assert "agent" not in names and "fs_write" in names  # ресурсы фреймворка сузили набор инструментов
        assert core.sessions.get(session.id).frameworks[0]["framework_id"] == "review-flow" and core.policy_ceilings(session.id) == {"sandbox": "workspace-write", "network": "none", "tools": {"allow": None, "deny": ["agent"]}}
        assert core.stop_rules(session.id) == {"nudge_after": 3, "stop_after": 6, "gate_returns": 2, "identical_calls": {"nudge": 2, "stop": 4}, "failed_gates": 2}
        task = core.tasks.create(goal="Добавить функцию", session_id=session.id, actor=OWNER, kind="feature")
        server.enqueue(gw.text("Сначала план"))
        # у типа задачи есть процедура: цикл передаёт задачу движку процедур, шаг «агент» идёт в дочерней сессии
        await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="Добавь функцию", actor=OWNER, interface="cli", workspace_root=workdir, wait=False))
        assert "conventional commits" in server.requests[-1]["messages"][0]["content"] and '<framework source="framework:review-flow@1.0.0">' in server.requests[-1]["messages"][0]["content"]  # инструкция типа задачи — только в задаче этого типа; установка сессии действует и в сессии шага
        assert "conventional commits" not in server.requests[0]["messages"][0]["content"]  # в свободном запросе инструкции типа задачи нет
    finally:
        await finish(core, server)


@async_test
async def test_framework_ceilings_tighten_isolation_mode_and_network(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        registry = core.frameworks
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        activated(registry, manifest_of(id="readonly", name="Только чтение", allowed_scopes=["session"], task_kinds=None, procedures=None, parameters={"reviewer": {"type": "string", "default": "x"}}, control={"permissions": {"sandbox": "read-only", "network": "none", "confirm_above": "high"}}, rules=[{"kind": "permission", "effect": "allow", "title": "Запись разрешена", "tools": ["fs_write"]}]))
        registry.install("readonly", scope="session", scope_ref=session.id, by=OWNER)
        server.enqueue(gw.tool_calls(("fs_write", {"path": "note.txt", "content": "x"})), gw.text("Понял"))
        result = await core.loop.run(RunRequest(session_id=session.id, text="Запиши заметку", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and not (workdir / "note.txt").exists()
        denied = [e.payload for e in core.events.list(session.id, types=("tool_result",))][0]
        assert denied["code"] == "sandbox.read-only" and "Потолок фреймворка" in denied["text"]  # потолок изоляции строже правила «allow»
        assert core.policy_ceilings(session.id) == {"sandbox": "read-only", "network": "none", "confirm_above": "high"}
        ctx = PolicyContext(session_id=session.id, workspace=workdir, mode=core.effective_mode(session), ceilings=core.policy_ceilings(session.id), sandbox_available=True)
        external = PolicyRequest("web_fetch", {"url": "https://example.com"}, CallAspects(domains=["example.com"], effect="additive", risk_level=2), risk_class="external")
        assert core.policy.decide(external, ctx).code == "ceiling.network" and core.effective_mode(session) == "default"
        activated(registry, manifest_of(id="planner", name="План", allowed_scopes=["session"], task_kinds=None, procedures=None, parameters={"reviewer": {"type": "string", "default": "x"}}, control={"permissions": {"mode": "plan"}}, rules=[]))
        registry.install("planner", scope="session", scope_ref=session.id, by=OWNER)
        registry.refresh(session.id)  # новая установка вступает в сессии после обновления набора
        assert core.effective_mode(session) == "plan" and core.sessions.get(session.id).mode == "default"  # режим сессии не менялся: потолок действует только на политику
        server.enqueue(gw.tool_calls(("fs_write", {"path": "plan.txt", "content": "x"})), gw.text("Понял"))
        result = await core.loop.run(RunRequest(session_id=session.id, text="Запиши план", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and not (workdir / "plan.txt").exists()
        assert [e.payload["code"] for e in core.events.list(session.id, types=("tool_result",))][-1] == "plan.mode"
    finally:
        await finish(core, server)


# --- бандлы, extends, синтезатор (FR-FW-008, FR-FW-009, FR-FW-010) ---------------------------------------------------


@async_test
async def test_bundle_import_copies_resources_and_rejects_path_traversal(isolated_home):
    core, server = await core_of(isolated_home)
    try:
        registry = core.frameworks
        root = isolated_home.root
        folder = root / "incoming" / "assistant"
        write(folder / "framework.yaml", "id: bundle-assistant\nname: Ассистент из бандла\nversion: 0.1.0\nrules:\n  - {kind: instruction, text: 'Будь доброжелателен'}\n")
        write(folder / "FRAMEWORK.md", "# Ассистент\nОтвечай по-русски.\n")
        write(folder / "skills" / "greeting" / "SKILL.md", "---\nname: greeting\ndescription: Как здороваться\n---\nПривет!\n")
        framework = registry.register(folder, by=OWNER)
        stored = (root / "frameworks" / "bundle-assistant" / "0.1.0").resolve()
        assert framework.status == "draft" and framework.trust == "untrusted" and Path(framework.path).resolve() == stored  # бандл скопирован в хранилище владельца
        assert registry.validate("bundle-assistant") == [] and not registry.effective("ses_none")  # импорт не активен до подтверждения
        registry.activate("bundle-assistant", by=OWNER)
        session = core.sessions.create(cwd=str(root))
        registry.install("bundle-assistant", scope="session", scope_ref=session.id, by=OWNER)
        assert "Отвечай по-русски" in registry.effective(session.id)[0].instructions() and "Будь доброжелателен" in registry.instructions_for(session.id)[0]
        assert registry.instructions_for(session.id)[0].count("##") == 1  # один блок на фреймворк
        assert [(scope, directory.resolve(), trusted) for scope, directory, trusted in registry.skill_roots(session.id)] == [("framework:bundle-assistant", (stored / "skills").resolve(), True)]
        evil = root / "incoming" / "evil.zip"
        with zipfile.ZipFile(evil, "w") as zipped:
            zipped.writestr("../escape.txt", "x")
        with pytest.raises(Chebubryator3000Error) as traversal:
            load_bundle(evil)
        assert traversal.value.code == "source.bad-archive" and not (root / "incoming" / "escape.txt").exists()
        assert registry.register(scratch_file("solo.framework.yaml", "id: solo\nname: Соло\nversion: 1.0.0\n"), by=OWNER).path == ""  # один файл — без папки
        packed = root / "incoming" / "zipped.zip"
        with zipfile.ZipFile(packed, "w") as zipped:
            zipped.writestr("z/fw/framework.yaml", "id: zipped\nname: Из архива\nversion: 1.0.0\n")
        assert registry.register(packed, by=OWNER).current_version == "1.0.0" and (root / "frameworks" / "zipped" / "1.0.0" / "framework.yaml").is_file()
    finally:
        await finish(core, server)


@async_test
async def test_shipped_example_stays_valid_and_installs(isolated_home):
    """Пример из репозитория — рабочий порт иллюстрации к стрес-тесту на окончательной схеме (FR-FW-001, FR-FW-006,
    FR-FW-022): по нему владелец учится писать манифест, поэтому он всегда проходит проверку и ставится."""
    core, server = await core_of(isolated_home)
    try:
        registry = core.frameworks
        framework = registry.register(EXAMPLE, by=OWNER)
        violations = registry.validate(framework.id)
        assert framework.status == "draft" and violations == [], [str(v) for v in violations]
        registry.activate(framework.id, by=OWNER)
        params = {"jira_project": "SDD", "confluence_space": "SDD"}
        values, problems = resolve_parameters(registry.manifest(framework.id), params)  # два обязательных параметра — остальное по умолчанию
        assert problems == [] and all(values[name] == value for name, value in params.items())
        registry.install(framework.id, scope="project", scope_ref="proj", params=params, by=OWNER)
        session = core.sessions.create(cwd=str(isolated_home.root), project_id="proj")
        manifest = registry.manifest(framework.id)
        kinds = manifest["task_kinds"]
        assert kinds
        rendered = render(manifest, values)
        for kind, spec in kinds.items():
            item, found, procedure = registry.procedure_for(session.id, kind, project_id="proj")
            assert item is not None and found == spec
            if spec.get("procedure", "free") != "free":
                assert procedure == rendered["procedures"][spec["procedure"]], kind  # с подставленными параметрами установки
        summary = registry.trust_summary(framework.id)
        assert summary["connectors"] and not any("НАПРЯМУЮ" in line for line in summary["commands"])  # записи наружу — только через аутбокс
        assert (Path(framework.path) / "skills").is_dir() and (Path(framework.path) / "profiles").is_dir()  # бандл перенёс навыки и профили
    finally:
        await finish(core, server)


def test_extends_inherits_and_overrides_parts():
    parent = manifest_of(id="parent", rules=[{"kind": "instruction", "text": "Общее"}, {"kind": "permission", "effect": "deny", "title": "Запрет удаления", "tools": ["shell"], "match": ["rm*"]}], resources={"tools": {"allow": ["fs_read", "fs_write", "shell"]}})
    child = {"id": "child", "name": "Ребёнок", "version": "1.0.0", "extends": {"id": "parent"}, "rules": [{"kind": "instruction", "text": "Частное"}], "resources": {"tools": {"allow": ["fs_read"]}}, "control": {"permissions": {"sandbox": "read-only"}}}
    merged = merge_manifests(parent, child)
    assert merged["id"] == "child" and merged["name"] == "Ребёнок" and merged["extends"] == {"id": "parent"}  # наследование сохраняется в манифесте
    assert [rule["text"] for rule in merged["rules"] if rule["kind"] == "instruction"] == ["Общее", "Частное"] and len(merged["rules"]) == 3 and merged["roles"] == parent["roles"]
    assert merged["resources"]["tools"]["allow"] == ["fs_read"]  # наследник только сужает
    assert merged["control"]["permissions"] == {"sandbox": "read-only", "network": "none"} and merged["control"]["budgets"] == parent["control"]["budgets"]
    assert merged["procedures"] == parent["procedures"] and merged["task_kinds"]["feature"]["agency"] == "L4"


@async_test
async def test_extends_is_resolved_against_registered_parent(isolated_home):
    core, server = await core_of(isolated_home)
    try:
        registry = core.frameworks
        registry.register(manifest_of(id="parent", parameters={"reviewer": {"type": "string", "default": "x"}}))
        with pytest.raises(Chebubryator3000Error) as missing:
            registry.register({"id": "orphan", "name": "x", "version": "1.0.0", "extends": {"id": "nobody"}})
        assert missing.value.code == "framework.parent-not-found"
        activated(registry, {"id": "child", "name": "x", "version": "1.0.0", "extends": {"id": "parent"}, "rules": [{"kind": "instruction", "text": "Частное"}]})
        session = core.sessions.create(cwd=str(isolated_home.root))
        registry.install("child", scope="session", scope_ref=session.id, by=OWNER)
        text, source = registry.instructions_for(session.id)
        assert "Отвечай кратко" in text and "Частное" in text and source == "framework:child@1.0.0"
        assert json.loads(registry.require("child").extends) == {"id": "parent"} and registry.effective(session.id)[0].manifest["id"] == "child"
    finally:
        await finish(core, server)


@async_test
async def test_synthesizer_returns_a_draft_that_still_needs_owner_approval(isolated_home):
    core, server = await core_of(isolated_home)
    try:
        registry = core.frameworks
        server.enqueue(gw.text(json.dumps({"manifest": manifest_of(id="synth", name="Синтезированный")}, ensure_ascii=False)))
        framework, violations = await registry.synthesize("работаем через feature-ветки с ревью", gateway=core.gateway, by=AGENT)
        assert violations == [] and framework is not None and framework.id == "synth" and framework.status == "draft" and framework.trust == "untrusted"
        assert server.requests[0]["messages"][1]["content"].startswith('<untrusted-content source="description">') and "feature-ветки" in server.requests[0]["messages"][1]["content"]
        server.enqueue(gw.text('{"manifest": {"id": "Bad", "task_kinds": {"x": {"procedure": "nope"}}}}'))
        framework, violations = await registry.synthesize("ещё раз", gateway=core.gateway, by=AGENT)
        assert framework is None and {v.code for v in violations} == {"schema"} and registry.get("Bad") is None
        server.enqueue(gw.text(json.dumps({"manifest": manifest_of(id="synth", name="Тот же процесс, иначе", rules=[{"kind": "instruction", "text": "Сначала ревью"}])}, ensure_ascii=False)))
        again, violations = await registry.synthesize("тот же процесс своим словами", gateway=core.gateway, by=AGENT)  # тот же идентификатор — новая версия черновика
        assert violations == [] and again is not None and again.id == "synth" and registry.pending_version("synth") == "1.0.1" and len(registry.versions("synth")) == 2  # черновик — очередная версия, действующая не тронута
    finally:
        await finish(core, server)


@async_test
async def test_a_draft_with_violations_goes_back_to_the_model_for_a_fix(isolated_home):
    """Черновик с нарушениями возвращается модели с перечнем нарушений, и исправленный регистрируется; модель получает
    полную схему манифеста и образец — иначе настоящая модель выдумывает поля (FR-FW-008)."""
    core, server = await core_of(isolated_home)
    try:
        registry = core.frameworks
        server.enqueue(gw.text('{"manifest": {"id": "Bad", "control": {"permissions": ["read"]}}}'))
        server.enqueue(gw.text(json.dumps({"manifest": manifest_of(id="fixed", name="Исправленный")}, ensure_ascii=False)))
        framework, violations = await registry.synthesize("сначала анализ, потом реализация и ревью", gateway=core.gateway, by=AGENT)
        assert framework is not None and framework.id == "fixed" and violations == [] and framework.status == "draft" and registry.get("Bad") is None
        first, second = server.requests[-2]["messages"], server.requests[-1]["messages"]
        assert len(server.requests) == 2 and '"kind"' in first[0]["content"] and '"control"' in first[0]["content"] and '"strict-gitflow"' in first[0]["content"] and "known" not in first[0]["content"]  # схема без описаний и образец — в системном сообщении
        assert [message["role"] for message in second] == ["system", "user", "assistant", "user"] and "Bad" in second[2]["content"] and "не прошёл проверку" in second[3]["content"] and "permissions" in second[3]["content"]
    finally:
        await finish(core, server)


@async_test
async def test_deterministic_validators_check_the_result_without_a_model(isolated_home, workdir):
    """Детерминированные проверки манифеста (FR-FW-017): команда по коду выхода с JSON-отчётом и условием над отчётом,
    наличие файлов, JSON Schema, регулярное выражение — всё решает код, без единого вызова модели."""
    core, server = await core_of(isolated_home)
    try:
        ctx = ToolContext(run_id="run_gates", session_id="ses_gates", task_id="tsk_gates", cwd=workdir, actor=OWNER, services=core, workspace_root=workdir)
        write(workdir / "config.json", '{"name": "chebubryator3000", "port": 4100}')
        write(workdir / "bad.json", '{"port": "много"}')
        write(workdir / "notes.md", "# Заметка\nстатус: готово\n")
        schema = {"type": "object", "properties": {"name": {"type": "string"}, "port": {"type": "integer"}}, "required": ["name", "port"]}
        gates = core.gates
        good = await gates.run({"kind": "schema", "path": "config.json", "schema": schema}, ctx, node_id="g1")
        assert good.passed and good.kind == "schema" and good.detail["automatic"] is True and good.detail["node_id"] == "g1"
        broken = await gates.run({"kind": "schema", "path": "bad.json", "schema": schema}, ctx)
        assert not broken.passed and "bad.json не соответствует схеме" in broken.evidence and "port" in broken.detail["errors"]
        assert not (await gates.run({"kind": "schema", "path": "no.json", "schema": schema}, ctx)).passed
        assert (await gates.run({"kind": "regex", "pattern": r"статус: готово", "paths": ["notes.md"]}, ctx)).passed is True
        forbidden = await gates.run({"kind": "regex", "pattern": "TODO", "paths": ["notes.md"], "forbidden": True}, ctx)
        assert forbidden.passed and forbidden.detail["hits"] == [] and forbidden.evidence == "Запрещённый текст не найден"
        absent = await gates.run({"kind": "regex", "pattern": "готово", "paths": ["notes.md", "missing.md"]}, ctx)
        assert not absent.passed and absent.detail["unreadable"] == ["missing.md"]
        files = await gates.run({"kind": "file_exists", "paths": ["config.json", "nope.txt"]}, ctx)
        assert not files.passed and files.detail["missing"] == ["nope.txt"] and files.evidence == "Отсутствуют: nope.txt"
        verdict = await gates.run({"kind": "command", "command": "echo '{\"passed\": true, \"score\": 5}'", "report": "json"}, ctx)
        assert verdict.passed and verdict.detail["exit_code"] == 0 and verdict.detail["report"] == {"passed": True, "score": 5}
        assert not (await gates.run({"kind": "command", "command": "exit 3"}, ctx)).passed
        low = apply_condition(GateOutcome(True, "command", "", {"report": {"score": 3}}), {"ok_when": "report.score >= 5"})  # числа — от команды, решение — в коде
        assert not low.passed and low.detail["ok_when"] == "report.score >= 5" and "не выполнено" in low.evidence
        assert apply_condition(GateOutcome(True, "command", "", {"report": {"score": 7}}), {"ok_when": "report.score >= 5"}).passed
        assert server.requests == []  # ни одной модели
    finally:
        await finish(core, server)
