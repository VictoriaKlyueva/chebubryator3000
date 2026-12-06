"""Телеметрия: структурированные логи, трассы, аудит, расход (FR-OBS).

Общие идентификаторы записи лога — сессия, ход, задача, шаг, субъект, ``trace_id`` — ставит ход (FR-OBS-001, NFR-012);
по ``select_by_trace`` выбирают записи всех компонентов одного хода. Дерево спанов строит ядро само: ход → вызовы
модели, инструменты, решения, гейты; экспорт — OTLP/HTTP+JSON без внешних зависимостей (FR-OBS-002).
"""

from chebubryator3000.core.telemetry.logs import Logger, configure, get_logger, read_log_file, select_by_trace, shutdown
from chebubryator3000.core.telemetry.traces import (
    Exporter,
    InMemoryExporter,
    OtlpHttpExporter,
    Span,
    SpanKind,
    Tracer,
    render_tree,
)

__all__ = [
    "Logger",
    "configure",
    "get_logger",
    "read_log_file",
    "select_by_trace",
    "shutdown",
    "Exporter",
    "InMemoryExporter",
    "OtlpHttpExporter",
    "Span",
    "SpanKind",
    "Tracer",
    "render_tree",
]
