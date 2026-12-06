"""Профили агентов (FR-ROLE-011, FR-EXT-004, FR-EXT-009) и профили разрешений с наследованием (FR-ROLE-016).

Профиль — папка ``profiles/<имя>/`` с ``PROFILE.md`` (инструкции; YAML-шапка необязательна) и/или ``profile.yaml``:
описание, алиас модели, инструменты, навыки, режим разрешений, лимиты, MCP-подключения и профиль разрешений.
Профиль создаёт агента с заданными ограничениями и используется ролями, субагентами и шагами «агент».
Ограничения профиля только сужают то, что разрешено сессией и фреймворками (I-09): инструментами меньше,
режим ниже, пути и сеть уже.

Профиль разрешений (``permissions``) — чтение / запись / запрет по путям (glob относительно рабочей области)
и сеть allow / deny; ``extends`` наследует другой профиль, наследник может только сузить.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from chebubryator3000.core.errors import Chebubryator3000Error, HumanOnly, NotFound, ValidationError
from chebubryator3000.core.events import Actor
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.paths import Home
from chebubryator3000.core.policy.model import MODE_LEVEL, MODES
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.timeutil import now

log = get_logger("profiles")

PROFILE_FILE = "PROFILE.md"
PROFILE_YAML = "profile.yaml"
PROFILE_FIELDS: frozenset[str] = frozenset({"name", "description", "instructions", "model", "model_alias", "alias", "tools", "skills", "permissions_mode", "permission_mode", "mode", "limits", "mcp", "permissions"})
LIMIT_KEYS: tuple[str, ...] = ("max_steps", "max_tokens", "max_money")
_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_FRONT = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.S)


class ProfileError(ValidationError):
    code = "profile.invalid"


def _names(value: Any, what: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ProfileError(f"«{what}» профиля должно быть списком строк", details={"errors": [{"field": what}]})
    return list(value)


# --- профиль разрешений ---------------------------------------------------------------------------------------------


@dataclass(slots=True)
class PermissionProfile:
    """Чтение / запись / запрет по путям и сеть allow / deny (FR-ROLE-016). ``None`` — не ограничено этим профилем."""

    read: list[str] | None = None
    write: list[str] | None = None
    deny: list[str] = field(default_factory=list)
    network_allow: list[str] | None = None
    network_deny: list[str] = field(default_factory=list)
    extends: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> PermissionProfile | None:
        if not data:
            return None
        paths = data.get("paths") or {}
        network = data.get("network") or {}
        return cls(
            read=_names(paths.get("read"), "paths.read") if paths.get("read") is not None else None,
            write=_names(paths.get("write"), "paths.write") if paths.get("write") is not None else None,
            deny=_names([*(paths.get("deny") or []), *(data.get("deny") or [])], "paths.deny"),
            network_allow=_names(network.get("allow"), "network.allow") if network.get("allow") is not None else None,
            network_deny=_names(network.get("deny"), "network.deny"),
            extends=str(data["extends"]) if data.get("extends") else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "paths": {"read": self.read, "write": self.write, "deny": list(self.deny)},
            "network": {"allow": self.network_allow, "deny": list(self.network_deny)},
            **({"extends": self.extends} if self.extends else {}),
        }

    def narrowed_by(self, child: PermissionProfile) -> PermissionProfile:
        """Наследник: списки родителя дополняются списками наследника, сеть — пересечение; расширить нельзя."""
        return PermissionProfile(
            read=_narrow(self.read, child.read),
            write=_narrow(self.write, child.write),
            deny=[*self.deny, *child.deny],
            network_allow=self.network_allow if child.network_allow is None else child.network_allow if self.network_allow is None else [host for host in self.network_allow if any(_same_host(host, other) for other in child.network_allow)],
            network_deny=[*self.network_deny, *child.network_deny],
            extends=self.extends or child.extends,
        )

    def ceilings(self) -> dict[str, Any]:
        """Потолки для движка политики (I-09): пути и сеть, которыми профиль сузил права сессии."""
        result: dict[str, Any] = {}
        if self.read is not None or self.write is not None or self.deny:
            result["paths"] = {"read": list(self.read or []), "write": list(self.write or []), "deny": list(self.deny), "read_restricted": self.read is not None, "write_restricted": self.write is not None}
        if self.network_allow is not None or self.network_deny:
            result["network_allow"] = list(self.network_allow) if self.network_allow is not None else None
            result["network_deny"] = list(self.network_deny)
        return result


def _narrow(parent: list[str] | None, child: list[str] | None) -> list[str] | None:
    if parent is None:
        return child
    if child is None:
        return parent
    return [*parent, *child]


def _same_host(host: str, pattern: str) -> bool:
    host, pattern = host.lower().lstrip("*."), pattern.lower().lstrip("*.")
    return host == pattern or host.endswith("." + pattern) or pattern.endswith("." + host)


# --- профиль агента --------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class AgentProfile:
    name: str
    description: str = ""
    instructions: str = ""
    model_alias: str | None = None
    tools: list[str] | None = None  # None — инструменты сессии; список — только эти
    skills: list[str] = field(default_factory=list)  # пусто — все навыки сессии
    permission_mode: str | None = None  # режим, в котором работает агент: ниже режима сессии — его право, выше — нет
    limits: dict[str, float] = field(default_factory=dict)
    mcp: list[dict[str, Any]] = field(default_factory=list)
    permissions: PermissionProfile | None = None
    path: str = ""
    source: str = "owner"  # owner | project | framework:<id>@<version> | api

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "model_alias": self.model_alias,
            "tools": self.tools,
            "skills": list(self.skills),
            "permission_mode": self.permission_mode,
            "limits": dict(self.limits),
            "mcp": [dict(server) for server in self.mcp],
            "permissions": self.permissions.to_dict() if self.permissions else None,
            "instructions_chars": len(self.instructions),
            "path": self.path,
            "source": self.source,
        }


def split_front_matter(text: str) -> tuple[dict[str, Any], str]:
    """YAML-шапка ``--- … ---`` и тело PROFILE.md (как у SKILL.md)."""
    match = _FRONT.match(text.lstrip("\ufeff"))
    if not match:
        return {}, text
    try:
        data = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise ProfileError(f"Шапка PROFILE.md не разобралась: {exc}") from exc
    return (data if isinstance(data, dict) else {}), match.group(2)


def build_profile(data: dict[str, Any], instructions: str, *, name: str, source: str, path: str = "") -> AgentProfile:
    """Собрать профиль из словаря настроек и инструкций; неизвестные поля и неверные значения — ошибка с местом."""
    errors: list[dict[str, Any]] = []
    for key in data:
        if key not in PROFILE_FIELDS:
            errors.append({"field": key, "problem": "неизвестное поле"})
    resolved = str(data.get("name") or name)
    if not _NAME.match(resolved):
        errors.append({"field": "name", "problem": "имя: строчные латиница, цифры и дефисы"})
    mode = data.get("permission_mode") or data.get("permissions_mode") or data.get("mode")
    if mode is not None and str(mode) not in MODES:
        errors.append({"field": "permission_mode", "problem": f"неизвестный режим «{mode}»", "allowed": list(MODES)})
    limits: dict[str, float] = {}
    for key, value in (data.get("limits") or {}).items():
        if key not in LIMIT_KEYS:
            errors.append({"field": f"limits.{key}", "problem": f"неизвестный лимит (допустимы: {', '.join(LIMIT_KEYS)})"})
        elif not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            errors.append({"field": f"limits.{key}", "problem": "лимит — положительное число"})
        else:
            limits[key] = float(value)
    mcp = data.get("mcp") or []
    if not isinstance(mcp, list) or not all(isinstance(server, dict) and server.get("name") for server in mcp):
        errors.append({"field": "mcp", "problem": "MCP-подключения: список объектов с именем (name)"})
        mcp = []
    if errors:
        raise ProfileError(f"Профиль «{resolved}» не прошёл проверку", details={"errors": errors})
    return AgentProfile(
        name=resolved,
        description=str(data.get("description") or ""),
        instructions=instructions.strip(),
        model_alias=str(data["model_alias"] or data["alias"] or data["model"]) if data.get("model_alias") or data.get("alias") or data.get("model") else None,
        tools=_names(data.get("tools"), "tools") if data.get("tools") is not None else None,
        skills=_names(data.get("skills"), "skills"),
        permission_mode=str(mode) if mode is not None else None,
        limits=limits,
        mcp=[dict(server) for server in mcp],
        permissions=PermissionProfile.from_dict(data.get("permissions")),
        path=path,
        source=source,
    )


def parse_profile(folder: Path, *, source: str = "owner") -> AgentProfile:
    """Профиль из папки: ``profile.yaml`` задаёт настройки, ``PROFILE.md`` — инструкции (шапка YAML — тоже настройки)."""
    data: dict[str, Any] = {}
    yaml_file, md_file = folder / PROFILE_YAML, folder / PROFILE_FILE
    if yaml_file.is_file():
        try:
            loaded = yaml.safe_load(yaml_file.read_text("utf-8"))
        except yaml.YAMLError as exc:
            raise ProfileError(f"{yaml_file.name}: ошибка YAML: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ProfileError(f"{yaml_file.name}: ожидается отображение (объект)")
        data = loaded
    instructions = ""
    if md_file.is_file():
        head, instructions = split_front_matter(md_file.read_text("utf-8"))
        data = {**head, **data}
    if not data and not instructions.strip():
        raise ProfileError(f"В папке профиля нет ни {PROFILE_YAML}, ни {PROFILE_FILE}: {folder}")
    return build_profile(data, instructions, name=folder.name, source=source, path=str(folder))


class ProfileService:
    """Профили агентов: реестр (создание через интерфейсы) и папки владельца и проекта (FR-ROLE-011, FR-EXT-009)."""

    def __init__(self, db: Database, *, home: Home | None = None) -> None:
        self.db = db
        self.home = home

    # --- папки ------------------------------------------------------------------------------------------------------
    def owner_dir(self) -> Path | None:
        return self.home.profiles_dir if self.home is not None else None

    def discover(self, root: Path | None = None, *, trusted: bool = False, extra: list[tuple[Path, str]] | None = None) -> dict[str, AgentProfile]:
        """Профили папок: владелец, расширения, затем (в доверенном проекте) ``.chebubryator3000/profiles``; проект важнее."""
        found: dict[str, AgentProfile] = {}
        roots: list[tuple[Path | None, str, bool]] = [(self.owner_dir(), "owner", True), *[(folder, source, True) for folder, source in extra or []], (Home.project_dir(root) / "profiles" if root is not None else None, "project", trusted)]
        for directory, source, allowed in roots:
            if directory is None or not allowed or not directory.is_dir():
                continue
            for folder in sorted(p for p in directory.iterdir() if p.is_dir()):
                try:
                    profile = parse_profile(folder, source=source)
                except Chebubryator3000Error as exc:
                    log.warning("Профиль не загружен", profile=folder.name, error=str(exc))
                    continue
                found[profile.name] = profile
        return found

    # --- реестр -----------------------------------------------------------------------------------------------------
    def register(self, profile: AgentProfile, *, by: Actor | None = None) -> AgentProfile:
        """Сохранить профиль в реестре (создание и правка — человек: профиль задаёт ограничения агента)."""
        self._human(by, "Создавать и менять профили агентов")
        if not _NAME.match(profile.name):
            raise ProfileError(f"Имя профиля «{profile.name}»: строчные латиница, цифры и дефисы")
        ts = now()
        row = self.db.one("SELECT id FROM agent_profiles WHERE name = ?", (profile.name,))
        self.db.execute(
            "INSERT INTO agent_profiles (id, name, description, instructions, model_alias, tools, skills, permission_mode, limits, source, permissions, mcp, path, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(name) DO UPDATE SET description = excluded.description, instructions = excluded.instructions, model_alias = excluded.model_alias,"
            " tools = excluded.tools, skills = excluded.skills, permission_mode = excluded.permission_mode, limits = excluded.limits, source = excluded.source,"
            " permissions = excluded.permissions, mcp = excluded.mcp, path = excluded.path, updated_at = excluded.updated_at",
            (
                str(row["id"]) if row else new_id("profile"), profile.name, profile.description, profile.instructions, profile.model_alias,
                json.dumps(profile.tools), json.dumps(profile.skills), profile.permission_mode or "", json.dumps(profile.limits), profile.source,
                json.dumps(profile.permissions.to_dict() if profile.permissions else {}), json.dumps(profile.mcp), profile.path, ts, ts,
            ),
        )
        return profile

    def remove(self, name: str, *, by: Actor | None = None) -> None:
        self._human(by, "Удалять профили агентов")
        if self.get(name) is None:
            raise NotFound(f"Профиль «{name}» не найден", code="profile.not-found")
        self.db.execute("DELETE FROM agent_profiles WHERE name = ?", (name,))

    def get(self, name: str) -> AgentProfile | None:
        row = self.db.one("SELECT * FROM agent_profiles WHERE name = ?", (name,))
        return _profile(row) if row else None

    def list(self) -> list[AgentProfile]:
        return [_profile(row) for row in self.db.query("SELECT * FROM agent_profiles ORDER BY name")]

    def load(self, source: str | Path, *, by: Actor | None = None) -> AgentProfile:
        """Зарегистрировать профиль из папки (или одного ``profile.yaml``) — копией в реестре."""
        path = Path(source)
        if path.is_dir():
            profile = parse_profile(path, source="owner")
        elif path.is_file():
            profile = build_profile(_read_yaml(path), "", name=path.stem, source="owner", path="")
        else:
            raise NotFound(f"Профиль не найден: {path}", code="profile.not-found")
        return self.register(replace(profile, path=str(path) if path.is_dir() else ""), by=by)

    @staticmethod
    def _human(by: Actor | None, what: str) -> None:
        if by is None or by.kind not in ("human", "system"):
            raise HumanOnly(f"{what} может только человек", code="policy.human-only")


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text("utf-8"))
    except yaml.YAMLError as exc:
        raise ProfileError(f"{path.name}: ошибка YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ProfileError(f"{path.name}: ожидается отображение (объект)")
    return data


def _profile(row: Any) -> AgentProfile:
    return AgentProfile(
        name=row["name"],
        description=row["description"] or "",
        instructions=row["instructions"] or "",
        model_alias=row["model_alias"],
        tools=json.loads(row["tools"]) if row["tools"] else None,
        skills=json.loads(row["skills"]) if row["skills"] else [],
        permission_mode=row["permission_mode"] if row["permission_mode"] in MODES else None,  # пусто — профиль не задаёт режим
        limits=json.loads(row["limits"]) if row["limits"] else {},
        mcp=json.loads(row["mcp"]) if row["mcp"] else [],
        permissions=PermissionProfile.from_dict(json.loads(row["permissions"]) if row["permissions"] else None),
        path=row["path"] or "",
        source=row["source"] or "api",
    )


def mode_ceiling(session_mode: str, profile_mode: str | None) -> str:
    """Режим хода: профиль может только понизить автономию сессии (I-09)."""
    if profile_mode is None:
        return session_mode
    return profile_mode if MODE_LEVEL.get(profile_mode, 99) < MODE_LEVEL.get(session_mode, 0) else session_mode


def apply_to_request(profile: AgentProfile | None, request: Any, *, session_mode: str) -> Any:
    """Наложить профиль на запрос хода: инструкции, алиас, инструменты, лимит шагов (только сужая)."""
    if profile is None:
        return request
    changes: dict[str, Any] = {}
    if not request.instructions and profile.instructions:
        changes["instructions"] = profile.instructions
    if not request.alias and profile.model_alias:
        changes["alias"] = profile.model_alias
    if profile.tools is not None:
        allowed = request.allowed_tools
        changes["allowed_tools"] = sorted(set(profile.tools)) if allowed is None else sorted(set(allowed) & set(profile.tools))
    if request.max_steps is None and profile.limits.get("max_steps"):
        changes["max_steps"] = int(profile.limits["max_steps"])
    return replace(request, **changes) if changes else request


__all__ = [
    "LIMIT_KEYS",
    "PROFILE_FIELDS",
    "PROFILE_FILE",
    "PROFILE_YAML",
    "AgentProfile",
    "PermissionProfile",
    "ProfileError",
    "ProfileService",
    "apply_to_request",
    "build_profile",
    "mode_ceiling",
    "parse_profile",
    "split_front_matter",
]
