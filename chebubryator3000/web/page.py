"""Страница веб-интерфейса (FR-UI-014, FR-UI-018, FR-UI-021, FR-UI-022, FR-UI-023, FR-UI-025, ADR-0016, ADR-0028):
оболочка ``static/index.html`` + таблица стилей и ES-модули из ``web/static`` — без сборки фронтенда, Node и новых
пакетов (NFR-014). Тема одна — тёмная нейтральная, без доминирующего цвета (NFR-015): ``app.css`` — единственная
таблица стилей, светлой темы и переключателя нет. Здесь только оболочка: имя, слоган и версия подставляются в шаблон
(FR-UI-002); всё содержимое экраны собирают из контракта ядра.

Весь текст от ядра (ответы модели, вывод инструментов, файлы) модули вставляют как текст (``textContent``), никогда —
как разметку: вывод инструментов и содержимое файлов — недоверенные данные (FR-CTX-008). Это проверяет
``tests/test_ui_shell.py`` по всем файлам статики.
"""

from __future__ import annotations

import html
from pathlib import Path

from chebubryator3000 import NAME, TAGLINE, __version__

TITLE = NAME
STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX = STATIC_DIR / "index.html"


def render() -> str:
    """Страница целиком: статическая оболочка с подставленными именем, слоганом и версией."""
    text = INDEX.read_text(encoding="utf-8")
    for token, value in (("{{NAME}}", NAME), ("{{TAGLINE}}", TAGLINE), ("{{VERSION}}", __version__)):
        text = text.replace(token, html.escape(value, quote=True))
    return text


HTML = render()

__all__ = ["HTML", "INDEX", "STATIC_DIR", "TITLE", "render"]
