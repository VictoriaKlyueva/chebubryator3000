"""Рабочая область (ADR-0009; FR-FLOW-008, FR-FW-027): адаптеры Git и «папка», снимки и откат без затрагивания индекса
пользователя, блокировки артефактов «один писатель на путь», ветки и сводка изменений; процедуры в репозитории."""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import pytest

import chebubryator3000.core.workspace as workspace_module
from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.paths import Home
from chebubryator3000.core.storage import open_database
from chebubryator3000.core.tasks import TaskStatus
from chebubryator3000.core.workspace import FILE, GIT, WorkspaceError, WorkspaceLocked, WorkspaceService
from tests.support import async_test
from tests.test_frameworks import core_of
from tests.test_loop import finish
from tests.test_procedures import installed, manifest_of, run_of, start, text_of, with_node

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="нужен git")


def git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-c", "safe.directory=*", "-c", "user.name=Тест", "-c", "user.email=test@example.com", *args], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def repo(path: Path) -> Path:
    """Репозиторий с одним коммитом: a.txt и src/b.py."""
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    (path / "a.txt").write_text("a\n", encoding="utf-8")
    (path / "src").mkdir()
    (path / "src" / "b.py").write_text("print(1)\n", encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init")
    return path


def service_of(home: Home) -> WorkspaceService:
    return WorkspaceService(open_database(home.db_file), home=home)


def tree(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file() and ".git" not in path.relative_to(root).parts}


# --- адаптер «папка» ------------------------------------------------------------------------------------------------------


@async_test
async def test_folder_snapshots_restore_the_tree_and_remove_files_that_came_later(isolated_home):
    """Снапшот рабочей области на границе хода или задачи и откат по нему (FR-SBX-009); файловый адаптер без VCS (FR-TEAM-001, FR-TEAM-003, FR-TEAM-008)."""
    service = service_of(isolated_home)
    root = isolated_home.root / "work"
    (root / "src").mkdir(parents=True)
    (root / "a.txt").write_bytes(b"v1\n")
    (root / "src" / "b.txt").write_bytes(b"b\n")
    assert service.detect(root) == FILE
    snapshot = await service.snapshot(root, task_id="tsk_1", run_id="run_1", label="before-step")
    assert snapshot.adapter == FILE and snapshot.meta == {"files": 2, "bytes": 5} and Path(snapshot.ref).is_dir()
    (root / "a.txt").write_bytes(b"v2\n")
    (root / "src" / "b.txt").unlink()
    (root / "src" / "deep").mkdir()
    (root / "src" / "deep" / "new.txt").write_bytes(b"new\n")
    assert await service.restore(snapshot.id) == snapshot
    assert tree(root) == {"a.txt": b"v1\n", "src/b.txt": b"b\n"} and not (root / "src" / "deep").exists()  # файлы снимка на месте, позднейшие убраны, пустые каталоги убраны
    assert service.get(snapshot.id) == snapshot and service.list(task_id="tsk_1") == [snapshot] and service.list(root=str(root.resolve())) == [snapshot]
    # пустое дерево — тоже снимок; после отката появившиеся файлы исчезают
    (root / "a.txt").unlink()
    (root / "src" / "b.txt").unlink()
    empty = await service.snapshot(root, task_id="tsk_2")
    assert empty.meta == {"files": 0, "bytes": 0}
    (root / "late.txt").write_bytes(b"late\n")
    await service.restore(empty.id)
    assert tree(root) == {}
    with pytest.raises(Chebubryator3000Error) as caught:
        await service.restore("snapshot_missing")
    assert caught.value.code == "workspace.snapshot-not-found"


@async_test
async def test_folder_snapshot_refuses_trees_that_are_too_large(isolated_home, monkeypatch):
    monkeypatch.setattr(workspace_module, "MAX_FILES", 1)
    service = service_of(isolated_home)
    root = isolated_home.root / "work"
    root.mkdir()
    (root / "a.txt").write_text("a", encoding="utf-8")
    (root / "b.txt").write_text("b", encoding="utf-8")
    with pytest.raises(WorkspaceError) as caught:
        await service.snapshot(root)
    assert "слишком велика" in str(caught.value) and list(isolated_home.snapshots_dir.iterdir()) == []  # недоделанный снимок убран


# --- адаптер Git ---------------------------------------------------------------------------------------------------------


@needs_git
@async_test
async def test_git_snapshot_captures_the_dirty_tree_and_restore_resets_to_it(isolated_home):
    """Снапшот рабочей области на границе хода или задачи и откат по нему (FR-SBX-009); файловый адаптер без VCS (FR-TEAM-001, FR-TEAM-003, FR-TEAM-008)."""
    service = service_of(isolated_home)
    root = repo(isolated_home.root / "repo")
    assert service.detect(root) == GIT
    (root / "a.txt").write_bytes(b"changed\n")
    (root / "new.txt").write_bytes(b"new\n")
    (root / "src" / "b.py").unlink()
    before = git(root, "status", "--porcelain")
    head = git(root, "rev-parse", "HEAD")
    snapshot = await service.snapshot(root, task_id="tsk_1", label="before-step")
    assert snapshot.adapter == GIT and git(root, "cat-file", "-t", snapshot.ref) == "tree"  # снимок грязного дерева — свой объект дерева, не HEAD
    assert git(root, "ls-tree", "-r", "--name-only", snapshot.ref).splitlines() == ["a.txt", "new.txt"] and snapshot.meta["files"] == 2
    (root / "a.txt").write_bytes(b"broken\n")
    (root / "new.txt").unlink()
    (root / "later.txt").write_bytes(b"later\n")
    (root / "src" / "c.py").write_bytes(b"x = 1\n")
    await service.restore(snapshot.id)
    assert tree(root) == {"a.txt": b"changed\n", "new.txt": b"new\n"}  # c.py и later.txt появились после снимка — убраны
    assert git(root, "status", "--porcelain") == before and git(root, "diff", "--cached", "--name-only") == ""  # индекс и HEAD пользователя не тронуты
    assert git(root, "rev-parse", "HEAD") == head and not list((root / ".git").glob("chebubryator3000-index-*"))  # временные индексы убраны


@needs_git
@async_test
async def test_branch_status_and_diff_summary(isolated_home):
    service = service_of(isolated_home)
    root = repo(isolated_home.root / "repo")
    head = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    assert await service.status(root) == {"adapter": GIT, "branch": head, "changes": [], "clean": True}
    (root / "a.txt").write_text("b\n", encoding="utf-8")
    status = await service.status(root)
    assert status["changes"] == [{"path": "a.txt", "status": "M"}] and status["clean"] is False
    diff = await service.diff_summary(root)
    assert diff["files"] == 1 and diff["paths"] == ["a.txt"] and diff["base"] == "HEAD" and "1 insertion" in diff["summary"]
    assert await service.branch(root, "feature/x", from_ref="HEAD") == "feature/x" and (await service.status(root))["branch"] == "feature/x"
    assert await service.branch(root, "feature/x") == "feature/x"  # уже в ней
    plain = isolated_home.root / "plain"
    plain.mkdir()
    with pytest.raises(WorkspaceError):
        await service.branch(plain, "feature/y")  # без git веток нет
    assert await service.diff_summary(plain) == {"files": 0, "paths": [], "base": ""}


# --- блокировки ----------------------------------------------------------------------------------------------------------


@async_test
async def test_locks_allow_one_writer_per_artifact_and_do_not_leak_on_refusal(isolated_home):
    service = service_of(isolated_home)
    root = isolated_home.root / "work"
    root.mkdir()
    shared = str((root / "shared.yaml").resolve())
    (root / "shared.yaml").write_text("x", encoding="utf-8")
    assert await service.acquire(["shared.yaml"], root, task_id="tsk_a", run_id="run_1") == [shared]
    assert await service.acquire(["shared.yaml"], root, task_id="tsk_a") == [shared]  # своя задача перебирает блокировку свободно
    started = time.monotonic()
    with pytest.raises(WorkspaceLocked) as caught:
        await service.acquire(["shared.yaml", "other.yaml"], root, task_id="tsk_b", timeout_s=0.4)
    assert time.monotonic() - started >= 0.4 and caught.value.details == {"paths": [shared]}
    assert [lock["task_id"] for lock in service.locks(root=root)] == ["tsk_a"]  # «other.yaml» не осталась висеть у отказанной задачи
    assert service.release(["shared.yaml"], task_id="tsk_a", root=root) == 1 and service.locks(root=root) == []
    assert await service.acquire(["shared.yaml"], root, task_id="tsk_b") == [shared]
    assert service.release(task_id="tsk_b") == 1 and service.locks() == []


# --- процедуры в репозитории ----------------------------------------------------------------------------------------------


@needs_git
@async_test
async def test_a_procedure_in_a_repository_proposes_a_git_changeset(isolated_home, workdir):
    """Предложение изменений в репозитории — git-набор на ветке, связанный с задачей и автором (FR-TEAM-001, FR-TEAM-007)."""
    core, server = await core_of(isolated_home)
    try:
        repo(workdir)
        session = await installed(core, manifest_of(), workdir)
        task, result = await start(core, session, workdir, "auto")
        changeset = core.tasks.changesets(task.id)[0]
        assert result.ok and core.tasks.get(task.id).status == TaskStatus.DONE
        assert changeset.adapter == GIT and changeset.ref == git(workdir, "rev-parse", "--abbrev-ref", "HEAD")  # предложение изменений привязано к ветке репозитория
        assert git(workdir, "status", "--porcelain").splitlines() == ["?? done.txt"]
    finally:
        await finish(core, server)


@needs_git
@async_test
async def test_worktree_candidates_apply_only_their_delta_and_clean_up(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        repo(workdir)
        (workdir / "uncommitted.txt").write_text("работа человека\n", encoding="utf-8")  # не закоммичено: в worktree кандидата этого файла нет
        session = await installed(core, with_node(manifest_of(), "many", "fan", isolation="worktree"), workdir)
        task, result = await start(core, session, workdir, "many")
        run = run_of(core, task)
        candidates = core.procedures.candidates(run.id)
        assert result.ok and core.tasks.get(task.id).status == TaskStatus.DONE and text_of(workdir / "done.txt") == "candidate"
        assert (workdir / "uncommitted.txt").read_text(encoding="utf-8") == "работа человека\n" and (workdir / "a.txt").exists() and (workdir / ".git").is_dir()  # дельта победителя перенесена, остальное дерево не тронуто
        assert len(candidates) == 2 and all(Path(item["workspace_ref"]) != workdir and not Path(item["workspace_ref"]).exists() for item in candidates)
        assert len([line for line in git(workdir, "worktree", "list", "--porcelain").splitlines() if line.startswith("worktree ")]) == 1 and git(workdir, "branch", "--list", "chebubryator3000/cand-*") == ""
        assert sorted(git(workdir, "status", "--porcelain").splitlines()) == ["?? done.txt", "?? uncommitted.txt"]
    finally:
        await finish(core, server)
