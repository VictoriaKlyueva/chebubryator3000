"""Расширения (плагины; FR-EXT-006): манифест + навыки + MCP-серверы + хуки + профили агентов + фреймворки.

Расширение — папка с ``plugin.yaml`` (или zip-архив, или git-репозиторий). До установки владелец видит сводку
содержимого — навыки, серверы, хуки (с командами), профили и фреймворки с их правами — и подтверждает её; без
подтверждения ничего не регистрируется. Установленное копируется в ``~/.chebubryator3000/plugins/<имя>/<версия>/``: навыки
входят в индекс владельца, серверы и хуки действуют во всех сессиях, профили доступны ролям и субагентам, а
фреймворки регистрируются черновиками и проходят обычный путь — проверка, подтверждение, активация (FR-FW-009).
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema

import chebubryator3000
from chebubryator3000.core.context.skills import split_skill, validate_skill
from chebubryator3000.core.errors import Chebubryator3000Error, HumanOnly, NotFound
from chebubryator3000.core.events import SYSTEM_ACTOR, Actor
from chebubryator3000.core.frameworks.manifest import MANIFEST_NAMES as FRAMEWORK_MANIFEST_NAMES
from chebubryator3000.core.frameworks.manifest import Violation, load_bundle, parse_manifest, trust_summary
from chebubryator3000.core.hooks import HookSpec, canonical, hook_from, hooks_from_file
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.mcp import McpError, spec_from
from chebubryator3000.core.paths import Home, read_text
from chebubryator3000.core.profiles import PROFILE_FILE, PROFILE_YAML, parse_profile
from chebubryator3000.core.sources import fetched, needs_fetch, redact_url, same_tree
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.timeutil import now

log = get_logger("plugins")

ENABLED, DISABLED = "enabled", "disabled"
TRUSTED = "trusted"  # расширение установлено после того, как владелец увидел сводку и подтвердил её
MANIFEST_NAMES: tuple[str, ...] = ("plugin.yaml", "plugin.yml", "plugin.json")
HOOKS_FILE = "hooks/hooks.json"
FRAMEWORK_SUFFIX = ".framework.yaml"
SECRET_REF = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")

PLUGIN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["name", "version"],
    "properties": {
        "name": {"type": "string", "pattern": "^[a-z][a-z0-9-]{1,63}$", "description": "Имя расширения: строчные латиница, цифры и дефисы"},
        "version": {"type": "string", "minLength": 1, "maxLength": 40},
        "description": {"type": "string", "maxLength": 2000},
        "author": {"type": "string", "maxLength": 200},
        "license": {"type": "string", "maxLength": 100},
        "homepage": {"type": "string", "maxLength": 500},
        "chebubryator3000": {"type": "string", "maxLength": 20, "description": "Минимальная версия chebubryator3000"},
        "mcp": {"type": "array", "items": {"type": "object"}, "description": "MCP-серверы — как в config.yaml: name, transport, command/args или url, env, headers, timeout_s"},
        "hooks": {
            "type": "array",
            "items": {"type": "object", "required": ["on"], "properties": {"on": {"type": "string", "maxLength": 64}}},
            "description": "Декларативные хуки: событие → уведомление, действие через аутбокс, задача или команда",
        },
    },
}


class PluginError(Chebubryator3000Error):
    """Манифест расширения не прошёл проверку; ``violations`` — где и что именно."""

    def __init__(self, message: str, violations: list[Violation] | None = None) -> None:
        super().__init__(message, code="plugin.invalid", details={"violations": [v.to_dict() for v in violations or []]})
        self.violations = list(violations or [])


@dataclass(slots=True)
class Plugin:
    id: str
    name: str
    version: str
    description: str
    path: str
    enabled: bool
    source: str  # откуда установлено: папка, архив, адрес репозитория (без учётных данных)
    content_hash: str
    summary: dict[str, Any]  # сводка, которую владелец подтвердил при установке
    manifest: dict[str, Any]
    installed_by: tuple[str, str]
    frameworks: list[str] = field(default_factory=list)
    installed_at: float = 0.0

    @property
    def status(self) -> str:
        return ENABLED if self.enabled else DISABLED

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "version": self.version, "description": self.description, "path": self.path, "enabled": self.enabled, "source": self.source, "frameworks": list(self.frameworks), "installed_by": list(self.installed_by), "installed_at": self.installed_at}


@dataclass(slots=True)
class PluginBundle:
    manifest: dict[str, Any]
    path: Path  # папка расширения или один файл манифеста
    source: str = ""
    skills: dict[str, Path] = field(default_factory=dict)  # имя → папка навыка
    profiles: dict[str, Path] = field(default_factory=dict)  # имя → папка профиля
    hooks: list[HookSpec] = field(default_factory=list)
    frameworks: dict[str, Path] = field(default_factory=dict)  # идентификатор → папка или файл бандла


# --- чтение и сводка ---------------------------------------------------------------------------------------------------


def check_manifest(data: dict[str, Any]) -> list[Violation]:
    validator = jsonschema.Draft202012Validator(PLUGIN_SCHEMA)
    return [Violation("/" + "/".join(str(part) for part in error.absolute_path) or "/", error.message[:400]) for error in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path))]


def manifest_hooks(manifest: dict[str, Any], tag: str) -> list[HookSpec]:
    return [hook_from(item, canonical(str(item["on"])), tag) for item in manifest.get("hooks") or [] if isinstance(item, dict) and item.get("on")]


def file_hooks(path: Path, tag: str) -> list[HookSpec]:
    """``hooks/hooks.json`` в распространённом контракте (событие → список команд)."""
    return hooks_from_file(parse_manifest(path.read_text("utf-8")), tag) if path.is_file() else []


def read_plugin(folder: Path, *, source: str = "") -> PluginBundle:
    """Прочитать расширение из папки (или одного файла манифеста): манифест по схеме и всё, что лежит рядом с ним."""
    manifest_file = folder if folder.is_file() else next((folder / name for name in MANIFEST_NAMES if (folder / name).is_file()), None)
    if manifest_file is None:
        raise PluginError("В расширении нет манифеста (plugin.yaml)", [Violation("", "файл манифеста не найден", "bundle")])
    data = parse_manifest(manifest_file.read_text("utf-8"))
    violations = check_manifest(data)
    if violations:
        raise PluginError("Манифест расширения не прошёл проверку", violations)
    tag = f"plugin:{data['name']}"
    root = manifest_file.parent
    hooks = [*file_hooks(root / HOOKS_FILE, tag), *manifest_hooks(data, tag)]
    return PluginBundle(data, folder, source, _skills(root / "skills"), _profiles(root / "profiles"), hooks, _frameworks(root / "frameworks"))


def _skills(directory: Path) -> dict[str, Path]:
    if not directory.is_dir():
        return {}
    return {child.name: child for child in sorted(directory.iterdir()) if child.is_dir() and (child / "SKILL.md").is_file()}


def _profiles(directory: Path) -> dict[str, Path]:
    if not directory.is_dir():
        return {}
    return {child.name: child for child in sorted(directory.iterdir()) if child.is_dir() and any((child / name).is_file() for name in (PROFILE_FILE, PROFILE_YAML))}


def _frameworks(directory: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    if not directory.is_dir():
        return found
    for child in sorted(directory.iterdir()):
        if child.is_dir() and any((child / name).is_file() for name in FRAMEWORK_MANIFEST_NAMES):
            found[child.name] = child
        elif child.is_file() and (child.name.endswith(FRAMEWORK_SUFFIX) or child.name.endswith(".framework.yml")):
            found[child.name.split(".framework")[0]] = child
    return found


def hook_action(hook: HookSpec) -> str:
    """Что делает хук — одной строкой: команда или декларативное действие."""
    if hook.command or hook.argv:
        return hook.command or " ".join(hook.argv)
    parts = []
    if hook.notify:
        parts.append("уведомление: " + ", ".join(hook.notify))
    if hook.outbox:
        parts.append(f"аутбокс: {hook.outbox.get('connector')}.{hook.outbox.get('action')}")
    if hook.create_task:
        parts.append(f"задача: {hook.create_task.get('kind')}")
    return "; ".join(parts) or "—"


def describe(bundle: PluginBundle) -> dict[str, Any]:
    """Сводка содержимого — то, что владелец видит до установки: навыки, профили, хуки, серверы, фреймворки с их
    правами и все команды, которые будут исполняться. ``problems`` — что не загрузится."""
    problems: list[str] = []
    commands: list[str] = []
    skills = []
    for name, folder in sorted(bundle.skills.items()):
        issues = validate_skill(folder / "SKILL.md")
        if issues:
            problems.append(f"навык «{name}»: " + "; ".join(issues))
            continue
        data, _body = split_skill(read_text(folder / "SKILL.md"))
        skills.append({"name": name, "description": str(data.get("description") or "").strip()})
    profiles = []
    for name, folder in sorted(bundle.profiles.items()):
        try:
            profile = parse_profile(folder)
            profiles.append({"name": profile.name, "description": profile.description, "tools": profile.tools, "skills": list(profile.skills), "mcp": [str(server.get("name") or "") for server in profile.mcp]})
        except Chebubryator3000Error as exc:
            problems.append(f"профиль «{name}»: {exc}")
    hooks = [{"event": hook.event, "action": hook_action(hook)} for hook in bundle.hooks]
    commands += [f"хук «{hook.event}»: {hook.command or ' '.join(hook.argv)}" for hook in bundle.hooks if hook.command or hook.argv]
    servers = []
    for data in bundle.manifest.get("mcp") or []:
        if not isinstance(data, dict):
            continue
        try:
            spec = spec_from(data, "plugin")
            servers.append({**spec.to_dict(), "secrets": sorted({*spec.env.values(), *SECRET_REF.findall(' '.join(spec.headers.values()))})})
        except McpError as exc:
            problems.append(f"MCP-сервер: {exc}")
    frameworks = []
    for framework_id, path in sorted(bundle.frameworks.items()):
        try:
            manifest = load_bundle(path).manifest
            summary = trust_summary(manifest)
        except Chebubryator3000Error as exc:
            problems.append(f"фреймворк «{framework_id}»: {exc}")
            continue
        frameworks.append({"id": manifest.get("id"), "name": manifest.get("name"), "version": manifest.get("version"), **{key: summary[key] for key in ("allowed_scopes", "permissions", "permissions_profile", "budgets", "mcp", "connectors")}})
        commands += [f"фреймворк «{manifest.get('id')}»: {line}" for line in summary["commands"]]
    return {
        **{key: str(bundle.manifest.get(key) or "") for key in ("name", "version", "description", "author", "license")},
        "source": bundle.source,
        "skills": skills,
        "profiles": profiles,
        "hooks": hooks,
        "mcp": servers,
        "frameworks": frameworks,
        "commands": commands,
        "secrets": sorted({name for server in servers for name in server["secrets"]}),
        "problems": problems,
    }


def _version_tuple(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in str(text).split("."):
        digits = "".join(char for char in piece if char.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


# --- служба ------------------------------------------------------------------------------------------------------------


class PluginService:
    def __init__(self, core: Any) -> None:
        self.core = core
        self.home: Home = core.home
        self.db: Database = core.db

    # --- просмотр ----------------------------------------------------------------------------------------------------
    def list(self) -> list[Plugin]:
        return [_plugin(row) for row in self.db.query("SELECT * FROM plugins ORDER BY name")]

    def get(self, name: str) -> Plugin | None:
        row = self.db.one("SELECT * FROM plugins WHERE name = ?", (str(name or ""),))
        return _plugin(row) if row else None

    def inspect(self, source: str | Path) -> dict[str, Any]:
        """Сводка расширения без установки: источник только читается."""
        with self._open(source) as bundle:
            return describe(bundle)

    @contextmanager
    def _open(self, source: str | Path) -> Iterator[PluginBundle]:
        """Расширение по источнику: папка или файл — как есть, архив и репозиторий — во временной папке."""
        if needs_fetch(source):
            shown = redact_url(str(source).strip())
            with fetched(source, what="расширение") as folder:
                yield read_plugin(folder, source=shown)
            return
        path = Path(str(source)).expanduser()
        if not path.exists():
            raise NotFound(f"Расширение не найдено: {path}", code="plugin.not-found")
        yield read_plugin(path, source=str(source))

    # --- жизненный цикл -----------------------------------------------------------------------------------------------
    def install(self, source: str | Path, *, by: Actor, confirmed: bool = False) -> Plugin:
        """Установить расширение — только человек и только после показанной сводки (``confirmed``). Содержимое
        копируется в хранилище владельца; фреймворки расширения регистрируются черновиками — не активны."""
        self._human(by, "Устанавливать расширения")
        with self._open(source) as bundle:
            summary = describe(bundle)
            if not confirmed:
                raise Chebubryator3000Error("Расширение устанавливается только после того, как владелец увидел сводку и подтвердил", code="plugin.confirm", details={"summary": summary})
            required = str(bundle.manifest.get("chebubryator3000") or "")
            if required and _version_tuple(required) > _version_tuple(chebubryator3000.__version__):
                raise PluginError(f"Расширению нужна chebubryator3000 не ниже {required} (установлена {chebubryator3000.__version__})", [Violation("/chebubryator3000", "версия выше текущей", "version")])
            name, version = str(bundle.manifest["name"]), str(bundle.manifest["version"])
            existing = self.get(name)
            target = self.home.plugins_dir / name / version
            if target.exists():
                if existing is not None and existing.version == version and bundle.path.is_dir() and same_tree(bundle.path, target):
                    return existing  # та же версия с тем же содержимым: повторная установка ничего не меняет
                raise Chebubryator3000Error(f"Расширение {name} версии {version} уже сохранено с другим содержимым: поднимите версию", code="plugin.version-exists")
            if bundle.path.is_dir():
                _copy(bundle.path, target)
            else:
                target.mkdir(parents=True)
                shutil.copy2(bundle.path, target / bundle.path.name)
            framework_ids: list[str] = []
            try:
                for framework_id, path in sorted(bundle.frameworks.items()):
                    self.core.frameworks.register(path, by=by)  # черновик: активация — отдельное подтверждение владельца
                    framework_ids.append(framework_id)
            except Chebubryator3000Error:
                shutil.rmtree(target, ignore_errors=True)
                raise
            row = self.db.one("SELECT id FROM plugins WHERE name = ?", (name,))
            ts = now()
            fields = {  # сохраняется и при новой версии; включённость расширения при этом не меняется
                "version": version,
                "source": bundle.source,
                "path": str(target),
                "content_hash": stable_hash(bundle.manifest, length=16),
                "summary": json.dumps(summary, ensure_ascii=False),  # сводка, которую владелец подтвердил
                "description": str(bundle.manifest.get("description") or ""),
                "manifest": json.dumps(bundle.manifest, ensure_ascii=False),
                "installed_by_kind": by.kind,
                "installed_by_id": by.id,
                "frameworks": json.dumps(framework_ids),
                "updated_at": ts,
            }
            if row is None:
                columns = {"id": new_id("plugin"), "name": name, "trust": TRUSTED, "enabled": 1, "installed_at": ts, **fields}
                self.db.execute(f"INSERT INTO plugins ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})", tuple(columns.values()))
            else:
                self.db.execute(f"UPDATE plugins SET {', '.join(f'{key} = ?' for key in fields)} WHERE id = ?", (*fields.values(), str(row["id"])))
            self.core.audit.record("plugin.installed", actor=by, object=name, detail={"version": version, "source": bundle.source, "frameworks": framework_ids, "hooks": len(bundle.hooks), "mcp": len(bundle.manifest.get("mcp") or [])})
            self.core.events.append("plugin", "", SYSTEM_ACTOR, {"kind": "installed", "plugin": name, "version": version, "by": by.to_dict()})
            plugin = self.get(name)
            assert plugin is not None
            return plugin

    def uninstall(self, name: str, *, by: Actor) -> None:
        """Удалить расширение: его навыки, серверы, хуки и профили перестают действовать сразу; зарегистрированные
        им фреймворки остаются в реестре — их отключают и удаляют отдельно."""
        self._human(by, "Удалять расширения")
        plugin = self.get(name)
        if plugin is None:
            raise NotFound(f"Расширение «{name}» не установлено", code="plugin.not-found")
        root = self.home.plugins_dir / plugin.name
        if root.is_dir():
            shutil.rmtree(root)
        self.db.execute("DELETE FROM plugins WHERE name = ?", (plugin.name,))
        self.core.audit.record("plugin.uninstalled", actor=by, object=plugin.name, detail={"version": plugin.version})
        self.core.events.append("plugin", "", SYSTEM_ACTOR, {"kind": "uninstalled", "plugin": plugin.name, "version": plugin.version, "by": by.to_dict()})

    def set_enabled(self, name: str, enabled: bool, *, by: Actor) -> Plugin:
        self._human(by, "Включать и отключать расширения")
        plugin = self.get(name)
        if plugin is None:
            raise NotFound(f"Расширение «{name}» не установлено", code="plugin.not-found")
        if enabled != plugin.enabled:
            self.db.execute("UPDATE plugins SET enabled = ?, updated_at = ? WHERE name = ?", (1 if enabled else 0, now(), plugin.name))
            self.core.audit.record("plugin.enabled" if enabled else "plugin.disabled", actor=by, object=plugin.name)
        found = self.get(name)
        assert found is not None
        return found

    # --- вклад установленных расширений ---------------------------------------------------------------------------------
    def active(self) -> list[Plugin]:
        return [plugin for plugin in self.list() if plugin.enabled and Path(plugin.path).exists()]

    def skill_roots(self) -> list[tuple[str, Path, bool]]:
        """Каталоги навыков действующих расширений: область «плагин» — сразу после владельца."""
        return [("plugin", Path(plugin.path) / "skills", True) for plugin in self.active() if (Path(plugin.path) / "skills").is_dir()]

    def hook_specs(self) -> list[HookSpec]:
        specs: list[HookSpec] = []
        for plugin in self.active():
            tag = f"plugin:{plugin.name}"
            specs.extend(file_hooks(Path(plugin.path) / HOOKS_FILE, tag))
            specs.extend(manifest_hooks(plugin.manifest, tag))
        return specs

    def mcp_specs(self) -> list[tuple[str, dict[str, Any]]]:
        return [(f"plugin:{plugin.name}", data) for plugin in self.active() for data in plugin.manifest.get("mcp") or [] if isinstance(data, dict)]

    def profile_roots(self) -> list[tuple[Path, str]]:
        """Каталоги ``profiles`` действующих расширений — рядом с каталогом владельца и проекта."""
        return [(Path(plugin.path) / "profiles", f"plugin:{plugin.name}") for plugin in self.active() if (Path(plugin.path) / "profiles").is_dir()]

    @staticmethod
    def _human(by: Actor, what: str) -> None:
        if by.kind != "human":
            raise HumanOnly(f"{what} может только человек", code="policy.human-only")


def _copy(source: Path, target: Path) -> None:
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(".git", "__pycache__"))


def _plugin(row: Any) -> Plugin:
    return Plugin(
        id=str(row["id"]),
        name=str(row["name"]),
        version=str(row["version"] or ""),
        description=str(row["description"] or ""),
        path=str(row["path"] or ""),
        enabled=bool(row["enabled"]),
        source=str(row["source"] or ""),
        content_hash=str(row["content_hash"] or ""),
        summary=_json(row["summary"]),
        manifest=_json(row["manifest"]),
        installed_by=(str(row["installed_by_kind"] or ""), str(row["installed_by_id"] or "")),
        frameworks=[str(item) for item in _json_list(row["frameworks"])],
        installed_at=float(row["installed_at"] or 0),
    )


def _json(text: Any) -> dict[str, Any]:
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _json_list(text: Any) -> list[Any]:
    try:
        data = json.loads(text or "[]")
    except ValueError:
        return []
    return data if isinstance(data, list) else []


__all__ = ["DISABLED", "ENABLED", "MANIFEST_NAMES", "PLUGIN_SCHEMA", "TRUSTED", "Plugin", "PluginBundle", "PluginError", "PluginService", "check_manifest", "describe", "hook_action", "read_plugin"]
