"""Карта трассируемости «требование → код → тест» — docs/reasoning/07-traceability.md.

Запуск из корня проекта: ``python scripts/traceability.py`` — пересобирает карту по текущему коду.

Пересчёт строгий: ссылка засчитывается только как точный токен ID (``FR-TASK-004``) в коде (``chebubryator3000/**/*.py``)
или в тестах (``tests/*.py``); диапазоны вида ``FR-X-001…016`` не считаются. Статус по умолчанию — «реализовано»;
отклонения перечислены от руки в NOTES с пояснением — это единственная ручная часть таблицы. Инварианты карты
(каждое требование на месте, у реализованных есть точные ссылки, опечаток в ссылках нет) проверяет
tests/test_traceability.py."""

from __future__ import annotations

import pathlib
import re
import sys
import tomllib
from collections import Counter
from collections.abc import Iterator

ROOT = pathlib.Path(__file__).resolve().parents[1]
REQUIREMENTS = ROOT / "docs/reasoning/02-requirements.md"
OUTPUT = ROOT / "docs/reasoning/07-traceability.md"

DONE = "реализовано"
UNVERIFIED = "реализовано, внешняя система не проверена"
PARTIAL = "частично"
MISSING = "не реализовано"
STATUSES = (DONE, UNVERIFIED, PARTIAL, MISSING)

# Что и где проверено на самом деле — ручной текст: правится, когда меняется среда или набор проверок.
VERIFIED_ON = "2026-12-06"
TEST_RUN = "362"
PYTHON = "3.13"

NOTES: dict[str, tuple[str, str]] = {
    # --- не реализовано ------------------------------------------------------------------------------------------------
    "FR-AST-006": (MISSING, "Could. Маркетплейсы не подключены: нужны выбранные владельцем источники и их API."),
    "FR-AST-007": (MISSING, "Could. Home Assistant / MQTT не подключены; MCP-клиент ядра готов подключить их как сервер."),
    "FR-CORE-027": (MISSING, "Could. PTY-сессия и дозапись ввода не сделаны; фоновые команды с чтением вывода частями — есть (`shell_output`)."),
    "FR-FW-023": (MISSING, "Could. Цикл самоулучшения харнесса не сделан; заготовки — оценка (ADR-0025) и сдвиг границы только человеком."),
    "FR-MEM-011": (MISSING, "Could. Извлечение процедур из трасс в навыки не сделано."),
    "FR-UI-009": (MISSING, "Could, отложено владельцем (следующий канал после CLI и веба): Telegram, голос, e-mail, Matrix."),
    # --- внешняя система не проверена -------------------------------------------------------------------------------
    "FR-SBX-001": (UNVERIFIED, "Команда контейнера собирается и проверяется юнит-тестом; реальный Docker/Podman здесь не запускался. Режим «ВМ» не реализован — без песочницы отказ."),
    "FR-SBX-002": (UNVERIFIED, "Профили собираются в команду контейнера; на реальном рантайме не проверялись."),
    "FR-SBX-003": (UNVERIFIED, "Сеть закрыта командой запуска и проверена разбором команды; реальный рантайм не запускался."),
    "FR-SBX-005": (UNVERIFIED, "Лимиты задаются в команде контейнера (`--cpus`, `--memory`, `--pids-limit`, `prlimit`); таймауты проверены на локальном рантайме."),
    "FR-SBX-010": (UNVERIFIED, "В этой среде нет Docker, bubblewrap и WSL: сборка команды, seccomp-фильтр и окружение проверены юнит-тестами, реальный запуск — нет."),
    "FR-LLM-001": (UNVERIFIED, "Оба режима проверены на мок-шлюзе. Прямой режим доведён до настоящего провайдера (OpenRouter, 2026-12-06): запрос сформирован и отправлен, провайдер отказал по сетевой политике (403) — успешный вызов на реальном провайдере не получен. LiteLLM Proxy реально не запускался."),
    "FR-LLM-013": (UNVERIFIED, "Эмбеддинги идут через шлюз — на мок-шлюзе; реальная модель эмбеддингов не вызывалась."),
    "FR-TEAM-002": (UNVERIFIED, "Локальный git проверен; GitHub — на локальной имитации облака и настоящими запросами только на чтение (профиль, репозитории, файл, задачи, запуски, pull request — 2026-12-06). Запись в GitHub реально не выполнялась."),
    "FR-TEAM-011": (UNVERIFIED, "Jira — на локальной имитации облака. Настоящий MCP-сервер Atlassian (Jira и Confluence) без входа отвечает 401; описание входа OAuth сверено с настоящим сервером. Учётных данных нет — инструменты Jira не вызывались."),
    "FR-TEAM-012": (UNVERIFIED, "Confluence — на локальной имитации облака; настоящий MCP-сервер Atlassian — как в FR-TEAM-011. Инструменты Confluence не вызывались."),
    "FR-OBS-002": (UNVERIFIED, "Экспорт OTLP проверен на локальном HTTP-сервере; Langfuse, Phoenix, Jaeger не подключались."),
    "FR-UI-012": (UNVERIFIED, "Прогон — только на Windows (Python 3.13); синтаксис компилируется интерпретатором 3.12, набор на 3.12 не запускался; Linux не запускался."),
    "NFR-001": (UNVERIFIED, "Контракт bash/pwsh/zsh проверен юнит-тестом; весь набор прогнан только на Windows."),
    "FR-AST-001": (UNVERIFIED, "Поисковые провайдеры — на имитации; реальный поисковый API не вызывался."),
    "FR-AST-003": (UNVERIFIED, "Google Calendar / CalDAV реально не подключались."),
    "FR-AST-004": (UNVERIFIED, "Реальные ICS-ленты и HTML-расписания не загружались."),
    # --- частично ------------------------------------------------------------------------------------------------------
    "FR-SBX-006": (PARTIAL, "Уровень «ВМ» не реализован: такой запрос отклоняется закрыто; `container` и `none` (флаг владельца, аудит) — есть."),
    "FR-UI-010": (PARTIAL, "Минимальное подмножество ACP (запрос хода, отмена, разрешения); stdio проверен в процессе теста, реальный IDE-клиент не подключался."),
    "FR-UI-011": (PARTIAL, "Таблица реплик — моя интерпретация требования; вопрос 1 к владельцу открыт."),
    "FR-CTX-015": (PARTIAL, "Секции — по правилам (оглавление, затем выбранные разделы); решатель-модель для отбора не сделан."),
    "FR-FW-029": (PARTIAL, "Требование допускает разные чтения; реализовано как детерминированный diff требований и задач, отметка — только после гейта (моя интерпретация)."),
    "FR-OBS-011": (PARTIAL, "Механизм оценки, интервалы, pass@k, сравнение вариантов — есть; набор из 30–50 задач не приложен."),
    "FR-ROLE-015": (PARTIAL, "Таблица случаев с обходами — в тестах; конфигурация CI добавлена, но ни разу не запускалась."),
    # --- реализовано, с оговоркой ----------------------------------------------------------------------------------
    "NFR-003": (DONE, "Измерено на мок-шлюзе в одном процессе: около 9 мс на итерацию и единицы миллисекунд до первого токена по медиане кусков (бюджет 200/100 мс закреплён тестом); на реальном шлюзе не измерялось."),
    "FR-FLOW-016": (DONE, "Правило отбора реализовано (оценщик зовётся только для рискованных и неудачных шагов); доля «менее 4 %» не гарантируется."),
    "FR-EXT-002": (DONE, "Клиент MCP проверен против настоящих серверов на официальном SDK (Streamable HTTP и stdio) и против настоящих серверов GitHub и Atlassian: GitHub отвечает 403 по сетевой политике, Atlassian — 401 без входа (2026-12-06)."),
    "FR-LLM-015": (DONE, "Проверка связи доведена до настоящего провайдера: отказ 403 показан в интерфейсе с объяснением; успешный ответ реальной модели не получен (см. FR-LLM-001)."),
    "FR-UI-018": (DONE, "В настоящем браузере пройдены: консоль всех 120 операций, создание, активация и установка фреймворка с параметрами, MCP-серверы, правила; все экраны без ошибок страницы (2026-12-05 — 06)."),
    "FR-UI-024": (DONE, "Окно открыто по-настоящему на машине разработки (Microsoft Edge, режим `--app`): заголовок страницы, закрытие окна оставляет ядро работать. Chrome, Chromium, Linux и ярлык меню «Пуск» не проверялись."),
    "FR-UI-025": (DONE, "В настоящем каталоге владельца `chebubryator3000 web` подняла ядро за 6,6 с, `desktop` открыла окно; первый экран — за 0,55 с (2026-12-06)."),
    "FR-UI-027": (DONE, "В настоящем браузере: фреймворк создан по форме, активирован с подтверждением доверия, установлен в сессию с параметрами (2026-12-06)."),
}

TOKEN = re.compile(r"(?<![A-Za-z0-9-])((?:FR-[A-Z]+|NFR)-\d{3})(?!\d)")
ROW = re.compile(r"^\|\s*((?:FR-[A-Z]+|NFR)-\d{3})\s*\|")


def load_requirements() -> dict[str, dict]:
    """ID → приоритет, стадия, формулировка — из таблицы 02-requirements.md, в порядке документа."""
    requirements: dict[str, dict] = {}
    for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        match = ROW.match(line)
        if match:
            cells = [cell.strip() for cell in line.split("|")[1:-1]]
            requirements[match.group(1)] = {"priority": cells[1], "stage": cells[2], "text": cells[3], "code": [], "tests": []}
    return requirements


def sources() -> Iterator[tuple[str, pathlib.Path]]:
    """(«code» — пакет, «tests» — тесты, файл): где ищутся точные ссылки."""
    for path in sorted((ROOT / "chebubryator3000").rglob("*.py")):
        if "__pycache__" not in path.parts:
            yield "code", path
    for path in sorted((ROOT / "tests").glob("*.py")):
        yield "tests", path


def collect(requirements: dict[str, dict]) -> set[str]:
    """Раскладывает точные ссылки по требованиям; возвращает ID, которых нет в требованиях (опечатки в ссылках)."""
    unknown: set[str] = set()
    for key, path in sources():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for ident in sorted(set(TOKEN.findall(line))):
                if ident in requirements:
                    requirements[ident][key].append(f"{path.relative_to(ROOT).as_posix()}:{number}")
                else:
                    unknown.add(ident)
    return unknown


def status_of(ident: str) -> tuple[str, str]:
    """Статус и примечание требования: из NOTES, иначе «реализовано» без примечания."""
    return NOTES.get(ident, (DONE, ""))


def map_rows(text: str) -> list[tuple[str, str]]:
    """(ID, статус) из таблицы-карты документа."""
    rows = []
    for line in text.splitlines():
        match = ROW.match(line)
        if match:
            rows.append((match.group(1), line.split(" | ")[4].strip()))
    return rows


def test_name(citation: str, cache: dict[str, list[tuple[int, str]]]) -> str:
    """Имя теста, внутри которого стоит ссылка «файл:строка»."""
    path, line = citation.rsplit(":", 1)
    if path not in cache:
        names = []
        for number, text in enumerate((ROOT / path).read_text(encoding="utf-8").splitlines(), 1):
            match = re.match(r"\s*(?:async )?def (test_\w+)", text)
            if match:
                names.append((number, match.group(1)))
        cache[path] = names
    number = int(line)
    return next((name for at, name in reversed(cache[path]) if at <= number), "?")


def short(text: str, limit: int = 120) -> str:
    cut = text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
    return cut.replace("|", "\\|")


def cells(citations: list[str], limit: int) -> str:
    unique: list[str] = []
    for citation in citations:
        if citation not in unique:
            unique.append(citation)
    extra = len(unique) - limit
    return "<br>".join(unique[:limit] + ([f"ещё {extra}"] if extra > 0 else []))


def render(requirements: dict[str, dict], version: str) -> str:
    """Текст карты целиком; список требований — с уже разложенными ссылками (collect)."""
    rows = [(ident, item, *status_of(ident)) for ident, item in requirements.items()]
    by_status: Counter[str] = Counter(status for _ident, _item, status, _note in rows)
    by_priority: dict[str, Counter[str]] = {}
    for _ident, item, status, _note in rows:
        by_priority.setdefault(status, Counter())[item["priority"].split(" ")[0]] += 1
    names: dict[str, list[tuple[int, str]]] = {}
    tests: dict[str, list[str]] = {}
    for ident, item in requirements.items():
        found = {f"{test_name(citation, names)} ({citation.rsplit(':', 1)[0].split('/')[-1]})" for citation in item["tests"]}
        tests[ident] = sorted(found)

    out = [
        "# 07. Трассируемость: требование → код → тест\n",
        "> **Статус.** Сформировано по коду версии {} ({}) строгим пересчётом: ссылка засчитывается только как точный\n"
        "> токен ID в коде (`chebubryator3000/**/*.py`) или в тестах (`tests/*.py`). Без точной ссылки в коде и в тестах осталось\n"
        "> только нереализованное (FR-UI-009 упомянут в коде лишь как отложенный канал). Требования —\n"
        "> [02-requirements.md](02-requirements.md); устройство — [03-architecture.md](03-architecture.md). Карта\n"
        "> обновляется вместе с кодом: `python scripts/traceability.py`.\n".format(version, VERIFIED_ON),
        "## 1. Как читать\n",
        "| Колонка | Смысл |\n|---|---|\n"
        "| ID, приоритет, стадия | из [02-requirements.md](02-requirements.md) |\n"
        "| Требование | начало формулировки, обрезано |\n"
        "| Статус | один из четырёх (ниже) |\n"
        "| Код | файл:строка, где ID назван точно; перечень неполный — показаны первые 3 |\n"
        "| Тесты | тесты, в которых ID назван точно |\n"
        "| Примечание | для статусов кроме «реализовано» — что именно не так |\n",
        "Статусы:\n\n"
        f"* **{DONE}** — код есть, поведение закреплено автотестом.\n"
        f"* **{UNVERIFIED}** — код и тест на имитации есть, реальная внешняя система в этой среде не запускалась.\n"
        f"* **{PARTIAL}** — сделана не вся формулировка; в примечании — что именно.\n"
        f"* **{MISSING}** — кода нет.\n",
        "## 2. Сводка\n",
        "| Статус | Всего | Must | Should | Could |\n|---|---|---|---|---|",
    ]
    for status in STATUSES:
        counts = by_priority.get(status, Counter())
        out.append(f"| {status} | {by_status.get(status, 0)} | {counts.get('Must', 0)} | {counts.get('Should', 0)} | {counts.get('Could', 0)} |")
    totals = [sum(counts.get(level, 0) for counts in by_priority.values()) for level in ("Must", "Should", "Could")]
    out.append(f"| **Всего** | **{len(rows)}** | **{totals[0]}** | **{totals[1]}** | **{totals[2]}** |")
    out.append("")
    out.append("## 3. Что проверено в этой среде, а что нет\n")
    out.append(
        f"Полный набор автотестов ({TEST_RUN}) прогнан на Windows (Python {PYTHON}) {VERIFIED_ON}. Все вызовы моделей в тестах идут\n"
        "на мок-шлюз; внешние системы в тестах — локальные имитации; агент в тестах работает в локальном рантайме песочницы без\n"
        "изоляции.\n"
        "\n"
        "Проверено на настоящих системах (2026-12-05 — 06, только чтение, ничего во внешних системах не создавалось и не менялось):\n"
        "\n"
        "* интерфейс — в настоящем браузере (Edge, headless): первый запуск с мастером, диалог с вопросом и одобрением, задачи,\n"
        "  правила, фреймворки (создание по форме, доверие, установка с параметрами), MCP-серверы, консоль 120 операций, перезапуск\n"
        "  ядра из интерфейса; все экраны без ошибок страницы; окно приложения (`desktop`) открыто настоящим окном Edge;\n"
        "* `chebubryator3000 web` и `desktop` в настоящем каталоге владельца поднимают ядро (6,6 с) и открывают страницу (0,55 с);\n"
        "* MCP-клиент ядра — против настоящих серверов на официальном SDK (Streamable HTTP и stdio) и против настоящих серверов\n"
        "  GitHub и Atlassian; описание входа OAuth сверено с настоящим сервером Atlassian;\n"
        "* коннектор GitHub — настоящими запросами только на чтение (профиль, репозитории, файл, задачи, запуски, pull request);\n"
        "* песочница: строка состояния в настоящем каталоге владельца показывает рантайм `wsl+bwrap` (изолированный рантайм\n"
        "  найден); команды агента в этом рантайме во время этих проверок не запускались.\n"
        "\n"
        "Не проверялось или не удалось в этой среде: Linux; реальный LiteLLM Proxy; успешный вызов модели на реальном провайдере\n"
        "(OpenRouter отвечает 403 «Access denied by security policy» — сетевая политика провайдера, не код; OpenAI недоступен из\n"
        "сети, DeepSeek доступен, но ключа нет); удалённый MCP-сервер GitHub (403 по сетевой политике); вход по OAuth и инструменты\n"
        "Jira и Confluence (нет учётных данных); запись в GitHub; Docker; реальные IDE-клиенты по ACP; запуск CI; Ruff и mypy.\n"
    )
    for label, wanted in (("Не реализовано", MISSING), ("Частично", PARTIAL)):
        out.append(f"**{label}.**\n")
        for ident in requirements:
            if status_of(ident)[0] == wanted:
                out.append(f"* {ident} — {status_of(ident)[1]}")
        out.append("")
    out.append("## 4. Карта\n")
    out.append("| ID | Приоритет | Стадия | Требование | Статус | Код | Тесты | Примечание |\n|---|---|---|---|---|---|---|---|")
    for ident, item, status, note in rows:
        code = cells(item["code"], 3) if item["code"] else "—"
        listed = tests[ident]
        test_cell = "<br>".join(listed[:2]) + (f"<br>ещё {len(listed) - 2}" if len(listed) > 2 else "") if listed else "—"
        requirement = short(item["text"])
        out.append(
            f"| {ident} | {short(item['priority'], 40)} | {short(item['stage'], 24)} | {requirement} | {status} | {code} | {test_cell} | {short(note, 200) if note else ''} |"
        )
    out.append("")
    return "\n".join(out)


def main() -> None:
    sys.stdout.reconfigure(errors="replace")
    requirements = load_requirements()
    unknown = collect(requirements)
    if unknown:
        raise SystemExit("В коде или тестах есть ссылки на неизвестные требования: " + " ".join(sorted(unknown)))
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    OUTPUT.write_text(render(requirements, version), encoding="utf-8", newline="\n")
    counts = Counter(status_of(ident)[0] for ident in requirements)
    print(f"written {OUTPUT.relative_to(ROOT).as_posix()}: {len(requirements)} rows; " + "; ".join(f"{status}={counts.get(status, 0)}" for status in STATUSES))


if __name__ == "__main__":
    main()
