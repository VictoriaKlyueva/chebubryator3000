"""Правила, добавляемые в ходе работы: сессия, проект, разовое указание (FR-FW-005, FR-FW-011).

Правила из конфига владельца и манифестов фреймворков приходят в движок через провайдера; здесь хранятся только
те, что добавлены поверх них. Агент понижает автономию свободно (``deny``, ``ask``), повышает — только человек
с подтверждением (FR-ROLE-008). Удаление правила — тоже смена автономии: агент снимает лишь собственное ужесточение.
"""

from __future__ import annotations

import json
from typing import Any

from chebubryator3000.core.errors import HumanOnly, NotFound, PolicyAskRequired
from chebubryator3000.core.events import Actor
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.policy.model import ALLOW, ASK, DENY, PermissionRule
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.telemetry.audit import AuditLog
from chebubryator3000.core.timeutil import now

SCOPES: tuple[str, ...] = ("system", "project", "session")


class RuleStore:
    def __init__(self, db: Database, audit: AuditLog | None = None) -> None:
        self.db = db
        self.audit = audit or AuditLog(db)

    def add(
        self,
        data: dict[str, Any] | PermissionRule,
        *,
        scope: str,
        actor: Actor,
        session_id: str | None = None,
        project_id: str | None = None,
        source: str = "session",
        approved_by: Actor | None = None,
    ) -> PermissionRule:
        """Добавить правило области. ``allow`` от агента — только с подтверждением человека; изменение — в аудит."""
        if scope not in SCOPES:
            raise ValueError(f"Недопустимая область правила: {scope}")
        if scope == "session" and not session_id:
            raise ValueError("Правило сессии требует session_id")
        if scope == "project" and not project_id:
            raise ValueError("Правило проекта требует project_id")
        rule = data if isinstance(data, PermissionRule) else PermissionRule.from_manifest(data, scope=scope, source=source)
        if scope == "system" and actor.kind != "human":
            raise HumanOnly("Системные правила меняет только человек (FR-ROLE-002)")
        approved = approved_by is not None and approved_by.kind == "human"
        if actor.kind != "human" and rule.effect not in (DENY, ASK) and not approved:
            raise PolicyAskRequired(
                "Агент может только ужесточать правила: правило «разрешено» добавляется только с подтверждения человека",
                details={"effect": rule.effect, "rule": rule.to_dict()},
            )
        rule_id = new_id("rule")
        self.db.execute(
            "INSERT INTO policy_rules (id, scope, source, session_id, project_id, effect, data, created_by_kind, created_by_id,"
            " approved_by_kind, approved_by_id, active, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                rule_id,
                scope,
                source,
                session_id if scope == "session" else None,
                project_id if scope == "project" else None,
                rule.effect,
                json.dumps({**rule.to_dict(), "id": rule_id}, ensure_ascii=False),
                actor.kind,
                actor.id,
                approved_by.kind if approved else None,
                approved_by.id if approved else None,
                1,
                now(),
            ),
        )
        self.audit.record(
            "policy.rule_added",
            actor=actor,
            object=rule_id,
            detail={"scope": scope, "effect": rule.effect, "tools": rule.tools, "commands": rule.commands, "paths": rule.paths, "approved_by": approved_by.id if approved else None},
        )
        return self.get(rule_id) or rule

    def deactivate(self, rule_id: str, *, actor: Actor) -> PermissionRule:
        """Снять правило. Человек снимает любое; агент — только собственное ужесточение."""
        rule = self.get(rule_id)
        if rule is None:
            raise NotFound(f"Правило {rule_id} не найдено")
        record = self._record(rule_id)
        own = record is not None and record["created_by_kind"] == actor.kind and record["created_by_id"] == actor.id
        if actor.kind != "human" and not (own and rule.effect in (DENY, ASK)):
            raise PolicyAskRequired("Снять правило может только человек: агент не повышает свою автономию", details={"rule": rule_id})
        self.db.execute("UPDATE policy_rules SET active = 0 WHERE id = ?", (rule_id,))
        self.audit.record("policy.rule_removed", actor=actor, object=rule_id, detail={"effect": rule.effect, "scope": rule.scope})
        return rule

    def get(self, rule_id: str) -> PermissionRule | None:
        record = self._record(rule_id)
        return _rule(record) if record else None

    def for_system(self) -> list[PermissionRule]:
        """Правила области «система» — действуют во всех сессиях владельца (FR-ROLE-004)."""
        rows = self.db.query("SELECT * FROM policy_rules WHERE scope = 'system' AND active = 1 ORDER BY created_at")
        return [_rule(r) for r in rows]

    def for_session(self, session_id: str) -> list[PermissionRule]:
        rows = self.db.query("SELECT * FROM policy_rules WHERE session_id = ? AND active = 1 ORDER BY created_at", (session_id,))
        return [_rule(r) for r in rows]

    def for_project(self, project_id: str) -> list[PermissionRule]:
        rows = self.db.query("SELECT * FROM policy_rules WHERE project_id = ? AND active = 1 ORDER BY created_at", (project_id,))
        return [_rule(r) for r in rows]

    def all(self, *, active: bool = True) -> list[PermissionRule]:
        rows = self.db.query("SELECT * FROM policy_rules WHERE active = ? ORDER BY scope, created_at", (1 if active else 0,))
        return [_rule(r) for r in rows]

    def _record(self, rule_id: str) -> Any:
        return self.db.one("SELECT * FROM policy_rules WHERE id = ?", (rule_id,))


def _rule(row: Any) -> PermissionRule:
    data = json.loads(row["data"] or "{}")
    data.pop("id", None)
    return PermissionRule(id=row["id"], **{k: v for k, v in data.items() if k in PermissionRule.__slots__})


def config_rules(items: list[dict[str, Any]]) -> list[PermissionRule]:
    """Правила владельца из ``config.yaml`` (область system, источник config)."""
    return [PermissionRule.from_manifest(item, scope="system", source="config") for item in items or []]


__all__ = ["RuleStore", "config_rules", "SCOPES", "ALLOW", "ASK", "DENY"]
