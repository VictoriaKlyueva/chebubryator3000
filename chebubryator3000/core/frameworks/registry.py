"""Реестр фреймворков: жизненный цикл, версии, установки по областям, доверие и эффективные правила сессии (FR-FW-004,
FR-FW-005, FR-FW-006, FR-FW-007, FR-FW-008, FR-FW-009, FR-FW-010, FR-FW-011, FR-FW-012, FR-FW-015, FR-FW-016).

Жизненный цикл: черновик → валидация → активен (после подтверждения владельцем) → отключён / архив; новая версия снова
начинается с черновика. Область действия — параметр установки: system → project → session; сессия фиксирует версии
активных фреймворков и продолжает работать с ними, пока установка не снята. Правила нескольких фреймворков попада-
ют в движок политики с областью и источником — порядок и потолки разрешает он.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chebubryator3000.core.errors import Chebubryator3000Error, HumanOnly, NotFound
from chebubryator3000.core.events import Actor, EventLog
from chebubryator3000.core.frameworks.manifest import Bundle, ManifestError, Violation, content_hash, load_bundle, render, resolve_parameters, schema_outline, trust_summary
from chebubryator3000.core.frameworks.presets import builtin_manifests
from chebubryator3000.core.frameworks.validate import validate
from chebubryator3000.core.identity import Role
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.paths import Home
from chebubryator3000.core.policy.matcher import describe
from chebubryator3000.core.policy.model import PermissionRule
from chebubryator3000.core.sources import fetched, needs_fetch, same_tree
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.timeutil import now

log = get_logger("frameworks")

SYSTEM, PROJECT, SESSION = "system", "project", "session"
SCOPES: tuple[str, ...] = (SYSTEM, PROJECT, SESSION)
SCOPE_RANK: dict[str, int] = {SYSTEM: 0, PROJECT: 1, SESSION: 2}

DRAFT, VALIDATED, ACTIVE, DISABLED, ARCHIVED = "draft", "validated", "active", "disabled", "archived"
UNTRUSTED, TRUSTED = "untrusted", "trusted"
# Статусы версий: сохранена (черновик) → проверена → действует → сменена другой. Действующая версия фреймворка
# не меняется от регистрации новой: сессии продолжают с прежней, пока человек не проверит и не активирует новую.
SAVED, SUPERSEDED = "saved", "superseded"
PENDING_STATUSES: tuple[str, ...] = (SAVED, VALIDATED)

SYSTEM_ACTOR = Actor("system", "pr_system", "chebubryator3000")
FRAMEWORK_SOURCE = "framework:{}@{}"
SYNTHESIS_REPAIRS = 2  # сколько раз черновик с нарушениями возвращается модели на исправление
SYNTHESIS_FEEDBACK = 40  # сколько нарушений модель получает за один раз
_APPEND_LISTS: tuple[str, ...] = ("rules", "hooks")
_NAMED_SECTIONS: tuple[str, ...] = ("parameters", "schemas", "roles", "task_kinds", "validators", "deciders", "procedures")


def merge_manifests(parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
    """``extends`` (FR-FW-010): ребёнок наследует всё родителя и переопределяет по частям. Именованные разделы
    (роли, процедуры, валидаторы…) сливаются по имени элемента — одноимённый берётся из ребёнка; настройки агентности
    и контроля — по полю; правила и хуки ребёнка дописываются после родительских; остальные ключи заменяются."""
    merged: dict[str, Any] = {key: value for key, value in parent.items() if key not in ("id", "name", "version", "extends")}
    for key, value in child.items():
        inherited = parent.get(key)
        if key in _APPEND_LISTS:
            merged[key] = [*(inherited or []), *(value or [])]
        elif key in _NAMED_SECTIONS and isinstance(value, dict) and isinstance(inherited, dict):
            merged[key] = {**inherited, **value}
        elif key in ("agency", "control") and isinstance(value, dict) and isinstance(inherited, dict):
            merged[key] = _by_field(inherited, value)
        elif key == "resources" and isinstance(value, dict) and isinstance(inherited, dict):
            merged[key] = _resources(inherited, value)
        else:
            merged[key] = value
    return merged


def _by_field(parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
    merged = {**parent, **child}
    for key, value in child.items():
        if isinstance(value, dict) and isinstance(parent.get(key), dict):
            merged[key] = {**parent[key], **value}
    return merged


def _resources(parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
    merged = {**parent, **child}
    for key in ("skills", "profiles", "connectors"):
        if key in child:
            merged[key] = list(dict.fromkeys([*(parent.get(key) or []), *(child.get(key) or [])]))
    if parent.get("mcp") or child.get("mcp"):
        servers = {str(server.get("name")): server for server in [*(parent.get("mcp") or []), *(child.get("mcp") or [])]}
        merged["mcp"] = list(servers.values())
    if parent.get("blueprints") or child.get("blueprints"):
        merged["blueprints"] = {**_by_field({}, parent.get("blueprints") or {}), **(child.get("blueprints") or {})}
    if parent.get("tools") or child.get("tools"):
        tools = {**(parent.get("tools") or {}), **(child.get("tools") or {})}
        if (parent.get("tools") or {}).get("allow") is not None and (child.get("tools") or {}).get("allow") is not None:
            tools["allow"] = sorted(set(parent["tools"]["allow"]) & set(child["tools"]["allow"]))  # наследник только сужает
        merged["tools"] = tools
    return merged


@dataclass(slots=True)
class Framework:
    id: str
    name: str
    current_version: str
    status: str
    trust: str
    path: str
    allowed_scopes: list[str]
    extends: str
    trusted_by: str | None = None
    trusted_at: float | None = None
    created_at: float = 0.0
    updated_at: float = 0.0

    @property
    def is_active(self) -> bool:
        return self.status == ACTIVE and self.trust == TRUSTED

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "current_version": self.current_version, "status": self.status, "trust": self.trust, "path": self.path, "allowed_scopes": list(self.allowed_scopes), "extends": self.extends, "trusted_by": self.trusted_by, "trusted_at": self.trusted_at, "created_at": self.created_at, "updated_at": self.updated_at}


@dataclass(slots=True)
class Installation:
    id: str
    framework_id: str
    version: str
    scope: str
    scope_ref: str
    priority: int
    enabled: bool
    params: dict[str, Any]
    installed_by: str
    installed_at: float
    trial: bool = False  # пробная установка проверенного черновика на сессию оценки (FR-FW-023)

    def to_dict(self) -> dict[str, Any]:
        return {"installation_id": self.id, "framework_id": self.framework_id, "version": self.version, "scope": self.scope, "scope_ref": self.scope_ref, "priority": self.priority, "enabled": self.enabled, "params": dict(self.params), "installed_by": self.installed_by, "installed_at": self.installed_at, **({"trial": True} if self.trial else {})}


@dataclass(slots=True)
class EffectiveFramework:
    """Фреймворк, действующий в сессии: установка, манифест с подставленными параметрами и папка бандла.

    ``version`` — та, с которой работает сессия (зафиксированная ранее), а не обязательно текущая версия установки."""

    installation: Installation
    version: str
    manifest: dict[str, Any]
    path: Path | None = None

    @property
    def ref(self) -> str:
        return f"{self.manifest.get('id')}@{self.version}"

    @property
    def source(self) -> str:
        return FRAMEWORK_SOURCE.format(self.manifest.get("id"), self.version)

    def instructions(self) -> str:
        file = (self.path / "FRAMEWORK.md") if self.path is not None else None
        return file.read_text("utf-8") if file is not None and file.is_file() else ""

    def skills_dir(self) -> Path | None:
        directory = (self.path / "skills") if self.path is not None else None
        return directory if directory is not None and directory.is_dir() else None

    def profile_dir(self, name: str) -> Path | None:
        """Папка профиля агента из бандла (FR-EXT-009): ``profiles/<имя>/`` с PROFILE.md и profile.yaml."""
        directory = (self.path / "profiles" / name) if self.path is not None else None
        return directory if directory is not None and directory.is_dir() else None


class FrameworkRegistry:
    def __init__(self, db: Database, *, home: Home | None = None, events: EventLog | None = None, audit: Any = None, sessions: Any = None, skills_provider: Any = None) -> None:
        self.db = db
        self.home = home
        self.events = events
        self.audit = audit
        self.sessions = sessions
        self.skills_provider = skills_provider  # callable → set[str]: имена установленных навыков
        self.roles: Any = None  # RoleService: роли фреймворка попадают в хранилище ролей области установки
        self.agent_principal: Any = None  # callable → Principal: субъект ядра, которому достаются роли агентов
        self._warned: set[str] = set()
        self._trials: set[str] = set()  # пробные установки живут только в памяти процесса — до конца попытки оценки
        self.db.execute("DELETE FROM installations WHERE trial = 1")

    # --- журнал --------------------------------------------------------------------------------------------------
    def _journal(self, kind: str, framework_id: str, actor: Actor, **extra: Any) -> None:
        if self.events is not None:
            self.events.append("framework", "", actor, {"kind": kind, "framework_id": framework_id, **extra})
        if self.audit is not None:
            self.audit.record(f"framework.{kind}", actor=actor, object=framework_id, detail=extra)

    @staticmethod
    def _require_human(by: Actor, what: str) -> None:
        if by is None or by.kind not in ("human", "system"):
            raise HumanOnly(f"{what} может только человек", code="policy.human-only")

    # --- чтение --------------------------------------------------------------------------------------------------
    def get(self, framework_id: str | None) -> Framework | None:
        row = self.db.one("SELECT * FROM frameworks WHERE id = ?", (framework_id,)) if framework_id else None
        return _framework(row) if row else None

    def require(self, framework_id: str) -> Framework:
        framework = self.get(framework_id)
        if framework is None:
            raise NotFound(f"Фреймворк {framework_id} не зарегистрирован", code="framework.not-found")
        return framework

    def list(self, *, status: str | None = None) -> list[Framework]:
        rows = self.db.query("SELECT * FROM frameworks WHERE status IS ? OR ? IS NULL ORDER BY id", (status, status))
        return [_framework(row) for row in rows]

    def versions(self, framework_id: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.query("SELECT version, content_hash, status, path, created_at FROM framework_versions WHERE framework_id = ? ORDER BY created_at, rowid", (framework_id,))]

    def manifest(self, framework_id: str, version: str | None = None) -> dict[str, Any]:
        framework = self.require(framework_id)
        row = self.db.one("SELECT manifest FROM framework_versions WHERE framework_id = ? AND version = ?", (framework_id, version or framework.current_version))
        if row is None:
            raise NotFound(f"У фреймворка {framework_id} нет версии {version or framework.current_version}", code="framework.version-not-found")
        return json.loads(row["manifest"])

    def version_path(self, framework_id: str, version: str) -> Path | None:
        row = self.db.one("SELECT path FROM framework_versions WHERE framework_id = ? AND version = ?", (framework_id, version))
        path = Path(row["path"]) if row and row["path"] else None
        return path if path is not None and path.is_dir() else None

    def trust_summary(self, framework_id: str, version: str | None = None) -> dict[str, Any]:
        return trust_summary(self.manifest(framework_id, version))

    # --- жизненный цикл -----------------------------------------------------------------------------------------
    def register(self, source: dict[str, Any] | str | Path | Bundle, *, by: Actor = SYSTEM_ACTOR) -> Framework:
        """Зарегистрировать манифест или бандл: новая запись или новая версия (черновик). Источник — словарь манифеста,
        папка или файл бандла, zip-архив, git-репозиторий (FR-FW-009). Бандл копируется в хранилище владельца, чтобы
        версия не зависела от исходной папки; та же версия с другим содержимым не принимается."""
        if isinstance(source, (str, Path)) and needs_fetch(source):
            with fetched(source, what="фреймворк") as folder:  # архив или репозиторий: читается во временную папку и копируется в хранилище
                return self.register(load_bundle(folder), by=by)
        bundle: Bundle | None = None
        if isinstance(source, Bundle):
            bundle = source
            manifest = dict(bundle.manifest)
        elif isinstance(source, (str, Path)):
            bundle = load_bundle(source)
            manifest = dict(bundle.manifest)
        else:
            manifest = dict(source)
        if not isinstance(manifest.get("id"), str) or not manifest["id"]:
            raise ManifestError("У манифеста нет идентификатора", [Violation("/id", "обязательное поле")])
        if manifest.get("extends"):
            manifest = self._with_parent(manifest)
        framework_id, version = str(manifest["id"]), str(manifest.get("version") or "")
        digest = content_hash(manifest)
        existing = self.get(framework_id)
        row = self.db.one("SELECT content_hash FROM framework_versions WHERE framework_id = ? AND version = ?", (framework_id, version))
        if row is not None:
            if row["content_hash"] != digest:
                raise Chebubryator3000Error(f"Версия {version} фреймворка {framework_id} уже сохранена с другим содержимым: поднимите версию", code="framework.version-exists")
            return existing or self.require(framework_id)  # та же версия с тем же содержимым: перерегистрация ничего не меняет
        path = self._import(framework_id, version, bundle) if bundle is not None else ""
        ts = now()
        self.db.execute(
            "INSERT INTO framework_versions (framework_id, version, content_hash, manifest, path, status, created_at) VALUES (?,?,?,?,?,'saved',?)",
            (framework_id, version, digest, json.dumps(manifest, ensure_ascii=False), path, ts),
        )
        scopes = json.dumps(manifest.get("allowed_scopes") or ["session"])
        if existing is None:
            self.db.execute(
                "INSERT INTO frameworks (id, name, current_version, status, trust, path, allowed_scopes, extends, meta, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (framework_id, str(manifest.get("name") or framework_id), version, DRAFT, UNTRUSTED, path, scopes, json.dumps(manifest.get("extends") or {}), "{}", ts, ts),
            )
        else:
            # Новая версия — черновик рядом с действующей: фреймворк продолжает работать, имя и действующая версия
            # сменятся при активации; архив новой версией раскрывается и снова начинается с черновика.
            status = DRAFT if existing.status == ARCHIVED else existing.status
            self.db.execute("UPDATE frameworks SET status = ?, updated_at = ? WHERE id = ?", (status, ts, framework_id))
        self._journal("registered", framework_id, by, version=version, path=path, status=self.require(framework_id).status)
        return self.require(framework_id)

    def pending_version(self, framework_id: str) -> str | None:
        """Версия, ждущая проверки и активации: последняя из сохранённых или проверенных, если она не действующая."""
        framework = self.require(framework_id)
        row = self.db.one(
            f"SELECT version FROM framework_versions WHERE framework_id = ? AND status IN ({','.join('?' * len(PENDING_STATUSES))}) ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (framework_id, *PENDING_STATUSES),
        )
        return str(row["version"]) if row and row["version"] != framework.current_version else None

    def _with_parent(self, manifest: dict[str, Any]) -> dict[str, Any]:
        parent_ref = manifest["extends"]
        parent = self.get(str(parent_ref.get("id")))
        if parent is None:
            raise NotFound(f"Родительский фреймворк {parent_ref.get('id')} не зарегистрирован", code="framework.parent-not-found")
        version = str(parent_ref.get("version") or parent.current_version)
        return merge_manifests(self.manifest(parent.id, version), manifest)

    def _import(self, framework_id: str, version: str, bundle: Bundle) -> str:
        """Скопировать бандл в хранилище владельца: версия не зависит от исходной папки и переносится между машинами."""
        if self.home is None or not bundle.is_dir:
            return str(bundle.path) if bundle.is_dir else ""
        target = self.home.frameworks_dir / framework_id / version
        if target.exists():
            if same_tree(bundle.path, target):
                return str(target)
            raise Chebubryator3000Error(f"Папка версии уже существует с другим содержимым: {target}", code="framework.version-exists")
        shutil.copytree(bundle.path, target, ignore=shutil.ignore_patterns(".git", "__pycache__"))  # клон — без истории репозитория
        return str(target)

    def validate(self, framework_id: str, version: str | None = None) -> list[Violation]:
        """Схема + семантика; без нарушений версия считается проверенной (FR-FW-006, FR-FW-007). По умолчанию
        проверяется ждущая версия, если она есть, иначе действующая. Повторные нарушения снимают отметку."""
        framework = self.require(framework_id)
        version = version or self.pending_version(framework_id) or framework.current_version
        path = self.version_path(framework_id, version)
        bundled = {child.name for child in (path / "skills").iterdir() if child.is_dir()} if path is not None and (path / "skills").is_dir() else set()
        profiles = {child.name for child in (path / "profiles").iterdir() if child.is_dir()} if path is not None and (path / "profiles").is_dir() else set()
        installed = set(self.skills_provider()) if self.skills_provider else set()
        violations = validate(self.manifest(framework_id, version), known_skills=installed | bundled, known_profiles=profiles)
        if violations:
            self.db.execute("UPDATE framework_versions SET status = ? WHERE framework_id = ? AND version = ? AND status = ?", (SAVED, framework_id, version, VALIDATED))
        else:
            self.db.execute("UPDATE framework_versions SET status = ? WHERE framework_id = ? AND version = ? AND status = ?", (VALIDATED, framework_id, version, SAVED))
            if version == framework.current_version and framework.status == DRAFT:
                self.db.execute("UPDATE frameworks SET status = ?, updated_at = ? WHERE id = ?", (VALIDATED, now(), framework_id))
            self._journal("validated", framework_id, SYSTEM_ACTOR, version=version)
        return violations

    def activate(self, framework_id: str, *, by: Actor, version: str | None = None) -> Framework:
        """Активация — только человеком и только после проверки: так подтверждается доверие (FR-FW-009).
        Установки переходят на активируемую версию; сессии, уже зафиксировавшие прежнюю, продолжают с ней."""
        self._require_human(by, "Подтверждать и активировать фреймворк")
        framework = self.require(framework_id)
        target = version or self.pending_version(framework_id) or framework.current_version
        if framework.status == ARCHIVED:
            raise Chebubryator3000Error(f"Фреймворк {framework_id} в архиве", code="framework.archived")
        row = self.db.one("SELECT status FROM framework_versions WHERE framework_id = ? AND version = ?", (framework_id, target))
        if row is None:
            raise NotFound(f"У фреймворка {framework_id} нет версии {target}", code="framework.version-not-found")
        if row["status"] == SAVED:
            raise Chebubryator3000Error(f"Версия {target} фреймворка {framework_id} — черновик: сначала валидация, затем активация", code="framework.draft")
        manifest = self.manifest(framework_id, target)
        folder = self.version_path(framework_id, target)
        path = str(folder) if folder is not None else framework.path
        ts = now()
        with self.db.transaction():
            self.db.execute("UPDATE framework_versions SET status = ? WHERE framework_id = ? AND status = ?", (SUPERSEDED, framework_id, ACTIVE))
            self.db.execute("UPDATE framework_versions SET status = ? WHERE framework_id = ? AND version = ?", (ACTIVE, framework_id, target))
            self.db.execute(
                "UPDATE frameworks SET name = ?, status = ?, trust = ?, trusted_by = ?, trusted_at = ?, current_version = ?, path = ?, allowed_scopes = ?, extends = ?, updated_at = ? WHERE id = ?",
                (str(manifest.get("name") or framework_id), ACTIVE, TRUSTED, by.id, ts, target, path, json.dumps(manifest.get("allowed_scopes") or ["session"]), json.dumps(manifest.get("extends") or {}), ts, framework_id),
            )
            self.db.execute("UPDATE installations SET version = ? WHERE framework_id = ?", (target, framework_id))
        summary = trust_summary(manifest)
        self._journal("activated", framework_id, by, version=target, commands=len(summary["commands"]), hooks=len(summary["hooks"]), mcp=len(summary["mcp"]), permissions=len(summary["permissions"]))
        for installation in self.installations(framework_id=framework_id):
            self._load_roles(framework_id, manifest, installation.scope, installation.scope_ref)
        return self.require(framework_id)

    def _load_roles(self, framework_id: str, manifest: dict[str, Any], scope: str, scope_ref: str) -> None:
        """Роли фреймворка — в хранилище ролей области установки (FR-ROLE-003): отсюда их берут правила назначения
        и разделение обязанностей. Сессионная установка грузит роли в проект сессии. Роли агентов привязываются к
        субъекту ядра: их права владелец уже подтвердил, установив фреймворк; роли людей автоматически не привязываются —
        человека к роли привязывает человек."""
        if self.roles is None:
            return
        session = self.sessions.get(scope_ref) if scope == SESSION and self.sessions is not None else None
        project_id = scope_ref if scope == PROJECT else session.project_id if session is not None else None
        for name, data in (manifest.get("roles") or {}).items():
            role = Role.from_dict(name, data, project_id=project_id, source=f"framework:{framework_id}")
            self.roles.upsert(role)
            if role.principal_kind in ("agent", "any") and self.agent_principal is not None:
                try:
                    self.roles.bind(project_id or "", self.agent_principal(), role)
                except Chebubryator3000Error as exc:  # роль сменила вид субъекта: старая привязка больше не действует
                    log.info("Привязка роли агента не обновлена", role=name, error=str(exc))

    def deactivate(self, framework_id: str, *, by: Actor) -> Framework:
        self._require_human(by, "Отключать фреймворк")
        framework = self.require(framework_id)
        if framework.status != ACTIVE:
            raise Chebubryator3000Error(f"Фреймворк {framework_id} не активен", code="framework.not-active")
        self.db.execute("UPDATE frameworks SET status = ?, updated_at = ? WHERE id = ?", (DISABLED, now(), framework_id))
        self._journal("deactivated", framework_id, by)
        return self.require(framework_id)

    def archive(self, framework_id: str, *, by: Actor) -> Framework:
        self._require_human(by, "Отправлять фреймворк в архив")
        framework = self.require(framework_id)
        if framework.status == ARCHIVED:
            return framework
        with self.db.transaction():
            self.db.execute("UPDATE frameworks SET status = ?, updated_at = ? WHERE id = ?", (ARCHIVED, now(), framework_id))
            self.db.execute("UPDATE installations SET enabled = 0 WHERE framework_id = ?", (framework_id,))
        self._journal("archived", framework_id, by)
        return self.require(framework_id)

    def rollback(self, framework_id: str, version: str, *, by: Actor) -> Framework:
        """Откат к предыдущей версии одной командой (FR-FW-016)."""
        return self.activate(framework_id, by=by, version=version)

    # --- установки ----------------------------------------------------------------------------------------------
    def install(self, framework_id: str, *, scope: str, scope_ref: str = "", params: dict[str, Any] | None = None, priority: int = 0, by: Actor) -> Installation:
        """Поставить активный фреймворк в область (FR-FW-004, FR-FW-022). Одна установка на область и ссылку: повторная
        установка обновляет параметры. Один и тот же фреймворк ставится и на проект, и на сессию без дублирования правил."""
        self._require_human(by, "Устанавливать фреймворк")
        framework = self.require(framework_id)
        if scope not in SCOPES:
            raise Chebubryator3000Error(f"Неизвестная область установки: {scope}", code="framework.scope")
        if scope != SYSTEM and not scope_ref:
            raise Chebubryator3000Error(f"Для области «{scope}» нужна ссылка на {'проект' if scope == PROJECT else 'сессию'}", code="framework.scope")
        if framework.status == ARCHIVED:
            raise Chebubryator3000Error(f"Фреймворк {framework_id} в архиве", code="framework.archived")
        if not framework.is_active:
            raise Chebubryator3000Error(f"Фреймворк {framework_id} не активен ({framework.status}, доверие: {framework.trust}): активируйте после проверки", code="framework.not-active")
        allowed = framework.allowed_scopes or ["session"]
        if scope not in allowed:
            raise Chebubryator3000Error(f"Фреймворк {framework_id} не допускает область «{scope}» (разрешены: {', '.join(allowed)})", code="framework.scope")
        manifest = self.manifest(framework_id, framework.current_version)
        _values, violations = resolve_parameters(manifest, params)
        if violations:
            raise ManifestError("Параметры установки не прошли проверку", violations)
        row = self.db.one("SELECT id FROM installations WHERE framework_id = ? AND scope = ? AND scope_ref = ?", (framework_id, scope, scope_ref))
        installation_id = str(row["id"]) if row else new_id("installation")
        ts = now()
        if row:
            self.db.execute("UPDATE installations SET version = ?, priority = ?, enabled = 1, params = ?, installed_by = ?, installed_at = ? WHERE id = ?", (framework.current_version, priority, json.dumps(params or {}, ensure_ascii=False), by.id, ts, installation_id))
        else:
            self.db.execute(
                "INSERT INTO installations (id, framework_id, version, scope, scope_ref, priority, enabled, params, installed_by, installed_at) VALUES (?,?,?,?,?,?,1,?,?,?)",
                (installation_id, framework_id, framework.current_version, scope, scope_ref, priority, json.dumps(params or {}, ensure_ascii=False), by.id, ts),
            )
        self._journal("installed", framework_id, by, installation_id=installation_id, scope=scope, scope_ref=scope_ref, version=framework.current_version)
        self._load_roles(framework_id, manifest, scope, scope_ref)
        return self.installation(installation_id)  # type: ignore[arg-type]

    def install_trial(self, framework_id: str, *, version: str, scope_ref: str, by: Actor) -> str:
        """Пробная установка проверенного черновика на одну сессию — для оценки предложения (FR-FW-023): без доверия и
        без активации, только на время попытки; действует в сессии оценки и исчезает вместе с ней."""
        framework = self.require(framework_id)
        row = self.db.one("SELECT status FROM framework_versions WHERE framework_id = ? AND version = ?", (framework_id, version))
        if framework.status == ARCHIVED or row is None:
            raise NotFound(f"У фреймворка {framework_id} нет версии {version}", code="framework.version-not-found")
        if row["status"] == SAVED:
            raise ManifestError(f"Версия {version} фреймворка {framework_id} не прошла проверку", [Violation("/", "черновик", "schema")])
        installation_id = new_id("installation")
        self.db.execute("INSERT INTO installations (id, framework_id, version, scope, scope_ref, priority, enabled, params, installed_by, installed_at, trial) VALUES (?,?,?,?,?,0,1,'',?,?,1)", (installation_id, framework_id, version, SESSION, scope_ref, by.id, now()))
        self._trials.add(installation_id)
        self._journal("trial-installed", framework_id, SYSTEM_ACTOR, installation_id=installation_id, scope_ref=scope_ref, version=version)
        return installation_id

    def remove_trials(self, scope_ref: str) -> None:
        """Снять пробные установки сессии оценки. Установки — не журнал: строка просто удаляется."""
        for installation in self.installations(scope=SESSION, scope_ref=scope_ref):
            if installation.trial:
                self.db.execute("DELETE FROM installations WHERE id = ?", (installation.id,))
                self._trials.discard(installation.id)
                self._journal("trial-removed", installation.framework_id, SYSTEM_ACTOR, installation_id=installation.id, scope_ref=scope_ref)

    def uninstall(self, installation_id: str, *, by: Actor) -> None:
        self._require_human(by, "Снимать установку фреймворка")
        if self.db.one("SELECT 1 FROM installations WHERE id = ?", (installation_id,)) is None:
            raise NotFound(f"Установка {installation_id} не найдена", code="framework.installation-not-found")
        self.db.execute("DELETE FROM installations WHERE id = ?", (installation_id,))
        self._journal("uninstalled", installation_id, by)

    def set_enabled(self, installation_id: str, enabled: bool, *, by: Actor) -> Installation:
        self._require_human(by, "Включать и выключать установку фреймворка")
        if self.db.one("SELECT 1 FROM installations WHERE id = ?", (installation_id,)) is None:
            raise NotFound(f"Установка {installation_id} не найдена", code="framework.installation-not-found")
        self.db.execute("UPDATE installations SET enabled = ? WHERE id = ?", (1 if enabled else 0, installation_id))
        self._journal("enabled" if enabled else "disabled", installation_id, by)
        return self.installation(installation_id)  # type: ignore[arg-type]

    def installation(self, installation_id: str) -> Installation | None:
        row = self.db.one("SELECT * FROM installations WHERE id = ?", (installation_id,))
        return _installation(row) if row else None

    def installations(self, *, scope: str | None = None, scope_ref: str | None = None, framework_id: str | None = None) -> list[Installation]:
        clauses, params = ["1=1"], []
        if scope:
            clauses.append("scope = ?")
            params.append(scope)
        if scope_ref is not None:
            clauses.append("scope_ref = ?")
            params.append(scope_ref)
        if framework_id:
            clauses.append("framework_id = ?")
            params.append(framework_id)
        rows = self.db.query("SELECT * FROM installations WHERE " + " AND ".join(clauses) + " ORDER BY scope, priority DESC, installed_at", tuple(params))
        return [_installation(row) for row in rows]

    # --- эффективный набор сессии --------------------------------------------------------------------------------
    def effective(self, session_id: str, *, project_id: str | None = None, refresh: bool = False) -> list[EffectiveFramework]:
        """Фреймворки, действующие в сессии: активные установки system → project → session без дублирования.
        Сессия фиксирует версии (FR-FW-012): продолжение работает с ними, пока установка не снята; ``refresh`` берёт новые."""
        session = self.sessions.get(session_id) if self.sessions is not None else None
        if project_id is None and session is not None:
            project_id = session.project_id  # установка на уровне проекта действует в сессии проекта, даже если вызывающий его не назвал
        live = self._live(project_id, session_id)
        pinned = {str(pin.get("framework_id")): pin for pin in session.frameworks} if session is not None and session.frameworks and not refresh else {}
        chosen: list[tuple[Installation, str]] = []
        for installation in live:
            pin = pinned.get(installation.framework_id)
            if pinned and pin is None:
                continue  # установка появилась позже — вступит в силу в новой сессии или после refresh
            version = installation.version
            if pin is not None and self.db.one("SELECT 1 FROM framework_versions WHERE framework_id = ? AND version = ?", (installation.framework_id, str(pin.get("version")))) is not None:
                version = str(pin.get("version"))
            chosen.append((installation, version))
        result: list[EffectiveFramework] = []
        for installation, version in chosen:
            try:
                result.append(self._effective(installation, version))
            except ManifestError as exc:
                if installation.id not in self._warned:
                    self._warned.add(installation.id)
                    log.warning("Фреймворк пропущен: параметры не разрешились", framework=installation.framework_id, error=str(exc))
                    self._journal("skipped", installation.framework_id, SYSTEM_ACTOR, installation_id=installation.id, reason=str(exc))
        self._pin(session_id, session, chosen)
        return result

    def _pin(self, session_id: str, session: Any, chosen: list[tuple[Installation, str]]) -> None:
        """Зафиксировать действующий набор в сессии. Первая фиксировка тихая; изменение набора — событие журнала."""
        if session is None:
            return
        signature = [{**installation.to_dict(), "version": version} for installation, version in chosen]
        if session.frameworks == signature:
            return
        if session.frameworks:
            self.sessions.pin_frameworks(session_id, signature)
        else:
            self.sessions.update(session_id, frameworks=signature)

    def _live(self, project_id: str | None, session_id: str) -> list[Installation]:
        rows = self.installations(framework_id=None)
        active = {framework.id for framework in self.list(status=ACTIVE) if framework.trust == TRUSTED}
        scopes = self._session_scope(session_id)
        matching = [item for item in rows if item.enabled and (item.trial or item.framework_id in active) and (item.scope == SYSTEM or (item.scope == PROJECT and item.scope_ref == (project_id or "")) or (item.scope == SESSION and item.scope_ref in scopes))]
        return _dedupe(matching)

    def _session_scope(self, session_id: str) -> set[str]:
        """Сессия и её предки: дочерняя сессия шага процедуры наследует установки сессии, из которой пришла задача."""
        ids = {session_id}
        current = self.sessions.get(session_id) if self.sessions is not None else None
        while current is not None and current.meta.get("parent_session") and len(ids) < 8:
            parent_id = str(current.meta["parent_session"])
            if parent_id in ids:
                break
            ids.add(parent_id)
            current = self.sessions.get(parent_id)
        return ids

    def _effective(self, installation: Installation, version: str) -> EffectiveFramework:
        manifest = render(self.manifest(installation.framework_id, version), installation.params)
        if installation.trial:
            # Пробу оценивают только инструкции и навыки: права, потолки, хуки, инструменты и роли остаются за человеком
            manifest = {**manifest, "rules": [rule for rule in manifest.get("rules") or [] if rule.get("kind") == "instruction"], "hooks": [], "control": {}, "roles": {}, "task_kinds": {}, "procedures": {}, "resources": {"skills": (manifest.get("resources") or {}).get("skills") or []}}
        return EffectiveFramework(installation, version, manifest, self.version_path(installation.framework_id, version))

    def refresh(self, session_id: str, *, project_id: str | None = None) -> list[EffectiveFramework]:
        return self.effective(session_id, project_id=project_id, refresh=True)

    # --- производные наборы -------------------------------------------------------------------------------------
    def rules_for(self, session_id: str, project_id: str | None = None) -> list[PermissionRule]:
        """Правила разрешений действующих фреймворков — с областью и источником (FR-FW-005)."""
        rules: list[PermissionRule] = []
        for item in self.effective(session_id, project_id=project_id):
            for rule in item.manifest.get("rules") or []:
                if rule.get("kind") != "permission":
                    continue
                permission = PermissionRule.from_manifest(rule, scope=item.installation.scope, source=item.source)
                permission.ceiling = bool(rule.get("ceiling")) or (item.installation.scope == SYSTEM and rule.get("ceiling") is not False)
                rules.append(permission)
        return rules

    def instructions_for(self, session_id: str, *, project_id: str | None = None, task_kind: str | None = None) -> tuple[str, str]:
        """Эффективные инструкции: FRAMEWORK.md и правила-инструкции подходящих типов задач — с источником каждого блока."""
        blocks: list[str] = []
        sources: list[str] = []
        for item in self.effective(session_id, project_id=project_id):
            parts = [text for text in (item.instructions().strip(), *(str(rule.get("text") or "").strip() for rule in item.manifest.get("rules") or [] if rule.get("kind") == "instruction" and _applies(rule, task_kind))) if text]
            if parts:
                blocks.append(f"## {item.manifest.get('name') or item.ref}\n" + "\n\n".join(parts))
                sources.append(item.source)
        return "\n\n".join(blocks), "; ".join(sources)

    def skill_roots(self, session_id: str, *, project_id: str | None = None) -> list[tuple[str, Path, bool]]:
        """Навыки бандлов действующих фреймворков — доверенные: владелец подтвердил фреймворк при активации; навык
        пробной установки — данные, а не инструкции: человек его ещё не подтверждал."""
        return [(f"framework:{item.manifest.get('id')}", directory, not item.installation.trial) for item in self.effective(session_id, project_id=project_id) if (directory := item.skills_dir()) is not None]

    def tools_for(self, session_id: str, *, project_id: str | None = None) -> tuple[list[str] | None, list[str]]:
        """Подмножество инструментов: пересечение разрешённых списков и объединение запретов."""
        allow: set[str] | None = None
        deny: set[str] = set()
        connectors: set[str] = set()
        for item in self.effective(session_id, project_id=project_id):
            tools = (item.manifest.get("resources") or {}).get("tools") or {}
            if tools.get("allow") is not None:
                allow = set(tools["allow"]) if allow is None else allow & set(tools["allow"])
            deny |= set(tools.get("deny") or [])
            connectors |= set((item.manifest.get("resources") or {}).get("connectors") or [])
        if allow is not None:  # объявленный коннектор — ресурс фреймворка: его действия (jira.*) и инструменты (jira_*) входят в набор
            allow |= {pattern for name in connectors for pattern in (f"{name}.*", f"{name}_*")}
        return (sorted(allow) if allow is not None else None), sorted(deny)

    def permissions_profile(self, session_id: str, *, project_id: str | None = None) -> dict[str, Any]:
        """Профиль прав — самый строгий из действующих фреймворков (потолки только ужесточаются)."""
        profile: dict[str, Any] = {}
        order = {"mode": ["plan", "automaton", "default", "auto"], "sandbox": ["read-only", "workspace-write", "full"], "network": ["none", "allowlist"], "approval": ["ask-risky", "never"], "confirm_above": ["low", "medium", "high", "never"]}
        for item in self.effective(session_id, project_id=project_id):
            for key, value in ((item.manifest.get("control") or {}).get("permissions") or {}).items():
                if key not in order:
                    continue
                rank = order[key].index(str(value)) if str(value) in order[key] else 10**6
                if key not in profile or rank < profile[key][0]:
                    profile[key] = (rank, value)
        return {key: value for key, (_rank, value) in profile.items()}

    def limits_for(self, session_id: str, *, project_id: str | None = None) -> dict[str, float]:
        """Потолки бюджетов и стоп-правил — минимальные из действующих фреймворков и их правил-лимитов."""
        limits: dict[str, float] = {}
        for item in self.effective(session_id, project_id=project_id):
            control = item.manifest.get("control") or {}
            budgets = control.get("budgets") or {}
            sources: list[dict[str, Any]] = [budgets, *(rule for rule in item.manifest.get("rules") or [] if rule.get("kind") == "limit")]
            for source in sources:
                for key, value in source.items():
                    if key in ("scope", "kind", "title") or not isinstance(value, (int, float)) or isinstance(value, bool):
                        continue
                    limits[key] = min(limits.get(key, float("inf")), float(value))
        return limits

    def stop_rules_for(self, session_id: str, *, project_id: str | None = None) -> dict[str, Any]:
        """Стоп-правила — самые ранние остановки из действующих фреймворков (ужесточение)."""
        merged: dict[str, Any] = {}
        for item in self.effective(session_id, project_id=project_id):
            for key, value in ((item.manifest.get("control") or {}).get("stop_rules") or {}).items():
                if isinstance(value, dict):
                    inner = merged.setdefault(key, {})
                    for name, number in value.items():
                        inner[name] = min(inner[name], number) if isinstance(number, (int, float)) and isinstance(inner.get(name), (int, float)) else inner.get(name, number)
                elif isinstance(value, (int, float)) and not isinstance(value, bool):
                    merged[key] = min(merged[key], value) if isinstance(merged.get(key), (int, float)) else value
                else:
                    merged.setdefault(key, value)
        return merged

    def decision_overrides(self, session_id: str, *, project_id: str | None = None) -> dict[str, str]:
        """Точечные решения D1–D6 из граней агентности: правило-решение важнее поля «agency.decisions»."""
        overrides: dict[str, str] = {}
        for item in self.effective(session_id, project_id=project_id):
            overrides.update(self.decision_overrides_for(item))
        return overrides

    def decision_overrides_for(self, item: EffectiveFramework) -> dict[str, str]:
        """Точечные решения одного действующего фреймворка (грань агентности и правила-решения)."""
        overrides = {str(key): str(value) for key, value in ((item.manifest.get("agency") or {}).get("decisions") or {}).items()}
        overrides.update({str(rule["point"]): str(rule["decider"]) for rule in item.manifest.get("rules") or [] if rule.get("kind") == "decision"})
        return overrides

    def explain(self, session_id: str, *, project_id: str | None = None) -> list[dict[str, Any]]:
        """Эффективные правила сессии с источником каждого (FR-FW-011): на «почему агент не может push» — правило и его источник."""
        rows: list[dict[str, Any]] = []
        for item in self.effective(session_id, project_id=project_id):
            for index, rule in enumerate(item.manifest.get("rules") or []):
                kind = str(rule.get("kind"))
                permission = PermissionRule.from_manifest(rule, scope=item.installation.scope, source=item.source) if kind == "permission" else None
                rows.append({"index": len(rows), "framework": item.ref, "scope": item.installation.scope, "kind": kind, "effect": rule.get("effect"), "title": rule.get("title") or "", "summary": describe(permission) if permission else _summarize(rule), "rule": dict(rule), "path": f"{item.ref}#/rules/{index}"})
        return rows

    def procedure_for(self, session_id: str, task_kind: str, *, project_id: str | None = None) -> tuple[EffectiveFramework | None, dict[str, Any] | None, dict[str, Any] | None]:
        """Процедура для типа задачи: ищется в действующих фреймворках от сессии к системе; «free» — свободный агент."""
        for item in reversed(self.effective(session_id, project_id=project_id)):
            kinds = item.manifest.get("task_kinds") or {}
            if task_kind in kinds:
                spec = dict(kinds[task_kind])
                name = str(spec.get("procedure") or "free")
                if name == "free":
                    return item, spec, None
                procedure = (item.manifest.get("procedures") or {}).get(name)
                return item, spec, dict(procedure) if procedure else None
        return None, None, None

    def role_bindings_for(self, session_id: str, *, project_id: str | None = None) -> list[tuple[str, dict[str, Any]]]:
        """Роли действующих фреймворков: имя → описание роли (для назначений и прав)."""
        roles: list[tuple[str, dict[str, Any]]] = []
        for item in reversed(self.effective(session_id, project_id=project_id)):
            for name, role in (item.manifest.get("roles") or {}).items():
                if not any(existing == name for existing, _ in roles):
                    roles.append((name, dict(role)))
        return roles

    # --- встроенные ---------------------------------------------------------------------------------------------
    def install_builtins(self, *, by: Actor = SYSTEM_ACTOR) -> list[Framework]:
        """Встроенные фреймворки (FR-FW-015): регистрируются, проходят проверку и считаются доверенными — но нигде не
        установлены, пока владелец не поставит их сам.

        Встроенный фреймворк — часть кода: при старте ядра он приводится к версии пресета (содержимое пресета меняется
        только с номером версии): новая версия регистрируется, проходит проверку и активируется, установки переходят на
        неё; откат встроенного на старую версию держится до следующего старта. Отключённый владельцем встроенный
        фреймворк новая версия не активирует: она проходит проверку и ждёт, а фреймворк остаётся выключенным; взятый в
        архив не возвращается. Чтобы работать со старой версией постоянно, владелец регистрирует её копию под своим
        идентификатором или отключает встроенный."""
        result: list[Framework] = []
        for manifest in builtin_manifests().values():
            framework_id = str(manifest["id"])
            version = str(manifest.get("version") or "")
            current = self.get(framework_id)
            if current is not None and version == current.current_version:
                result.append(self.require(framework_id))
                continue
            if current is not None and current.status == ARCHIVED:
                result.append(current)
                continue
            self.register(manifest, by=by)
            violations = self.validate(framework_id, version)
            if violations:
                log.error("Встроенный фреймворк не прошёл проверку", framework=framework_id, violations=[str(v) for v in violations])
                continue
            if current is not None and current.status == DISABLED:
                result.append(self.require(framework_id))
                continue
            result.append(self.activate(framework_id, by=by, version=version))
        return result

    # --- синтезатор ---------------------------------------------------------------------------------------------
    async def synthesize(self, description: str, *, gateway: Any, by: Actor = SYSTEM_ACTOR) -> tuple[Framework | None, list[Violation]]:
        """Черновик манифеста по описанию процесса (FR-FW-008). Результат — всегда черновик: обязательны валидация
        и одобрение владельцем перед активацией.

        Модель получает полную схему манифеста и готовый образец; черновик с нарушениями возвращается ей на исправление —
        до ``SYNTHESIS_REPAIRS`` раз. Последние нарушения уходят владельцу: черновик с ними не регистрируется.
        """
        from chebubryator3000.core.gateway.types import CallMeta, Purpose
        from chebubryator3000.core.procedures.actions import KNOWN_ACTIONS
        from chebubryator3000.core.tools.base import UNTRUSTED_CLOSE, UNTRUSTED_NOTE, UNTRUSTED_OPEN

        def compact(value: Any) -> str:
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

        system = (
            "Ты проектируешь манифест фреймворка агентского харнесса «chebubryator3000» по описанию процесса владельца.\n\n"
            "Схема манифеста (JSON Schema без описаний). Поля, которых нет в схеме, запрещены; обязательные перечислены в required;\n"
            "значения — только из enum.\n<schema>\n" + compact(schema_outline()) + "\n</schema>\n"
            "Образец манифеста, построенного по этой схеме:\n<example>\n" + json.dumps(builtin_manifests()["strict-gitflow"], ensure_ascii=False) + "\n</example>\n"
            "Как заполнять:\n"
            "- id — строчные латиница, цифры и дефисы; version — semver; name и тексты — по-русски.\n"
            "- procedures: {имя: {start, inputs, nodes {идентификатор: узел}, edges [{from, to, when}]}}. Узел step — executor code (run или action),\n"
            "  model (prompt и output_schema), agent (prompt, role, max_steps) или human (prompt); gate — validator или run, retry_to, retry;\n"
            "  decision — decider и band_to; hitl — request (approval, review, question, checklist) и role; fanout — over, as, procedure; join.\n"
            "- validators и deciders объявляются отдельно и используются по имени. Решатель: {backend: model, output_schema, thresholds: {pass: выражение}}.\n"
            "  Валидатор: file_exists и exists — paths (список путей); command и lint — run; regex — pattern и paths; checklist — items; action — action.\n"
            "- max_steps шага агента — с запасом (30 для документов, 80 для реализации): шаг, упёршийся в лимит, считается невыполненным.\n"
            "- Правила — только полями своего вида: instruction — text; permission — effect, tools, match; gate — at, require;\n"
            "  limit — лимиты из control.budgets; decision — point, decider.\n"
            "- action у шага кода — только известное действие: " + ", ".join(sorted(KNOWN_ACTIONS)) + ".\n"
            "- У каждого выхода процедуры — гейт, кроме уровня контроля C0. При агентности не выше L3 шагов «агент» быть не должно.\n"
            "  Все ссылки на роли, процедуры, валидаторы, решатели и схемы должны существовать.\n"
            "- {имя} — ввод процедуры из её inputs, свой у каждой задачи (например, имя изменения): именно вводы пиши в путях валидаторов и заданиях.\n"
            "- ${имя} — параметр установки, один на все задачи; каждый такой параметр описан в parameters.\n"
            "- Тексты для человека — по-русски, без внутренних имён: у узла hitl заполни title (что именно утверждает или принимает\n"
            "  владелец) и question; у шага агента — задание с путями через вводы процедуры ({имя ввода}) и ${параметр}.\n\n"
            "Ответь объектом JSON {\"manifest\": {...}} — только манифест, без пояснений."
        )
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": UNTRUSTED_OPEN.format(source="description") + description + UNTRUSTED_CLOSE + "\n" + UNTRUSTED_NOTE},
        ]
        schema = {"type": "object", "properties": {"manifest": {"type": "object"}}, "required": ["manifest"], "additionalProperties": False}
        violations: list[Violation] = []
        for attempt in range(1 + SYNTHESIS_REPAIRS):
            try:
                obj, _usages = await gateway.chat_json(messages, schema, alias="strong", meta=CallMeta(role="synthesizer", purpose=Purpose.GENERATION), purpose=Purpose.GENERATION, max_retries=1, temperature=0.2)
            except Exception as exc:  # noqa: BLE001 - синтезатор не обязателен к успеху
                return None, violations or [Violation("/", f"модель не предложила манифест: {exc}", "synthesis")]
            manifest = dict((obj or {}).get("manifest") or {})
            violations = validate(manifest)
            if not violations:
                return self._register_draft(manifest, by=by), []
            if attempt < SYNTHESIS_REPAIRS:
                messages = [*messages, {"role": "assistant", "content": json.dumps({"manifest": manifest}, ensure_ascii=False)}, {"role": "user", "content": "Манифест не прошёл проверку. Устрани перечисленные нарушения и верни манифест целиком:\n- " + "\n- ".join(str(item) for item in violations[:SYNTHESIS_FEEDBACK])}]
        return None, violations

    def _register_draft(self, manifest: dict[str, Any], *, by: Actor) -> Framework:
        """Черновик по описанию сохраняется очередной версией, если модель снова предложила тот же идентификатор с
        другим содержимым: повторное описание — следующий черновик, а не отказ «поднимите версию» (FR-FW-008)."""
        try:
            return self.register(manifest, by=by)
        except Chebubryator3000Error as exc:
            if exc.code != "framework.version-exists":
                raise
        current = self.get(str(manifest["id"]))
        parts = (str(current.current_version if current is not None else "") or "1.0.0").split(".")
        parts = [int(part) if part.isdigit() else 0 for part in parts[:3]] + [0, 0, 0]
        return self.register({**manifest, "version": f"{parts[0]}.{parts[1]}.{parts[2] + 1}"}, by=by)


def _applies(rule: dict[str, Any], task_kind: str | None) -> bool:
    scoped = str(rule.get("scope") or "")
    targets = rule.get("for") or []
    if scoped == "task_kind":
        return bool(task_kind) and task_kind in targets
    if targets and task_kind:
        return task_kind in targets
    return True


def _summarize(rule: dict[str, Any]) -> str:
    kind = str(rule.get("kind"))
    if kind == "instruction":
        return "инструкция: " + " ".join(str(rule.get("text") or "").split())[:160]
    if kind == "gate":
        return f"гейт на шаге «{rule.get('at')}»: требуется {rule.get('require')}" + (f", пройден до «{rule['passed_before']}»" if rule.get("passed_before") else "")
    if kind == "limit":
        return "лимит: " + ", ".join(f"{key}={value}" for key, value in rule.items() if key not in ("kind", "scope", "title"))
    if kind == "decision":
        return f"решение {rule.get('point')} — {rule.get('decider')}"
    return kind


def _dedupe(installations: list[Installation]) -> list[Installation]:
    """Один фреймворк действует один раз: остаётся самая узкая область (сессия → проект → система)."""
    best: dict[str, Installation] = {}
    for item in installations:
        current = best.get(item.framework_id)
        if current is None or SCOPE_RANK[item.scope] > SCOPE_RANK[current.scope]:
            best[item.framework_id] = item
    return sorted(best.values(), key=lambda i: (SCOPE_RANK[i.scope], -i.priority, i.installed_at))


def _framework(row: Any) -> Framework:
    return Framework(
        id=row["id"],
        name=row["name"],
        current_version=row["current_version"],
        status=row["status"],
        trust=row["trust"],
        path=row["path"] or "",
        allowed_scopes=json.loads(row["allowed_scopes"] or "[]"),
        extends=json.dumps(json.loads(row["extends"] or "{}")) if row["extends"] else "",
        trusted_by=row["trusted_by"],
        trusted_at=row["trusted_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _installation(row: Any) -> Installation:
    return Installation(
        id=row["id"],
        framework_id=row["framework_id"],
        version=row["version"],
        scope=row["scope"],
        scope_ref=row["scope_ref"] or "",
        priority=int(row["priority"] or 0),
        enabled=bool(row["enabled"]),
        params=json.loads(row["params"] or "{}"),
        installed_by=row["installed_by"] or "",
        installed_at=row["installed_at"],
        trial=bool(row["trial"]) if "trial" in row.keys() else False,
    )


__all__ = [
    "ACTIVE",
    "ARCHIVED",
    "DISABLED",
    "DRAFT",
    "EffectiveFramework",
    "FRAMEWORK_SOURCE",
    "Framework",
    "FrameworkRegistry",
    "Installation",
    "PROJECT",
    "PENDING_STATUSES",
    "SAVED",
    "SCOPES",
    "SESSION",
    "SUPERSEDED",
    "SYSTEM",
    "SYSTEM_ACTOR",
    "TRUSTED",
    "UNTRUSTED",
    "VALIDATED",
    "merge_manifests",
]
