"""Подсчёт и оценка токенов.

Точной tokenizer-библиотеки ядро не требует: оценка по символам калибруется по факту — после каждого вызова шлюз
сообщает реальный расход, и коэффициент подстраивается (медианное скольжение). Если установлена ``tiktoken``,
по желанию используется она (необязательная зависимость).
"""

from __future__ import annotations

import json
import threading
from typing import Any

from chebubryator3000.core.jsonutil import to_jsonable


def estimate_chars(text: str, chars_per_token: float = 4.0) -> int:
    """Оценка токенов текста: ASCII ~ 4 знака/токен, не-ASCII (кириллица) ~ 2 знака/токен."""
    if not text:
        return 0
    ascii_chars = 0
    other_chars = 0
    for ch in text:
        if ch.isascii():
            if not ch.isspace():
                ascii_chars += 1
        else:
            other_chars += 1
    base = ascii_chars / max(1.5, chars_per_token) + other_chars / 2.0
    words = text.count(" ") + text.count("\n") + 1
    return max(1, int(base + words * 0.35))


class TokenEstimator:
    """Оценщик с калибровкой: ``count(text)`` → токены; ``observe(estimated, actual)`` уточняет коэффициент."""

    def __init__(self, chars_per_token: float = 4.0) -> None:
        self.chars_per_token = chars_per_token
        self.ratio = 1.0
        self._lock = threading.Lock()
        self._samples: list[float] = []
        self._tiktoken: Any | None = None
        self._tiktoken_failed = False

    def count(self, text: str) -> int:
        if self._tiktoken is not None:
            try:
                return len(self._tiktoken.encode(text, disallowed_special=()))
            except Exception:  # pragma: no cover - защитная ветка
                pass
        return max(1, int(estimate_chars(text, self.chars_per_token) * self.ratio)) if text else 0

    def count_messages(self, messages: list[dict[str, Any]]) -> int:
        """Оценка промпта: сообщения + накладные расходы протокола (~4 токена на сообщение)."""
        total = 0
        for message in messages:
            content = message.get("content")
            if isinstance(content, str):
                total += self.count(content)
            elif content:
                total += self.count(json.dumps(to_jsonable(content), ensure_ascii=False))
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                total += self.count(function.get("name", "")) + self.count(function.get("arguments", ""))
            total += 6
        return total

    def observe(self, estimated: int, actual: int, *, window: int = 50) -> None:
        """Учесть факт: скользящая медиана отношения «факт / оценка» (устойчива к выбросам)."""
        if estimated <= 0 or actual <= 0:
            return
        with self._lock:
            self._samples.append(actual / estimated)
            if len(self._samples) > window:
                self._samples.pop(0)
            ordered = sorted(self._samples)
            middle = len(ordered) // 2
            self.ratio = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


__all__ = ["estimate_chars", "TokenEstimator"]
