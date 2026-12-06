"""Чек-лист отказов мультиагентных систем (FR-TEAM-010): таксономия MAST — 14 режимов отказа в 3 категориях — как
детерминированная проверка процедуры при проектировании ([06 § 3](docs/reasoning/06-sources-verification.md)).

По графу процедуры видно, есть ли механизм, закрывающий каждый режим; чего нет — статус «risk» с рекомендацией. Это
предупреждения, а не ошибки валидации: командную процедуру с рисками установить можно — решение за владельцем.
Проверка структурная: она находит отсутствие механизма, а не предсказывает отказ конкретной модели.
"""

from __future__ import annotations

import re
from typing import Any

from chebubryator3000.core.frameworks.graph import AGENT, FANOUT, GATE, HITL, JOIN, MODEL, STEP, Graph, build_graph, reachable, subagents_allowed, terminal_checks, ungated_paths

CATEGORIES: dict[str, str] = {"FC1": "System Design Issues", "FC2": "Inter-Agent Misalignment", "FC3": "Task Verification"}
# категория, код, режим (MAST), механизм, который его закрывает
MODES: tuple[tuple[str, str, str, str], ...] = (
    ("FC1", "task_spec", "disobey task specification", "задание шага (prompt или skill) и контракт выхода"),
    ("FC1", "role_spec", "disobey role specification", "роль или профиль у шага «агент»/«модель» (ADR-0008)"),
    ("FC1", "step_repetition", "step repetition", "повторы — только через гейт с retry_to и лимитом retry"),
    ("FC1", "loss_of_history", "loss of history", "join после разветвления: результаты веток возвращаются в контекст (ADR-0019)"),
    ("FC1", "unaware_of_termination", "unaware of termination", "гейт или HITL на пути процедуры — условие остановки (FR-CORE-004)"),
    ("FC2", "conversation_reset", "conversation reset", "ввод ветки (inputs): подпроцедура получает данные родителя"),
    ("FC2", "clarification", "fail to ask for clarification", "HITL-узел или право на ask_user в профиле шага"),
    ("FC2", "derailment", "task derailment", "профиль шага «агент» — потолок инструментов и агентности"),
    ("FC2", "withholding", "information withholding", "объявленный выход шага (outputs или output_schema)"),
    ("FC2", "ignored_input", "ignored input", "шаг ссылается на ввод процедуры или на результаты предыдущих узлов"),
    ("FC2", "reasoning_action", "reasoning-action mismatch", "проверка кодом сразу после шага, способного действовать"),
    ("FC3", "premature_termination", "premature termination", "ни один результат не доходит до конца пути без проверки (I-03)"),
    ("FC3", "no_verification", "no / incomplete verification", "гейт с детерминированным валидатором (ADR-0018)"),
    ("FC3", "incorrect_verification", "incorrect verification", "решатель-модель — вместе с валидатором или с полосой неуверенности (ADR-0010)"),
)
REFERENCE = re.compile(r"\{\{?\s*([A-Za-z_][\w]*)")
DETERMINISTIC_VALIDATORS = frozenset({"command", "lint", "file_exists", "schema", "regex", "exists", "action"})


def _free(graph: Graph) -> dict[str, dict[str, Any]]:
    """Шаги, которые решают сами: «агент» и «модель»."""
    return {node_id: node for node_id, node in graph.nodes.items() if graph.kind(node_id) == STEP and str(node.get("executor") or "") in (AGENT, MODEL)}


def _successors(graph: Graph, node_id: str) -> list[str]:
    return [str(edge.get("to")) for edge in graph.outgoing(node_id) if str(edge.get("to")) in graph.nodes]


def _checks(graph: Graph, node_id: str) -> bool:
    return graph.kind(node_id) in (GATE, HITL)


def _gated_after(graph: Graph, node_id: str) -> bool:
    """Сразу за шагом или через один узел — проверка (до следующего самостоятельного шага)."""
    near = _successors(graph, node_id)
    return bool(near) and all(_checks(graph, n) or any(_checks(graph, m) for m in _successors(graph, n)) for n in near)


def _cycles(graph: Graph) -> list[str]:
    """Циклы графа (по обратным рёбрам): «a → b → a»."""
    found: list[str] = []
    state: dict[str, int] = {}

    def visit(current: str, path: list[str]) -> None:
        state[current] = 1
        for target in _successors(graph, current):
            if state.get(target) == 1:
                found.append(" → ".join([*path[path.index(target) :], target]))
            elif target not in state:
                visit(target, [*path, target])
        state[current] = 2

    if graph.start in graph.nodes:
        visit(graph.start, [graph.start])
    return found


def _references(node: dict[str, Any]) -> set[str]:
    return set(REFERENCE.findall(" ".join(str(node.get(key) or "") for key in ("prompt", "action", "run"))))


def checklist(manifest: dict[str, Any], *, framework_id: str = "", profiles: dict[str, Any] | None = None) -> dict[str, Any]:
    """Чек-лист по всем процедурам манифеста: для каждой — 14 режимов со статусом ``ok`` | ``risk`` | ``na``."""
    procedures: dict[str, Any] = manifest.get("procedures") or {}
    validators: dict[str, Any] = manifest.get("validators") or {}
    assigned = {str(step) for spec in (manifest.get("task_kinds") or {}).values() for step in (spec.get("assign") or {})}
    report = [_procedure(name, procedure, procedures, validators, assigned, manifest, profiles or {}) for name, procedure in procedures.items() if procedure.get("nodes")]
    return {"framework": framework_id, "procedures": report, "risks": sum(item["risks"] for item in report)}


def _procedure(name: str, procedure: dict[str, Any], procedures: dict[str, Any], validators: dict[str, Any], assigned: set[str], manifest: dict[str, Any], profiles: dict[str, Any]) -> dict[str, Any]:
    graph = build_graph(name, procedure)
    free = _free(graph)
    checks: dict[str, tuple[str, str]] = {
        "task_spec": _task_spec(graph, free),
        "role_spec": _role_spec(graph, free, assigned),
        "step_repetition": _step_repetition(graph),
        "loss_of_history": _loss_of_history(graph),
        "unaware_of_termination": _termination(graph, free),
        "conversation_reset": _conversation_reset(graph, procedures),
        "clarification": _clarification(graph, free, profiles, manifest),
        "derailment": _derailment(graph, free, manifest),
        "withholding": _withholding(graph, free),
        "ignored_input": _ignored_input(graph, free),
        "reasoning_action": _reasoning_action(graph, free),
        "premature_termination": _premature(graph, free),
        "no_verification": _verification(graph, free, validators),
        "incorrect_verification": _incorrect(graph, validators),
    }
    modes = [{"category": category, "code": code, "mode": mode, "mechanism": mechanism, "status": checks[code][0], "detail": checks[code][1]} for category, code, mode, mechanism in MODES]
    return {"procedure": name, "team": len(free) > 1 or any(graph.kind(n) == FANOUT for n in graph.nodes), "modes": modes, "risks": sum(1 for mode in modes if mode["status"] == "risk")}


def _listing(items: list[str]) -> str:
    return ", ".join(f"«{item}»" for item in items)


def _task_spec(graph: Graph, free: dict[str, dict[str, Any]]) -> tuple[str, str]:
    if not free:
        return "na", "в процедуре нет самостоятельных шагов"
    weak = [node_id for node_id, node in free.items() if not (node.get("prompt") or node.get("skill")) or (not (node.get("output_schema") or node.get("outputs")) and not _gated_after(graph, node_id))]
    return ("risk", f"шаг без задания или без контракта выхода: {_listing(weak)} — дайте prompt/skill и output_schema либо гейт сразу за шагом") if weak else ("ok", "у каждого шага есть задание и контракт выхода (схема или гейт)")


def _role_spec(graph: Graph, free: dict[str, dict[str, Any]], assigned: set[str]) -> tuple[str, str]:
    if not free:
        return "na", "в процедуре нет самостоятельных шагов"
    bare = [node_id for node_id, node in free.items() if not (node.get("role") or node.get("profile")) and node_id not in assigned]
    return ("risk", f"шаг без роли и профиля: {_listing(bare)} — назначьте роль (task_kinds.assign) или профиль") if bare else ("ok", "каждый шаг исполняет назначенная роль или профиль")


def _step_repetition(graph: Graph) -> tuple[str, str]:
    loops = _cycles(graph)
    unbounded = [loop for loop in loops if not any(graph.kind(node_id) == GATE and graph.node(node_id).get("retry_to") for node_id in loop.split(" → "))]
    if unbounded:
        return "risk", f"цикл без гейта с лимитом: {'; '.join(unbounded)} — возврат назад только через гейт с retry_to"
    bounded = [f"{node_id} (retry: {graph.node(node_id).get('retry', 0)})" for node_id in graph.nodes if graph.kind(node_id) == GATE and graph.node(node_id).get("retry_to")]
    return "ok", ("повторы ограничены: " + _listing(bounded)) if bounded else "циклов нет"


def _loss_of_history(graph: Graph) -> tuple[str, str]:
    lost = [node_id for node_id in graph.nodes if graph.kind(node_id) == FANOUT and not any(graph.kind(other) == JOIN for other in reachable(graph, node_id) if other != node_id)]
    return ("risk", f"разветвление без join: {_listing(lost)} — результаты веток не вернутся в общий контекст") if lost else ("ok", "история не теряется: одна линия шагов либо join после разветвления")


def _termination(graph: Graph, free: dict[str, dict[str, Any]]) -> tuple[str, str]:
    if not free:
        return "na", "в процедуре нет самостоятельных шагов"
    checks = sorted(terminal_checks(graph))
    return ("ok", f"условие остановки — проверки: {_listing(checks)}") if checks else ("risk", "нет ни гейта, ни HITL: остановку определяет сам шаг — добавьте проверку")


def _conversation_reset(graph: Graph, procedures: dict[str, Any]) -> tuple[str, str]:
    blind = []
    for node_id in graph.nodes:
        if graph.kind(node_id) != FANOUT:
            continue
        branch = procedures.get(str(graph.node(node_id).get("procedure") or "")) or {}
        if _free(build_graph(str(graph.node(node_id).get("procedure") or ""), branch)) and not branch.get("inputs"):
            blind.append(str(graph.node(node_id).get("procedure") or node_id))
    return ("risk", f"ветка с самостоятельными шагами начинается без ввода: {_listing(sorted(set(blind)))} — передайте данные родителя через inputs") if blind else ("ok", "шаги идут в одной сессии задачи; ветки получают ввод родителя")


def _clarification(graph: Graph, free: dict[str, dict[str, Any]], profiles: dict[str, Any], manifest: dict[str, Any]) -> tuple[str, str]:
    agents = {node_id: node for node_id, node in free.items() if node.get("executor") == AGENT}
    if not agents:
        return "na", "нет шагов «агент»: вопрос задавать некому"
    if any(graph.kind(node_id) == HITL for node_id in graph.nodes):
        return "ok", "в процедуре есть HITL-узел"
    framework_tools = ((manifest.get("resources") or {}).get("tools") or {}).get("allow")
    muted = []
    for node_id, node in agents.items():
        own = profiles.get(str(node.get("profile") or ""))
        allowed = framework_tools or ((own.get("tools") if isinstance(own, dict) else getattr(own, "tools", None)) or ["ask_user"])
        if "ask_user" not in allowed:
            muted.append(node_id)
    return ("risk", f"шаг «агент» не может задать вопрос: {_listing(muted)} — разрешите ask_user или добавьте HITL-узел") if muted else ("ok", "агент может задать вопрос инструментом ask_user")


def _derailment(graph: Graph, free: dict[str, dict[str, Any]], manifest: dict[str, Any]) -> tuple[str, str]:
    agents = [node_id for node_id, node in free.items() if node.get("executor") == AGENT]
    if not agents:
        return "na", "в процедуре нет шагов «агент»"
    loose = [node_id for node_id in agents if not (graph.node(node_id).get("profile") or graph.node(node_id).get("role")) and subagents_allowed(manifest)]
    if loose:
        return "risk", f"агент без профиля при разрешённых субагентах: {_listing(loose)} — профиль ограничит инструменты и глубину"
    if not (manifest.get("rules") or manifest.get("extends")):
        return "risk", "у фреймворка нет правил: агент ограничен только потолком по умолчанию — добавьте правила или профиль"
    return "ok", "правила фреймворка и потолок агентности ограничивают шаги «агент»"


def _withholding(graph: Graph, free: dict[str, dict[str, Any]]) -> tuple[str, str]:
    silent = [node_id for node_id, node in free.items() if any(not _checks(graph, other) for other in _successors(graph, node_id)) and not (node.get("outputs") or node.get("output_schema"))]
    return ("risk", f"шаг с потребителями, но без объявленного выхода: {_listing(silent)} — объявите outputs, чтобы следующий шаг получил результат") if silent else ("ok", "результаты шагов объявлены либо уходят сразу в проверку")


def _ignored_input(graph: Graph, free: dict[str, dict[str, Any]]) -> tuple[str, str]:
    inputs = set(graph.inputs)
    blind = [node_id for node_id, node in free.items() if node_id != graph.start and not (_references(node) & (inputs | set(graph.nodes))) and node.get("executor") == MODEL]
    return ("risk", f"шаг «модель» не читает ни ввод, ни чужие результаты: {_listing(blind)}") if blind else ("ok", "шаги «модель» опираются на ввод процедуры или результаты предыдущих узлов")


def _reasoning_action(graph: Graph, free: dict[str, dict[str, Any]]) -> tuple[str, str]:
    acting = [node_id for node_id, node in free.items() if node.get("executor") == AGENT and not _gated_after(graph, node_id)]
    return ("risk", f"после шага, способного действовать, нет проверки: {_listing(acting)} — добавьте гейт до следующего шага") if acting else ("ok", "за каждым шагом «агент» стоит проверка")


def _premature(graph: Graph, free: dict[str, dict[str, Any]]) -> tuple[str, str]:
    if not free:
        return "na", "в процедуре нет самостоятельных шагов"
    open_paths = ungated_paths(graph)
    if open_paths:
        paths = "; ".join(f"{node} → {', '.join(sinks)}" for node, sinks in open_paths.items())
        return "risk", f"до конца пути без проверки: {paths}"
    return "ok", "каждый путь от результата проходит через проверку"


def _verification(graph: Graph, free: dict[str, dict[str, Any]], validators: dict[str, Any]) -> tuple[str, str]:
    if not free:
        return "na", "в процедуре нет самостоятельных шагов"
    solid = [node_id for node_id in graph.nodes if graph.kind(node_id) == GATE and str((validators.get(str(graph.node(node_id).get("validator") or "")) or {}).get("type") or "") in DETERMINISTIC_VALIDATORS]
    return ("ok", f"детерминированные гейты: {_listing(solid)}") if solid else ("risk", "нет гейта с детерминированным валидатором: результат проверяет только модель или никто")


def _incorrect(graph: Graph, validators: dict[str, Any]) -> tuple[str, str]:
    blind = []
    for node_id in graph.nodes:
        node = graph.node(node_id)
        if graph.kind(node_id) == GATE and node.get("decider") and not node.get("validator") and not node.get("band_to"):
            blind.append(node_id)
    return ("risk", f"гейт держится только на решателе-модели без полосы неуверенности: {_listing(blind)}") if blind else ("ok", "решатели-модели работают вместе с валидатором или отдают сомнения человеку")


__all__ = ["CATEGORIES", "MODES", "checklist"]
