"""Наблюдаемость (FR-OBS-001, FR-OBS-002, FR-OBS-004, NFR-012): записи лога всех компонентов несут общие идентификаторы
и выбираются по ``trace_id``; ход — корневой спан, под ним вызовы модели, инструменты, решения и гейты; ход процедуры —
спан на узел; экспорт OTLP в бэкенд."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.events import SYSTEM_ACTOR
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.telemetry import InMemoryExporter, OtlpHttpExporter, SpanKind, Tracer, configure, read_log_file, render_tree, select_by_trace, shutdown
from tests.support import async_test, write
from tests.test_frameworks import core_of
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish, free_session
from tests.test_procedures import installed, manifest_of, start

COMMON = {"ts", "level", "component", "message", "trace_id", "session_id", "run_id", "task_id", "principal"}  # общие поля записи (FR-OBS-001)


async def traced_core(home: Any, server: gw.MockGateway, **gateway: Any) -> CoreServices:
    """Ядро над мок-шлюзом; число повторов задаёт тест — для записи шлюза о повторе вызова."""
    data = {"gateway": {"url": server.url, "autostart": False, "backoff_s": 0.0, "timeout_s": 30.0, **gateway}}
    return CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))


def named(records: list[dict[str, Any]], message: str, **fields: Any) -> dict[str, Any]:
    return next(record for record in records if record["message"] == message and all(record.get(key) == value for key, value in fields.items()))


# --- лог и трасса одного хода -----------------------------------------------------------------------------------------


@async_test
async def test_run_is_one_trace_and_every_component_logs_with_shared_fields(isolated_home, workdir):
    """Ход — корневой спан, под ним модель, инструменты, решения и гейт. Все компоненты хода пишут лог с общими
    идентификаторами, и по ``trace_id`` выбирается вся история хода (FR-OBS-001, FR-OBS-002, NFR-012)."""
    server = gw.MockGateway(embed_dim=32)
    await server.start()
    server.fail_with.append((503, "шлюз перегружен"))  # первый вызов — сбой: шлюз повторит его и запишет предупреждение
    server.enqueue(gw.tool_calls(("fs_write", {"path": "out.txt", "content": "x"})), gw.tool_calls(("fs_read", {"path": "missing.txt"})), gw.text("Готово"))
    core = await traced_core(isolated_home, server, retries=1)
    log_file = isolated_home.root / "logs" / "test.jsonl"
    configure(log_file, level="info", console=False)
    try:
        session, _task = free_session(core, workdir)  # ход без номера задачи заводит свою скрытую задачу — она и в спане
        result = await core.loop.run(RunRequest(session_id=session.id, text="Запиши файл", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and result.text == "Готово" and (workdir / "out.txt").read_text(encoding="utf-8") == "x"
        trace_id = result.run.trace_id
        spans = core.tracer.spans_of(trace_id)
        shutdown()  # писатель лога — фоновый поток: записи в файле только после остановки

        # --- трасса: дерево под ходом (FR-OBS-002)
        root = spans[0]
        names = [span.name for span in spans]
        assert root.name == "agent.run" and root.parent_span_id is None and root.trace_id == trace_id and root.end_time_ns is not None and root.status == "unset"
        assert root.attributes["session_id"] == session.id and root.attributes["run_id"] == result.run.id and root.attributes["task_id"] == result.run.task_id
        assert root.attributes["principal"] == result.run.principal_id and root.attributes["principal_kind"] == "agent" and root.attributes["interface"] == "cli" and root.attributes["subagent"] is False
        assert names.count("model.call") == 3 and "tool.fs_write" in names and "tool.fs_read" in names
        assert {"decision.D1", "decision.D2", "decision.D3", "decision.D4", "decision.D8", "gate.result"} <= set(names)
        assert all(span.parent_span_id == root.span_id and span.trace_id == trace_id for span in spans[1:]), names
        models = [span for span in spans if span.name == "model.call"]
        assert [span.attributes["step"] for span in models] == ["1", "2", "3"] and models[0].attributes["session_id"] == session.id and models[0].attributes["run_id"] == result.run.id
        assert models[0].attributes["cost"] > 0 and models[0].attributes["tokens_in"] > 0 and models[0].attributes["model"] == "mock-1"
        read = next(span for span in spans if span.name == "tool.fs_read")
        assert read.status == "error" and read.status_message == "tool.error" and read.attributes["step"] == "2" and read.attributes["tool_name"] == "fs_read"
        policy = next(span for span in spans if span.name == "decision.D8")
        assert policy.attributes["tool"] == "fs_write" and policy.attributes["decider"] == "code" and policy.attributes["kind"] == "policy" and policy.attributes["session_id"] == session.id
        tree = render_tree(spans)
        assert tree.splitlines()[0].startswith("- agent.run") and "\n  - model.call" in tree and "\n  - tool.fs_write" in tree and "[error: tool.error]" in tree
        exported = models[0].to_otlp()
        assert exported["traceId"] == trace_id and exported["parentSpanId"] == root.span_id and exported["kind"] == SpanKind.CLIENT
        assert {item["key"] for item in exported["attributes"]} >= {"cost", "tokens_in", "step", "session_id", "run_id"} and "parentSpanId" not in root.to_otlp()

        # --- лог: одна выборка по trace_id — записи всех компонентов с общими полями (FR-OBS-001)
        records = select_by_trace(read_log_file(log_file), trace_id)
        assert len(records) >= 8 and all(COMMON <= set(record) for record in records), records[:2]
        assert {"agent.loop", "gateway.client"} <= {record["component"] for record in records}
        started, finished = named(records, "Ход начат"), named(records, "Ход завершён")
        assert started["level"] == "info" and started["run_id"] == result.run.id and started["session_id"] == session.id and started["task_id"] == result.run.task_id and started["principal"] == result.run.principal_id
        assert started["span_id"] == root.span_id and started["ts"] and started["component"] == "agent.loop"
        assert finished["status"] == "completed" and finished["stop_reason"] == "answered" and finished["steps"] == 3 and finished["seconds"] >= 0
        steps = [record for record in records if record["message"] == "Шаг"]
        assert [record["step"] for record in steps] == ["1", "2", "3"] and steps[0]["tools"] > 10 and steps[0]["context_tokens"] > 0
        retry = named(records, "Повтор вызова шлюза")
        assert retry["component"] == "gateway.client" and retry["level"] == "warning" and retry["attempt"] == 1 and retry["step"] == "1" and retry["run_id"] == result.run.id and retry["span_id"] == models[0].span_id
        tool = named(records, "Инструмент", tool="fs_read")
        assert tool["ok"] is False and tool["code"] == "tool.error" and tool["step"] == "2" and tool["span_id"] == read.span_id  # запись инструмента — внутри его спана
        assert named(records, "Инструмент", tool="fs_write")["ok"] is True
    finally:
        shutdown()
        await finish(core, server)


@async_test
async def test_failed_run_marks_its_root_span_and_a_subagent_gets_its_own_trace(isolated_home, workdir):
    """Падение хода помечает корневой спан ошибкой; субагент — отдельная трасса со своим корнем, ссылка на ход-родителя —
    атрибутом (FR-OBS-002)."""
    server = gw.MockGateway(embed_dim=32)
    await server.start()
    server.enqueue(gw.tool_calls(("agent", {"task": "Посчитай файлы в корне"})), gw.tool_calls(("glob", {"pattern": "*"})), gw.text("В корне 2 файла"), gw.text("Итог: 2 файла"))
    core = await traced_core(isolated_home, server, retries=0)
    try:
        for name in ("a.txt", "b.txt"):
            write(workdir / name, name)
        session, _task = free_session(core, workdir)
        result = await core.loop.run(RunRequest(session_id=session.id, text="Сколько файлов?", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and result.text == "Итог: 2 файла"
        spans = core.tracer.spans_of(result.run.trace_id)
        root = spans[0]
        tool_agent = next(span for span in spans if span.name == "tool.agent")
        assert root.name == "agent.run" and root.attributes["subagent"] is False and root.attributes["parent_run_id"] is None and tool_agent.parent_span_id == root.span_id
        child = next(run for run in core.runs.list() if run.parent_run_id == result.run.id)
        child_spans = core.tracer.spans_of(child.trace_id)
        child_root = child_spans[0]
        assert child_root.name == "agent.run" and child_root.parent_span_id is None and "parentSpanId" not in child_root.to_otlp()  # родитель в другой трассе — дерево своё
        assert child_root.attributes["subagent"] is True and child_root.attributes["parent_run_id"] == result.run.id and child_root.attributes["session_id"] == child.session_id
        assert "tool.glob" in {span.name for span in child_spans} and all(span.parent_span_id == child_root.span_id for span in child_spans[1:])

        server.fail_with.append((401, "ключ не подошёл"))  # невосстановимый сбой: ни повтора, ни резервного алиаса
        failed = await core.loop.run(RunRequest(session_id=session.id, text="Ещё раз", actor=OWNER, interface="cli", workspace_root=workdir))
        assert failed.status == "failed" and failed.stop_reason == "error"
        spans = core.tracer.spans_of(failed.run.trace_id)
        names = [span.name for span in spans]
        model = next(span for span in spans if span.name == "model.call")
        assert names[0] == "agent.run" and names.count("model.call") == 1 and spans[0].status == "error" and spans[0].status_message == "error"
        assert model.status == "error" and "GatewayError" in model.status_message and model.parent_span_id == spans[0].span_id
        assert core.tracer.end_span(spans[0], status="ok") is None and len(core.tracer.spans_of(failed.run.trace_id)) == len(spans)  # повторное завершение не дублирует спан
    finally:
        await finish(core, server)


@async_test
async def test_procedure_run_is_one_trace_with_a_span_per_node(isolated_home, workdir):
    """Ход процедуры — корневой спан, каждый узел — под ним; гейт узнаётся по типу узла и вердикту (FR-OBS-002)."""
    core, server = await core_of(isolated_home)
    try:
        session = await installed(core, manifest_of(), workdir)
        task, result = await start(core, session, workdir, "auto")
        assert result.ok
        spans = core.tracer.spans_of(result.run.trace_id)
        assert [span.name for span in spans] == ["procedure.run", "procedure.node.write", "procedure.node.check", "gate.result"]
        root, step, gate, marker = spans
        assert root.parent_span_id is None and root.attributes["task_id"] == task.id and root.attributes["procedure"] == "auto" and root.attributes["session_id"] == session.id and root.attributes["run_id"] == result.run.id
        assert step.parent_span_id == root.span_id and gate.parent_span_id == root.span_id and step.attributes["session_id"] == session.id
        assert step.attributes["node_kind"] == "step" and step.attributes["ok"] is True and step.attributes["node_attempt"] == 1
        assert gate.attributes["node_kind"] == "gate" and gate.attributes["verdict"] == "pass" and gate.attributes["node_attempt"] == 1
        assert marker.parent_span_id == gate.span_id and marker.status == "unset" and marker.attributes["session_id"] == session.id  # пройденный терминальный гейт — метка внутри спана своего узла
        assert len(core.tracer.recent(100, session_id=session.id)) == 4 and "procedure.node.check" in render_tree(spans)  # отбор по сессии — как в экспорте журнала
    finally:
        await finish(core, server)


@async_test
async def test_a_broken_observer_never_touches_the_journal_and_decisions_outside_a_run_leave_no_markers(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:

        def broken(event: Any) -> None:
            raise RuntimeError("наблюдатель сломался")

        core.events.observe(broken)
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Работа")
        event = core.events.append("decision", session.id, SYSTEM_ACTOR, {"kind": "point", "point": "D10", "decider": "human", "action": "deny"})
        assert core.events.get(event.seq).payload["point"] == "D10" and core.tracer.recent(50) == []  # решение вне хода — без метки в трассе
    finally:
        await finish(core, server)


# --- экспорт OTLP -----------------------------------------------------------------------------------------------------


class _Backend(BaseHTTPRequestHandler):
    """Приёмник OTLP/HTTP: запоминает пакеты, отвечает 200."""

    bodies: list[dict[str, Any]] = []

    def do_POST(self) -> None:  # noqa: N802 - так зовут метод http.server
        length = int(self.headers.get("Content-Length") or 0)
        _Backend.bodies.append({"path": self.path, "content_type": self.headers.get("Content-Type"), "authorization": self.headers.get("Authorization"), "body": json.loads(self.rfile.read(length))})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args: Any) -> None:
        return


def test_spans_are_exported_in_otlp_format_to_a_backend():
    """Экспорт OTLP/HTTP+JSON в ``<endpoint>/v1/traces``: ресурс сервиса, дерево родитель–ребёнок, атрибуты в типизированном виде (FR-OBS-002)."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Backend)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _Backend.bodies.clear()
    exporter = OtlpHttpExporter(f"http://127.0.0.1:{server.server_address[1]}", {"Authorization": "Bearer token"})
    tracer = Tracer([exporter, InMemoryExporter()], resource={"service.name": "chebubryator3000", "chebubryator3000.version": "1.0"})
    try:
        with tracer.span("agent.run", {"session_id": "ses_1"}) as root:
            with tracer.span("model.call", {"cost": 0.5, "step": "1"}, kind=SpanKind.CLIENT) as child:
                child.set_attribute("tokens_in", 10)
        exporter.close()  # пакет отправлен фоновым потоком — ждём
        assert all(item["path"] == "/v1/traces" and item["content_type"] == "application/json" and item["authorization"] == "Bearer token" for item in _Backend.bodies) and len(_Backend.bodies) == 2
        packet = _Backend.bodies[-1]["body"]["resourceSpans"][0]
        assert {item["key"]: item["value"]["stringValue"] for item in packet["resource"]["attributes"]} == {"service.name": "chebubryator3000", "chebubryator3000.version": "1.0"} and packet["scopeSpans"][0]["scope"]["name"] == "chebubryator3000"
        sent = {span["name"]: span for item in _Backend.bodies for span in item["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"]}
        assert set(sent) == {"agent.run", "model.call"} and sent["model.call"]["parentSpanId"] == root.span_id and sent["model.call"]["traceId"] == root.trace_id
        assert sent["model.call"]["kind"] == SpanKind.CLIENT and {item["key"]: item["value"] for item in sent["model.call"]["attributes"]} == {"cost": {"doubleValue": 0.5}, "step": {"stringValue": "1"}, "tokens_in": {"intValue": "10"}}
        assert "status" not in sent["agent.run"] and int(sent["agent.run"]["endTimeUnixNano"]) >= int(sent["agent.run"]["startTimeUnixNano"])
        assert exporter.sent == 2 and exporter.dropped == 0
    finally:
        server.shutdown()
        server.server_close()
