"""Событие календаря — общая модель для личного календаря, Google, CalDAV и подписок (FR-AST-003, FR-AST-004)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
FIELDS = ("title", "start", "end", "all_day", "description", "location")


@dataclass(slots=True)
class CalendarEvent:
    id: str
    title: str
    start: datetime  # UTC
    end: datetime  # UTC; для целого дня — начало следующего дня (как в iCalendar)
    calendar: str = ""
    all_day: bool = False
    description: str = ""
    location: str = ""
    url: str = ""
    status: str = "confirmed"
    extra: dict[str, Any] = field(default_factory=dict)  # данные провайдера: ссылка, etag, организатор

    @property
    def length_minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)

    def overlaps(self, start: datetime, end: datetime) -> bool:
        return self.start < end and self.end > start

    def when(self, tz: Any = timezone.utc) -> str:
        """Когда — по-человечески в поясе ``tz``: «чт 03.12 18:00–19:00», «чт 03.12 весь день», «чт 03.12 – пт 04.12»."""
        first = self.start.astimezone(tz)
        if self.all_day:  # конец — исключающий: последний день на мгновение раньше
            last = (self.end - timedelta(microseconds=1)).astimezone(tz)
            span = f"{WEEKDAYS[first.weekday()]} {first.strftime('%d.%m')}"
            return span if last.date() == first.date() else f"{span} – {WEEKDAYS[last.weekday()]} {last.strftime('%d.%m')}"
        if first.date() == self.end.astimezone(tz).date():
            return f"{WEEKDAYS[first.weekday()]} {first.strftime('%d.%m %H:%M')}–{self.end.astimezone(tz).strftime('%H:%M')}"
        return f"{WEEKDAYS[first.weekday()]} {first.strftime('%d.%m %H:%M')} – {self.end.astimezone(tz).strftime('%d.%m %H:%M')}"

    def to_dict(self, tz: Any = timezone.utc) -> dict[str, Any]:
        data = asdict(self)
        data["start"] = self.start.astimezone(tz).isoformat()
        data["end"] = self.end.astimezone(tz).isoformat()
        data["when"] = self.when(tz)
        return data
