"""Бюджеты: лимиты токенов / денег / шагов / времени на уровнях владелец, проект, задача, ход, роль (FR-LLM-005, I-18).

Мягкий порог — предупреждение, жёсткий — остановка хода и перевод задачи в состояние «нужен человек».
Проверка идёт до вызова (по оценке расхода) и после учёта фактического расхода.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from chebubryator3000.core.config import BudgetLimits
from chebubryator3000.core.errors import BudgetExceeded
from chebubryator3000.core.gateway.types import CallMeta
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.timeutil import now

KINDS: tuple[str, ...] = ("tokens", "money", "steps", "seconds")
KIND_TITLES = {"tokens": "токены", "money": "деньги", "steps": "шаги", "seconds": "время (с)"}


@dataclass
class BudgetStatus:
    scope: str
    ref: str
    kind: str
    period: str | None
    soft: float | None
    hard: float | None
    used: float
    source: str = "config"

    @property
    def over_hard(self) -> bool:
        return self.hard is not None and self.used > self.hard

    @property
    def over_soft(self) -> bool:
        return self.soft is not None and self.used > self.soft

    def describe(self) -> str:
        limit = self.hard if self.hard is not None else self.soft
        return f"{self.scope}{'/' + self.ref if self.ref else ''}: {KIND_TITLES.get(self.kind, self.kind)} {_fmt(self.used)} из {_fmt(limit)}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "ref": self.ref,
            "kind": self.kind,
            "period": self.period,
            "soft": self.soft,
            "hard": self.hard,
            "used": self.used,
            "source": self.source,
            "over_hard": self.over_hard,
            "over_soft": self.over_soft,
        }


@dataclass
class BudgetCheck:
    statuses: list[BudgetStatus] = field(default_factory=list)

    @property
    def violations(self) -> list[BudgetStatus]:
        return [s for s in self.statuses if s.over_hard]

    @property
    def warnings(self) -> list[BudgetStatus]:
        return [s for s in self.statuses if s.over_soft and not s.over_hard]

    @property
    def ok(self) -> bool:
        return not self.violations

    def summary(self) -> str:
        return "; ".join(s.describe() for s in self.violations) or "бюджет в норме"


class BudgetManager:
    def __init__(self, db: Database, defaults: dict[str, BudgetLimits] | None = None, *, timezone: str = "") -> None:
        self.db = db
        self.defaults: dict[str, BudgetLimits] = dict(defaults or {})
        self.timezone = timezone
        self._warned: set[str] = set()

    # --- установка лимитов --------------------------------------------------------------------------------------
    def set_limits(self, scope: str, ref: str, limits: BudgetLimits, *, source: str = "config") -> None:
        """Записать лимиты уровня (``scope``: owner, project, task, run, role; ``ref`` — идентификатор или '' для всех)."""
        with self.db.transaction():
            for kind in KINDS:
                value = limits.limit(kind)
                if value is None:
                    self.db.execute(
                        "DELETE FROM budgets WHERE scope = ? AND scope_ref = ? AND kind = ? AND source = ?",
                        (scope, ref, kind, source),
                    )
                    continue
                soft = value * limits.soft_ratio if limits.soft_ratio is not None else None
                self.db.execute(
                    "INSERT INTO budgets (scope, scope_ref, kind, period, soft, hard, source) VALUES (?,?,?,?,?,?,?)"
                    " ON CONFLICT(scope, scope_ref, kind, period) DO UPDATE SET soft = excluded.soft,"
                    " hard = excluded.hard, source = excluded.source",
                    (scope, ref, kind, limits.period or "", soft, value, source),
                )

    def clear_limits(self, scope: str, ref: str, *, source: str | None = None) -> None:
        if source:
            self.db.execute("DELETE FROM budgets WHERE scope = ? AND scope_ref = ? AND source = ?", (scope, ref, source))
        else:
            self.db.execute("DELETE FROM budgets WHERE scope = ? AND scope_ref = ?", (scope, ref))

    def tighten(self, scope: str, ref: str, limits: BudgetLimits, *, source: str = "framework") -> None:
        """Правило-потолок: нижний уровень может только ужесточить — берётся минимум (I-09)."""
        current = self.limits_for_scope(scope, ref)
        merged = BudgetLimits(period=limits.period or current.period, soft_ratio=min(limits.soft_ratio, current.soft_ratio))
        for kind in KINDS:
            a, b = current.limit(kind), limits.limit(kind)
            setattr(merged, kind, _min_not_none(a, b))
        self.set_limits(scope, ref, merged, source=source)

    def limits_for_scope(self, scope: str, ref: str = "") -> BudgetLimits:
        """Лимиты уровня: явная запись для ``ref`` → запись уровня по умолчанию (``ref = ''``) → конфигурация."""
        base = BudgetLimits(**{k: v for k, v in vars(self.defaults.get(scope, BudgetLimits())).items()})
        for row in self.db.query("SELECT * FROM budgets WHERE scope = ? AND scope_ref = ''", (scope,)):
            base = _with(base, row)
        for row in self.db.query("SELECT * FROM budgets WHERE scope = ? AND scope_ref = ?", (scope, ref)):
            base = _with(base, row)
        return base

    def all_limits(self) -> list[BudgetStatus]:
        rows = self.db.query("SELECT * FROM budgets ORDER BY scope, scope_ref, kind")
        return [
            BudgetStatus(r["scope"], r["scope_ref"], r["kind"], r["period"] or None, r["soft"], r["hard"], 0.0, r["source"])
            for r in rows
        ]

    # --- проверка --------------------------------------------------------------------------------------------------
    def scopes_for(self, meta: CallMeta) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = [("owner", meta.owner_id or "")]
        if meta.project_id:
            out.append(("project", meta.project_id))
        if meta.task_id:
            out.append(("task", meta.task_id))
        if meta.run_id:
            out.append(("run", meta.run_id))
        if meta.role:
            out.append(("role", meta.role))
        return out

    def used(self, scope: str, ref: str, kind: str, period: str | None) -> float:
        """Расход уровня по виду: из ``usage_records`` (токены, деньги) и ``runs`` (шаги, время)."""
        since = period_start(period, self.timezone)
        if kind in ("tokens", "money"):
            column = "tokens_in + tokens_out" if kind == "tokens" else "cost"
            where, params = _usage_where(scope, ref, since)
            value = self.db.scalar(f"SELECT COALESCE(SUM({column}), 0) FROM usage_records{where}", params, 0.0)
            return float(value)
        if kind == "steps":
            join, where, params = _runs_where(scope, ref, since)
            if join is None:
                return 0.0
            value = self.db.scalar(
                f"SELECT COALESCE(SUM(COALESCE(json_extract(r.usage, '$.steps'), 0)), 0) FROM runs r{join}{where}", params, 0.0
            )
            return float(value)
        if kind == "seconds":
            join, where, params = _runs_where(scope, ref, since)
            if join is None:
                return 0.0
            value = self.db.scalar(
                f"SELECT COALESCE(SUM(COALESCE(r.ended_at, ?) - r.started_at), 0) FROM runs r{join}{where}", [now(), *params], 0.0
            )
            return max(0.0, float(value))
        return 0.0

    def statuses(self, meta: CallMeta, *, tokens: int = 0, money: float = 0.0, steps: int = 0, seconds: float = 0.0) -> list[BudgetStatus]:
        extra = {"tokens": tokens, "money": money, "steps": steps, "seconds": seconds}
        out: list[BudgetStatus] = []
        for scope, ref in self.scopes_for(meta):
            limits = self.limits_for_scope(scope, ref)
            for kind in KINDS:
                hard = limits.limit(kind)
                if hard is None:
                    continue
                used = self.used(scope, ref, kind, limits.period) + extra[kind]
                soft = hard * limits.soft_ratio if limits.soft_ratio is not None else None
                row = self.db.one(
                    "SELECT soft, source FROM budgets WHERE scope = ? AND scope_ref = ? AND kind = ? AND period = ?",
                    (scope, ref, kind, limits.period or ""),
                )
                out.append(
                    BudgetStatus(
                        scope, ref, kind, limits.period, row["soft"] if row else soft, hard, used, row["source"] if row else "config"
                    )
                )
        return out

    def check(self, meta: CallMeta, *, est_tokens: int = 0, est_cost: float = 0.0, new_step: bool = False) -> BudgetCheck:
        """Оценить бюджеты с учётом предстоящего расхода; жёсткое нарушение — ``violations`` не пусто."""
        return BudgetCheck(self.statuses(meta, tokens=est_tokens, money=est_cost, steps=1 if new_step else 0))

    def ensure(self, meta: CallMeta, **kwargs: Any) -> BudgetCheck:
        """Проверить и при жёстком исчерпании бросить ``BudgetExceeded``."""
        check = self.check(meta, **kwargs)
        if not check.ok:
            raise BudgetExceeded(
                "Исчерпан жёсткий бюджет: " + check.summary(),
                details={"violations": [v.to_dict() for v in check.violations]},
            )
        return check

    def soft_warning(self, check: BudgetCheck) -> list[BudgetStatus]:
        """Новые мягкие предупреждения (каждое считается один раз до перехода за жёсткий порог)."""
        fresh = [w for w in check.warnings if _key(w) not in self._warned]
        self._warned.update(_key(w) for w in fresh)
        return fresh

    def bump_step(self, run_id: str) -> int:
        """Учесть шаг хода: счётчик хранится в ``runs.usage.steps`` (переживает перезапуск)."""
        row = self.db.one("SELECT usage FROM runs WHERE id = ?", (run_id,))
        if not row:
            return 0
        data = json.loads(row["usage"] or "{}")
        steps = int(data.get("steps", 0)) + 1
        data["steps"] = steps
        self.db.execute("UPDATE runs SET usage = ? WHERE id = ?", (json.dumps(data), run_id))
        return steps


def _with(base: BudgetLimits, row: Any) -> BudgetLimits:
    kind = row["kind"]
    if kind not in KINDS:
        return base
    hard = row["hard"]
    soft = row["soft"]
    out = BudgetLimits(**{k: getattr(base, k) for k in KINDS})
    out.period = base.period
    out.soft_ratio = base.soft_ratio
    setattr(out, kind, hard)
    if hard is not None and soft is not None:
        out.soft_ratio = max(0.0, min(1.0, float(soft) / float(hard)))
    return out


def period_start(period: str | None, timezone: str) -> float | None:
    """Начало периода: ``day`` — начало суток, ``month`` — первый день месяца; ``None`` — за всё время."""
    if not period:
        return None
    zone = ZoneInfo(timezone) if timezone else UTC
    current = datetime.now(zone)
    if period == "day":
        return current.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    if period == "month":
        return current.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    raise ValueError(f"Неизвестный период бюджета: {period}")


def _usage_where(scope: str, ref: str, since: float | None) -> tuple[str, list[Any]]:
    column = {"owner": "owner_id", "project": "project_id", "task": "task_id", "run": "run_id", "role": "role"}[scope]
    clauses = [f"{column} = ?"]
    params: list[Any] = [ref]
    if since is not None:
        clauses.append("ts >= ?")
        params.append(since)
    return " WHERE " + " AND ".join(clauses), params


def _runs_where(scope: str, ref: str, since: float | None) -> tuple[str | None, str, list[Any]]:
    join = ""
    clauses: list[str] = []
    params: list[Any] = []
    if scope == "run":
        clauses.append("r.id = ?")
        params.append(ref)
    elif scope == "task":
        clauses.append("r.task_id = ?")
        params.append(ref)
    elif scope == "project":
        join = " JOIN sessions s ON s.id = r.session_id"
        clauses.append("s.project_id = ?")
        params.append(ref)
    elif scope == "owner":
        pass  # все ходы владельца
    else:
        return None, "", []
    if since is not None:
        clauses.append("r.started_at >= ?")
        params.append(since)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return join, where, params


def _min_not_none(a: float | None, b: float | None) -> float | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def _key(status: BudgetStatus) -> str:
    return f"{status.scope}:{status.ref}:{status.kind}"


def _fmt(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:,.0f}" if value >= 100 else f"{value:.2f}"
