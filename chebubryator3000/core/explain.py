"""Объяснение человеческим языком (FR-UI-016, FR-FW-011, FR-OBS-003, FR-OBS-008).

``/why`` без аргументов объясняет последний ход сессии: что агент сделал, какие решения принимались и кто их принял —
код, модель или человек, — по какому правилу и что записано в журнале. ``/why <инструмент> [аргументы]`` отвечает на
вопрос «почему агент не может push»: политика просчитывается для такого вызова без исполнения. Отдельно показываются
эффективные правила сессии с источником каждого и фактический уровень агентности задачи против заявленного.
Служба только читает журнал и считает политику — ничего не исполняет и не меняет.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from chebubryator3000.core.decisions.registry import CODE, HUMAN, MODEL, POINTS_BY_ID, actual_agency
from chebubryator3000.core.errors import NotFound
from chebubryator3000.core.policy.engine import PolicyContext
from chebubryator3000.core.policy.matcher import describe, matches_tool, rule_matches
from chebubryator3000.core.policy.model import CallAspects, PermissionRule, PolicyRequest
from chebubryator3000.core.tools.base import ToolContext

DECIDERS = {CODE: "код", MODEL: "модель", HUMAN: "человек"}
VERDICTS = {"allow": "разрешено", "ask": "нужно подтверждение человека", "deny": "запрещено"}
SOURCES = {"config": "конфиг владельца (config.yaml)", "builtin": "ядро chebubryator3000", "session_grant": "разовое разрешение в сессии", "project": "правила проекта", "session": "правила сессии"}
FRAMEWORK = "framework:"
JOURNAL_LINES = 15


def source_name(source: str) -> str:
    """Источник правила человеческим языком: конфиг, ядро, фреймворк с версией, правило области."""
    if source.startswith(FRAMEWORK):
        name, _, version = source[len(FRAMEWORK) :].partition("@")
        return f"фреймворк {name}" + (f", версия {version}" if version else "")
    return SOURCES.get(source, source)


def rule_row(rule: PermissionRule) -> dict[str, Any]:
    return {
        "id": rule.id,
        "effect": rule.effect,
        "effect_title": rule.effect_title,
        "scope": rule.scope,
        "source": rule.source,
        "source_title": source_name(rule.source),
        "title": rule.title,
        "text": describe(rule),
        "tools": list(rule.tools or []),
        "commands": list(rule.commands or []),
        "paths": list(rule.paths or []),
        "ceiling": rule.ceiling,
    }


class ExplanationService:
    def __init__(self, core: Any) -> None:
        self.core = core

    # --- правила сессии (FR-FW-011) ------------------------------------------------------------------------------------
    def rules(self, session_id: str, *, tool: str | None = None) -> list[dict[str, Any]]:
        """Эффективные правила сессии с источником каждого; с ``tool`` — только написанные про этот инструмент."""
        session = self.core.sessions.get(session_id)
        if session is None:
            return []
        return [rule_row(rule) for rule in self.core.session_rules(session_id) if tool is None or matches_tool(rule.tools, _probe(tool))]

    # --- ход (FR-UI-016, FR-OBS-003) ------------------------------------------------------------------------------------
    def run(self, session_id: str, run_id: str | None = None) -> dict[str, Any]:
        """Последний (или названный) ход сессии: решения с решателями, инструменты, уровень агентности, журнал."""
        session = self.core.sessions.require(session_id)
        run = self.core.runs.get(run_id) if run_id else next((item for item in self.core.runs.list(session_id=session.id, limit=1)), None)
        if run is None or run.session_id != session.id:
            raise NotFound(f"Ход {run_id} не найден в сессии" if run_id else "В этой сессии ещё не было ходов", code="explain.not-found")
        events = [event for event in self.core.events.list(session.id) if event.run_id == run.id]
        decisions = [self._decision(event) for event in events if event.type == "decision"]
        tools = [str((event.payload.get("name") or "")) for event in events if event.type == "tool_result"]
        actual = dict(run.meta.get("agency") or {})
        task = self.core.tasks.get(run.task_id) if run.task_id else None
        lines = [f"Ход {run.id}: {run.status}" + (f" ({run.stop_reason})" if run.stop_reason else "") + (f", шагов — {run.usage.get('steps')}" if run.usage.get("steps") is not None else "") + "."]
        lines.append("Инструменты хода: " + (", ".join(dict.fromkeys(tools)) if tools else "без инструментов") + ".")
        lines.append("Решения:")
        lines += [f"  • {item['point']} «{item['question']}» — {item['decider_title']}: {item['action']}" + (f" ({item['tool']})" if item["tool"] else "") + (f" — {item['text']}" if item["text"] else "") for item in decisions] or ["  (решений не записано)"]
        if actual:
            declared = f"; заявлен — {task.agency_declared}" if task is not None and task.agency_declared else ("; не заявлен" if task is not None else "")
            lines.append(f"Уровень агентности — фактически {actual.get('level')} ({actual.get('title')}){declared}.")
        return {"session_id": session.id, "run": run.to_dict(), "decisions": decisions, "tools": list(dict.fromkeys(tools)), "agency": {"actual": actual, "declared": task.agency_declared if task else None}, "rules": self.rules(session.id), "journal": [{"seq": event.seq, "type": event.type, "time": event.time, "text": str(event.payload.get("text") or event.payload.get("message") or event.payload.get("kind") or "")[:200]} for event in events[-JOURNAL_LINES:]], "text": "\n".join(lines)}

    def _decision(self, event: Any) -> dict[str, Any]:
        payload = event.payload or {}
        point = str(payload.get("point") or "")
        decider = str(payload.get("decider") or "")
        return {
            "seq": event.seq,
            "kind": str(payload.get("kind") or ""),
            "point": point,
            "question": POINTS_BY_ID[point].question if point in POINTS_BY_ID else "",
            "decider": decider,
            "decider_title": DECIDERS.get(decider, decider),
            "action": str(payload.get("action") or ""),
            "tool": str(payload.get("tool") or ""),
            "text": str(payload.get("explanation") or payload.get("message") or "")[:600],
            "by": event.actor.to_dict() if decider == HUMAN else None,
        }

    # --- «почему нельзя» (FR-FW-011) ------------------------------------------------------------------------------------
    async def tool(self, session_id: str, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Как политика отнеслась бы к вызову инструмента от имени агента — без исполнения, без записи в журнал
        и без судьи-классификатора: правило, его источник и основание."""
        session = self.core.sessions.require(session_id)
        if self.core.registry.get(name) is None:
            raise NotFound(f"Инструмента «{name}» нет", code="tool.unknown")
        root = Path(session.cwd or Path.cwd()).resolve()
        ctx = ToolContext(run_id="", session_id=session.id, task_id=None, cwd=root, actor=self.core.agent_principal().actor(), services=self.core, interface="why")
        request = self.core.registry.policy_request(name, dict(args or {}), ctx)
        state = await self.core.sandbox.policy_state()
        context = PolicyContext(session_id=session.id, workspace=root, mode=self.core.effective_mode(session), rules=self.core.session_rules(session.id), cwd=root, project_id=session.project_id, interface="why", ceilings=self.core.policy_ceilings(session.id) or None, **state)
        decision = self.core.policy.decide(request, context)
        return {"tool": name, "args": dict(args or {}), "effect": decision.effect, "effect_title": VERDICTS.get(decision.effect, decision.effect), "code": decision.code, "text": decision.explain(), "reasons": decision.reasons, "rules": [rule_row(rule) for rule in self.core.session_rules(session.id) if rule_matches(rule, request, root)], "request": request.to_dict()}

    # --- уровень агентности задачи (FR-OBS-008) ------------------------------------------------------------------------
    def agency(self, task_id: str) -> dict[str, Any]:
        """Заявленный и фактический уровни агентности задачи: фактический считается по событиям решений, не по заявлению."""
        task = self.core.tasks.get(task_id)
        if task is None:
            raise NotFound(f"Задача {task_id} не найдена", code="task.not-found")
        decisions = [dict(event.payload) for event in self.core.events.for_task(task_id, types=("decision",))]
        runs = self.core.runs.list(task_id=task_id, limit=500)
        return {
            "task": task.id,
            "declared": task.agency_declared,
            "actual": actual_agency(decisions),
            "runs": [{"run": run.id, "level": (run.meta.get("agency") or {}).get("level"), "model_points": (run.meta.get("agency") or {}).get("model_points") or []} for run in runs],
        }


def _probe(tool: str) -> PolicyRequest:
    """Вызов инструмента без аргументов — узнать, про какие инструменты написано правило."""
    return PolicyRequest(tool, {}, CallAspects())


__all__ = ["DECIDERS", "SOURCES", "VERDICTS", "ExplanationService", "rule_row", "source_name"]
