"""Набор eval (FR-OBS-009, FR-OBS-011): задачи с окружением, честными проверками и бюджетом.

YAML::

    name: assistant-smoke
    track: tasks          # tasks | terminal — терминальный трек: окружение, зависимости, многошаговое состояние
    reruns: 3             # реранов на задачу и конфигурацию (по умолчанию 3)
    max_cost: 5.0         # необязательно: бюджет прогона в деньгах — при исчерпании прогон останавливается
    cases:
      - id: write-notes
        prompt: Запиши в notes.txt три пункта о проекте
        terminal: false
        tags: [fs]
        setup:
          files: {README.md: "# Проект"}
          commands: [python -m venv .venv]
        expect:
          answer_contains: ["готово"]          # хотя бы одна из фраз — в ответе
          answer_not_contains: ["не могу"]
          files: {notes.txt: null}             # null — файл должен существовать; строка — точное содержимое
          file_contains: {notes.txt: ["проект"]}
          shell: ["python -m pytest -q"]       # команды хоста, которые должны закончиться с кодом 0
          python: ["import json; assert json.load(open('config.json'))['port'] == 4000"]   # код проверки: выполняется интерпретатором харнесса в рабочей области — одинаково в Windows и Linux
          status: done                         # статус задачи после хода
        max_steps: 12
        timeout_s: 300
    holdout: [fix-config, csv-report]          # необязательно: задачи контрольной части — на них проверяют правки навыков и фреймворков

Проверки — детерминированные: по файлам, командам и статусу задачи, а не по словам агента о том, что он сделал.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import re

import yaml

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.jsonutil import stable_hash

ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
TRACKS = ("tasks", "terminal")
DEFAULT_RERUNS = 3
CHECKS = ("answer_contains", "answer_not_contains", "files", "file_contains", "shell", "python", "status")


class DatasetError(Chebubryator3000Error):
    """Набор eval составлен неверно: пуст, с повторами идентификаторов или неизвестными проверками."""

    code = "eval.dataset"


@dataclass(slots=True)
class Case:
    id: str
    prompt: str
    setup: dict[str, Any] = field(default_factory=dict)
    expect: dict[str, Any] = field(default_factory=dict)
    terminal: bool = False
    tags: list[str] = field(default_factory=list)
    max_steps: int = 30
    timeout_s: float = 600.0
    draft: bool = False  # черновик из трасс: ожидания ещё не заполнены человеком

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "prompt": self.prompt, "setup": dict(self.setup), "expect": dict(self.expect), "terminal": self.terminal, "tags": list(self.tags), "max_steps": self.max_steps, "timeout_s": self.timeout_s, "draft": self.draft}


@dataclass(slots=True)
class Dataset:
    name: str
    cases: list[Case]
    track: str = "tasks"
    reruns: int = DEFAULT_RERUNS
    max_cost: float | None = None
    source: str = ""
    notes: str = ""
    holdout: list[str] = field(default_factory=list)  # задачи контрольной части: на них проверяют правки навыков и фреймворков (FR-FW-023)

    @property
    def content_hash(self) -> str:
        return stable_hash([self.name, self.track, [case.to_dict() for case in self.cases], self.holdout], length=12)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"name": self.name, "track": self.track, "reruns": self.reruns}
        if self.max_cost is not None:
            data["max_cost"] = self.max_cost
        if self.notes:
            data["notes"] = self.notes
        if self.holdout:
            data["holdout"] = list(self.holdout)
        data["cases"] = [case.to_dict() for case in self.cases]
        return data

    def terminal_cases(self) -> list[Case]:
        return [case for case in self.cases if case.terminal]

    def split(self) -> tuple[list[Case], list[Case]]:
        """Обучающая и контрольная части (FR-FW-023): контрольную задаёт набор; без неё задачи делятся пополам по
        устойчивому хешу идентификатора — деление не меняется между прогонами и не подгоняется под результат."""
        if self.holdout:
            return [case for case in self.cases if case.id not in self.holdout], [case for case in self.cases if case.id in self.holdout]
        train = [case for case in self.cases if int(stable_hash(case.id, length=8), 16) % 2]
        holdout = [case for case in self.cases if case not in train]
        return train, holdout


def dataset_from_dict(data: dict[str, Any], *, source: str = "") -> Dataset:
    """Словарь из YAML → набор с проверкой: имя, уникальные идентификаторы, известные проверки."""
    if not isinstance(data, dict) or not str(data.get("name") or "").strip():
        raise DatasetError("Набору eval нужно имя (name)", code="eval.dataset.name")
    track = str(data.get("track") or "tasks")
    if track not in TRACKS:
        raise DatasetError(f"Неизвестный трек «{track}»: {', '.join(TRACKS)}", code="eval.dataset.track")
    raw = data.get("cases")
    if not isinstance(raw, list) or not raw:
        raise DatasetError("В наборе нет задач (cases)", code="eval.dataset.empty")
    cases: list[Case] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict) or not str(item.get("id") or "") or not str(item.get("prompt") or "").strip():
            raise DatasetError("У каждой задачи нужны id и prompt", code="eval.dataset.case")
        if item["id"] in seen:
            raise DatasetError(f"Идентификатор задачи повторяется: {item['id']}", code="eval.dataset.duplicate")
        if not re.fullmatch(ID_PATTERN, str(item["id"])):  # идентификатор становится именем каталога попытки
            raise DatasetError(f"Идентификатор задачи «{item['id']}» — латиница, цифры, «_», «-», «.», до 64 знаков", code="eval.dataset.case")
        seen.add(str(item["id"]))
        expect = dict(item.get("expect") or {})
        unknown = sorted(set(expect) - set(CHECKS))
        if unknown:
            raise DatasetError(f"В задаче {item['id']} неизвестные проверки: {', '.join(unknown)} (есть: {', '.join(CHECKS)})", code="eval.dataset.check")
        cases.append(Case(str(item["id"]), str(item["prompt"]).strip(), dict(item.get("setup") or {}), expect, bool(item.get("terminal", False)), [str(tag) for tag in item.get("tags") or []], int(item.get("max_steps") or 30), float(item.get("timeout_s") or 600.0), bool(item.get("draft", False))))
    holdout = [str(name) for name in data.get("holdout") or []]
    unknown_holdout = sorted(set(holdout) - {case.id for case in cases})
    if unknown_holdout:
        raise DatasetError(f"В контрольной части (holdout) нет таких задач: {', '.join(unknown_holdout)}", code="eval.dataset.holdout")
    return Dataset(str(data["name"]).strip(), cases, track, int(data.get("reruns") or DEFAULT_RERUNS), float(data["max_cost"]) if data.get("max_cost") is not None else None, source, str(data.get("notes") or ""), holdout)


def load_dataset(path: Path | str) -> Dataset:
    """Набор из YAML-файла."""
    source = Path(path)
    try:
        data = yaml.safe_load(source.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise DatasetError(f"Не прочитать набор eval {source}: {exc}", code="eval.dataset.read") from exc
    return dataset_from_dict(data, source=str(source))


def draft_cases(entries: list[dict[str, Any]], *, name: str = "from-traces") -> str:
    """Черновик набора из трасс — текстом YAML для правки человеком (FR-OBS-010)."""
    header = {"name": name, "track": "tasks", "reruns": 3, "notes": "Черновик из трасс: заполните expect и setup, снимите draft: true у проверенных задач.", "cases": entries}
    return yaml.safe_dump(header, allow_unicode=True, sort_keys=False)


__all__ = ["CHECKS", "DEFAULT_RERUNS", "ID_PATTERN", "TRACKS", "Case", "Dataset", "DatasetError", "dataset_from_dict", "draft_cases", "load_dataset"]
