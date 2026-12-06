"""Рантаймы песочницы: Linux-контейнер (Docker / Podman) с одним образом на Windows и Linux,
запасной bubblewrap + seccomp на Linux, WSL2 + bubblewrap на Windows. Рантайм только собирает команду запуска и умеет
её погасить; политики, журналы и лимиты — в ``SandboxService``.

Гигиена окружения (FR-SBX-004): в песочницу не передаётся ничего из окружения хоста, кроме явно перечисленных
небезопасных переменных — ключи провайдеров живут в шлюзе и в песочницу не попадают.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import struct
import sys
import tempfile
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chebubryator3000.core.shellquote import quote as shell_quote

CONTAINER_WORKDIR = "/workspace"
CWD_MARKER = "__CHEBUBRYATOR3000_CWD__="
PROFILES: tuple[str, ...] = ("bash", "zsh", "pwsh")
DEFAULT_PATH = "/usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# Переменные, которые допустимо передать в песочницу: системные, без секретов.
BASE_ENV: dict[str, str] = {
    "PATH": DEFAULT_PATH,
    "HOME": "/tmp/home",
    "TMPDIR": "/tmp",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "TERM": "dumb",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUTF8": "1",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "ZDOTDIR": "/tmp/home",
}
WINDOWS_SYSTEM_ENV: tuple[str, ...] = (
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "APPDATA",
    "LOCALAPPDATA",
    "USERPROFILE",
    "PROGRAMFILES",
    "PROGRAMDATA",
    "HOMEDRIVE",
    "HOMEPATH",
    "NUMBER_OF_PROCESSORS",
)


@dataclass(slots=True)
class ExecSpec:
    """Что и как исполнить: команда, профиль shell, рабочая область, профиль изоляции, лимиты."""

    command: str
    profile: str = "bash"
    workspace: Path | None = None
    cwd: Path | None = None
    isolation: str = "workspace-write"  # read-only | workspace-write | full
    network: str = "none"  # none | allowlist
    env: dict[str, str] = field(default_factory=dict)
    cpus: float = 2.0
    memory: str = "2g"
    pids_limit: int = 256
    name: str = ""
    run_id: str | None = None
    secrets: dict[str, str] = field(default_factory=dict)  # только для фазы настройки (M2), не журналируется
    tty: bool = False  # интерактивная сессия: терминал и открытый ввод (FR-CORE-027)


def default_profile(platform: str | None = None) -> str:
    """Профиль по хосту: Windows → pwsh, Linux → bash, macOS → zsh (NFR-001)."""
    platform = (platform or sys.platform).lower()
    if platform.startswith("win"):
        return "pwsh"
    if platform == "darwin":
        return "zsh"
    return "bash"


def wrap_command(command: str, profile: str, *, pwd_expr: str = '"$PWD"', marker: bool = True) -> str:
    """Добавить хвост: вернуть код выхода самой команды и напечатать финальный каталог в **stderr** последней строкой.

    Каталог идёт отдельным потоком, чтобы stdout команды оставался байтово тем же (``cd`` сохраняется для успешных
    foreground-команд, FR-CORE-019). ``marker=False`` — без строки каталога: интерактивной сессии она только мешает."""
    command = command.rstrip()
    line = "[Console]::Error.WriteLine('" + CWD_MARKER + "' + (Get-Location).Path)\n" if profile == "pwsh" else "printf '" + CWD_MARKER + "%s\\n' " + pwd_expr + " >&2\n"
    if profile == "pwsh":
        return f"{command}\n" + "$__b = if ($null -ne $LASTEXITCODE) { $LASTEXITCODE } elseif ($?) { 0 } else { 1 }\n" + (line if marker else "") + "exit $__b"
    return f"{command}\n__b=$?\n" + (line if marker else "") + "exit $__b"


def split_marker(stdout: str, stderr: str = "") -> tuple[str, str, str | None]:
    """Убрать служебную строку с каталогом (последняя строка stderr); вернуть ``(stdout, stderr, каталог или None)``."""
    marker: str | None = None
    lines = stderr.split("\n")
    while lines and lines[-1] == "":
        lines.pop()
    if lines and lines[-1].startswith(CWD_MARKER):
        marker = lines.pop()[len(CWD_MARKER) :].strip()
    return stdout, ("\n".join(lines) + "\n") if lines else "", marker


def sandbox_env(extra: dict[str, str] | None = None, *, local: bool = False, windows: bool = False) -> dict[str, str]:
    """Окружение песочницы: базовый набор + явные дополнения; на хосте — ещё системные переменные Windows."""
    env = dict(BASE_ENV)
    if local:
        home = Path.home()
        env["HOME"] = str(home)  # локальному рантайму нужен настоящий дом для git и python
        env["PATH"] = os.environ.get("PATH", DEFAULT_PATH)
        if windows:
            for key in WINDOWS_SYSTEM_ENV:
                if os.environ.get(key):
                    env[key] = os.environ[key]
            env["HOME"] = os.environ.get("USERPROFILE", str(home))
            env["TMPDIR"] = env["TEMP"]
    for key, value in (extra or {}).items():
        env[key] = value
    return env


GIT_BASH: tuple[str, ...] = ("C:/Program Files/Git/bin/bash.exe", "C:/Program Files (x86)/Git/bin/bash.exe")


def shell_binary(name: str) -> str | None:
    """Настоящий ``bash`` или ``sh``. На Windows ``bash.exe`` в System32 — это запуск WSL без дистрибутива, а не shell:
    такой пропускается, и берётся Git Bash — дальше по PATH и в стандартных местах установки."""
    found = shutil.which(name)
    if not sys.platform.startswith("win"):
        return found
    system32 = os.path.normcase(os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")) + os.sep
    folders = [item for item in os.environ.get("PATH", "").split(os.pathsep) if item]
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [found, *(str(Path(folder) / f"{name}.exe") for folder in folders), *GIT_BASH, os.path.join(local, "Programs", "Git", "bin", f"{name}.exe")]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and not os.path.normcase(os.path.abspath(candidate)).startswith(system32):
            return candidate
    return None


class Runtime:
    """Рантайм: проверка доступности, сборка команды запуска, гарантированное погашение."""

    name = "runtime"
    isolated = True  # False — исполнение на хосте (только флаг владельца или тесты)

    async def available(self) -> tuple[bool, str]:
        raise NotImplementedError  # pragma: no cover - интерфейс

    def build(self, spec: ExecSpec) -> tuple[list[str], Path | None, dict[str, str]]:
        """``(argv, cwd хоста, окружение)``."""
        raise NotImplementedError  # pragma: no cover - интерфейс

    async def kill(self, spec: ExecSpec, process: asyncio.subprocess.Process) -> None:
        """Погасить исполнение вместе с потомками (по таймауту и отмене — FR-CORE-009)."""
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass

    def fds(self) -> tuple[int, ...]:
        """Дескрипторы, которые процесс-рантайм должен унаследовать (файл фильтра seccomp); пусто — иначе."""
        return ()

    def profile(self, requested: str) -> str:
        """Профиль shell внутри рантайма: по умолчанию тот, что выбрали; рантайм может заменить его своим."""
        return requested

    def terminal(self) -> bool:
        """Умеет ли рантайм выделить команде терминал (FR-CORE-027); нет — ввод идёт каналом."""
        return False

    def to_host(self, marker: str) -> str:
        """Каталог после команды — в путь хоста (FR-CORE-019); рантаймы с другой файловой системой переводят его."""
        return marker

    def clean_stderr(self, text: str) -> str:
        """Вывод ошибок после запуска: рантайм убирает из него собственные сообщения запуска."""
        return text

    def release(self) -> None:
        """После запуска процесса: закрыть то, что было нужно только для старта."""

    def close(self) -> None:
        """Завершение работы ядра: освободить всё накопленное рантаймом."""
        self.release()

    def detail(self) -> dict[str, Any]:
        return {"runtime": self.name}


class LocalRuntime(Runtime):
    """Прямой запуск на хосте. Не изолирует: только для тестов (явное внедрение) и для уровня ``none`` по флагу
    владельца (FR-SBX-006). Окружение всё равно строится с нуля — секреты хоста не передаются."""

    def __init__(self, *, kind: str = "fake") -> None:
        self.kind = kind  # fake (тесты) | host (уровень none)
        self.name = f"local-{kind}"
        self.isolated = False
        self.windows = sys.platform.startswith("win")

    async def available(self) -> tuple[bool, str]:
        return True, "локальный запуск без изоляции"

    def shell(self, profile: str) -> list[str]:
        profile = profile if profile in PROFILES else default_profile()
        if profile == "pwsh":
            for candidate in ("pwsh", "powershell"):
                if shutil.which(candidate):
                    return [candidate, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"]
            if self.windows:
                return ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"]
        if profile == "zsh" and shutil.which("zsh"):
            return ["zsh", "-c"]
        for candidate in ("bash", "sh"):
            found = shell_binary(candidate)
            if found:
                return [found, "-c"]
        if self.windows:
            return ["cmd", "/c"]
        return ["sh", "-c"]

    def build(self, spec: ExecSpec) -> tuple[list[str], Path | None, dict[str, str]]:
        env = sandbox_env(spec.env, local=True, windows=self.windows)
        env.update(spec.secrets)
        shell = self.shell(spec.profile)
        cwd = spec.cwd if spec.cwd is not None else (spec.workspace or Path.cwd())
        cwd.mkdir(parents=True, exist_ok=True)
        # Git Bash печатает /c/…: просим Windows-путь, чтобы каталог сессии сохранился как путь хоста
        pwd_expr = '"$(pwd -W 2>/dev/null || pwd)"' if self.windows and spec.profile != "pwsh" else '"$PWD"'
        if spec.tty and self.terminal():
            return ["script", "-qec", shlex.join([*shell, wrap_command(spec.command, spec.profile, marker=False)])], cwd, env
        return [*shell, wrap_command(spec.command, spec.profile, pwd_expr=pwd_expr)], cwd, env

    def terminal(self) -> bool:
        return not self.windows and shutil.which("script") is not None

    def detail(self) -> dict[str, Any]:
        return {"runtime": self.name, "isolated": False}


class ContainerRuntime(Runtime):
    """``docker run`` / ``podman run``: один образ, рабочая область смонтирована, запись только в ней и в temp."""

    def __init__(self, binary: str, image: str, *, network_name: str = "", proxy_url: str = "") -> None:
        self.binary = binary
        self.image = image
        self.network_name = network_name
        self.proxy_url = proxy_url
        self.name = binary
        self.windows = sys.platform.startswith("win")

    async def _run(self, *args: str, timeout: float = 8.0) -> tuple[int | None, str, str]:
        try:
            process = await asyncio.create_subprocess_exec(
                self.binary, *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
        except (OSError, ValueError) as exc:
            return None, "", str(exc)
        try:
            out, err = await asyncio.wait_for(process.communicate(), timeout)
        except asyncio.TimeoutError:
            await self._safe_kill(process)
            return None, "", "таймаут"
        return process.returncode, out.decode("utf-8", errors="replace"), err.decode("utf-8", errors="replace")

    async def available(self) -> tuple[bool, str]:
        if not shutil.which(self.binary):
            return False, f"{self.binary} не найден в PATH"
        code, out, err = await self._run("info", "--format", "{{.ServerVersion}}")
        if code is None:
            return False, f"{self.binary} не отвечает ({err.strip() or 'нет ответа'})"
        if code != 0:
            return False, f"{self.binary} недоступен: daemon не запущен? {(err or out).strip()[:200]}"
        code, _out, err = await self._run("image", "inspect", self.image, "--format", "{{.Id}}")
        if code != 0:
            return False, f"образ {self.image} не собран: выполните «chebubryator3000 sandbox build»"
        return True, f"{self.binary} {out.strip()[:40]}, образ {self.image}"

    def build(self, spec: ExecSpec) -> tuple[list[str], Path | None, dict[str, str]]:
        workspace = spec.workspace or Path.cwd()
        writable = spec.isolation != "read-only"
        name = spec.name or f"chebubryator3000-{os.getpid()}-{id(spec) & 0xFFFFFF:x}"
        cwd_inside = CONTAINER_WORKDIR
        if spec.cwd is not None:
            try:
                relative = spec.cwd.resolve().relative_to(workspace.resolve()).as_posix()
            except ValueError:
                relative = "."
            cwd_inside = f"{CONTAINER_WORKDIR}/{relative}".rstrip("/") if relative != "." else CONTAINER_WORKDIR
        network = "none"
        env: dict[str, str] = dict(spec.env)
        if spec.network == "allowlist":
            if not self.network_name or not self.proxy_url:
                raise ValueError("Сеть allowlist требует настроенные network_name и proxy_url в config.yaml")
            network = self.network_name
            env.setdefault("HTTP_PROXY", self.proxy_url)
            env.setdefault("HTTPS_PROXY", self.proxy_url)
            env.setdefault("NO_PROXY", "127.0.0.1,localhost")
        if spec.secrets:
            env.update(spec.secrets)
        argv = [
            self.binary,
            "run",
            "--rm",
            *(["-it"] if spec.tty else ["-i"]),
            "--name",
            name,
            "--label",
            "chebubryator3000.run=" + (spec.run_id or ""),
            "--network",
            network,
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--cpus",
            str(spec.cpus),
            "--memory",
            spec.memory,
            "--pids-limit",
            str(spec.pids_limit),
            "--tmpfs",
            "/tmp:rw,size=512m",
        ]
        if spec.isolation != "full":
            argv.append("--read-only")
        if not self.windows:
            argv += ["--user", f"{os.getuid()}:{os.getgid()}"]  # noqa: PLC2801 - только не-Windows
        argv += ["-v", f"{workspace}:{CONTAINER_WORKDIR}{'' if writable else ':ro'}"]
        argv += ["-w", cwd_inside]
        for key, value in sorted(sandbox_env(env).items()):
            argv += ["-e", f"{key}={value}"]
        argv.append(self.image)
        profile = spec.profile if spec.profile in PROFILES else "bash"
        if profile == "pwsh":
            argv += ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", wrap_command(spec.command, profile, marker=not spec.tty)]
        else:
            argv += [profile, "-c", wrap_command(spec.command, profile, marker=not spec.tty)]
        return argv, None, {}

    def terminal(self) -> bool:
        return True

    async def kill(self, spec: ExecSpec, process: asyncio.subprocess.Process) -> None:
        """Убить клиент недостаточно — контейнер живёт; снимаем его по имени вместе с потомками."""
        name = spec.name
        if process.returncode is None:
            await self._safe_kill(process)
        if name:
            await self._run("rm", "-f", name, timeout=15.0)

    async def _safe_kill(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), 5.0)
            except asyncio.TimeoutError:
                pass

    def detail(self) -> dict[str, Any]:
        return {"runtime": self.name, "image": self.image, "isolated": True}


# --- seccomp (FR-SBX-010) -------------------------------------------------------------------------------------------
# Классический BPF-фильтр для ``bwrap --seccomp FD``: сырой массив ``struct sock_filter`` (код, переход при истине,
# переход при лжи, операнд — 8 байт), каким его читает bubblewrap (проверка кратности 8 байт — в его исходниках).
SECCOMP_RET_ALLOW = 0x7FFF0000
SECCOMP_RET_ERRNO = 0x00050000
SECCOMP_EPERM = SECCOMP_RET_ERRNO | 1
SECCOMP_ENOSYS = SECCOMP_RET_ERRNO | 38
AUDIT_ARCH_X86_64 = 0xC000003E
AUDIT_ARCH_X8632 = 0x40000003
SYSCALL_CLONE = 56
SYSCALL_CLONE3 = 435
CLONE_NEW_FLAGS = 0x7E020000  # CLONE_NEWNS | NEWCGROUP | NEWUTS | NEWIPC | NEWUSER | NEWPID | NEWNET
BLOCKED_SYSCALLS_X86_64: tuple[int, ...] = (  # x86_64: ptrace, acct, mount, umount2, swapon, swapoff, reboot, init/delete/finit_module,
    101, 163, 165, 166, 167, 168, 169, 175, 176, 246, 248, 249, 250, 272, 298, 304, 313, 320, 321, 323,  # kexec_load, add/request_key, keyctl, unshare, perf, open_by_handle_at, kexec_file_load, bpf, userfaultfd
)
_BPF = struct.Struct("<HBBI")
_BPF_LD_ABS_W = 0x20
_BPF_JEQ_K = 0x15
_BPF_AND_K = 0x54
_BPF_RET_K = 0x06
_FILTER_PREFIX = "chebubryator3000-seccomp-"
_FILTER_SUFFIX = ".bpf"


def seccomp_filter() -> bytes:
    """BPF-программа для ``bwrap --seccomp`` (FR-SBX-010). На x86_64 закрыты опасные вызовы (монтирование, модули ядра,
    перезагрузка, подкачка, ``ptrace``, ключи, ``perf``, ``bpf``, ``userfaultfd``, смена пространств имён); ``clone3``
    отвечает «вызова нет» — библиотеки уходят на ``clone``; ``clone`` с флагами новых пространств имён — отказ; x32 —
    отказ; иная архитектура — без фильтра (таблица номеров пока только x86_64). Bwrap применяет фильтр после
    собственной настройки монтирования, прямо перед ``exec`` — своему старту он не мешает."""
    blocked = sorted(BLOCKED_SYSCALLS_X86_64)
    count = len(blocked)
    allow, eperm, enosys = 12 + count, 10 + count, 11 + count  # индексы завершающих инструкций
    program = [
        (_BPF_LD_ABS_W, 0, 0, 4),  # seccomp_data.arch
        (_BPF_JEQ_K, 2, 0, AUDIT_ARCH_X86_64),  # своя архитектура — через две инструкции, к проверке номеров вызовов
        (_BPF_JEQ_K, eperm - 3, 0, AUDIT_ARCH_X8632),
        (_BPF_RET_K, 0, 0, SECCOMP_RET_ALLOW),  # иная архитектура: номера иные — фильтр не мешает
        (_BPF_LD_ABS_W, 0, 0, 0),  # seccomp_data.nr
        *((_BPF_JEQ_K, eperm - index - 1, 0, number) for index, number in enumerate(blocked, start=5)),
        (_BPF_JEQ_K, enosys - (6 + count), 0, SYSCALL_CLONE3),
        (_BPF_JEQ_K, 0, allow - (7 + count), SYSCALL_CLONE),  # не clone — разрешено
        (_BPF_LD_ABS_W, 0, 0, 16),  # seccomp_data.args[0], младшие 32 бита
        (_BPF_AND_K, 0, 0, CLONE_NEW_FLAGS),
        (_BPF_JEQ_K, allow - (10 + count), 0, 0),  # обычный поток или процесс — разрешено
        (_BPF_RET_K, 0, 0, SECCOMP_EPERM),
        (_BPF_RET_K, 0, 0, SECCOMP_ENOSYS),
        (_BPF_RET_K, 0, 0, SECCOMP_RET_ALLOW),
    ]
    return b"".join(_BPF.pack(*instruction) for instruction in program)


def _filter_file(*, named: bool = False) -> Any:
    """Файл с фильтром seccomp. ``named`` — поименованный файл на диске для WSL: его открывает по пути оболочка
    дистрибутива, а безымянный файл (Linux, ``O_TMPFILE``) пути не имеет; на Windows временный файл всегда поименованный."""
    if named and not sys.platform.startswith("win"):
        handle = tempfile.NamedTemporaryFile(prefix=_FILTER_PREFIX, suffix=_FILTER_SUFFIX, delete=False)
    else:
        handle = tempfile.TemporaryFile(prefix=_FILTER_PREFIX, suffix=_FILTER_SUFFIX)
    handle.write(seccomp_filter())
    handle.flush()  # bwrap читает фильтр через дескриптор операционной системы — буфер Python ему не виден
    return handle


class BubblewrapRuntime(Runtime):
    """``bwrap`` на Linux: корень только для чтения, рабочая область поверх — для записи, сеть отключена, seccomp-фильтр
    (FR-SBX-010). Фильтр передаётся открытым дескриптором — его наследует процесс-рантайм (``fds``)."""

    def __init__(self, *, binary: str = "bwrap") -> None:
        self.binary = binary
        self.name = "bwrap"
        self._filter: Any = None  # открытый файл фильтра — от сборки команды до запуска процесса

    async def available(self) -> tuple[bool, str]:
        if not shutil.which(self.binary):
            return False, f"{self.binary} не найден в PATH"
        process = await asyncio.create_subprocess_exec(
            self.binary, "--version", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        try:
            out, err = await asyncio.wait_for(process.communicate(), 5.0)
        except asyncio.TimeoutError:
            process.kill()
            return False, "bwrap не отвечает"
        if process.returncode != 0:
            return False, f"bwrap недоступен: {err.decode(errors='replace').strip()[:200]}"
        return True, out.decode(errors="replace").strip()[:60]

    def command(self, spec: ExecSpec, *, seccomp_fd: int, resolve: bool = True, in_distro: bool = False) -> list[str]:
        """Аргументы ``bwrap``; ``seccomp_fd`` — дескриптор с фильтром: у процесса — унаследованный файл, в WSL его
        открывает оболочка дистрибутива. ``resolve=False`` — пути уже в файловой системе дистрибутива WSL: приводить
        их к хосту нельзя (хост увидел бы диск ``C:``) и писать через обратный слэш тоже нельзя. ``in_distro`` — запуск
        идёт в дистрибутиве WSL: ``prlimit`` есть в нём, а не на хосте Windows, поэтому лимиты ставятся."""
        workspace = str((spec.workspace or Path.cwd()).resolve()) if resolve else spec.workspace.as_posix()
        writable = spec.isolation != "read-only"
        cwd = workspace if spec.cwd is None else str(spec.cwd.resolve()) if resolve else spec.cwd.as_posix()
        if spec.network == "allowlist":
            raise ValueError("Для bubblewrap сеть allowlist не реализована: используйте контейнер")
        memory = _memory_bytes(spec.memory)
        argv = [
            self.binary,
            "--die-with-parent",  # есть во всех выпусках bwrap (несуществующего --die-with-all в основной ветке нет)
            "--new-session",
            "--unshare-all",
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
        ]
        argv += ["--bind", workspace, workspace] if writable else ["--ro-bind", workspace, workspace]
        argv += ["--seccomp", str(seccomp_fd), "--chdir", cwd]
        limits = ["prlimit", f"--as={memory}", f"--nproc={spec.pids_limit}"] if in_distro or shutil.which("prlimit") else []
        profile = spec.profile if spec.profile in PROFILES else "bash"
        shell = [profile, "-c"] if profile != "pwsh" else ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"]
        tail = [*shell, wrap_command(spec.command, profile, marker=not spec.tty)]
        if spec.tty:
            tail = ["script", "-qefc", shlex.join(tail), "/dev/null"]
        argv += ["--", "env", "-i", *(_flatten(sandbox_env(spec.env, local=False))), *(_flatten(spec.secrets or {})), *limits, *tail]  # секреты — только фазе настройки (FR-SBX-004)
        return argv

    def terminal(self) -> bool:
        return True

    def build(self, spec: ExecSpec) -> tuple[list[str], Path | None, dict[str, str]]:
        self.release()
        self._filter = _filter_file()
        try:
            return self.command(spec, seccomp_fd=self._filter.fileno()), None, {}
        except ValueError:  # например, сеть allowlist: отказ не оставляет открытым файл фильтра
            self.release()
            raise

    def fds(self) -> tuple[int, ...]:
        return (self._filter.fileno(),) if self._filter is not None else ()

    def release(self) -> None:
        if self._filter is not None:  # bwrap читает фильтр при старте — после запуска процесса файл больше не нужен
            self._filter.close()
            self._filter = None

    def detail(self) -> dict[str, Any]:
        return {"runtime": self.name, "isolated": True, "seccomp": True}


class WslRuntime(Runtime):
    """Windows без Docker: прямой запуск в дистрибутиве WSL2 с bubblewrap и seccomp (FR-SBX-010). Фильтр —
    файл на диске Windows; внутри дистрибутива его открывает оболочка (``exec 9< файл``) и передаёт ``bwrap --seccomp 9``:
    через границу WSL дескрипторы не передаются."""

    KEEP_FILTERS = 4  # сколько файлов фильтров жить одновременно: файл нужен bwrap уже после запуска wsl.exe

    def __init__(self, *, distro: str = "", mount_root: str = "/mnt") -> None:
        self.distro = distro
        self.mount_root = mount_root.rstrip("/")
        self.name = "wsl+bwrap"
        self._filters: deque[Any] = deque(maxlen=self.KEEP_FILTERS)
        self._probed = False  # успешная самопроверка изоляции: до конца процесса повторять не нужно

    _DRIVE = re.compile(r"^([A-Za-z]:)[\\/](.*)$", re.S)

    def to_wsl(self, path: Path) -> str:
        """Путь хоста Windows в записи дистрибутива: ``C:\\Users\\x`` → ``/mnt/c/Users/x``. Букву диска понимает любой хост —
        на Linux ``C:/…`` не «относительный путь», и разрешать его против текущего каталога нельзя."""
        text = str(path)
        drive = path.drive or (match.group(1) if (match := self._DRIVE.match(text)) else "")
        if drive:
            return f"{self.mount_root}/{drive[0].lower()}{text[len(drive):].replace(chr(92), '/')}"
        return path.resolve().as_posix()

    async def available(self) -> tuple[bool, str]:
        """Песочница доступна, только если изоляция в дистрибутиве реально работает: одного наличия ``bwrap`` мало —
        в реальном дистрибутиве команда падала на неподдерживаемом ключе, а ядро считало рантайм готовым (отказ
        закрыто, а не ложная готовность). Самопроверка запускает ``true`` в той же изоляции, что и команды агента —
        пространства имён и seccomp-фильтр; неудача повторяется при каждом запросе, успех запоминается до конца процесса."""
        if not shutil.which("wsl.exe"):
            return False, "wsl.exe не найден"
        if self._probed:
            return True, "WSL2 + bubblewrap"
        probe = ExecSpec(command="true", profile="bash", workspace=Path("/"), cwd=Path("/"), isolation="read-only", network="none", env={}, cpus=1, memory="512m", pids_limit=16, name="bwrap-self-test", run_id="", secrets=None)
        try:
            process = await asyncio.create_subprocess_exec(*self._launch("/", "/", probe), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            _out, err = await asyncio.wait_for(process.communicate(), 30.0)
        except (OSError, asyncio.TimeoutError) as exc:
            return False, f"WSL недоступен: {exc}"
        if process.returncode != 0:
            lines = [line.strip() for line in err.decode(errors="replace").splitlines() if line.strip()]
            reason = lines[-1] if lines else f"код {process.returncode}"
            if "bwrap" in reason and "not found" in reason:
                return False, "в дистрибутиве WSL нет bubblewrap: установите «apt install bubblewrap» или Docker Desktop"
            return False, f"bubblewrap в WSL не создал песочницу: {reason[:200]}"
        self._probed = True
        return True, "WSL2 + bubblewrap"

    def profile(self, requested: str) -> str:
        """В дистрибутиве WSL нет PowerShell: команды хоста Windows выполняет bash (FR-SBX-010, NFR-001)."""
        return "bash" if requested == "pwsh" else requested

    def terminal(self) -> bool:
        return True

    def to_host(self, marker: str) -> str:
        prefix = self.mount_root + "/"
        rest = marker[len(prefix) :]
        if not marker.startswith(prefix) or len(rest) < 3 or rest[1] != "/":
            return marker
        return f"{rest[0].upper()}:/{rest[2:]}"

    def _launch(self, workspace: str, cwd: str, spec: ExecSpec) -> list[str]:
        """Команда запуска в WSL: пути уже в файловой системе дистрибутива, фильтр открывает оболочка (``exec 9< файл``)."""
        while len(self._filters) >= self.KEEP_FILTERS:  # старшие уже прочитаны — закрыть и убрать
            self._discard(self._filters.popleft())
        self._filters.append(_filter_file(named=True))
        inner = BubblewrapRuntime().command(
            ExecSpec(spec.command, spec.profile, Path(workspace), Path(cwd), "workspace-write" if spec.isolation != "read-only" else "read-only", spec.network, spec.env, spec.cpus, spec.memory, spec.pids_limit, spec.name, spec.run_id, spec.secrets, spec.tty),
            seccomp_fd=9,
            resolve=False,
            in_distro=True,
        )
        script = f"exec 9< {shell_quote(self.to_wsl(Path(self._filters[-1].name)), 'bash')} && exec " + " ".join(shell_quote(part, "bash") for part in inner)
        # --exec: без оболочки дистрибутива — иначе та раскрывает $? и $HOME в тексте команды до песочницы
        return ["wsl.exe", *(["-d", self.distro] if self.distro else []), "--exec", "env", "-i", "PATH=/usr/bin:/bin", "sh", "-c", script]

    def build(self, spec: ExecSpec) -> tuple[list[str], Path | None, dict[str, str]]:
        workspace = (spec.workspace or Path.cwd()).resolve()
        wsl_ws = self.to_wsl(workspace)
        wsl_cwd = self.to_wsl(spec.cwd.resolve() if spec.cwd is not None else workspace)
        return self._launch(wsl_ws, wsl_cwd, spec), None, {**os.environ, "WSL_UTF8": "1"}  # вывод wsl.exe — в UTF-8, а не в кодировке консоли

    _NOISE = re.compile(r"^[ \t]*wsl\s*:[^\n]*localhost[^\n]*(?:NAT|прокси|proxy)[^\n]*\n?", re.I | re.M)

    def clean_stderr(self, text: str) -> str:
        """wsl.exe печатает предупреждение о прокси-сервере хоста перед каждой командой — иначе агент читает его как вывод."""
        return self._NOISE.sub("", text).lstrip("\r\n")

    def release(self) -> None:
        return  # файл фильтра нужен bwrap уже после запуска wsl.exe — закрывается следующими запусками или при завершении

    def _discard(self, handle: Any) -> None:
        """Закрыть файл фильтра и убрать его с диска; ещё занятый (bwrap не отпустил) закроется сам — как прежде."""
        try:
            handle.close()
            Path(handle.name).unlink(missing_ok=True)
        except OSError:
            pass

    def close(self) -> None:
        while self._filters:
            self._discard(self._filters.popleft())

    def detail(self) -> dict[str, Any]:
        return {"runtime": self.name, "isolated": True, "seccomp": True}


def _flatten(env: dict[str, str]) -> list[str]:
    return [f"{key}={value}" for key, value in env.items()]


def _memory_bytes(memory: str) -> int:
    text = str(memory).strip().lower()
    multipliers = {"k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}
    if text and text[-1] in multipliers:
        return int(float(text[:-1]) * multipliers[text[-1]])
    return int(float(text or 0)) or 2 * 1024**3


def candidates(config: Any) -> list[Runtime]:
    """Рантаймы в порядке попыток по конфигурации: auto → контейнер, затем bubblewrap или WSL."""
    runtime = (config.runtime or "auto").lower()
    out: list[Runtime] = []
    if runtime in ("auto", "docker"):
        if shutil.which("docker"):
            out.append(ContainerRuntime("docker", config.image, network_name=config.network_name, proxy_url=config.proxy_url))
    if runtime in ("auto", "podman"):
        if shutil.which("podman"):
            out.append(ContainerRuntime("podman", config.image, network_name=config.network_name, proxy_url=config.proxy_url))
    if runtime in ("auto", "bwrap") and sys.platform.startswith("linux"):
        out.append(BubblewrapRuntime())
    if runtime in ("auto", "wsl") and sys.platform.startswith("win"):
        out.append(WslRuntime(distro=config.wsl_distro))
    if not out:
        wanted = {"docker": "docker", "podman": "podman", "bwrap": "bwrap", "wsl": "wsl.exe"}.get(runtime, "docker")
        out.append(_Missing(wanted))
    return out


class _Missing(Runtime):
    def __init__(self, binary: str) -> None:
        self.binary = binary
        self.name = "missing"

    async def available(self) -> tuple[bool, str]:
        return False, f"{self.binary} не найден в PATH"


async def first_available(runtimes: Iterable[Runtime]) -> tuple[Runtime | None, list[str]]:
    reasons: list[str] = []
    for runtime in runtimes:
        ok, detail = await runtime.available()
        if ok:
            return runtime, reasons
        reasons.append(detail)
    return None, reasons


__all__ = [
    "BASE_ENV",
    "CONTAINER_WORKDIR",
    "CWD_MARKER",
    "ExecSpec",
    "BubblewrapRuntime",
    "ContainerRuntime",
    "LocalRuntime",
    "Runtime",
    "WslRuntime",
    "candidates",
    "default_profile",
    "first_available",
    "sandbox_env",
    "seccomp_filter",
    "shell_binary",
    "split_marker",
    "wrap_command",
]
