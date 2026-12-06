"""Учёт токенов и стоимости каждого вызова (FR-LLM-004, FR-LLM-010, FR-LLM-008).

Каждый вызов (генерация, суммаризация, эмбеддинг, судья) — запись ``usage_records`` с метаданными; агрегаты — по
владельцу, проекту, задаче, ходу, роли, модели, интерфейсу, дню. Сумма записей за день совпадает с дашбордом.
"""

from __future__ import annotations

import json
from typing import Any

from chebubryator3000.core.ids import new_id
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.timeutil import day_key, now

# Измерение → столбец в usage_records
DIMENSIONS: dict[str, str] = {
    "day": "day",
    "owner": "owner_id",
    "project": "project_id",
    "task": "task_id",
    "run": "run_id",
    "role": "role",
    "model": "model",
    "alias": "alias",
    "interface": "interface",
    "purpose": "purpose",
    "step": "step",
}

_MEASURES = ", ".join((
    "COUNT(*) AS calls",
    "COALESCE(SUM(tokens_in), 0) AS tokens_in",
    "COALESCE(SUM(tokens_out), 0) AS tokens_out",
    "COALESCE(SUM(cache_read), 0) AS cache_read",
    "COALESCE(SUM(cache_write), 0) AS cache_write",
    "COALESCE(SUM(reasoning), 0) AS reasoning",
    "COALESCE(SUM(tokens_in + tokens_out), 0) AS tokens",
    "COALESCE(SUM(cost), 0) AS cost",
    "COALESCE(SUM(latency_ms), 0) AS latency_ms",
    "COALESCE(SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END), 0) AS failures",
))


class UsageService:
    def __init__(self, db: Database, *, timezone: str = "") -> None:
        self.db = db
        self.timezone = timezone

    # --- запись -------------------------------------------------------------------------------------------------
    def record(
        self,
        meta: Any,
        usage: Any,
        *,
        model: str,
        alias: str,
        deployment: str = "",
        success: bool = True,
        error: str | None = None,
        trace_id: str | None = None,
        ts: float | None = None,
        extra: dict[str, Any] | None = None,
    ) -> str:
        """Записать расход одного вызова; метаданные — из ``CallMeta``. Возвращает идентификатор записи."""
        ts = now() if ts is None else ts
        record_id = new_id("usage")
        self.db.execute(
            "INSERT INTO usage_records (id, ts, day, owner_id, project_id, task_id, run_id, step, role, interface,"
            " purpose, model, alias, deployment, tokens_in, tokens_out, cache_read, cache_write, reasoning, cost,"
            " cost_known, latency_ms, success, error, trace_id, meta) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                record_id,
                ts,
                day_key(ts, self.timezone or None),
                meta.owner_id,
                meta.project_id,
                meta.task_id,
                meta.run_id,
                meta.step,
                meta.role,
                meta.interface,
                meta.purpose,
                model,
                alias,
                deployment,
                int(usage.input_tokens),
                int(usage.output_tokens),
                int(usage.cache_read),
                int(usage.cache_write),
                int(usage.reasoning),
                float(usage.cost),
                1 if usage.cost_known else 0,
                int(usage.latency_ms),
                1 if success else 0,
                error,
                trace_id or meta.trace_id,
                _json(extra or {}),
            ),
        )
        return record_id

    # --- агрегаты -----------------------------------------------------------------------------------------------
    def summary(self, by: str, *, since: float | None = None, until: float | None = None, **filters: Any) -> list[dict[str, Any]]:
        """Агрегат по измерению (``day``, ``project``, ``task``, ``run``, ``role``, ``model``, ``interface``, …)."""
        if by not in DIMENSIONS:
            raise ValueError(f"Неизвестное измерение расхода: {by}")
        column = DIMENSIONS[by]
        where, params = _where(since, until, filters)
        sql = f"SELECT {column} AS key, {_MEASURES} FROM usage_records{where} GROUP BY {column} ORDER BY cost DESC, tokens DESC"
        return [self._row(r) for r in self.db.query(sql, params)]

    def totals(self, *, since: float | None = None, until: float | None = None, **filters: Any) -> dict[str, Any]:
        where, params = _where(since, until, filters)
        row = self.db.one(f"SELECT {_MEASURES} FROM usage_records{where}", params)
        return self._row(row) if row else self._empty()

    def for_task(self, task_id: str) -> dict[str, Any]:
        """Полный расход задачи: итог, по ходам и по назначению (критерий FR-LLM-004)."""
        return {
            "task_id": task_id,
            "total": self.totals(task=task_id),
            "by_run": self.summary("run", task=task_id),
            "by_purpose": self.summary("purpose", task=task_id),
            "by_model": self.summary("model", task=task_id),
        }

    def for_run(self, run_id: str) -> dict[str, Any]:
        return {
            "run_id": run_id,
            "total": self.totals(run=run_id),
            "by_step": self.summary("step", run=run_id),
        }

    def cache_hit_ratio(self, *, since: float | None = None, **filters: Any) -> float | None:
        """Доля кэш-чтений во входных токенах (FR-LLM-010); ``None``, если вызовов не было."""
        where, params = _where(since, None, filters)
        row = self.db.one(
            f"SELECT COALESCE(SUM(cache_read), 0) AS cr, COALESCE(SUM(tokens_in), 0) AS ti FROM usage_records{where}", params
        )
        if not row or not row["ti"]:
            return None
        return float(row["cr"]) / float(row["ti"])

    def dashboard(self, *, days: int = 7, project_id: str | None = None) -> dict[str, Any]:
        """Данные дашборда расхода (FR-LLM-008, FR-OBS-005): итоги, тренд по дням, топ задач и моделей."""
        since = now() - days * 86_400
        filters: dict[str, Any] = {"project": project_id} if project_id else {}
        trend = [
            {"key": r["day"], "calls": int(r["calls"]), "tokens": int(r["tokens"] or 0), "cost": float(r["cost"] or 0.0)}
            for r in self.db.query(
                "SELECT day, COUNT(*) AS calls, SUM(tokens_in + tokens_out) AS tokens, SUM(cost) AS cost"
                " FROM usage_records WHERE ts >= ? GROUP BY day ORDER BY day",
                (since,),
            )
        ]
        return {
            "days": days,
            "totals": self.totals(since=since, **filters),
            "today": self.totals(since=now() - 86_400, **filters),
            "cache_hit_ratio": self.cache_hit_ratio(since=since, **filters),
            "trend": [_row_dict(r) for r in trend],
            "by_day": self.summary("day", since=since, **filters),
            "by_project": self.summary("project", since=since),
            "by_task": self.summary("task", since=since, **filters)[:10],
            "by_role": self.summary("role", since=since, **filters),
            "by_model": self.summary("model", since=since, **filters),
            "by_interface": self.summary("interface", since=since, **filters),
            "by_purpose": self.summary("purpose", since=since, **filters),
            "by_alias": self.summary("alias", since=since, **filters),
        }

    def share_by_alias(self, *, since: float | None = None, **filters: Any) -> dict[str, Any]:
        """Доля задач, решённых каждым алиасом (метрика каскада моделей, FR-FLOW-013)."""
        where, params = _where(since, None, filters)
        rows = self.db.query(
            f"SELECT alias, COUNT(DISTINCT task_id) AS tasks FROM usage_records{where} AND purpose = 'generation' GROUP BY alias",
            params,
        )
        total = sum(int(r["tasks"]) for r in rows) or 1
        return {r["alias"]: int(r["tasks"]) / total for r in rows} | {"_tasks": total}

    # --- внутреннее ---------------------------------------------------------------------------------------------
    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        return {
            "key": row["key"] if "key" in row.keys() else None,
            "calls": int(row["calls"]),
            "tokens_in": int(row["tokens_in"]),
            "tokens_out": int(row["tokens_out"]),
            "cache_read": int(row["cache_read"]),
            "cache_write": int(row["cache_write"]),
            "reasoning": int(row["reasoning"]),
            "tokens": int(row["tokens"]),
            "cost": float(row["cost"]),
            "latency_ms": int(row["latency_ms"]),
            "failures": int(row["failures"]),
        }

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {
            "key": None,
            "calls": 0,
            "tokens_in": 0,
            "tokens_out": 0,
            "cache_read": 0,
            "cache_write": 0,
            "reasoning": 0,
            "tokens": 0,
            "cost": 0.0,
            "latency_ms": 0,
            "failures": 0,
        }


def _row_dict(row: Any) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def _where(since: float | None, until: float | None, filters: dict[str, Any]) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if since is not None:
        clauses.append("ts >= ?")
        params.append(since)
    if until is not None:
        clauses.append("ts <= ?")
        params.append(until)
    for name, value in filters.items():
        if value is None:
            continue
        if name not in DIMENSIONS:
            raise ValueError(f"Неизвестный фильтр расхода: {name}")
        clauses.append(f"{DIMENSIONS[name]} = ?")
        params.append(value)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)
