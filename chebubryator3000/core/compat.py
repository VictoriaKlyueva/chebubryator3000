"""Импорт определений других харнессов (FR-EXT-010; ADR-0013): агенты, навыки, правила и хуки конвертацией полей
собираются в расширение chebubryator3000 — дальше его просматривают и устанавливают как любое другое (FR-EXT-006).

``SKILL.md`` — общий стандарт, навыки переносятся как есть. Агенты (``.claude/agents/*.md``, ``.cursor/agents``)
становятся профилями агентов: имя, описание, инструкции и инструменты — по таблице соответствия имён; модель не
переносится (алиасы у каждого харнесса свои). Правила (``.cursor/rules/*.mdc``, ``.claude/rules/*.md``) становятся
фреймворком из инструкций. Хуки из ``.claude/settings.json`` — файлом хуков распространённого контракта.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import yaml

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.profiles import split_front_matter

HARNESS_DIRS: tuple[str, ...] = (".claude", ".cursor", ".codex", ".windsurf", ".opencode")
SKILL_DIRS: tuple[str, ...] = ("skills", ".agents/skills", ".claude/skills", ".cursor/skills")  # навыки других харнессов переносятся как есть (FR-EXT-008, FR-EXT-013)
RULE_DIRS: tuple[tuple[str, str], ...] = ((".cursor", "*.mdc"), (".cursor", "*.md"), (".claude", "*.md"), (".windsurf", "*.md"))
NAME_PATTERN = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
_SLUG = re.compile(r"[^a-z0-9-]+")

# Имена инструментов других харнессов → инструменты chebubryator3000 (без учёта регистра).
TOOL_ALIASES: dict[str, str] = {
    "read": "fs_read",
    "grep": "grep",
    "glob": "glob",
    "ls": "fs_tree",
    "tree": "fs_tree",
    "write": "fs_write",
    "edit": "fs_edit",
    "multiedit": "fs_edit",
    "notebookedit": "fs_edit",
    "bash": "shell",
    "powershell": "shell",
    "runterminalcmd": "shell",
    "task": "agent",
    "agent": "agent",
    "todowrite": "plan",
    "webfetch": "web_fetch",
    "websearch": "web_search",
    "skill": "skill",
}


class CompatError(Chebubryator3000Error):
    """Определения другого харнесса не читаются или не собираются в расширение."""

    code = "compat.import"


def convert(source: str | Path, target: str | Path, *, name: str) -> dict[str, Any]:
    """Собрать расширение из определений другого харнесса в папке ``source``; вернуть отчёт — что перенесено и что
    пропущено (с причиной). Расширение не устанавливается: его сводку владелец смотрит как обычно."""
    root = Path(source)
    if not root.is_dir():
        raise CompatError(f"Папка с определениями не найдена: {source}", code="compat.not-found")
    if not NAME_PATTERN.match(name):
        raise CompatError(f"Имя расширения «{name}»: строчные латиница, цифры и дефисы, от 2 символов")
    destination = Path(target)
    if destination.exists() and any(destination.iterdir()):
        raise CompatError(f"Папка назначения не пуста: {destination}", code="compat.target-exists")
    destination.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"path": str(destination), "profiles": [], "skills": [], "rules": [], "hooks": [], "skipped": []}
    _skills(root, destination, report)
    _agents(root, destination, report)
    _rules(root, destination, report)
    _hooks(root, destination, report)
    counts = ", ".join(f"{len(report[key])} {label}" for key, label in (("profiles", "агентов"), ("skills", "навыков"), ("rules", "правил"), ("hooks", "хуков")) if report[key])
    _write_yaml(destination / "plugin.yaml", {"name": name, "version": "1.0.0", "description": f"Импорт определений из {root.name}: {counts or 'ничего не найдено'}"})
    return report


# --- навыки -------------------------------------------------------------------------------------------------------------


def _skills(root: Path, target: Path, report: dict[str, Any]) -> None:
    seen: set[str] = set()
    for relative in SKILL_DIRS:
        directory = root / relative
        if not directory.is_dir():
            continue
        for folder in sorted(directory.iterdir()):
            if not folder.is_dir() or not (folder / "SKILL.md").is_file():
                continue
            if folder.name in seen:
                report["skipped"].append({"what": f"навык {relative}/{folder.name}", "why": "навык с таким именем уже перенесён"})
                continue
            seen.add(folder.name)
            shutil.copytree(folder, target / "skills" / folder.name, ignore=shutil.ignore_patterns(".git", "__pycache__"))
            report["skills"].append(folder.name)


# --- агенты → профили ---------------------------------------------------------------------------------------------------


def _agents(root: Path, target: Path, report: dict[str, Any]) -> None:
    for harness in HARNESS_DIRS:
        directory = root / harness / "agents"
        if not directory.is_dir():
            continue
        for file in sorted(directory.glob("*.md")):
            head, body = split_front_matter(file.read_text("utf-8"))
            slug = _slug(str(head.get("name") or file.stem))
            if not NAME_PATTERN.match(slug):
                report["skipped"].append({"what": f"агент {harness}/agents/{file.name}", "why": "имя не приводится к допустимому"})
                continue
            tools, dropped = _tools(head.get("tools"))
            if dropped:
                report["skipped"].append({"what": f"инструменты агента {slug}", "why": "нет соответствия: " + ", ".join(dropped)})
            profile: dict[str, Any] = {"name": slug, "description": str(head.get("description") or "").strip()}
            if tools is not None:
                profile["tools"] = tools
            if isinstance(head.get("skills"), list) and head["skills"]:
                profile["skills"] = [str(item) for item in head["skills"]]
            folder = target / "profiles" / slug
            folder.mkdir(parents=True)
            (folder / "PROFILE.md").write_text(_front_matter(profile) + body.strip() + "\n", encoding="utf-8", newline="\n")
            report["profiles"].append(slug)


def _tools(value: Any) -> tuple[list[str] | None, list[str]]:
    """Инструменты агента в терминах chebubryator3000; ``None`` — ограничений не было. Вторым — имена без соответствия."""
    if value is None or value == "":
        return None, []
    if isinstance(value, dict):
        names = [str(key) for key, enabled in value.items() if enabled]
    elif isinstance(value, list):
        names = [str(item) for item in value]
    else:
        names = re.split(r"[,\s]+", str(value))
    mapped: set[str] = set()
    dropped: list[str] = []
    for name in filter(None, (item.strip() for item in names)):
        found = TOOL_ALIASES.get(name.lower())
        if found:
            mapped.add(found)
        else:
            dropped.append(name)
    return (sorted(mapped) or None), dropped


def _slug(text: str) -> str:
    slug = _SLUG.sub("-", text.lower()).strip("-")
    return slug if len(slug) >= 2 else ""


def _front_matter(data: dict[str, Any]) -> str:
    return "---\n" + yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False).rstrip("\n") + "\n---\n"


# --- правила → фреймворк -------------------------------------------------------------------------------------------------


def _rules(root: Path, target: Path, report: dict[str, Any]) -> None:
    rules: list[dict[str, Any]] = []
    for harness, pattern in RULE_DIRS:
        for file in sorted((root / harness / "rules").glob(pattern)):
            head, body = split_front_matter(file.read_text("utf-8"))
            if not body.strip():
                continue
            title = str(head.get("description") or file.stem).strip()[:200]
            globs = head.get("globs") or head.get("paths")
            if isinstance(globs, list):
                globs = ", ".join(str(item) for item in globs)
            text = (f"Относится к файлам: {globs}.\n\n" if globs else "") + body.strip()
            rules.append({"kind": "instruction", "scope": "session", "title": title, "text": text[:8000]})
    if rules:
        folder = target / "frameworks" / "imported-rules"
        folder.mkdir(parents=True)
        _write_yaml(folder / "framework.yaml", {"id": "imported-rules", "name": "Правила проекта", "version": "1.0.0", "description": "Инструкции, перенесённые из правил другого харнесса", "allowed_scopes": ["project", "session"], "rules": rules})
        report["rules"] = [rule["title"] for rule in rules]


# --- хуки ---------------------------------------------------------------------------------------------------------------


def _hooks(root: Path, target: Path, report: dict[str, Any]) -> None:
    converted: dict[str, list[dict[str, Any]]] = {}
    for name in ("settings.json", "settings.local.json"):
        file = root / ".claude" / name
        if not file.is_file():
            continue
        try:
            settings = json.loads(file.read_text("utf-8"))
        except ValueError as exc:
            report["skipped"].append({"what": f".claude/{name}", "why": f"не разбирается: {exc}"})
            continue
        for event, entries in (settings.get("hooks") or {}).items():
            for entry in entries if isinstance(entries, list) else []:
                if not isinstance(entry, dict):
                    continue
                for hook in entry.get("hooks") or []:
                    if not isinstance(hook, dict) or hook.get("type", "command") != "command" or not hook.get("command"):
                        report["skipped"].append({"what": f"хук {event}", "why": "переносятся только команды"})
                        continue
                    command = str(hook["command"]).replace("$CLAUDE_PROJECT_DIR", ".")  # корень проекта — рабочая папка хука
                    item: dict[str, Any] = {"command": command}
                    if hook.get("timeout"):
                        item["timeout_s"] = float(hook["timeout"])
                    converted.setdefault(str(event), []).append({"matcher": _matcher(str(entry.get("matcher") or "")), "hooks": [item]})
                    report["hooks"].append(f"{event}: {command}")
    if converted:
        folder = target / "hooks"
        folder.mkdir(parents=True)
        (folder / "hooks.json").write_text(json.dumps({"hooks": converted}, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")


def _matcher(text: str) -> str:
    """``Bash`` → ``shell``; ``Bash(git push:*)`` → ``shell`` (образец аргументов в хуках не выражается)."""
    name = text.partition("(")[0].strip()
    return TOOL_ALIASES.get(name.lower(), name)


def _write_yaml(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False, width=200), encoding="utf-8", newline="\n")


__all__ = ["HARNESS_DIRS", "TOOL_ALIASES", "CompatError", "convert"]
