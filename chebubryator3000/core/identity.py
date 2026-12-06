"""Идентичность и организация: субъекты, проекты, роли, привязки, профили агентов (ADR-0008).

Системный уровень — виды субъекта: ``human`` и ``agent`` (не класс Role). Возможности, доступные только человеку,
зашиты в ядре и не переопределяются фреймворком. Проектный уровень — роли (RBAC): права, права на задачи и шаги,
кардинальность; ``RoleBinding`` связывает субъекта с ролью в проекте.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chebubryator3000.core.errors import HumanOnly, NotFound
from chebubryator3000.core.events import Actor
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.paths import is_within
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.timeutil import now

OWNER_ID = "pr_owner"
SYSTEM_ID = "pr_system"
OWNER_ONLY: tuple[str, ...] = (
    "change_security_policy",
    "change_system_settings",
    "manage_secrets",
    "delete_audit",
)

# Возможности, доступные только человеку (FR-ROLE-002, I-05). Агент не получает их ни через роль, ни через фреймворк.
HUMAN_ONLY: tuple[str, ...] = (
    "approve_human_gate",
    "raise_autonomy",
    "change_security_policy",
    "change_system_settings",
    "confirm_trust",
    "manage_secrets",
    "delete_audit",
    "change_criteria",
    "install_system_framework",
)


@dataclass(slots=True)
class Principal:
    id: str
    kind: str  # human | agent | system
    display_name: str
    is_owner: bool = False
    contacts: dict[str, str] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def is_human(self) -> bool:
        return self.kind == "human"

    @property
    def is_agent(self) -> bool:
        return self.kind == "agent"

    def actor(self) -> Actor:
        return Actor(self.kind, self.id, self.display_name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "display_name": self.display_name,
            "is_owner": self.is_owner,
            "contacts": dict(self.contacts),
            "meta": dict(self.meta),
        }

    def require_human(self, capability: str) -> None:
        """Гейт человеческой возможности: агент отклоняется политикой, часть возможностей — только владельцу."""
        if not self.is_human:
            raise HumanOnly(
                f"«{capability}» — возможность, доступная только человеку (I-05)",
                code="policy.human-only",
                details={"capability": capability},
            )
        if capability in OWNER_ONLY and not self.is_owner:
            raise HumanOnly(
                f"«{capability}» — возможность, доступная только владельцу",
                code="policy.owner-only",
                details={"capability": capability},
            )


class IdentityService:
    def __init__(self, db: Database) -> None:
        self.db = db

    def ensure_defaults(self, owner_name: str = "Владелец") -> Principal:
        """Владелец (единственный человек с полными правами) и системный субъект."""
        ts = now()
        self.db.execute(
            "INSERT OR IGNORE INTO principals (id, kind, display_name, is_owner, meta, created_at) VALUES (?,?,?,?,?,?)",
            (OWNER_ID, "human", owner_name, 1, "{}", ts),
        )
        self.db.execute(
            "INSERT OR IGNORE INTO principals (id, kind, display_name, is_owner, meta, created_at) VALUES (?,?,?,?,?,?)",
            (SYSTEM_ID, "system", "chebubryator3000", 0, "{}", ts),
        )
        return self.get(OWNER_ID) or Principal(OWNER_ID, "human", owner_name, True)

    def owner(self) -> Principal:
        found = self.get(OWNER_ID)
        if found is None:
            return self.ensure_defaults()
        return found

    def system(self) -> Principal:
        found = self.get(SYSTEM_ID)
        return found if found is not None else self.ensure_defaults()

    def get(self, principal_id: str | None) -> Principal | None:
        row = self.db.one("SELECT * FROM principals WHERE id = ?", (principal_id,)) if principal_id else None
        return _principal(row) if row else None

    def get_or_unknown(self, principal_id: str | None) -> Principal:
        found = self.get(principal_id)
        return found or Principal(principal_id or "unknown", "agent", principal_id or "неизвестный субъект")

    def create_human(self, display_name: str, *, contacts: dict[str, str] | None = None, principal_id: str | None = None) -> Principal:
        principal_id = principal_id or new_id("principal")
        self.db.execute(
            "INSERT INTO principals (id, kind, display_name, is_owner, contacts, meta, created_at) VALUES (?,?,?,0,?,?,?)",
            (principal_id, "human", display_name, json.dumps(contacts or {}, ensure_ascii=False), "{}", now()),
        )
        return self.get(principal_id) or Principal(principal_id, "human", display_name, False, contacts or {})

    def create_agent(self, display_name: str, *, key: str, profile: str | None = None) -> Principal:
        """Субъект-агент профиля (идемпотентно по ``key``); каждый ход ссылается на него и на профиль."""
        existing = self.db.one("SELECT * FROM principals WHERE kind = 'agent' AND json_extract(meta, '$.key') = ?", (key,))
        if existing:
            return _principal(existing)
        principal_id = new_id("principal")
        self.db.execute(
            "INSERT INTO principals (id, kind, display_name, is_owner, contacts, meta, created_at) VALUES (?,?,?,0,'',?,?)",
            (principal_id, "agent", display_name, json.dumps({"key": key, "profile": profile}, ensure_ascii=False), now()),
        )
        return self.get(principal_id) or Principal(principal_id, "agent", display_name, False, meta={"key": key})

    def list(self, kind: str | None = None) -> list[Principal]:
        if kind:
            rows = self.db.query("SELECT * FROM principals WHERE kind = ? ORDER BY display_name", (kind,))
        else:
            rows = self.db.query("SELECT * FROM principals ORDER BY display_name")
        return [_principal(r) for r in rows]


def _principal(row: Any) -> Principal:
    return Principal(
        row["id"],
        row["kind"],
        row["display_name"],
        bool(row["is_owner"]),
        json.loads(row["contacts"] or "{}"),
        json.loads(row["meta"] or "{}"),
    )


# --- проекты ---------------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class Project:
    id: str
    name: str
    root: str
    description: str = ""
    settings: dict[str, Any] = field(default_factory=dict)
    trusted: bool = False
    created_at: float = 0.0

    def path(self) -> Path:
        return Path(self.root)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "root": self.root,
            "description": self.description,
            "settings": dict(self.settings),
            "trusted": self.trusted,
            "created_at": self.created_at,
        }


class ProjectService:
    def __init__(self, db: Database) -> None:
        self.db = db

    def register(self, root: str | Path, *, name: str | None = None, trusted: bool | None = None, description: str = "") -> Project:
        """Найти или зарегистрировать проект по корню (идемпотентно)."""
        resolved = str(Path(root).resolve())
        found = self.db.one("SELECT * FROM projects WHERE root = ?", (resolved,))
        if found:
            project = _project(found)
            if trusted is not None and trusted != project.trusted:
                return self.set_trusted(project.id, trusted, by="owner")
            return project
        project_id = new_id("project")
        self.db.execute(
            "INSERT INTO projects (id, name, root, description, settings, trusted, created_at) VALUES (?,?,?,?,?,?,?)",
            (project_id, name or Path(resolved).name or resolved, resolved, description, "{}", 1 if trusted else 0, now()),
        )
        return self.get(project_id) or Project(project_id, name or resolved, resolved)

    def get(self, project_id: str | None) -> Project | None:
        row = self.db.one("SELECT * FROM projects WHERE id = ?", (project_id,)) if project_id else None
        return _project(row) if row else None

    def list(self) -> list[Project]:
        return [_project(r) for r in self.db.query("SELECT * FROM projects ORDER BY name")]

    def resolve(self, cwd: str | Path) -> Project | None:
        """Проект, которому принадлежит каталог: самый глубокий зарегистрированный корень."""
        path = Path(cwd).resolve()
        best: Project | None = None
        for project in self.list():
            root = Path(project.root)
            if is_within(path, root) and (best is None or len(str(root)) > len(str(Path(best.root)))):
                best = project
        return best

    def ensure_for(self, cwd: str | Path) -> Project:
        """Проект для каталога: существующий или неявно зарегистрированный (для «спросить в любой папке»)."""
        return self.resolve(cwd) or self.register(cwd)

    def set_trusted(self, project_id: str, trusted: bool, *, by: Principal | str = OWNER_ID) -> Project:
        """Доверие к папке: только человек (FR-ROLE-009, FR-ROLE-002 ``confirm_trust``); снять доверие может кто угодно из людей."""
        principal = by if isinstance(by, Principal) else (self.get(str(by)) or Principal(str(by), "human", str(by), str(by) == OWNER_ID))
        if trusted:
            principal.require_human("confirm_trust")
        self.db.execute(
            "UPDATE projects SET trusted = ?, trusted_by = ?, trusted_at = ? WHERE id = ?",
            (1 if trusted else 0, principal.id, now(), project_id),
        )
        found = self.get(project_id)
        if found is None:
            raise NotFound(f"Проект {project_id} не найден")
        return found

    def update(self, project_id: str, **fields: Any) -> Project:
        allowed = {"name", "description", "settings"}
        sets, params = [], []
        for key, value in fields.items():
            if key in allowed:
                sets.append(f"{key} = ?")
                params.append(json.dumps(value, ensure_ascii=False) if key == "settings" else value)
        if sets:
            params.append(project_id)
            self.db.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id = ?", params)
        found = self.get(project_id)
        if found is None:
            raise NotFound(f"Проект {project_id} не найден")
        return found

    def needs_trust(self, project: Project, cwd: Path | None = None) -> bool:
        """Недоверенная папка содержит проектные ресурсы (``.chebubryator3000/``, чужой ``AGENTS.md``, навыки, хуки)?"""
        if project.trusted:
            return False
        root = Path(project.root)
        markers = [root / ".chebubryator3000", root / "AGENTS.md", root / "CLAUDE.md", root / ".claude", root / ".agents", root / ".mcp.json"]
        if cwd is not None and not is_within(cwd, root):
            markers += [cwd / ".chebubryator3000", cwd / "AGENTS.md"]
        return any(marker.exists() for marker in markers)


def _project(row: Any) -> Project:
    return Project(
        row["id"],
        row["name"],
        row["root"],
        row["description"],
        json.loads(row["settings"] or "{}"),
        bool(row["trusted"]),
        row["created_at"],
    )


# --- роли и привязки --------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class Role:
    id: str
    name: str
    description: str = ""
    principal_kind: str = "any"  # human | agent | any
    rights: list[str] = field(default_factory=list)
    task_rights: list[str] = field(default_factory=list)
    step_rights: list[str] = field(default_factory=list)
    cardinality: int | None = None
    isolation: str | None = None
    profile: str | None = None
    separation_from: list[str] = field(default_factory=list)
    source: str = "project"
    project_id: str | None = None

    def allows_principal(self, principal: Principal) -> bool:
        return self.principal_kind == "any" or self.principal_kind == principal.kind

    def allows_task(self, kind: str) -> bool:
        # «task_kinds» не заданы — роль берёт задачи любого типа; шаги ограничивает «may»/«steps»
        return not self.task_rights or "*" in self.task_rights or kind in self.task_rights

    def allows_step(self, step: str) -> bool:
        return not self.step_rights or "*" in self.step_rights or step in self.step_rights

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "principal_kind": self.principal_kind,
            "rights": list(self.rights),
            "task_rights": list(self.task_rights),
            "step_rights": list(self.step_rights),
            "cardinality": self.cardinality,
            "isolation": self.isolation,
            "profile": self.profile,
            "separation_from": list(self.separation_from),
            "source": self.source,
            "project_id": self.project_id,
        }

    @classmethod
    def from_dict(cls, name: str, data: dict[str, Any], *, project_id: str | None = None, source: str = "framework") -> Role:
        """Роль из манифеста фреймворка: ``roles.<name>``."""
        kind = data.get("principal", "any")
        return cls(
            # Идентификатор уникален для области и источника: одноимённые роли разных проектов и фреймворков не сталкиваются
            id=data.get("id") or f"role_{name}_{stable_hash([project_id, name, source], length=8)}",
            name=name,
            description=str(data.get("description", "")),
            principal_kind=kind,
            rights=list(data.get("may") or data.get("rights") or []),
            task_rights=list(data.get("task_kinds") or data.get("task_rights") or []),
            step_rights=list(data.get("steps") or data.get("step_rights") or data.get("may") or []),
            cardinality=data.get("cardinality"),
            isolation=data.get("isolation"),
            profile=data.get("profile"),
            separation_from=list(data.get("separation_from") or []),
            source=source,
            project_id=project_id,
        )


class RoleService:
    def __init__(self, db: Database) -> None:
        self.db = db

    def upsert(self, role: Role) -> Role:
        self.db.execute(
            "INSERT INTO roles (id, project_id, name, description, principal_kind, rights, task_rights, step_rights,"
            " cardinality, isolation, profile, separation_from, source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(id) DO UPDATE SET description = excluded.description,"  # идентификатор детерминирован: область + имя + источник
            " principal_kind = excluded.principal_kind, rights = excluded.rights, task_rights = excluded.task_rights,"
            " step_rights = excluded.step_rights, cardinality = excluded.cardinality, isolation = excluded.isolation,"
            " profile = excluded.profile, separation_from = excluded.separation_from, id = excluded.id",
            (
                role.id,
                role.project_id,
                role.name,
                role.description,
                role.principal_kind,
                json.dumps(role.rights),
                json.dumps(role.task_rights),
                json.dumps(role.step_rights),
                role.cardinality,
                role.isolation,
                role.profile,
                json.dumps(role.separation_from),
                role.source,
            ),
        )
        return role

    def get(self, project_id: str | None, name: str) -> Role | None:
        row = self.db.one(
            "SELECT * FROM roles WHERE name = ? AND (project_id IS ? OR project_id IS NULL) ORDER BY project_id IS NULL",
            (name, project_id),
        )
        return _role(row) if row else None

    def for_project(self, project_id: str | None) -> list[Role]:
        return [_role(r) for r in self.db.query("SELECT * FROM roles WHERE project_id IS ? OR project_id IS NULL ORDER BY name", (project_id,))]

    def bind(self, project_id: str, principal: Principal, role: Role) -> str:
        """Привязка «субъект ↔ роль» в проекте (FR-ROLE-004)."""
        if not role.allows_principal(principal):
            raise HumanOnly(
                f"Роль «{role.name}» не допускает субъекта вида «{principal.kind}»",
                code="role.principal-kind",
                details={"role": role.name},
            )
        binding_id = new_id("binding")
        self.db.execute(
            "INSERT OR IGNORE INTO role_bindings (id, project_id, principal_id, role_id, role_name, created_at) VALUES (?,?,?,?,?,?)",
            (binding_id, project_id, principal.id, role.id, role.name, now()),
        )
        return binding_id

    def bindings(self, project_id: str | None = None, principal_id: str | None = None) -> list[dict[str, Any]]:
        clauses, params = [], []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if principal_id:
            clauses.append("principal_id = ?")
            params.append(principal_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return [dict(r) for r in self.db.query(f"SELECT * FROM role_bindings{where}", params)]

    def roles_of(self, project_id: str | None, principal: Principal) -> list[Role]:
        """Роли субъекта в проекте; субъект без привязки прав роли не получает (FR-ROLE-004)."""
        names = [r["role_name"] for r in self.bindings(project_id, principal.id)]
        if principal.is_owner:
            names.append("owner")
        return [role for name in dict.fromkeys(names) if (role := self.get(project_id, name)) is not None]

    def can_take(self, project_id: str | None, principal: Principal, task_kind: str, *, step: str | None = None) -> bool:
        """Право на задачу (и шаг): ядро отклоняет назначение без права (FR-ROLE-005, I-10)."""
        roles = self.roles_of(project_id, principal)
        if not roles:
            return principal.is_owner or principal.is_human
        return any(r.allows_task(task_kind) and (step is None or r.allows_step(step)) for r in roles)

    def independent_reviewer(self, project_id: str | None, author: Principal, reviewer: Principal) -> bool:
        """Разделение обязанностей: исполнитель и проверяющий — разные субъекты разных ролей (I-11, FR-ROLE-006)."""
        if author.id == reviewer.id:
            return False
        author_roles = {r.name for r in self.roles_of(project_id, author)}
        reviewer_roles = self.roles_of(project_id, reviewer)
        names = {r.name for r in reviewer_roles}
        for role in reviewer_roles:
            if role.name in author_roles:
                return False  # проверяющий держит роль исполнителя
            if (names - {role.name}) & set(role.separation_from):
                return False  # роль требует отделяться от другой роли этого же субъекта
        return True


def _role(row: Any) -> Role:
    return Role(
        row["id"],
        row["name"],
        row["description"],
        row["principal_kind"],
        json.loads(row["rights"] or "[]"),
        json.loads(row["task_rights"] or "[]"),
        json.loads(row["step_rights"] or "[]"),
        row["cardinality"],
        row["isolation"],
        row["profile"],
        json.loads(row["separation_from"] or "[]"),
        row["source"],
        row["project_id"],
    )
