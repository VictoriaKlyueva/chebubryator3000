"""Cron из пяти полей (минута час день месяц день_недели) для планировщика (FR-TASK-008): разбор и следующий момент.

Поддерживаются ``*``, списки ``1,15``, диапазоны ``9-17``, шаги ``*/10`` и ``1-30/5``, имена месяцев и дней недели
(``JAN``, ``sun``). Как в классическом cron: если ограничены и день месяца, и день недели — достаточно любого из них.
Расчёт ведётся в часовом поясе задания, поэтому переходы летнего времени учитываются.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import datetime, timedelta

from chebubryator3000.core.errors import ValidationError

MONTHS = {name.upper(): number for number, name in enumerate(calendar.month_abbr) if name}
WEEKDAYS = {name.upper(): number for number, name in enumerate(calendar.day_abbr)}  # SUN = 0
MAX_DAYS = 1500  # горизонт ~4 года: дальше повторяемого момента нет
ALL_DAYS = frozenset(range(1, 32))
ALL_WEEKDAYS = frozenset(range(7))


@dataclass(slots=True, frozen=True)
class Cron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    text: str

    @classmethod
    def parse(cls, text: str) -> Cron:
        """Разобрать выражение; ошибка — с указанием поля (проверка при создании задания)."""
        parts = str(text or "").split()
        if len(parts) != 5:
            raise ValidationError(f"Cron «{text}»: нужно 5 полей — минута час день месяц день недели (например, «0 9 * * 1-5»)", details={"cron": text})
        try:
            return cls(
                frozenset(_expand(parts[0], 0, 59, "минуты")),
                frozenset(_expand(parts[1], 0, 23, "часы")),
                frozenset(_expand(parts[2], 1, 31, "день месяца")),
                frozenset(_expand(parts[3], 1, 12, "месяц", MONTHS)),
                frozenset(_expand(parts[4], 0, 6, "день недели", WEEKDAYS)),
                " ".join(parts),
            )
        except ValueError as exc:
            raise ValidationError(f"Cron «{text}»: {exc}", details={"cron": text}) from exc

    def day_matches(self, moment: datetime) -> bool:
        if self.days != ALL_DAYS and self.weekdays != ALL_WEEKDAYS:
            return moment.day in self.days or (moment.weekday() + 1) % 7 in self.weekdays
        return moment.day in self.days and (moment.weekday() + 1) % 7 in self.weekdays

    def next_after(self, moment: datetime) -> datetime | None:
        """Первый момент строго после ``moment`` (в том же часовом поясе) или ``None`` — горизонт исчерпан."""
        current = (moment + timedelta(minutes=1)).replace(second=0, microsecond=0)
        for _ in range(MAX_DAYS):
            if current.month not in self.months:  # прыжок к первому дню следующего месяца
                year, month = (current.year + 1, 1) if current.month == 12 else (current.year, current.month + 1)
                current = current.replace(year=year, month=month, day=1, hour=0, minute=0)
                continue
            if self.day_matches(current):
                for hour in sorted(self.hours):
                    for minute in sorted(self.minutes):
                        candidate = current.replace(hour=hour, minute=minute)
                        if candidate > moment:
                            return candidate
            current = (current + timedelta(days=1)).replace(hour=0, minute=0)
        return None


def _expand(field: str, low: int, high: int, what: str, names: dict[str, int] | None = None) -> list[int]:
    """Поле cron → список значений диапазона; ``names`` — подстановка ``MON`` → 1, ``JAN`` → 1."""
    text = field.strip().upper()
    for name, number in (names or {}).items():
        text = text.replace(name, str(number))
    values: list[int] = []
    for piece in text.split(","):
        if not piece:
            raise ValueError(f"пустой элемент в поле «{what}»")
        step = 1
        if "/" in piece:
            piece, raw_step = piece.split("/", 1)
            if not raw_step.isdigit() or int(raw_step) < 1:
                raise ValueError(f"шаг в поле «{what}» должен быть положительным целым")
            step = int(raw_step)
        if piece == "*":
            start, end = low, high
        elif "-" in piece:
            bounds = piece.split("-", 1)
            if not (bounds[0].isdigit() and bounds[1].isdigit()):
                raise ValueError(f"«{piece}» в поле «{what}» — не диапазон чисел")
            start, end = int(bounds[0]), int(bounds[1])
        else:
            if not piece.isdigit():
                raise ValueError(f"«{piece}» в поле «{what}» — не число")
            start = int(piece)
            end = high if step != 1 else start  # «5/15» — от 5 до конца диапазона с шагом
        if start < low or end > high or start > end:
            raise ValueError(f"значения {start}–{end} вне {low}–{high} в поле «{what}»")
        values.extend(range(start, end + 1, step))
    return values


__all__ = ["Cron"]
