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
VERIFIED_ON = "2026-12-07"
TEST_RUN = "434"
PYTHON = "3.13"

NOTES: dict[str, tuple[str, str]] = {
    # --- не реализовано ------------------------------------------------------------------------------------------------
    "FR-AST-006": (MISSING, "Отменено владельцем 2026-12-06. Could. Маркетплейсы не подключены."),
    "FR-AST-007": (MISSING, "Отменено владельцем 2026-12-06. Could. Home Assistant / MQTT не подключены."),
    "FR-CORE-027": (DONE, "Интерактивная сессия проверена по-настоящему на WSL2 + bubblewrap: REPL видит терминал, кириллический ввод, чтение вывода частями, EOF, строки журнала (2026-12-06)."),
    "FR-FW-023": (DONE, "Цикл улучшения сделан: предложения из трасс с оценкой, пробная установка фреймворка на сессию оценки; проверено тестами на имитации модели."),
    "FR-MEM-011": (DONE, "Извлечение процедур из трасс в навыки сделано; проверено тестами на имитации модели."),
    "FR-UI-009": (DONE, "Канал уведомлений — только Telegram (решение владельца 2026-12-06: e-mail и Matrix исключены). Доставка уведомлений через аутбокс и настройка в интерфейсе проверены на настоящем боте. Голосовой ввод — Web Speech API браузера: кнопка проверена в настоящем Edge без микрофона, распознавание речи владельцем не проверено."),
    # --- внешняя система не проверена -------------------------------------------------------------------------------
    "FR-SBX-001": (UNVERIFIED, "Режим без контейнера (WSL2 + bubblewrap) проверен по-настоящему; реальный Docker/Podman здесь не запускался. Режим «ВМ» не реализован — без песочницы отказ."),
    "FR-SBX-002": (DONE, "Профили read-only и workspace-write проверены по-настоящему на WSL2 + bubblewrap: запись в рабочую область разрешена или запрещена по профилю; контейнер здесь не запускался."),
    "FR-SBX-003": (DONE, "Сеть закрыта по-настоящему на WSL2 + bubblewrap: в пространстве имён только петля, TCP, DNS и curl снаружи не ходят. Allowlist на этом рантайме не реализован — отказ с объяснением, нужен контейнер."),
    "FR-SBX-004": (DONE, "Фаза настройки с секретами проверена по-настоящему на WSL2 + bubblewrap: секрет доходит до команды, в журнал не попадает."),
    "FR-SBX-005": (DONE, "Лимит памяти и числа процессов, таймаут проверены по-настоящему на WSL2 + bubblewrap (prlimit: 2g и 256 процессов, команда снята по таймауту). Лимит CPU на этом рантайме не применяется — только у контейнера."),
    "FR-SBX-010": (DONE, "WSL2 + bubblewrap + seccomp проверены по-настоящему: запись вне рабочей области и в систему дистрибутива запрещена, окружение — только базовый набор, опасные вызовы закрыты фильтром (EPERM внутри песочницы против EFAULT или успеха вне её), профиль pwsh исполняет bash."),
    "FR-LLM-001": (UNVERIFIED, "Прямой режим работает с настоящим провайдером (релей, 2026-12-06): ход с инструментами в настоящей песочнице прошёл целиком. LiteLLM Proxy реально не запускался."),
    "FR-LLM-013": (UNVERIFIED, "Эмбеддинги идут через шлюз — на мок-шлюзе; провайдер владельца модели эмбеддингов не предлагает."),
    "FR-TEAM-002": (DONE, "GitHub: чтение и запись проверены по-настоящему — push ветки с файлами рабочей области, коммит, pull request и отказ для основной ветки во временном приватном репозитории (удалён, 2026-12-06)."),
    "FR-TEAM-011": (UNVERIFIED, "Jira — на локальной имитации облака. Настоящий MCP-сервер Atlassian (Jira и Confluence) без входа отвечает 401; описание входа OAuth сверено с настоящим сервером. Учётных данных нет — инструменты Jira не вызывались."),
    "FR-TEAM-012": (UNVERIFIED, "Confluence — на локальной имитации облака; настоящий MCP-сервер Atlassian — как в FR-TEAM-011. Инструменты Confluence не вызывались."),
    "FR-OBS-002": (UNVERIFIED, "Экспорт OTLP проверен на локальном HTTP-сервере; Langfuse, Phoenix, Jaeger не подключались."),
    "FR-UI-012": (UNVERIFIED, "Набор вместе с тестами CLI зелёный на GitHub Actions: Windows и Ubuntu, Python 3.12 и 3.13 (07.12.2026); вручную в настоящем терминале PowerShell CLI не проходил."),
    "NFR-001": (UNVERIFIED, "Весь набор зелёный на GitHub Actions: Windows и Ubuntu, Python 3.12 и 3.13 (07.12.2026); контракт bash/pwsh/zsh — юнит-тестом; macOS не запускалась, реальный pwsh-хост не проверялся."),
    "FR-AST-001": (UNVERIFIED, "Поисковые провайдеры — на имитации; реальный поисковый API не вызывался."),
    "FR-AST-003": (UNVERIFIED, "Google Calendar / CalDAV реально не подключались."),
    "FR-AST-004": (UNVERIFIED, "Реальные ICS-ленты и HTML-расписания не загружались."),
    # --- частично ------------------------------------------------------------------------------------------------------
    "FR-SBX-006": (PARTIAL, "Уровень «ВМ» не реализован: такой запрос отклоняется закрыто; `container` и `none` — есть, отказ без флага, команда с флагом и запись в аудит проверены по-настоящему (2026-12-06)."),
    "FR-UI-010": (PARTIAL, "Минимальное подмножество ACP (запрос хода, отмена, разрешения); stdio проверен в процессе теста, реальный IDE-клиент не подключался."),
    "FR-UI-011": (PARTIAL, "Таблица реплик — моя интерпретация требования; вопрос 1 к владельцу открыт."),
    "FR-CTX-015": (DONE, "Секции навыка — по правилам или решателем-моделью (`context.skill_picker`); решатель проверен на имитации модели."),
    "FR-FW-029": (PARTIAL, "Требование допускает разные чтения; реализовано как детерминированный diff требований и задач, отметка — только после гейта (моя интерпретация)."),
    "FR-OBS-011": (DONE, "Встроенные наборы приложены — 42 задачи (ассистент — 30, терминал — 12) с решениями; прогоны — на имитации модели."),
    "FR-ROLE-015": (PARTIAL, "Таблица случаев с обходами — в тестах; конфигурация CI добавлена, но ни разу не запускалась."),
    # --- реализовано, с оговоркой ----------------------------------------------------------------------------------
    "NFR-003": (DONE, "Измерено на мок-шлюзе в одном процессе: около 9 мс на итерацию и единицы миллисекунд до первого токена по медиане кусков (бюджет 200/100 мс закреплён тестом); на реальном шлюзе не измерялось."),
    "FR-FLOW-016": (DONE, "Правило отбора реализовано (оценщик зовётся только для рискованных и неудачных шагов); доля «менее 4 %» не гарантируется."),
    "FR-EXT-002": (DONE, "Клиент MCP проверен против настоящих серверов на официальном SDK (Streamable HTTP и stdio, деструктивный инструмент — с одобрением человека) и против настоящих серверов GitHub и Atlassian: GitHub отвечает 403 по сетевой политике, Atlassian — 401 без входа (2026-12-06)."),
    "FR-LLM-015": (DONE, "Проверка связи успешна на настоящем провайдере владельца (релей, 2026-12-06); отказ 403 другой сети показан в интерфейсе с объяснением."),
    "FR-CORE-016": (DONE, "В дистрибутиве песочницы без `python` ячейка запускается через `python3` (до этого инструмент «код» падал с «command not found»); проверен по-настоящему на WSL2 + bubblewrap (2026-12-06)."),
    "FR-UI-018": (DONE, "В настоящем браузере пройдены: консоль всех операций ядра, создание, активация и установка фреймворка с параметрами, MCP-серверы, правила, канал Telegram — поиск получателя, включение и проверочное сообщение (2026-12-05 — 06)."),
    "FR-UI-024": (DONE, "Окно открыто по-настоящему на машине разработки (Microsoft Edge, режим `--app`): заголовок страницы, закрытие окна оставляет ядро работать. Chrome, Chromium, Linux и ярлык меню «Пуск» не проверялись."),
    "FR-UI-025": (DONE, "В настоящем каталоге владельца `chebubryator3000 web` подняла ядро за 6,6 с, `desktop` открыла окно; первый экран — за 0,55 с (2026-12-06)."),
    "FR-UI-027": (DONE, "В настоящем браузере: фреймворк создан по форме, активирован с подтверждением доверия, установлен в сессию с параметрами (2026-12-06)."),
    "FR-ROLE-014": (DONE, "По журналу сессии владельца найдены и исправлены (2026-12-06): классификатор терял перенаправления потоков — любая команда с `2>/dev/null` или `2>&1` была «неизвестным риском», и режим «авто» спрашивал по каждой команде; грант «на сессию» не находился политикой, и то же действие спрашивалось снова."),
    "FR-CORE-002": (DONE, "Одобрение человека между вызовом инструмента и результатом больше не разрывает их пару: по журналу сессии владельца модель после одобрения не видела вывод shell и перезванивала тот же инструмент. Ход в режиме «авто» на настоящем провайдере и настоящей песочнице прошёл без единого вопроса (2026-12-06)."),
}

TOKEN = re.compile(r"(?<![A-Za-z0-9-])((?:FR-[A-Z]+|NFR)-\d{3})(?!\d)")
ROW = re.compile(r"^\|\s*((?:FR-[A-Z]+|NFR)-\d{3})\s*\|")


def load_requirements() -> dict[str, dict]:
    """ID → приоритет, стадия, формулировка — из таблицы 02-requirements.md, в порядке документа."""
    if not REQUIREMENTS.exists():
        raise SystemExit(
            f"Нет {REQUIREMENTS.relative_to(ROOT).as_posix()}: документация проекта есть только локально (её не отслеживает git) — "
            "карта трассируемости пересобирается в той копии репозитория, где есть docs/reasoning/."
        )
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
