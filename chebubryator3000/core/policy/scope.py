"""Защита от избыточных правок (FR-CORE-028): тесты и документы, которых задача не касается, — предупреждением в журнале
хода. Проверка детерминированная: пути, изменённые инструментами записи за ход, сравниваются с текстом задачи. Это
предупреждение, а не запрет: правка может быть нужна для цели задачи — решение принимает человек на ревью."""

from __future__ import annotations

from typing import Any

WRITE_TOOLS: frozenset[str] = frozenset({"fs_write", "fs_edit", "fs_patch"})
# категория: (признаки пути, слова в тексте задачи — без учёта регистра)
CATEGORIES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "tests": (("/tests/", "/test/", "/specs/", "/__tests__/", "/spec/", "test_", "_test.", ".test.", ".spec."), ("тест", "test", "spec", "проверк", "кейс")),
    "docs": (("/docs/", "/doc/", "/documentation/", ".md", ".rst", "readme", "changelog", "license"), ("док", "doc", "readme", "changelog", "инструкц", "описан", "руководств", "лицензи")),
}
LABELS: dict[str, str] = {"tests": "тесты", "docs": "документы"}


def _in_category(path: str, markers: tuple[str, ...]) -> bool:
    name = "/" + path.replace("\\", "/").casefold().lstrip("./")
    return any(marker in name for marker in markers)


def scope_check(goal: str, paths: list[str]) -> dict[str, Any] | None:
    """Изменённые пути против текста задачи: категории, где есть правки, но в задаче они не упомянуты.
    ``None`` — правок за рамками нет."""
    lowered = goal.casefold()
    beyond: dict[str, list[str]] = {}
    for category, (markers, words) in CATEGORIES.items():
        touched = sorted({path for path in paths if path and _in_category(path, markers)})
        if touched and not any(word in lowered for word in words):
            beyond[category] = touched[:50]
    if not beyond:
        return None
    return {"beyond": beyond, "categories": sorted(beyond), "touched": len({path for path in paths if path})}


def describe(beyond: dict[str, Any]) -> str:
    return "; ".join(f"{LABELS[category]}: {', '.join(paths)}" for category, paths in beyond["beyond"].items())


__all__ = ["CATEGORIES", "LABELS", "WRITE_TOOLS", "describe", "scope_check"]
