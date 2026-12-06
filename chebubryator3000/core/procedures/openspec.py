"""OpenSpec — первый поддерживаемый формат «спецификации и задачи как файлы репозитория» (FR-FW-024, FR-FW-025, FR-FW-026,
FR-FW-027, FR-TASK-013, FR-TASK-014; ADR-0024, ADR-0018).

Раскладка в проекте::

    openspec/specs/<возможность>/spec.md                     основная спека: ## Requirements → ### Requirement: … → #### Scenario: …
    openspec/changes/<изменение>/proposal.md                 зачем и что меняется (## Why, ## What Changes)
    openspec/changes/<изменение>/design.md                   решения и альтернативы
    openspec/changes/<изменение>/tasks.md                    задачи с иерархическими чекбоксами (1., 1.1)
    openspec/changes/<изменение>/specs/<возможность>/spec.md  дельты: ADDED / MODIFIED / REMOVED / RENAMED

Всё разбирается детерминированно, без модели: парсер даёт задачи и объекты трассировки «требование ↔ изменение ↔ задача ↔
проверка»; проверка даёт типизированный отчёт; архив сливает дельты в основные спеки. Чекбокс «пройдено» ставит только
проверка: правка файла человеком попадает в журнал как заявление, а не как факт (FR-TASK-014).
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from chebubryator3000.core.errors import Chebubryator3000Error, NotFound
from chebubryator3000.core.gates import render_report
from chebubryator3000.core.events import Actor, EventLog
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.tasks import TaskStatus
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.timeutil import now
from chebubryator3000.core.tools.base import ToolContext

log = get_logger("openspec")

ADDED, MODIFIED, REMOVED, RENAMED = "ADDED", "MODIFIED", "REMOVED", "RENAMED"
OPERATIONS: tuple[str, ...] = (ADDED, MODIFIED, REMOVED, RENAMED)
SPECS = Path("openspec") / "specs"
CHANGES = Path("openspec") / "changes"
ARCHIVE = CHANGES / "archive"
REQUIREMENTS = "Requirements"
TASK_KIND = "openspec.task"
TAIL = 2_000

_SECTION = re.compile(r"^##\s+(.+?)\s*$")
_OPERATION = re.compile(r"^(ADDED|MODIFIED|REMOVED|RENAMED)\s+Requirements?$", re.I)
_REQUIREMENT = re.compile(r"^###\s+Requirement:\s*(.+?)\s*$", re.I)
_SCENARIO = re.compile(r"^####\s+Scenario:\s*(.+?)\s*$", re.I)
_RENAMED = re.compile(r"^[-*]\s*\*\*(FROM|TO)\*\*\s*:\s*`?([^`]+?)`?\s*$", re.I)
_TASK = re.compile(r"^(\s*)[-*]\s+\[( |x|X)\]\s+(.*?)\s*$")
_NUMBERED = re.compile(r"^(\d+(?:\.\d+)*)[.)]?\s+(.*)$")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_EXPLICIT = re.compile(r"(?:→|->|\breq:|\brequirement:)\s*\[?([^\]\n]+?)\]?\s*$", re.I)


# --- модель -------------------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class Scenario:
    name: str
    text: str

    @property
    def complete(self) -> bool:
        return "WHEN" in self.text and "THEN" in self.text

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "text": self.text, "complete": self.complete}


@dataclass(slots=True)
class Requirement:
    name: str
    text: str
    scenarios: list[Scenario] = field(default_factory=list)

    @property
    def testable(self) -> bool:
        return "SHALL" in self.text

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "text": self.text, "testable": self.testable, "scenarios": [scenario.to_dict() for scenario in self.scenarios]}

    def render(self) -> str:
        blocks = [f"### Requirement: {self.name}", self.text.strip(), ""]
        for scenario in self.scenarios:
            blocks += [f"#### Scenario: {scenario.name}", scenario.text.strip(), ""]
        return "\n".join(blocks).rstrip() + "\n"


@dataclass(slots=True)
class Delta:
    capability: str
    operation: str
    requirement: Requirement
    renamed_from: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"capability": self.capability, "operation": self.operation, **self.requirement.to_dict(), "renamed_from": self.renamed_from}


@dataclass(slots=True)
class TaskItem:
    id: str
    text: str
    done: bool
    line: int
    group: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "text": self.text, "done": self.done, "line": self.line, "group": self.group}


@dataclass(slots=True)
class Change:
    name: str
    path: Path
    proposal: str = ""
    design: str = ""
    tasks: list[TaskItem] = field(default_factory=list)
    deltas: list[Delta] = field(default_factory=list)

    @property
    def archived(self) -> bool:
        return ARCHIVE in self.path.parents

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "path": str(self.path), "archived": self.archived, "tasks": [task.to_dict() for task in self.tasks], "deltas": [delta.to_dict() for delta in self.deltas]}


# --- парсер (детерминированный) -----------------------------------------------------------------------------------------


def parse_requirements(text: str, *, section: str | None = None) -> list[tuple[str | None, Requirement]]:
    """Требования текста спеки: (операция дельты или None, требование). ``section`` ограничивает разделом ``## …``
    (для основной спеки — «Requirements»)."""
    items: list[tuple[str | None, str | None, Requirement]] = []
    current_section: str | None = None
    operation: str | None = None
    requirement: Requirement | None = None
    scenario: Scenario | None = None
    requirement_body: list[str] = []
    scenario_body: list[str] = []

    def close_scenario() -> None:
        nonlocal scenario
        if scenario is not None:
            scenario.text = "\n".join(scenario_body).strip()
        scenario_body.clear()
        scenario = None

    def close_requirement() -> None:
        nonlocal requirement
        close_scenario()
        if requirement is not None:
            requirement.text = "\n".join(requirement_body).strip()
            items.append((current_section, operation, requirement))
        requirement_body.clear()
        requirement = None

    for line in text.splitlines():
        if line.startswith("## ") and not line.startswith("### "):
            close_requirement()
            header = _SECTION.match(line)
            current_section = header.group(1).strip() if header else None
            named = _OPERATION.match(current_section or "")
            operation = named.group(1).upper() if named else None
            continue
        header = _REQUIREMENT.match(line)
        if header:
            close_requirement()
            requirement = Requirement(header.group(1).strip(), "", [])
            continue
        if requirement is None:
            continue
        header = _SCENARIO.match(line)
        if header:
            close_scenario()
            scenario = Scenario(header.group(1).strip(), "")
            requirement.scenarios.append(scenario)
            continue
        (scenario_body if scenario is not None else requirement_body).append(line)
    close_requirement()
    return [(op, item) for where, op, item in items if section is None or where == section]


def parse_renamed(text: str) -> list[tuple[str, str]]:
    """Пары «FROM → TO» раздела RENAMED."""
    pairs: list[tuple[str, str]] = []
    source: str | None = None
    inside = False
    for line in text.splitlines():
        if line.startswith("## ") and not line.startswith("### "):
            inside = bool(_OPERATION.match(line[3:].strip())) and line[3:].strip().upper().startswith(RENAMED)
            continue
        match = _RENAMED.match(line.strip()) if inside else None
        if match is None:
            continue
        if match.group(1).upper() == "FROM":
            source = match.group(2).strip()
        elif source is not None:
            pairs.append((source, match.group(2).strip()))
            source = None
    return pairs


def parse_tasks(text: str) -> list[TaskItem]:
    """Задачи ``tasks.md``: чекбоксы ``- [ ] 1.1 Текст``; группа — ближайший заголовок ``## 1. Группа``."""
    items: list[TaskItem] = []
    group = ""
    for number, line in enumerate(text.splitlines(), start=1):
        if line.startswith("#"):
            group = line.lstrip("#").strip()
            continue
        match = _TASK.match(line)
        if match is None:
            continue
        body = match.group(3)
        numbered = _NUMBERED.match(body)
        if numbered:
            ident, body_text = numbered.group(1), numbered.group(2).strip()
        else:
            ident, body_text = f"L{number}", body.strip()
        items.append(TaskItem(ident, body_text, match.group(2).lower() == "x", number, group))
    return items


def parse_delta_file(text: str, capability: str) -> list[Delta]:
    """Дельты одной возможности: заголовки разделов задают операцию; RENAMED — парами FROM/TO или заголовком с FROM в тексте."""
    deltas: list[Delta] = []
    renamed = parse_renamed(text)
    for operation, requirement in parse_requirements(text):
        if operation is None:
            continue
        if operation == RENAMED:
            match = next((_RENAMED.match(line.strip()) for line in requirement.text.splitlines() if line.upper().lstrip("-* ").startswith("**FROM**")), None)
            source = match.group(2).strip() if match else None
            renamed = [pair for pair in renamed if pair[1] != requirement.name]
            deltas.append(Delta(capability, RENAMED, requirement, source))
            continue
        deltas.append(Delta(capability, operation, requirement))
    deltas.extend(Delta(capability, RENAMED, Requirement(target, f"Переименовано с «{source}»"), source) for source, target in renamed)
    return deltas


def parse_proposal(text: str) -> dict[str, str]:
    """Разделы proposal.md по заголовкам ``##``: имя → текст."""
    sections: dict[str, str] = {}
    current: str | None = None
    body: list[str] = []
    for line in text.splitlines():
        header = _SECTION.match(line) if line.startswith("## ") and not line.startswith("### ") else None
        if header:
            if current is not None:
                sections[current] = "\n".join(body).strip()
            current, body = header.group(1).strip(), []
            continue
        if current is not None:
            body.append(line)
    if current is not None:
        sections[current] = "\n".join(body).strip()
    return sections


# --- чтение изменения ---------------------------------------------------------------------------------------------------


def safe_name(name: str) -> str:
    if not _NAME.match(name or ""):
        raise Chebubryator3000Error(f"Недопустимое имя изменения «{name}»: буквы, цифры, «.», «_», «-»", code="openspec.bad-name")
    return name


def _text(path: Path) -> str:
    return path.read_text("utf-8", errors="replace") if path.is_file() else ""


def read_change(root: Path | str, name: str) -> Change:
    """Прочитать изменение из файлов: предложение, дизайн, задачи и дельты."""
    safe_name(name)
    base = Path(root).resolve()
    path = next((candidate for candidate in (base / CHANGES / name, base / ARCHIVE / name, *sorted((base / ARCHIVE).glob(f"*-{name}"), reverse=True)) if candidate.is_dir()), None)
    if path is None:
        raise NotFound(f"Изменение «{name}» не найдено в {base / CHANGES}", code="openspec.change-not-found")
    change = Change(name, path, _text(path / "proposal.md"), _text(path / "design.md"), parse_tasks(_text(path / "tasks.md")))
    for spec in sorted((path / "specs").rglob("spec.md")) if (path / "specs").is_dir() else []:
        capability = spec.parent.relative_to(path / "specs").as_posix()
        change.deltas.extend(parse_delta_file(_text(spec), capability))
    return change


def list_changes(root: Path | str) -> list[dict[str, Any]]:
    base = Path(root).resolve()
    active = sorted(child.name for child in (base / CHANGES).iterdir() if child.is_dir() and child.name != "archive") if (base / CHANGES).is_dir() else []
    archived = sorted(child.name for child in (base / ARCHIVE).iterdir() if child.is_dir()) if (base / ARCHIVE).is_dir() else []
    return [{"name": name, "archived": False} for name in active] + [{"name": name, "archived": True} for name in archived]


def main_requirements(root: Path | str) -> dict[tuple[str, str], Requirement]:
    """Требования основных спек: (возможность, имя) → требование."""
    result: dict[tuple[str, str], Requirement] = {}
    base = Path(root).resolve() / SPECS
    for spec in sorted(base.rglob("spec.md")) if base.is_dir() else []:
        capability = spec.parent.relative_to(base).as_posix()
        for _operation, requirement in parse_requirements(_text(spec), section=REQUIREMENTS):
            result[(capability, requirement.name)] = requirement
    return result


# --- проверка -----------------------------------------------------------------------------------------------------------


def _issue(code: str, message: str, path: str = "", line: int = 0, severity: str = "error") -> dict[str, Any]:
    return {"code": code, "severity": severity, "path": path, "line": line, "message": message}


def _labeled(severity: str, strict: bool) -> str:
    """В строгом режиме предупреждение становится ошибкой."""
    return "error" if strict and severity == "warning" else severity


def validate_change(root: Path | str, name: str, *, strict: bool = True) -> dict[str, Any]:
    """Типизированный отчёт проверки (эквивалент ``openspec validate --strict --json``): ошибки, предупреждения, итоги."""
    safe_name(name)
    base = Path(root).resolve()
    issues: list[dict[str, Any]] = []
    totals = {"requirements": 0, "scenarios": 0, "tasks": 0, "deltas": 0}
    try:
        change = read_change(base, name)
    except NotFound as exc:
        return {"valid": False, "strict": strict, "change": name, "errors": [_issue("change_missing", str(exc), f"openspec/changes/{name}")], "warnings": [], "totals": totals}
    prefix = change.path.relative_to(base).as_posix() if change.path.is_relative_to(base) else f"openspec/changes/{name}"
    if not change.proposal:
        issues.append(_issue("proposal_missing", "В изменении нет proposal.md", f"{prefix}/proposal.md"))
    else:
        sections = parse_proposal(change.proposal)
        for title in ("Why", "What Changes"):
            if not any(key.lower() == title.lower() for key in sections):
                issues.append(_issue("proposal_section_missing", f"В proposal.md нет раздела «## {title}»", f"{prefix}/proposal.md", severity=_labeled("warning", strict)))
    if not change.deltas:
        issues.append(_issue("deltas_missing", "В изменении нет дельт спек (specs/**/spec.md)", f"{prefix}/specs", severity=_labeled("warning", strict)))
    main = main_requirements(base)
    touched: dict[tuple[str, str], str] = {}
    for spec in sorted((change.path / "specs").rglob("spec.md")) if (change.path / "specs").is_dir() else []:
        capability = spec.parent.relative_to(change.path / "specs").as_posix()
        text = _text(spec)
        for line_number, line in enumerate(text.splitlines(), start=1):
            header = _SECTION.match(line) if line.startswith("## ") and not line.startswith("### ") else None
            if header and header.group(1).strip().lower().endswith("requirements") and not _OPERATION.match(header.group(1).strip()):
                issues.append(_issue("section_unknown", f"Неизвестный раздел дельты «{header.group(1).strip()}»: ожидается ADDED / MODIFIED / REMOVED / RENAMED Requirements", spec.relative_to(base).as_posix(), line_number))
        seen: set[str] = set()
        for delta in parse_delta_file(text, capability):
            where = spec.relative_to(base).as_posix()
            key = (capability, delta.requirement.name)
            totals["deltas"] += 1
            totals["requirements"] += 1
            totals["scenarios"] += len(delta.requirement.scenarios)
            if delta.requirement.name in seen:
                issues.append(_issue("requirement_duplicate", f"Требование «{delta.requirement.name}» повторяется в дельте «{capability}»", where))
            seen.add(delta.requirement.name)
            if key in touched:
                issues.append(_issue("operation_conflict", f"Требование «{delta.requirement.name}» в одном изменении и {touched[key]}, и {delta.operation}", where))
            touched[key] = delta.operation
            exists = key in main
            if delta.operation == ADDED and exists:
                issues.append(_issue("added_exists", f"ADDED-требование «{delta.requirement.name}» уже есть в основной спеке «{capability}»", where))
            if delta.operation == MODIFIED and not exists:
                issues.append(_issue("modified_missing", f"MODIFIED-требование «{delta.requirement.name}» отсутствует в основной спеке «{capability}»", where))
            if delta.operation == REMOVED and not exists:
                issues.append(_issue("removed_missing", f"REMOVED-требование «{delta.requirement.name}» отсутствует в основной спеке «{capability}»", where))
            if delta.operation == RENAMED:
                if delta.renamed_from is not None and (capability, delta.renamed_from) not in main:
                    issues.append(_issue("renamed_from_missing", f"RENAMED: исходное требование «{delta.renamed_from}» отсутствует в основной спеке «{capability}»", where))
                if exists:
                    issues.append(_issue("renamed_to_exists", f"RENAMED: новое имя «{delta.requirement.name}» уже занято в основной спеке «{capability}»", where))
            if delta.operation in (ADDED, MODIFIED) and not delta.requirement.scenarios:  # удалению и переименованию сценарий не нужен
                issues.append(_issue("scenario_missing", f"У требования «{delta.requirement.name}» нет ни одного сценария (#### Scenario)", where))
            if delta.operation in (ADDED, MODIFIED) and not delta.requirement.testable:
                issues.append(_issue("shall_missing", f"Требование «{delta.requirement.name}» не содержит SHALL: формулировка должна быть проверяемой", where, severity=_labeled("warning", strict)))
            for scenario in delta.requirement.scenarios:
                if not scenario.complete:
                    issues.append(_issue("scenario_incomplete", f"Сценарий «{scenario.name}» без WHEN или THEN", where, severity=_labeled("warning", strict)))
    if not change.path.joinpath("tasks.md").is_file():
        issues.append(_issue("tasks_missing", "В изменении нет tasks.md", f"{prefix}/tasks.md"))
    else:
        tasks = change.tasks
        totals["tasks"] = len(tasks)
        if not tasks:
            issues.append(_issue("tasks_empty", "В tasks.md нет задач", f"{prefix}/tasks.md"))
        ids: set[str] = set()
        for task in tasks:
            if task.id in ids:
                issues.append(_issue("task_duplicate", f"Задача «{task.id}» повторяется", f"{prefix}/tasks.md", task.line))
            ids.add(task.id)
            parent = task.id.rsplit(".", 1)[0] if "." in task.id else ""
            groups = {match.group(1) for item in tasks if (match := _NUMBERED.match(item.group))}
            if parent and parent not in {item.id for item in tasks} | groups and not parent.startswith("L"):  # родитель — пункт «1.» или группа «## 1.»
                issues.append(_issue("task_orphan", f"Задача «{task.id}» без родительской «{parent}»", f"{prefix}/tasks.md", task.line, severity=_labeled("warning", strict)))
    errors = [item for item in issues if item["severity"] == "error"]
    warnings = [item for item in issues if item["severity"] == "warning"]
    return {"valid": not errors, "strict": strict, "change": name, "errors": errors, "warnings": warnings, "totals": totals}


def task_references(task_text: str, requirement_name: str) -> bool:
    """Задача относится к требованию: явная ссылка (→ Имя, req: Имя) или имя требования в тексте."""
    for match in _EXPLICIT.finditer(task_text):
        if match.group(1).strip().lower() == requirement_name.lower():
            return True
    return requirement_name.lower() in task_text.lower()


def traceability(root: Path | str, name: str, *, core_tasks: dict[str, str] | None = None) -> dict[str, Any]:
    """Покрытие изменения (FR-FW-026): у каждого добавленного, изменённого или переименованного требования есть задача
    (ссылка из tasks.md) и проверка (сценарий WHEN/THEN)."""
    change = read_change(root, name)
    rows: list[dict[str, Any]] = []
    for delta in change.deltas:
        tasks = [task.id for task in change.tasks if task_references(task.text, delta.requirement.name) or (delta.renamed_from and task_references(task.text, delta.renamed_from))]
        checks = sum(1 for scenario in delta.requirement.scenarios if scenario.complete)
        needed_checks = delta.operation in (ADDED, MODIFIED)  # переименование и удаление сценария не требуют
        problems = ([] if delta.operation == REMOVED or tasks else ["нет задачи"]) + ([] if not needed_checks or checks else ["нет проверки (сценария WHEN/THEN)"])
        rows.append({"capability": delta.capability, "operation": delta.operation, "requirement": delta.requirement.name, "renamed_from": delta.renamed_from, "tasks": tasks, "core_tasks": [core_tasks[task] for task in tasks if core_tasks and task in core_tasks], "checks": checks, "covered": not problems, "problems": problems})
    needed = [row for row in rows if row["operation"] != REMOVED]
    covered = sum(1 for row in needed if row["covered"])
    return {"valid": covered == len(needed), "change": name, "requirements": rows, "coverage": {"total": len(needed), "covered": covered, "percent": round(100 * covered / len(needed)) if needed else 100}}


def requirement_id(project_id: str | None, capability: str, requirement: str, change: str) -> str:
    """Идентификатор требования в индексе: стабилен для проекта, возможности, имени и изменения."""
    return f"req_{stable_hash([project_id or '', capability, requirement, change], length=10)}"


# --- служба: индекс, синхронизация задач, архив -------------------------------------------------------------------------


class OpenSpecService:
    """Работа с изменениями OpenSpec в рабочей области проекта: индекс требований и связей, задачи из ``tasks.md``,
    отметка «пройдено» после проверки, архив под блокировкой."""

    def __init__(self, db: Database, events: EventLog, *, workspace: Any = None, tasks: Any = None, notifications: Any = None) -> None:
        self.db = db
        self.events = events
        self.workspace = workspace
        self.tasks = tasks
        self.notifications = notifications

    def emit(self, kind: str, actor: Actor, session_id: str = "", **payload: Any) -> None:
        self.events.append("openspec", session_id, actor, {"kind": kind, **payload})

    # --- чтение ---
    def read(self, root: Path | str, name: str) -> Change:
        return read_change(root, name)

    def validate(self, root: Path | str, name: str, *, strict: bool = True) -> dict[str, Any]:
        return validate_change(root, name, strict=strict)

    def trace(self, root: Path | str, name: str) -> dict[str, Any]:
        return traceability(root, name, core_tasks=self.core_task_ids(name))

    def core_task_ids(self, name: str) -> dict[str, str]:
        rows = self.db.query("SELECT id, json_extract(meta, '$.openspec.task') AS item FROM tasks WHERE json_extract(meta, '$.openspec.change') = ?", (name,))
        return {str(row["item"]): str(row["id"]) for row in rows if row["item"]}

    # --- индекс: требование ↔ изменение ↔ задача ↔ проверка (FR-FW-024) ---
    def index(self, root: Path | str, name: str, *, project_id: str | None = None, actor: Actor | None = None) -> dict[str, Any]:
        """Записать в индекс объекты изменения и связи покрытия; возвращает отчёт трассируемости."""
        change = read_change(root, name)
        actor = actor or Actor("system", "chebubryator3000")
        report = traceability(root, name, core_tasks=self.core_task_ids(name))
        ts = now()
        with self.db.transaction():
            self.db.execute("DELETE FROM spec_links WHERE requirement_id IN (SELECT id FROM spec_artifacts WHERE change_id = ?)", (name,))
            for delta, row in zip(change.deltas, report["requirements"], strict=True):
                ident = requirement_id(project_id, delta.capability, delta.requirement.name, name)
                content = delta.to_dict()
                digest = stable_hash([content], length=16)
                self.db.execute(
                    "INSERT INTO spec_artifacts (id, kind, version, parent_id, path, name, content, content_hash, change_id, meta, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(id) DO UPDATE SET version = spec_artifacts.version + (spec_artifacts.content_hash <> excluded.content_hash), content = excluded.content, content_hash = excluded.content_hash",
                    (ident, "requirement", 1, None, f"{SPECS.as_posix()}/{delta.capability}/spec.md", delta.requirement.name, json.dumps(content, ensure_ascii=False), digest, name, json.dumps({"operation": delta.operation, "capability": delta.capability}), ts),
                )
                for task_id in row["core_tasks"]:
                    self.db.execute("INSERT OR IGNORE INTO spec_links (requirement_id, link_kind, target_id) VALUES (?,?,?)", (ident, "task", task_id))
                for scenario in delta.requirement.scenarios:
                    if scenario.complete:
                        self.db.execute("INSERT OR IGNORE INTO spec_links (requirement_id, link_kind, target_id) VALUES (?,?,?)", (ident, "check", f"scenario:{scenario.name}"))
        self.emit("indexed", actor, change=name, coverage=report["coverage"])
        return report

    def history(self, requirement_name: str, capability: str | None = None) -> list[dict[str, Any]]:
        """В каких изменениях требование упоминалось и с какими задачами и проверками связано."""
        rows = self.db.query("SELECT * FROM spec_artifacts WHERE kind = 'requirement' AND name = ?" + (" AND json_extract(meta, '$.capability') = ?" if capability else ""), (requirement_name, capability) if capability else (requirement_name,))
        result = []
        for row in rows:
            links = self.db.query("SELECT link_kind, target_id FROM spec_links WHERE requirement_id = ?", (row["id"],))
            content = json.loads(row["content"] or "{}")
            result.append({"change": row["change_id"], "capability": content.get("capability"), "operation": json.loads(row["meta"] or "{}").get("operation"), "version": row["version"], "links": [dict(link) for link in links]})
        return result

    # --- задачи из tasks.md (FR-TASK-013, FR-TASK-014) ---
    def sync_tasks(self, root: Path | str, name: str, *, session_id: str, actor: Actor, project_id: str | None = None, parent_id: str | None = None, kind: str = TASK_KIND) -> dict[str, Any]:
        """Файл → индекс: каждая строка-чекбокс становится задачей ядра (идемпотентно — по идентификатору пункта).
        Отметка «[x]» от человека — не факт: она журналируется как заявление и требует проверки; задача, закрытая
        гейтом ядра, отмечает чекбокс в файле сама."""
        change = read_change(root, name)
        existing = {str(row["item"]): row for row in self.db.query("SELECT id, status, goal, title, json_extract(meta, '$.openspec.task') AS item FROM tasks WHERE json_extract(meta, '$.openspec.change') = ?", (name,))}
        mapping: dict[str, str] = {}
        created = updated = ticked = claimed = 0
        for item in change.tasks:
            row = existing.get(item.id)
            if row is None:
                task = self.tasks.create(goal=item.text, session_id=session_id, actor=actor, kind=kind, title=f"{item.id}. {item.text}"[:200], project_id=project_id, parent_id=parent_id, hidden=False, meta={"openspec": {"change": name, "task": item.id, "path": f"openspec/changes/{name}/tasks.md"}})
                mapping[item.id] = task.id
                created += 1
                self.emit("task_created", actor, session_id, change=name, item=item.id, task=task.id)
                if not item.done:
                    continue
                row = {"id": task.id, "status": task.status, "goal": item.text, "title": task.title}  # пункт уже отмечен в файле: это заявление, а не факт
            mapping[item.id] = str(row["id"])
            if str(row["goal"]) != item.text:
                self.tasks.update(str(row["id"]), actor, goal=item.text, title=f"{item.id}. {item.text}"[:200])
                updated += 1
                self.emit("task_updated", actor, session_id, change=name, item=item.id, task=row["id"])
            status = str(row["status"])
            if item.done and status != TaskStatus.DONE:
                claimed += 1
                self.emit("manual_tick", actor, session_id, change=name, item=item.id, task=row["id"], line=item.line)
                self._notify("openspec.manual_tick", f"Пункт {item.id} изменения «{name}» отмечен в tasks.md вручную — задача не считается выполненной без проверки", task_id=str(row["id"]))
            if not item.done and status == TaskStatus.DONE:
                self.tick(root, name, item.id, actor=actor, verified_by="gate")
                ticked += 1
        known = {item.id for item in change.tasks}
        for item_id, row in existing.items():
            if item_id not in known:
                self.emit("task_removed_from_file", actor, session_id, change=name, item=item_id, task=row["id"])
        self.db.execute("INSERT OR REPLACE INTO task_files (path, format, task_id, content_hash, last_synced) VALUES (?,?,?,?,?)", (f"openspec/changes/{name}/tasks.md", "openspec", None, stable_hash([change.to_dict()], length=16), now()))
        return {"change": name, "tasks": mapping, "created": created, "updated": updated, "ticked": ticked, "claimed": claimed}

    def resync(self, root: Path | str, name: str, *, session_id: str, actor: Actor, project_id: str | None = None) -> dict[str, Any]:
        """Требования изменились — привести задачи в соответствие (FR-FW-029). Diff детерминирован: каждое требование
        сравнивается с индексом по хешу содержания. Задачи неизменённых требований, закрытые гейтом, отмечаются как
        проверенные кодом (с отметкой о гейте); у изменившегося требования закрытая гейтом задача получает задачу
        перепроверки того же типа — она идёт через обычный конвейер, с тем же гейтом. Новые пункты tasks.md создаёт
        ``sync_tasks``. Модель не участвует."""
        change = read_change(root, name)
        before = {str(row["id"]): row for row in self.db.query("SELECT id, name, version, content_hash FROM spec_artifacts WHERE kind = 'requirement' AND change_id = ?", (name,))}
        rows: list[dict[str, Any]] = []
        verified: list[dict[str, str]] = []
        reverify: list[dict[str, str]] = []
        current: set[str] = set()
        summary = {"unchanged": 0, "modified": 0, "added": 0, "removed": 0}
        for delta in change.deltas:
            ident = requirement_id(project_id, delta.capability, delta.requirement.name, name)
            current.add(ident)
            old = before.get(ident)
            state = "added" if old is None else ("unchanged" if str(old["content_hash"]) == stable_hash([delta.to_dict()], length=16) else "modified")
            summary[state] += 1
            linked = [str(row["target_id"]) for row in self.db.query("SELECT target_id FROM spec_links WHERE requirement_id = ? AND link_kind = 'task'", (ident,))]
            tasks = [task for task in (self.tasks.get(task_id) for task_id in linked) if task is not None]
            done = [task for task in tasks if task.status == TaskStatus.DONE]
            action = "create" if not tasks else ("verified" if state == "unchanged" and len(done) == len(tasks) else ("reverify" if state == "modified" and done else "keep"))
            if action == "verified":
                task = done[0]
                marks = {**task.meta, "openspec": {**(task.meta.get("openspec") or {}), "verified": {"by": "gate", "requirement": delta.requirement.name, "at": now()}}}
                self.tasks.update(task.id, actor, meta=marks)
                verified.append({"requirement": delta.requirement.name, "task": task.id})
                self.emit("task_verified", actor, session_id, change=name, requirement=delta.requirement.name, task=task.id, by="gate")
            if action == "reverify":
                original = done[0]
                task = self.tasks.create(
                    goal=f"Требование «{delta.requirement.name}» изменилось после закрытия задачи {original.id}. Проверьте выполнение по актуальной формулировке и пройдите проверку кодом.",
                    session_id=session_id,
                    actor=actor,
                    kind=original.kind,
                    title=f"Перепроверить: {delta.requirement.name}"[:200],
                    project_id=project_id,
                    parent_id=original.parent_id,
                    hidden=False,
                    meta={"openspec": {"change": name, "requirement": delta.requirement.name, "reverify_of": original.id}},
                )
                reverify.append({"requirement": delta.requirement.name, "capability": delta.capability, "task": task.id, "of": original.id})
            rows.append({"capability": delta.capability, "requirement": delta.requirement.name, "state": state, "version": int(old["version"]) if old else 0, "tasks": [{"id": task.id, "status": task.status} for task in tasks], "action": action})
        removed = sorted(str(row["name"]) for ident, row in before.items() if ident not in current)
        summary["removed"] = len(removed)
        self.index(root, name, project_id=project_id, actor=actor)
        for item in reverify:  # задача перепроверки в tasks.md не упомянута — связь с требованием ставим сами
            self.db.execute("INSERT OR IGNORE INTO spec_links (requirement_id, link_kind, target_id) VALUES (?,?,?)", (requirement_id(project_id, item["capability"], item["requirement"], name), "task", item["task"]))
        synced = self.sync_tasks(root, name, session_id=session_id, actor=actor, project_id=project_id)
        report = {"change": name, "requirements": rows, "removed": removed, "verified": verified, "reverify": reverify, "summary": summary, "synced": {"created": synced["created"], "updated": synced["updated"], "claimed": synced["claimed"]}}
        self.emit("resynced", actor, session_id, change=name, summary=summary, verified=[item["task"] for item in verified], reverify=[item["task"] for item in reverify])
        self._notify("openspec.resync", f"Изменение «{name}» пересинхронизировано: без изменений — {summary['unchanged']}, изменено — {summary['modified']}, добавлено — {summary['added']}, удалено — {summary['removed']}; перепроверок — {len(reverify)}")
        return report

    def tick(self, root: Path | str, name: str, item_id: str, *, actor: Actor, verified_by: str) -> dict[str, Any]:
        """Отметить пункт в tasks.md: только после пройденной проверки (``verified_by`` — гейт или шаг процедуры)."""
        change = read_change(root, name)
        item = next((task for task in change.tasks if task.id == item_id), None)
        if item is None:
            raise NotFound(f"Пункт «{item_id}» не найден в tasks.md изменения «{name}»", code="openspec.task-not-found")
        if item.done:
            return {"change": name, "item": item_id, "ticked": False, "already": True}
        path = change.path / "tasks.md"
        raw = path.read_bytes()
        encoding = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
        lines = raw.decode(encoding).splitlines(keepends=True)
        lines[item.line - 1] = re.sub(r"\[( |x|X)\]", "[x]", lines[item.line - 1], count=1)
        path.write_bytes("".join(lines).encode(encoding))
        self.emit("task_ticked", actor, change=name, item=item_id, verified_by=verified_by)
        return {"change": name, "item": item_id, "ticked": True, "already": False}

    def tasks_complete(self, root: Path | str, name: str) -> dict[str, Any]:
        """Все пункты отмечены, и у каждого пункта с задачей ядра задача закрыта своим гейтом: ручная отметка в файле —
        заявление, а не факт (I-03, FR-TASK-014)."""
        change = read_change(root, name)
        remaining = [task.id for task in change.tasks if not task.done]
        open_items = {
            str(row["item"])
            for row in self.db.query("SELECT json_extract(meta, '$.openspec.task') AS item FROM tasks WHERE json_extract(meta, '$.openspec.change') = ? AND status != ?", (name, TaskStatus.DONE))
        }
        unverified = [task.id for task in change.tasks if task.id in open_items]
        return {"valid": bool(change.tasks) and not remaining and not unverified, "change": name, "total": len(change.tasks), "remaining": remaining, "unverified": unverified}

    async def specs_untouched(self, root: Path | str) -> dict[str, Any]:
        """Основные спеки не менялись вне шага archive: чистый ``git diff`` по ``openspec/specs`` (без git — неизвестно)."""
        base = Path(root).resolve()
        if self.workspace is None or self.workspace.detect(base) != "git":
            return {"valid": False, "note": "рабочая область без git: отличие основных спек не проверить (fail-closed)", "changed": []}
        code, out, err = await self.workspace.run_git(base, "diff", "--name-only", "HEAD", "--", SPECS.as_posix(), check=False)
        if code != 0:
            return {"valid": False, "note": err.strip() or out.strip(), "changed": []}
        changed = [line.strip() for line in out.splitlines() if line.strip()]
        return {"valid": not changed, "changed": changed}

    # --- архив: слияние дельт в основные спеки (FR-FW-027: шаг с блокировкой и откатом) ---
    def archive(self, root: Path | str, name: str, *, actor: Actor, reason: str = "") -> dict[str, Any]:
        """Слить дельты изменения в ``openspec/specs`` и убрать изменение в архив. Вызывается код-шагом под блокировкой
        ``openspec/specs`` с ``rollback_on_error``: упавший шаг оставит спеки в исходном состоянии."""
        change = read_change(root, name)
        if change.archived:
            raise Chebubryator3000Error(f"Изменение «{name}» уже в архиве", code="openspec.archived")
        problems = [item for item in validate_change(Path(root), name, strict=False)["errors"] if item["code"] in ("modified_missing", "removed_missing", "renamed_from_missing", "renamed_to_exists", "added_exists")]
        if problems:
            raise Chebubryator3000Error("Дельты нельзя слить: " + "; ".join(f"{item['code']}: {item['message']}" for item in problems), code="openspec.merge-conflict", details={"problems": problems})
        base = Path(root).resolve()
        merged: dict[str, int] = {}
        grouped: dict[str, list[Delta]] = {}
        for delta in change.deltas:
            grouped.setdefault(delta.capability, []).append(delta)
        for capability, deltas in grouped.items():
            path = base / SPECS / capability / "spec.md"
            text = _text(path) or f"# {capability} Specification\n\n## Purpose\n\n{change.proposal.splitlines()[0] if change.proposal else capability}\n\n## Requirements\n\n"
            result, count = _merge_spec(text, deltas)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(result, encoding="utf-8", newline="\n")
            merged[capability] = count
        target = base / ARCHIVE / f"{datetime.now():%Y-%m-%d}-{name}"
        if target.exists():
            target = base / ARCHIVE / f"{datetime.now():%Y-%m-%d-%H%M%S}-{name}"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(change.path), str(target))
        self.emit("archived", actor, change=name, target=target.relative_to(base).as_posix(), merged=merged, reason=reason)
        return {"archived": True, "change": name, "path": target.relative_to(base).as_posix(), "merged": merged, "requirements": sum(merged.values())}

    def _notify(self, kind: str, text: str, *, task_id: str | None = None) -> None:
        if self.notifications is None:
            return
        try:
            self.notifications.notify(kind, text, task_id=task_id)
        except Exception:  # noqa: BLE001 - уведомление не мешает синхронизации
            pass


def _merge_spec(text: str, deltas: list[Delta]) -> tuple[str, int]:
    """Применить дельты к тексту основной спеки: RENAMED/REMOVED/MODIFIED меняют существующие блоки, ADDED дописывает."""
    lines = text.splitlines(keepends=True)
    start = next((index for index, line in enumerate(lines) if _SECTION.match(line) and line[3:].strip() == REQUIREMENTS), None)
    if start is None:
        lines += ["\n", "## Requirements\n"]
        start = len(lines) - 1
    end = next((index for index in range(start + 1, len(lines)) if _SECTION.match(lines[index]) and not lines[index].startswith("### ")), len(lines))
    blocks: dict[str, list[str]] = {}
    order: list[str] = []
    current: str | None = None
    for line in lines[start + 1 : end]:
        header = _REQUIREMENT.match(line)
        if header:
            current = header.group(1).strip()
            order.append(current)
            blocks[current] = [line]
            continue
        if current is not None:
            blocks[current].append(line)
    count = 0
    for delta in deltas:
        requirement = delta.requirement
        if delta.operation == RENAMED and delta.renamed_from and delta.renamed_from in blocks:
            blocks[delta.renamed_from][0] = f"### Requirement: {requirement.name}\n"
            order[order.index(delta.renamed_from)] = requirement.name
            blocks[requirement.name] = blocks.pop(delta.renamed_from)
            count += 1
        elif delta.operation == REMOVED and requirement.name in blocks:
            order.remove(requirement.name)
            blocks.pop(requirement.name)
            count += 1
        elif delta.operation == MODIFIED and requirement.name in blocks:
            blocks[requirement.name] = [requirement.render()]
            count += 1
        elif delta.operation == ADDED:
            if requirement.name in blocks:
                continue
            order.append(requirement.name)
            blocks[requirement.name] = [requirement.render()]
            count += 1
    body: list[str] = []
    for name in order:
        block = blocks[name]
        body.append(block[0] if block[0].endswith("\n") else block[0] + "\n")
        body.extend(line if line.endswith("\n") else line + "\n" for line in block[1:])
        if not body[-1].strip() or not body[-1].endswith("\n\n"):
            body.append("\n")
    head = lines[: start + 1] + (["\n"] if lines[start + 1 : start + 2] and not lines[start + 1].strip() else [])
    return "".join(head + body + lines[end:]), count


# --- действия кода и валидаторы -----------------------------------------------------------------------------------------


def register_openspec_actions(registry: Any, core: Any) -> None:
    """Действия ``openspec.*``: проверка, трассируемость, задачи, отметка, архив — детерминированные шаги процедуры."""
    service: OpenSpecService = core.openspec

    async def validate(ctx: ToolContext, args: dict[str, Any], _services: Any) -> dict[str, Any]:
        return service.validate(ctx.root, str(args["change"]), strict=bool(args.get("strict", True)))

    async def trace(ctx: ToolContext, args: dict[str, Any], _services: Any) -> dict[str, Any]:
        report = service.index(ctx.root, str(args["change"]), project_id=ctx.project_id, actor=ctx.actor)
        report["errors"] = [{"code": "requirement_uncovered", "path": f"openspec/changes/{args['change']}/specs/{row['capability']}/spec.md", "message": f"Требование «{row['requirement']}»: {', '.join(row['problems'])}"} for row in report["requirements"] if not row["covered"]]  # типизированное доказательство для гейта
        return report

    async def parse_tasks(ctx: ToolContext, args: dict[str, Any], _services: Any) -> dict[str, Any]:
        return service.sync_tasks(ctx.root, str(args["change"]), session_id=ctx.session_id, actor=ctx.actor, project_id=ctx.project_id, parent_id=ctx.task_id, kind=str(args.get("kind") or TASK_KIND))

    async def tick_task(ctx: ToolContext, args: dict[str, Any], _services: Any) -> dict[str, Any]:
        task = core.tasks.get(ctx.task_id) if ctx.task_id else None
        meta = dict((task.meta if task is not None else {}) or {}).get("openspec") or {}
        change = str(args.get("change") or meta.get("change") or "")
        item = str(args.get("item") or meta.get("task") or "")
        if not change or not item:
            raise Chebubryator3000Error("Шаг отметки не знает, какой пункт отмечать: задача не из tasks.md, а «change» и «item» не заданы", code="openspec.tick-unknown")
        passed = core.db.one(
            "SELECT 1 FROM step_instances WHERE procedure_run_id = (SELECT json_extract(meta, '$.procedure_run') FROM runs WHERE id = ?) AND kind = 'gate' AND status = 'done' AND json_extract(outputs, '$.passed') = 1 LIMIT 1",
            (ctx.run_id,),
        )
        if passed is None and not _gate_passed(core, ctx.task_id):
            raise Chebubryator3000Error(f"Пункт {item} не отмечается: у задачи нет пройденной проверки (FR-TASK-014)", code="openspec.tick-unverified")
        return service.tick(ctx.root, change, item, actor=ctx.actor, verified_by=f"run:{ctx.run_id}")

    async def tasks_complete(ctx: ToolContext, args: dict[str, Any], _services: Any) -> dict[str, Any]:
        return service.tasks_complete(ctx.root, str(args["change"]))

    async def specs_untouched(ctx: ToolContext, args: dict[str, Any], _services: Any) -> dict[str, Any]:
        return await service.specs_untouched(ctx.root)

    async def archive(ctx: ToolContext, args: dict[str, Any], _services: Any) -> dict[str, Any]:
        return service.archive(ctx.root, str(args["change"]), actor=ctx.actor, reason=str(args.get("reason") or ""))

    for name, handler, effect, description in (
        ("openspec.validate", validate, "read", "Проверить изменение OpenSpec: типизированный отчёт ошибок и предупреждений"),
        ("openspec.trace", trace, "modify", "Гейт трассируемости: у каждого требования есть задача и проверка; обновляет индекс"),
        ("openspec.parse_tasks", parse_tasks, "modify", "tasks.md → задачи ядра (идемпотентно); ручные отметки — в журнал"),
        ("openspec.tick_task", tick_task, "modify", "Отметить пункт tasks.md после пройденной проверки"),
        ("openspec.tasks_complete", tasks_complete, "read", "Все пункты tasks.md отмечены"),
        ("openspec.specs_untouched", specs_untouched, "read", "Основные спеки не менялись вне archive"),
        ("openspec.archive", archive, "modify", "Слить дельты в основные спеки и убрать изменение в архив"),
    ):
        registry.register(name, handler, effect=effect, description=description)


def _gate_passed(core: Any, task_id: str | None) -> bool:
    row = core.db.one("SELECT 1 FROM gate_results WHERE task_id = ? AND result = 'pass' ORDER BY created_at DESC LIMIT 1", (task_id,)) if task_id else None
    return row is not None


__all__ = ["ARCHIVE", "CHANGES", "OPERATIONS", "SPECS", "TASK_KIND", "Change", "Delta", "OpenSpecService", "Requirement", "Scenario", "TaskItem", "list_changes", "main_requirements", "parse_proposal", "parse_requirements", "parse_renamed", "parse_tasks", "read_change", "register_openspec_actions", "safe_name", "task_references", "traceability", "validate_change"]
