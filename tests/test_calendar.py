"""Календари ассистента (FR-AST-003, FR-AST-004): личный календарь (файл ICS) — чтение, создание, перенос, удаление;
Google и CalDAV — чтение напрямую, запись через аутбокс после гейта; внешние расписания — подписка ICS и HTML-таблица
с кэшем, сроком давности и обновлением; повторы и исключения раскрываются в поясе владельца."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from aiohttp import web
import pytest

from chebubryator3000.core.calendar import ics, parse_timetable
from chebubryator3000.core.calendar.service import slug
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import HumanOnly
from chebubryator3000.core.events import Actor
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.risk import Effect
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.secrets import SecretStore
from chebubryator3000.core.tools.base import ToolContext
from tests.support import async_test, write
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish

AGENT = Actor("agent", "pr_main", "chebubryator3000")
MOSCOW = ZoneInfo("Europe/Moscow")
UTC = timezone.utc
UNIVERSITY = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//x//y//RU
BEGIN:VEVENT
UID:math
DTSTART;TZID=Europe/Moscow:20260901T090000
DTEND;TZID=Europe/Moscow:20260901T1015
RRULE:FREQ=WEEKLY;BYDAY=TU;COUNT=3
SUMMARY:Матанализ
LOCATION:ауд. 12
END:VEVENT
BEGIN:VEVENT
UID:holiday
DTSTART;VALUE=DATE:20261104
DTEND;VALUE=DATE:20261105
SUMMARY:День народного единства
END:VEVENT
END:VCALENDAR
"""
TIMETABLE = """<html><body><h2>Расписание с 01.09.2026</h2>
<table border="1"><tr><td>Время</td><td>Понедельник</td><td>Вторник</td><td>Среда</td></tr>
<tr><td>9:00–10:30</td><td>Физика</td><td></td><td>Химия</td></tr>
<tr><td>10:40-12:10</td><td></td><td>История</td><td></td></tr></table></body></html>"""


class Cloud:
    """Подставные Google Calendar и HTML-расписание на одном сервере: учёт запросов, заданное событие в CalDAV."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.google: dict[str, dict[str, Any]] = {}
        self.caldav: dict[str, str] = {"x1": "занято"}
        self.url = ""
        self._runner: Any = None

    async def handle(self, request: Any) -> Any:
        self.requests.append({"method": request.method, "path": request.path, "auth": request.headers.get("Authorization", ""), "if_none_match": request.headers.get("If-None-Match", "")})
        if request.path.startswith("/google/calendars/"):
            return await self._google(request)
        if request.path == "/timetable":
            return web.Response(body=TIMETABLE.encode("utf-8"), content_type="text/html")
        if request.path.startswith("/dav/"):
            return await self._dav(request)
        return web.HTTPNotFound()

    async def _google(self, request: Any) -> Any:
        if request.headers.get("Authorization") != "Bearer google-test-token":
            return web.json_response({"error": "unauthorized"}, status=401)
        if request.method == "GET":  # calendars/{id}/events
            return web.json_response({"items": list(self.google.values())})
        body = json.loads(await request.text()) if request.method in ("POST", "PATCH") else {}
        if request.method == "POST":
            event_id = f"g{len(self.google) + 1}"
            self.google[event_id] = {"id": event_id, "status": "confirmed", "htmlLink": f"https://calendar/{event_id}", **body}
            return web.json_response(self.google[event_id])
        event_id = request.path.strip("/").split("/")[-1]
        if request.method == "PATCH":
            self.google[event_id].update(body)
            return web.json_response(self.google[event_id])
        if request.method == "DELETE":
            self.google.pop(event_id, None)
            return web.Response(status=204)
        return web.HTTPNotFound()

    async def _dav(self, request: Any) -> Any:
        if request.headers.get("Authorization") != "Basic ZmFrZTpzZWNyZXQ=":
            return web.Response(status=401, text="auth")
        if request.method == "GET":  # коллекция целиком: по одному событию на каждый ресурс
            events = [{"uid": uid, "title": "Из CalDAV", "start": datetime(2026, 12, 10, 12, 0, tzinfo=UTC), "end": datetime(2026, 12, 10, 13, 0, tzinfo=UTC), "all_day": False, "description": "", "location": "", "url": "", "rrule": ""} for uid in self.caldav]
            return web.Response(body=ics.to_ics(events, "work").encode("utf-8"), content_type="text/calendar")
        uid = request.path.strip("/").split("/")[-1].removesuffix(".ics")
        if request.method == "PUT":
            if request.headers.get("If-None-Match") == "*" and uid in self.caldav:
                return web.Response(status=412, text="exists")
            self.caldav[uid] = await request.text()
            return web.Response(status=201, headers={"Location": request.path})
        if request.method == "DELETE":
            self.caldav.pop(uid, None)
            return web.Response(status=204)
        return web.HTTPNotFound()

    async def start(self) -> str:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self._runner = runner
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"  # type: ignore[attr-defined]
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


def settings(*, ics_file: Path | None = None, base: str = "", rules: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    calendars: list[dict[str, Any]] = [{"name": "личный", "type": "local"}]
    if base:
        calendars += [{"name": "работа", "type": "google", "token_secret": "GOOGLE_TOKEN", "base_url": f"{base}/google/calendars/primary/events"}, {"name": "team", "type": "caldav", "url": f"{base}/dav/cal", "user": "fake", "password_secret": "DAV_PASSWORD"}, {"name": "расписание", "type": "html", "url": f"{base}/timetable", "ttl_s": 100000}]
    if ics_file:
        calendars.append({"name": "вуз", "type": "ics", "path": str(ics_file), "ttl_s": 60})
    return {"calendars": calendars, "rules": rules or []}


async def core_of(home: Any, data: dict[str, Any]) -> tuple[CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    config: dict[str, Any] = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0}, "timezone": "Europe/Moscow", "assistant": {key: value for key, value in data.items() if key != "rules"}}
    if data.get("rules"):
        config["permissions"] = {"rules": data["rules"]}
    secrets = SecretStore(home.secrets_file, home.secrets_key_file)  # секреты — до сборки ядра: календари читают их при подключении
    secrets.set("GOOGLE_TOKEN", "google-test-token")
    secrets.set("DAV_PASSWORD", "secret")
    return CoreServices.create(CoreConfig.from_dict(config, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG)), server


def context(core: CoreServices, workdir: Path, session: Any) -> ToolContext:
    return ToolContext(run_id="", session_id=session.id, task_id=None, cwd=workdir, actor=AGENT, services=core, interface="cli")


def allow(item_id: str, core: CoreServices) -> None:
    core.interactions.answer(item_id, {"decision": "allow", "comment": "можно"}, by=OWNER, interface="cli")


# --- ICS и расписание ----------------------------------------------------------------------------------------------------


def test_ics_is_parsed_with_timezones_whole_days_and_recurrence_and_written_back():
    events = {component.first("UID"): component for component in ics.parse(UNIVERSITY)["events"]}
    math = ics.read_event(events["math"], MOSCOW)
    assert math["start"] == datetime(2026, 9, 1, 6, 0, tzinfo=UTC) and math["end"] == datetime(2026, 9, 1, 7, 15, tzinfo=UTC) and math["location"] == "ауд. 12"  # 9:00 по Москве — в UTC
    hits = ics.expand({**math, "exdates": [datetime(2026, 9, 8, 6, 0, tzinfo=UTC)]}, datetime(2026, 12, 31, tzinfo=UTC), MOSCOW)
    assert [hit["start"] for hit in hits] == [datetime(2026, 9, 1, 6, 0, tzinfo=UTC), datetime(2026, 9, 15, 6, 0, tzinfo=UTC)]  # три вторника по COUNT, один исключён
    holiday = ics.read_event(events["holiday"], MOSCOW)
    assert holiday["all_day"] and holiday["end"] - holiday["start"] == timedelta(days=1)
    text = ics.to_ics([math], "тест")
    again = ics.read_event(ics.parse(text)["events"][0], MOSCOW)
    assert again["title"] == math["title"] and again["start"] == math["start"] and "RRULE:FREQ=WEEKLY;BYDAY=TU;COUNT=3" in text
    assert [hit["start"] for hit in ics.expand({**math, "rrule": "FREQ=MONTHLY;INTERVAL=2", "exdates": []}, datetime(2026, 12, 31, tzinfo=UTC), MOSCOW)] == [datetime(2026, 9, 1, 6, 0, tzinfo=UTC), datetime(2026, 11, 1, 6, 0, tzinfo=UTC)]

    lessons = parse_timetable(TIMETABLE, MOSCOW, None)
    assert sorted((lesson["title"], lesson["rrule"]) for lesson in lessons) == [("История", "FREQ=WEEKLY;BYDAY=TU"), ("Физика", "FREQ=WEEKLY;BYDAY=MO"), ("Химия", "FREQ=WEEKLY;BYDAY=WE")]  # дата на странице задаёт начало учебного года
    assert {lesson["title"]: lesson["start"] for lesson in lessons}["История"] == datetime(2026, 9, 1, 7, 40, tzinfo=UTC)  # первый вторник после 01.09, 10:40 по Москве


# --- личный календарь, подписки -----------------------------------------------------------------------------------------


@async_test
async def test_personal_calendar_is_changed_directly_and_a_subscription_is_cached_and_refreshed(isolated_home, workdir):
    ics_file = write(isolated_home.root / "university.ics", UNIVERSITY)
    core, server = await core_of(isolated_home, settings(ics_file=ics_file))
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        ctx = context(core, workdir, session)
        created = await core.registry.execute("calendar_create", {"title": "Стоматолог", "start": "2026-12-03T18:00", "duration_minutes": 30, "location": "клиника"}, ctx)
        event_id = created.data["id"]
        assert created.ok and "создано в календаре «личный»" in created.output and (isolated_home.root / "calendar" / "личный.ics").is_file()
        autumn = await core.registry.execute("calendar_list", {"from": "2026-08-31T00:00", "to": "2026-11-30T00:00"}, ctx)
        assert autumn.ok and autumn.output.splitlines()[:5] == [
            "Расписание:",
            "вт 01.09: вт 01.09 09:00–10:15 — Матанализ (вуз), ауд. 12",
            "вт 08.09: вт 08.09 09:00–10:15 — Матанализ (вуз), ауд. 12",
            "вт 15.09: вт 15.09 09:00–10:15 — Матанализ (вуз), ауд. 12",
            "ср 04.11: ср 04.11 — День народного единства (вуз)",
        ]  # повтор раскрылся на период, праздник — целым днём; время в поясе владельца
        write(ics_file, UNIVERSITY.replace("Матанализ", "Линейная алгебра"))
        assert "Матанализ" in (await core.registry.execute("calendar_list", {"from": "2026-09-01T00:00", "to": "2026-09-02T00:00"}, ctx)).output  # срок давности не истёк — из кэша
        refreshed = await core.registry.execute("calendar_refresh", {"calendar": "вуз"}, ctx)
        assert refreshed.ok and "Линейная алгебра" in (await core.registry.execute("calendar_list", {"from": "2026-09-01T00:00", "to": "2026-09-02T00:00"}, ctx)).output
        moved = await core.registry.execute("calendar_update", {"id": event_id, "shift_minutes": 60}, ctx)
        assert moved.ok and moved.data["id"] == event_id
        found = [event for event in await core.calendar.get("личный").events(datetime(2026, 12, 3, tzinfo=UTC), datetime(2026, 12, 4, tzinfo=UTC)) if event.id == event_id]
        assert found[0].start == datetime(2026, 12, 3, 16, 0, tzinfo=UTC) and found[0].length_minutes == 30  # «на час позже» — длительность сохранена
        assert (await core.registry.execute("calendar_update", {"id": event_id, "title": "Стоматолог (перенос)"}, ctx)).ok and "Стоматолог (перенос)" in (await core.registry.execute("calendar_list", {"days": 31, "from": "2026-12-01T00:00"}, ctx)).output
        nothing = await core.registry.execute("calendar_update", {"id": event_id}, ctx)
        assert nothing.ok is False and nothing.error["code"] == "calendar.invalid"
        unknown = await core.registry.execute("calendar_create", {"title": "x", "start": "2026-12-03T18:00", "calendar": "нет такого"}, ctx)
        assert unknown.ok is False and "Календаря «нет такого» нет" in unknown.output
        readonly = await core.registry.execute("calendar_create", {"title": "x", "start": "2026-12-03T18:00", "calendar": "вуз"}, ctx)
        assert readonly.ok is False and "только для чтения" in readonly.output
        assert (await core.registry.execute("calendar_delete", {"id": event_id}, ctx)).ok and (await core.registry.execute("calendar_delete", {"id": event_id}, ctx)).ok is False
        assert [row["name"] for row in core.calendar.status()] == ["личный", "вуз"]
    finally:
        await finish(core, server)


# --- внешние календари с записью: через аутбокс -------------------------------------------------------------------------


@async_test
async def test_remote_calendars_are_read_directly_and_written_through_the_outbox(isolated_home, workdir):
    cloud = Cloud()
    base = await cloud.start()
    work, team = slug("работа"), slug("team")
    assert work != team and work.startswith("c") and len(work) == 9  # нелатинское имя — устойчивый хэш: имена инструментов остаются ASCII
    core, server = await core_of(isolated_home, settings(base=base, rules=[{"effect": "allow", "tools": [f"calendar_{team}.*"], "title": "Свой CalDAV — без вопроса"}]))
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        ctx = context(core, workdir, session)
        assert {name: provider.writable for name, provider in core.calendar.providers().items()} == {"личный": True, "работа": True, "team": True, "расписание": False}
        assert sorted(core.connectors.names()) == sorted([f"calendar_{team}", f"calendar_{work}", "notify"])
        tools = {tool.name: tool for tool in core.connectors.tools() if tool.name.startswith(f"calendar_{work}")}
        assert sorted(tools) == [f"calendar_{work}_create", f"calendar_{work}_delete", f"calendar_{work}_update"] and tools[f"calendar_{work}_create"].effect == Effect.ADDITIVE and tools[f"calendar_{work}_delete"].effect == Effect.DESTROY
        proposed = await core.registry.execute("calendar_create", {"title": "Синк", "start": "2026-12-03T18:00", "duration_minutes": 45, "calendar": "работа"}, ctx)
        item = core.outbox.list()[0]
        assert proposed.ok and proposed.data["waiting"] and "ждёт одобрения" in proposed.output and item.status == "proposed" and item.connector == f"calendar_{work}" and cloud.google == {}  # наружу — только после гейта
        allow(item.interaction_id, core)
        assert (await core.outbox.settle(item.id)).status == "sent" and cloud.google["g1"]["summary"] == "Синк" and cloud.google["g1"]["start"] == {"dateTime": "2026-12-03T15:00:00+00:00"}
        moved = await core.registry.execute("calendar_update", {"id": "g1", "calendar": "работа", "shift_minutes": 30}, ctx)
        moved_item = core.outbox.list()[0]
        allow(moved_item.interaction_id, core)
        assert (await core.outbox.settle(moved_item.id)).status == "sent" and cloud.google["g1"]["start"] == {"dateTime": "2026-12-03T15:30:00+00:00"} and cloud.google["g1"]["end"] == {"dateTime": "2026-12-03T16:15:00+00:00"}  # перенос: начало и конец уезжают вместе
        created = await core.registry.execute("calendar_create", {"title": "Планёрка", "start": "2026-12-05T10:00", "calendar": "team"}, ctx)
        assert created.ok and created.data["ok"] and set(cloud.caldav) == {"x1", created.data["id"]} and all(row["auth"].startswith("Basic ") for row in cloud.requests if "/dav/" in row["path"])  # разрешённое правилом — без вопроса, но через аутбокс
        listed = await core.registry.execute("calendar_list", {"from": "2026-12-01T00:00", "to": "2026-12-31T00:00"}, ctx)
        assert "чт 03.12: чт 03.12 18:30–19:15 — Синк (работа)" in listed.output and "чт 10.12: чт 10.12 15:00–16:00 — Из CalDAV (team)" in listed.output and "пн 07.12: пн 07.12 09:00–10:30 — Физика (расписание)" in listed.output
        assert "Расписание «расписание» получено" in listed.output and listed.data["problems"] == {}
        removed = await core.registry.execute("calendar_delete", {"id": "g1", "calendar": "работа"}, ctx)
        delete_item = core.outbox.list()[0]
        assert removed.data["waiting"] and delete_item.action == "delete_event" and "g1" in cloud.google  # удаление — необратимо: не сразу и наружу не ушло
        with pytest.raises(HumanOnly):  # одобрить его агент не может — только человек (I-05)
            core.interactions.answer(delete_item.interaction_id, {"decision": "allow"}, by=AGENT, interface="cli")
        cloud.requests.clear()
        stale = await core.registry.execute("calendar_list", {"calendars": ["расписание"], "days": 3}, ctx)
        assert stale.ok and not [row for row in cloud.requests if row["path"] == "/timetable"]  # расписание в сроке давности — из кэша, без запроса
    finally:
        await finish(core, server)
        await cloud.stop()
