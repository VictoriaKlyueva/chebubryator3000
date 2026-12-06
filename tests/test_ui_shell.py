"""Оболочка интерфейса без сборки (NFR-014): статические ES-модули и одна таблица стилей — без Node, сборщика и
сторонних библиотек; текст попадает в страницу только как текст (I-08); тема одна — тёмная нейтральная, без
доминирующего цвета (NFR-015); консоль управления строится по манифесту ядра, полученному через тот же контракт
(FR-UI-018); каждый экран зарегистрирован и подключён к точке входа (FR-UI-021, FR-UI-022)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from aiohttp.test_utils import TestClient, TestServer

import chebubryator3000
from chebubryator3000.core import admin
from chebubryator3000.core.admin_manifest import DOMAINS, GROUPS
from chebubryator3000.core.api import CoreApi
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.jsonutil import to_jsonable
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.web.page import HTML
from chebubryator3000.web.server import create_app
from tests.support import async_test
from tests.test_gateway import CATALOG
from tests.test_loop import finish

PACKAGE = Path(chebubryator3000.__file__).resolve().parent
STATIC = PACKAGE / "web" / "static"
IMPORT = re.compile(r"""(?:^|\n)\s*(?:import|export)\s*(?:[^;'"]*?\s*from\s*)?['"]([^'"]+)['"]|import\(\s*['"]([^'"]+)['"]\s*\)""")
MARKS = {0x2116, 0x2190, 0x2192, 0x2514, 0x25CF, 0x2713, 0x2717}  # № ← → └ ● ✓ ✗ — типографские знаки, не пиктограммы


def sources(suffix: str) -> list[Path]:
    return sorted(path for path in STATIC.rglob(f"*{suffix}") if path.is_file())


def text_of(path: Path) -> str:
    return path.read_text("utf-8")


def imports_of(path: Path) -> list[str]:
    return [left or right for left, right in IMPORT.findall(text_of(path))]


# --- без сборки и без стороннего (NFR-014) -------------------------------------------------------------------------------


def test_the_page_is_static_modules_that_resolve_each_other_and_need_no_build():
    """Страница — один модуль-точка входа, одна таблица стилей и ES-модули, которые браузер грузит напрямую: сборщика,
    ``package.json`` и ``node_modules`` нет; каждый импорт — относительный и ведёт к существующему файлу."""
    assert 'import' in text_of(STATIC / "app.js") and HTML.count("<script") == 1 and '<script type="module" src="/static/app.js">' in HTML
    assert '<link rel="stylesheet" href="/static/app.css">' in HTML and "<style" not in HTML
    for reference in re.findall(r'(?:src|href)="(/static/[^"]+)"', HTML):
        assert (STATIC / reference[len("/static/"):]).is_file(), reference
    for forbidden in ("package.json", "package-lock.json", "node_modules", "tsconfig.json", "vite.config.js", "webpack.config.js", "rollup.config.js"):
        assert not (PACKAGE / forbidden).exists() and not (PACKAGE / "web" / forbidden).exists(), forbidden
    modules = sources(".js")
    assert len(modules) >= 12 and STATIC / "lib.js" in modules
    for module in modules:
        specifiers = imports_of(module)
        if module.name == "lib.js":
            continue  # общая библиотека — ни от кого не зависит
        assert specifiers, module  # модуль ни с чем не связан — скорее всего забыли подключить
        for specifier in specifiers:
            assert specifier.startswith(".") and not specifier.startswith(("http:", "https:", "/")), (module, specifier)  # только свои файлы, не пакеты и не абсолютные адреса
            assert (module.parent / specifier).resolve().is_file(), (module, specifier)


def test_nothing_is_loaded_from_the_network_and_no_build_step_is_hidden_in_the_code():
    """Интерфейс работает на адресе ядра без выхода в сеть: запросы уходят только на относительные адреса своего
    источника; адреса провайдеров и серверов встречаются лишь как данные (подсказки полей, готовые наборы)."""
    for path in sources(".js"):
        text = text_of(path)
        assert not re.search(r"(?:fetch|open|EventSource|WebSocket|import)\(\s*['\"`]https?:", text), path
        for target in re.findall(r"(?:EventSource|WebSocket|XMLHttpRequest\(\)\.open)\(\s*['\"`]([^'\"`]+)['\"`]", text):
            assert target.startswith("/"), (path, target)
    for tool in ("require(", "process.env", "window.eval"):
        assert all(tool not in text_of(path) for path in sources(".js")), tool
    assert "<script" not in text_of(STATIC / "favicon.svg")


# --- текст как текст (I-08) -----------------------------------------------------------------------------------------------


def test_text_reaches_the_page_only_as_text():
    """Ни один экран не собирает разметку из строк: содержимое файлов, страниц и инструментов показывается как текст
    (``textContent``), поэтому вложенная в них разметка не исполняется на адресе интерфейса (I-08, FR-UI-007)."""
    banned = re.compile(r"\.\s*(?:innerHTML|outerHTML|insertAdjacentHTML|srcdoc)\b|\bdocument\.write\b|\beval\s*\(|new\s+Function\s*\(|set(?:Timeout|Interval)\(\s*['\"`]|javascript:")
    for path in sources(".js"):
        assert not banned.search(text_of(path)), path
        assert "with (" not in text_of(path), path
    assert not re.search(r"\son[a-z]+\s*=", HTML) and "javascript:" not in HTML
    css = text_of(STATIC / "app.css")
    assert "@import" not in css and "expression(" not in css and not re.search(r"url\(\s*['\"]?(?:https?:)?//", css)
    assert "textContent" in text_of(STATIC / "lib.js") and "createTextNode" in text_of(STATIC / "lib.js")


def test_symbols_are_typographic_marks_not_pictograms():
    """Подача текстовая: из знаков — только типографика и три отметки (✓ ✗ →); пиктограмм и эмодзи в интерфейсе нет."""
    allowed = MARKS | set(range(0x2010, 0x2028)) | set(range(0x2030, 0x205F)) | {0xAB, 0xBB}
    for path in [STATIC / "index.html", *sources(".js"), *sources(".css")]:
        for character in {ch for ch in text_of(path) if ord(ch) >= 0x2000 and ord(ch) not in allowed}:
            raise AssertionError(f"{path.name}: U+{ord(character):04X} {character!r}")


# --- одна тема: тёмная нейтральная (NFR-015) -----------------------------------------------------------------------------


def _channels(color: str) -> tuple[int, int, int]:
    """Три канала цвета: ``#rgb``, ``#rrggbb`` (с альфой или без) или ``rgb(a)(r, g, b, …)``."""
    if color.startswith("rgb"):
        return tuple(int(value.strip()) for value in color[color.index("(") + 1:].split(",")[:3])  # type: ignore[return-value]
    digits = color[1:]
    digits = "".join(char * 2 for char in digits[:3]) if len(digits) in (3, 4) else digits[:6]
    return tuple(int(digits[index:index + 2], 16) for index in (0, 2, 4))  # type: ignore[return-value]


def test_the_only_theme_is_dark_and_neutral():
    """Светлой темы и переключателя нет — страница всегда тёмная. Цвет — только для состояний (успех, внимание,
    ошибка); всё остальное — оттенки серого, без фирменного акцента: ссылки и кнопки — цветом текста."""
    css = text_of(STATIC / "app.css")
    assert "color-scheme: dark" in css and "color-scheme: light" not in css and "prefers-color-scheme" not in css and "data-theme" not in css
    assert '<meta name="color-scheme" content="dark">' in HTML
    root = re.search(r":root\s*\{(.*?)\}", css, re.S)
    assert root and "--bg" in root.group(1) and "--fg" in root.group(1) and "--font" in root.group(1)
    states = dict(re.findall(r"--(ok|warn|err):\s*(#[0-9a-fA-F]{3,8})", root.group(1)))
    assert set(states) == {"ok", "warn", "err"} and len(set(states.values())) == 3  # три состояния — три разных приглушённых цвета
    for name, color in states.items():
        assert css.count(color) == 1 and f"var(--{name})" in css, name  # цвет состояния задан один раз и дальше идёт переменной
    literals = re.findall(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?\b", css) + re.findall(r"rgba?\(\s*\d+\s*,\s*\d+\s*,\s*\d+", css)
    assert len(literals) >= 10
    for literal in literals:
        channels = _channels(literal)
        if literal in states.values() or literal.upper() in {color.upper() for color in states.values()}:
            continue
        assert len(set(channels)) == 1, literal  # всё, кроме состояний, — серый
    assert "hue-rotate" not in css and re.search(r"\ba\s*\{[^}]*color:\s*var\(--fg\)", css)  # ссылки — цветом текста, без акцента
    assert "monospace" in root.group(1) and "text-transform: uppercase" in css and "letter-spacing" in css  # моноширинный шрифт и разрядка заголовков — вместо цвета и украшений


# --- консоль по манифесту (FR-UI-018) ------------------------------------------------------------------------------------


@async_test
async def test_the_console_lists_every_core_operation_from_the_manifest(isolated_home):
    """Манифест приходит через контракт; в нём каждая операция таблицы ядра ровно один раз, сгруппированная по
    экранам смысла; консоль рисует его целиком, не зная имён операций заранее."""
    mock = gw.MockGateway(embed_dim=32)
    url = await mock.start()
    core = CoreServices.create(CoreConfig.from_dict({"gateway": {"url": url, "autostart": False, "retries": 0}}, home=isolated_home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    api = CoreApi(core)
    client = TestClient(TestServer(create_app(api, token="токен")))
    try:
        await client.start_server()
        assert (await client.get("/api/admin/manifest")).status == 401  # манифест — тоже данные ядра: без ключа не отдаётся
        served = await client.get("/api/admin/manifest", headers={"Authorization": "Bearer токен"})
        assert served.status == 200 and await served.json() == to_jsonable(admin.manifest())
        listed = [f"{domain['id']}.{operation['name']}" for group in await served.json() for domain in group["domains"] for operation in domain["operations"]]
        assert sorted(listed) == sorted(f"{domain}.{name}" for domain, ops in admin.operations().items() for name in ops) and len(listed) == len(set(listed)) >= 120
        assert [title for title, _names in GROUPS] == [group["title"] for group in await served.json()]
        assert {domain for domain in DOMAINS} == {domain["id"] for group in await served.json() for domain in group["domains"]}
    finally:
        await client.close()
        await finish(core, mock)
    console = text_of(STATIC / "views" / "console.js")
    assert "state.manifest" in console and "runOperation(domain.id, spec)" in console and all(f"'{domain}'" not in console for domain in DOMAINS)  # консоль не знает имён операций — только манифест


# --- экраны (FR-UI-021, FR-UI-022) ---------------------------------------------------------------------------------------


def test_every_screen_is_registered_once_and_reached_from_the_entry_point():
    """Каждый экран — зарегистрированный маршрут с названием, порядком и группой; точка входа подключает каждый
    модуль экранов, поэтому новый экран не может остаться недостижимым."""
    entry = text_of(STATIC / "app.js")
    imported = set(imports_of(STATIC / "app.js"))
    loaders = [STATIC / "app.js", *sorted((STATIC / "views").glob("*.js"))]
    routes: dict[str, tuple[int, str]] = {}
    for module in loaders[1:]:
        found = re.findall(r"register\(\{\s*id:\s*'([^']+)'\s*,\s*title:\s*'([^']+)'\s*,\s*order:\s*(\d+)\s*,\s*group:\s*'([^']*)'", text_of(module))
        if not found:  # вспомогательный модуль (мастер настройки, формы) — чей-то импорт
            assert any(module.name in specifier for path in loaders if path != module for specifier in imports_of(path)), module
            continue
        assert len(found) == 1, module
        identifier, title, order, group = found[0]
        assert f"./views/{module.name}" in imported, module  # экран без импорта в точке входа не откроется
        assert identifier not in routes and title and int(order) >= 0 and group in ("", "Управление", "Наблюдение", "Настройка")
        routes[identifier] = (int(order), group)
    assert {"chat", "inbox", "tasks", "scheduler", "projects", "frameworks", "rules", "tools", "observe", "settings", "console"} <= set(routes)
    assert [identifier for identifier, (_order, _group) in sorted(routes.items(), key=lambda item: item[1][0])][:6] == ["chat", "inbox", "tasks", "scheduler", "projects", "frameworks"]  # порядок меню: от диалога к управлению
    assert len({group for _order, group in routes.values()}) >= 4 and all(imports_of(STATIC / "app.js"))
    assert "buildNav" in entry and "renderRoute" in entry and "hashchange" in entry  # навигация и маршрут — из зарегистрированных экранов
    assert entry.index("/api/admin/manifest") < entry.index("const route = renderRoute();")  # манифест спрашивается вместе с первым экраном: кнопки операций сразу с описаниями


def test_the_header_counter_follows_events_and_a_result_is_shown_whatever_it_is():
    """Счётчик ожидающих запросов в шапке обновляется сам в момент события (вопрос задан, одобрение дано), а не только
    опросом раз в несколько секунд; операция без результата показывает «пусто», а не пустой блок."""
    entry = text_of(STATIC / "app.js")
    assert "on('interaction', () => pollStatus())" in entry and "on('notification', () => pollStatus())" in entry
    assert "while (queued)" in text_of(STATIC / "lib.js")  # опрос, пришедший во время идущего, не теряется
    assert "text: text || 'пусто'" in text_of(STATIC / "lib.js")


def test_an_interrupted_turn_is_shown_as_waiting_for_a_person_not_as_a_running_one():
    """После перезапуска ядра ход сессии помечен прерванным (NFR-004): экран диалога предлагает продолжить его или
    отменить, новое сообщение не встаёт в очередь, а закрытый перезапуском запрос показывается одной фразой."""
    chat = text_of(STATIC / "views" / "chat.js")
    assert "row.interrupted" in chat and "if (session.busy && !ws.interrupted)" in chat and "resume_run_id: ws.interrupted" in chat and "ws.resumeRow.hidden = !stalled" in chat
    assert "queue: Boolean(state.run)" in chat and "if (event.type === 'interaction') refreshSessions();" in chat
    assert "interactionText(known.get(id) || { type: 'question' }, p.reason)" in chat and "export function interactionText(item, note = '')" in text_of(STATIC / "views" / "interactions.js")


def test_installing_a_framework_asks_for_its_parameters_and_the_dialog_always_closes():
    """Установка фреймворка из интерфейса спрашивает параметры установки (сколько ревьюеров нужно, какая команда тестов)
    со значениями по умолчанию из манифеста и передаёт их ядру (FR-FW-022, FR-TEAM-006). Диалог закрывается и отменой, и
    после установки, а таблица за ним обновляется (FR-UI-018): раньше он звал close() у обычного блока — отмена не
    работала, установленное оставалось на экране необновлённым."""
    frameworks = text_of(STATIC / "views" / "frameworks.js")
    assert "function fillParameters(box, manifest)" in frameworks and "input.dataset.parameter = name" in frameworks and "type: 'number'" in frameworks
    assert "readParams = fillParameters(paramBox, manifest)" in frameworks and "params: readParams()" in frameworks
    assert "dialog.remove();" in frameworks and "await frameworks(box);" in frameworks and "onclick: () => dialog.remove(), text: 'отмена'" in frameworks
    assert "outcome.replaceChildren(refusalNode(err))" in frameworks and "function refusalNode(err)" in frameworks  # отказ ядра — в диалоге, по строке на нарушение
    for path in sources(".js"):  # на экранах close() зовётся только у окна (modal); у обычных блоков — remove()
        if path.parent.name != "views":
            continue
        text = text_of(path)
        for call in re.findall(r"(\w+)\.close\(\)", text):
            assert re.search(r"(?:const|let|var)\s+" + re.escape(call) + r"\s*=\s*modal\(", text), f"{path.name}: {call}.close()"
        imported = {name.strip() for group in re.findall(r"import \{([^}]+)\} from", text) for name in group.split(",")}
        for name in sorted(set(re.findall(r"(?<![\w.])(post|get|admin|guard)\(", text))):  # общий элемент зовётся — значит, импортирован
            assert name in imported, f"{path.name}: {name}() зовётся без импорта"
