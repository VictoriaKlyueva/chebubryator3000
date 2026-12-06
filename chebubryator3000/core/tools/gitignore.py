"""``.gitignore``: собственный разбор и сопоставление (для дерева каталога и поиска, FR-CORE-020, FR-CORE-021).

Семантика git: ``!`` — отрицание, ``/`` в начале — привязка к каталогу файла, ``/`` в конце — только каталоги,
``*`` не пересекает ``/``, ``**`` пересекает; последнее подходящее правило побеждает; более глубокий ``.gitignore``
имеет приоритет над вышележащим.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class IgnoreRule:
    path_regex: re.Pattern[str] | None  # для шаблонов с «/»: применяется к пути относительно каталога .gitignore
    name_regex: re.Pattern[str] | None  # для шаблонов без «/»: применяется к имени элемента на любом уровне
    negate: bool
    dir_only: bool
    source: str


def translate_glob(pattern: str) -> str:
    """Шаблон gitignore → тело регулярного выражения."""
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if pattern.startswith("**", i):
                j = i + 2
                if pattern.startswith("/", j):
                    out.append("(?:.*/)?")
                    i = j + 1
                else:
                    out.append(".*")
                    i = j
                continue
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in "!^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append("\\[")
                i += 1
            else:
                body = pattern[i + 1 : j]
                body = ("\\]" if body.startswith("]") else body).replace("\\", "\\\\")
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body + "]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


def parse_line(line: str, source: str = "") -> IgnoreRule | None:
    """Одна строка ``.gitignore`` → правило (``None`` для пустых строк и комментариев)."""
    raw = line.rstrip("\n").rstrip("\r")
    if not raw.strip() or raw.lstrip().startswith("#"):
        return None
    text = raw.strip()
    negated = text.startswith("!")
    if negated:
        text = text[1:]
    if text.startswith("\\!") or text.startswith("\\#"):
        text = text[1:]
    dir_only = text.endswith("/")
    text = text.rstrip("/")
    anchored = text.startswith("/") or ("/" in text and not text.startswith("**/"))
    if text.startswith("/"):
        text = text.lstrip("/")
    if text.startswith("**/"):
        text = text[3:]
        anchored = False
    if not text:
        return None
    body = _translate(text)
    if anchored:
        path_regex = re.compile(r"^" + body + r"(?:/.*)?$")
        return IgnoreRule(path_regex, None, negated, dir_only, source)
    return IgnoreRule(None, re.compile(r"^" + body + r"$"), negated, dir_only, source)


class GitIgnore:
    def __init__(self, root: Path, *, extra: tuple[str, ...] = (".git/",)) -> None:
        self.root = root.resolve()
        self._cache: dict[Path, list[IgnoreRule]] = {}
        self._builtin = [rule for rule in (parse_line(p, "<встроенные>") for p in extra) if rule is not None]

    def _rules_for(self, directory: Path) -> list[IgnoreRule]:
        cached = self._cache.get(directory)
        if cached is not None:
            return cached
        path = directory / ".gitignore"
        rules: list[IgnoreRule] = []
        if path.is_file():
            try:
                lines = path.read_text("utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
            rules = [rule for rule in (parse_line(line, str(path)) for line in lines) if rule is not None]
        self._cache[directory] = rules
        return rules

    def is_ignored(self, path: Path, *, is_dir: bool | None = None) -> bool:
        """Игнорируется ли путь: путь игнорируется, если игнорируется он сам или любой его каталог-предок."""
        resolved = path.resolve()
        try:
            parts = resolved.relative_to(self.root).parts
        except ValueError:
            return False  # вне корня решает вызывающий
        if is_dir is None:
            try:
                is_dir = resolved.is_dir()
            except OSError:
                is_dir = False
        for depth in range(1, len(parts) + 1):
            if self._ignored_at(parts[:depth], is_dir or depth < len(parts)):
                return True
        return False

    def _ignored_at(self, parts: tuple[str, ...], is_dir: bool) -> bool:
        """Вердикт для одного элемента: последний совпавший правило побеждает внутри файла; глубже — важнее."""
        relative = "/".join(parts)
        name = parts[-1]
        levels: list[list[IgnoreRule]] = [self._builtin, self._rules_for(self.root)]
        directory = self.root
        for part in parts[:-1]:
            directory = directory / part
            levels.append(self._rules_for(directory))
        verdict = False
        for rules in levels:
            decision: bool | None = None
            for rule in rules:
                if rule.dir_only and not is_dir:
                    continue
                matched = bool(rule.path_regex.match(relative)) if rule.path_regex is not None else bool(rule.name_regex and rule.name_regex.match(name))
                if matched:
                    decision = not rule.negate
            if decision is not None:
                verdict = decision
        return verdict


_translate = translate_glob  # прежнее имя
