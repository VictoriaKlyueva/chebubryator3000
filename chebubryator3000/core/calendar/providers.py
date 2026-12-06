"""Провайдеры календаря (FR-AST-003, FR-AST-004): личный файл ICS, Google Calendar и CalDAV — чтение и запись;
подписки — ICS-ссылка и HTML-страница с расписанием — только чтение, с кэшем, сроком давности и обновлением.
Моменты везде в UTC; повтор раскрывается в поясе владельца."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from chebubryator3000.core.calendar import ics
from chebubryator3000.core.calendar.model import CalendarEvent
from chebubryator3000.core.connectors.base import Conflict
from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.http import Http
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.paths import write_text_atomic
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.timeutil import now

log = get_logger("calendar")

GOOGLE_EVENTS = "https://www.googleapis.com/calendar/v3/calendars"
CACHE_TTL_S = 3600.0
WEEKDAY_WORDS: dict[str, int] = {
    "пн": 0, "по": 0, "понедельник": 0, "mon": 0, "mo": 0,
    "вт": 1, "вторник": 1, "tue": 1, "tu": 1,
    "ср": 2, "среда": 2, "wed": 2, "we": 2,
    "чт": 3, "четверг": 3, "thu": 3, "th": 3,
    "пт": 4, "пятница": 4, "fri": 4, "fr": 4,
    "сб": 5, "суббота": 5, "sat": 5, "sa": 5,
    "вс": 6, "воскресенье": 6, "sun": 6, "su": 6,
}
BYDAY = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_TIME = re.compile(r"(\d{1,2}):(\d{2})\s*(?:–|-|—|до)\s*(\d{1,2}):(\d{2})")


class CalendarError(Chebubryator3000Error):
    """Календарь недоступен или событие не удалось прочитать, записать или удалить."""

    code = "calendar.error"


# --- общее ----------------------------------------------------------------------------------------------------------------


def materialize(raw: dict[str, Any], name: str, tz: Any, start: datetime, end: datetime) -> list[CalendarEvent]:
    """Событие из ICS → попадания в окно (повтор раскрыается до конца окна)."""
    found = []
    for item in ics.expand(raw, end, tz):
        if item["start"] < end and item["end"] > start:
            found.append(CalendarEvent(item["uid"], item["title"], item["start"], item["end"], name, item["all_day"], item["description"], item["location"], item.get("url") or "", item.get("status") or "confirmed", {"recurrence_id": item.get("recurrence_id") or ""}))
    return found


def _raw(event: CalendarEvent, uid: str) -> dict[str, Any]:
    return {"uid": uid, "title": event.title, "start": event.start, "end": event.end, "all_day": event.all_day, "description": event.description, "location": event.location, "url": event.url, "rrule": ""}


def _cache(db: Any, name: str) -> tuple[float, str, list[dict[str, Any]]] | None:
    row = db.one("SELECT fetched_at, etag, events FROM calendar_cache WHERE name = ?", (name,)) if db is not None else None
    if row is None:
        return None
    try:
        events = json.loads(row["events"] or "[]")
    except ValueError:
        events = []
    return float(row["fetched_at"] or 0), str(row["etag"] or ""), [_revive(item) for item in events]


def _store(db: Any, name: str, source: str, etag: str, events: list[dict[str, Any]]) -> None:
    if db is None:
        return
    plain = [{**item, "start": item["start"].isoformat(), "end": item["end"].isoformat()} for item in events]
    db.execute(
        "INSERT INTO calendar_cache (name, source, etag, fetched_at, events) VALUES (?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET source = excluded.source, etag = excluded.etag, fetched_at = excluded.fetched_at, events = excluded.events",
        (name, source, etag, now(), json.dumps(plain, ensure_ascii=False, default=str)),
    )


def _touch(db: Any, name: str) -> None:
    if db is not None:
        db.execute("UPDATE calendar_cache SET fetched_at = ? WHERE name = ?", (now(), name))


def _revive(item: dict[str, Any]) -> dict[str, Any]:
    return {**item, "start": datetime.fromisoformat(item["start"]), "end": datetime.fromisoformat(item["end"])}


class CalendarProvider:
    """Провайдер календаря: чтение всегда, запись — если ``writable``; подписки обновляются ``refresh``."""

    kind = "base"
    writable = False

    def __init__(self, name: str, tz: Any = timezone.utc) -> None:
        self.name = name
        self.tz = tz
        self.fetched_at: float | None = None  # подписки: когда получены данные

    async def events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        raise NotImplementedError  # pragma: no cover - интерфейс

    async def create(self, event: CalendarEvent) -> str:
        raise CalendarError(f"Календарь «{self.name}» только для чтения", code="calendar.read-only")

    async def update(self, event_id: str, changes: dict[str, Any]) -> CalendarEvent:
        raise CalendarError(f"Календарь «{self.name}» только для чтения", code="calendar.read-only")

    async def delete(self, event_id: str) -> None:
        raise CalendarError(f"Календарь «{self.name}» только для чтения", code="calendar.read-only")

    async def refresh(self) -> int | None:
        return None

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "writable": self.writable, "fetched_at": self.fetched_at}


# --- личный календарь: файл ICS ------------------------------------------------------------------------------------------


class LocalCalendar(CalendarProvider):
    kind = "local"
    writable = True

    def __init__(self, name: str, path: Path, tz: Any = timezone.utc) -> None:
        super().__init__(name, tz)
        self.path = path

    def _read(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        return [ics.read_event(component, self.tz) for component in ics.parse(self.path.read_text("utf-8"))["events"]]

    def _write(self, events: list[dict[str, Any]]) -> None:
        write_text_atomic(self.path, ics.to_ics(events, self.name))

    async def events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        return [event for raw in self._read() for event in materialize(raw, self.name, self.tz, start, end)]

    async def create(self, event: CalendarEvent) -> str:
        uid = event.id or new_id("evt")
        events = self._read()
        events.append(_raw(event, uid))
        self._write(events)
        return uid

    async def update(self, event_id: str, changes: dict[str, Any]) -> CalendarEvent:
        events = self._read()
        for index, raw in enumerate(events):
            if raw["uid"] == event_id:
                updated = {**raw, **{key: value for key, value in changes.items() if key in ("title", "start", "end", "all_day", "description", "location")}}
                events[index] = updated
                self._write(events)
                return CalendarEvent(event_id, updated["title"], updated["start"], updated["end"], self.name, updated["all_day"], updated["description"], updated["location"])
        raise CalendarError(f"Событие {event_id} не найдено в календаре «{self.name}»", code="calendar.not-found")

    async def delete(self, event_id: str) -> None:
        events = self._read()
        kept = [raw for raw in events if raw["uid"] != event_id]
        if len(kept) == len(events):
            raise CalendarError(f"Событие {event_id} не найдено в календаре «{self.name}»", code="calendar.not-found")
        self._write(kept)


# --- подписка: ICS-ссылка или файл, только чтение, с кэшем ---------------------------------------------------------------


class IcsSubscription(CalendarProvider):
    kind = "ics"

    def __init__(self, name: str, source: str, tz: Any, db: Any, *, http: Http | None = None, ttl_s: float = CACHE_TTL_S) -> None:
        super().__init__(name, tz)
        self.source = source
        self.db = db
        self.http = http
        self.ttl_s = ttl_s

    async def events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        cached = await self._raw()
        self.fetched_at = cached[0]
        return [event for raw in cached[1] for event in materialize(raw, self.name, self.tz, start, end)]

    async def _raw(self) -> tuple[float, list[dict[str, Any]]]:
        cached = _cache(self.db, self.name)
        if cached is not None and now() - cached[0] < self.ttl_s:
            return cached[0], cached[2]
        if cached is None:  # первый раз — обязательно скачать; просроченный кэш обновляем, но и он сойдёт при отказе сети
            await self.refresh()
        else:
            try:
                await self.refresh()
            except Chebubryator3000Error as exc:
                log.warning("Подписка не обновилась, показан кэш", calendar=self.name, error=str(exc))
        cached = _cache(self.db, self.name)
        return (cached[0], cached[2]) if cached else (now(), [])

    async def refresh(self) -> int:
        cached = _cache(self.db, self.name)
        etag = cached[1] if cached else ""
        if re.match(r"^https?://", self.source):
            if self.http is None:
                raise CalendarError(f"Подписке «{self.name}» нужен HTTP-клиент", code="calendar.config")
            response = await self.http.request("GET", self.source, headers={"Accept": "text/calendar", **({"If-None-Match": etag} if etag else {})}, timeout=30)
            if response.status == 304 and cached is not None:
                _touch(self.db, self.name)
                return len(cached[2])
            if not response.ok:
                raise CalendarError(f"Подписка «{self.name}»: HTTP {response.status}", code="calendar.fetch")
            text = response.text()
            etag = response.headers.get("ETag") or response.headers.get("etag") or ""
        else:
            path = Path(self.source).expanduser()
            if not path.is_file():
                raise CalendarError(f"Файл подписки «{self.name}» не найден: {path}", code="calendar.fetch")
            text = path.read_text("utf-8")
        events = [dict(ics.read_event(component, self.tz), exdates=ics.exdates_of(component, self.tz)) for component in ics.parse(text)["events"]]
        _store(self.db, self.name, self.source, etag, events)
        return len(events)


# --- Google Calendar -----------------------------------------------------------------------------------------------------


class GoogleCalendar(CalendarProvider):
    kind = "google"
    writable = True

    def __init__(self, name: str, http: Http, token: str, tz: Any, *, calendar_id: str = "primary", base_url: str = "") -> None:
        super().__init__(name, tz)
        self.http = http
        self.token = token
        self.calendar_id = calendar_id
        self.base = base_url.rstrip("/")  # адрес API можно заменить (прокси, тестовый сервер); по умолчанию — Google
        self.host = urlparse(self.base or GOOGLE_EVENTS).netloc

    def _base(self) -> str:
        return self.base or f"{GOOGLE_EVENTS}/{quote(self.calendar_id, safe='')}/events"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}

    async def _call(self, method: str, url: str, *, body: dict[str, Any] | None = None, params: dict[str, Any] | None = None, what: str = "") -> Any:
        response = await self.http.request(method, url, json_body=body, params=params, headers=self._headers(), timeout=30)
        if not response.ok:
            detail = response.text()[:200]
            raise CalendarError(f"Google Calendar ({what}): HTTP {response.status}: {detail}", code=f"calendar.http.{response.status}")
        return response.json() if response.body else {}

    async def events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        data = await self._call("GET", self._base(), params={"timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true", "orderBy": "startTime", "maxResults": 2500}, what="список событий")
        return [_google_event(item, self.name) for item in data.get("items") or []]

    async def create(self, event: CalendarEvent) -> str:
        data = await self._call("POST", self._base(), body=_google_body(event), what="создание события")
        return str(data.get("id") or "")

    async def update(self, event_id: str, changes: dict[str, Any]) -> CalendarEvent:
        body: dict[str, Any] = {}
        for ours, theirs in (("title", "summary"), ("description", "description"), ("location", "location")):
            if ours in changes:
                body[theirs] = str(changes[ours])
        if changes.get("start") is not None and changes.get("end") is not None:
            body["start"] = _google_block(changes["start"], bool(changes.get("all_day")))
            body["end"] = _google_block(changes["end"], bool(changes.get("all_day")))
        data = await self._call("PATCH", f"{self._base()}/{quote(event_id, safe='')}", body=body, what="изменение события")
        return _google_event(data, self.name)

    async def delete(self, event_id: str) -> None:
        response = await self.http.request("DELETE", f"{self._base()}/{quote(event_id, safe='')}", headers=self._headers(), timeout=30)
        if response.status not in (200, 204, 404, 410):
            raise CalendarError(f"Google Calendar (удаление события): HTTP {response.status}", code=f"calendar.http.{response.status}")


def _google_event(item: dict[str, Any], calendar: str) -> CalendarEvent:
    start, end = item.get("start") or {}, item.get("end") or start

    def moment(block: dict[str, Any]) -> tuple[datetime, bool]:
        if block.get("date"):
            return datetime.fromisoformat(block["date"]).replace(tzinfo=timezone.utc), True
        return datetime.fromisoformat(block["dateTime"].replace("Z", "+00:00")).astimezone(timezone.utc), False

    first, all_day = moment(start)
    last, _ = moment(end)
    if all_day and last <= first:
        last = first + timedelta(days=1)
    return CalendarEvent(str(item.get("id") or ""), str(item.get("summary") or "(без названия)"), first, last, calendar, all_day, str(item.get("description") or ""), str(item.get("location") or ""), str(item.get("htmlLink") or ""), str(item.get("status") or "confirmed"), {"htmlLink": item.get("htmlLink"), "organizer": item.get("organizer")})


def _google_block(moment: datetime, all_day: bool) -> dict[str, str]:
    """Блок даты Google: весь день — датой, иначе моментом UTC."""
    if all_day:
        return {"date": moment.astimezone(timezone.utc).strftime("%Y-%m-%d")}
    return {"dateTime": moment.astimezone(timezone.utc).isoformat()}


def _google_body(event: CalendarEvent) -> dict[str, Any]:
    body: dict[str, Any] = {"summary": event.title, "start": _google_block(event.start, event.all_day), "end": _google_block(event.end, event.all_day)}
    if event.description:
        body["description"] = event.description
    if event.location:
        body["location"] = event.location
    return body


# --- CalDAV --------------------------------------------------------------------------------------------------------------


class CalDAVCalendar(CalendarProvider):
    kind = "caldav"
    writable = True

    def __init__(self, name: str, http: Http, url: str, tz: Any, *, headers: dict[str, str] | None = None) -> None:
        super().__init__(name, tz)
        self.http = http
        self.url = url.rstrip("/")
        self.headers = headers or {}

    async def _raw(self) -> list[dict[str, Any]]:
        response = await self.http.request("GET", self.url, headers={"Accept": "text/calendar", **self.headers}, timeout=30)
        if not response.ok:
            raise CalendarError(f"CalDAV «{self.name}»: HTTP {response.status}", code=f"calendar.http.{response.status}")
        return [dict(ics.read_event(component, self.tz), exdates=ics.exdates_of(component, self.tz)) for component in ics.parse(response.text())["events"]]

    async def events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        return [event for raw in await self._raw() for event in materialize(raw, self.name, self.tz, start, end)]

    async def _put(self, uid: str, event: dict[str, Any], *, create: bool) -> None:
        headers = {"Content-Type": "text/calendar; charset=utf-8", **self.headers, **({"If-None-Match": "*"} if create else {})}
        response = await self.http.request("PUT", f"{self.url}/{quote(uid, safe='')}.ics", data=ics.to_ics([event], self.name).encode("utf-8"), headers=headers, timeout=30)
        if response.status == 412:
            raise Conflict(f"Событие {uid} уже существует в «{self.name}»")
        if response.status not in (200, 201, 204):
            raise CalendarError(f"CalDAV «{self.name}» (запись события): HTTP {response.status}", code=f"calendar.http.{response.status}")

    async def create(self, event: CalendarEvent) -> str:
        uid = new_id("evt")
        await self._put(uid, _raw(event, uid), create=True)
        return uid

    async def update(self, event_id: str, changes: dict[str, Any]) -> CalendarEvent:
        for raw in await self._raw():
            if raw["uid"] == event_id:
                updated = {**raw, **{key: value for key, value in changes.items() if key in ("title", "start", "end", "all_day", "description", "location")}}
                await self._put(event_id, updated, create=False)
                return CalendarEvent(event_id, updated["title"], updated["start"], updated["end"], self.name, updated["all_day"], updated["description"], updated["location"])
        raise CalendarError(f"Событие {event_id} не найдено в календаре «{self.name}»", code="calendar.not-found")

    async def delete(self, event_id: str) -> None:
        response = await self.http.request("DELETE", f"{self.url}/{quote(event_id, safe='')}.ics", headers=self.headers, timeout=30)
        if response.status not in (200, 204, 404, 410):
            raise CalendarError(f"CalDAV «{self.name}» (удаление события): HTTP {response.status}", code=f"calendar.http.{response.status}")


# --- подписка: HTML-страница с расписанием ------------------------------------------------------------------------------


class HtmlSchedule(CalendarProvider):
    kind = "html"

    def __init__(self, name: str, url: str, tz: Any, db: Any, *, http: Http | None = None, ttl_s: float = CACHE_TTL_S, start_date: date | None = None) -> None:
        super().__init__(name, tz)
        self.url = url
        self.db = db
        self.http = http
        self.ttl_s = ttl_s
        self.start_date = start_date

    async def events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        cached = _cache(self.db, self.name)
        if cached is None or now() - cached[0] >= self.ttl_s:
            try:
                await self.refresh()
            except Chebubryator3000Error as exc:
                if cached is None:
                    raise
                log.warning("Расписание не обновилось, показан кэш", calendar=self.name, error=str(exc))
            cached = _cache(self.db, self.name)
        if cached is None:
            return []
        self.fetched_at = cached[0]
        return [event for raw in cached[2] for event in materialize(raw, self.name, self.tz, start, end)]

    async def refresh(self) -> int:
        if self.http is None:
            raise CalendarError(f"Подписке «{self.name}» нужен HTTP-клиент", code="calendar.config")
        cached = _cache(self.db, self.name)
        headers = {"If-None-Match": cached[1]} if cached and cached[1] else {}
        response = await self.http.request("GET", self.url, headers=headers, timeout=30)
        if response.status == 304 and cached is not None:
            _touch(self.db, self.name)
            return len(cached[2])
        if not response.ok:
            raise CalendarError(f"Расписание «{self.name}»: HTTP {response.status}", code="calendar.fetch")
        events = parse_timetable(response.text(), self.tz, self.start_date)
        _store(self.db, self.name, self.url, response.headers.get("ETag") or response.headers.get("etag") or "", events)
        return len(events)


def parse_timetable(markup: str, tz: Any, start_date: date | None = None) -> list[dict[str, Any]]:
    """Расписание из HTML-таблицы (лучшее усилие): строка заголовка с днями недели задаёт колонки, в остальных строках
    первая ячейка — время («9:00–10:30»), прочие — занятия. Неделя отсчитывается от даты на странице или ``start_date``."""
    anchor = start_date or _date_on_page(markup) or _monday(date.today())
    monday = _monday(anchor)
    found: dict[tuple[int, str, str], dict[str, Any]] = {}
    for table in re.findall(r"<table\b.*?</table>", markup, flags=re.S | re.I):
        rows = re.findall(r"<tr\b.*?</tr>", table, flags=re.S | re.I)
        columns: list[int | None] | None = None
        for row in rows:
            cells = [_text(cell) for cell in re.findall(r"<t[hd]\b[^>]*>(.*?)</t[hd]>", row, flags=re.S | re.I)]
            if columns is None:
                days = [_weekday(cell) for cell in cells]
                if sum(day is not None for day in days) >= 3:
                    columns = days
                continue
            match = _TIME.search(cells[0]) if cells else None
            if not match or len(cells) < 2:
                continue
            first = time(int(match.group(1)), int(match.group(2)))
            last = time(int(match.group(3)), int(match.group(4)))
            for index, cell in enumerate(cells):
                if index == 0 or index >= len(columns) or columns[index] is None or not cell.strip() or _TIME.search(cell):
                    continue
                key = (columns[index], cell.strip(), match.group(0))
                if key in found:
                    continue
                begin = datetime.combine(monday + timedelta(days=columns[index]), first, tzinfo=tz).astimezone(timezone.utc)
                finish = datetime.combine(monday + timedelta(days=columns[index]), last, tzinfo=tz).astimezone(timezone.utc)
                found[key] = {"uid": f"evt_{stable_hash([columns[index], cell.strip(), match.group(0)], length=12)}", "title": cell.strip()[:200], "start": begin, "end": finish, "all_day": False, "description": "", "location": "", "url": "", "rrule": f"FREQ=WEEKLY;BYDAY={BYDAY[columns[index]]}", "status": "confirmed"}
    return list(found.values())


def _text(cell: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cell)).strip()


def _weekday(cell: str) -> int | None:
    for word in re.split(r"[\s,./]+", cell.strip().lower()):
        if word in WEEKDAY_WORDS:
            return WEEKDAY_WORDS[word]
    return None


def _date_on_page(markup: str) -> date | None:
    match = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", markup)
    if not match:
        return None
    try:
        return date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
    except ValueError:
        return None


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


__all__ = ["CalDAVCalendar", "CalendarError", "CalendarProvider", "GoogleCalendar", "HtmlSchedule", "IcsSubscription", "LocalCalendar", "materialize", "parse_timetable"]
