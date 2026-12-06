"""Валидация манифеста: схема + семантика (FR-FW-007, ADR-0006).

Семантика: ссылки на роли, навыки, валидаторы, решатели, схемы и процедуры существуют; у каждого типа задачи есть
терминальный гейт, если только явно не разрешён уровень контроля C0; граф без тупиков и недостижимых узлов; заявленный
уровень агентности согласован с узлами (в L ≤ 3 нет шага «агент»); уровень контроля типа задачи не ослабляет рамки
фреймворка; выражения разбираются и читают только объявленные поля выходов (ADR-0018); узлы с ``deterministic: true``
не зовут модель; роль имеет право на назначенный ей шаг; для агентных шагов заданы бюджеты; режим декомпозиции
«модель» объявлен только там, где есть шаг «агент», — оркестратор работает внутри него (FR-FLOW-006).
"""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.frameworks import expressions
from chebubryator3000.core.frameworks.graph import AGENT, CODE, DECISION, FANOUT, GATE, HITL, HUMAN, JOIN, MODEL, STEP, Graph, build_graph, level_rank, structural_level, subagents_allowed, terminal_checks, ungated_paths, ungrounded_sinks
from chebubryator3000.core.frameworks.manifest import CONTROL_LEVELS, FREE_PROCEDURE, Violation, references, validate_schema
from chebubryator3000.core.frameworks.presets import AGENCY_PRESETS
from chebubryator3000.core.procedures.actions import KNOWN_ACTIONS

EDGE_WORDS: frozenset[str] = frozenset({"passed", "failed", "approved", "rejected", "review", "timeout", "done", "always", "pass", "fail", "answered"})
STANDARD_OUTPUTS: frozenset[str] = frozenset({"verdict", "passed", "evidence", "report", "attempt", "ok", "error"})
NODE_FIELDS: dict[str, set[str]] = {
    STEP: {"executor"},
    GATE: set(),
    DECISION: set(),
    FANOUT: {"over", "procedure"},
    JOIN: set(),
    HITL: {"request"},
}


def validate(manifest: dict[str, Any], *, known_skills: set[str] | None = None, known_profiles: set[str] | None = None) -> list[Violation]:
    """Полная проверка манифеста: сначала схема (дальше имеет смысл только корректный документ), затем семантика."""
    violations = validate_schema(manifest)
    if violations:
        return violations
    try:
        return validate_semantics(manifest, known_skills=known_skills, known_profiles=known_profiles)
    except (TypeError, KeyError, AttributeError, ValueError) as exc:  # noqa: BLE001 - любая ошибка разбора = нарушение
        return [Violation("/", f"манифест не удалось разобрать: {type(exc).__name__}: {exc}", "semantics")]


def validate_semantics(manifest: dict[str, Any], *, known_skills: set[str] | None = None, known_profiles: set[str] | None = None) -> list[Violation]:
    violations: list[Violation] = []
    roles: dict[str, Any] = manifest.get("roles") or {}
    procedures: dict[str, Any] = manifest.get("procedures") or {}
    validators: dict[str, Any] = manifest.get("validators") or {}
    deciders: dict[str, Any] = manifest.get("deciders") or {}
    schemas: dict[str, Any] = manifest.get("schemas") or {}
    resources: dict[str, Any] = manifest.get("resources") or {}
    agency: dict[str, Any] = manifest.get("agency") or {}
    control: dict[str, Any] = manifest.get("control") or {}
    task_kinds: dict[str, Any] = manifest.get("task_kinds") or {}
    declared_parameters = set(manifest.get("parameters") or {})
    skills_available = set(resources.get("skills") or []) | (known_skills or set())
    profiles_available = set(resources.get("profiles") or []) | (known_profiles or set())

    def add(path: str, message: str, code: str = "reference") -> None:
        violations.append(Violation(path, message, code))

    # --- параметры ----------------------------------------------------------------------------------------------
    for name in sorted(references(manifest) - declared_parameters):
        add("", f"ссылка на необъявленный параметр «${" + name + "}»", "parameter")

    # --- роли ----------------------------------------------------------------------------------------------------
    for role_name, role in roles.items():
        for other in role.get("separation_from") or []:
            if other not in roles:
                add(f"/roles/{role_name}/separation_from", f"роль «{other}» не определена")
        if role.get("profile") and role["profile"] not in profiles_available:
            add(f"/roles/{role_name}/profile", f"профиль агента «{role['profile']}» не входит в ресурсы фреймворка")

    # --- решатели и валидаторы ------------------------------------------------------------------------------------
    for name, decider in deciders.items():
        schema = decider.get("output_schema")
        if isinstance(schema, str) and schema not in schemas:
            add(f"/deciders/{name}/output_schema", f"схема «{schema}» не объявлена в «schemas»")
        for key, expression in (decider.get("thresholds") or {}).items():
            if expression != "otherwise" and (problem := expressions.problem(str(expression))):
                add(f"/deciders/{name}/thresholds/{key}", f"выражение «{expression}»: {problem}", "expression")
    for name, validator in validators.items():
        kind = validator.get("type")
        required = {"command": ("run",), "lint": ("run",), "file_exists": ("paths",), "schema": ("path",), "regex": ("pattern", "paths"), "exists": ("paths",), "checklist": ("items",), "action": ("action",)}.get(str(kind), ())
        for field in required:
            if field == "paths" and validator.get("path"):
                continue
            if not validator.get(field):
                add(f"/validators/{name}", f"валидатор «{name}» ({kind}) без «{field}»", "semantics")

    # --- процедуры ------------------------------------------------------------------------------------------------
    graphs: dict[str, Graph] = {}
    for proc_name, procedure in procedures.items():
        base = f"/procedures/{proc_name}"
        if not procedure.get("nodes"):
            add(base, "в процедуре нет узлов", "graph")
            continue
        graph = build_graph(proc_name, procedure)
        graphs[proc_name] = graph
        if graph.start not in graph.nodes:
            add(f"{base}/start", f"начальный узел «{graph.start}» не существует", "graph")
            continue
        for name in graph.inputs:
            if name in graph.nodes:
                add(f"{base}/inputs", f"ввод «{name}» совпадает с именем узла: выражения не различат их", "semantics")
        _validate_graph(graph, base, add, roles=roles, skills=skills_available, profiles=profiles_available, validators=validators, deciders=deciders, schemas=schemas, procedures=procedures, connectors=set(resources.get("connectors") or []))

    # --- типы задач: процедура, роли, уровни --------------------------------------------------------------------
    default_level = agency.get("default_level")
    framework_control = control.get("level")
    budgets = control.get("budgets") or {}
    for kind, spec in task_kinds.items():
        base = f"/task_kinds/{kind}"
        proc_name = str(spec.get("procedure") or FREE_PROCEDURE)
        if proc_name != FREE_PROCEDURE:
            if proc_name not in graphs:
                if proc_name not in procedures:
                    add(f"{base}/procedure", f"процедура «{proc_name}» не определена")
                continue
            graph = graphs[proc_name]
            for step, role_name in (spec.get("assign") or {}).items():
                if role_name not in roles:
                    add(f"{base}/assign/{step}", f"роль «{role_name}» не определена")
                elif step not in graph.nodes:
                    add(f"{base}/assign/{step}", f"шага «{step}» нет в процедуре «{proc_name}»")
                elif problem := _assignment_problem(roles[role_name], step):
                    add(f"{base}/assign/{step}", problem, "assignment")
            level = spec.get("agency") or default_level
            structural = structural_level(graph, subagents=subagents_allowed(manifest))
            if level is not None and level_rank(structural) > level_rank(str(level)):
                add(f"{base}/agency", f"заявлен уровень {level}, а процедура «{proc_name}» требует {structural}: " + _level_reason(structural), "agency-level")
            if decomposition_of(spec, agency, default_level) == "model" and AGENT not in {str(node.get("executor") or CODE) for node in graph.nodes.values() if node.get("kind", STEP) == STEP}:
                add(f"{base}/decomposition", "режим декомпозиции «модель» требует шаг «агент»: оркестратор — модель внутри агентного шага", "decomposition")
            control_level = spec.get("control")
            if control_level and framework_control and CONTROL_LEVELS.index(str(control_level)) < CONTROL_LEVELS.index(str(framework_control)):
                add(f"{base}/control", f"уровень контроля {control_level} ослабляет рамку фреймворка ({framework_control}): потолки только ужесточаются", "control-ceiling")
            ungated = ungated_paths(graph)
            if ungated and str(control_level or framework_control or "C1") != "C0":
                detail = "; ".join(f"от «{seed}» до «{', '.join(sinks)}»" for seed, sinks in ungated.items())
                add(f"{base}/procedure", "нет терминального гейта — путь без проверки: " + detail + " (уровень контроля не C0)", "terminal-gate")
            if str(control_level or framework_control or "C1") != "C0" and not terminal_checks(graph):
                add(f"{base}/procedure", "нет узла, решающего задачу: после каждой проверки по пути успеха встречается ещё одна — отметьте терминальный гейт «terminal: true» или замкните цикл возврата", "terminal-gate")
            if AGENT in {str(node.get("executor") or CODE) for node in graph.nodes.values() if node.get("kind", STEP) == STEP} and not budgets:
                add(f"{base}/agency", "для агентных шагей не заданы бюджеты (control.budgets)", "budget")
    # --- правила и хуки ------------------------------------------------------------------------------------------
    for index, rule in enumerate(manifest.get("rules") or []):
        base = f"/rules/{index}"
        if rule.get("kind") == "gate" and rule.get("at") and task_kinds:
            if not any(rule["at"] in graph.nodes for graph in graphs.values()):
                add(f"{base}/at", f"узла «{rule['at']}» нет ни в одной процедуре")
        if rule.get("kind") == "instruction" and rule.get("scope") == "task_kind":
            for kind in rule.get("for") or []:
                if kind not in task_kinds:
                    add(f"{base}/for", f"тип задачи «{kind}» не определён")
    for index, hook in enumerate(manifest.get("hooks") or []):
        outbox = hook.get("outbox") or {}
        if outbox and outbox.get("connector") and outbox["connector"] not in set(resources.get("connectors") or []):
            add(f"/hooks/{index}/outbox/connector", f"коннектор «{outbox['connector']}» не объявлен в ресурсах")
    return sorted(violations, key=lambda v: (v.path, v.code))


def decomposition_of(spec: dict[str, Any], agency: dict[str, Any], default_level: Any) -> str | None:
    """Действующий режим декомпозиции типа задачи: поле типа задачи → поле фреймворка → пресет уровня (FR-FLOW-006)."""
    return spec.get("decomposition") or agency.get("decomposition") or (AGENCY_PRESETS.get(str(default_level)) or {}).get("decomposition")


def _assignment_problem(role: dict[str, Any], step: str) -> str | None:
    """Роль назначена на шаг, на который у неё нет права (FR-ROLE-005): ядро отклонило бы назначение при исполнении."""
    allowed = role.get("steps") or role.get("step_rights") or role.get("may") or []
    if allowed and "*" not in allowed and step not in allowed:
        return f"роль не имеет права на шаг «{step}» (may/steps: {', '.join(map(str, allowed))})"
    return None


def _deterministic_problems(graph: Graph, node_id: str, procedures: dict[str, Any]) -> list[str]:
    """Узел с ``deterministic: true`` не должен звать модель — ни напрямую, ни через решателя (ADR-0018)."""
    node = graph.node(node_id)
    if not node.get("deterministic"):
        return []
    kind = graph.kind(node_id)
    decider = str(node.get("decider") or "")
    if kind == STEP and node.get("executor") in (AGENT, MODEL):
        return ["узел объявлен детерминированным, а исполнитель зовёт модель"]
    if decider and decider != "code":
        return ["узел объявлен детерминированным, но решатель — модель"]
    if kind == FANOUT:
        nested = (procedures.get(str(node.get("procedure"))) or {}).get("nodes") or {}
        noisy = [nested_id for nested_id, nested_node in nested.items() if nested_node.get("executor") in (AGENT, MODEL) or (nested_node.get("decider") or "code") != "code"]
        if noisy:
            return [f"подпроцедура «{node.get('procedure')}» зовёт модель в узлах: {', '.join(noisy)}"]
    return []


def is_deterministic(manifest: dict[str, Any]) -> bool:
    """Все ли процедуры фреймворка обходятся без модели — исполнение с нулём вызовов модели (ADR-0018)."""
    for procedure in (manifest.get("procedures") or {}).values():
        for node in (procedure.get("nodes") or {}).values():
            if node.get("executor") in (AGENT, MODEL) or (node.get("decider") or "code") != "code":
                return False
    return True


def _level_reason(level: str) -> str:
    return {
        "L5": "шаг «агент» с правом порождать субагентов",
        "L4": "есть шаг «агент»",
        "L3": "есть узел «решение» с решателем-моделью",
        "L2": "несколько шагов, включая шаг «модель»",
        "L1": "один шаг «модель»",
        "L0": "",
    }.get(level, "")


def _validate_graph(graph: Graph, base: str, add: Any, *, roles: dict[str, Any], skills: set[str], profiles: set[str], validators: dict[str, Any], deciders: dict[str, Any], schemas: dict[str, Any], procedures: dict[str, Any], connectors: set[str]) -> None:
    for node_id, node in graph.nodes.items():
        here = f"{base}/nodes/{node_id}"
        kind = graph.kind(node_id)
        if node.get("action") and node["action"] not in KNOWN_ACTIONS:
            add(f"{here}/action", f"действие «{node['action']}» неизвестно ядру (известны: {', '.join(KNOWN_ACTIONS)})", "reference")
        if kind == STEP and node.get("role") and node["role"] in roles and (problem := _assignment_problem(roles[node["role"]], node_id)):
            add(f"{here}/role", problem, "assignment")
        for problem in _deterministic_problems(graph, node_id, procedures):
            add(here, problem, "deterministic")
        if kind == FANOUT and node.get("candidates") is not None and node.get("over"):
            add(f"{here}/candidates", "кандидаты задаются числом, без «over»: N прогонов одной ветки", "semantics")
        if kind == DECISION and node.get("decider") in deciders and node.get("options"):
            targets = {str(edge.get("to")) for edge in graph.outgoing(node_id)}
            unknown = [option for option in node["options"] if option not in targets]
            if unknown:
                add(f"{here}/options", f"варианты не ведут в существующие рёбра: {', '.join(map(str, unknown))}", "reference")
        for field in NODE_FIELDS[kind]:
            if not node.get(field) and not (kind == FANOUT and field == "over" and node.get("candidates") is not None):
                add(here, f"узел «{node_id}» ({kind}) без «{field}»", "semantics")
        if node.get("role") and node["role"] not in roles:
            add(f"{here}/role", f"роль «{node['role']}» не определена")
        elif node.get("role") and kind == STEP:
            principal = str(roles[node["role"]].get("principal") or "any")
            executor = str(node.get("executor") or CODE)
            if principal != "any" and principal != executor:
                add(f"{here}/role", f"роль «{node['role']}» допускает субъектов вида «{principal}», а шаг исполняет «{executor}»")
        if node.get("skill") and node["skill"] not in skills:
            add(f"{here}/skill", f"навык «{node['skill']}» не входит в ресурсы фреймворка")
        if node.get("profile") and node["profile"] not in profiles:
            add(f"{here}/profile", f"профиль «{node['profile']}» не входит в ресурсы фреймворка")
        if kind == STEP and node.get("executor") == CODE and not (node.get("run") or node.get("action")):
            add(here, "шаг «код» без «run» или «action»", "semantics")
        if kind == STEP and node.get("executor") == MODEL and not (node.get("prompt") or node.get("action")):
            add(here, "шаг «модель» без «prompt»", "semantics")
        if kind == STEP and node.get("executor") == HUMAN and not (node.get("action") or node.get("prompt")):
            add(here, "шаг «человек» без задания («action» или «prompt»)", "semantics")
        if node.get("output_schema") is not None and isinstance(node["output_schema"], str) and node["output_schema"] not in schemas:
            add(f"{here}/output_schema", f"схема «{node['output_schema']}» не объявлена в «schemas»")
        if kind in (GATE, HITL):
            for field in ("validator", "decider", "checklist"):
                name = node.get(field)
                if not name:
                    continue
                pool = validators if field != "decider" else deciders
                if name not in pool:
                    add(f"{here}/{field}", f"«{name}» не определён")
                elif field == "validator" and kind == GATE and validators[name].get("type") == "checklist":
                    add(f"{here}/validator", f"чек-лист «{name}» — для узла hitl, а не gate")
                elif field == "checklist" and validators[name].get("type") != "checklist":
                    add(f"{here}/checklist", f"«{name}» — не чек-лист")
        if kind == GATE and not (node.get("validator") or node.get("decider")):
            add(here, "гейт без валидатора или решателя", "semantics")
        if kind == GATE and not node.get("validator") and deciders.get(str(node.get("decider") or ""), {}).get("mode") == "shadow":
            add(here, "гейт держится только на решателе в shadow-режиме: он не решает ничего, гейт всегда падает закрыто — добавьте валидатор", "semantics")
            if kind == HITL and node.get("request") == "checklist" and not node.get("checklist"):
                add(here, "HITL-чек-лист без «checklist»", "semantics")
        if kind == GATE and node.get("decider") and not (node.get("band_to") or node.get("retry_to")):
            add(here, "гейт с решателем-моделью должен указывать «band_to» (полоса неуверенности → человек)", "semantics")
        if node.get("approvals") is not None and not (kind == HITL and node.get("request") in ("approval", "review")):
            add(f"{here}/approvals", "«approvals» (число одобрений разных людей) задаётся узлу hitl с запросом approval или review", "semantics")
        for field in ("retry_to", "band_to"):
            if node.get(field) and node[field] not in graph.nodes:
                add(f"{here}/{field}", f"узла «{node[field]}» не существует")
        if kind == FANOUT:
            if node.get("procedure") not in procedures:
                add(f"{here}/procedure", f"подпроцедура «{node.get('procedure')}» не определена")
            if node.get("over") and expressions.problem(str(node.get("over"))):
                add(f"{here}/over", f"выражение «{node.get('over')}» не разбирается", "expression")
        if node.get("uses", "").startswith("connector.") and node["uses"][len("connector.") :] not in connectors:
            add(f"{here}/uses", f"коннектор «{node['uses']}» не объявлен в ресурсах")
        action = str(node.get("action") or "")
        via_connector = bool(action) and action.split(".", 1)[0] in connectors and node.get("executor", CODE) == CODE
        if via_connector and node.get("via") != "outbox":
            add(f"{here}/via", f"шаг с действием коннектора «{action}» пишет наружу только через аутбокс: укажите via: outbox", "semantics")
        if node.get("task_of"):
            if not node.get("over") or node.get("candidates") is not None:
                add(f"{here}/task_of", "«task_of» задаётся у разветвления по списку (over): элемент → задача ядра", "semantics")
            if expressions.problem(str(node.get("task_of"))):
                add(f"{here}/task_of", f"выражение «{node.get('task_of')}» не разбирается", "expression")
        if (node.get("gate") or node.get("key")) and not via_connector:
            add(f"{here}/gate", "«gate» и «key» задаются у шага «код» с действием объявленного коннектора (например jira.create_issue)", "semantics")
    seen_edges: set[tuple[str, str, str]] = set()
    for index, edge in enumerate(graph.edges):
        here = f"{base}/edges/{index}"
        if edge.get("from") not in graph.nodes:
            add(f"{here}/from", f"узла «{edge.get('from')}» не существует", "graph")
        if edge.get("to") not in graph.nodes:
            add(f"{here}/to", f"узла «{edge.get('to')}» не существует", "graph")
        when = str(edge.get("when") or "")
        if when and when not in EDGE_WORDS:
            if problem := expressions.problem(when):
                add(f"{here}/when", f"выражение «{when}»: {problem}", "expression")
            for path in expressions.references(when):
                root = path[0]
                if root not in graph.inputs and root not in graph.nodes and root not in ("task", "index"):
                    add(f"{here}/when", f"условие читает «{'.'.join(path)}», а «{root}» — не ввод процедуры и не узел", "expression")
                elif len(path) > 1 and root in graph.nodes:
                    declared = graph.node(root).get("outputs")
                    keys = {*(declared if isinstance(declared, dict) else map(str, declared or [])), *STANDARD_OUTPUTS} if declared else set()
                    if keys and path[1] not in keys:
                        add(f"{here}/when", f"узел «{root}» не объявляет выход «{path[1]}» (outputs)", "expression")
        signature = (str(edge.get("from")), str(edge.get("to")), when)
        if signature in seen_edges:
            add(here, "ребро повторяется", "graph")
        seen_edges.add(signature)
    if all(str(e.get("from")) in graph.nodes and str(e.get("to")) in graph.nodes for e in graph.edges):
        orphans = ungrounded_sinks(graph)
        if orphans:
            add(f"{base}/nodes", "недостижимые узлы: " + ", ".join(orphans), "graph")
        for sink in graph.sinks():
            if graph.kind(sink) in (DECISION, FANOUT, JOIN):
                add(f"{base}/nodes/{sink}", f"узел «{sink}» ({graph.kind(sink)}) не имеет исходящих рёбер", "graph")
        if len(graph.nodes) > 1 and not graph.edges:
            add(f"{base}/edges", "в процедуре несколько узлов, но нет рёбер", "graph")


__all__ = ["EDGE_WORDS", "is_deterministic", "validate", "validate_semantics"]
