"""Служба песочницы: единая точка исполнения команд и кода агента (FR-SBX-001, FR-SBX-004, FR-SBX-005,
FR-SBX-006, FR-SBX-007, FR-SBX-008, FR-SBX-010, NFR-005).

Политика уже разрешила вызов; служба проверяет доступность рантайма и отказывает «закрыто» (``sandbox.unavailable``),
если песочницы нет. Наименьшие привилегии — здесь: всё, что запускает агент, идёт через эту службу и только
в песочнице; секреты хоста в неё не передаются (NFR-005). Журнал исполнения (``exec_log``, append-only) хранит каждую команду, код выхода и изменённые файлы
с привязкой к ходу и задаче (FR-SBX-007). ``cd`` сохраняется только для успешных foreground-команд; фоновые возвращают
``job_id`` и читаются инструментом ``shell_output``. Интерактивная команда (``tty``) идёт фоновой с открытым вводом,
дозапись — ``input_tool``, вывод читается с позиции курсора (FR-CORE-027). Таймаут каждой команды ограничен конфигурацией и запросом, число фоновых
процессов — лимитами рантайма (FR-SBX-005); профиль shell ОС (PowerShell 7+, bash, zsh) применяется внутри песочницы и даёт
один контракт результата (FR-SBX-008).
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from chebubryator3000.core.config import SandboxConfig
from chebubryator3000.core.errors import SandboxUnavailable
from chebubryator3000.core.events import Actor
from chebubryator3000.core.gateway.client import redact
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.paths import Home, is_within
from chebubryator3000.core.sandbox.runtimes import CONTAINER_WORKDIR, ExecSpec, LocalRuntime, Runtime, candidates, default_profile, first_available, split_marker
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.timeutil import now
from chebubryator3000.core.tools.base import ToolContext, ToolResult

log = get_logger("sandbox")

SYSTEM_ACTOR = Actor("system", "pr_system", "chebubryator3000")
SHELL_PROFILES: tuple[str, ...] = ("pwsh", "bash", "zsh")
SKIP_DIRS: frozenset[str] = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache", ".tox", ".chebubryator3000"})
SCAN_LIMIT = 60_000
SAVE_THRESHOLD = 30_000
JOB_OUTPUT_CHARS = 8000  # сколько вывода фоновой команды возвращается за одно чтение
QUICK_WAIT_S = 0.4  # сколько снимок состояния ждёт проверку рантайма; дольше — «проверяется»
PROBING = "проверка рантайма ещё идёт"  # причина отказа, которая означает «ещё не знаем», а не «нет песочницы»


def _retrieved(task: asyncio.Task[None]) -> None:
    """Забрать исключение общей проверки: его получают ждущие, а журнал — только если ждал никто (например, при остановке)."""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        log.warning("Проверка рантайма песочницы не завершилась: %s: %s", type(error).__name__, error)


@dataclass(slots=True)
class ExecRequest:
    command: str
    profile: str = "auto"
    cwd: Path | None = None
    timeout_s: float | None = None
    background: bool = False
    isolation: str | None = None  # None — профиль службы
    network: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    step: str | None = None
    label: str = ""
    tty: bool = False  # интерактивная сессия (FR-CORE-027)


@dataclass(slots=True)
class Outcome:
    ok: bool
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    timed_out: bool = False
    cwd: Path | None = None
    runtime: str = ""
    changed_files: list[str] = field(default_factory=list)
    output_ref: str | None = None


@dataclass(slots=True)
class Job:
    id: str
    command: str
    run_id: str | None
    task_id: str | None
    session_id: str | None
    started_at: float
    runtime: str = ""
    ended_at: float | None = None
    exit_code: int | None = None
    log_path: Path | None = None
    process: asyncio.subprocess.Process | None = None
    handle: Any = None
    done: asyncio.Future[None] | None = None
    tty: bool = False  # терминал выделен; иначе False — ввод идёт каналом (FR-CORE-027)
    input: Any = None  # открытый stdin интерактивной сессии
    profile: str = ""

    @property
    def running(self) -> bool:
        return self.ended_at is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "command": self.command,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "exit_code": self.exit_code,
            "status": "running" if self.running else "finished",
            "runtime": self.runtime,
            "tty": self.tty,
            "interactive": self.input is not None,
        }


class SandboxService:
    def __init__(
        self,
        config: SandboxConfig | None = None,
        *,
        db: Database | None = None,
        home: Home | None = None,
        audit: Any = None,
        runtime: Runtime | None = None,
    ) -> None:
        self.config = config or SandboxConfig()
        self.db = db
        self.home = home
        self.audit = audit
        self._forced = runtime
        self._cache: tuple[float, tuple[Runtime, str] | None, list[str]] | None = None
        self._probing: asyncio.Task[None] | None = None  # идущая проверка рантайма — одна на всех спрашивающих
        self._inflight: dict[str, set[asyncio.subprocess.Process]] = {}
        self.jobs: dict[str, Job] = {}
        self.session_cwd: dict[str, Path] = {}
        self.executions = 0
        self._counter = 0

    # --- доступность ---------------------------------------------------------------------------------------------
    async def resolve(self, *, wait_s: float | None = None) -> tuple[Runtime, str]:
        """Доступный рантайм или отказ «закрыто» с объяснением (FR-SBX-001). Результат кэшируется на 30 секунд.

        Проверку рантайма одновременно выполняет одна задача: параллельные спрашивающие ждут её, а не запускают свои
        (самопроверка WSL поднимает дистрибутив). ``wait_s`` ограничивает ожидание — снимок состояния для интерфейса не
        ждёт холодную проверку (FR-UI-014): не дождавшись, сообщает «проверяется»."""
        if self._cache is not None and time.monotonic() - self._cache[0] < 30.0:
            return self._cached()
        if self._probing is None or self._probing.done():
            self._probing = asyncio.create_task(self._detect())
            self._probing.add_done_callback(_retrieved)
        try:
            await asyncio.wait_for(asyncio.shield(self._probing), wait_s)
        except asyncio.TimeoutError as exc:
            raise SandboxUnavailable("Песочница проверяется: рантайм ещё не ответил", details={"reasons": [PROBING]}) from exc
        return self._cached()

    def _cached(self) -> tuple[Runtime, str]:
        cached = self._cache
        if cached is None or cached[1] is None:
            raise SandboxUnavailable(self._unavailable_text(list(cached[2]) if cached else []), details={"reasons": list(cached[2]) if cached else []})
        return cached[1]

    async def _detect(self) -> None:
        """Одна проверка кандидатов; результат — в кэше (успех или причины отказа)."""
        found: tuple[Runtime, str] | None = None
        reasons: list[str] = []
        if self.config.level == "none":
            if self.config.allow_unsandboxed:
                found = (LocalRuntime(kind="host"), "песочница отключена владельцем для отладки")
            else:
                reasons.append("уровень «none» доступен только с явным флагом владельца allow_unsandboxed")
        elif self.config.level == "vm":
            reasons.append("режим «ВМ» в этой версии не реализован: включите контейнер (Docker Desktop / WSL2)")
        elif self._forced is not None:
            ok, detail = await self._forced.available()
            if ok:
                found = (self._forced, detail)
            else:
                reasons.append(detail)
        else:
            runtime, reasons = await first_available(candidates(self.config))
            if runtime is not None:
                found = (runtime, "рантайм доступен")
        self._cache = (time.monotonic(), found, reasons)

    async def available(self) -> bool:
        try:
            await self.resolve()
        except SandboxUnavailable:
            return False
        return True

    async def status(self) -> dict[str, Any]:
        """Состояние для диагностики: уровень, рантайм, доступность и причины отказа."""
        base: dict[str, Any] = {
            "level": self.config.level,
            "isolation": self.config.isolation,
            "network": self.config.network,
            "image": self.config.image,
            "available": False,
            "runtime": None,
            "detail": "",
            "reasons": [],
            "isolated": None,
        }
        try:
            runtime, detail = await self.resolve()
        except SandboxUnavailable as exc:
            return {**base, "detail": str(exc), "reasons": list(exc.details.get("reasons", []))}
        return {**base, "available": True, "runtime": runtime.name, "detail": detail, "isolated": runtime.isolated, **runtime.detail()}

    async def policy_state(self) -> dict[str, Any]:
        """Параметры для движка политики: доступность, уровень и профиль изоляции — ровно те ключи, что принимает ``PolicyContext``."""
        try:
            await self.resolve()
            return {"sandbox_available": True, "sandbox_level": self.config.level, "isolation": self.config.isolation}
        except SandboxUnavailable:
            return {"sandbox_available": False, "sandbox_level": self.config.level, "isolation": self.config.isolation}

    async def state(self, *, quick: bool = False) -> dict[str, Any]:
        """Состояние для интерфейса и описания среды агента (FR-SBX-010, NFR-001): параметры политики плюс рантайм и
        тот shell, который достанется командам в нём (в дистрибутиве WSL это bash, а не pwsh хоста). ``quick`` — не
        ждать проверки дольше ``QUICK_WAIT_S``: снимок для строки состояния отвечает сразу, а «проверяется»
        (``sandbox_available = None``) страница перечитает следующим опросом."""
        if quick:
            try:
                await self.resolve(wait_s=QUICK_WAIT_S)
            except SandboxUnavailable as exc:
                if exc.details.get("reasons") != [PROBING]:
                    return {"sandbox_available": False, "sandbox_level": self.config.level, "isolation": self.config.isolation}
                return {"sandbox_available": None, "sandbox_level": self.config.level, "isolation": self.config.isolation, "detail": "песочница проверяется"}
        state = await self.policy_state()
        if not state["sandbox_available"]:
            return state
        runtime, _detail = await self.resolve()
        return {**state, "runtime": runtime.name, "shell": runtime.profile(self._profile("auto"))}

    def _unavailable_text(self, reasons: list[str]) -> str:
        joined = "; ".join(r for r in reasons if r)
        return "Песочница недоступна: команда не выполняется (fail-closed). " + (joined or "нет доступного рантайма")

    # --- запросы -------------------------------------------------------------------------------------------------
    def request(
        self,
        command: str,
        *,
        profile: str = "auto",
        cwd: Path | None = None,
        timeout_s: float | None = None,
        background: bool = False,
        isolation: str | None = None,
        env: dict[str, str] | None = None,
        step: str | None = None,
        label: str = "",
        tty: bool = False,
    ) -> ExecRequest:
        return ExecRequest(command, profile, cwd, timeout_s, background, isolation, None, dict(env or {}), step, label, tty)

    def cwd_for(self, session_id: str | None, default: Path) -> Path:
        """Текущий каталог сессии: сохранённый успешным ``cd`` или исходный."""
        if session_id and session_id in self.session_cwd:
            return self.session_cwd[session_id]
        return default

    # --- исполнение ----------------------------------------------------------------------------------------------
    async def run_tool(self, request: ExecRequest, ctx: ToolContext) -> ToolResult:
        """Путь инструмента ``shell``: foreground — структурированный результат, background — идентификатор задания."""
        try:
            runtime, _detail = await self.resolve()
        except SandboxUnavailable as exc:
            return ToolResult.failure(
                str(exc),
                next_step="Запустите Docker Desktop / WSL2, соберите образ («chebubryator3000 sandbox build») или включите режим «ВМ»",
                code="sandbox.unavailable",
            )
        self._warn_unsandboxed(runtime, ctx, request)
        if request.background or request.tty:
            job = await self.start_job(request, ctx)
            if not request.tty:
                return ToolResult.success(f"Команда запущена в фоне: job_id={job.id}", data={"job_id": job.id, "status": "running"})
            how = "с терминалом" if job.tty else "без терминала (у рантайма его нет: программа получает ввод каналом)"
            return ToolResult.success(f"Интерактивная сессия запущена {how}: job_id={job.id}", data={"job_id": job.id, "status": "running", "tty": job.tty})
        return self._tool_result(await self.execute(request, ctx))

    def _warn_unsandboxed(self, runtime: Runtime, ctx: ToolContext, request: ExecRequest) -> None:
        if runtime.isolated or self.config.level != "none":
            return
        self._audit("sandbox.disabled", ctx, {"runtime": runtime.name, "command": request.command[:500]})
        log.warning("Команда исполняется без песочницы (уровень none, флаг владельца)", run_id=ctx.run_id, command=request.command[:200])

    def shell_profile(self) -> str:
        """Профиль shell по умолчанию для этого хоста."""
        return self._profile("auto")

    async def command_profile(self) -> str:
        """Профиль shell внутри песочницы — им собирает команду тот, кто запускает её снаружи (хуки, FR-EXT-005):
        на хосте Windows с рантаймом WSL внутри выполняет bash, а не pwsh (FR-SBX-010)."""
        runtime, _detail = await self.resolve()
        return runtime.profile(self._profile("auto"))

    def _profile(self, requested: str) -> str:
        if requested in SHELL_PROFILES:
            return requested
        configured = self.config.shell_profile
        return configured if configured in SHELL_PROFILES else default_profile()

    def _spec(self, request: ExecRequest, ctx: ToolContext, runtime: Runtime, *, secrets: dict[str, str] | None = None) -> ExecSpec:
        workspace = ctx.root
        cwd = request.cwd if request.cwd is not None else self.cwd_for(ctx.session_id, workspace)
        if not is_within(cwd, workspace):
            cwd = workspace
        container = runtime.name in ("docker", "podman")
        self._counter += 1
        name = f"chebubryator3000-{(ctx.run_id or 'manual')[-12:]}-{self._counter}" if container else ""
        return ExecSpec(
            request.command,
            runtime.profile(self._profile(request.profile)),  # shell такой, какой есть в рантайме (в WSL — bash)
            workspace,
            cwd,
            request.isolation or self.config.isolation,
            request.network or self.config.network,
            {"CHEBUBRYATOR3000_RUN_ID": ctx.run_id or "", "CHEBUBRYATOR3000_STEP": request.step or "", **request.env},
            self.config.cpus,
            self.config.memory,
            self.config.pids_limit,
            name,
            ctx.run_id,
            dict(secrets or {}),
            request.tty,
        )

    async def execute(self, request: ExecRequest, ctx: ToolContext, *, secrets: dict[str, str] | None = None, phase: str = "agent") -> Outcome:
        """Foreground-команда: таймаут, лимит вывода, журнал, изменённые файлы, сохранение ``cd``."""
        runtime, _detail = await self.resolve()
        profile = self._profile(request.profile)
        try:
            spec = self._spec(request, ctx, runtime, secrets=secrets)
            argv, host_cwd, host_env = runtime.build(spec)
        except ValueError as exc:
            return Outcome(False, None, "", f"{exc}", 0, runtime=runtime.name)
        timeout = min(request.timeout_s or self.config.timeout_default_s, self.config.timeout_max_s)
        started_at, started = now(), time.monotonic()
        before = _scan(ctx.root) if self.db is not None and phase == "agent" else None
        process = await self._spawn(argv, host_cwd, host_env, runtime)
        if process is None:
            return Outcome(False, None, "", f"Не удалось запустить рантайм {runtime.name}", _ms(started), runtime=runtime.name)
        key = ctx.run_id or "manual"
        self._inflight.setdefault(key, set()).add(process)
        timed_out = False
        try:
            out_bytes, err_bytes = await asyncio.wait_for(process.communicate(), timeout)
        except asyncio.TimeoutError:
            timed_out = True
            await runtime.kill(spec, process)
            await _reap(process)
            out_bytes, err_bytes = b"", b""
        finally:
            self._inflight.get(key, set()).discard(process)
        duration_ms = _ms(started)
        stdout, stderr, marker = split_marker(_decode(out_bytes), _decode(err_bytes))
        stderr = runtime.clean_stderr(stderr)
        if secrets:
            stdout, stderr = _scrub(stdout, secrets), _scrub(stderr, secrets)
        stdout, stderr = _cap(stdout, self.config.output_max_chars), _cap(stderr, self.config.output_max_chars)
        if timed_out:
            stderr += f"\n[превышено время исполнения {timeout:.0f} с — процесс погашен]"
        exit_code = None if timed_out else process.returncode
        new_cwd = _host_cwd(ctx.root, marker, runtime)
        if not timed_out and exit_code == 0 and phase == "agent" and new_cwd is not None and ctx.session_id:
            self.session_cwd[ctx.session_id] = new_cwd
        changed = _diff(before, _scan(ctx.root)) if before is not None else []
        output_ref = self._save_output(ctx.run_id, stdout, stderr)
        self._journal(
            run_id=ctx.run_id,
            task_id=ctx.task_id,
            command=request.command,
            profile=profile,
            cwd=spec.cwd,
            exit_code=exit_code,
            changed=changed,
            started_at=started_at,
            duration_ms=duration_ms,
            output_ref=output_ref,
            sandbox={**runtime.detail(), "isolation": spec.isolation, "network": spec.network, "level": self.config.level, "phase": phase, "secrets": bool(secrets)},
        )
        self.executions += 1
        return Outcome(exit_code == 0 and not timed_out, exit_code, stdout, stderr, duration_ms, timed_out, new_cwd, runtime.name, changed, output_ref)

    async def _spawn(self, argv: list[str], host_cwd: Path | None, host_env: dict[str, str], runtime: Runtime) -> asyncio.subprocess.Process | None:
        fds = runtime.fds()  # например, файл seccomp-фильтра для bubblewrap (FR-SBX-010); в Windows дескрипторы не передаются
        try:
            return await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(host_cwd) if host_cwd else None,
                env=host_env or None,
                **({"pass_fds": fds} if fds else {}),
            )
        except (OSError, ValueError) as exc:
            log.warning("Не удалось запустить рантайм", runtime=runtime.name, error=str(exc))
            return None
        finally:
            runtime.release()

    async def run_command(self, command: str, ctx: ToolContext, *, step: str | None = None, timeout_s: float | None = 60.0) -> Outcome:
        """Служебная команда ядра (линт, blueprint): тот же путь и тот же журнал."""
        return await self.execute(self.request(command, step=step, label=step or "", timeout_s=timeout_s), ctx)

    async def run_setup(self, command: str, ctx: ToolContext, *, secrets: dict[str, str] | None = None, profile: str = "auto") -> Outcome:
        """Фаза настройки (M2, FR-SBX-004): команда с секретами — только с одобрения человека; секреты не журналируются."""
        self._audit("sandbox.setup_phase", ctx, {"command": command[:500], "secret_keys": sorted(secrets or {}), "phase": "setup"})
        return await self.execute(self.request(command, profile=profile, step="setup", label="setup"), ctx, secrets=secrets, phase="setup")

    async def run_host(self, request: ExecRequest, ctx: ToolContext) -> Outcome:
        """Хост-брокер: исполнение на хосте после одобрения владельца; каждое выполнение — в аудит."""
        if not self.config.host_tools:
            raise SandboxUnavailable("Хост-брокер выключен в конфигурации")
        self._audit("host.execute", ctx, {"command": request.command[:500], "label": request.label})
        runtime = LocalRuntime(kind="host")
        profile = self._profile(request.profile)
        spec = ExecSpec(request.command, profile, ctx.root, request.cwd or ctx.cwd, "full", "none", {}, self.config.cpus, self.config.memory, self.config.pids_limit, "", ctx.run_id)
        argv, host_cwd, host_env = runtime.build(spec)
        started = time.monotonic()
        process = await self._spawn(argv, host_cwd, host_env, runtime)
        if process is None:
            return Outcome(False, None, "", "Не удалось запустить команду на хосте", _ms(started), runtime=runtime.name)
        key = ctx.run_id or "manual"
        self._inflight.setdefault(key, set()).add(process)
        timed_out = False
        timeout = min(request.timeout_s or self.config.timeout_default_s, self.config.timeout_max_s)
        try:
            out_bytes, err_bytes = await asyncio.wait_for(process.communicate(), timeout)
        except asyncio.TimeoutError:
            timed_out = True
            process.kill()
            await _reap(process)
            out_bytes, err_bytes = b"", b""
        finally:
            self._inflight.get(key, set()).discard(process)
        stdout, stderr, _marker = split_marker(_decode(out_bytes), _decode(err_bytes))
        exit_code = None if timed_out else process.returncode
        self._journal(
            run_id=ctx.run_id,
            task_id=ctx.task_id,
            command=request.command,
            profile=profile,
            cwd=spec.cwd,
            exit_code=exit_code,
            changed=[],
            started_at=now(),
            duration_ms=_ms(started),
            output_ref=None,
            sandbox={"runtime": runtime.name, "isolated": False, "host": True, "phase": "host"},
        )
        return Outcome(exit_code == 0 and not timed_out, exit_code, stdout, stderr, _ms(started), timed_out, None, runtime.name)

    # --- фоновые задания ----------------------------------------------------------------------------------------
    async def start_job(self, request: ExecRequest, ctx: ToolContext) -> Job:
        """Фоновая команда: вывод — в файл артефактов хода, завершение — наблюдателем; отмена — по ходу."""
        runtime, _detail = await self.resolve()
        profile = self._profile(request.profile)
        try:
            spec = self._spec(request, ctx, runtime)
            argv, host_cwd, host_env = runtime.build(spec)
        except ValueError as exc:
            raise SandboxUnavailable(str(exc)) from exc
        log_path = self._artifact(ctx.run_id, f"job_{new_id('job')[-8:]}.log")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(log_path, "ab")
        loop = asyncio.get_running_loop()
        job = Job(new_id("job"), request.command, ctx.run_id, ctx.task_id, ctx.session_id, now(), runtime.name, log_path=log_path, done=loop.create_future())
        fds = runtime.fds()
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE if request.tty else asyncio.subprocess.DEVNULL,
                stdout=handle,
                stderr=handle,
                cwd=str(host_cwd) if host_cwd else None,
                env=host_env or None,
                **({"pass_fds": fds} if fds else {}),
            )
        except (OSError, ValueError) as exc:
            handle.close()
            raise SandboxUnavailable(f"Не удалось запустить фоновую команду: {exc}") from exc
        finally:
            runtime.release()
        job.process, job.handle = process, handle
        if request.tty:
            job.tty, job.input, job.profile = runtime.terminal(), process.stdin, profile
        self.jobs[job.id] = job
        self._inflight.setdefault(ctx.run_id or "manual", set()).add(process)
        loop.create_task(self._watch(job, spec, runtime, profile))
        return job

    async def _watch(self, job: Job, spec: ExecSpec, runtime: Runtime, profile: str) -> None:
        process = job.process
        assert process is not None
        try:
            await asyncio.wait_for(process.wait(), self.config.timeout_max_s)
        except asyncio.TimeoutError:
            await runtime.kill(spec, process)
        except Exception:  # noqa: BLE001 - сбой наблюдателя не должен терять задание
            pass
        job.handle.close()
        _close_input(job)
        job.exit_code, job.ended_at = process.returncode, now()
        self._inflight.get(job.run_id or "manual", set()).discard(process)
        self._journal(
            run_id=job.run_id,
            task_id=job.task_id,
            command=job.command,
            profile=profile,
            cwd=spec.cwd,
            exit_code=job.exit_code,
            changed=[],
            started_at=job.started_at,
            duration_ms=int((job.ended_at - job.started_at) * 1000),
            output_ref=str(job.log_path) if job.log_path else None,
            sandbox={**runtime.detail(), "isolation": spec.isolation, "network": spec.network, "level": self.config.level, "background": True},
        )
        if job.done is not None and not job.done.done():
            job.done.set_result(None)

    async def output_tool(self, job_id: str, ctx: ToolContext, *, wait_s: float = 0.0, cursor: int = 0) -> ToolResult:
        job = self.jobs.get(job_id)
        if job is None:
            return ToolResult.failure(f"Фоновая команда {job_id} не найдена", next_step="Проверьте job_id из shell с background=true", code="tool.unknown-job")
        waited = 0.0
        if job.running and job.done is not None and wait_s > 0:
            try:
                await asyncio.wait_for(asyncio.shield(job.done), wait_s)
            except asyncio.TimeoutError:
                pass
            waited = wait_s
        tail, position = _since(job.log_path, max(0, cursor), JOB_OUTPUT_CHARS)
        status = "running" if job.running else "finished"
        code = "—" if job.running else str(job.exit_code)
        head = f"[{status}; job_id={job_id}; код выхода: {code}]"
        if job.running and not tail.strip():
            head += "\nВывода пока нет." if not cursor else "\nНового вывода нет."
        error = None if job.running or job.exit_code == 0 else {"code": "shell.nonzero", "message": f"Команда завершилась с кодом {job.exit_code}", "next_step": None}
        return ToolResult(
            ok=job.running or job.exit_code == 0,
            output=(head + "\n" + tail).strip(),
            stdout=tail,
            exit_code=job.exit_code,
            error=error,
            data={"job_id": job_id, "status": status, "exit_code": job.exit_code, "waited_s": waited, "cursor": position},
        )

    async def input_tool(self, job_id: str, text: str, ctx: ToolContext, *, eof: bool = False) -> ToolResult:
        """Дозапись ввода в интерактивную команду своей сессии (FR-CORE-027). Ввод journal-ится как команда: им делают то же,
        что и shell-командой."""
        job = self.jobs.get(job_id)
        if job is None:
            return ToolResult.failure(f"Интерактивная команда {job_id} не найдена", next_step="Проверьте job_id из shell с tty=true", code="tool.unknown-job")
        if job.session_id != ctx.session_id:
            return ToolResult.failure(f"Команда {job_id} принадлежит другой сессии", code="tool.foreign-job")
        if not job.running:
            return ToolResult.failure(f"Команда {job_id} уже завершилась", next_step="Чтобы продолжить, запустите новую сессию с tty=true", code="tool.finished-job")
        if job.input is None:
            return ToolResult.failure(f"Команда {job_id} запущена без интерактивной сессии", next_step="Запустите команду с tty=true", code="tool.not-interactive")
        try:
            if text:
                job.input.write(text.encode("utf-8"))
                await job.input.drain()
            if eof:
                job.input.close()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return ToolResult.failure(f"Команда {job_id} закрыла ввод или завершилась", next_step="Прочитайте вывод shell_output", code="tool.input-closed")
        self._journal(
            run_id=ctx.run_id,
            task_id=ctx.task_id,
            command=text or "<eof>",
            profile=job.profile,
            cwd=ctx.root,
            exit_code=None,
            changed=[],
            started_at=now(),
            duration_ms=0,
            output_ref=None,
            sandbox={"runtime": job.runtime, "background": True, "input_for": job.id, "eof": eof},
        )
        done = "Ввод отправлен и закрыт" if eof else ("Ввод закрыт" if not text else "Ввод отправлен")
        return ToolResult.success(done, data={"job_id": job.id, "sent": len(text), "eof": eof})

    def cancel_run(self, run_id: str, *, actor: Actor | None = None) -> int:
        """Отмена хода: погасить его foreground- и фоновые команды; висящих процессов не остаётся (FR-CORE-009)."""
        count = 0
        killed: set[asyncio.subprocess.Process] = set()
        for process in list(self._inflight.get(run_id, set())):
            if process not in killed:
                killed.add(process)
                count += _kill(process)
        for job in self.jobs.values():
            if job.run_id != run_id or not job.running:
                continue
            if job.process is not None and job.process not in killed:
                killed.add(job.process)
                count += _kill(job.process)
            job.ended_at, job.exit_code = now(), -1
            if job.handle is not None and not job.handle.closed:
                job.handle.close()
            _close_input(job)
            if job.done is not None and not job.done.done():
                job.done.set_result(None)
            if job.process is None:
                count += 1
        return count

    async def shutdown(self) -> int:
        """Остановить всё исполняющееся (завершение ядра)."""
        total = 0
        for run_id in list(self._inflight):
            total += self.cancel_run(run_id)
        cached = self._cache[1][0] if self._cache is not None and self._cache[1] is not None else None
        if self._probing is not None and not self._probing.done():
            self._probing.cancel()  # проверка рантайма уже никому не ответит
        for runtime in (self._forced, cached):
            if runtime is not None:
                runtime.close()  # временные файлы рантайма (фильтры seccomp в WSL)
        return total

    def history(self, *, task_id: str | None = None, run_id: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        """Журнал исполнения по задаче или ходу (FR-SBX-007)."""
        if self.db is None:
            return []
        clauses, params = [], []
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if run_id:
            clauses.append("run_id = ?")
            params.append(run_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.query(f"SELECT * FROM exec_log{where} ORDER BY started_at, rowid LIMIT ?", [*params, limit])
        return [
            {
                "id": r["id"],
                "run_id": r["run_id"],
                "task_id": r["task_id"],
                "command": r["command"],
                "profile": r["profile"],
                "sandbox": json.loads(r["sandbox"] or "{}"),
                "cwd": r["cwd"],
                "exit_code": r["exit_code"],
                "changed_files": json.loads(r["changed_files"] or "[]"),
                "started_at": r["started_at"],
                "duration_ms": r["duration_ms"],
                "output_ref": r["output_ref"],
            }
            for r in rows
        ]

    # --- образ и диагностика ------------------------------------------------------------------------------------
    def build_image(self, *, on_line: Callable[[str], None] | None = None, context: Path | None = None) -> tuple[bool, str]:
        """Собрать образ песочницы (``docker/sandbox.Dockerfile``): «chebubryator3000 sandbox build»."""
        directory = context or Path(__file__).resolve().parents[3] / "docker"
        if not (directory / "sandbox.Dockerfile").exists():
            return False, f"{directory / 'sandbox.Dockerfile'} не найден"
        binary = "docker" if shutil.which("docker") else ("podman" if shutil.which("podman") else "")
        if not binary:
            return False, "docker и podman не найдены в PATH"
        proc = subprocess.Popen([binary, "build", "-f", str(directory / "sandbox.Dockerfile"), "-t", self.config.image, str(directory)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").rstrip()
            if on_line is not None:
                on_line(line)
        proc.wait()
        self._cache = None
        if proc.returncode == 0:
            return True, f"Образ {self.config.image} собран ({binary})"
        return False, f"Сборка образа завершилась с кодом {proc.returncode}"

    async def shell_argv(self, ctx: ToolContext | None = None, *, profile: str | None = None) -> list[str]:
        """Аргументы интерактивного shell внутри песочницы с теми же монтированиями: «chebubryator3000 sandbox shell»."""
        runtime, _detail = await self.resolve()
        chosen = runtime.profile(profile or self._profile("auto"))
        root = ctx.root if ctx else Path.cwd()
        spec = ExecSpec("true", chosen, root, ctx.cwd if ctx else None, self.config.isolation, self.config.network, {}, self.config.cpus, self.config.memory, self.config.pids_limit, "", None)
        argv, _cwd, _env = runtime.build(spec)
        argv = argv[: len(argv) - (5 if chosen == "pwsh" else 2)]  # снять обёртку команды — оставить вызов shell
        argv = [a for a in argv if a != "-NonInteractive"]
        if "-i" in argv:
            argv[argv.index("-i")] = "-it"
        return argv

    # --- внутреннее ---------------------------------------------------------------------------------------------
    def _tool_result(self, outcome: Outcome) -> ToolResult:
        error = None
        if not outcome.ok:
            if outcome.timed_out:
                error = {"code": "shell.timeout", "message": "Превышено время исполнения", "next_step": "Уменьшите объём работы, увеличьте timeout или запустите в фоне (background=true)"}
            else:
                error = {"code": "shell.nonzero", "message": f"Команда завершилась с кодом {outcome.exit_code}" if outcome.exit_code is not None else "Команда не запущена", "next_step": None}
        return ToolResult(
            ok=outcome.ok,
            output=_compose(outcome),
            stdout=outcome.stdout,
            stderr=outcome.stderr,
            exit_code=outcome.exit_code,
            duration_ms=outcome.duration_ms,
            error=error,
            data={
                "runtime": outcome.runtime,
                "changed_files": outcome.changed_files[:50],
                "cwd": str(outcome.cwd) if outcome.cwd else None,
                "output_ref": outcome.output_ref,
            },
        )

    def _journal(self, *, run_id: str | None, task_id: str | None, command: str, profile: str, cwd: Path, exit_code: int | None, changed: list[str], started_at: float, duration_ms: int, output_ref: str | None, sandbox: dict[str, Any]) -> None:
        if self.db is None:
            return
        self.db.execute(
            "INSERT INTO exec_log (id, run_id, task_id, command, profile, sandbox, cwd, exit_code, changed_files, started_at, duration_ms, output_ref)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (new_id("exec"), run_id, task_id, command, profile, json.dumps(sandbox, ensure_ascii=False), str(cwd), exit_code, json.dumps(changed[:200], ensure_ascii=False), started_at, duration_ms, output_ref),
        )

    def _audit(self, action: str, ctx: ToolContext, detail: dict[str, Any]) -> None:
        if self.audit is None:
            return
        self.audit.record(action, actor=ctx.actor, object=ctx.run_id or "", detail=detail, trace_id=ctx.trace_id)

    def _artifact(self, run_id: str | None, name: str) -> Path:
        base = self.home.artifacts_dir if self.home else Path.home() / ".chebubryator3000" / "artifacts"
        return base / (run_id or "manual") / name

    def _save_output(self, run_id: str | None, stdout: str, stderr: str) -> str | None:
        if len(stdout) + len(stderr) <= SAVE_THRESHOLD or self.home is None:
            return None
        self._counter += 1
        path = self._artifact(run_id, f"exec_{self._counter:04d}.log")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_compose_text(stdout, stderr), encoding="utf-8")
        except OSError as exc:
            log.warning("Не удалось сохранить вывод команды", error=str(exc))
            return None
        return str(path)


# --- вспомогательные функции --------------------------------------------------------------------------------------


def _compose_text(stdout: str, stderr: str) -> str:
    text = stdout
    if stderr.strip():
        text += ("\n" if text and not text.endswith("\n") else "") + "[stderr]\n" + stderr.rstrip("\n")
    return text


def _compose(outcome: Outcome) -> str:
    text = _compose_text(outcome.stdout, outcome.stderr)
    if outcome.timed_out:
        text += "\n[превышено время исполнения — процесс погашен]"
    return text


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n")


def _cap(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head, tail = int(limit * 0.75), int(limit * 0.25)
    return text[:head] + f"\n… [вывод обрезан: {len(text)} символов] …\n" + text[-tail:]


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _scrub(text: str, secrets: dict[str, str]) -> str:
    for value in secrets.values():
        if value and len(value) >= 4:
            text = text.replace(value, "***")
    return redact(text)


def _since(path: Path | None, start: int, limit: int) -> tuple[str, int]:
    """Вывод с позиции ``start`` (байты файла) и позиция его конца (FR-CORE-027). Неполный символ на границах не теряется:
    в начале окна его пропускают, в конце — оставляют следующему чтению."""
    if path is None or not path.exists():
        return "", 0
    try:
        data = path.read_bytes()
    except OSError:
        return "", start
    if len(data) <= start:
        return "", len(data)
    if len(data) - start > limit:
        start = len(data) - limit
        while data[start] & 0xC0 == 0x80:
            start += 1
    chunk = data[start:]
    end = len(data)
    try:
        text = chunk.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.end == len(chunk):
            end = start + exc.start
        text = chunk[: end - start].decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n"), end


def _close_input(job: Job) -> None:
    if job.input is not None:
        job.input.close()
        job.input = None


def _scan(root: Path) -> dict[str, tuple[int, int]]:
    """Снимок рабочих файлов: путь → (mtime, размер); без ``.git``, окружений и кэшей (FR-SBX-007)."""
    out: dict[str, tuple[int, int]] = {}
    if not root.exists():
        return out
    for dirpath, dirnames, filenames in os_walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                stat = path.stat()
            except OSError:
                continue
            try:
                key = path.relative_to(root).as_posix()
            except ValueError:
                continue
            out[key] = (stat.st_mtime_ns, stat.st_size)
            if len(out) >= SCAN_LIMIT:
                return out
    return out


def os_walk(root: Path) -> Any:
    import os

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        yield dirpath, dirnames, filenames


def _diff(before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> list[str]:
    return sorted(key for key in set(before) | set(after) if before.get(key) != after.get(key))


def _host_cwd(workspace: Path, marker: str | None, runtime: Runtime | None = None) -> Path | None:
    """Каталог после команды → путь хоста; вне рабочей области не сохраняется."""
    if not marker:
        return None
    if runtime is not None:
        marker = runtime.to_host(marker)
    if marker == CONTAINER_WORKDIR or marker.startswith(CONTAINER_WORKDIR + "/"):
        candidate = workspace / marker[len(CONTAINER_WORKDIR) :].lstrip("/")
    else:
        candidate = Path(marker)
    return candidate if is_within(candidate, workspace) else None


def _kill(process: asyncio.subprocess.Process) -> int:
    if process.returncode is not None:
        return 0
    try:
        process.kill()
    except ProcessLookupError:
        return 0
    return 1


async def _reap(process: asyncio.subprocess.Process) -> None:
    """Дождаться погибшего процесса и закрыть его каналы — не оставлять висящих дескрипторов (FR-CORE-009)."""
    try:
        await asyncio.wait_for(process.wait(), 5.0)
    except asyncio.TimeoutError:
        pass
    except Exception:  # noqa: BLE001 - процесс уже убран
        pass
    for stream in (process.stdout, process.stderr):
        transport = getattr(stream, "_transport", None)
        if transport is not None and not transport.is_closing():
            transport.close()


__all__ = ["ExecRequest", "Job", "Outcome", "SandboxService", "SYSTEM_ACTOR"]
