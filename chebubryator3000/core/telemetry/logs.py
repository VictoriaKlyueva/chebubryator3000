"""Структурированные JSON-логи (FR-OBS-001).

Каждая запись — одна строка JSON: ``ts, level, component, message`` плюс поля контекста (``trace_id`` и т. д.).
Запись в файл — через очередь в фоновом потоке, чтобы не тормозить цикл агента (NFR-003).
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import traceback
from pathlib import Path
from typing import Any

from chebubryator3000.core.jsonutil import to_jsonable
from chebubryator3000.core.telemetry import context as ctx
from chebubryator3000.core.timeutil import iso

LEVELS: dict[str, int] = {"debug": 10, "info": 20, "warning": 30, "error": 40}


class _Writer:
    """Фоновый писатель: файл (JSONL) и/или поток."""

    def __init__(self, path: Path | None, stream: Any) -> None:
        self.path = path
        self.stream = stream
        self.queue: queue.Queue[str | None] = queue.Queue(maxsize=10_000)
        self.thread = threading.Thread(target=self._loop, name="chebubryator3000-log", daemon=True)
        self._lock = threading.Lock()
        self.thread.start()

    def write(self, line: str) -> None:
        try:
            self.queue.put_nowait(line)
        except queue.Full:
            pass  # теряем запись лога, но не блокируем ядро

    def _loop(self) -> None:
        fh = None
        try:
            if self.path is not None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fh = open(self.path, "a", encoding="utf-8", newline="\n")
            while True:
                line = self.queue.get()
                if line is None:
                    break
                if fh is not None:
                    fh.write(line + "\n")
                    fh.flush()
                if self.stream is not None:
                    try:
                        self.stream.write(line + "\n")
                        self.stream.flush()
                    except (ValueError, OSError):
                        pass
        finally:
            if fh is not None:
                fh.close()

    def close(self) -> None:
        self.queue.put(None, timeout=2)
        self.thread.join(timeout=2)


_WRITER: _Writer | None = None
_WRITER_LOCK = threading.Lock()


def configure(path: Path | None, *, level: str = "info", console: bool = False) -> None:
    """Глобальная настройка логирования; повторный вызов заменяет писателя."""
    global _WRITER, _LEVEL
    with _WRITER_LOCK:
        old = _WRITER
        stream = sys.stderr if console else None
        try:
            if stream is not None:
                stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except (AttributeError, ValueError, OSError):
            pass
        _WRITER = _Writer(path, stream)
        _LEVEL = LEVELS.get(level.lower(), 20)
        if old is not None:
            old.close()


def shutdown() -> None:
    with _WRITER_LOCK:
        global _WRITER
        if _WRITER is not None:
            _WRITER.close()
            _WRITER = None


_LEVEL: int = 20


def set_level(level: str) -> None:
    global _LEVEL
    _LEVEL = LEVELS.get(level.lower(), 20)


class Logger:
    """Логгер компонента: ``get_logger("agent.loop").info("ход начат", run_id=...)``."""

    __slots__ = ("component",)

    def __init__(self, component: str) -> None:
        self.component = component

    def child(self, name: str) -> Logger:
        return Logger(f"{self.component}.{name}")

    def log(self, level: str, message: str, **fields: Any) -> None:
        global _WRITER
        if LEVELS.get(level, 20) < _LEVEL:
            return
        record: dict[str, Any] = {"ts": iso(), "level": level, "component": self.component, "message": message}
        record.update(ctx.current().fields())
        record.update(to_jsonable(fields))
        writer = _WRITER
        if writer is None:
            with _WRITER_LOCK:
                writer = _WRITER
                if writer is None:
                    _WRITER = writer = _Writer(None, None)
        writer.write(json.dumps(record, ensure_ascii=False, default=str))

    def debug(self, message: str, **fields: Any) -> None:
        self.log("debug", message, **fields)

    def info(self, message: str, **fields: Any) -> None:
        self.log("info", message, **fields)

    def warning(self, message: str, **fields: Any) -> None:
        self.log("warning", message, **fields)

    def error(self, message: str, **fields: Any) -> None:
        self.log("error", message, **fields)

    def exception(self, message: str, **fields: Any) -> None:
        """Ошибка с трассировкой текущего исключения (вызывать из ``except``)."""
        self.log("error", message, exception=traceback.format_exc(), **fields)


def get_logger(component: str) -> Logger:
    return Logger(component)


def select_by_trace(records: list[dict[str, Any]], trace_id: str) -> list[dict[str, Any]]:
    """Выбрать записи всех компонентов по ``trace_id`` (критерий FR-OBS-001)."""
    return [r for r in records if r.get("trace_id") == trace_id]


def read_log_file(path: Path) -> list[dict[str, Any]]:
    """Прочитать JSONL-лог (для ``chebubryator3000 trace`` и веба)."""
    out: list[dict[str, Any]] = []
    if not path.exists():
        return out
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out
