"""Задача — центральная устойчивая сущность (ADR-0004): цель, критерии, исполнитель, статус, бюджет, история.

Жизненный цикл — по диаграмме состояний (diagrams/state-machines.drawio): Создана → Уточнена → Запланирована →
Назначена → В работе → Предложена → (гейт) → Выполнена; непройденный гейт → Доработка (ограниченно) → Блокирована.
«Выполнена» достижима только через пройденный терминальный гейт (I-03); переходы журналируются (FR-TASK-003).
Критерии приёмки — в held-out копии: меняет только человек или процесс поправки с независимым проверяющим (I-04).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from chebubryator3000.core.config import BudgetLimits
from chebubryator3000.core.errors import Chebubryator3000Error, HumanOnly, InvalidTransition, NotFound
from chebubryator3000.core.events import Actor, EventLog
from chebubryator3000.core.gateway.budgets import BudgetManager
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.paths import Home, write_text_atomic
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.timeutil import now

FREE_REQUEST = "free_request"
STEP_TASK = "step"  # скрытая подзадача агентного шага процедуры (ADR-0019): не видна на доске и не держит родителя


class TaskStatus(StrEnum):
    CREATED = "created"
    CLARIFIED = "clarified"
    PLANNED = "planned"
    ASSIGNED = "assigned"
    IN_PROGRESS = "in_progress"
    PROPOSED = "proposed"
    REWORK = "rework"
    BLOCKED = "blocked"
    DONE = "done"
    CANCELLED = "cancelled"
    FAILED = "failed"


ACTIVE_STATUSES: tuple[str, ...] = (
    TaskStatus.CREATED,
    TaskStatus.CLARIFIED,
    TaskStatus.PLANNED,
    TaskStatus.ASSIGNED,
    TaskStatus.IN_PROGRESS,
    TaskStatus.PROPOSED,
    TaskStatus.REWORK,
    TaskStatus.BLOCKED,
)

# Разрешённые переходы: {откуда: {куда: имя действия для журнала}}
TRANSITIONS: dict[str, dict[str, str]] = {
    # (составная задача может быть декомпозирована сразу — без отдельного уточнения)
    TaskStatus.CREATED: {TaskStatus.CLARIFIED: "define_criteria", TaskStatus.PLANNED: "decompose", TaskStatus.ASSIGNED: "assign", TaskStatus.CANCELLED: "cancel"},
    TaskStatus.CLARIFIED: {TaskStatus.PLANNED: "decompose", TaskStatus.ASSIGNED: "assign", TaskStatus.CANCELLED: "cancel"},
    TaskStatus.PLANNED: {TaskStatus.ASSIGNED: "assign", TaskStatus.CANCELLED: "cancel"},
    TaskStatus.ASSIGNED: {TaskStatus.IN_PROGRESS: "claim", TaskStatus.CANCELLED: "cancel"},
    TaskStatus.IN_PROGRESS: {
        TaskStatus.PROPOSED: "propose",
        TaskStatus.BLOCKED: "block",
        TaskStatus.CANCELLED: "cancel",
    },
    TaskStatus.PROPOSED: {
        TaskStatus.DONE: "gate_passed",
        TaskStatus.REWORK: "gate_failed",
        TaskStatus.BLOCKED: "attempts_exhausted",
        TaskStatus.CANCELLED: "cancel",
    },
    TaskStatus.REWORK: {TaskStatus.IN_PROGRESS: "return_to_step", TaskStatus.BLOCKED: "block", TaskStatus.CANCELLED: "cancel"},
    TaskStatus.BLOCKED: {TaskStatus.IN_PROGRESS: "human_continue", TaskStatus.CANCELLED: "cancel", TaskStatus.FAILED: "close"},
}

# Переходы, которые совершает только человек (диаграмма: «человек: продолжить / отменить / закрыть»).
HUMAN_TRANSITIONS: frozenset[tuple[str, str]] = frozenset(
    {
        (TaskStatus.BLOCKED, TaskStatus.IN_PROGRESS),
        (TaskStatus.BLOCKED, TaskStatus.FAILED),
        (TaskStatus.BLOCKED, TaskStatus.CANCELLED),
    }
)

PRIORITY_ORDER: dict[str, int] = {"urgent": 0, "high": 1, "normal": 2, "low": 3}


@dataclass(slots=True)
class Task:
    id: str
    kind: str
    title: str
    goal: str
    status: str
    project_id: str | None = None
    description: str = ""
    priority: str = "normal"
    deadline: float | None = None
    parent_id: str | None = None
    assignee_role: str | None = None
    assignee_kind: str | None = None
    assignee_id: str | None = None
    hidden: bool = False
    trigger: dict[str, Any] = field(default_factory=dict)
    created_by_kind: str = "human"
    created_by_id: str = "pr_owner"
    budget: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    procedure_run_id: str | None = None
    agency_declared: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    rework_count: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    @property
    def needs_human(self) -> bool:
        return self.status == TaskStatus.BLOCKED

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__slots__}  # type: ignore[attr-defined]

    @classmethod
    def from_row(cls, row: Any) -> Task:
        return cls(
            id=row["id"],
            kind=row["kind"],
            title=row["title"],
            goal=row["goal"],
            status=row["status"],
            project_id=row["project_id"],
            description=row["description"],
            priority=row["priority"],
            deadline=row["deadline"],
            parent_id=row["parent_id"],
            assignee_role=row["assignee_role"],
            assignee_kind=row["assignee_kind"],
            assignee_id=row["assignee_id"],
            hidden=bool(row["hidden"]),
            trigger=json.loads(row["trigger"] or "{}"),
            created_by_kind=row["created_by_kind"],
            created_by_id=row["created_by_id"],
            budget=json.loads(row["budget"] or "{}"),
            usage=json.loads(row["usage"] or "{}"),
            procedure_run_id=row["procedure_run_id"],
            agency_declared=row["agency_declared"],
            meta=json.loads(row["meta"] or "{}"),
            rework_count=int(row["rework_count"] or 0),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


@dataclass(slots=True)
class Criterion:
    id: str
    task_id: str
    position: int
    description: str
    verifier: dict[str, Any]
    status: str = "pending"  # pending | passed | failed
    held_out_ref: str = ""
    witness: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__slots__}  # type: ignore[attr-defined]


@dataclass(slots=True)
class ChangeSet:
    """Предложение изменений: diff артефактов + отчёт; единица ревью и интеграции (ADR-0009)."""

    id: str
    task_id: str | None
    author: Actor
    adapter: str = "agent"
    ref: str = ""
    base_ref: str = ""
    diff_ref: str = ""
    report: str = ""
    status: str = "proposed"  # proposed | approved | rejected | integrated
    review: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "author": self.author.to_dict(),
            "adapter": self.adapter,
            "ref": self.ref,
            "base_ref": self.base_ref,
            "diff_ref": self.diff_ref,
            "report": self.report,
            "status": self.status,
            "review": dict(self.review),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class TaskService:
    def __init__(self, db: Database, events: EventLog, *, home: Home | None = None, budgets: BudgetManager | None = None, notifications: Any | None = None) -> None:
        self.db = db
        self.events = events
        self.home = home
        self.budgets = budgets
        self.notifications = notifications  # лента уведомлений: назначение человеку и обсуждение (FR-TASK-007, FR-TEAM-005)

    # --- создание и чтение --------------------------------------------------------------------------------------
    def create(
        self,
        *,
        goal: str,
        session_id: str,
        actor: Actor,
        kind: str = FREE_REQUEST,
        title: str | None = None,
        project_id: str | None = None,
        description: str = "",
        trigger: dict[str, Any] | None = None,
        hidden: bool | None = None,
        parent_id: str | None = None,
        priority: str = "normal",
        deadline: float | None = None,
        assignee: tuple[str | None, str | None, str | None] = (None, "agent", None),
        budget: dict[str, Any] | None = None,
        agency: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> Task:
        """Создать задачу с указанием триггера (FR-TASK-001, FR-TASK-005). ``hidden`` по умолчанию у свободных запросов."""
        ts = now()
        task_id = new_id("task")
        is_hidden = (kind == FREE_REQUEST) if hidden is None else hidden
        self.db.execute(
            "INSERT INTO tasks (id, project_id, kind, title, goal, description, status, priority, deadline, parent_id,"
            " assignee_role, assignee_kind, assignee_id, hidden, trigger, created_by_kind, created_by_id, budget, usage,"
            " procedure_run_id, agency_declared, meta, rework_count, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'{}',?,?,?,?,?,?)",
            (
                task_id,
                project_id,
                kind,
                title or (goal.splitlines()[0][:120] if goal else title) or kind,
                goal,
                description,
                TaskStatus.CREATED,
                priority,
                deadline,
                parent_id,
                assignee[0],
                assignee[1],
                assignee[2],
                1 if is_hidden else 0,
                json.dumps(trigger or {"kind": "manual"}, ensure_ascii=False),
                actor.kind,
                actor.id,
                json.dumps(budget or {}, ensure_ascii=False),
                None,
                agency,
                json.dumps(meta or {}, ensure_ascii=False),
                0,
                ts,
                ts,
            ),
        )
        task = self.get(task_id) or Task(task_id, kind, title or goal, goal, TaskStatus.CREATED)
        self.events.append(
            "task",
            session_id,
            actor,
            {"kind": "created", "task": task.to_dict()},
            task_id=task_id,
        )
        if budget:
            self.set_budget(task_id, budget)
        self._notify_assignment(task, session_id)
        return task

    def _notify_assignment(self, task: Task, session_id: str) -> None:
        """Задача назначена человеку — она в его очереди (``list(assignee_id=…)``) и приходит уведомлением (FR-TASK-007)."""
        if self.notifications is None or task.hidden or task.assignee_kind != "human":
            return
        self.notifications.notify(
            "task_assigned",
            f"Задача «{task.title}» назначена вам: {task.goal[:200]}",
            session_id=session_id or None,
            task_id=task.id,
            data={"assignee_id": task.assignee_id, "assignee_role": task.assignee_role, "kind": task.kind},
        )

    def get(self, task_id: str | None) -> Task | None:
        row = self.db.one("SELECT * FROM tasks WHERE id = ?", (task_id,)) if task_id else None
        return Task.from_row(row) if row else None

    def require(self, task_id: str) -> Task:
        task = self.get(task_id)
        if task is None:
            raise NotFound(f"Задача {task_id} не найдена")
        return task

    def list(
        self,
        *,
        status: str | None = None,
        project_id: str | None = None,
        kind: str | None = None,
        assignee_id: str | None = None,
        hidden: bool | None = False,
        parent_id: str | None = None,
        limit: int = 200,
    ) -> list[Task]:
        """Очередь задач: по статусу, проекту, типу, исполнителю (FR-TASK-002). ``hidden=None`` — все."""
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if assignee_id:
            clauses.append("(assignee_id = ? OR (assignee_id IS NULL AND assignee_kind = ?))")
            params += [assignee_id, assignee_id]
        if hidden is not None:
            clauses.append("hidden = ?")
            params.append(1 if hidden else 0)
        if parent_id is not None:
            if parent_id:
                clauses.append("parent_id = ?")
                params.append(parent_id)
            else:
                clauses.append("parent_id IS NULL")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.query(f"SELECT * FROM tasks{where} ORDER BY created_at DESC LIMIT ?", [*params, limit])
        tasks = [Task.from_row(r) for r in rows]
        return sorted(tasks, key=lambda t: (PRIORITY_ORDER.get(t.priority, 2), -t.created_at))

    def board(self, project_id: str | None = None) -> dict[str, list[dict[str, Any]]]:
        """Доска: задачи по статусам."""
        out: dict[str, list[dict[str, Any]]] = {s.value: [] for s in TaskStatus}
        for task in self.list(project_id=project_id, hidden=False, limit=500):
            out[task.status].append(task.to_dict())
        return out

    def update(self, task_id: str, actor: Actor, *, session_id: str = "", **fields: Any) -> Task:
        """Обновить поля задачи (кроме статуса — он меняется только через ``transition``)."""
        before = self.require(task_id)
        json_fields = {"description", "goal", "title", "priority", "deadline", "assignee_role", "assignee_kind", "assignee_id", "meta", "usage", "agency_declared", "procedure_run_id"}
        sets, params = [], []
        for key, value in fields.items():
            if key in json_fields:
                sets.append(f"{key} = ?")
                params.append(json.dumps(value, ensure_ascii=False) if key in ("meta", "usage") else value)
        if sets:
            sets.append("updated_at = ?")
            params += [now(), task_id]
            self.db.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", params)
        updated = self.require(task_id)
        if (updated.assignee_kind, updated.assignee_id) != (before.assignee_kind, before.assignee_id):  # новое назначение — новое уведомление
            self._notify_assignment(updated, session_id)
        return updated

    # --- жизненный цикл -------------------------------------------------------------------------------------------
    def can_transition(self, status: str, target: str) -> bool:
        return target in TRANSITIONS.get(status, {})

    def transition(
        self,
        task_id: str,
        target: str,
        actor: Actor,
        *,
        session_id: str = "",
        reason: str = "",
        gate_result_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> Task:
        """Перевести задачу в статус; недопустимый переход отклоняется, каждый переход журналируется (FR-TASK-003)."""
        task = self.require(task_id)
        action = TRANSITIONS.get(task.status, {}).get(target)
        if action is None:
            allowed = ", ".join(TRANSITIONS.get(task.status, {})) or "—"
            raise InvalidTransition(
                f"Недопустимый переход задачи: {task.status} → {target} (допустимо: {allowed})",
                details={"from": task.status, "to": target, "task_id": task_id},
            )
        if (task.status, target) in HUMAN_TRANSITIONS and actor.kind not in ("human", "system"):
            raise HumanOnly(f"Переход «{action}» совершает только человек", code="policy.human-only", details={"from": task.status, "to": target})
        if target == TaskStatus.CANCELLED and actor.kind == "agent":
            raise HumanOnly("Отменить задачу может только человек", code="policy.human-only")
        gate: dict[str, Any] | None = None
        if target == TaskStatus.DONE:
            gate = self._require_passed_gate(task, gate_result_id)
        ts = now()
        rework = task.rework_count + (1 if target == TaskStatus.REWORK else 0)
        with self.db.transaction():
            self.db.execute("UPDATE tasks SET status = ?, rework_count = ?, updated_at = ? WHERE id = ?", (target, rework, ts, task_id))
            self.events.append(
                "task",
                session_id,
                actor,
                {"kind": "transition", "from": task.status, "to": target, "action": action, "reason": reason, "gate": gate, "detail": detail or {}},
                task_id=task_id,
            )
        if target == TaskStatus.DONE and task.parent_id:
            self._settle_parent(task.parent_id, actor, session_id)
        return self.require(task_id)

    def _settle_parent(self, parent_id: str, actor: Actor, session_id: str) -> None:
        """Последняя подзадача выполнена: родитель, чей гейт уже пройден, закрывается следом (FR-TASK-004)."""
        parent = self.get(parent_id)
        if parent is None or parent.status != TaskStatus.PROPOSED or parent.kind == STEP_TASK:
            return
        kids = [child for child in self.children(parent_id) if child.kind != STEP_TASK]
        if not kids or any(child.status != TaskStatus.DONE for child in kids):
            return
        try:
            self.transition(parent_id, TaskStatus.DONE, actor, session_id=session_id, reason="подзадачи выполнены")
        except Chebubryator3000Error:
            pass  # своего свежего пройденного гейта у родителя нет — решение остаётся человеку

    def _require_passed_gate(self, task: Task, gate_result_id: str | None) -> dict[str, Any]:
        """«Выполнена» — только через пройденный терминальный гейт не старше последнего предложения (I-03, FR-FLOW-004);
        родитель с открытыми подзадачами не закрывается, даже если его собственный гейт пройден (FR-TASK-004)."""
        open_children = self.open_children(task.id)
        if open_children:
            raise InvalidTransition(
                "Родитель не «Выполнен», пока есть открытые подзадачи: " + "; ".join(f"{child.title} — {child.status}" for child in open_children[:5]),
                code="task.open-children",
                details={"task_id": task.id, "children": [child.id for child in open_children]},
            )
        allowed = task.meta.get("c0_allowed_by_human")
        if task.meta.get("control") == "C0" and allowed:
            return {"verifier": "self-report", "level": "C0", "allowed_by": allowed}
        since = float(task.meta.get("proposed_at") or 0) - 0.001
        row = None
        if gate_result_id:
            row = self.db.one("SELECT * FROM gate_results WHERE id = ? AND task_id = ?", (gate_result_id, task.id))
        if row is None:
            row = self.db.one(
                "SELECT * FROM gate_results WHERE task_id = ? AND result = 'pass' AND created_at >= ? ORDER BY created_at DESC LIMIT 1",
                (task.id, since),
            )
        if row is None or float(row["created_at"]) < since:
            raise InvalidTransition(
                f"Задача не становится «Выполнена» без пройденного гейта: у задачи {task.id} нет свежей пройденной проверки",
                code="task.gate-required",
                details={"task_id": task.id},
            )
        return {
            "gate_result_id": row["id"],
            "verifier": json.loads(row["verifier"] or "{}"),
            "actor": {"kind": row["actor_kind"], "id": row["actor_id"]},
        }

    def apply_gate_result(
        self,
        task_id: str,
        *,
        passed: bool,
        verifier: dict[str, Any],
        actor: Actor,
        session_id: str = "",
        node_id: str | None = None,
        run_id: str | None = None,
        evidence_ref: str | None = None,
        detail: dict[str, Any] | None = None,
        max_rework: int = 3,
        changeset_id: str | None = None,
        trace_id: str | None = None,
    ) -> Task:
        """Записать результат гейта и применить lifecycle: пройден → «Выполнена»; нет → «Доработка», затем «Блокирована»."""
        task = self.require(task_id)
        if task.status != TaskStatus.PROPOSED:
            raise InvalidTransition(f"Гейт применяется к предложенной задаче, а не к {task.status}", code="task.gate-not-proposed")
        result_id = new_id("gate")
        self.db.execute(
            "INSERT INTO gate_results (id, task_id, changeset_id, run_id, node_id, verifier, result, evidence_ref, detail,"
            " actor_kind, actor_id, trace_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                result_id,
                task_id,
                changeset_id,
                run_id,
                node_id,
                json.dumps(verifier, ensure_ascii=False),
                "pass" if passed else "fail",
                evidence_ref,
                json.dumps(detail or {}, ensure_ascii=False),
                actor.kind,
                actor.id,
                trace_id,
                now(),
            ),
        )
        self.events.append(
            "gate",
            session_id,
            actor,
            {"kind": "result", "task_id": task_id, "gate_result_id": result_id, "node_id": node_id, "passed": passed, "verifier": verifier, "detail": detail or {}},
            task_id=task_id,
            run_id=run_id,
            trace_id=trace_id,
        )
        if passed:
            return self.transition(task_id, TaskStatus.DONE, actor, session_id=session_id, gate_result_id=result_id, reason="гейт пройден")
        if task.rework_count + 1 < max_rework:
            return self.transition(task_id, TaskStatus.REWORK, actor, session_id=session_id, reason="гейт не пройден", detail=detail)
        return self.transition(task_id, TaskStatus.BLOCKED, actor, session_id=session_id, reason="исчерпаны попытки доработки", detail=detail)

    def gate_results(self, task_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.query("SELECT * FROM gate_results WHERE task_id = ? ORDER BY created_at", (task_id,))]

    # --- предложения изменений ------------------------------------------------------------------------------------
    def propose(
        self,
        task_id: str,
        actor: Actor,
        *,
        session_id: str = "",
        report: str = "",
        adapter: str = "agent",
        ref: str = "",
        base_ref: str = "",
        diff_ref: str = "",
        status: str = TaskStatus.IN_PROGRESS,
    ) -> tuple[Task, ChangeSet]:
        """Предложение изменений → статус «Предложена» (ChangeSet — единица ревью и интеграции)."""
        task = self.require(task_id)
        if task.status == TaskStatus.PROPOSED:
            task = self.transition(task_id, TaskStatus.REWORK, actor, session_id=session_id, reason="повторное предложение без проверки")
            task = self.transition(task_id, TaskStatus.IN_PROGRESS, actor, session_id=session_id, reason="доработка")
        elif task.status != status:
            task = self._move_to(task, status, actor, session_id)
        changeset_id = new_id("changeset")
        ts = now()
        self.db.execute(
            "INSERT INTO changesets (id, task_id, author_kind, author_id, adapter, ref, base_ref, diff_ref, report, status, review, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?, 'proposed', '{}', ?, ?)",
            (changeset_id, task_id, actor.kind, actor.id, adapter, ref, base_ref, diff_ref, report, ts, ts),
        )
        current = self.require(task_id)
        self.update(task_id, actor, meta={**current.meta, "proposed_at": ts, "proposed_changeset": changeset_id})
        moved = self.transition(task_id, TaskStatus.PROPOSED, actor, session_id=session_id, reason="есть предложение изменений")
        changeset = self.changeset(changeset_id) or ChangeSet(changeset_id, task_id, actor, adapter)
        return moved, changeset

    def _move_to(self, task: Task, target: str, actor: Actor, session_id: str) -> Task:
        """Довести задачу до нужного статуса по разрешённым переходам (для простых задач — Created → Assigned → In progress)."""
        order = [TaskStatus.CREATED, TaskStatus.CLARIFIED, TaskStatus.PLANNED, TaskStatus.ASSIGNED, TaskStatus.IN_PROGRESS]
        if target != TaskStatus.IN_PROGRESS:
            return self.transition(task.id, target, actor, session_id=session_id)
        while task.status != target:
            nxt = TaskStatus.ASSIGNED if task.status in (TaskStatus.CREATED, TaskStatus.CLARIFIED, TaskStatus.PLANNED) else target
            task = self.transition(task.id, nxt, actor, session_id=session_id)
        return task

    def start(self, task_id: str, actor: Actor, *, session_id: str = "") -> Task:
        """Взять в работу (любой интерфейс): Created/Clarified/Planned → Assigned → In progress."""
        return self._move_to(self.require(task_id), TaskStatus.IN_PROGRESS, actor, session_id)

    def changeset(self, changeset_id: str) -> ChangeSet | None:
        row = self.db.one("SELECT * FROM changesets WHERE id = ?", (changeset_id,)) if changeset_id else None
        return _changeset(row) if row else None

    def changesets(self, task_id: str) -> list[ChangeSet]:
        return [_changeset(r) for r in self.db.query("SELECT * FROM changesets WHERE task_id = ? ORDER BY created_at", (task_id,))]

    def set_changeset_status(self, changeset_id: str, status: str, review: dict[str, Any] | None = None) -> ChangeSet:
        """Ревью и интеграция предложения изменений — люди и агенты по одним проектным правилам (FR-TEAM-001, FR-TEAM-004)."""
        self.db.execute(
            "UPDATE changesets SET status = ?, review = ?, updated_at = ? WHERE id = ?",
            (status, json.dumps(review or {}, ensure_ascii=False), now(), changeset_id),
        )
        found = self.changeset(changeset_id)
        if found is None:
            raise NotFound(f"Предложение изменений {changeset_id} не найдено")
        return found

    # --- критерии приёмки (held-out) ------------------------------------------------------------------------------
    def criteria(self, task_id: str) -> list[Criterion]:
        rows = self.db.query("SELECT * FROM acceptance_criteria WHERE task_id = ? ORDER BY position", (task_id,))
        return [
            Criterion(
                r["id"], r["task_id"], r["position"], r["description"], json.loads(r["verifier"] or "{}"), r["status"], r["held_out_ref"] or "",
                json.loads(r["witness"] or "{}"), r["created_at"], r["updated_at"],
            )
            for r in rows
        ]

    def set_criteria(self, task_id: str, criteria: list[dict[str, Any]], actor: Actor, *, session_id: str = "") -> list[Criterion]:
        """Определить критерии приёмки. Повторное изменение — только человеку; агент проходит через поправку (I-04)."""
        task = self.require(task_id)
        existing = self.criteria(task_id)
        if existing and actor.kind not in ("human", "system"):
            raise HumanOnly(
                "Критерии приёмки уже определены и хранятся в held-out; агент меняет их только через процесс поправки",
                code="policy.human-only",
                details={"task_id": task_id},
            )
        if not existing and actor.kind == "agent" and not task.meta.get("criteria_by_agent_allowed"):
            raise HumanOnly("Критерии приёмки определяет человек (held-out)", code="policy.human-only", details={"task_id": task_id})
        ts = now()
        with self.db.transaction():
            self.db.execute("DELETE FROM acceptance_criteria WHERE task_id = ?", (task_id,))
            for position, item in enumerate(criteria):
                cid = item.get("id") or new_id("criterion")
                self.db.execute(
                    "INSERT INTO acceptance_criteria (id, task_id, position, description, verifier, status, held_out_ref, witness, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        cid, task_id, position, str(item.get("description", "")), json.dumps(item.get("verifier") or {}, ensure_ascii=False),
                        "pending", f"heldout://{task_id}", json.dumps(item.get("witness") or {}, ensure_ascii=False), ts, ts,
                    ),
                )
        self._write_heldout(task_id)
        self.events.append("task", session_id, actor, {"kind": "criteria_defined", "task_id": task_id, "count": len(criteria)}, task_id=task_id)
        if task.status == TaskStatus.CREATED:
            self.transition(task_id, TaskStatus.CLARIFIED, actor, session_id=session_id, reason="определены критерии приёмки")
        return self.criteria(task_id)

    def propose_criteria_amendment(self, task_id: str, criteria: list[dict[str, Any]], actor: Actor, *, session_id: str = "") -> str:
        """Агент предлагает поправку критериев; применить её может только независимый человек (ADR-0010)."""
        amendment_id = new_id("criterion")
        task = self.require(task_id)
        amendments = dict(task.meta.get("amendments") or {})
        amendments[amendment_id] = {"criteria": criteria, "proposed_by": actor.to_dict(), "at": now(), "status": "proposed"}
        self.update(task_id, actor, meta={**task.meta, "amendments": amendments})
        self.events.append("task", session_id, actor, {"kind": "criteria_amendment_proposed", "task_id": task_id, "amendment_id": amendment_id}, task_id=task_id)
        return amendment_id

    def apply_criteria_amendment(self, task_id: str, amendment_id: str, actor: Actor, *, session_id: str = "") -> list[Criterion]:
        task = self.require(task_id)
        if actor.kind not in ("human", "system"):
            raise HumanOnly("Поправку критериев применяет только человек", code="policy.human-only")
        amendment = (task.meta.get("amendments") or {}).get(amendment_id)
        if not amendment:
            raise NotFound(f"Поправка {amendment_id} не найдена")
        result = self.set_criteria(task_id, amendment["criteria"], actor, session_id=session_id)
        amendments = dict(task.meta.get("amendments") or {})
        amendments[amendment_id] = {**amendment, "status": "applied", "applied_by": actor.to_dict(), "applied_at": now()}
        self.update(task_id, actor, meta={**self.require(task_id).meta, "amendments": amendments})
        return result

    def _write_heldout(self, task_id: str) -> None:
        """Held-out копия критериев — файл вне рабочей области, агенту на запись недоступен (FR-TASK-011)."""
        if self.home is None:
            return
        path = self.home.heldout_dir / f"{task_id}.json"
        if path.exists():
            path.chmod(0o644)  # атрибут «только чтение» нужно снять перед заменой (Windows)
        write_text_atomic(path, json.dumps([c.to_dict() for c in self.criteria(task_id)], ensure_ascii=False, indent=2))
        try:
            path.chmod(0o444)  # «только чтение» — дополнительный барьер; главный барьер — права на уровне ядра
        except OSError:
            pass

    def heldout_path(self, task_id: str) -> Path | None:
        return self.home.heldout_dir / f"{task_id}.json" if self.home else None

    # --- декомпозиция и зависимости ---------------------------------------------------------------------------------
    def decompose(self, parent_id: str, actor: Actor, *, session_id: str, mode: str, children: list[dict[str, Any]]) -> list[Task]:
        """Декомпозиция: подзадачи с тем же жизненным циклом; родитель → «Запланирована» (FR-TASK-004)."""
        parent = self.require(parent_id)
        created: list[Task] = []
        for child in children:
            task = self.create(
                goal=child["goal"],
                session_id=session_id,
                actor=actor,
                kind=child.get("kind", parent.kind),
                title=child.get("title"),
                project_id=parent.project_id,
                description=child.get("description", ""),
                trigger={"kind": "decomposition", "mode": mode, "parent": parent_id},
                hidden=child.get("hidden", parent.hidden),
                parent_id=parent_id,
                priority=child.get("priority", parent.priority),
                assignee=child.get("assignee", (None, "agent", None)),
                meta=child.get("meta"),
            )
            for blocked in child.get("blocked_by", []):
                self.add_dependency(task.id, blocked)
            created.append(task)
        siblings = [*(parent.meta.get("children") or []), *[t.id for t in created]]  # повторный разбор дополняет список, а не затирает
        self.update(parent_id, actor, meta={**parent.meta, "decomposition": mode, "children": siblings})
        if parent.status in (TaskStatus.CREATED, TaskStatus.CLARIFIED):
            self.transition(parent_id, TaskStatus.PLANNED, actor, session_id=session_id, reason=f"декомпозиция ({mode})")
        return created

    def add_dependency(self, task_id: str, blocked_by: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO task_dependencies (task_id, blocked_by) VALUES (?,?)", (task_id, blocked_by))

    def dependencies(self, task_id: str) -> list[Task]:
        return [
            t
            for row in self.db.query("SELECT blocked_by FROM task_dependencies WHERE task_id = ?", (task_id,))
            if (t := self.get(row["blocked_by"])) is not None
        ]

    def is_ready(self, task_id: str) -> bool:
        return all(not dep.is_active for dep in self.dependencies(task_id))

    def children(self, task_id: str) -> list[Task]:
        return self.list(parent_id=task_id, hidden=None)

    def open_children(self, task_id: str) -> list[Task]:
        """Открытые подзадачи, удерживающие родителя: задачи декомпозиции — видимые и скрытые, но не служебные подзадачи шагов процедуры."""
        return [child for child in self.children(task_id) if child.kind != STEP_TASK and child.is_active]

    def aggregate_status(self, task_id: str) -> str:
        """Агрегированный статус родителя: родитель не «Выполнен», пока есть открытые подзадачи."""
        kids = [child for child in self.children(task_id) if child.kind != STEP_TASK]
        if not kids:
            return self.require(task_id).status
        if all(k.status == TaskStatus.DONE for k in kids):
            return TaskStatus.DONE
        if all(k.status in (TaskStatus.DONE, TaskStatus.CANCELLED, TaskStatus.FAILED) for k in kids):
            return TaskStatus.FAILED
        if any(k.status == TaskStatus.BLOCKED for k in kids):
            return TaskStatus.BLOCKED
        return TaskStatus.IN_PROGRESS

    # --- обсуждение ----------------------------------------------------------------------------------------------------
    def add_comment(self, task_id: str, body: str, actor: Actor, *, session_id: str = "", changeset_id: str | None = None) -> dict[str, Any]:
        ts = now()
        cid = new_id("comment")
        self.db.execute(
            "INSERT INTO comments (id, task_id, changeset_id, author_kind, author_id, author_name, body, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (cid, task_id, changeset_id, actor.kind, actor.id, actor.name, body, ts),
        )
        self.events.append("message", session_id, actor, {"kind": "comment", "task_id": task_id, "changeset_id": changeset_id, "content": body}, task_id=task_id)
        task = self.require(task_id)
        if self.notifications is not None and not task.hidden and actor.kind != "human" and actor.id != (task.assignee_id or task.assignee_role):  # в ленту владельца — чужие комментарии к задаче (FR-TEAM-005); свои и исполнителя — нет
            self.notifications.notify(
                "task_comment",
                f"{actor.name or actor.id}: {body[:200]}",
                session_id=session_id or None,
                task_id=task_id,
                data={"comment_id": cid, "changeset_id": changeset_id, "author": actor.to_dict()},
            )
        return {"id": cid, "task_id": task_id, "changeset_id": changeset_id, "author": actor.to_dict(), "body": body, "created_at": ts}

    def comments(self, task_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.query("SELECT * FROM comments WHERE task_id = ? ORDER BY created_at", (task_id,))]

    # --- бюджет задачи -------------------------------------------------------------------------------------------------
    def set_budget(self, task_id: str, budget: dict[str, Any], *, source: str = "task") -> None:
        """Бюджет задачи: суммарный расход всех ходов; при исчерпании задача останавливается (FR-TASK-009)."""
        if self.budgets is None or not budget:
            return
        self.budgets.set_limits("task", task_id, BudgetLimits(**{k: v for k, v in budget.items() if k in ("tokens", "money", "steps", "seconds", "soft_ratio", "period")}), source=source)

    def history(self, task_id: str) -> list[dict[str, Any]]:
        """История задачи из журнала: каждое изменение связано с субъектом, ролью, задачей и предложением (FR-TEAM-007)."""
        return [e.to_dict() for e in self.events.for_task(task_id)]


def _changeset(row: Any) -> ChangeSet:
    return ChangeSet(
        row["id"],
        row["task_id"],
        Actor(row["author_kind"], row["author_id"]),
        row["adapter"],
        row["ref"],
        row["base_ref"],
        row["diff_ref"],
        row["report"],
        row["status"],
        json.loads(row["review"] or "{}"),
        row["created_at"],
        row["updated_at"],
    )
