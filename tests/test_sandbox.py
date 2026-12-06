"""Песочница: fail-closed, профили изоляции, гигиена окружения, таймауты, фоновые и интерактивные команды, журнал, хост-брокер (FR-SBX, FR-CORE-027)."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import struct
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from chebubryator3000.core.config import SandboxConfig
from chebubryator3000.core.errors import SandboxUnavailable
from chebubryator3000.core.events import Actor, EventBus, EventLog
from chebubryator3000.core.sandbox import LocalRuntime, SandboxService
from chebubryator3000.core.sandbox.service import PROBING, _host_cwd, _since
from chebubryator3000.core.sandbox.runtimes import (
    AUDIT_ARCH_X86_64,
    AUDIT_ARCH_X8632,
    BLOCKED_SYSCALLS_X86_64,
    CLONE_NEW_FLAGS,
    CONTAINER_WORKDIR,
    SECCOMP_EPERM,
    SECCOMP_ENOSYS,
    SECCOMP_RET_ALLOW,
    BubblewrapRuntime,
    ExecSpec,
    ContainerRuntime,
    WslRuntime,
    default_profile,
    sandbox_env,
    seccomp_filter,
    shell_binary,
    split_marker,
    wrap_command,
)
from chebubryator3000.core.storage import open_database
from chebubryator3000.core.telemetry.audit import AuditLog
from chebubryator3000.core.tools.base import ToolContext
from tests.support import async_test

AGENT = Actor("agent", "pr_agent", "Агент")
HAS_BASH = shell_binary("bash") is not None  # настоящий bash: на Windows bash.exe из System32 — это WSL без дистрибутива
needs_bash = pytest.mark.skipif(not HAS_BASH, reason="нужен bash для локального рантайма")


def mk_ctx(workdir: Path, **extra: Any) -> ToolContext:
    base: dict[str, Any] = {"run_id": "run_sandbox", "session_id": "ses_sandbox", "task_id": "tsk_sandbox", "cwd": workdir, "actor": AGENT, "workspace_root": workdir}
    base.update(extra)
    return ToolContext(**base)


def build(isolated_home, **config: Any) -> tuple[SandboxService, AuditLog]:
    db = open_database(isolated_home.root / "chebubryator3000.db")
    audit = AuditLog(db)
    service = SandboxService(SandboxConfig(**config), db=db, home=isolated_home, audit=audit, runtime=LocalRuntime())
    return service, audit


# --- fail-closed (FR-SBX-001, FR-SBX-006, I-02) -----------------------------------------------------------------


@async_test
async def test_without_runtime_sandbox_refuses_closed(isolated_home, workdir):
    service = SandboxService(SandboxConfig(runtime="__none__"), home=isolated_home)
    result = await service.run_tool(service.request("ls"), mk_ctx(workdir))
    assert not result.ok and result.error["code"] == "sandbox.unavailable" and "fail-closed" in result.error["message"]
    status = await service.status()
    assert status["available"] is False and status["reasons"]
    assert (await service.policy_state())["sandbox_available"] is False
    with pytest.raises(SandboxUnavailable):
        await service.execute(service.request("ls"), mk_ctx(workdir))
    assert service.history() == []  # отказ не исполняет и не журналирует команду


@async_test
async def test_level_none_requires_owner_flag_and_is_audited(isolated_home, workdir):
    closed, _ = build(isolated_home, level="none", allow_unsandboxed=False)
    assert (await closed.run_tool(closed.request("echo hi"), mk_ctx(workdir))).error["code"] == "sandbox.unavailable"
    service, audit = build(isolated_home, level="none", allow_unsandboxed=True)
    result = await service.run_tool(service.request("echo hi", profile="bash"), mk_ctx(workdir))
    assert result.ok and result.data["runtime"] == "local-host"
    assert (await service.status())["isolated"] is False
    assert [a["action"] for a in audit.find(limit=10)] == ["sandbox.disabled"]  # каждое применение — в аудит
    vm, _ = build(isolated_home, level="vm")
    assert (await vm.run_tool(vm.request("ls"), mk_ctx(workdir))).error["code"] == "sandbox.unavailable"


# --- исполнение (FR-SBX-002, FR-SBX-004, FR-SBX-005, FR-CORE-019) ----------------------------------------------


@needs_bash
@async_test
async def test_foreground_command_contract_journal_and_cwd(isolated_home, workdir):
    """Контракт foreground-команды профиля shell (FR-SBX-008) и журнал исполнения: команда, код выхода, изменённые файлы — с привязкой к ходу и задаче (FR-SBX-007)."""
    service, _ = build(isolated_home)
    (workdir / "sub").mkdir()
    hello = await service.run_tool(service.request("echo hello", profile="bash"), mk_ctx(workdir))
    assert hello.ok and hello.stdout == "hello\n" and hello.stderr == "" and hello.exit_code == 0 and "__CHEBUBRYATOR3000_CWD__" not in hello.output
    failing = await service.run_tool(service.request("echo before; exit 3", profile="bash"), mk_ctx(workdir))
    assert not failing.ok and failing.exit_code == 3 and failing.error["code"] == "shell.nonzero"
    assert "before" in failing.to_model()  # вывод команды сохраняется и при ошибке
    written = await service.run_tool(service.request("echo data > out.txt", profile="bash"), mk_ctx(workdir))
    assert written.ok and (workdir / "out.txt").exists() and written.data["changed_files"] == ["out.txt"]
    history = service.history(task_id="tsk_sandbox")
    assert [h["exit_code"] for h in history] == [0, 3, 0] and [h["changed_files"] for h in history] == [[], [], ["out.txt"]]
    assert all(h["run_id"] == "run_sandbox" and h["profile"] == "bash" for h in history)
    await service.run_tool(service.request("cd sub", profile="bash"), mk_ctx(workdir))
    assert service.cwd_for("ses_sandbox", workdir) == (workdir / "sub").resolve()
    await service.run_tool(service.request("cd no-such-dir", profile="bash"), mk_ctx(workdir))  # неуспешный cd не сохраняется
    assert service.cwd_for("ses_sandbox", workdir) == (workdir / "sub").resolve()
    where = await service.run_tool(service.request("pwd", profile="bash"), mk_ctx(workdir))
    assert where.ok and where.stdout.strip().replace("\\", "/").rstrip("/").endswith("/sub") and where.data["cwd"].endswith("sub")


@needs_bash
@async_test
async def test_timeout_cancels_command(isolated_home, workdir):
    service, _ = build(isolated_home, timeout_max_s=2.0)
    timed_out = await service.run_tool(service.request("echo start; sleep 30", profile="bash", timeout_s=1), mk_ctx(workdir))
    assert not timed_out.ok and timed_out.error["code"] == "shell.timeout" and timed_out.duration_ms < 10_000
    assert "погашен" in timed_out.stderr and timed_out.error["next_step"]
    again = await service.run_tool(service.request("echo alive", profile="bash"), mk_ctx(workdir))
    assert again.ok and again.stdout == "alive\n"  # служба продолжает работать после таймаута


@needs_bash
@async_test
async def test_background_job_output_and_cancel(isolated_home, workdir):
    service, _ = build(isolated_home)
    started = await service.run_tool(service.request("echo start; sleep 2; echo done", profile="bash", background=True), mk_ctx(workdir))
    assert started.ok and started.data["status"] == "running"
    job_id = started.data["job_id"]
    early = await service.output_tool(job_id, mk_ctx(workdir))
    assert early.ok and early.data["status"] in ("running", "finished")
    finished = await service.output_tool(job_id, mk_ctx(workdir), wait_s=10)
    assert finished.ok and finished.data["status"] == "finished" and finished.data["exit_code"] == 0
    assert "done" in finished.stdout and "start" in finished.stdout
    assert [h["sandbox"]["background"] for h in service.history(run_id="run_sandbox")] == [True]
    assert (await service.output_tool("job_missing", mk_ctx(workdir))).error["code"] == "tool.unknown-job"
    hanging = await service.run_tool(service.request("sleep 30", profile="bash", background=True), mk_ctx(workdir))
    assert service.cancel_run("run_sandbox") == 1
    gone = await service.output_tool(hanging.data["job_id"], mk_ctx(workdir))
    assert gone.data["status"] == "finished" and gone.data["exit_code"] == -1


async def read_until(service: SandboxService, job_id: str, ctx: ToolContext, cursor: int, needle: str) -> tuple[str, int]:
    """Читать вывод частями, пока не встретится ``needle``; вернуть прочитанное и курсор."""
    text, deadline = "", time.monotonic() + 10
    while time.monotonic() < deadline:
        part = await service.output_tool(job_id, ctx, wait_s=0.2, cursor=cursor)
        text += part.stdout
        cursor = part.data["cursor"]
        if needle in text:
            return text, cursor
    raise AssertionError(f"«{needle}» не появилось в выводе; прочитано: {text!r}")


@needs_bash
@async_test
async def test_interactive_session_takes_input_and_reads_output_in_parts(isolated_home, workdir):
    """Интерактивная команда (FR-CORE-027): запускается с открытым вводом, строки дозаписываются и попадают в журнал
    исполнения, вывод читается частями — от курсора прошлого чтения, без повторов; eof завершает программу. Ввод в чужую
    сессию, в закончившуюся и в обычную фоновую команду отклоняется."""
    service, _ = build(isolated_home)
    ctx = mk_ctx(workdir)
    program = 'read name; echo "privet $name"; read second; echo "second=$second"'
    started = await service.run_tool(service.request(program, profile="bash", tty=True), ctx)
    job_id = started.data["job_id"]
    assert started.ok and started.data["tty"] is LocalRuntime().terminal() and "интерактивная сессия запущена" in started.output.lower()
    first = await service.output_tool(job_id, ctx)
    assert first.data["status"] == "running"
    assert (await service.input_tool(job_id, "мир\n", ctx)).data == {"job_id": job_id, "sent": 4, "eof": False}
    text, cursor = await read_until(service, job_id, ctx, first.data["cursor"], "privet мир")
    assert text.count("privet мир") == 1
    assert (await service.input_tool(job_id, "", ctx, eof=True)).data["eof"] is True
    final = await service.output_tool(job_id, ctx, wait_s=10, cursor=cursor)
    assert final.data["status"] == "finished" and final.data["exit_code"] == 0 and "second=" in final.stdout and "privet" not in final.stdout
    assert (await service.input_tool(job_id, "ещё раз\n", ctx)).error["code"] == "tool.finished-job"
    fed = [row for row in service.history(run_id="run_sandbox") if row["sandbox"].get("input_for")]
    assert [row["command"] for row in fed] == ["мир\n", "<eof>"] and fed[0]["profile"] == "bash" and fed[0]["exit_code"] is None
    foreign = await service.run_tool(service.request("sleep 20", profile="bash", tty=True), ctx)
    stranger = await service.input_tool(foreign.data["job_id"], "x\n", mk_ctx(workdir, session_id="ses_other"))
    assert stranger.error["code"] == "tool.foreign-job"
    plain = (await service.run_tool(service.request("sleep 20", profile="bash", background=True), ctx)).data["job_id"]
    assert (await service.input_tool(plain, "x\n", ctx)).error["code"] == "tool.not-interactive"
    assert (await service.input_tool("job_missing", "x\n", ctx)).error["code"] == "tool.unknown-job"
    assert service.cancel_run("run_sandbox") == 2
    await service.shutdown()


def test_output_is_read_in_whole_characters_from_the_cursor(tmp_path: Path):
    """Чтение частями не рвёт символ: недописанный на конце байт ждёт следующего чтения, окно в конце вывода начинается
    с целого символа (FR-CORE-027)."""
    log = tmp_path / "job.log"
    log.write_bytes("привет".encode("utf-8") + b"\xd0")
    assert _since(log, 0, 100) == ("привет", 12) and _since(log, 12, 100) == ("", 12)
    log.write_bytes("привет мир".encode("utf-8"))
    assert _since(log, 12, 100) == (" мир", 19) and _since(log, 0, 5) == ("ир", 19) and _since(log, 0, 100) == ("привет мир", 19)
    assert _since(tmp_path / "no.log", 0, 100) == ("", 0)


def test_interactive_sessions_get_a_terminal_where_the_runtime_has_one(tmp_path: Path):
    """Терминал для интерактивной сессии (FR-CORE-027): контейнер — ``-it``, bubblewrap и WSL — ``script`` внутри той же
    изоляции; локальный рантайм Windows терминала не даёт — ввод идёт каналом."""
    workspace = tmp_path.resolve()
    spec = ExecSpec("python3 -i", "bash", workspace, None, "workspace-write", "none", {}, 2.0, "2g", 256, "n", None, {}, True)
    container, _, _ = ContainerRuntime("docker", "img").build(spec)
    assert "-it" in container and container[-3:] == ["bash", "-c", wrap_command("python3 -i", "bash", marker=False)] and ContainerRuntime("docker", "img").terminal()
    quoted = shlex.join(["bash", "-c", wrap_command("python3 -i", "bash", marker=False)])  # интерактивной сессии строка каталога не нужна
    bwrap = BubblewrapRuntime()
    argv, _, _ = bwrap.build(spec)
    assert argv[-4:] == ["script", "-qefc", quoted, "/dev/null"] and "--unshare-all" in argv and bwrap.terminal()
    bwrap.release()
    wsl_runtime = WslRuntime(distro="Ubuntu")
    wsl, _, _ = wsl_runtime.build(spec)
    filter_file = Path(wsl_runtime._filters[-1].name)  # файл фильтра — поименованный: оболочке дистрибутива он нужен по пути
    assert filter_file.is_file()  # (содержимое проверяет сценарий запуска в дистрибутиве)
    wsl_runtime.close()
    assert not filter_file.exists()  # завершение работы убирает файл с диска
    parts = shlex.split(wsl[9].split(" && ", 1)[1])
    assert parts[-4:] == ["script", "-qefc", quoted, "/dev/null"] and "--seccomp" in parts and WslRuntime().terminal()
    local = LocalRuntime()
    launched, _, _ = local.build(spec)
    assert ("script" in launched) == local.terminal() and local.terminal() == (not local.windows and shutil.which("script") is not None)


@needs_bash
@async_test
async def test_environment_hygiene_and_secret_scrubbing(isolated_home, workdir, monkeypatch):
    """Гигиена окружения (FR-SBX-004) и наименьшие привилегии: секреты хоста не попадают в песочницу и не выходят с её выводом (NFR-005)."""
    monkeypatch.setenv("PROVIDER_API_KEY", "sk-live-1234567890")
    monkeypatch.setenv("MY_TOKEN", "ghp_topsecrettoken")
    service, audit = build(isolated_home)
    env = await service.run_tool(service.request("env", profile="bash"), mk_ctx(workdir))
    assert env.ok and "sk-live" not in env.stdout and "ghp_topsecret" not in env.stdout  # FR-SBX-004
    assert "PROVIDER_API_KEY" not in env.stdout and "CHEBUBRYATOR3000_RUN_ID=run_sandbox" in env.stdout
    setup = await service.run_setup('echo "[$SETUP_TOKEN]"', mk_ctx(workdir), secrets={"SETUP_TOKEN": "setup-secret-value-42"}, profile="bash")
    assert setup.ok and setup.stdout == "[***]\n" and "setup-secret-value-42" not in setup.stdout
    assert "setup-secret-value-42" not in str(audit.find(limit=20))  # в аудите — только имена ключей
    assert audit.find(action="sandbox.setup_phase")[0]["detail"]["secret_keys"] == ["SETUP_TOKEN"]
    assert service.history(task_id="tsk_sandbox")[-1]["sandbox"]["secrets"] is True


# --- хост-брокер (ADR-0015) -------------------------------------------------------------------------------------


@needs_bash
@async_test
async def test_host_broker_requires_flag_and_is_audited(isolated_home, workdir):
    closed, _ = build(isolated_home, host_tools=False)
    with pytest.raises(SandboxUnavailable):
        await closed.run_host(closed.request("echo hi", profile="bash"), mk_ctx(workdir))
    service, audit = build(isolated_home, host_tools=True)
    outcome = await service.run_host(service.request("echo on-host", profile="bash"), mk_ctx(workdir))
    assert outcome.ok and outcome.stdout == "on-host\n" and outcome.runtime == "local-host"
    assert [a["action"] for a in audit.find(limit=10)] == ["host.execute"]  # каждое выполнение — в аудит
    assert service.history(run_id="run_sandbox")[-1]["sandbox"]["host"] is True


# --- сборка команды контейнера ----------------------------------------------------------------------------------


def test_container_runtime_builds_isolated_command(tmp_path: Path):
    runtime = ContainerRuntime("docker", "chebubryator3000-sandbox:latest")
    workspace = (tmp_path / "proj").resolve()
    workspace.mkdir()
    spec = ExecSpec("ls -la", "bash", workspace, workspace / "src", "workspace-write", "none", {"CHEBUBRYATOR3000_RUN_ID": "run_1"}, 2.0, "2g", 256, "chebubryator3000-run_1-1", "run_1")
    argv, cwd, env = runtime.build(spec)
    text = " ".join(argv)
    assert argv[:3] == ["docker", "run", "--rm"] and cwd is None and env == {}
    for flag in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges", "--cpus 2.0", "--memory 2g", "--pids-limit 256", "--name chebubryator3000-run_1-1", "-w /workspace/src"):
        assert flag in text, flag
    assert f"-v {workspace}:/workspace" in text and ":ro" not in text
    assert "PATH=/usr/local/bin" in text and "HOME=/tmp/home" in text and "CHEBUBRYATOR3000_RUN_ID=run_1" in text
    assert argv[-3:] == ["bash", "-c", wrap_command("ls -la", "bash")]
    assert argv[argv.index("chebubryator3000-sandbox:latest") + 1] == "bash"
    readonly, _, _ = runtime.build(ExecSpec("cat x", "pwsh", workspace, None, "read-only", "none", {}, 2.0, "2g", 256, "n", None))
    assert f"-v {workspace}:/workspace:ro" in " ".join(readonly) and readonly[-6] == "pwsh" and "--read-only" in readonly
    assert "-w /workspace" in " ".join(readonly) and "Get-Location" in readonly[-1]
    full, _, _ = runtime.build(ExecSpec("x", "zsh", workspace, None, "full", "none", {}, 2.0, "2g", 256, "n", None))
    assert "--read-only" not in full and full[-3] == "zsh"
    with pytest.raises(ValueError):  # allowlist без прокси — отказ, а не открытая сеть
        runtime.build(ExecSpec("curl x", "bash", workspace, None, "workspace-write", "allowlist", {}, 2.0, "2g", 256, "n", None))
    proxied = ContainerRuntime("docker", "img", network_name="chebubryator3000-egress", proxy_url="http://egress:3128")
    allow, _, _ = proxied.build(ExecSpec("curl x", "bash", workspace, None, "workspace-write", "allowlist", {}, 2.0, "2g", 256, "n", None))
    assert "--network chebubryator3000-egress" in " ".join(allow) and "HTTPS_PROXY=http://egress:3128" in " ".join(allow)


@async_test
async def test_container_kill_removes_container_by_name(isolated_home, monkeypatch):
    calls: list[tuple[str, ...]] = []

    class Fake(ContainerRuntime):
        async def _run(self, *args: str, timeout: float = 8.0) -> tuple[int | None, str, str]:
            calls.append(args)
            return 0, "", ""

        async def _safe_kill(self, process: Any) -> None:
            calls.append(("kill",))

    runtime = Fake("docker", "img")
    spec = ExecSpec("ls", "bash", Path("/w"), None, "workspace-write", "none", {}, 2.0, "2g", 256, "chebubryator3000-run_x-1", "run_x")
    process = type("P", (), {"returncode": None})()
    await runtime.kill(spec, process)
    assert calls == [("kill",), ("rm", "-f", "chebubryator3000-run_x-1")]


# --- запасной путь Linux: bubblewrap + seccomp и WSL2 (FR-SBX-010) -----------------------------------------------------


def _verdict(program: bytes, *, nr: int, arch: int = AUDIT_ARCH_X86_64, arg0: int = 0) -> int:
    """Исполнить BPF-программу на одном системном вызове: код возврата — действие seccomp."""
    acc, pc = 0, 0
    for _step in range(100):
        code, jt, jf, k = struct.unpack_from("<HBBI", program, pc * 8)
        if code == 0x20:  # загрузить слово seccomp_data: nr (0), arch (4), args[0] (16)
            acc = {0: nr, 4: arch, 16: arg0 & 0xFFFFFFFF}[k]
            pc += 1
        elif code == 0x15:  # если равно — перейти jt, иначе jf
            pc += 1 + (jt if acc == k else jf)
        elif code == 0x54:  # И с маской
            acc &= k
            pc += 1
        elif code == 0x06:  # возврат
            return k
        else:
            raise AssertionError(f"неизвестная инструкция {code:#x}")
    raise AssertionError("фильтр не завершился")


def test_seccomp_filter_blocks_dangerous_calls_on_x86_64():
    """Фильтр для ``bwrap --seccomp``: сырые ``struct sock_filter`` (кратность 8), завершается возвратом; на x86_64 закрыты
    опасные вызовы, ``clone3`` — «нет вызова», ``clone`` с новыми пространствами имён — отказ, обычные вызовы — разрешены."""
    program = seccomp_filter()
    assert len(program) % 8 == 0 and len(program) == 8 * (13 + len(BLOCKED_SYSCALLS_X86_64))
    assert program[-8:] == struct.pack("<HBBI", 0x06, 0, 0, SECCOMP_RET_ALLOW)
    for number in BLOCKED_SYSCALLS_X86_64:
        assert _verdict(program, nr=number) == SECCOMP_EPERM, number
    assert {_verdict(program, nr=number) for number in (165, 321, 272, 101)} == {SECCOMP_EPERM}  # mount, bpf, unshare, ptrace
    assert _verdict(program, nr=435) == SECCOMP_ENOSYS  # clone3: «вызова нет» — библиотеки уходят на clone
    assert _verdict(program, nr=56, arg0=0x10000000) == SECCOMP_EPERM and _verdict(program, nr=56, arg0=CLONE_NEW_FLAGS) == SECCOMP_EPERM
    assert _verdict(program, nr=56, arg0=0x00050F00) == SECCOMP_RET_ALLOW and _verdict(program, nr=56) == SECCOMP_RET_ALLOW  # поток или процесс
    assert {_verdict(program, nr=number) for number in (1, 2, 56, 57, 59, 257, 322)} == {SECCOMP_RET_ALLOW}  # write, open, clone, fork, execve, openat
    assert _verdict(program, nr=165, arch=AUDIT_ARCH_X8632) == SECCOMP_EPERM  # x32 — те же номера с другим старшим битом: отказ
    assert _verdict(program, nr=165, arch=0xC00000B7) == SECCOMP_RET_ALLOW and _verdict(program, nr=56, arch=0xC00000B7, arg0=0x10000000) == SECCOMP_RET_ALLOW  # иная архитектура: таблица номеров другая — фильтр не мешает


def test_bubblewrap_runtime_builds_readonly_root_with_a_seccomp_filter(tmp_path: Path):
    """Linux без контейнера: корень только для чтения, рабочая область — для записи, сеть недоступна, фильтр — унаследованным
    дескриптором; после запуска файл фильтра закрывается."""
    runtime = BubblewrapRuntime()
    workspace = (tmp_path / "proj").resolve()
    workspace.mkdir()
    spec = ExecSpec("ls", "bash", workspace, workspace / "src", "workspace-write", "none", {"A": "1"}, 2.0, "2g", 256, "n", "run_1")
    argv, cwd, env = runtime.build(spec)
    assert cwd is None and env == {}
    assert argv[:7] == ["bwrap", "--die-with-parent", "--new-session", "--unshare-all", "--ro-bind", "/", "/"] and argv[7:9] == ["--dev", "/dev"] and "--tmpfs" in argv  # --die-with-parent есть во всех выпусках bwrap
    assert argv[argv.index("--bind") + 1 : argv.index("--bind") + 3] == [str(workspace)] * 2
    assert argv[argv.index("--seccomp") + 1] == str(runtime.fds()[0]) and len(runtime.fds()) == 1
    os.lseek(runtime.fds()[0], 0, os.SEEK_SET)
    assert os.read(runtime.fds()[0], 4096) == seccomp_filter()
    assert argv[argv.index("--chdir") + 1] == str(workspace / "src")
    tail = argv[argv.index("--") + 1 :]
    assert tail[:2] == ["env", "-i"] and "A=1" in tail and any(part.startswith("PATH=/usr/local/bin") for part in tail) and tail[-3:] == ["bash", "-c", wrap_command("ls", "bash")]
    assert ("prlimit" in argv) == bool(shutil.which("prlimit"))  # лимиты памяти и процессов — если в системе есть prlimit
    assert runtime.detail() == {"runtime": "bwrap", "isolated": True, "seccomp": True}
    runtime.release()
    assert runtime.fds() == ()
    readonly, _, _ = runtime.build(ExecSpec("cat x", "zsh", workspace, None, "read-only", "none", {}, 2.0, "2g", 256, "n", None))
    at = readonly.index("--tmpfs") + 3  # после корня и /tmp — рабочая область
    assert readonly[at - 1 : at + 2] == ["--ro-bind", str(workspace), str(workspace)] and readonly[-3] == "zsh" and readonly[readonly.index("--chdir") + 1] == str(workspace)
    with pytest.raises(ValueError):  # сеть allowlist здесь не умеют — отказ, а не открытая сеть
        runtime.build(ExecSpec("curl x", "bash", workspace, None, "workspace-write", "allowlist", {}, 2.0, "2g", 256, "n", None))
    assert runtime.fds() == ()  # отказ не оставляет открытым файл фильтра


def test_wsl_runtime_opens_the_seccomp_filter_inside_the_distro(tmp_path: Path):
    """Windows без Docker: ``wsl.exe --exec`` → оболочка дистрибутива открывает файл фильтра дескриптором 9 и запускает
    ``bwrap`` с теми же аргументами, что и на Linux (FR-SBX-010). ``--exec`` обязателен: без него ``wsl.exe`` отдаёт
    команду оболочке дистрибутива, и та раскрывает ``$?`` и ``$HOME`` в тексте команды до песочницы — упавшая команда
    получает код выхода 0, а переменные агента — значения окружения хозяина (NFR-005)."""
    runtime = WslRuntime(distro="Ubuntu-22.04")
    assert runtime.to_wsl(Path("C:/Users/x/proj")) == "/mnt/c/Users/x/proj"
    assert runtime.to_host("/mnt/c/Users/x/proj/sub") == "C:/Users/x/proj/sub" and runtime.to_host("/home/u") == "/home/u"  # каталог после команды — в путь хоста
    assert _host_cwd(Path("C:/Users/x/proj"), "/mnt/c/Users/x/proj/sub", runtime) == Path("C:/Users/x/proj/sub") and _host_cwd(Path("C:/Users/x/proj"), "/mnt/c/Users/x/other", runtime) is None
    workspace = (tmp_path / "proj").resolve()
    workspace.mkdir()
    spec = ExecSpec("ls", "bash", workspace, None, "workspace-write", "none", {}, 2.0, "2g", 256, "n", "run_1")
    argv, cwd, env = runtime.build(spec)
    assert argv[:9] == ["wsl.exe", "-d", "Ubuntu-22.04", "--exec", "env", "-i", "PATH=/usr/bin:/bin", "sh", "-c"] and cwd is None and env["WSL_UTF8"] == "1" and "PATH" in env and runtime.fds() == ()  # вывод wsl.exe — в UTF-8
    opening, command = argv[9].split(" && ", 1)
    opened = shlex.split(opening)
    assert opened[:2] == ["exec", "9<"] and opened[2].endswith(".bpf") and opened[2].startswith((runtime.mount_root + "/") if os.name == "nt" else "/")  # файл фильтра — на диске Windows, виден из дистрибутива
    parts = shlex.split(command)
    assert parts[0] == "exec" and parts[1] == "bwrap" and "--unshare-all" in parts and parts[parts.index("--seccomp") + 1] == "9"
    assert parts[parts.index("--ro-bind") + 1 : parts.index("--ro-bind") + 3] == ["/", "/"] and parts[parts.index("--bind") + 1 : parts.index("--bind") + 3] == [runtime.to_wsl(workspace)] * 2
    assert parts[parts.index("--chdir") + 1] == runtime.to_wsl(workspace) and parts[-3:] == ["bash", "-c", wrap_command("ls", "bash")]
    assert parts[parts.index("prlimit") + 1 : parts.index("prlimit") + 3] == ["--as=2147483648", "--nproc=256"]  # лимиты ищутся в дистрибутиве, где и есть prlimit (FR-SBX-005)
    setup = shlex.split(runtime.build(ExecSpec("true", "bash", workspace, None, "workspace-write", "none", {}, 2.0, "2g", 256, "n", "run_1", {"SETUP_TOKEN": "v"}))[0][9].split(" && ", 1)[1])
    assert "SETUP_TOKEN=v" in setup  # секрет фазы настройки доходит до команды (FR-SBX-004)
    noise = "wsl: Обнаружено присутствие localhost прокси, но он не отражен в WSL. WSL 2 в режиме NAT не поддерживает прокси-серверы localhost.\r\nbash: line 1: x: command not found\r\n"
    assert runtime.clean_stderr(noise) == "bash: line 1: x: command not found\r\n"  # предупреждение запуска — не вывод команды
    assert runtime.detail() == {"runtime": "wsl+bwrap", "isolated": True, "seccomp": True}
    runtime.close()  # файлы фильтров не остаются на диске после завершения работы
    with pytest.raises(ValueError):
        runtime.build(ExecSpec("curl x", "bash", workspace, None, "workspace-write", "allowlist", {}, 2.0, "2g", 256, "n", None))
    runtime.close()


class Tracked(LocalRuntime):
    """Локальный рантайм, который помнит: спросили ли у него дескрипторы и освободили ли их после запуска."""

    def __init__(self, handle: Any = None) -> None:
        super().__init__()
        self.handle = handle
        self.released = 0

    def fds(self) -> tuple[int, ...]:
        return (self.handle.fileno(),) if self.handle is not None else ()

    def release(self) -> None:
        self.released += 1


@needs_bash
@async_test
async def test_service_hands_runtime_descriptors_to_the_process_and_releases_them(isolated_home, workdir):
    """Дескрипторы рантайма (файл seccomp-фильтра) служба передаёт процессу и закрывает после запуска — у foreground-команды
    и у фоновой (FR-SBX-010); в Windows дескрипторы не наследуются — там путь проверяется без них."""
    handle = tempfile.TemporaryFile()
    runtime = Tracked(None if os.name == "nt" else handle)
    service = SandboxService(SandboxConfig(), home=isolated_home, runtime=runtime)
    result = await service.run_tool(service.request("echo hi", profile="bash"), mk_ctx(workdir))
    assert result.ok and result.stdout == "hi\n" and runtime.released == 1
    job = await service.start_job(service.request("echo job", profile="bash"), mk_ctx(workdir))
    assert job.id.startswith("job_") and runtime.released == 2
    await service.shutdown()
    handle.close()


class Slow(LocalRuntime):
    """Рантайм, чья самопроверка долго думает, — как холодный WSL, который поднимается не сразу."""

    def __init__(self, delay: float, answer: tuple[bool, str]) -> None:
        super().__init__()
        self.delay, self.answer, self.calls = delay, answer, 0

    async def available(self) -> tuple[bool, str]:
        self.calls += 1
        await asyncio.sleep(self.delay)
        return self.answer


@async_test
async def test_one_probe_is_shared_and_a_snapshot_says_checking_until_it_ends(isolated_home):
    """Холодная самопроверка рантайма идёт одна на всех спрашивающих; снимок для строки состояния не ждёт её и
    отвечает «проверяется», а не «нет песочницы» — «ещё не знаем» не равно отказу (I-02, FR-UI-014, FR-SBX-010)."""
    runtime = Slow(0.5, (True, "медленный, но живой"))
    service = SandboxService(SandboxConfig(), home=isolated_home, runtime=runtime)
    impatient, snapshot, patient, limited = await asyncio.gather(service.resolve(wait_s=0.05), service.state(quick=True), service.resolve(), service.resolve(wait_s=5), return_exceptions=True)
    assert isinstance(impatient, SandboxUnavailable) and impatient.details["reasons"] == [PROBING] and "Песочница проверяется" in str(impatient)
    assert snapshot == {"sandbox_available": None, "sandbox_level": service.config.level, "isolation": service.config.isolation, "detail": "песочница проверяется"}
    assert patient == limited == (runtime, "медленный, но живой") and runtime.calls == 1  # одна проверка — один результат всем
    ready = await service.state(quick=True)
    assert ready == {"sandbox_available": True, "sandbox_level": service.config.level, "isolation": service.config.isolation, "runtime": runtime.name, "shell": runtime.profile(default_profile(sys.platform))}

    broken = Slow(0.6, (False, "рантайм сломан"))
    closed = SandboxService(SandboxConfig(), home=isolated_home, runtime=broken)
    started = time.monotonic()
    assert (await closed.state(quick=True))["sandbox_available"] is None and time.monotonic() - started < 0.55  # пока идёт проверка — «проверяется», и снимок не ждёт её конца
    with pytest.raises(SandboxUnavailable) as refused:
        await closed.resolve()
    assert refused.value.details["reasons"] == ["рантайм сломан"] and broken.calls == 1
    answer = {"sandbox_available": False, "sandbox_level": closed.config.level, "isolation": closed.config.isolation}
    assert await closed.state(quick=True) == answer and await closed.policy_state() == answer  # настоящий отказ — без «проверяется» и без лишних ключей в контексте политики
    with pytest.raises(SandboxUnavailable) as cached:
        await closed.resolve(wait_s=0.01)
    assert cached.value.details["reasons"] == ["рантайм сломан"] and broken.calls == 1  # известный отказ не ждёт и не перезапускает проверку


def test_command_wrapping_and_environment():
    """Профиль shell ОС применяется внутри песочницы: bash, pwsh, zsh — один контракт результата; Windows и Linux (FR-SBX-008, NFR-001)."""
    wrapped = wrap_command("echo a", "bash")
    assert wrapped.startswith("echo a\n") and wrapped.endswith("exit $__b") and ">&2" in wrapped  # каталог — в stderr
    assert split_marker("no-newline", "noise\n__CHEBUBRYATOR3000_CWD__=/workspace/src\n") == ("no-newline", "noise\n", "/workspace/src")
    assert split_marker("plain", "") == ("plain", "", None)
    assert split_marker("x", "warn\n") == ("x", "warn\n", None)  # посторонний stderr не трогается
    assert "Get-Location" in wrap_command("Get-ChildItem", "pwsh")
    env = sandbox_env({"EXTRA": "1"})
    assert env["PATH"] and env["EXTRA"] == "1" and "HOME" in env
    assert default_profile("win32") == "pwsh" and default_profile("linux") == "bash" and default_profile("darwin") == "zsh"
    assert CONTAINER_WORKDIR == "/workspace"
