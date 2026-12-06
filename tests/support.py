"""Общие приспособления тестов: изолированный каталог ядра и запуск async-сценариев.

``pytest-asyncio`` не требуется: каждый тест — обычная функция, которая запускает свой сценарий через ``run(...)``.
"""

from __future__ import annotations

import asyncio
import functools
import os
from pathlib import Path
from typing import Any, Callable

import pytest

from chebubryator3000.core.paths import Home


def run(coro: Any, *, timeout: float = 60.0) -> Any:
    """Выполнить сопрограмму до конца в новом цикле событий."""
    return asyncio.run(asyncio.wait_for(coro, timeout))


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Home:
    """Каждый тест получает пустой ``$CHEBUBRYATOR3000_HOME`` — реальный ``~/.chebubryator3000`` не затрагивается."""
    home = Home(tmp_path / "home").ensure()
    monkeypatch.setenv("CHEBUBRYATOR3000_HOME", str(home.root))
    for key in ("CHEBUBRYATOR3000_GATEWAY_URL", "CHEBUBRYATOR3000_GATEWAY_KEY"):
        monkeypatch.delenv(key, raising=False)
    return home


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    """Рабочая область проекта на время теста."""
    path = tmp_path / "project"
    path.mkdir()
    return path


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def interrupted_turn(core: Any, session_id: str, label: str, *, profile: str | None = None, meta: dict[str, Any] | None = None) -> tuple[str, str]:
    """Состояние журнала на момент, когда процесс ядра перезапустился, не дождавшись ответа человека (NFR-004): ход ещё
    «running», вызов инструмента — без результата, запрос человека — ожидающий. Возвращает ``(ход, запрос)``."""
    from chebubryator3000.core.events import Actor
    from chebubryator3000.core.identity import OWNER_ID

    owner = Actor("human", OWNER_ID, "Владелец")
    agent = Actor("agent", "pr_agent", "chebubryator3000")
    command = f"make {label}"
    run_id = core.runs.create(session_id=session_id, actor=agent, profile=profile, meta=meta).id
    core.events.append("message", session_id, owner, {"kind": "human", "text": f"Запусти {label}"}, run_id=run_id)
    core.events.append("tool_call", session_id, agent, {"id": f"call-{label}", "name": "shell", "args": {"command": command}}, run_id=run_id)
    request_id = core.interactions.open_request("approval", f"Запустить {command}?", {"action": {"tool": "shell", "args": {"command": command}}}, session_id=session_id, actor=agent, run_id=run_id, interface="web")
    return run_id, request_id


def async_test(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Декоратор: ``@async_test`` превращает ``async def``-тест в обычный; сигнатура сохраняется для fixture'ов pytest."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return run(fn(*args, **kwargs))

    return wrapper
