"""Трассы OpenTelemetry-совместимой модели (FR-OBS-002, FR-OBS-004).

Спаны: ход → вызовы модели и инструментов, гейты, решения. Ядро само формирует дерево спанов с W3C-идентификаторами
и экспортирует их в формате OTLP/HTTP (JSON) в бэкенд — Phoenix, Langfuse, Jaeger; без внешних зависимостей.
Трассы также хранятся в памяти ядра — их открывают из CLI и веба.
"""

from __future__ import annotations

import json
import queue
import threading
import urllib.error
import itertools
import urllib.request
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Iterator

from chebubryator3000.core.ids import new_span_id, new_trace_id
from chebubryator3000.core.telemetry.context import attach as ctx_attach
from chebubryator3000.core.telemetry.context import bind as ctx_bind
from chebubryator3000.core.telemetry.context import detach as ctx_detach
from chebubryator3000.core.telemetry.context import current as ctx_current
from chebubryator3000.core.timeutil import now_ns


class SpanKind:
    INTERNAL = 1
    SERVER = 2
    CLIENT = 4
    PRODUCER = 5
    CONSUMER = 6


def _attr_value(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [_attr_value(v) for v in value]}}
    return {"stringValue": str(value)}


@dataclass
class Span:
    trace_id: str
    span_id: str
    name: str
    kind: int = SpanKind.INTERNAL
    parent_span_id: str | None = None
    start_time_ns: int = field(default_factory=now_ns)
    end_time_ns: int | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    status: str = "unset"  # unset | ok | error
    status_message: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)
    seq: int = field(default_factory=itertools.count().__next__)  # порядок создания: это и есть порядок начала, даже если системные часы шагнули назад

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def add_event(self, name: str, attributes: dict[str, Any] | None = None) -> None:
        self.events.append({"name": name, "timeUnixNano": str(now_ns()), "attributes": attributes or {}})

    def end(self, *, status: str | None = None, message: str = "") -> None:
        if self.end_time_ns is not None:
            return
        self.end_time_ns = now_ns()
        if status:
            self.status = status
            self.status_message = message

    def mark(self, status: str, message: str = "") -> None:
        """Статус без завершения — для текущего спана (ошибка инструмента, непройденный гейт)."""
        self.status = status
        self.status_message = message

    @property
    def duration_ms(self) -> float:
        return ((self.end_time_ns or now_ns()) - self.start_time_ns) / 1e6

    def to_otlp(self) -> dict[str, Any]:
        span: dict[str, Any] = {
            "traceId": self.trace_id,
            "spanId": self.span_id,
            "name": self.name,
            "kind": self.kind,
            "startTimeUnixNano": str(self.start_time_ns),
            "endTimeUnixNano": str(self.end_time_ns or now_ns()),
            "attributes": [{"key": k, "value": _attr_value(v)} for k, v in sorted(self.attributes.items())],
        }
        if self.parent_span_id:
            span["parentSpanId"] = self.parent_span_id
        if self.status != "unset":
            span["status"] = {"code": 1 if self.status == "ok" else 2, "message": self.status_message}
        if self.events:
            span["events"] = [
                {
                    "name": e["name"],
                    "timeUnixNano": e["timeUnixNano"],
                    "attributes": [{"key": k, "value": _attr_value(v)} for k, v in sorted(e["attributes"].items())],
                }
                for e in self.events
            ]
        return span

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "name": self.name,
            "kind": self.kind,
            "start_ns": self.start_time_ns,
            "end_ns": self.end_time_ns,
            "duration_ms": self.duration_ms,
            "attributes": dict(self.attributes),
            "status": self.status,
            "status_message": self.status_message,
            "events": list(self.events),
        }


class Exporter:
    def export(self, spans: list[Span]) -> None:  # pragma: no cover - интерфейс
        raise NotImplementedError


class InMemoryExporter(Exporter):
    """Хранит последние спаны — просмотр трасс из CLI и веба без внешнего бэкенда."""

    def __init__(self, maxlen: int = 20_000) -> None:
        self.spans: deque[Span] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def export(self, spans: list[Span]) -> None:
        with self._lock:
            self.spans.extend(spans)

    def trace(self, trace_id: str) -> list[Span]:
        with self._lock:
            return [s for s in self.spans if s.trace_id == trace_id]

    def recent(self, limit: int = 200, **match: Any) -> list[Span]:
        with self._lock:
            spans = [s for s in self.spans if all(s.attributes.get(k) == v for k, v in match.items())]
        return spans[-limit:]


class OtlpHttpExporter(Exporter):
    """Пакетный экспорт OTLP/HTTP + JSON в ``<endpoint>/v1/traces`` (Phoenix, Langfuse, Jaeger, Collector)."""

    def __init__(self, endpoint: str, headers: dict[str, str] | None = None, *, timeout_s: float = 5.0) -> None:
        base = endpoint.rstrip("/")
        self.url = base if base.endswith("/v1/traces") else base + "/v1/traces"
        self.headers = headers or {}
        self.timeout_s = timeout_s
        self.queue: queue.Queue[list[Span] | None] = queue.Queue(maxsize=1000)
        self.resource: dict[str, Any] = {"service.name": "chebubryator3000"}
        self.dropped = 0
        self.sent = 0
        self._lock = threading.Lock()
        self.thread = threading.Thread(target=self._loop, name="chebubryator3000-otlp", daemon=True)
        self.thread.start()

    def export(self, spans: list[Span]) -> None:
        try:
            self.queue.put_nowait(spans)
        except queue.Full:
            with self._lock:
                self.dropped += len(spans)

    def _loop(self) -> None:
        while True:
            batch = self.queue.get()
            if batch is None:
                break
            self._send(batch)

    def _send(self, spans: list[Span]) -> None:
        body = {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [{"key": k, "value": _attr_value(v)} for k, v in sorted(self.resource.items())]
                    },
                    "scopeSpans": [{"scope": {"name": "chebubryator3000"}, "spans": [s.to_otlp() for s in spans]}],
                }
            ]
        }
        req = urllib.request.Request(
            self.url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", **self.headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                resp.read()
            with self._lock:
                self.sent += len(spans)
        except (urllib.error.URLError, OSError, ValueError):
            pass  # телеметрия не должна ронять ядро; пакет потерян

    def close(self) -> None:
        self.queue.put(None, timeout=2)
        self.thread.join(timeout=3)


_CURRENT_SPAN: ContextVar[Span | None] = ContextVar("chebubryator3000_current_span", default=None)
_MARK_FIELDS = ("kind", "point", "decider", "action", "code", "mode", "streak", "passed", "returns", "task_id", "tool")  # что из события решения попадает в спан-метку


class Tracer:
    """``with tracer.span("model.call", attrs) as span:`` — текущий спан попадает в контекст логов и заголовки."""

    def __init__(self, exporters: list[Exporter] | None = None, *, resource: dict[str, Any] | None = None) -> None:
        self.exporters = exporters if exporters is not None else [InMemoryExporter()]
        self.resource = {"service.name": "chebubryator3000", **(resource or {})}
        for exp in self.exporters:
            if isinstance(exp, OtlpHttpExporter):
                exp.resource = dict(self.resource)

    @property
    def memory(self) -> InMemoryExporter | None:
        for exp in self.exporters:
            if isinstance(exp, InMemoryExporter):
                return exp
        return None

    def start_span(
        self,
        name: str,
        attributes: dict[str, Any] | None = None,
        *,
        kind: int = SpanKind.INTERNAL,
        trace_id: str | None = None,
        parent: Span | None = None,
    ) -> Span:
        parent = parent if parent is not None else _CURRENT_SPAN.get()
        cur = ctx_current()
        trace_id = trace_id or cur.trace_id or (parent.trace_id if parent else new_trace_id())
        if parent is not None and parent.trace_id == trace_id:
            parent_span_id: str | None = parent.span_id
        elif parent is None and cur.trace_id == trace_id:
            parent_span_id = cur.span_id or None  # спан начат раньше блока (enter): текущий известен из контекста лога
        else:
            parent_span_id = None  # родитель в другой трассе (ход субагента внутри инструмента родителя) — отдельное дерево
        return Span(
            trace_id=trace_id,
            span_id=new_span_id(),
            name=name,
            kind=kind,
            parent_span_id=parent_span_id,
            attributes=dict(attributes or {}),
        )

    def end_span(self, span: Span, *, status: str | None = None, message: str = "") -> None:
        if span.end_time_ns is not None:
            return  # уже завершён: повторный экспорт дал бы дубликат
        span.end(status=status, message=message)
        for exp in self.exporters:
            exp.export([span])

    @contextmanager
    def span(
        self,
        name: str,
        attributes: dict[str, Any] | None = None,
        *,
        kind: int = SpanKind.INTERNAL,
        trace_id: str | None = None,
    ) -> Iterator[Span]:
        """Спан как контекстный менеджер: связывает трассу с логом; исключение помечает спан как ошибку."""
        span = self.start_span(name, attributes, kind=kind, trace_id=trace_id)
        token = _CURRENT_SPAN.set(span)
        try:
            with ctx_bind(trace_id=span.trace_id, span_id=span.span_id):
                yield span
        except Exception as exc:
            span.record_exception(exc)
            raise
        finally:
            _CURRENT_SPAN.reset(token)
            self.end_span(span)

    def enter(self, span: Span, **fields: str | None) -> Callable[[], None]:
        """Начать спан вне ``with`` — на весь ход: он становится текущим (спаны шагов — под ним), а ``fields``
        (сессия, ход, задача, субъект) попадают в каждую запись лога внутри (FR-OBS-001). Возвращает функцию,
        снимающую привязку — её зовут в ``finally`` того же хода."""
        token = _CURRENT_SPAN.set(span)
        before = ctx_attach(trace_id=span.trace_id, span_id=span.span_id, **fields)

        def leave() -> None:
            ctx_detach(before)
            _CURRENT_SPAN.reset(token)

        return leave

    @contextmanager
    def step(self, name: str, attributes: dict[str, Any] | None = None, **fields: str | None) -> Iterator[Span]:
        """Спан шага: как ``span``, и поля контекста (номер шага, задача) — в записях лога внутри (FR-OBS-001)."""
        with self.span(name, attributes) as span, ctx_bind(**fields):
            yield span

    def journal_marker(self, event: Any) -> None:
        """Наблюдатель журнала (FR-OBS-002): решение и гейт — короткий спан-метка под текущим спаном, чтобы дерево
        трассы показывало, кто и что решил; непройденный гейт помечен ошибкой. Неудачный результат инструмента
        помечает спан этого инструмента. Вне трассы (нет текущего спана и ``trace_id``) метка не ставится."""
        kind = event.type
        payload = event.payload if isinstance(event.payload, dict) else {}
        if kind == "tool_result":
            current = _CURRENT_SPAN.get()
            if payload.get("ok") is False and current is not None and current.name.startswith("tool."):
                current.mark("error", str(payload.get("code") or payload.get("text") or "инструмент вернул ошибку")[:200])
            return
        if kind not in ("decision", "gate") or (_CURRENT_SPAN.get() is None and not event.trace_id):
            return
        point = payload.get("point") or payload.get("kind") or "mark"
        attributes: dict[str, Any] = {key: payload[key] for key in _MARK_FIELDS if payload.get(key) not in (None, "")}
        attributes.update({key: value for key, value in (("session_id", event.session_id), ("run_id", event.run_id), ("task_id", event.task_id)) if value})  # как у спана хода: трасса отбирается по сессии
        failed = kind == "gate" and payload.get("passed") is False
        marker = self.start_span(f"{kind}.{point}", attributes, trace_id=event.trace_id or None)
        self.end_span(marker, status="error" if failed else None, message="гейт не пройден" if failed else "")

    def spans_of(self, trace_id: str) -> list[Span]:
        """Спаны трассы из памяти ядра (в порядке начала)."""
        memory = self.memory
        return sorted(memory.trace(trace_id), key=lambda s: s.seq) if memory else []

    def recent(self, limit: int = 200, **match: Any) -> list[Span]:
        memory = self.memory
        return memory.recent(limit, **match) if memory else []

    def close(self) -> None:
        for exp in self.exporters:
            if isinstance(exp, OtlpHttpExporter):
                exp.close()


def _record_exception(self: Span, exc: BaseException) -> None:
    self.status = "error"
    self.status_message = f"{type(exc).__name__}: {exc}"[:500]
    self.add_event("exception", {"exception.type": type(exc).__name__, "exception.message": str(exc)[:500]})


Span.record_exception = _record_exception  # type: ignore[attr-defined]


def render_tree(spans: list[Span]) -> str:
    """Дерево спанов для CLI: отступы — вложенность, у каждого — имя, длительность, стоимость."""
    ids = {s.span_id for s in spans}
    by_parent: dict[str | None, list[Span]] = {}
    for s in spans:
        by_parent.setdefault(s.parent_span_id if s.parent_span_id in ids else None, []).append(s)
    lines: list[str] = []

    def line(s: Span, depth: int) -> str:
        mark = "" if s.status in ("unset", "ok") else f" [{s.status}: {s.status_message}]"
        cost = s.attributes.get("cost")
        extra = f" · {cost:.4f} у.е." if isinstance(cost, (int, float)) else ""
        return f"{'  ' * depth}- {s.name} ({s.duration_ms:.0f} мс{extra}){mark}"

    def walk(parent_id: str | None, depth: int) -> None:
        for s in by_parent.get(parent_id, []):
            lines.append(line(s, depth))
            walk(s.span_id, depth + 1)

    walk(None, 0)
    return "\n".join(lines)
