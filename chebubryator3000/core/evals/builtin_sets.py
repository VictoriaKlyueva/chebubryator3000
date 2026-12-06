"""Встроенные наборы eval (FR-OBS-011): задачи ассистента и терминальный трек — YAML-файлы рядом с кодом.

Имя набора для запуска — ``builtin:<имя файла без расширения>``; проверка ``python`` выполняется интерпретатором
харнесса, поэтому наборы одинаково работают в Windows и Linux, без команд хоста.
"""

from __future__ import annotations

from pathlib import Path

from chebubryator3000.core.evals.dataset import Dataset, DatasetError, load_dataset

BUILTIN_DIR = Path(__file__).with_name("builtin")
PREFIX = "builtin:"


def builtin_datasets() -> dict[str, Dataset]:
    return {path.stem: load_dataset(path) for path in sorted(BUILTIN_DIR.glob("*.yaml"))}


def dataset_named(name: str) -> Dataset:
    """Набор по имени: ``builtin:<имя>`` — встроенный, иначе путь к YAML-файлу."""
    if not name.startswith(PREFIX):
        return load_dataset(name)
    wanted = name.removeprefix(PREFIX)
    found = builtin_datasets().get(wanted)
    if found is None:
        raise DatasetError(f"Встроенного набора «{wanted}» нет; есть: {', '.join(sorted(builtin_datasets())) or 'ни одного'}", code="eval.dataset.builtin")
    return found


__all__ = ["BUILTIN_DIR", "PREFIX", "builtin_datasets", "dataset_named"]
