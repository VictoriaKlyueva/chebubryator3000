"""iCalendar (RFC 5545) в минимальном объёме: разбор VEVENT (пояса, целые дни, повторы), раскрытие простых повторов
на период и запись календаря в файл. Нужно личному календарю (``~/.chebubryator3000/calendar.ics``), подпискам по ICS-ссылке
и CalDAV. Все моменты приводятся к UTC; повтор раскрыается в локальном времени начала — 9:00 остаётся 9:00 и после
перехода летнего времени.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
MAX_OCCURRENCES = 5000  # повтор раскрыается не дальше: защита от бесконечных правил
PRODID = "-//chebubryator3000//calendar 1.0//RU"
_DATETIME = re.compile(r"^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})?(Z)?)?$")


class IcsError(ValueError):
    """Файл не разбирается как iCalendar."""


@dataclass(slots=True)
class Component:
    properties: dict[str, list[tuple[dict[str, str], str]]] = field(default_factory=dict)

    def first(self, name: str) -> str:
        found = self.properties.get(name.upper())
        return found[0][1] if found else ""

    def all(self, name: str) -> list[str]:
        return [value for _params, value in self.properties.get(name.upper(), [])]

    def params(self, name: str) -> dict[str, str]:
        found = self.properties.get(name.upper())
        return found[0][0] if found else {}


def unfold(text: str) -> list[str]:
    """Строки файла с восстановлением свёрнутых (продолжение начинается с пробела или табуляции)."""
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw:
            lines.append(raw)
    return lines


def parse(text: str) -> dict[str, list[Component]]:
    """Разобрать VCALENDAR: ``events`` — VEVENT, ``zones`` — VTIMEZONE (сами пояса берутся из базы IANA)."""
    events: list[Component] = []
    zones: list[Component] = []
    stack: list[tuple[str, Component]] = []
    for line in unfold(text):
        name, _, value = line.partition(":")
        props = name.split(";")
        key = props[0].upper()
        params = dict(piece.split("=", 1) for piece in props[1:] if "=" in piece)
        if key == "BEGIN":
            stack.append((value.strip().upper(), Component()))
        elif key == "END":
            if not stack:
                raise IcsError(f"END без BEGIN: {value}")
            kind, component = stack.pop()
            if kind == "VEVENT":
                events.append(component)
            elif kind == "VTIMEZONE":
                zones.append(component)
        elif stack:
            stack[-1][1].properties.setdefault(key, []).append(({k.upper(): v for k, v in params.items()}, value))
    return {"events": events, "zones": zones}


def parse_dt(value: str, params: dict[str, str], default_tz: Any = timezone.utc) -> tuple[datetime, bool]:
    """Значение свойства даты: ``(момент в UTC, весь день)``. ``;VALUE=DATE`` — весь день; ``Z`` — UTC; ``TZID`` — именованный пояс."""
    text = value.strip()
    all_day = params.get("VALUE", "").upper() == "DATE" or (len(text) == 8 and text.isdigit())
    match = _DATETIME.match(text)
    if not match:
        raise IcsError(f"Дата «{value}» не разбирается")
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if all_day or not match.group(4):
        tz = _zone(params.get("TZID"), default_tz)
        return datetime.combine(date(year, month, day), time.min, tzinfo=tz).astimezone(timezone.utc), True
    moment = datetime(year, month, day, int(match.group(4)), int(match.group(5)), int(match.group(6) or 0))
    if match.group(7):
        return moment.replace(tzinfo=timezone.utc), False
    return moment.replace(tzinfo=_zone(params.get("TZID"), default_tz)).astimezone(timezone.utc), False


def _zone(name: str | None, default_tz: Any) -> Any:
    if not name:
        return default_tz
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - неизвестный идентификатор пояса: берём пояс по умолчанию
        return default_tz


def to_ics_datetime(moment: datetime, *, all_day: bool = False) -> tuple[str, str]:
    """Момент → ``(параметры, значение)`` для ICS: весь день — датой, иначе UTC."""
    if all_day:
        return "VALUE=DATE", moment.astimezone(timezone.utc).strftime("%Y%m%d")
    return "", moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def read_event(component: Component, default_tz: Any = timezone.utc) -> dict[str, Any]:
    """VEVENT → словарь события (моменты в UTC)."""
    start, all_day = parse_dt(component.first("DTSTART"), component.params("DTSTART"), default_tz)
    if component.first("DTEND"):
        end, _ = parse_dt(component.first("DTEND"), component.params("DTEND"), default_tz)
    elif component.first("DURATION"):
        end = start + _duration(component.first("DURATION"))
    else:
        end = start + (timedelta(days=1) if all_day else timedelta(0))
    return {
        "uid": component.first("UID") or start.strftime("%Y%m%dT%H%M%S"),
        "title": _unescape(component.first("SUMMARY")) or "(без названия)",
        "start": start,
        "end": end,
        "all_day": all_day,
        "description": _unescape(component.first("DESCRIPTION")),
        "location": _unescape(component.first("LOCATION")),
        "url": component.first("URL"),
        "rrule": component.first("RRULE"),
        "recurrence_id": component.first("RECURRENCE-ID"),
        "status": component.first("STATUS").lower(),
    }


def _duration(text: str) -> timedelta:
    match = re.fullmatch(r"([+-]?)P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", text.strip())
    if not match:
        return timedelta(0)
    weeks, days, hours, minutes, seconds = (int(group) if group else 0 for group in match.groups()[1:])
    return timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds) * (-1 if match.group(1) == "-" else 1)


def expand(event: dict[str, Any], window_end: datetime, default_tz: Any = timezone.utc) -> list[dict[str, Any]]:
    """Все попадания события до ``window_end`` (эпоха UTC): без повтора — одно, с RRULE — по правилу, без исключений."""
    start, end = event["start"], event["end"]
    length = end - start
    if not event.get("rrule"):
        return [event]
    return [{**event, "start": moment, "end": moment + length, "rrule": ""} for moment in _occurrences(start, event["rrule"], event.get("exdates") or [], window_end, default_tz)]


def _occurrences(start: datetime, rrule: str, exdates: list[datetime], window_end: datetime, tz: Any) -> list[datetime]:
    """Моменты повтора до ``window_end`` (UTC). Повтор идёт в локальном времени пояса ``tz``: COUNT и UNTIL считаются
    от начала серии, исключения (EXDATE) убирают отдельные попадания."""
    parts = dict(piece.split("=", 1) for piece in rrule.split(";") if "=" in piece)
    freq = parts.get("FREQ", "").upper()
    interval = max(1, int(parts.get("INTERVAL") or 1))
    limit = int(parts["COUNT"]) if parts.get("COUNT", "").isdigit() else None
    until = parse_dt(parts["UNTIL"], {}, tz)[0] if parts.get("UNTIL") else None
    days = [WEEKDAYS[name.strip()[-2:]] for name in parts.get("BYDAY", "").split(",") if name.strip()[-2:] in WEEKDAYS]
    base = start.astimezone(tz).replace(tzinfo=None)  # локальное время начала без пояса
    excluded = {moment.timestamp() for moment in exdates}
    found: list[datetime] = []
    for count, candidate in enumerate(_walk(freq, interval, days, base), start=1):
        moment = candidate.replace(tzinfo=tz).astimezone(timezone.utc)
        if (until and moment > until) or moment >= window_end:
            break
        if moment.timestamp() not in excluded:
            found.append(moment)
        if limit and count >= limit:
            break
    return found


def _walk(freq: str, interval: int, days: list[int], base: datetime) -> list[datetime]:
    """Кандидаты повторов в локальном времени от начала события вперёд (до горизонта), по порядку."""
    if freq == "DAILY":
        return [base + timedelta(days=index) for index in range(0, MAX_OCCURRENCES, interval)]
    if freq == "WEEKLY" and days:
        week = base - timedelta(days=base.weekday())
        moments: list[datetime] = []
        for number in range(MAX_OCCURRENCES // 7):
            first = week + timedelta(weeks=number * interval)
            moments.extend(first + timedelta(days=day) for day in sorted(days) if first + timedelta(days=day) >= base)
        return moments
    if freq == "WEEKLY":
        return [base + timedelta(weeks=index) for index in range(MAX_OCCURRENCES // 7)]
    if freq == "MONTHLY":
        moments: list[datetime] = []
        for index in range(MAX_OCCURRENCES):
            year, month = _shift_month(base.year, base.month, index * interval)
            try:
                moments.append(base.replace(year=year, month=month))
            except ValueError:  # в месяце нет такого дня (31-е) — месяц пропускается
                continue
        return moments
    if freq == "YEARLY":
        moments = []
        for index in range(MAX_OCCURRENCES // 365 + 1):
            try:
                moments.append(base.replace(year=base.year + index * interval))
            except ValueError:  # 29 февраля в невисокосном году
                continue
        return moments
    return [base]


def _shift_month(year: int, month: int, shift: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + shift
    return total // 12, total % 12 + 1


def exdates_of(component: Component, default_tz: Any = timezone.utc) -> list[datetime]:
    return [parse_dt(value, params, default_tz)[0] for params, value in component.properties.get("EXDATE", [])]


# --- запись -------------------------------------------------------------------------------------------------------------


def to_ics(events: list[dict[str, Any]], name: str = "chebubryator3000") -> str:
    """Календарь из событий (словари в формате ``read_event``)."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN", f"X-WR-CALNAME:{_escape(name)}"]
    for event in events:
        lines += ["BEGIN:VEVENT", f"UID:{event['uid']}", f"DTSTAMP:{stamp}"]
        params, value = to_ics_datetime(event["start"], all_day=bool(event.get("all_day")))
        lines.append(f"DTSTART{';' + params if params else ''}:{value}")
        params, value = to_ics_datetime(event["end"], all_day=bool(event.get("all_day")))
        lines.append(f"DTEND{';' + params if params else ''}:{value}")
        for key, field_name in (("SUMMARY", "title"), ("DESCRIPTION", "description"), ("LOCATION", "location"), ("URL", "url")):
            if event.get(field_name):
                lines.append(f"{key}:{_escape(str(event[field_name]))}")
        if event.get("rrule"):
            lines.append(f"RRULE:{event['rrule']}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def _fold(line: str) -> str:
    return line if len(line) <= 73 else line[:73] + "\r\n " + _fold(line[73:])


def _escape(text: str) -> str:
    return str(text).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n")


def _unescape(text: str) -> str:
    return re.sub(r"\\(.)", lambda match: {"n": "\n", "N": "\n"}.get(match.group(1), match.group(1)), text)


__all__ = ["IcsError", "Component", "MAX_OCCURRENCES", "PRODID", "expand", "exdates_of", "parse", "parse_dt", "read_event", "to_ics", "to_ics_datetime", "unfold"]
