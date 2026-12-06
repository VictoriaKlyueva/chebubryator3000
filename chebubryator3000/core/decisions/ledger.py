"""Ledger решений (ADR-0021): журнал вердиктов решателей — кода, модели, человека — для каждой точки решений.

Append-only на уровне БД. Ledger даёт теневое сравнение: пока решатель-модель в shadow, её ответы пишутся рядом
с базовым (детерминированным) решением, и включение происходит по одной точке решений (FR-ROLE-013, FR-OBS-012).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from chebubryator3000.core.ids import new_id
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.timeutil import now


@dataclass(slots=True)
class LedgerEntry:
    id: str
    ts: float
    point: str
    mode: str
    decider: str
    state: dict[str, Any]
    questions: dict[str, Any]
    answer: dict[str, Any]
    action: str
    baseline: str
    outcome: dict[str, Any] | None
    latency_ms: int
    trace_id: str | None
    run_id: str | None
    task_id: str | None
    model: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ts": self.ts,
            "point": self.point,
            "mode": self.mode,
            "decider": self.decider,
            "state": self.state,
            "questions": self.questions,
            "answer": self.answer,
            "action": self.action,
            "baseline": self.baseline,
            "outcome": self.outcome,
            "latency_ms": self.latency_ms,
            "trace_id": self.trace_id,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "model": self.model,
        }


class DecisionLedger:
    def __init__(self, db: Database) -> None:
        self.db = db

    def record(
        self,
        point: str,
        mode: str,
        decider: str,
        *,
        state: dict[str, Any] | None = None,
        questions: dict[str, Any] | None = None,
        answer: dict[str, Any] | None = None,
        action: str = "",
        baseline: str = "",
        outcome: dict[str, Any] | None = None,
        latency_ms: int = 0,
        trace_id: str | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
        model: str = "",
    ) -> str:
        entry_id = new_id("decision")
        self.db.execute(
            "INSERT INTO decision_ledger (id, ts, point, mode, decider, state, questions, answer, action, baseline, outcome, latency_ms,"
            " trace_id, run_id, task_id, model) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                entry_id,
                now(),
                point,
                mode,
                decider,
                json.dumps(state or {}, ensure_ascii=False, default=str),
                json.dumps(questions or {}, ensure_ascii=False, default=str),
                json.dumps(answer or {}, ensure_ascii=False, default=str),
                action,
                baseline,
                json.dumps(outcome, ensure_ascii=False, default=str) if outcome is not None else None,
                int(latency_ms),
                trace_id,
                run_id,
                task_id,
                model,
            ),
        )
        return entry_id

    def record_outcome(self, entry_id: str, outcome: dict[str, Any]) -> str:
        """Исход решения — новой записью (журнал не редактируется): ``point = <точка>#outcome``."""
        entry = self.get(entry_id)
        if entry is None:
            return self.record(f"unknown#outcome", "live", "code", state={"entry": entry_id}, answer=outcome)
        return self.record(
            f"{entry.point}#outcome",
            entry.mode,
            "code",
            state={"entry": entry_id},
            answer=outcome,
            action=entry.action,
            baseline=entry.baseline,
            trace_id=entry.trace_id,
            run_id=entry.run_id,
            task_id=entry.task_id,
        )

    def get(self, entry_id: str) -> LedgerEntry | None:
        row = self.db.one("SELECT * FROM decision_ledger WHERE id = ?", (entry_id,))
        return _entry(row) if row else None

    def query(
        self,
        *,
        point: str | None = None,
        mode: str | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
        trace_id: str | None = None,
        limit: int = 500,
    ) -> list[LedgerEntry]:
        clauses, params = [], []
        if point:
            clauses.append("point = ?")
            params.append(point)
        if mode:
            clauses.append("mode = ?")
            params.append(mode)
        if run_id:
            clauses.append("run_id = ?")
            params.append(run_id)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if trace_id:
            clauses.append("trace_id = ?")
            params.append(trace_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.query(f"SELECT * FROM decision_ledger{where} ORDER BY ts, rowid LIMIT ?", [*params, limit])
        return [_entry(r) for r in rows]

    def compare(self, point: str, *, limit: int = 1000) -> dict[str, Any]:
        """Теневое сравнение решателя с базовым решением: согласия, расхождения и доля согласия (FR-OBS-012)."""
        entries = [e for e in self.query(point=point, mode="shadow", limit=limit) if not e.point.endswith("#outcome")]
        total = len(entries)
        agree = sum(1 for e in entries if e.answer and _agrees(e))
        with_answer = sum(1 for e in entries if e.answer and not e.answer.get("error"))
        return {
            "point": point,
            "entries": total,
            "answered": with_answer,
            "agree": agree,
            "disagree": with_answer - agree,
            "no_answer": total - with_answer,
            "agreement": round(agree / with_answer, 3) if with_answer else None,
        }

    def points(self) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT point, mode, decider, COUNT(*) AS n, AVG(latency_ms) AS latency FROM decision_ledger GROUP BY point, mode, decider ORDER BY point, mode"
        )
        return [dict(r) for r in rows]


def _agrees(entry: LedgerEntry) -> bool:
    answer = entry.answer or {}
    if "allowed" in answer:  # судья: «можно» согласно с базовым allow, «нельзя» — с ask / deny
        return bool(answer["allowed"]) == (entry.baseline == "allow")
    if "decision" in answer:
        return str(answer["decision"]) == entry.baseline
    return str(answer.get("action", "")) == entry.baseline


def _entry(row: Any) -> LedgerEntry:
    return LedgerEntry(
        row["id"],
        row["ts"],
        row["point"],
        row["mode"],
        row["decider"],
        json.loads(row["state"] or "{}"),
        json.loads(row["questions"] or "{}"),
        json.loads(row["answer"] or "{}"),
        row["action"],
        row["baseline"],
        json.loads(row["outcome"]) if row["outcome"] else None,
        row["latency_ms"],
        row["trace_id"],
        row["run_id"],
        row["task_id"],
        row["model"],
    )
