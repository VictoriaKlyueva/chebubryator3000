"""Рабочая область задачи: адаптеры Git и «просто папка», снимки и откат, блокировки артефактов (ADR-0009, FR-FLOW-008,
FR-FW-027). Абстракции «Рабочая область» и «Предложение изменений» (FR-TEAM-001): снапшот, изоляция, diff, история и откат (FR-TEAM-007, FR-TEAM-008);
файловый адаптер без VCS — копия с лимитами и журнал изменений в ядре (FR-TEAM-003).

Адаптер — абстракция над местом, где агент меняет файлы. Снимок фиксирует состояние дерева на момент шага; откат
возвращает дерево к снимку и убирает файлы, появившиеся после него. Для Git снимок — объект дерева, записанный через
временный индекс: индекс и HEAD пользователя не трогаются. Для папки без Git — копия с лимитами.

Команды git запускает само ядро фиксированным списком аргументов (не текст агента): это служебные операции, как и
прочтение файлов own-инструментами. Блокировка артефакта — один писатель на путь (два агента не пишут один файл).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chebubryator3000.core.errors import Chebubryator3000Error, NotFound
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.paths import Home
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.timeutil import now

log = get_logger("workspace")

GIT = "git"
FILE = "file"
ADAPTERS: tuple[str, ...] = (GIT, FILE)
SKIP_DIRS: frozenset[str] = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".chebubryator3000"})
MAX_FILES = 20_000
MAX_BYTES = 512 * 1024 * 1024
GIT_TIMEOUT_S = 60.0


class WorkspaceLocked(Chebubryator3000Error):
    """Путь заблокирован другой задачей: один писатель на артефакт (FR-FLOW-008)."""

    code = "workspace.locked"


class WorkspaceError(Chebubryator3000Error):
    code = "workspace.error"


@dataclass(slots=True)
class Snapshot:
    id: str
    adapter: str
    ref: str
    root: str
    task_id: str | None = None
    run_id: str | None = None
    project_id: str | None = None
    label: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "adapter": self.adapter, "ref": self.ref, "root": self.root, "task_id": self.task_id, "run_id": self.run_id, "project_id": self.project_id, "label": self.label, "meta": dict(self.meta), "created_at": self.created_at}


async def _git(root: Path, *args: str, env: dict[str, str] | None = None, check: bool = True, exact: bool = False) -> tuple[int, str, str]:
    """Выполнить git в каталоге с фиксированными аргументами; возвращает (код, stdout, stderr). ``exact`` — без
    конвертации переводов строк: снимок и откат должны вернуть дереву те же байты, что в нём были."""
    environment = {**os.environ, **(env or {}), "GIT_TERMINAL_PROMPT": "0"}
    config = ("-c", "core.autocrlf=false", "-c", "core.safecrlf=false") if exact else ()
    process = await asyncio.create_subprocess_exec(
        "git", *config, *args, cwd=str(root), env=environment,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), GIT_TIMEOUT_S)
    except asyncio.TimeoutError:
        process.kill()
        raise WorkspaceError(f"git {' '.join(args)} не завершился за {GIT_TIMEOUT_S:.0f} с")
    code, out, err = process.returncode or 0, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")
    if check and code != 0:
        raise WorkspaceError(f"git {' '.join(args)}: {err.strip() or out.strip()}", details={"code": code})
    return code, out, err


class WorkspaceService:
    def __init__(self, db: Database, *, home: Home | None = None) -> None:
        self.db = db
        self.home = home
        self._held: dict[str, set[str]] = {}  # task_id → пути, удерживаемые в этом процессе

    # --- адаптер --------------------------------------------------------------------------------------------------
    @staticmethod
    def detect(root: Path | str) -> str:
        return GIT if (Path(root) / ".git").exists() else FILE

    # --- снимки и откат ------------------------------------------------------------------------------------------
    async def snapshot(self, root: Path | str, *, task_id: str | None = None, run_id: str | None = None, project_id: str | None = None, label: str = "") -> Snapshot:
        """Снимок состояния рабочей области: перед шагом с ``rollback_on_error`` (FR-FW-027) и на границах ходов и задач (FR-SBX-009)."""
        root = Path(root).resolve()
        adapter = self.detect(root)
        if adapter == GIT:
            ref, meta = await self._git_snapshot(root)
        else:
            ref, meta = await self._file_snapshot(root)
        record = Snapshot(new_id("snapshot"), adapter, ref, str(root), task_id, run_id, project_id, label, meta, now())
        self.db.execute(
            "INSERT INTO workspace_snapshots (id, project_id, task_id, run_id, adapter, ref, root, meta, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (record.id, project_id, task_id, run_id, adapter, ref, record.root, json.dumps({**meta, "label": label}, ensure_ascii=False), record.created_at),
        )
        return record

    async def restore(self, snapshot_id: str) -> Snapshot:
        """Откатить рабочую область к снимку: вернуть файлы снимка и убрать появившиеся после него."""
        record = self.get(snapshot_id)
        if record is None:
            raise NotFound(f"Снимок {snapshot_id} не найден", code="workspace.snapshot-not-found")
        root = Path(record.root)
        if not root.is_dir():
            raise WorkspaceError(f"Каталог рабочей области исчез: {root}")
        if record.adapter == GIT:
            await self._git_restore(root, record.ref)
        else:
            await self._file_restore(root, Path(record.ref))
        log.info("Рабочая область откачена к снимку", snapshot=record.id, root=str(root))
        return record

    def get(self, snapshot_id: str) -> Snapshot | None:
        row = self.db.one("SELECT * FROM workspace_snapshots WHERE id = ?", (snapshot_id,)) if snapshot_id else None
        return _snapshot(row) if row else None

    def list(self, *, task_id: str | None = None, root: str | None = None) -> list[Snapshot]:
        if task_id:
            return [_snapshot(r) for r in self.db.query("SELECT * FROM workspace_snapshots WHERE task_id = ? ORDER BY created_at", (task_id,))]
        return [_snapshot(r) for r in self.db.query("SELECT * FROM workspace_snapshots WHERE root IS ? OR ? IS NULL ORDER BY created_at", (root, root))]

    async def _git_snapshot(self, root: Path) -> tuple[str, dict[str, Any]]:
        """Дерево рабочего каталога как объект git: временный индекс, ``add -A``, ``write-tree``."""
        index = root / ".git" / f"chebubryator3000-index-{new_id('idx')}"
        try:
            await _git(root, "add", "-A", "--", ".", env={"GIT_INDEX_FILE": str(index)}, exact=True)
            _code, out, _err = await _git(root, "write-tree", env={"GIT_INDEX_FILE": str(index)})
            _code, listing, _err = await _git(root, "ls-files", env={"GIT_INDEX_FILE": str(index)})
        finally:
            index.unlink(missing_ok=True)
        files = [line for line in listing.splitlines() if line]
        return out.strip(), {"files": len(files)}

    async def _git_restore(self, root: Path, tree: str) -> None:
        """Вернуть дерево: ``read-tree`` во временный индекс, ``checkout-index -a -f``; файлы, появившиеся после снимка, убрать."""
        index = root / ".git" / f"chebubryator3000-index-{new_id('idx')}"
        try:
            await _git(root, "read-tree", tree, env={"GIT_INDEX_FILE": str(index)}, exact=True)
            _code, listing, _err = await _git(root, "ls-tree", "-r", "--name-only", tree)
            known = {line for line in listing.splitlines() if line}
            # Что появилось после снимка: текущее дерево минус дерево снимка (по тем же правилам игнорирования)
            current_index = root / ".git" / f"chebubryator3000-index-{new_id('idx')}"
            try:
                await _git(root, "add", "-A", "--", ".", env={"GIT_INDEX_FILE": str(current_index)}, exact=True)
                _code, present, _err = await _git(root, "ls-files", env={"GIT_INDEX_FILE": str(current_index)})
            finally:
                current_index.unlink(missing_ok=True)
            for relative in [line for line in present.splitlines() if line and line not in known]:
                (root / relative).unlink(missing_ok=True)
            await _git(root, "checkout-index", "-a", "-f", env={"GIT_INDEX_FILE": str(index)}, exact=True)  # файлы снимка — на место, байт в байт
        finally:
            index.unlink(missing_ok=True)

    async def _file_snapshot(self, root: Path) -> tuple[str, dict[str, Any]]:
        if self.home is None:
            raise WorkspaceError("Снимки папки без git требуют каталог ядра")
        target = self.home.snapshots_dir / new_id("files")
        target.mkdir(parents=True, exist_ok=True)  # пустое дерево — тоже снимок
        count = total = 0
        manifest: list[str] = []
        for path in _walk(root):
            relative = path.relative_to(root)
            count += 1
            total += path.stat().st_size
            if count > MAX_FILES or total > MAX_BYTES:
                shutil.rmtree(target, ignore_errors=True)
                raise WorkspaceError(f"Рабочая область слишком велика для снимка без git ({count} файлов, {total} байт): сделайте git init")
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)
            manifest.append(relative.as_posix())
        (target / ".chebubryator3000-manifest").write_text("\n".join(manifest), encoding="utf-8")
        return str(target), {"files": count, "bytes": total}

    async def _file_restore(self, root: Path, source: Path) -> None:
        if not source.is_dir():
            raise WorkspaceError(f"Снимок исчез: {source}")
        manifest = {line for line in (source / ".chebubryator3000-manifest").read_text(encoding="utf-8").splitlines() if line}
        for path in _walk(root):
            if path.relative_to(root).as_posix() not in manifest:
                path.unlink(missing_ok=True)
        for relative in manifest:
            origin = source / relative
            if origin.is_file():
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(origin, root / relative)
        _prune_empty(root)

    # --- изменения и ветки ---------------------------------------------------------------------------------------
    async def status(self, root: Path | str) -> dict[str, Any]:
        """Адаптер, ветка, список изменений (для предложений изменений и интерфейсов)."""
        root = Path(root).resolve()
        adapter = self.detect(root)
        if adapter != GIT:
            return {"adapter": FILE, "branch": "", "changes": [], "clean": True}
        _code, branch, _err = await _git(root, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        _code, porcelain, _err = await _git(root, "status", "--porcelain")
        changes = [{"path": line[3:].strip().strip('"'), "status": line[:2].strip()} for line in porcelain.splitlines() if line.strip()]
        return {"adapter": GIT, "branch": branch.strip(), "changes": changes, "clean": not changes}

    async def diff_summary(self, root: Path | str, base_ref: str = "") -> dict[str, Any]:
        """Краткая сводка отличий от base (для ревью): число файлов и строк, список путей."""
        root = Path(root).resolve()
        if self.detect(root) != GIT:
            return {"files": 0, "paths": [], "base": base_ref}
        if base_ref:
            _code, stat, _err = await _git(root, "diff", "--shortstat", base_ref, check=False)
            _code, names, _err = await _git(root, "diff", "--name-only", base_ref, check=False)
        else:
            _code, stat, _err = await _git(root, "diff", "HEAD", "--shortstat", check=False)
            _code, names, _err = await _git(root, "diff", "HEAD", "--name-only", check=False)
        paths = [line.strip() for line in names.splitlines() if line.strip()]
        return {"summary": stat.strip(), "files": len(paths), "paths": paths[:200], "base": base_ref or "HEAD"}

    async def branch(self, root: Path | str, name: str, *, from_ref: str = "") -> str:
        """Создать ветку и перейти в неё (GitFlow: работа в feature-ветке, основная ветка защищена)."""
        root = Path(root).resolve()
        if self.detect(root) != GIT:
            raise WorkspaceError("Ветка требует git-репозитория", code="workspace.not-git")
        _code, current, _err = await _git(root, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        if current.strip() == name:
            return name
        _code, exists, _err = await _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}", check=False)
        args = ["switch", name] if exists.strip() else ["switch", "-c", name, *([from_ref] if from_ref else [])]
        await _git(root, *args)
        return name

    async def run_git(self, root: Path | str, *args: str, check: bool = True) -> tuple[int, str, str]:
        """Служебный запуск git с фиксированными аргументами (для действий кода)."""
        return await _git(Path(root).resolve(), *args, check=check)

    # --- блокировки артефактов -----------------------------------------------------------------------------------
    async def acquire(self, paths: list[str], root: Path | str, *, task_id: str | None, run_id: str | None = None, timeout_s: float = 30.0) -> list[str]:
        """Взять пути под блокировку на время шага (FR-FW-027, FR-FLOW-008). Своя задача перебирает блокировку
        свободно; чужая — ждёт до таймаута, затем отказ «занято»."""
        root = Path(root).resolve()
        wanted = [str(_resolve(root, raw)) for raw in dict.fromkeys(paths)]
        held = self._held.setdefault(task_id or "", set())
        deadline = time.monotonic() + max(0.0, timeout_s)
        fresh: set[str] = set()  # взято в этом вызове: при отказе снимается, чтобы путь не остался висеть
        while True:
            busy: list[str] = []
            for path in wanted:
                if path in held:
                    continue
                try:
                    self.db.execute("INSERT INTO artifact_locks (path, task_id, run_id, created_at) VALUES (?,?,?,?)", (path, task_id, run_id, now()))
                    held.add(path)
                    fresh.add(path)
                except Exception:  # noqa: BLE001 - нарушение уникальности = путь занят
                    row = self.db.one("SELECT task_id FROM artifact_locks WHERE path = ?", (path,))
                    if row is not None and row["task_id"] == task_id:
                        held.add(path)  # удерживается этой же задачей (другой ход)
                        continue
                    busy.append(path)
            if not busy:
                return wanted
            if time.monotonic() >= deadline:
                for path in fresh:
                    self.db.execute("DELETE FROM artifact_locks WHERE path = ? AND task_id IS ?", (path, task_id))
                held.difference_update(fresh)
                raise WorkspaceLocked(f"Артефакты заняты другой задачей: {', '.join(busy)}", details={"paths": busy})
            await asyncio.sleep(0.2)

    def release(self, paths: list[str] | None = None, *, task_id: str | None, root: Path | str | None = None) -> int:
        """Снять блокировки задачи (все или только перечисленные пути)."""
        held = self._held.get(task_id or "", set())
        if paths is None:
            released = sorted(held)
            self.db.execute("DELETE FROM artifact_locks WHERE task_id IS ?", (task_id,))
            held.clear()
        else:
            targets = {str(_resolve(Path(root).resolve() if root else Path.cwd(), raw)) for raw in paths}
            released = sorted(held & targets)
            for path in released:
                self.db.execute("DELETE FROM artifact_locks WHERE path = ? AND task_id IS ?", (path, task_id))
            held.difference_update(targets)
        return len(released)

    def locks(self, root: Path | str | None = None) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM artifact_locks ORDER BY created_at")
        prefix = str(Path(root).resolve()) if root else ""
        return [dict(row) for row in rows if not prefix or str(row["path"]).startswith(prefix)]


def _walk(root: Path) -> list[Path]:
    files: list[Path] = []
    for current, directories, names in os.walk(root):
        directories[:] = sorted(d for d in directories if d not in SKIP_DIRS)
        files.extend(Path(current) / name for name in sorted(names))
    return files


def _prune_empty(root: Path) -> None:
    for current, directories, _names in os.walk(root, topdown=False):
        for name in directories:
            folder = Path(current) / name
            if folder.is_dir() and not any(folder.iterdir()) and folder != root:
                folder.rmdir()


def _resolve(root: Path, raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else (root / path)


def _snapshot(row: Any) -> Snapshot:
    meta = dict(json.loads(row["meta"] or "{}"))  # метка снимка хранится в meta и в объект возвращается отдельным полем
    return Snapshot(row["id"], row["adapter"], row["ref"], row["root"], row["task_id"], row["run_id"], row["project_id"], str(meta.pop("label", "") or ""), meta, row["created_at"])


__all__ = ["ADAPTERS", "FILE", "GIT", "Snapshot", "WorkspaceError", "WorkspaceLocked", "WorkspaceService"]
