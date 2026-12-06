"""Вывод CLI: текст для человека, JSON для скриптов (``--json``), ровные таблицы, короткие суммы. Всё, что приходит
от ядра, печатается как есть — вывод инструментов недоверенный, поэтому он никогда не подставляется в разметку."""

from __future__ import annotations

import sys
from typing import Any, Callable

from chebubryator3000.core.jsonutil import json_dumps, to_jsonable


class IO:
    """Потоки вывода: обычный текст или JSON (``json_mode``). ``capture`` — для тестов и ACP."""

    def __init__(self, out: Any = None, err: Any = None, *, json_mode: bool = False) -> None:
        self.out = out if out is not None else sys.stdout
        self.err_stream = err if err is not None else sys.stderr
        self.json_mode = json_mode

    def line(self, text: str = "") -> None:
        print(text, file=self.out, flush=True)

    def write(self, text: str) -> None:
        self.out.write(text)
        self.out.flush()

    def err(self, text: str) -> None:
        print(text, file=self.err_stream, flush=True)

    def data(self, value: Any, human: Callable[[], None]) -> None:
        """Скрипту — JSON, человеку — понятный текст."""
        if self.json_mode:
            self.line(json_dumps(to_jsonable(value)))
        else:
            human()


def short(text: Any, limit: int = 80) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def num(value: Any) -> str:
    try:
        return f"{int(value):,}".replace(",", " ")
    except (TypeError, ValueError):
        return str(value)


def money(value: Any) -> str:
    try:
        return f"{float(value):.4f}"
    except (TypeError, ValueError):
        return "—"


def when(stamp: Any) -> str:
    import datetime as dt

    try:
        return dt.datetime.fromtimestamp(float(stamp)).strftime("%d.%m %H:%M") if stamp else ""
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def table(rows: list[dict[str, Any]], columns: list[tuple[str, str]], *, width: int = 60) -> str:
    """Таблица: заголовок и строки, длинные значения обрезаны; пустой список — «пусто»."""
    if not rows:
        return "(пусто)"
    cells = [[short(row.get(key), width) for key, _header in columns] for row in rows]
    sizes = [max(len(header), *(len(line[index]) for line in cells)) for index, (key, header) in enumerate(columns)]
    head = "  ".join(header.ljust(sizes[index]) for index, (_key, header) in enumerate(columns)).rstrip()
    body = ["  ".join(line[index].ljust(sizes[index]) for index in range(len(columns))).rstrip() for line in cells]
    return "\n".join([head, "─" * min(len(head), 160), *body])


def listing(items: list[str], *, empty: str = "(пусто)") -> str:
    return "\n".join(f"  {item}" for item in items) if items else empty


__all__ = ["IO", "listing", "money", "num", "short", "table", "when"]
