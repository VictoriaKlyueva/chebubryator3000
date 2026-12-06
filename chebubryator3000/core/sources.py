"""Источники импорта (FR-FW-009, FR-EXT-006): папка, zip-архив, git-репозиторий → временная папка с содержимым.

Загрузка идёт на хосте по инициативе владельца (команда импорта), не агентом: клонирование репозитория —
обращением к ``git`` с учётными данными хоста. Из архива и репозитория читается только содержимое; всё, что
остаётся у владельца, копируется службами в ``~/.chebubryator3000`` и больше не зависит от источника.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.telemetry import get_logger

log = get_logger("sources")

CLONE_TIMEOUT_S = 180
_GIT_URL = re.compile(r"^(?:https?|ssh|git|file)://[^\s]+$|^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:[^\s]+$")


class SourceError(Chebubryator3000Error):
    """Источник не получился: архив битый, репозиторий недоступен. ``code`` уточняет."""

    code = "source.error"


def is_git_url(source: str) -> bool:
    text = source.strip()
    return bool(_GIT_URL.match(text)) or text.startswith("git@")


def is_archive(path: Path) -> bool:
    return path.suffix.lower() == ".zip" and path.is_file()


def needs_fetch(source: str | Path) -> bool:
    """Источнику нужна загрузка (архив или репозиторий); папка и одиночный файл читаются как есть."""
    return is_git_url(str(source)) or is_archive(Path(source))


def redact_url(url: str) -> str:
    """Адрес без учётных данных: ``https://user:token@host/…`` → ``https://***@host/…`` (в журналах и ошибках)."""
    return re.sub(r"://[^/@\s]+@", "://***@", url)


@contextmanager
def fetched(source: str | Path, *, what: str = "источник") -> Iterator[Path]:
    """Содержимое источника как папка (для папки — она сама; архив распакован, репозиторий клонирован во временную
    папку, которая удаляется на выходе). Одиночный файл возвращается как есть — его разбирает вызывающий."""
    with tempfile.TemporaryDirectory(prefix="chebubryator3000_src_") as tmp:
        yield _resolve(source, Path(tmp), what)


def _resolve(source: str | Path, tmp: Path, what: str) -> Path:
    text = str(source).strip()
    if is_git_url(text):
        return _clone(text, tmp / "repo")
    path = Path(text).expanduser()
    if path.is_dir():
        return path
    if is_archive(path):
        return extract_zip(path, tmp / "unzipped")
    if path.is_file():
        return path
    raise SourceError(f"{what.capitalize()} не найден: {text}", code="source.not-found")


def _clone(url: str, target: Path) -> Path:
    """Неглубокий клон без тегов: для импорта нужна одна версия — текущее состояние ветки по умолчанию."""
    try:
        done = subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--no-tags", "--", url, str(target)], capture_output=True, text=True, timeout=CLONE_TIMEOUT_S)
    except FileNotFoundError as exc:
        raise SourceError("Не найден git: импорт из репозитория недоступен", code="source.git-missing") from exc
    except subprocess.TimeoutExpired as exc:
        raise SourceError(f"Репозиторий {redact_url(url)} не склонировался за {CLONE_TIMEOUT_S} с", code="source.timeout") from exc
    if done.returncode != 0:
        detail = redact_url(" ".join((done.stderr or done.stdout).split())[-400:])
        raise SourceError(f"Репозиторий {redact_url(url)} не склонировался: {detail or 'ошибка git'}", code="source.clone")
    return target


def extract_zip(archive: Path, target: Path, markers: Sequence[str] = ()) -> Path:
    """Распаковать архив в ``target`` и спуститься до содержимого: архив с одной папкой внутри папки — до неё
    (и до папки с манифестом, если указаны ``markers``). Пути внутри проверяются — без «..», абсолютных и дисков."""
    if target.exists():
        raise SourceError(f"Папка распаковки уже существует: {target}", code="source.exists")
    with zipfile.ZipFile(archive) as zipped:
        for name in zipped.namelist():
            parts = Path(name).parts
            if Path(name).is_absolute() or ".." in parts or ":" in name or name.startswith(("/", "\\")):
                raise SourceError(f"В архиве {archive.name} недопустимый путь: {name}", code="source.bad-archive")
        target.mkdir(parents=True)  # после проверки путей: битый архив не оставляет следов
        zipped.extractall(target)
    return descend(target, markers)


def descend(root: Path, markers: Sequence[str] = ()) -> Path:
    """Спуститься по одиночным папкам (архив «папка в папке»), пока не встретится файл из ``markers``."""
    current = root
    for _ in range(16):  # глубина обёрток больше не бывает — защита от зацикливания
        if markers and any((current / name).is_file() for name in markers):
            return current
        entries = [p for p in current.iterdir() if not p.name.startswith("__MACOSX") and not p.name.startswith(".")]
        if len(entries) != 1 or not entries[0].is_dir():
            return current
        current = entries[0]
    return current


def copy_tree(source: Path, target: Path) -> None:
    """Копировать папку (без служебных папок VCS) в новое место."""
    if target.exists():
        raise SourceError(f"Папка уже существует: {target}", code="source.exists")
    target.mkdir(parents=True)
    for item in _walk(source):
        relative = item.relative_to(source)
        if item.is_dir():
            (target / relative).mkdir(parents=True, exist_ok=True)
        else:
            (target / relative).parent.mkdir(parents=True, exist_ok=True)
            (target / relative).write_bytes(item.read_bytes())


def _walk(root: Path) -> Iterator[Path]:
    for item in sorted(root.iterdir()):
        if item.name in (".git", "__pycache__"):
            continue
        yield item
        if item.is_dir():
            yield from _walk(item)


def same_tree(first: Path, second: Path) -> bool:
    """Одинаковое ли содержимое двух папок (по относительным путям и байтам файлов)."""
    left = {p.relative_to(first).as_posix(): p for p in _walk(first) if p.is_file()}
    right = {p.relative_to(second).as_posix(): p for p in _walk(second) if p.is_file()}
    return left.keys() == right.keys() and all(left[name].read_bytes() == right[name].read_bytes() for name in left)


__all__ = ["SourceError", "copy_tree", "descend", "extract_zip", "fetched", "is_archive", "is_git_url", "needs_fetch", "redact_url", "same_tree"]
