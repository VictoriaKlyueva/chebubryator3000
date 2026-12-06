"""Карта трассируемости не врёт: в коде и тестах нет ссылок на несуществующие требования, карта перечисляет каждое
требование ровно один раз, и у всего, что не названо «не реализовано», есть точная ссылка и в коде, и в тестах.
Отчёт о покрытии требований кодом и проверками — часть FR-FW-026 (связывание изменённых требований с задачами и
отметка после гейта — в core/procedures/openspec.py)."""

from __future__ import annotations

import importlib.util
import pathlib
from collections import Counter
from typing import Any

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = ROOT / "scripts/traceability.py"


def _load() -> Any:
    """Модуль генератора — не пакет, загружается по пути; главный запуск скрыт за ``__main__``."""
    spec = importlib.util.spec_from_file_location("traceability_script", SOURCE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TRACEABILITY = _load()

# Документация проекта есть только в локальной копии владельца (её не отслеживает git) — в чистом клоне карты нет.
pytestmark = pytest.mark.skipif(not TRACEABILITY.REQUIREMENTS.exists(), reason="нет docs/reasoning/02-requirements.md — карта есть только локально")


def test_cited_ids_are_real_requirements() -> None:
    """Опечатка в ссылке (несуществующий номер ID) видна сразу, а не превращает требование в «покрытое»."""
    requirements = TRACEABILITY.load_requirements()
    assert requirements, "таблица требований не прочиталась"
    assert TRACEABILITY.collect(requirements) == set()


def test_the_map_lists_every_requirement_exactly_once_with_the_statuses_of_the_generator() -> None:
    requirements = TRACEABILITY.load_requirements()
    rows = TRACEABILITY.map_rows(TRACEABILITY.OUTPUT.read_text(encoding="utf-8"))
    assert Counter(ident for ident, _status in rows) == Counter(requirements.keys())
    assert rows == [(ident, TRACEABILITY.status_of(ident)[0]) for ident in requirements]


def test_everything_not_marked_missing_keeps_exact_citations_in_code_and_in_tests() -> None:
    """Карта пересобирается по коду: у реализованного ссылка в коде и в тестах должна быть всегда."""
    requirements = TRACEABILITY.load_requirements()
    TRACEABILITY.collect(requirements)
    missing = TRACEABILITY.MISSING
    stale = sorted(
        ident
        for ident, item in requirements.items()
        if TRACEABILITY.status_of(ident)[0] != missing and not (item["code"] and item["tests"])
    )
    assert stale == [], (
        "нет точной ссылки в коде или в тестах: вернуть ссылку в docstring либо перевести требование "
        "в «не реализовано» с пояснением — и пересобрать карту (python scripts/traceability.py)"
    )
