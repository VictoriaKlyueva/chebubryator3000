"""Шкалы риска — общий словарь для инструментов, классов риска, гейтов и уровней контроля (FR-CORE-006, FR-ROLE-014, FR-ROLE-018)."""

from __future__ import annotations

from enum import IntEnum, StrEnum


class RiskClass(StrEnum):
    """Класс риска инструмента (по нему работает реестр и правила разрешений)."""

    READ = "read"
    WRITE = "write"
    EXECUTE = "execute"
    EXTERNAL = "external"
    IRREVERSIBLE = "irreversible"


class Effect(StrEnum):
    """Шкала эффекта действия: ``destroy`` — всегда человек (FR-ROLE-018)."""

    READ = "read"
    ADDITIVE = "additive"
    MODIFY = "modify"
    DESTROY = "destroy"


EFFECT_ORDER: dict[str, int] = {Effect.READ: 0, Effect.ADDITIVE: 1, Effect.MODIFY: 2, Effect.DESTROY: 3}

EFFECT_TITLES = {Effect.READ: "чтение", Effect.ADDITIVE: "добавление", Effect.MODIFY: "изменение", Effect.DESTROY: "уничтожение"}


class RiskLevel(IntEnum):
    LOW = 1
    MEDIUM = 2
    HIGH = 3
    UNKNOWN = 4


LEVEL_BY_NAME: dict[str, RiskLevel] = {"low": RiskLevel.LOW, "medium": RiskLevel.MEDIUM, "high": RiskLevel.HIGH, "unknown": RiskLevel.UNKNOWN}

RISK_BY_CLASS: dict[str, RiskLevel] = {
    RiskClass.READ: RiskLevel.LOW,
    RiskClass.WRITE: RiskLevel.MEDIUM,
    RiskClass.EXECUTE: RiskLevel.MEDIUM,
    RiskClass.EXTERNAL: RiskLevel.HIGH,
    RiskClass.IRREVERSIBLE: RiskLevel.HIGH,
}

EFFECT_BY_CLASS: dict[str, Effect] = {
    RiskClass.READ: Effect.READ,
    RiskClass.WRITE: Effect.MODIFY,
    RiskClass.EXECUTE: Effect.MODIFY,
    RiskClass.EXTERNAL: Effect.ADDITIVE,
    RiskClass.IRREVERSIBLE: Effect.DESTROY,
}


def worst_effect(*effects: str | None) -> str:
    """Максимум по шкале (ансамбль проверок — максимум строгости, ADR-0023)."""
    return max((e for e in effects if e), key=lambda e: EFFECT_ORDER.get(e, 0), default=Effect.READ)


def worst_level(*levels: int | None) -> int:
    return max((lvl for lvl in levels if lvl is not None), default=RiskLevel.UNKNOWN)


def confirm_required(level: int, confirm_above: str, *, unknown_confirm: bool = True) -> bool:
    """Нужно ли подтверждение по классу риска: подтверждается всё, что выше порога; UNKNOWN — по умолчанию спрашивают
    (порог ``never`` спрашивает UNKNOWN, только если ``unknown_confirm``); destroy здесь не рассматривается — он всегда человек."""
    if level == RiskLevel.UNKNOWN:
        return unknown_confirm
    if confirm_above == "never":
        return False
    return level > LEVEL_BY_NAME.get(confirm_above, RiskLevel.LOW)
