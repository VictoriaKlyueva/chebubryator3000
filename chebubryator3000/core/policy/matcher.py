"""Сопоставление правила с вызовом: инструмент, пути, команда, домен, аргументы, шаг (без вызовов модели)."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from chebubryator3000.core.policy.commands import match_command
from chebubryator3000.core.policy.model import PermissionRule, PolicyRequest
from chebubryator3000.core.tools.gitignore import translate_glob


def matches_tool(patterns: list[str] | None, request: PolicyRequest) -> bool:
    if not patterns or patterns in (["*"], ["all"]):
        return True
    for pattern in patterns:
        if pattern.startswith("class:"):  # class:execute — любой инструмент этого класса риска
            if request.risk_class == pattern.split(":", 1)[1]:
                return True
        elif pattern.startswith("effect:"):  # effect:destroy — любой инструмент с таким эффектом
            if request.aspects.effect == pattern.split(":", 1)[1]:
                return True
        elif pattern.startswith("ns:"):  # ns:github — пространство имён инструментов коннектора
            if request.tool.startswith(pattern.split(":", 1)[1] + "__") or request.tool.startswith(pattern.split(":", 1)[1] + "_"):
                return True
        elif fnmatch.fnmatchcase(request.tool, pattern) or request.tool == pattern:
            return True
    return False


def name_matches(name: str, patterns: list[str] | None) -> bool:
    """Имя инструмента входит в список-шаблоны (``jira_*`` открывает инструменты коннектора); ``None`` — ограничений нет."""
    return patterns is None or any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def _path_globs(patterns: list[str], path: str, workspace: Path) -> bool:
    """Шаблон пути сравнивается (без учёта регистра) с абсолютным и относительным путём; без «/» — ещё и с именем."""
    text = path.replace("\\", "/")
    relative: str | None = None
    try:
        relative = Path(path).resolve().relative_to(workspace.resolve()).as_posix()
    except (ValueError, OSError):
        relative = None
    for pattern in patterns:
        clean = pattern.strip().strip("/").lower()
        regex = re.compile("(?:" + translate_glob(clean) + ")$")
        targets = [text.lower()] + ([relative.lower()] if relative else [])
        if "/" not in clean:
            targets.append(text.rsplit("/", 1)[-1].lower())
        if any(regex.match(target) for target in targets):
            return True
    return False


def matches_paths(patterns: list[str] | None, request: PolicyRequest, workspace: Path) -> bool:
    if not patterns:
        return True
    if not request.aspects.paths:
        return False  # у правила есть пути, а у вызова их нет — правило про другое
    return any(_path_globs(patterns, path, workspace) for path in request.aspects.paths)


def path_matches(patterns: list[str], path: str, workspace: Path) -> bool:
    """Соответствует ли путь (абсолютный или относительно рабочей области) одному из glob-шаблонов."""
    return _path_globs(patterns, path, workspace)


def path_ceiling(ceiling: dict[str, Any], path: str, workspace: Path, *, write: bool) -> str | None:
    """Вердикт профиля разрешений для пути (FR-ROLE-016): текст запрета или ``None``.

    Профиль только сужает: ``deny`` закрывает путь целиком; ``write`` ограничивает запись, ``read`` — чтение
    (то, что разрешено писать, читать можно). Отсутствующий список означает «не ограничено профилем».
    """
    if not ceiling:
        return None
    if ceiling.get("deny") and _path_globs(ceiling["deny"], path, workspace):
        return f"Путь {path} закрыт профилем агента"
    writable = ceiling.get("write") or []
    if write and ceiling.get("write_restricted") and not _path_globs(writable, path, workspace):
        return f"Запись в {path} вне путей, разрешённых профилем агента"
    if ceiling.get("read_restricted") and not _path_globs([*(ceiling.get("read") or []), *writable], path, workspace):
        return f"Чтение {path} вне путей, разрешённых профилем агента"
    return None


def matches_domains(patterns: list[str] | None, request: PolicyRequest) -> bool:
    if not patterns:
        return True
    if not request.aspects.domains:
        return False
    for domain in request.aspects.domains:
        host = domain.lower()
        if ":" in host:
            host = urlparse(host if "//" in host else "//" + host).hostname or host
        for pattern in patterns:
            pattern = pattern.lower().lstrip("*.")
            if host == pattern or host.endswith("." + pattern):
                return True
    return False


def matches_args(patterns: dict[str, str] | None, request: PolicyRequest) -> bool:
    if not patterns:
        return True
    for key, pattern in patterns.items():
        value = request.args.get(key)
        if value is None or not fnmatch.fnmatchcase(str(value), pattern):
            return False
    return True


def rule_matches(rule: PermissionRule, request: PolicyRequest, workspace: Path) -> bool:
    """Подходит ли правило к вызову. Правило без условий действует на всё своего вида доступа."""
    if rule.actor_kinds and request.actor_kind not in rule.actor_kinds:
        return False
    if rule.except_steps and request.step in rule.except_steps:
        return False
    if rule.mode and rule.mode != request.access:
        return False
    if not matches_tool(rule.tools, request):
        return False
    if rule.commands:
        if not request.aspects.command or not any(match_command(p, request.aspects.command) for p in rule.commands):
            return False
    if not matches_paths(rule.paths, request, workspace):
        return False
    if not matches_domains(rule.domains, request):
        return False
    return matches_args(rule.match, request)


def describe(rule: PermissionRule) -> str:
    """Строка вида «deny shell: git push* (кроме шага archive)»."""
    parts = [rule.effect]
    if rule.tools:
        parts.append(",".join(rule.tools))
    if rule.mode:
        parts.append(f"[{rule.mode}]")
    if rule.paths:
        parts.append(",".join(rule.paths))
    if rule.commands:
        parts.append(",".join(rule.commands))
    if rule.domains:
        parts.append(",".join(rule.domains))
    if rule.match:
        parts.append(",".join(f"{k}={v}" for k, v in rule.match.items()))
    if rule.except_steps:
        parts.append(f"кроме шагов {','.join(rule.except_steps)}")
    title = f"«{rule.title}» " if rule.title else ""
    return f"{title}{' '.join(parts)}"
