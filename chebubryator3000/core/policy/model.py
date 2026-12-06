"""Правило разрешений (вид ``PermissionRule`` таксономии правил, ADR-0007) и решение политики.

У правила: идентификатор, вид, область действия, приоритет, механизм обеспечения. ``deny`` не перекрывается
``allow``; правила-потолки нижние области могут только ужесточать (I-09). Каждое решение объяснимо: какое правило,
из какого источника (FR-FW-011, FR-UI-016).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.risk import EFFECT_TITLES, Effect, RiskLevel
from chebubryator3000.core.tools.base import CallAspects

ALLOW = "allow"
ASK = "ask"
DENY = "deny"
EFFECTS: tuple[str, ...] = (ALLOW, ASK, DENY)

STRICTNESS: dict[str, int] = {ALLOW: 0, ASK: 1, DENY: 2}
LEVEL_NAMES: dict[int, str] = {RiskLevel.LOW: "low", RiskLevel.MEDIUM: "medium", RiskLevel.HIGH: "high", RiskLevel.UNKNOWN: "unknown"}

# Режимы сессии и их автономия: агент понижает свободно, повышает — только человек (FR-ROLE-008, FR-CORE-015).
MODE_PLAN = "plan"  # только чтение и поиск: правки и shell запрещены политикой
MODE_DEFAULT = "default"
MODE_AUTO = "auto"  # без вопросов к риску внутри песочницы; включается человеком
MODE_AUTOMATON = "automaton"  # эталонный диалоговый автомат L0: без инструментов (FR-UI-011)
MODES: tuple[str, ...] = (MODE_PLAN, MODE_AUTOMATON, MODE_DEFAULT, MODE_AUTO)
MODE_LEVEL: dict[str, int] = {MODE_PLAN: 0, MODE_AUTOMATON: 0, MODE_DEFAULT: 1, MODE_AUTO: 2}
MODE_TITLES = {MODE_PLAN: "план", MODE_AUTOMATON: "эталонный автомат", MODE_DEFAULT: "обычный", MODE_AUTO: "авто"}

SCOPE_ORDER: dict[str, int] = {"system": 0, "project": 1, "session": 2, "one_off": 3}


@dataclass(slots=True)
class PermissionRule:
    id: str
    effect: str  # allow | ask | deny
    scope: str = "session"  # system | project | session | one_off
    source: str = "config"  # config | framework:<id>@<version> | builtin | session_grant
    priority: int = 0
    title: str = ""
    description: str = ""
    tools: list[str] | None = None  # имена/шаблоны инструментов; class:<risk>; effect:<effect>
    paths: list[str] | None = None  # шаблоны путей (относительно рабочей области или абсолютные)
    mode: str | None = None  # read | write — вид доступа
    commands: list[str] | None = None  # шаблоны команд для shell
    domains: list[str] | None = None  # домены для сетевых инструментов
    match: dict[str, str] | None = None  # шаблоны значений аргументов
    except_steps: list[str] | None = None  # правило не действует на этих шагах процедуры
    host_tool: bool = False  # правило хост-брокера (ADR-0015)
    actor_kinds: list[str] | None = None  # human | agent | system
    ceiling: bool = False  # правило-потолок: нижние области только ужесточают

    @classmethod
    def from_manifest(cls, data: dict[str, Any], *, scope: str, source: str, rule_id: str | None = None) -> PermissionRule:
        """Правило из манифеста: ``{kind: permission, effect: deny, tools: [shell], match: ["git push*"], except_steps: […]}``."""
        commands = data.get("match") or data.get("commands")
        text = str(data.get("title") or data.get("text") or data.get("description") or "")
        slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "rule"
        return cls(
            id=rule_id or data.get("id") or f"perm_{slug}_{stable_hash(data, length=8)}",
            effect=str(data.get("effect", ASK)),
            scope=scope,
            source=source,
            priority=int(data.get("priority", 0)),
            title=text,
            description=str(data.get("description", "")),
            tools=list(data["tools"]) if data.get("tools") else None,
            paths=list(data["paths"]) if data.get("paths") else None,
            mode=data.get("mode"),
            commands=list(commands) if commands else None,
            domains=list(data["domains"]) if data.get("domains") else None,
            match=dict(data["args"]) if data.get("args") else None,
            except_steps=list(data["except_steps"]) if data.get("except_steps") else None,
            host_tool=bool(data.get("host_tool", False)),
            actor_kinds=list(data["actor_kinds"]) if data.get("actor_kinds") else None,
            ceiling=bool(data.get("ceiling", data.get("overridable") is False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__slots__}  # type: ignore[attr-defined]

    @property
    def effect_title(self) -> str:
        return {ALLOW: "разрешено", ASK: "спросить", DENY: "запрещено"}[self.effect]


@dataclass(slots=True)
class PolicyRequest:
    """Что решает политика: инструмент, аргументы и аспекты вызова (пути, команда, домены, эффект)."""

    tool: str
    args: dict[str, Any]
    aspects: CallAspects
    risk_class: str = "read"
    sandbox_required: bool = False
    actor_kind: str = "agent"
    step: str | None = None
    host: bool = False  # инструмент хост-брокера (исполняется вне песочницы)
    human_only: bool = False  # инструмент человеческой возможности (FR-ROLE-002)
    matcher: str = ""  # ключ для разрешений «на сессию»

    @property
    def access(self) -> str:
        """Вид доступа для path-правил: чтение или запись."""
        return "read" if self.aspects.effect == Effect.READ else "write"

    def matcher_key(self) -> str:
        return self.matcher or self.tool

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "args": self.args,
            "paths": self.aspects.paths,
            "command": self.aspects.command,
            "domains": self.aspects.domains,
            "effect": self.aspects.effect,
            "risk_level": self.aspects.risk_level,
            "risk_class": self.risk_class,
            "actor_kind": self.actor_kind,
            "step": self.step,
            "host": self.host,
            "human_only": self.human_only,
        }


@dataclass(slots=True)
class PolicyDecision:
    effect: str  # allow | ask | deny
    reasons: list[dict[str, Any]] = field(default_factory=list)
    action_effect: str = Effect.READ
    risk_level: int = RiskLevel.LOW
    via_grant: bool = False
    granted_by: dict[str, str] | None = None
    judge: dict[str, Any] | None = None
    rules_matched: list[dict[str, Any]] = field(default_factory=list)
    approver: str = "human"  # кто может подтвердить ask: human | owner
    grantable: bool = True  # можно ли закрыть ask разрешением «на сессию»

    @property
    def allowed(self) -> bool:
        return self.effect == ALLOW

    @property
    def needs_approval(self) -> bool:
        return self.effect == ASK

    @property
    def denied(self) -> bool:
        return self.effect == DENY

    @property
    def primary(self) -> dict[str, Any] | None:
        return self.reasons[0] if self.reasons else None

    @property
    def code(self) -> str:
        primary = self.primary or {}
        return str(primary.get("code", "policy.default"))

    @property
    def next_step(self) -> str | None:
        primary = self.primary or {}
        return primary.get("next_step")

    @property
    def rule(self) -> PermissionRule | None:
        for reason in self.reasons:
            if reason.get("rule") is not None and isinstance(reason["rule"], PermissionRule):
                return reason["rule"]
        return None

    def title(self) -> str:
        """Короткое название причины для интерфейса."""
        primary = self.primary or {}
        return str(primary.get("text", "политика по умолчанию"))

    def explain(self) -> str:
        """Объяснение человеческим языком: какое правило, из какого источника, кто решил (FR-UI-016)."""
        lines: list[str] = []
        verdict = {ALLOW: "Разрешено", ASK: "Требуется подтверждение человека", DENY: "Запрещено"}[self.effect]
        primary = self.primary or {}
        lines.append(f"{verdict}: {primary.get('text', 'по политике по умолчанию')}")
        source = primary.get("source")
        if source and source not in ("builtin", "config", "risk"):
            lines.append(f"Источник правила: {source}")
        for extra in self.reasons[1:]:
            if extra.get("text"):
                lines.append(f"Также учтено: {extra['text']}")
        lines.append(
            f"Эффект действия: {EFFECT_TITLES.get(self.action_effect, self.action_effect)};"
            f" класс риска: {LEVEL_NAMES.get(self.risk_level, 'unknown')}"
        )
        if self.via_grant and self.granted_by:
            who = self.granted_by.get("name") or self.granted_by.get("id")
            lines.append(f"Пропущено по разрешению «на сессию», выданному человеком {who}")
        if self.judge:
            lines.append(f"Судья ({self.judge.get('decider', 'модель')}): {self.judge.get('summary', '')}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "effect": self.effect,
            "reasons": [
                {**r, "rule": (r["rule"].to_dict() if isinstance(r.get("rule"), PermissionRule) else r.get("rule"))} for r in self.reasons
            ],
            "action_effect": self.action_effect,
            "risk_level": self.risk_level,
            "via_grant": self.via_grant,
            "granted_by": self.granted_by,
            "judge": self.judge,
            "approver": self.approver,
            "grantable": self.grantable,
            "explanation": self.explain(),
        }
