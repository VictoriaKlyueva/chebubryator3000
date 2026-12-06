"""Передача контекста между задачами (FR-CTX-014) и файл прогресса для долгих задач (FR-CORE-026).

Контекст — свойство задачи (ADR-0019). При переключении или сбросе создаётся артефакт передачи: цель, состояние,
решения, открытые вопросы, дословные критичные правила, указатели на источники — не только пересказ. Артефакт
переживает компакцию и хранится в ``handoffs`` и в файле. Файл прогресса — список шагов с признаком «пройдено»,
который ставится только после проверки.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chebubryator3000.core.context.items import CRITERIA, HUMAN, NOTICE, PLAN, RULE, Item
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.timeutil import iso, now

MAX_VERBATIM = 4_000


def build_handoff(*, task_title: str, goal: str, items: list[Item], pinned: list[Item] | None = None, decisions: list[dict[str, Any]] | None = None, open_questions: list[str] | None = None, sources: list[str] | None = None) -> str:
    """Артефакт передачи: факты берутся из типизированных элементов, правила — дословно."""
    lines = [f"# Передача задачи: {task_title}", "", "## Цель", goal.strip() or "—", ""]
    done = [item.text.strip() for item in items if item.kind == HUMAN][-6:]
    lines += ["## Обращения человека (последние, дословно)", *(f"- {text[:MAX_VERBATIM]}" for text in done), ""]
    decision_lines = [f"- {d.get('text') or d}" for d in decisions or []] or ["- (не зафиксированы)"]
    lines += ["## Решения", *decision_lines, ""]
    question_lines = [f"- {q}" for q in open_questions or []] or ["- (нет)"]
    lines += ["## Открытые вопросы", *question_lines, ""]
    verbatim = [item for item in (pinned or []) if item.kind in (RULE, CRITERIA, PLAN)]
    lines.append("## Критичные правила, критерии и план (дословно)")
    lines += [f"### {kind_title(item.kind)} ({item.source})\n{item.text.strip()[:MAX_VERBATIM]}" for item in verbatim] or ["- (нет)"]
    source_lines = [f"- {source}" for source in sources or []] or ["- (журнал событий задачи)"]
    lines += ["", "## Указатели на источники", *source_lines, ""]
    return "\n".join(lines)


def kind_title(kind: str) -> str:
    return {RULE: "Правила", CRITERIA: "Критерии приёмки", PLAN: "План", NOTICE: "Заметка"}.get(kind, kind)


def save_handoff(db: Database | None, *, task_id: str, run_id: str | None, content: str, path: Path | None = None) -> str:
    handoff_id = new_id("handoff")
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    if db is not None:
        db.execute("INSERT INTO handoffs (id, task_id, run_id, content, created_at) VALUES (?,?,?,?,?)", (handoff_id, task_id, run_id, content, now()))
    return handoff_id


def latest_handoff(db: Database | None, task_id: str) -> dict[str, Any] | None:
    if db is None:
        return None
    row = db.one("SELECT * FROM handoffs WHERE task_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id,))
    return dict(row) if row else None


@dataclass(slots=True)
class Step:
    text: str
    status: str = "pending"  # pending | in_progress | done
    evidence: str = ""


@dataclass(slots=True)
class ProgressFile:
    """Файл прогресса: «пройдено» ставится только проверкой (гейт или человек), не словами агента."""

    task_id: str
    steps: list[Step] = field(default_factory=list)

    @classmethod
    def parse(cls, task_id: str, text: str) -> ProgressFile:
        steps: list[Step] = []
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("- ["):
                continue
            mark, _, rest = line[3], line[4], line[6:].strip()
            if mark == "x":
                steps.append(Step(rest, "done", "перенесено из файла"))
            elif mark == ">":
                steps.append(Step(rest, "in_progress"))
            elif mark == " ":
                steps.append(Step(rest))
        return cls(task_id, steps)

    def render(self, title: str = "") -> str:
        head = [f"# Прогресс: {title or self.task_id}", ""]
        marks = {"done": "x", "in_progress": ">", "pending": " "}
        return "\n".join(head + [f"- [{marks[s.status]}] {s.text}" for s in self.steps]) + "\n"

    def __getitem__(self, index: int) -> Step:
        return self.steps[index]

    def __len__(self) -> int:
        return len(self.steps)

    def add(self, text: str, *, actor_verified: bool = False) -> int:
        for index, step in enumerate(self.steps):
            if step.text == text and step.status != "done":
                return index
        self.steps.append(Step(text))
        return len(self.steps) - 1

    def start(self, index: int) -> None:
        step = self.steps[index]
        if step.status != "done":
            step.status = "in_progress"

    def complete(self, index: int, *, evidence: str, verified: bool) -> bool:
        """Отметить «пройдено»: только после проверки; без подтверждения отметка не ставится (FR-CORE-026)."""
        if not verified or not evidence:
            return False
        self.steps[index].status = "done"
        self.steps[index].evidence = evidence
        return True

    def next_step(self) -> int | None:
        return next((index for index, step in enumerate(self.steps) if step.status != "done"), None)

    def item(self) -> Item:
        return Item("progress", self.render(), source="progress", trusted=True, pinned=False)


def progress_path(directory: Path, task_id: str) -> Path:
    return directory / f"{task_id}.md"


def read_progress(directory: Path, task_id: str) -> ProgressFile | None:
    path = progress_path(directory, task_id)
    if not path.is_file():
        return None
    return ProgressFile.parse(task_id, path.read_text("utf-8"))


def write_progress(directory: Path, progress: ProgressFile) -> Path:
    path = progress_path(directory, progress.task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = iso(now())
    path.write_text(f"<!-- обновлено ядром: {stamp}; «пройдено» ставит только проверка -->\n" + progress.render(), encoding="utf-8")
    return path


__all__ = ["ProgressFile", "Step", "build_handoff", "kind_title", "latest_handoff", "read_progress", "save_handoff", "write_progress"]
