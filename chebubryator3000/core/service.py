"""CoreService — жизненный цикл процесса ядра (ADR-0002, FR-CORE-013, NFR-004).

Ядро — долговечный фоновый процесс: сессии, задачи, память, журнал и планировщик живут в нём, а интерфейсы — тонкие
клиенты. Сервис собирает ядро, восстанавливается после сбоя, открывает HTTP/SSE на localhost (или на заданном
адресе — с токеном) и пишет ``~/.chebubryator3000/run/endpoint.json`` — единственное, что знает тонкий клиент.

Клиентская половина здесь же: ``connect`` находит работающее ядро по файлу конечной точки, а если демона нет —
запускает его и ждёт готовности (ADR-0002, п. 4).
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from chebubryator3000 import NAME, __version__
from chebubryator3000.core.api import CoreApi
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import Chebubryator3000Error, NotFound
from chebubryator3000.core.jsonutil import json_dumps
from chebubryator3000.core.paths import Home
from chebubryator3000.core.remote import RemoteCore
from chebubryator3000.core.sandbox import Runtime
from chebubryator3000.web.server import create_app

PROBE_S = 1.5
START_TIMEOUT_S = 60.0
LOG_NAME = "daemon.log"
PORT_SETTING = "web.port"  # порт, занятый при первом запуске, сохраняется: его же занимает перезапущенное ядро (FR-UI-020)
RESTART_DELAY_S = 0.4  # ответ на команду перезапуска успевает уйти до остановки
SHUTDOWN_GRACE_S = 2.0  # сколько остановка даёт идущим запросам интерфейса дослать ответ


class CoreAlreadyRunning(Chebubryator3000Error):
    code = "core.already-running"


def _home(value: Home | Path | str | None = None) -> Home:
    if isinstance(value, Home):
        return value
    return Home(Path(value)) if value else Home.default()


def read_endpoint(home: Home | Path | str | None = None) -> dict[str, Any] | None:
    """Файл конечной точки, если он читается; иначе ``None`` (ядро не запускалось или файл повреждён)."""
    try:
        data = json.loads(_home(home).endpoint_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("url") and data.get("token") else None


def endpoint_url(endpoint: dict[str, Any]) -> str:
    return str(endpoint["url"]).rstrip("/")


async def probe(endpoint: dict[str, Any], *, timeout_s: float = PROBE_S) -> dict[str, Any] | None:
    """Жив ли демон: отвечает ли ``/health``; ``None`` — не отвечает."""
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_s)) as session:
            async with session.get(endpoint_url(endpoint) + "/health") as response:
                data = await response.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("name") == NAME else None


async def running_endpoint(home: Home | Path | str | None = None) -> dict[str, Any] | None:
    """Конечная точка работающего ядра: файл есть и демон отвечает."""
    endpoint = read_endpoint(home)
    return endpoint if endpoint and await probe(endpoint) else None


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _url_host(host: str) -> str:
    host = host or "127.0.0.1"
    if host in ("0.0.0.0", "::", "[::]"):
        return "127.0.0.1"
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


class CoreService:
    """Процесс ядра: композиция служб, восстановление, HTTP/SSE, файл конечной точки."""

    def __init__(self, config: CoreConfig | None = None, *, runtime: Runtime | None = None) -> None:
        self.config = config or CoreConfig.load()
        self.runtime = runtime
        self.core: CoreServices | None = None
        self.api: CoreApi | None = None
        self.token = ""
        self.endpoint: dict[str, Any] = {}
        self._runner: web.AppRunner | None = None
        self._stop = asyncio.Event()
        self._restart = False
        self._owned: dict[str, Path] = {}

    async def start(self) -> dict[str, Any]:
        """Собрать ядро, восстановиться после сбоя, открыть интерфейс и объявить о себе в ``endpoint.json``."""
        config = self.config
        home = config.home.ensure()
        active = await running_endpoint(home)
        if active is not None:
            raise CoreAlreadyRunning("Ядро уже работает: второй экземпляр не запускается", details=active)
        self._stop = asyncio.Event()
        self._restart = False
        self.core = CoreServices.create(config, runtime=self.runtime)
        recovered = await self.core.start()
        token = config.web.token or str(self.core.db.get_setting("web.token") or secrets.token_urlsafe(24))
        if not config.web.token and not self.core.db.get_setting("web.token"):
            self.core.db.set_setting("web.token", token)  # токен переживает перезапуски: его знают открытые вкладки
        self.token = token
        self.api = CoreApi(self.core)
        self.core.restart_hook = self.request_restart  # кнопка «перезапустить» в интерфейсе доходит до службы процесса
        self._runner = web.AppRunner(create_app(self.api, token=token, on_shutdown=self.request_stop), access_log=None, shutdown_timeout=SHUTDOWN_GRACE_S)
        await self._runner.setup()
        port = await self._bind(config)
        self.endpoint = {"url": f"http://{_url_host(config.web.host)}:{port}", "token": token, "pid": os.getpid(), "version": __version__, "started_at": time.time(), "home": str(home.root)}
        self.core.endpoint = {key: value for key, value in self.endpoint.items() if key != "token"}  # ядру адрес известен без токена: токен отдают только страница и тонкий клиент
        self.core.page_url_hook = lambda: endpoint_url(self.endpoint) + "/?token=" + token  # адрес страницы для окна приложения (FR-UI-024); наружу не возвращается
        self.core.shutdown_hook = self.request_stop
        _write(home.endpoint_file, json_dumps(self.endpoint))
        _write(home.pid_file, f"{os.getpid()}\n")
        self._owned = {"endpoint": home.endpoint_file, "pid": home.pid_file}
        return {**self.endpoint, "recovered": recovered}

    async def _bind(self, config: CoreConfig) -> int:
        """Занять порт интерфейса: заданный в конфигурации, иначе сохранённый при прошлом запуске, иначе любой свободный
        (его сохраняем). Адрес ядра не меняется между перезапусками — открытая вкладка и окно оболочки продолжают работать."""
        saved = int(self.core.db.get_setting(PORT_SETTING) or 0) if self.core is not None else 0
        wanted = int(config.web.port or saved or 0)
        site = web.TCPSite(self._runner, config.web.host, wanted)
        try:
            await site.start()
        except OSError:
            if not wanted:
                raise
            site = web.TCPSite(self._runner, config.web.host, 0)  # сохранённый порт занят другой программой — берём свободный
            await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[attr-defined]
        if self.core is not None and not config.web.port and port != saved:
            self.core.db.set_setting(PORT_SETTING, port)
        return port

    def request_stop(self) -> None:
        self._stop.set()

    def request_restart(self) -> None:
        """Команда из интерфейса (FR-UI-020): ответ на неё уходит, затем это ядро останавливается и поднимается новое —
        с тем же адресом и токеном, поэтому открытому интерфейсу нужно только дождаться готовности."""
        if self._restart:
            return
        self._restart = True
        asyncio.get_running_loop().call_later(RESTART_DELAY_S, self._stop.set)

    async def wait(self) -> None:
        await self._stop.wait()

    async def stop(self) -> None:
        """Остановить ядро: закончить ответы интерфейса (потоки событий — сразу), остановить планировщик и фон,
        закрыть журнал и файл конечной точки. Остановка укладывается в секунды, а не в таймауты долгих запросов."""
        self._stop.set()
        if self.core is not None:
            self.core.closing.set()
        if self._runner is not None:
            await self._runner.cleanup()  # идущим запросам даётся SHUTDOWN_GRACE_S (AppRunner.shutdown_timeout), затем они снимаются
            self._runner = None
        if self.core is not None:
            core, self.core = self.core, None
            await core.close()
        for path in self._owned.values():
            try:
                path.unlink()
            except OSError:
                pass
        self._owned = {}

    async def serve(self, *, on_ready: Any = None) -> dict[str, Any]:
        """Работать до сигнала остановки, команды ``shutdown`` или ``restart``; вернуть конечную точку.
        ``on_ready(info)`` зовётся, когда ядро готово. По команде перезапуска (FR-UI-020) процесс останавливает ядро
        и запускает новый демон — тот занимает тот же адрес с тем же токеном."""
        info = await self.start()
        if on_ready is not None:
            on_ready(info)
        loop = asyncio.get_running_loop()
        for name in ("SIGINT", "SIGTERM"):
            number = getattr(signal, name, None)
            if number is None:
                continue
            try:
                loop.add_signal_handler(number, self.request_stop)
            except (NotImplementedError, RuntimeError):  # Windows: остановка — по Ctrl+C
                pass
        try:
            await self._stop.wait()
        finally:
            restart = self._restart
            await self.stop()
        if restart:
            spawn_daemon(self.config.home)  # старое ядро уже закрыло адрес и файл конечной точки — новое займёт их
        return {**info, "restarted": restart}

    def run(self, *, on_ready: Any = None) -> dict[str, Any]:
        try:
            return asyncio.run(self.serve(on_ready=on_ready))
        except KeyboardInterrupt:
            return {**self.endpoint, "stopped": "keyboard"}


# --- тонкий клиент: найти ядро или запустить его ------------------------------------------------------------------------


def spawn_daemon(home: Home | Path | str | None = None) -> subprocess.Popen:
    """Запустить демон отдельным процессом (отвязанным от терминала); вывод — в ``logs/daemon.log``."""
    owner = _home(home).ensure()
    command = [sys.executable, "-m", "chebubryator3000", "daemon", "run", "--quiet"]  # без «run» команда означает «статус» и сразу выходит
    env = {**os.environ, "CHEBUBRYATOR3000_HOME": str(owner.root), "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    owner.logs_dir.mkdir(parents=True, exist_ok=True)
    with open(owner.logs_dir / LOG_NAME, "ab") as sink:
        if os.name == "nt":
            return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=sink, stderr=sink, env=env, creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=sink, stderr=sink, env=env, start_new_session=True)


def log_tail(home: Home | Path | str | None = None, lines: int = 12) -> list[str]:
    """Последние строки журнала демона — их интерфейс показывает вместе с ошибкой запуска (FR-UI-017)."""
    path = _home(home).logs_dir / LOG_NAME
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
    except OSError:
        return []


async def start_daemon(home: Home | Path | str | None = None, *, wait_s: float = START_TIMEOUT_S) -> dict[str, Any]:
    """Запустить демон и дождаться готовности. Демон упал при старте — не ждать до таймаута, а сразу отдать журнал
    (FR-UI-017): владелец видит причину, а не «не запустилось за 60 с»."""
    proc = spawn_daemon(home)
    deadline = time.monotonic() + wait_s
    while True:
        endpoint = await running_endpoint(home)
        if endpoint is not None:
            return endpoint
        code = proc.poll()
        if code is not None:
            raise NotFound(f"Ядро завершилось при запуске (код {code}) — журнал: {_home(home).logs_dir / LOG_NAME}", code="core.start-failed", details={"exit_code": code, "log": log_tail(home)})
        if time.monotonic() >= deadline:
            try:
                proc.kill()  # завис при старте: не оставлять полуподнятый процесс
            except OSError:
                pass
            raise NotFound(f"Ядро не запустилось за {wait_s:g} с — журнал: {_home(home).logs_dir / LOG_NAME}", code="core.start-timeout", details={"log": log_tail(home)})
        await asyncio.sleep(0.2)


async def connect(home: Home | Path | str | None = None, *, launch: bool = True, timeout_s: float = 30.0, wait_s: float = START_TIMEOUT_S) -> RemoteCore:
    """Клиент работающего ядра; демона нет — запустить и дождаться готовности (ADR-0002, п. 4). Так устроен запуск одной
    командой (FR-UI-025): ``web``, ``desktop`` и любая команда сами поднимают ядро, а повторный вызов пользуется тем,
    что уже работает, — второй экземпляр не появляется."""
    endpoint = await running_endpoint(home)
    if endpoint is None:
        if not launch:
            raise NotFound("Ядро не запущено", code="core.offline")
        endpoint = await start_daemon(home, wait_s=wait_s)
    return RemoteCore(endpoint_url(endpoint), str(endpoint["token"]), timeout_s=timeout_s)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel.OpenProcess.restype = ctypes.c_void_p  # type: ignore[attr-defined]
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def terminate(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], check=False, capture_output=True)
    else:
        os.kill(pid, signal.SIGKILL)


async def stop_daemon(home: Home | Path | str | None = None, *, timeout_s: float = 20.0) -> dict[str, Any]:
    """Остановить ядро вежливо (``shutdown``), не вышло — снять процесс из файла конечной точки."""
    endpoint = await running_endpoint(home)
    if endpoint is None:
        return {"stopped": False, "reason": "not-running"}
    client = RemoteCore(endpoint_url(endpoint), str(endpoint["token"]))
    try:
        await client.shutdown()
    except (Chebubryator3000Error, aiohttp.ClientError):
        pass
    finally:
        await client.close()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if await probe(endpoint) is None:
            return {"stopped": True, "pid": endpoint.get("pid")}
        await asyncio.sleep(0.2)
    pid = int(endpoint.get("pid") or 0)
    if pid and pid_alive(pid):
        terminate(pid)
        return {"stopped": True, "pid": pid, "forced": True}
    return {"stopped": False, "reason": "still-running", "pid": pid}


__all__ = ["CoreAlreadyRunning", "CoreService", "connect", "endpoint_url", "log_tail", "pid_alive", "probe", "read_endpoint", "running_endpoint", "spawn_daemon", "start_daemon", "stop_daemon", "terminate"]
