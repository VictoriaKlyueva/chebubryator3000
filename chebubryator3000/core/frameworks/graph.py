"""Граф процедуры: построение из манифеста и структурные свойства, общие для валидации и исполнения (ADR-0006)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from chebubryator3000.core.frameworks.manifest import LEVELS

STEP, GATE, DECISION, FANOUT, JOIN, HITL = "step", "gate", "decision", "fanout", "join", "hitl"
KINDS: tuple[str, ...] = (STEP, GATE, DECISION, FANOUT, JOIN, HITL)
CODE, MODEL, AGENT, HUMAN = "code", "model", "agent", "human"
CHECK_KINDS: frozenset[str] = frozenset({GATE, HITL})  # узлы, которые что-то проверяют или спрашивают человека


@dataclass(slots=True)
class Graph:
    name: str
    nodes: dict[str, dict[str, Any]]
    edges: list[dict[str, Any]] = field(default_factory=list)
    start: str = ""
    inputs: list[str] = field(default_factory=list)

    def node(self, node_id: str) -> dict[str, Any]:
        return self.nodes[node_id]

    def kind(self, node_id: str) -> str:
        return str(self.nodes[node_id].get("kind") or STEP)

    def outgoing(self, node_id: str) -> list[dict[str, Any]]:
        return [edge for edge in self.edges if edge.get("from") == node_id]

    def sinks(self) -> list[str]:
        """Узлы без исходящих рёбер — концы путей."""
        with_exit = {str(edge.get("from")) for edge in self.edges}
        return [node_id for node_id in self.nodes if node_id not in with_exit]


def build_graph(name: str, procedure: dict[str, Any]) -> Graph:
    nodes = {str(node_id): dict(node) for node_id, node in (procedure.get("nodes") or {}).items()}
    edges = [dict(edge) for edge in (procedure.get("edges") or [])]
    start = str(procedure.get("start") or next(iter(nodes), ""))
    return Graph(name, nodes, edges, start, [str(item) for item in (procedure.get("inputs") or [])])


def reachable(graph: Graph, start: str, *, blocked: frozenset[str] | set[str] = frozenset()) -> set[str]:
    """Узлы, достижимые из ``start`` по рёбрам; узлы из ``blocked`` сами не посещаются и через себя не пропускают."""
    seen: set[str] = set()
    stack = [start] if start in graph.nodes and start not in blocked else []
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        for edge in graph.outgoing(current):
            target = str(edge.get("to"))
            if target in graph.nodes and target not in blocked and target not in seen:
                stack.append(target)
    return seen


RESULT_KINDS: frozenset[str] = frozenset({AGENT, MODEL, HUMAN})


def ungated_paths(graph: Graph) -> dict[str, list[str]]:
    """Где результат может дойти до конца пути без проверки: для узлов, создающих результат (шаги «агент», «модель»,
    «человек») и начала процедуры — концы путей, достижимые без единого гейта или HITL-узла.

    Пустой результат означает, что у процедуры есть терминальный гейт: каждый путь от любого шага к концу проходит
    через проверку (I-03, ADR-0006).
    """
    checks = {node_id for node_id in graph.nodes if graph.kind(node_id) in CHECK_KINDS}
    sinks = set(graph.sinks())
    result: dict[str, list[str]] = {}
    seeds = {graph.start} | {node_id for node_id, node in graph.nodes.items() if graph.kind(node_id) == STEP and str(node.get("executor") or CODE) in RESULT_KINDS}
    for seed in sorted(seeds):
        if seed in checks or seed not in graph.nodes:
            continue
        covered = reachable(graph, seed, blocked=checks)
        reached = sorted(sinks & covered)
        if reached:
            result[seed] = reached
    return result


def ungrounded_sinks(graph: Graph) -> list[str]:
    """Концы путей, до которых вообще нет пути от начала (тупик без входа)."""
    covered = reachable(graph, graph.start)
    return [node_id for node_id in graph.nodes if node_id not in covered]


def subagents_allowed(manifest: dict[str, Any]) -> bool:
    """Явно ли разрешено шагу «агент» порождать субагентов: глубина субагентов > 0 либо инструмент ``agent`` в списке разрешённых."""
    agency = manifest.get("agency") or {}
    depth = (agency.get("subagents") or {}).get("max_depth")
    tools = (manifest.get("resources") or {}).get("tools") or {}
    return (isinstance(depth, int) and not isinstance(depth, bool) and depth > 0) or "agent" in (tools.get("allow") or [])


def structural_level(graph: Graph, *, subagents: bool = False) -> str:
    """Уровень агентности по узлам процедуры (§ 2.3 анализа): код — L0, один шаг «модель» — L1, конвейер — L2,
    решение модели — L3, шаг «агент» — L4, шаг «агент» с правом порождать шаги — L5."""
    steps = [node for node in graph.nodes.values() if node.get("kind", STEP) == STEP]
    executors = {str(node.get("executor") or CODE) for node in steps}
    if AGENT in executors:
        return "L5" if subagents else "L4"
    if any(node.get("kind") == DECISION and node.get("decider", CODE) == MODEL for node in graph.nodes.values()):
        return "L3"
    if MODEL in executors:
        return "L1" if len(graph.nodes) == 1 else "L2"
    return "L0"


def level_rank(level: str) -> int:
    return LEVELS.index(level) if level in LEVELS else 0


FAILURE_WORDS: frozenset[str] = frozenset({"failed", "fail", "rejected", "timeout", "review"})


def terminal_checks(graph: Graph) -> set[str]:
    """Гейты и HITL-узлы, решающие задачу: отмеченные ``terminal``, концы пути или те, после которых по пути успеха
    не встретится другой проверки — только код-шаги, объединения и решения кода (слить PR после одобрения). Рёбра
    повтора и возврата после отказа (``failed``, ``rejected``…) не считаются: они ведут назад, а не вперёд."""
    checks = {node_id for node_id in graph.nodes if graph.kind(node_id) in CHECK_KINDS}
    result: set[str] = set()
    for node_id, node in graph.nodes.items():
        if node_id not in checks:
            continue
        if node.get("terminal") or not graph.outgoing(node_id):
            result.add(node_id)
            continue
        stack = [str(edge.get("to")) for edge in graph.outgoing(node_id) if str(edge.get("when") or "").lower() not in FAILURE_WORDS]
        seen: set[str] = set()
        while stack:
            current = stack.pop()
            if current in seen or current not in graph.nodes:
                continue
            seen.add(current)
            stack.extend(str(edge.get("to")) for edge in graph.outgoing(current) if str(edge.get("when") or "").lower() not in FAILURE_WORDS)
        if not (checks - {node_id}) & seen:
            result.add(node_id)
    return result
