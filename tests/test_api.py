"""CoreApi — единый контракт «ядро ↔ интерфейс» (FR-UI-004): команды внутрь, события наружу; ответ из любого канала."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from chebubryator3000.core.api import CoreApi, finished
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import Chebubryator3000Error, ValidationError
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.sandbox import LocalRuntime
from tests.support import async_test, interrupted_turn
from tests.test_gateway import CATALOG
from tests.test_loop import finish


async def make(home, *replies: dict[str, Any]) -> tuple[CoreApi, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.enqueue(*replies)
    data = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    core = CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    return CoreApi(core), server


def by_type(events: list[dict[str, Any]], type_: str) -> list[dict[str, Any]]:
    return [event for event in events if event["type"] == type_]


# --- сообщения, поток, ответы из другого канала --------------------------------------------------------------------------


@async_test
async def test_message_streams_events_and_a_question_is_answered_from_another_channel(isolated_home, workdir):
    api, server = await make(isolated_home, gw.tool_calls(("shell", {"command": "frobnicate-all --yes"})), gw.text("Понял, не делаю"))
    try:
        session = await api.create_session(cwd=str(workdir), interface="cli", title="Диалог")
        assert session["busy"] is False and session["mode"] == "default" and session["pending"] == [] and session["cwd"] == str(workdir)
        with pytest.raises(Chebubryator3000Error) as empty:
            await api.submit_message(session["id"], "   ")
        assert empty.value.code == "message.empty"
        started = await api.submit_message(session["id"], "Запусти frobnicate", interface="cli")
        assert started["status"] == "running"
        with pytest.raises(Chebubryator3000Error) as busy:  # в занятой сессии новое сообщение не принимается
            await api.submit_message(session["id"], "Ещё раз")
        assert busy.value.code == "session.busy"
        assert await api.steer(started["run_id"], "Только покажи команду", interface="web") == {"run_id": started["run_id"], "queued": True}

        waiting = await api.wait_pending(session["id"])  # вопрос возникает не сразу: модель должна его запросить
        assert waiting["type"] == "approval" and waiting["interface"] == "cli"
        listed = await api.list_sessions()
        assert listed[0]["busy"] and listed[0]["pending"] == 1 and listed[0]["title"] == "Диалог"  # ожидающий запрос виден из любого канала
        pending = await api.pending(session["id"])
        assert pending[0]["type"] == "approval" and "frobnicate" in pending[0]["payload"]["action"]["args"]["command"] and pending[0]["interface"] == "cli"
        answered = await api.approve(pending[0]["id"], "deny", comment="Не надо", interface="web")  # ответили в вебе на запрос из CLI (FR-UI-013)
        assert answered["state"] == "answered" and answered["answer"] == {"decision": "deny", "comment": "Не надо"} and answered["interface"] == "web"
        with pytest.raises(Chebubryator3000Error) as closed:
            await api.approve(pending[0]["id"], "allow", interface="web")  # повторный ответ — запрос уже закрыт
        assert closed.value.code == "interaction.closed"

        events = [event async for event in api.stream(session["id"], run_id=started["run_id"])]
        final = await api.wait_run(started["run_id"], timeout_s=20)
        assert final["status"] == "completed" and final["text"] == "Понял, не делаю" and final["stop_reason"] == "answered" and final["id"] == started["run_id"]
        assert finished(events[-1]) and events[-1]["run_id"] == started["run_id"] and events[0]["type"] == "task" and "delta" in {event["type"] for event in events}  # журнал и переходные события
        human = by_type(events, "message")
        assert human[0]["payload"]["kind"] == "human" and human[0]["payload"]["text"] == "Запусти frobnicate" and any(message["payload"].get("steer") for message in human)  # коррекция встроена в ход
        results = [event["payload"] for event in by_type(events, "tool_result")]
        assert results[0]["ok"] is False and results[0]["code"] == "policy.denied-by-human" and by_type(events, "run")[-1]["payload"]["kind"] == "finished"
        tail = await api.history(session["id"], after=events[-2]["seq"])
        assert [event["seq"] for event in tail] == [events[-1]["seq"]] and (await api.get_session(session["id"]))["busy"] is False
        interactions = await api.interactions(session["id"])
        assert [item["state"] for item in interactions] == ["answered"]
    finally:
        await finish(api.core, server)


@async_test
async def test_run_is_cancelled_from_the_api_and_its_result_reported(isolated_home, workdir):
    api, server = await make(isolated_home, gw.tool_calls(("shell", {"command": "frobnicate-all --yes"})))
    try:
        session = await api.create_session(cwd=str(workdir), interface="web")
        started = await api.submit_message(session["id"], "Запусти", interface="web")
        with pytest.raises(Chebubryator3000Error) as inactive:
            await api.cancel_run("run_нет-такого")
        assert inactive.value.code == "run.inactive"
        assert await api.cancel_run(started["run_id"], interface="cli") == {"run_id": started["run_id"], "cancelled": True}
        final = await api.wait_run(started["run_id"], timeout_s=20)
        assert final["status"] == "stopped" and final["stop_reason"] == "cancelled"
        with pytest.raises(Chebubryator3000Error) as late:
            await api.steer(started["run_id"], "поздно")
        assert late.value.code == "run.inactive"
    finally:
        await finish(api.core, server)


# --- сессии, режим, разговор ----------------------------------------------------------------------------------------------


@async_test
async def test_sessions_resume_anywhere_with_history_and_the_automaton_answers_through_the_api(isolated_home, workdir):
    api, server = await make(isolated_home)
    try:
        first = await api.create_session(cwd=str(workdir), interface="cli", title="Первая")
        second = await api.create_session(cwd=str(workdir), interface="telegram", title="Вторая", mode="plan")
        assert [row["title"] for row in await api.list_sessions()] == ["Вторая", "Первая"] and (await api.get_session(second["id"]))["effective_mode"] == "plan"
        assert len(await api.automaton_table()) == 14
        await api.set_mode(first["id"], "automaton", interface="web")
        started = await api.submit_message(first["id"], "Привет", interface="web")
        final = await api.wait_run(started["run_id"], timeout_s=20)
        assert final["text"] == "Chebubryator3000. Здравствуйте. Чем помочь?" and final["agency"]["level"] == "L0" and server.requests == []
        resumed = await api.get_session(first["id"])  # «начатое в одном канале продолжается в другом»: история в ядре (FR-UI-003)
        # краткосрочная память — журнал ядра: новый канал ничего не хранил у себя и всё равно видит разговор (FR-MEM-001)
        assert [event["payload"]["text"] for event in by_type(await api.history(first["id"]), "message")] == ["Привет", final["text"]]
        assert resumed["interface"] == "web" and (await api.turns(first["id"]))[0]["text"] == "Привет" and (await api.why(first["id"]))["session_id"] == first["id"]
        forked = await api.branch(first["id"], title="Ветка")
        assert forked["title"] == "Ветка" and forked["id"] != first["id"] and len(by_type(await api.history(forked["id"]), "message")) == 2
        rewound = await api.rewind(first["id"])
        assert rewound["turns"] == 1 and by_type(await api.history(first["id"]), "message") == []  # действующая история пуста, журнал цел
        assert len(by_type(await api.history(first["id"], raw=True), "message")) == 2 and by_type(await api.history(first["id"], raw=True), "notice")[-1]["payload"]["kind"] == "rewound"
        with pytest.raises(Chebubryator3000Error) as missing:
            await api.create_session(cwd=str(workdir / "нет"))
        assert missing.value.code == "project.missing"
    finally:
        await finish(api.core, server)


# --- задачи, фреймворки, снимки ------------------------------------------------------------------------------------------


@async_test
async def test_tasks_frameworks_and_snapshots_go_through_the_same_contract(isolated_home, workdir):
    """Задачи, фреймворки, снимки и дашборд — через один контракт API: расход, задачи по статусам, очереди, бюджеты (FR-OBS-005, FR-LLM-008)."""
    api, server = await make(isolated_home)
    try:
        session = await api.create_session(cwd=str(workdir))
        task = await api.create_task("Сделать отчёт", title="Отчёт", session_id=session["id"], description="за неделю")
        assert task["goal"] == "Сделать отчёт" and task["kind"] == "free_request" and task["criteria"] == [] and task["history"]
        assert [row["id"] for row in await api.list_tasks()] == [task["id"]] and task["id"] in str(await api.board())
        await api.comment_task(task["id"], "Начали")
        assert [row["body"] for row in (await api.get_task(task["id"]))["comments"]] == ["Начали"]
        installation = await api.install_framework("reference-automaton", scope="session", scope_ref=session["id"])
        assert installation["framework_id"] == "reference-automaton" and installation["scope"] == "session"
        rows = {row["id"]: row for row in await api.frameworks(session_id=session["id"])}
        assert rows["reference-automaton"]["effective"] is True and rows["reference-automaton"]["installed"] is True and rows["classic-agent"]["effective"] is False
        assert (await api.get_session(session["id"]))["effective_mode"] == "automaton"
        await api.uninstall_framework(installation["installation_id"])
        assert (await api.get_session(session["id"]))["effective_mode"] == "default" and await api.trust_project(str(workdir), True)
        status = await api.status()
        assert status["name"] == "chebubryator3000" and status["version"] and status["gateway"]["ok"] is True and status["sandbox"]["sandbox_available"] is True and status["pid"] > 0
        dashboard = await api.dashboard(days=3)
        assert set(dashboard) == {"usage", "tasks", "pending", "notifications_unread", "budgets", "runs_active"} and dashboard["tasks"] == {"created": 1}
        notified = await api.notify("reminder", "Пора на встречу", session_id=session["id"])
        assert notified["kind"] == "reminder" and (await api.notifications(unread=True))[0]["id"] == notified["id"] and await api.mark_read() == {"read": 1}
        assert isinstance(await api.rules(session["id"]), list) and await api.turns(session["id"]) == []
        assert isinstance(await api.audit(), list) and isinstance(await api.traces(), list) and await api.jobs() == [] and await api.secrets() == [] and (await api.projects())[0]["trusted"] is True
    finally:
        await finish(api.core, server)


@async_test
async def test_queue_waits_for_the_running_turn_and_is_dropped_when_the_turn_stops(isolated_home, workdir):
    """Очередь сообщений (FR-CORE-029): в занятой сессии сообщение ждёт конца хода и уходит следом в порядке
    поступления; остановленный ход сбрасывает очередь — репликой в журнале, а не молча."""
    release, hold = asyncio.Event(), asyncio.Event()

    async def slow(body: dict[str, Any]) -> dict[str, Any]:
        await release.wait()
        return gw.text("ответ на первое")

    async def blocked(body: dict[str, Any]) -> dict[str, Any]:
        await hold.wait()  # ответ не придёт: ход остановит человек
        return gw.text("не успел")

    api, server = await make(isolated_home, gw.handler(slow), gw.text("ответ на второе"), gw.text("ответ на третье"), gw.handler(blocked))
    try:
        sid = (await api.create_session(cwd=str(workdir)))["id"]

        async def settled(queue_id: str) -> dict[str, Any]:
            for _ in range(500):
                item = await api.queue_status(sid, queue_id)
                if item["state"] != "waiting":
                    return item
                await asyncio.sleep(0.02)
            raise AssertionError("сообщение не покинуло очередь")

        def notices() -> list[str]:
            return [event.payload["text"] for event in api.core.events.list(sid, types=("message",)) if event.payload.get("kind") == "notice" and event.payload.get("source") == "queue"]

        first = await api.submit_message(sid, "Первое", interface="cli")
        active = await asyncio.wait_for(api.active_run(sid), timeout=2.0)
        assert active["id"] == first["run_id"] and active["status"] == "running", "снимок идущего хода возвращается сразу, не ждёт конца"
        with pytest.raises(Chebubryator3000Error) as busy:
            await api.submit_message(sid, "Второе")
        assert busy.value.code == "session.busy"
        second = await api.submit_message(sid, "Второе", interface="cli", queue=True)
        third = await api.submit_message(sid, "Третье", interface="web", queue=True)
        assert second["status"] == "queued" and second["run_id"] == "" and (second["position"], third["position"]) == (1, 2)
        assert [item["text"] for item in await api.queued(sid)] == ["Второе", "Третье"] and (await api.queue_status(sid, third["queue_id"]))["state"] == "waiting"
        assert "поставлено в очередь (2): Третье" in notices()[-1], "реплика об очереди — в журнале, её видят все каналы"

        release.set()
        assert (await api.wait_run(first["run_id"]))["text"] == "ответ на первое"
        running = await settled(second["queue_id"])
        assert running["state"] == "running" and (await api.wait_run(running["run_id"]))["text"] == "ответ на второе"
        assert (await api.wait_run((await settled(third["queue_id"]))["run_id"]))["text"] == "ответ на третье" and await api.queued(sid) == []
        answers = [event.payload["text"] for event in api.core.events.list(sid, types=("message",)) if event.payload.get("kind") == "assistant"]
        assert answers == ["ответ на первое", "ответ на второе", "ответ на третье"], "порядок сохранён"

        fourth = await api.submit_message(sid, "Четвёртое", interface="cli")  # человек остановил ход — очередь не запускается сама
        fifth = await api.submit_message(sid, "Пятое", queue=True)
        await api.cancel_run(fourth["run_id"])
        hold.set()  # отмена не рвёт идущий вызов модели: ход останавливается, как только ответ придёт
        dropped = await settled(fifth["queue_id"])
        assert dropped["state"] == "dropped" and dropped["detail"] and await api.queued(sid) == []
        assert any("Очередь сообщений сброшена" in text and "• Пятое" in text for text in notices()), dropped
        await asyncio.sleep(0.1)
        assert api.core.runs.last_active(sid) is None
    finally:
        release.set()
        hold.set()
        await finish(api.core, server)


@async_test
async def test_export_bundles_journal_runs_requests_and_traces(isolated_home, workdir):
    """Экспорт (FR-OBS-007): журнал целиком, ходы, запросы и трассы одним пакетом для отладки и приложений к отчёту;
    секреты в пакет не попадают — их нет в журнале (I-17)."""
    api, server = await make(isolated_home, gw.text("Ответ на приветствие"))
    try:
        sid = (await api.create_session(cwd=str(workdir)))["id"]
        run = await api.submit_message(sid, "Привет")
        await api.wait_run(run["run_id"])
        await api.admin("secret", "set", {"name": "GITHUB_TOKEN", "value": "ghp_секрет_не_в_экспорте"})
        bundle = await api.export(sid)
        assert bundle["format"] == "chebubryator3000.export" and bundle["version"] == 1 and bundle["session"]["id"] == sid and bundle["task"] is None
        kinds = [event["payload"].get("kind") for event in bundle["events"] if event["type"] == "message"]
        assert "human" in kinds and "assistant" in kinds and any(event["type"] == "run" for event in bundle["events"]), "журнал целиком, а не действующий вид"
        assert [item["id"] for item in bundle["runs"]] == [run["run_id"]] and bundle["runs"][0]["status"] == "completed"
        assert isinstance(bundle["traces"], list) and "ghp_секрет_не_в_экспорте" not in json.dumps(bundle, ensure_ascii=False)
        assert any(span["name"] == "agent.run" and span["attributes"]["session_id"] == sid and span["trace_id"] == bundle["runs"][0]["trace_id"] for span in bundle["traces"]), "трассы отбираются по сессии: спаны хода несут её идентификатор"
        view = await api.trace_view(bundle["runs"][0]["trace_id"])  # просмотр трассы — тот же контракт, что и список (FR-OBS-004)
        assert view["spans"][0]["name"] == "agent.run" and view["task"]["id"] == bundle["runs"][0]["task_id"] and "agent.run" in view["tree"] and view["events"]

        task = await api.create_task("Сделать отчёт", title="Отчёт", session_id=sid)
        by_task = await api.export(task_id=task["id"])
        assert by_task["session"] is None and by_task["task"]["id"] == task["id"] and all(event["task_id"] == task["id"] for event in by_task["events"]) and by_task["events"]
        with pytest.raises(ValidationError) as target:
            await api.export()
        assert target.value.code == "export.target"
    finally:
        await finish(api.core, server)


# --- ожидающие запросы и снимок состояния (FR-UI-005, FR-UI-013, FR-UI-014) --------------------------------------------------


@async_test
async def test_pending_requests_say_which_dialog_they_are_from_and_a_cancelled_run_closes_them(isolated_home, workdir):
    """Во «Входящих» видно, из какого диалога и из какой папки вопрос; отмена хода закрывает его ожидающие запросы
    событием журнала — каждый канал убирает карточку, а не оставляет кнопки мёртвого запроса."""
    api, server = await make(isolated_home, gw.tool_calls(("shell", {"command": "frobnicate-all --yes"})), gw.text("Не делаю"), gw.tool_calls(("shell", {"command": "frobnicate-all --again"})), gw.text("Не успел"))
    try:
        session = await api.create_session(cwd=str(workdir), interface="web", title="Сборка отчёта")
        started = await api.submit_message(session["id"], "Запусти", interface="web")
        waiting = await api.wait_pending(session["id"])
        inbox = await api.pending()
        assert inbox[0]["id"] == waiting["id"] and inbox[0]["session_title"] == "Сборка отчёта" and inbox[0]["cwd"] == str(workdir) and inbox[0]["type"] == "approval"
        assert (await api.approve(waiting["id"], "deny", interface="web"))["state"] == "answered"
        assert (await api.wait_run(started["run_id"], timeout_s=20))["status"] == "completed"

        second = await api.submit_message(session["id"], "Ещё раз", interface="web")
        again = await api.wait_pending(session["id"])
        assert await api.cancel_run(second["run_id"], interface="web") == {"run_id": second["run_id"], "cancelled": True}
        assert (await api.wait_run(second["run_id"], timeout_s=20))["stop_reason"] == "cancelled"
        assert await api.pending() == [] and await api.pending(session["id"]) == []
        closed = [event["payload"] for event in await api.history(session["id"], types=("interaction",))]
        assert closed[-1] == {"kind": "cancelled", "interaction_id": again["id"], "run_id": second["run_id"]}
        assert [item["state"] for item in await api.interactions(session["id"])] == ["cancelled", "answered"]  # новые раньше
        with pytest.raises(Chebubryator3000Error) as late:
            await api.approve(again["id"], "allow", interface="web")
        assert late.value.code == "interaction.closed"
    finally:
        await finish(api.core, server)


@async_test
async def test_a_turn_interrupted_by_a_core_restart_does_not_lock_the_session(isolated_home, workdir):
    """Перезапуск ядра во время хода не запирает сессию (NFR-004). Ход, оставшийся «running» в журнале, при старте
    помечается прерванным, а его ожидающий запрос закрывается событием журнала — ответ на него уже некому прочитать.
    Дальше решает человек: новое сообщение продолжает разговор с последнего события, сообщение без текста продолжает
    сам прерванный ход, «стоп» отменяет его и освобождает сессию. Раньше такая сессия навсегда оставалась занятой:
    сообщение вставало в очередь, а продолжить или отменить ход было нельзя из любого интерфейса."""
    release = asyncio.Event()

    async def held(_body: dict[str, Any]) -> dict[str, Any]:  # ход стоит, пока проверка не увидит, что он идёт: на быстрой машине он успел бы завершиться
        await release.wait()
        return gw.text("Продолжаю с того места")

    api, server = await make(isolated_home, gw.handler(held), gw.text("Готово"))
    try:
        session = await api.create_session(cwd=str(workdir), interface="web", title="Сборка")
        sid = session["id"]

        # --- restart: the turns are marked interrupted, the orphaned requests are closed
        older, _old_request = interrupted_turn(api.core, sid, "old")
        stale, request = interrupted_turn(api.core, sid, "sync")
        assert [run.id for run in await api.core.loop.recover()] == [stale, older] and api.core.runs.get(stale).status == "interrupted"  # journal order newest first
        assert api.core.interactions.get(request).state == "cancelled" and await api.pending() == []  # ответ уже некому прочитать
        closed = [event["payload"] for event in await api.history(sid, types=("interaction",))]
        assert closed[-1]["kind"] == "cancelled" and closed[-1]["interaction_id"] == request and closed[-1]["reason"] == "ход прерван перезапуском ядра"
        shown = await api.get_session(sid)
        assert shown["busy"] is True and shown["interrupted"]["id"] == stale and shown["pending"] == []  # сессия говорит, что ход прерван, а не идёт
        assert (await api.list_sessions())[0]["interrupted"] is True and (await api.active_run(sid))["status"] == "interrupted"

        # --- a new message continues the conversation from the last event
        started = await api.submit_message(sid, "Дальше: собери тесты", interface="web", queue=True)  # очередь не нужна: ход не идёт
        assert started["status"] == "running" and started["run_id"] != stale
        release.set()
        final = await api.wait_run(started["run_id"], timeout_s=20)
        assert final["status"] == "completed" and final["text"] == "Продолжаю с того места" and final["meta"]["resumed_from"] == stale
        old = api.core.runs.get(stale)
        assert old.status == "stopped" and old.stop_reason == "resumed" and old.meta["interruption"].startswith("Ход прерван перезапуском ядра")
        assert api.core.runs.get(older).stop_reason == "superseded"  # более ранний прерванный ход заслонён: разговор ушёл вперёд
        tool = next(message for message in server.requests[0]["messages"] if message.get("tool_call_id") == "call-sync")
        contents = [str(message.get("content") or "") for message in server.requests[0]["messages"]]
        assert "Прервано" in tool["content"] and any(text.endswith("Дальше: собери тесты") for text in contents) and contents[-1].startswith("Ход был прерван")  # модель видит новое сообщение, результат вызова и предупреждение не повторять вслепую
        journal = [event["payload"] for event in await api.history(sid, types=("run",))]
        assert [payload["kind"] for payload in journal] == ["finished", "finished", "started", "finished"] and {payload["stop_reason"] for payload in journal[:2]} == {"resumed", "superseded"}  # закрытие прерванных ходов — до начала нового
        after = await api.get_session(sid)
        assert after["busy"] is False and after["interrupted"] is None and (await api.list_sessions())[0]["interrupted"] is False

        # --- a message without text continues the interrupted turn itself
        second, _request = interrupted_turn(api.core, sid, "docs")
        await api.core.loop.recover()
        resumed = await api.submit_message(sid, "", interface="cli")
        assert (await api.wait_run(resumed["run_id"], timeout_s=20))["text"] == "Готово" and api.core.runs.get(resumed["run_id"]).meta["resumed_from"] == second
        assert api.core.runs.get(second).stop_reason == "resumed"

        # --- «стоп» on the interrupted turn dismisses it and frees the session
        third, _request = interrupted_turn(api.core, sid, "lint")
        await api.core.loop.recover()
        assert await api.cancel_run(third, interface="web") == {"run_id": third, "cancelled": True, "interrupted": True}
        assert api.core.runs.get(third).stop_reason == "cancelled" and (await api.get_session(sid))["busy"] is False
        with pytest.raises(Chebubryator3000Error) as inactive:
            await api.cancel_run(third, interface="web")  # уже закрыт: не активен
        assert inactive.value.code == "run.inactive"

        # --- a procedure's own interrupted turn is left to the procedure engine
        procedure, kept = interrupted_turn(api.core, sid, "release", profile="procedure", meta={"procedure": "release", "procedure_run": "prrun_1"})
        await api.core.loop.recover()
        assert api.core.interactions.get(kept).state == "pending" and (await api.get_session(sid))["interrupted"] is None  # запрос процедуры живёт до её продолжения
        with pytest.raises(ValidationError) as blocked:
            await api.submit_message(sid, "Ещё", interface="web")
        assert blocked.value.code == "session.busy" and "процедура" in str(blocked.value).lower() and blocked.value.details["procedure_run"] == "prrun_1"
        assert api.core.runs.get(procedure).status == "interrupted"
    finally:
        await finish(api.core, server)


@async_test
async def test_status_answers_at_once_and_waits_for_the_real_answer_when_asked(isolated_home):
    """Снимок состояния не ждёт медленных проверок: на месте шлюза и песочницы может стоять «проверяется» (``None``),
    а клиент командной строки и диагностика спрашивают с ``wait=True`` — и через HTTP с ``?wait=1`` — и получают
    настоящий ответ (FR-UI-014)."""
    from aiohttp.test_utils import TestClient, TestServer

    from chebubryator3000.web.server import create_app

    api, server = await make(isolated_home)
    client = TestClient(TestServer(create_app(api, token="токен")))
    silent = CoreApi(CoreServices.create(CoreConfig.from_dict({"gateway": {"url": "http://127.0.0.1:9", "autostart": False, "retries": 0, "timeout_s": 5}}, home=isolated_home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG)))
    try:
        await client.start_server()
        quick = await api.status()
        assert quick["name"] == "chebubryator3000" and quick["version"] and quick["pid"] > 0 and quick["home"] == str(isolated_home.root) and quick["uptime_s"] >= 0
        assert quick["gateway"]["ok"] in (True, False, None) and quick["gateway"]["url"] == server.url and quick["gateway"]["alias"] and quick["sandbox"]["sandbox_available"] in (True, False, None)
        assert "running" in quick["scheduler"] and quick["pending"] == 0 and quick["notifications_unread"] == 0
        full = await api.status(wait=True)
        assert full["gateway"]["ok"] is True and full["sandbox"]["sandbox_available"] is True and full["sandbox"]["runtime"] and full["sandbox"]["shell"]  # «проверяется» превратилось в ответ
        assert set(quick["sandbox"]) <= {"sandbox_available", "sandbox_level", "isolation", "detail", "runtime", "shell"}
        asked = await (await client.get("/api/status?wait=1", headers={"Authorization": "Bearer токен"})).json()
        immediate = await (await client.get("/api/status", headers={"Authorization": "Bearer токен"})).json()
        assert asked["gateway"]["ok"] is True and immediate["gateway"]["ok"] in (True, False, None) and {key: asked[key] for key in ("name", "version", "pid", "home")} == {key: full[key] for key in ("name", "version", "pid", "home")}

        started = time.monotonic()
        unchecked = await silent.status()
        assert unchecked["gateway"]["ok"] is not True and time.monotonic() - started < 2  # неответивший за отведённое время шлюз не задерживает снимок
        checked = await silent.status(wait=True)
        assert checked["gateway"]["ok"] is False and isinstance(checked["sandbox"]["sandbox_available"], bool)  # а по требованию — настоящий ответ
    finally:
        await client.close()
        await silent.core.close()
        await finish(api.core, server)

