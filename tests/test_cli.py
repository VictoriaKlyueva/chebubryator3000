"""CLI «chebubryator3000» (FR-UI-001, FR-UI-002, FR-UI-003, FR-UI-004, FR-UI-005, FR-UI-008, FR-UI-011, FR-UI-012,
FR-UI-013, FR-UI-015, NFR-004): тонкий клиент над демоном — диалог со слэш-командами, одобрения с клавиатуры,
headless ``run``, команды управления, первый запуск. Ядро — настоящий процесс сервиса в памяти теста."""

from __future__ import annotations

import io
import json
from typing import Any

import pytest
import yaml

from chebubryator3000 import NAME
from chebubryator3000.cli import main as cli
from chebubryator3000.cli.chat import Chat, Lines
from chebubryator3000.cli.main import TOP_LEVEL, build_parser
from chebubryator3000.cli.render import IO
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.remote import RemoteCore
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.service import CoreService
from tests.support import async_test, interrupted_turn, write


async def daemon(home, *replies: dict[str, Any]) -> tuple[CoreService, RemoteCore, gw.MockGateway]:
    """Ядро как процесс (HTTP/SSE на свободном порту) и тонкий клиент к нему."""
    mock = gw.MockGateway(embed_dim=32)
    url = await mock.start()
    mock.enqueue(*replies)
    config = CoreConfig.from_dict({"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}, "web": {"host": "127.0.0.1", "port": 0}}, home=home)
    service = CoreService(config, runtime=LocalRuntime())
    info = await service.start()
    return service, RemoteCore(info["url"], info["token"]), mock


async def shutdown(service: CoreService, core: RemoteCore, mock: gw.MockGateway) -> None:
    await core.close()
    await service.stop()
    await mock.stop()


class Screen:
    def __init__(self) -> None:
        self.out = io.StringIO()
        self.err = io.StringIO()
        self.io = IO(self.out, self.err)

    @property
    def text(self) -> str:
        return self.out.getvalue()

    @property
    def errors(self) -> str:
        return self.err.getvalue()

    async def run(self, core: Any, *argv: str, lines: list[str] | None = None, interactive: bool = False) -> int:
        return await cli.dispatch(list(argv), core=core, io=self.io, lines=lines, interactive=interactive)


def test_every_command_is_registered_with_help(capsys: pytest.CaptureFixture[str]):
    build_parser()
    assert {"chat", "send", "run", "resume", "sessions", "tasks", "pending", "approve", "answer", "status", "dashboard", "why", "rules", "undo", "retry", "framework", "secrets", "schedule", "eval", "blueprint", "decision", "sandbox", "memory", "procedure", "openspec", "outbox", "web", "daemon", "gateway", "setup", "doctor", "acp"} <= TOP_LEVEL
    for argv in (["--help"], ["framework", "--help"], ["secrets", "--help"], ["schedule", "add", "--help"], ["sandbox", "run", "--help"]):
        with pytest.raises(SystemExit) as done:
            build_parser().parse_args(argv)
        assert done.value.code == 0
    assert NAME in build_parser().description and NAME in build_parser().epilog


@async_test
async def test_batch_dialog_slash_commands_and_headless_run(isolated_home, workdir):
    """CLI: батчный диалог, слеш-команды и headless-запуск с потоком событий в JSON и кодом выхода (FR-CORE-013, FR-UI-012)."""
    service, core, mock = await daemon(isolated_home)
    try:
        screen = Screen()
        code = await screen.run(core, "привет", "--mode", "автомат", "--cwd", str(workdir), lines=["Кто ты?", "/why", "/undo", "/exit"], interactive=False)
        text = screen.text
        assert code == 0 and "Chebubryator3000. Здравствуйте. Чем помочь?" in text and "Я — chebubryator3000, агентский помощник" in text  # первое сообщение — аргументами команды
        assert "отмотано ходов: 1" in text and "код" in text and "╔" not in text  # /why объясняет ход, /undo отматывает; заставка — только в терминале
        assert mock.requests == [] and screen.errors == ""

        json_screen = Screen()
        code = await json_screen.run(core, "run", "Остановись", "--mode", "automaton", "--cwd", str(workdir))
        lines = [json.loads(line) for line in json_screen.text.splitlines()]
        assert code == 0 and lines[-1]["type"] == "result" and lines[-1]["status"] == "completed" and lines[-1]["text"] == "Chebubryator3000. Хорошо, остановились" and lines[-1]["agency"]["level"] == "L0"
        assert lines[0]["type"] == "task" and [event["type"] for event in lines[1:-1]][-1] == "run" and "delta" not in {event["type"] for event in lines}

        plain = Screen()
        code = await plain.run(core, "run", "Спасибо", "--mode", "automaton", "--cwd", str(workdir), "--text-only")
        assert code == 0 and plain.text.strip() == "Chebubryator3000. Пожалуйста. Если нужно ещё — скажите."

        status = Screen()
        assert await status.run(core, "status", "--json") == 0 and json.loads(status.text)["name"] == "chebubryator3000"
        assert await status.run(core, "sessions", "list") == 0 and "ses_" in status.text
    finally:
        await shutdown(service, core, mock)


@async_test
async def test_approval_is_answered_from_the_keyboard_and_denied_by_default(isolated_home, workdir):
    service, core, mock = await daemon(isolated_home, gw.tool_calls(("shell", {"command": "frobnicate-all --yes"})), gw.text("Не буду"), gw.tool_calls(("shell", {"command": "frobnicate-all --yes"})), gw.text("Ладно, не запускаю"))
    try:
        allowed = Screen()
        code = await allowed.run(core, "send", "Запусти frobnicate", "--cwd", str(workdir), lines=["y проверил сам"])
        assert code == 0 and "[y] разрешить" in allowed.text and "frobnicate-all --yes" in allowed.text and "разрешено" in allowed.text and "Не буду" in allowed.text

        denied = Screen()
        code = await denied.run(core, "send", "Ещё раз", "--cwd", str(workdir), lines=[""])
        assert code == 0 and "отклонено" in denied.text and "Ладно, не запускаю" in denied.text and "✗ (policy.denied-by-human)" in denied.text

        listed = Screen()
        assert await listed.run(core, "pending", "--json") == 0 and json.loads(listed.text) == []
        assert await listed.run(core, "approve", "int_нет", "allow") == 1 and "не найден" in listed.errors.lower()
    finally:
        await shutdown(service, core, mock)


@async_test
async def test_a_turn_interrupted_by_a_core_restart_is_continued_or_cancelled_from_the_terminal(isolated_home, workdir):
    """Терминал после перезапуска ядра: сессия с прерванным ходом не «занята», а объясняет, что случилось (NFR-004).
    Заставка называет команду продолжения, сообщение продолжает разговор с этого места, ``/continue`` продолжает сам
    прерванный ход, ``/stop`` отменяет его и освобождает сессию."""
    service, core, mock = await daemon(isolated_home, gw.text("Продолжаю с того места"), gw.text("Готово"))
    try:
        first = await core.create_session(cwd=str(workdir), interface="cli", title="Сборка")
        stale, _request = interrupted_turn(service.core, first["id"], "sync")
        await service.core.loop.recover()  # старт после перезапуска: ход прерван, осиротевший запрос закрыт

        listed = Screen()
        assert await listed.run(core, "sessions", "list") == 0 and "прерван" in listed.text
        chat = Chat(core, Screen().io, lines=Lines([], interactive=False))
        await chat.switch(first["id"])
        assert "ход прерван перезапуском ядра" in chat.banner({"pending": 0}) and "/continue — продолжить без сообщения" in chat.banner({})  # заставка объясняет, что делать
        continued = Screen()
        code = await continued.run(core, "chat", "--session", first["id"], lines=["/continue", "/exit"], interactive=True)
        assert code == 0 and "Ход прерван перезапуском ядра — продолжен с последнего события" in continued.text and "Продолжаю с того места" in continued.text
        assert service.core.runs.get(stale).stop_reason == "resumed" and continued.errors == ""

        second = await core.create_session(cwd=str(workdir), interface="cli", title="Документация")
        stalled, _request = interrupted_turn(service.core, second["id"], "docs")
        await service.core.loop.recover()
        messaged = Screen()
        assert await messaged.run(core, "send", "Дальше: собери тесты", "--session", second["id"]) == 0 and "Готово" in messaged.text and service.core.runs.get(stalled).stop_reason == "resumed"

        third = await core.create_session(cwd=str(workdir), interface="cli", title="Проверка")
        abandoned, _request = interrupted_turn(service.core, third["id"], "lint")
        await service.core.loop.recover()
        stopped = Screen()
        code = await stopped.run(core, "chat", "--session", third["id"], lines=["/stop", "/exit"], interactive=True)
        assert code == 0 and "прерванный ход отменён — сессия свободна" in stopped.text and service.core.runs.get(abandoned).stop_reason == "cancelled" and stopped.errors == ""
        after = Screen()
        assert await after.run(core, "sessions", "list") == 0 and "прерван" not in after.text and mock.requests[-1]["messages"]  # сессия свободна, ни один запрос не встал в очередь
    finally:
        await shutdown(service, core, mock)


@async_test
async def test_management_commands_talk_to_the_daemon(isolated_home, workdir):
    """Команды управления ходят через RemoteCore к демону; CLI работает на Windows и Linux (FR-UI-012)."""
    service, core, mock = await daemon(isolated_home)
    try:

        async def call(*argv: str, lines: list[str] | None = None, ok: tuple[int, ...] = (0,)) -> tuple[int, str, str]:
            screen = Screen()
            code = await screen.run(core, *argv, lines=lines)
            assert code in ok, (argv, code, screen.text[-600:], screen.errors[-600:])
            return code, screen.text, screen.errors

        code, out, err = await call("sessions", "new", "--cwd", str(workdir), "--mode", "plan")
        session = out.split("сессия ")[1].split(" ")[0]
        assert code == 0 and session.startswith("ses_") and "план" in out and err == ""
        assert (await call("sessions", "mode", session, "автомат"))[1].strip() == "режим: эталонный автомат"
        assert (await call("send", "Привет", "--session", session))[1].count("Chebubryator3000. Здравствуйте. Чем помочь?") == 1
        shown = await call("sessions", "show", session)
        assert "chebubryator3000: Chebubryator3000. Здравствуйте. Чем помочь?" in shown[1] and "вы: Привет" in shown[1]
        retried = await call("retry", session)  # повторяет последний ход — то же сообщение, новый ход
        assert retried[0] == 0 and "Chebubryator3000. Здравствуйте. Чем помочь?" in retried[1] and "новый ход run_" in retried[1]
        assert (await call("undo", session))[1].strip() == "отмотано ходов: 1 · журнал цел · файлы не тронуты"  # повтор (retry) — один действующий ход
        assert json.loads((await call("turns", session, "--json"))[1]) == [] and (await call("send", "Снова", "--session", session))[0] == 0

        code, out, _ = await call("tasks", "new", "Сделать отчёт", "--title", "Отчёт", "--session", session)
        task = out.split("задача ")[1].split(" ")[0]
        assert code == 0 and task.startswith("tsk_")
        assert (await call("tasks", "list"))[1].count("Отчёт") == 1 and "Отчёт" in (await call("board"))[1] and "цель: Сделать отчёт" in (await call("tasks", "show", task))[1]
        assert (await call("tasks", "comment", task, "начали"))[0] == 0 and "начали" in (await call("tasks", "show", task))[1]

        assert (await call("rules", "add", '{"kind": "permission", "effect": "deny", "title": "Без записи", "tools": ["fs_write"]}', "--scope", "system"))[0] == 0
        listed = await call("rules", "list", "--session", session, "--json")
        assert listed[1].startswith("["), listed
        assert json.loads(listed[1])[0]["title"] == "Без записи" and (await call("rules", "remove", json.loads(listed[1])[0]["id"]))[0] == 0

        assert (await call("secrets", "set", "GITHUB_TOKEN", "--value", "ghp_x"))[0] == 0 and "GITHUB_TOKEN" in (await call("secrets", "list"))[1] and "ghp_x" not in (await call("secrets", "list"))[1]
        assert (await call("secrets", "set", "github_token", "--value", "x", ok=(1,)))[0] == 1  # имя секрета — латиница верхним регистром

        added = await call("schedule", "add", "--title", "Встать", "--cron", "0 9 * * *", "--text", "Пора", "--json")
        job = json.loads(added[1])
        assert job["title"] == "Встать" and job["id"] in (await call("schedule", "list"))[1]
        assert (await call("schedule", "disable", job["id"]))[0] == 0 and (await call("schedule", "remove", job["id"]))[0] == 0 and (await call("schedule", "list", "--all"))[1].strip() == "(пусто)"

        assert (await call("config", "set", "web.port", "4100"))[0] == 0 and "port: 4100" in isolated_home.config_file.read_text("utf-8") and '"port": 0' in (await call("config", "show"))[1]  # применится после перезапуска
        rows = {row["id"]: row for row in json.loads((await call("framework", "list", "--session", session, "--json"))[1])}
        assert set(rows) == {"classic-agent", "strict-gitflow", "personal-assistant", "reference-automaton"} and all(row["active"] for row in rows.values())
        assert (await call("framework", "validate", "classic-agent"))[1].strip() == "нарушений нет"
        assert (await call("framework", "install", "reference-automaton", "--session", session))[0] == 0
        effective = await call("sessions", "mode", session, "default", "--json")
        assert effective[0] == 0 and json.loads(effective[1])["effective_mode"] == "automaton"  # потолок фреймворка строже режима сессии

        checked = await call("automaton", "check", "--cwd", str(workdir))
        assert checked[0] == 0 and "все реплики совпали, уровень L0" in checked[1] and checked[1].count("✓") == 14, checked
        sent = await call("notifications", "send", "reminder", "Позвонить", "--session", session)
        assert sent[0] == 0 and "Позвонить" in (await call("notifications", "list"))[1], sent
        assert (await call("notifications", "read"))[0] == 0 and (await call("notifications", "list"))[1].strip() == "(пусто)"
        trusted = await call("project", "trust", str(workdir))
        assert trusted[0] == 0 and "True" in (await call("project", "list"))[1], trusted
        for command in (("dashboard",), ("usage",), ("audit", "list"), ("traces", "list"), ("logs", "tail"), ("decision", "list"), ("memory", "stats"), ("memory", "list"), ("mcp", "list"), ("profile", "list"), ("skills", "list"), ("budget", "status"), ("sandbox", "status"), ("outbox", "list"), ("procedure", "list"), ("trigger", "list"), ("trigger", "rules"), ("calendar", "status"), ("plugin", "list"), ("hooks", "list"), ("blueprint", "check"), ("pending",), ("wait", "--session", session, "--timeout", "0.2")):
            await call(*command, ok=(0, 1))  # «wait" без ожидающих запросов закончится отказом — это нормальный код 1

        resumed = Screen()
        assert await resumed.run(core, "resume", "1", "--cwd", str(workdir), lines=["/status", "/exit"]) == 0 and "шлюз: работает" in resumed.text
        assert (await call("daemon", "status"))[0] == 0 and (await call("web"))[1].count("/?token=") == 1
        exported = await call("sessions", "export", session, "--out", str(workdir / "export.json"))
        saved = json.loads((workdir / "export.json").read_text(encoding="utf-8"))
        assert exported[0] == 0 and saved["format"] == "chebubryator3000.export" and saved["session"]["id"] == session and saved["events"]  # журнал и трассы — приложением к отчёту (FR-OBS-007)
        assert (await call("sessions", "close", session))[0] == 0
    finally:
        await shutdown(service, core, mock)


@async_test
async def test_trace_view_shows_the_tree_cost_task_and_journal(isolated_home, workdir):
    """Просмотр трассы из CLI (FR-OBS-004): дерево спанов со временем и стоимостью, привязка к задаче, события журнала —
    ввод и вывод модели и инструментов; ``--json`` отдаёт те же данные скрипту."""
    service, core, mock = await daemon(isolated_home, gw.tool_calls(("fs_write", {"path": "out.txt", "content": "x"})), gw.text("Готово"))
    try:
        ran = Screen()
        assert await ran.run(core, "run", "Запиши файл", "--cwd", str(workdir)) == 0
        listed = Screen()
        assert await listed.run(core, "traces", "list", "--json") == 0
        trace_id = next(span["trace_id"] for span in json.loads(listed.text) if span["name"] == "agent.run")
        raw = Screen()
        assert await raw.run(core, "traces", "show", trace_id, "--json") == 0
        view = json.loads(raw.text)
        assert view["trace_id"] == trace_id and view["run_id"] and view["session_id"] and view["task"]["id"].startswith("tsk_") and view["cost"] >= 0 and isinstance(view["cost_unknown"], int) and view["duration_ms"] > 0
        assert view["tree"].splitlines()[0].startswith("- agent.run") and "  - tool.fs_write" in view["tree"] and "  - model.call" in view["tree"]
        assert {event["type"] for event in view["events"]} >= {"run", "message", "tool_call", "tool_result", "decision"} and view["events"][0]["type"] == "run" and view["events"][0]["kind"] == "started"
        assert any(event["type"] == "tool_result" and event["payload"].get("name") == "fs_write" for event in view["events"])
        shown = Screen()
        assert await shown.run(core, "traces", "show", trace_id) == 0 and shown.errors == ""
        journal = shown.text.split("События журнала:")[-1]
        assert f"трасса {trace_id}" in shown.text and "у.е." in shown.text and "ход " + view["run_id"] in shown.text and "задача " + view["task"]["id"] in shown.text
        assert "- agent.run" in shown.text and "  - tool.fs_write" in shown.text and "fs_write" in journal and "Готово" in journal
        table = Screen()
        assert await table.run(core, "traces", "list", "--trace", trace_id) == 0 and "agent.run" in table.text and "model.call" in table.text
    finally:
        await shutdown(service, core, mock)


@async_test
async def test_first_run_setup_without_questions(isolated_home, workdir):
    """Первый запуск без вопросов (FR-UI-015): ключ — только в .env шлюза (I-01); путь до первого ответа по README — не дольше 15 минут (NFR-008)."""
    assert await cli.dispatch(["setup", "--provider", "ollama", "--model", "llama3.1", "--budget", "3", "--no-check", "--cwd", str(workdir)], home=isolated_home, io=IO(io.StringIO(), io.StringIO()), interactive=False, launch=False) == 0
    catalog = yaml.safe_load(isolated_home.catalog_file.read_text("utf-8"))
    assert catalog["models"]["ollama/llama3.1"]["provider"] == "ollama" and catalog["aliases"]["standard"]["targets"] == ["ollama/llama3.1"] and catalog["providers"]["ollama"]["base_url"] == "http://127.0.0.1:11434"
    config = yaml.safe_load(isolated_home.config_file.read_text("utf-8"))
    assert config["budgets"]["owner"]["money"] == 3.0 and config["setup_done"] is True and config["gateway"]["mode"] == "direct" and config["gateway"]["provider"] == "ollama"
    assert not isolated_home.gateway_config_file.exists()  # прямой режим: LiteLLM не нужен, его конфигурация не пишется (FR-LLM-014)
    screen = Screen()
    assert await cli.dispatch(["gateway", "status"], home=isolated_home, io=screen.io) == 1 and "не запущен" in screen.text
    assert await cli.dispatch(["gateway", "key", "openai", "sk-test"], home=isolated_home, io=screen.io) == 0
    assert "OPENAI_API_KEY=sk-test" in isolated_home.gateway_env_file.read_text("utf-8")  # ключ провайдера — только в .env шлюза (I-01)
    with pytest.raises(SystemExit) as done:
        await cli.dispatch(["--version"], home=isolated_home, io=screen.io)
    assert done.value.code == 0


@async_test
async def test_terminal_shows_the_progress_of_a_run(isolated_home, workdir):
    """Отображение прогресса в терминале (FR-UI-008): вызов инструмента со статусом, итог хода с шагами, расходом и заполненностью контекста."""
    write(workdir / "a.txt", "привет")
    service, core, mock = await daemon(isolated_home, gw.tool_calls(("fs_read", {"path": "a.txt"})), gw.text("Прочитал"))
    try:
        screen = Screen()
        assert await screen.run(core, "Прочитай a.txt", "--cwd", str(workdir), lines=[]) == 0 and screen.errors == ""
        assert "› fs_read" in screen.text and "↳ ✓" in screen.text and "Прочитал" in screen.text
        assert "— готово · шагов 2" in screen.text and "ток." in screen.text and "контекст " in screen.text
    finally:
        await shutdown(service, core, mock)
