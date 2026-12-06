"""Корреляционный контекст: общие идентификаторы (FR-OBS-001, NFR-012).

Любой компонент пишет лог с общими полями: ``trace_id``, ``session_id``, ``run_id``, ``task_id``, ``step``, субъект.
Значения берутся из контекстных переменных — их ставит ход, шаг процедуры, вызов инструмента.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Iterator


@dataclass(frozen=True)
class LogContext:
    trace_id: str | None = None
    span_id: str | None = None
    session_id: str | None = None
    run_id: str | None = None
    task_id: str | None = None
    step: str | None = None
    principal: str | None = None
    interface: str | None = None
    project_id: str | None = None

    def fields(self) -> dict[str, str]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


_CURRENT: ContextVar[LogContext] = ContextVar("chebubryator3000_log_context", default=LogContext())


def current() -> LogContext:
    return _CURRENT.get()


def attach(**fields: str | None) -> LogContext:
    """Установить идентификаторы до явного ``detach`` — для хода, чей спан живёт дольше блока ``with``."""
    before = _CURRENT.get()
    _CURRENT.set(replace(before, **fields))
    return before


def detach(before: LogContext) -> None:
    _CURRENT.set(before)


@contextmanager
def bind(**fields: str | None) -> Iterator[LogContext]:
    """Установить идентификаторы внутри блока: ``with bind(run_id=..., task_id=...)``."""
    before = attach(**fields)
    try:
        yield _CURRENT.get()
    finally:
        detach(before)


def traceparent(trace_id: str | None = None, span_id: str | None = None, sampled: bool = True) -> str | None:
    """Заголовок W3C ``traceparent`` — по нему лог шлюза связывается с трассой (FR-LLM-006)."""
    ctx = _CURRENT.get()
    trace_id = trace_id or ctx.trace_id
    if not trace_id:
        return None
    span_id = span_id or ctx.span_id or "0" * 16
    return f"00-{trace_id}-{span_id}-{'01' if sampled else '00'}"
