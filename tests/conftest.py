"""Конфигурация pytest: изолированное окружение и вспомогательные приспособления."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.support import async_test, isolated_home, run, write, workdir  # noqa: E402,F401

__all__ = ["async_test", "isolated_home", "run", "write", "workdir"]
