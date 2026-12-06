"""Десктопная оболочка (FR-UI-024, ADR-0028): интерфейс открывается отдельным окном без панелей браузера — на движке
установленного Edge или Chrome (режим ``--app``: своё окно, свой профиль, без вкладок и адресной строки). Отдельного
GUI-фреймворка, сборки и новых пакетов нет (NFR-014): в окне работает тот же интерфейс ядра на localhost.

Оболочка поднимает ядро (или находит работающее), ждёт готовности и открывает окно. Окно можно закрыть — ядро
продолжает работать в фоне. Ярлык меню «Пуск» запускает то же окно без консоли (``pythonw``); если ядро не поднялось,
окно показывает причину и хвост журнала демона, а не закрывается молча (FR-UI-017).
"""

from __future__ import annotations

import html
import os
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Any

from chebubryator3000 import NAME, __version__
from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.paths import Home
from chebubryator3000.core.service import endpoint_url, log_tail, running_endpoint, start_daemon

WINDOW_SIZE = "1280,860"


# (название, путь к исполняемому файлу относительно корня, где искать: program — программные каталоги и профиль; user — профиль и программные)
BROWSERS: tuple[tuple[str, str, str], ...] = (
    ("Microsoft Edge", r"Microsoft\Edge\Application\msedge.exe", "program"),
    ("Google Chrome", r"Google\Chrome\Application\chrome.exe", "program"),
    ("Brave", r"BraveSoftware\Brave-Browser\Application\brave.exe", "program"),
    ("Vivaldi", r"Vivaldi\Application\vivaldi.exe", "user"),
    ("Opera", r"Programs\Opera\opera.exe", "user"),
    ("Opera GX", r"Programs\Opera GX\opera.exe", "user"),
    ("Yandex Browser", r"Yandex\YandexBrowser\Application\browser.exe", "program"),
    ("Chromium", r"Chromium\Application\chrome.exe", "program"),
)


def _edge_core(roots: list[str]) -> str:
    """Edge из ``EdgeCore`` — та же программа в другом каталоге; берётся самой свежей версии, когда штатного каталога нет."""
    for root in roots:
        core = Path(root) / "Microsoft" / "EdgeCore"
        if not core.is_dir():
            continue
        versions = [path for path in core.glob("*/msedge.exe") if path.parent.name[0].isdigit()]
        if versions:
            return str(max(versions, key=lambda path: [int(part) for part in path.parent.name.split(".") if part.isdigit()]))
    return ""


def _candidates() -> list[tuple[str, str]]:
    """Подходящие браузеры в порядке предпочтения: любой на движке Chromium с режимом ``--app`` — Edge (в том числе из
    каталога ``EdgeCore``), Chrome, Brave, Opera, Яндекс Браузер и другие."""
    program = [os.environ.get(key, "") for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
    user = [os.environ.get("LOCALAPPDATA", ""), *program[:2]]
    found: list[tuple[str, str]] = []
    for title, relative, where in BROWSERS:
        for root in program if where == "program" else user:
            if root and (Path(root) / relative).is_file():
                found.append((title, str(Path(root) / relative)))
                break
        else:
            if title == "Microsoft Edge" and _edge_core(program[:2]):
                found.append((title, _edge_core(program[:2])))
    return found


def find_browser() -> tuple[str, str] | None:
    """``(название, путь)`` первого найденного браузера с режимом ``--app``; ``None`` — откроется браузер по умолчанию."""
    if os.name != "nt":
        import shutil

        for title, binary in (("Microsoft Edge", "microsoft-edge"), ("Microsoft Edge", "microsoft-edge-stable"), ("Google Chrome", "google-chrome"), ("Google Chrome", "google-chrome-stable"), ("Chromium", "chromium"), ("Chromium", "chromium-browser")):
            path = shutil.which(binary)
            if path:
                return title, path
        return None
    return _candidates()[0] if _candidates() else None


def browsers() -> list[dict[str, Any]]:
    """Все найденные браузеры — для экрана настроек и диагностики."""
    if os.name == "nt":
        return [{"title": title, "path": path} for title, path in _candidates()]
    found = find_browser()
    return [{"title": found[0], "path": found[1]}] if found else []


def profile_dir(home: Home) -> Path:
    """Профиль окна оболочки: свой (не профиль обычного браузера) — в каталоге владельца."""
    return home.root / "desktop"


def window_command(browser: str, url: str, home: Home) -> list[str]:
    return [browser, f"--app={url}", f"--user-data-dir={profile_dir(home)}", f"--window-size={WINDOW_SIZE}", "--no-first-run", "--no-default-browser-check"]


def page_url(endpoint: dict[str, Any]) -> str:
    """Адрес интерфейса с ключом доступа: страница снимет ключ из адресной строки и запомнит в профиле окна."""
    return endpoint_url(endpoint) + "/?token=" + str(endpoint.get("token") or "")


def error_page(home: Home, message: str, log: list[str]) -> Path:
    """Страница «ядро не запустилось»: причина, хвост журнала демона, что сделать. Открывается вместо интерфейса —
    в той же тёмной нейтральной подаче, что и сам интерфейс (NFR-015)."""
    lines = "\n".join(log[-40:])
    path = home.run_dir / "launch-error.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="color-scheme" content="dark"><title>{NAME} — ядро не запустилось</title>
<style>
body {{ font:13px/1.55 "Cascadia Mono", "Cascadia Code", ui-monospace, Consolas, "JetBrains Mono", Menlo, monospace; background:#161616; color:#e6e6e6; margin:0; padding:32px; }}
h1 {{ font-size:14px; font-weight:600; margin:0 0 10px; }}
p {{ margin:6px 0; max-width:96ch; }} code {{ color:#9d9d9d; }}
pre {{ background:#1c1c1c; border:1px solid #2a2a2a; border-radius:3px; padding:10px 14px; white-space:pre-wrap; word-break:break-word; color:#9d9d9d; max-width:1000px; }}
</style></head><body>
<h1>! {NAME} не запустилось</h1>
<p>{html.escape(message)}</p>
<p>Что сделать: выполните в терминале <code>chebubryator3000 doctor</code> — он объяснит, чего не хватает. Журнал демона:
<code>{html.escape(str(home.logs_dir / 'daemon.log'))}</code>.</p>
<pre>{html.escape(lines)}</pre>
</body></html>""",
        encoding="utf-8",
    )
    return path


def show(browser: tuple[str, str] | None, url: str, home: Home) -> dict[str, Any]:
    """Открыть URL: окном оболочки, если браузер с ``--app`` найден, иначе — браузером по умолчанию."""
    if browser is not None:
        profile_dir(home).mkdir(parents=True, exist_ok=True)
        subprocess.Popen(window_command(browser[1], url, home), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)  # noqa: S603 - путь из таблицы браузеров
        return {"window": True, "browser": browser[0]}
    webbrowser.open(url)
    return {"window": False, "browser": "браузер по умолчанию"}


async def launch(home: Home, *, wait_s: float = 60.0, open_window: Any = None) -> dict[str, Any]:
    """Поднять ядро (если не работает) и открыть окно интерфейса. Не поднялось — открыть страницу с причиной.
    ``open_window(browser, url, home)`` заменяет открытие окна (команда ``desktop`` подставляет его в тестах)."""
    browser = find_browser()
    show_window = open_window if open_window is not None else show
    try:
        endpoint = await running_endpoint(home) or await start_daemon(home, wait_s=wait_s)
    except Chebubryator3000Error as exc:
        log = [str(item) for item in (exc.details or {}).get("log") or log_tail(home, 40)]
        shown = show_window(browser, error_page(home, str(exc), log).resolve().as_uri(), home)
        return {"ok": False, "error": str(exc), "code": exc.code, "log": log[-12:], **shown}
    return {"ok": True, "url": page_url(endpoint), "endpoint": endpoint_url(endpoint), "pid": endpoint.get("pid"), **show_window(browser, page_url(endpoint), home)}


# --- ярлыки ---------------------------------------------------------------------------------------------------------------


def start_menu_dir() -> Path:
    return Path(os.environ.get("APPDATA", str(Path.home() / "AppData/Roaming"))) / "Microsoft/Windows/Start Menu/Programs"


def shortcut_paths(home: Home, *, desktop: bool = False) -> list[Path]:
    if os.name != "nt":
        base = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "applications"
        return [base / "chebubryator3000.desktop"]
    return [start_menu_dir() / f"{NAME}.lnk", *([Path.home() / "Desktop" / f"{NAME}.lnk"] if desktop else [])]


def launcher(home: Home) -> tuple[str, list[str]]:
    """Команда ярлыка: ``pythonw -m chebubryator3000 desktop`` (без консоли); каталог владельца — если он не стандартный."""
    executable = Path(sys.executable)
    windowed = executable.with_name("pythonw.exe")
    command = str(windowed if os.name == "nt" and windowed.is_file() else executable)
    args = ["-m", "chebubryator3000", "desktop"]
    if home.root.resolve() != Home.default().root.resolve():
        args += ["--home", str(home.root)]
    return command, args


def icon_file() -> str:
    """Значок оболочки (в комплекте интерфейса) — для ярлыка; если файла нет, ярлык берёт значок интерпретатора."""
    path = Path(__file__).resolve().parent / "web" / "static" / "favicon.ico"
    return str(path) if path.is_file() else ""


def create_shortcut(home: Home, *, desktop: bool = False, icon: str = "") -> dict[str, Any]:
    """Ярлык меню «Пуск» (и рабочего стола, если просят): то же окно без консоли. Возвращает пути созданных файлов."""
    target, args = launcher(home)
    paths = shortcut_paths(home, desktop=desktop)
    if os.name == "nt":
        for path in paths:
            _write_lnk(path, target, args, str(home.root), icon or icon_file() or target, NAME)
    else:
        browser = find_browser()
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                f"[Desktop Entry]\nType=Application\nName={NAME}\nComment=Персональный ИИ-ассистент\nExec={target} {' '.join(args)}\nIcon={icon or 'utilities-terminal'}\nTerminal=false\nCategories=Development;\n",
                encoding="utf-8",
            )
    return {"created": [str(path) for path in paths], "command": [target, *args]}


def _write_lnk(path: Path, target: str, args: list[str], cwd: str, icon: str, description: str) -> None:
    """``.lnk`` через WScript.Shell (PowerShell): пути передаются окружением, а не строкой скрипта — без экранирования."""
    path.parent.mkdir(parents=True, exist_ok=True)
    prefix = "CHEBUBRYATOR3000_LNK_"
    script = "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            "$shell = New-Object -ComObject WScript.Shell",
            f"$lnk = $shell.CreateShortcut($env:{prefix}PATH)",
            f"$lnk.TargetPath = $env:{prefix}TARGET",
            f"$lnk.Arguments = $env:{prefix}ARGS",
            f"$lnk.WorkingDirectory = $env:{prefix}CWD",
            f"$lnk.IconLocation = $env:{prefix}ICON",
            f"$lnk.Description = $env:{prefix}DESC",
            "$lnk.Save()",
        ]
    )
    env = {**os.environ, prefix + "PATH": str(path), prefix + "TARGET": target, prefix + "ARGS": '"' + '" "'.join(arg.replace('"', "") for arg in args) + '"', prefix + "CWD": cwd, prefix + "ICON": icon, prefix + "DESC": description}
    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script], env=env, capture_output=True, timeout=30, check=False)  # noqa: S603 - системный сценарий без параметров из вне
    if result.returncode != 0 or not path.is_file():
        raise Chebubryator3000Error(f"Ярлык не создан ({path}): {_text(result.stderr)[:300]}", code="desktop.shortcut")


def remove_shortcut(home: Home, *, desktop: bool = False) -> dict[str, Any]:
    removed = []
    for path in shortcut_paths(home, desktop=desktop):
        try:
            path.unlink()
            removed.append(str(path))
        except OSError:
            pass
    return {"removed": removed}


def describe(home: Home) -> dict[str, Any]:
    """Что знает оболочка о себе — для экрана настроек: браузеры, команда ярлыка, существуют ли ярлыки, версия."""
    browser = find_browser()
    target, args = launcher(home)
    return {
        "available": browser is not None,
        "browser": browser[0] if browser else "",
        "browsers": browsers(),
        "profile": str(profile_dir(home)),
        "launcher": [target, *args],
        "shortcuts": [str(path) for path in shortcut_paths(home) if path.is_file()],
        "shortcut_targets": [str(path) for path in shortcut_paths(home)],
        "version": __version__,
        "window": browser is not None,
    }


def _text(data: bytes) -> str:
    for encoding in ("utf-8", "cp866", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


__all__ = ["browsers", "create_shortcut", "describe", "error_page", "find_browser", "launch", "page_url", "profile_dir", "remove_shortcut", "show", "window_command"]
