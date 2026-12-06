"""Время: единые функции, чтобы в журнале, трассах и логах были сравнимые значения."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, available_timezones


def now() -> float:
    """Текущее время в секундах UNIX (UTC)."""
    return time.time()


def now_ns() -> int:
    """Текущее время в наносекундах (для спанов OTel)."""
    return time.time_ns()


def iso(ts: float | None = None, *, ms: bool = True) -> str:
    """ISO-8601 в UTC с миллисекундами: ``2026-12-03T10:11:12.345Z``."""
    dt = datetime.fromtimestamp(now() if ts is None else ts, tz=UTC)
    return dt.isoformat(timespec="milliseconds" if ms else "seconds").replace("+00:00", "Z")


def parse_iso(text: str) -> float:
    """Разбор ISO-8601 (с зоной или без — тогда UTC) в секунды UNIX."""
    text = text.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def local_iso(ts: float, tz: str | None = None) -> str:
    """Локальное представление времени для интерфейсов."""
    zone = ZoneInfo(tz) if tz else None
    return datetime.fromtimestamp(ts, zone).strftime("%Y-%m-%d %H:%M:%S")


def human_duration(seconds: float) -> str:
    """``83.4`` → ``«1 м 23 с»``; для интерфейсов."""
    seconds = max(0.0, float(seconds))
    if seconds < 1:
        return f"{int(seconds * 1000)} мс"
    if seconds < 60:
        return f"{seconds:.1f} с"
    minutes, sec = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes} м {sec} с"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} ч {minutes} м"


def day_key(ts: float, tz: str | None = None) -> str:
    """Ключ дня для агрегатов расхода (``YYYY-MM-DD``)."""
    zone = ZoneInfo(tz) if tz else UTC
    return datetime.fromtimestamp(ts, zone).strftime("%Y-%m-%d")


def valid_timezone(name: str) -> bool:
    """Проверка имени часового пояса IANA."""
    return name in available_timezones()


def offset_until_next(dt: datetime) -> float:
    """Секунд до ближайшего момента ``dt``."""
    return max(0.0, (dt - datetime.now(tz=UTC)).total_seconds())


__all__ = [
    "UTC",
    "datetime",
    "timedelta",
    "now",
    "now_ns",
    "iso",
    "parse_iso",
    "local_iso",
    "human_duration",
    "day_key",
    "valid_timezone",
    "offset_until_next",
]
