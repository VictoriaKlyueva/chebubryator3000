"""Манифест фреймворка: загрузка YAML/JSON-бандла, проверка по JSON Schema, параметры установки (FR-FW-001, FR-FW-002, FR-FW-022).

Пять граней манифеста (FR-FW-002): типы задач и процедуры; роли и назначения; правила; ресурсы; профили агентности и контроля —
любая грань может быть пуста (обязательны только ``id``, ``name``, ``version``).

Бандл — папка с ``framework.yaml`` (манифест), ``FRAMEWORK.md`` (инструкции), ``skills/<имя>/SKILL.md``,
``profiles/<имя>/PROFILE.md`` и ресурсами; либо один файл ``*.framework.yaml``. Значения манифеста могут ссылаться
на параметры установки как ``${имя}``: подстановка происходит при разрешении фреймворка для сессии, после проверки
типов и пределов параметров.
"""

from __future__ import annotations

import functools
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema
import yaml

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.sources import extract_zip

SCHEMA_FILE = Path(__file__).with_name("manifest.schema.json")
MANIFEST_NAMES: tuple[str, ...] = ("framework.yaml", "framework.yml", "manifest.yaml", "manifest.yml")
INSTRUCTIONS_FILE = "FRAMEWORK.md"
MANIFEST_SUFFIX = ".framework.yaml"
LEVELS: tuple[str, ...] = ("L0", "L1", "L2", "L3", "L4", "L5")
CONTROL_LEVELS: tuple[str, ...] = ("C0", "C1", "C2", "C3")
FREE_PROCEDURE = "free"
SCHEMA_PROSE: frozenset[str] = frozenset({"description", "title", "$comment", "examples", "default", "$schema", "$id"})

_PARAMETER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


@dataclass(slots=True)
class Violation:
    """Одно нарушение манифеста: где (JSON pointer), что и по какой причине."""

    path: str
    message: str
    code: str = "schema"  # schema | parameter | reference | graph | terminal-gate | agency-level | control-ceiling | expression | semantics

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "code": self.code, "message": self.message}

    def __str__(self) -> str:
        return f"{self.path}: {self.message} [{self.code}]"


class ManifestError(Chebubryator3000Error):
    def __init__(self, message: str, violations: list[Violation]) -> None:
        super().__init__(message, code="framework.invalid", details={"violations": [v.to_dict() for v in violations]})
        self.violations = violations


# --- загрузка -------------------------------------------------------------------------------------------------------


def load_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_FILE.read_text("utf-8"))


@functools.cache
def schema_outline() -> dict[str, Any]:
    """Схема манифеста без описаний, примеров и умолчаний — в таком виде её получает модель-синтезатор (FR-FW-008)."""
    return _outline(load_schema())


def _outline(node: Any) -> Any:
    if isinstance(node, dict):
        return {key: _outline(value) for key, value in node.items() if key not in SCHEMA_PROSE}
    if isinstance(node, list):
        return [_outline(item) for item in node]
    return node


def parse_manifest(text: str) -> dict[str, Any]:
    """Разобрать YAML/JSON манифеста. Ошибка разбора — с указанием места (FR-FW-001)."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ManifestError("Манифест не разобрался", [Violation("", f"ошибка YAML: {exc}", "parse")]) from exc
    if not isinstance(data, dict):
        raise ManifestError("Манифест должен быть отображением (объектом) верхнего уровня", [Violation("", "верхний уровень — не объект", "parse")])
    for hook in data.get("hooks") or []:
        if isinstance(hook, dict) and True in hook and "on" not in hook:
            hook["on"] = hook.pop(True)  # YAML без кавычек читает ключ «on» как истину (YAML 1.1) — возвращаем ему имя
    return data


def validate_schema(data: dict[str, Any]) -> list[Violation]:
    """Проверка по JSON Schema; каждое нарушение — с JSON pointer."""
    validator = jsonschema.Draft202012Validator(load_schema())
    violations: list[Violation] = []
    for error in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path)):
        pointer = "/" + "/".join(str(part) for part in error.absolute_path)
        violations.append(Violation(pointer or "/", error.message[:400]))
    return violations


def parameters_of(manifest: dict[str, Any]) -> dict[str, Any]:
    return dict(manifest.get("parameters") or {})


def resolve_parameters(manifest: dict[str, Any], given: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[Violation]]:
    """Значения параметров: по умолчанию ← переданные при установке; типы, пределы и обязательность проверяются (FR-FW-022)."""
    values: dict[str, Any] = {}
    violations: list[Violation] = []
    given = given or {}
    known = parameters_of(manifest)
    for name in given:
        if name not in known:
            violations.append(Violation(f"/parameters/{name}", f"неизвестный параметр установки «{name}»", "parameter"))
    for name, spec in known.items():
        path = f"/parameters/{name}"
        kind = str(spec.get("type", "string"))
        value = given.get(name, spec.get("default"))
        if value is None:
            if spec.get("required"):
                violations.append(Violation(path, f"обязательный параметр «{name}» не задан", "parameter"))
            continue
        value, problem = _coerce(value, kind)
        if problem:
            violations.append(Violation(path, problem, "parameter"))
            continue
        options = spec.get("options")
        if options and value not in options:
            violations.append(Violation(path, f"значение {value!r} вне допустимых: {', '.join(map(str, options))}", "parameter"))
            continue
        if spec.get("min") is not None and isinstance(value, (int, float)) and value < spec["min"]:
            violations.append(Violation(path, f"значение {value} меньше минимума {spec['min']}", "parameter"))
        if spec.get("max") is not None and isinstance(value, (int, float)) and value > spec["max"]:
            violations.append(Violation(path, f"значение {value} больше максимума {spec['max']}", "parameter"))
        values[name] = value
    return values, violations


def _coerce(value: Any, kind: str) -> tuple[Any, str | None]:
    if kind == "integer":
        if isinstance(value, bool):
            return None, "ожидалось целое число"
        if isinstance(value, int):
            return value, None
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return int(value), None
        return None, f"ожидалось целое число, получено {value!r}"
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None, f"ожидалось число, получено {value!r}"
        try:
            return float(value), None
        except ValueError:
            return None, f"ожидалось число, получено {value!r}"
    if kind == "boolean":
        if isinstance(value, bool):
            return value, None
        if value in ("true", "false", "yes", "no", 1, 0):
            return value in ("true", "yes", 1), None
        return None, f"ожидалось true/false, получено {value!r}"
    if kind == "alias":
        return str(value), None if re.fullmatch(r"[A-Za-z0-9_.-]+", str(value)) else "алиас содержит недопустимые символы"
    if isinstance(value, (dict, list)):
        return None, "ожидалась строка"
    return str(value), None


def references(data: Any) -> set[str]:
    """Все параметры, на которые ссылается манифест."""
    found: set[str] = set()
    if isinstance(data, str):
        found.update(_PARAMETER.findall(data))
    elif isinstance(data, dict):
        for key, value in data.items():
            found.update(references(key))
            found.update(references(value))
    elif isinstance(data, list):
        for item in data:
            found.update(references(item))
    return found


def interpolate(data: Any, values: dict[str, Any]) -> Any:
    """Подставить ``${имя}``: строка из одной ссылки принимает тип параметра, иначе — текстовая подстановка."""
    if isinstance(data, str):
        whole = _PARAMETER.fullmatch(data.strip())
        if whole and whole.group(1) in values:
            return values[whole.group(1)]
        return _PARAMETER.sub(lambda m: str(values.get(m.group(1), m.group(0))), data)
    if isinstance(data, dict):
        return {interpolate(key, values): interpolate(value, values) for key, value in data.items()}
    if isinstance(data, list):
        return [interpolate(item, values) for item in data]
    return data


def render(manifest: dict[str, Any], params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Манифест с подставленными параметрами установки; нарушения параметров — исключение со списком.

    ``${имя}`` — только параметры установки. Ввод процедур подставляется в задания шагов на исполнении как ``{имя}``."""
    values, violations = resolve_parameters(manifest, params)
    for name in sorted(references(manifest) - set(values)):
        violations.append(Violation("", f"манифест ссылается на необъявленный или незаданный параметр «${" + name + "}»", "parameter"))
    if violations:
        raise ManifestError("Параметры установки не прошли проверку", violations)
    return interpolate(manifest, values)


def content_hash(manifest: dict[str, Any]) -> str:
    return stable_hash(manifest)


# --- бандл ----------------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class Bundle:
    manifest: dict[str, Any]
    instructions: str  # FRAMEWORK.md
    path: Path  # папка бандла (для ресурсов) или файл манифеста
    files: list[str] = field(default_factory=list)
    skills: dict[str, Path] = field(default_factory=dict)  # имя навыка → папка
    profiles: dict[str, Path] = field(default_factory=dict)  # имя профиля → папка
    source: str = ""  # откуда: папка, архив, файл

    @property
    def is_dir(self) -> bool:
        return self.path.is_dir()


def load_bundle(source: str | Path) -> Bundle:
    """Загрузить бандл из папки, одного файла ``*.framework.yaml`` или zip-архива (FR-FW-009).

    Архив распаковывается во временную папку рядом с источником; пути внутри архива проверяются — без «..» и абсолютных.
    """
    path = Path(source)
    if path.is_dir():
        return _load_dir(path, source=f"dir:{path}")
    if path.suffix.lower() == ".zip":
        return _load_zip(path)
    if path.is_file():
        manifest = parse_manifest(path.read_text("utf-8"))
        return Bundle(manifest, "", path, [path.name], {}, {}, source=f"file:{path.name}")
    raise Chebubryator3000Error(f"Бандл фреймворка не найден: {path}", code="framework.not-found")


def _load_dir(directory: Path, *, source: str, files: list[str] | None = None) -> Bundle:
    manifest_file = next((directory / name for name in MANIFEST_NAMES if (directory / name).is_file()), None)
    if manifest_file is None:
        raise ManifestError("В бандле нет манифеста (framework.yaml)", [Violation("", "файл манифеста не найден", "bundle")])
    manifest = parse_manifest(manifest_file.read_text("utf-8"))
    instructions_file = directory / INSTRUCTIONS_FILE
    instructions = instructions_file.read_text("utf-8") if instructions_file.is_file() else ""
    skills_dir, profiles_dir = directory / "skills", directory / "profiles"
    skills = {child.name: child for child in skills_dir.iterdir() if child.is_dir() and (child / "SKILL.md").is_file()} if skills_dir.is_dir() else {}
    profiles = {child.name: child for child in profiles_dir.iterdir() if child.is_dir() and any((child / n).is_file() for n in ("PROFILE.md", "profile.yaml"))} if profiles_dir.is_dir() else {}
    listing = files if files is not None else sorted(str(p.relative_to(directory)).replace("\\", "/") for p in directory.rglob("*") if p.is_file())
    return Bundle(manifest, instructions, directory, listing, skills, profiles, source)


def _load_zip(archive: Path) -> Bundle:
    """Архив распаковывается рядом с источником (в папку с тем же именем); пути внутри проверяются — без «..» и абсолютных."""
    root = extract_zip(archive, archive.with_suffix(""), MANIFEST_NAMES)
    return _load_dir(root, source=f"zip:{archive.name}")


def trust_summary(manifest: dict[str, Any], params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Сводка того, что запрашивает фреймворк (FR-FW-009): права, команды, хуки, MCP, коннекторы, сеть, бюджеты.

    Параметры установки (переданные или по умолчанию) подставляются везде, где человек читает значения, — в
    командах, хуках, бюджетах и агентности, — чтобы он видел реальное число и реальную команду, а не ``${имя}``;
    незаданные обязательные параметры остаются как есть — их видно до установки.
    """
    commands: list[str] = []
    values, _problems = resolve_parameters(manifest, params)
    shown = interpolate(manifest, values) if values else manifest
    for name, validator in (shown.get("validators") or {}).items():
        if validator.get("run"):
            commands.append(f"валидатор «{name}»: {validator['run']}")
    for proc_name, procedure in (shown.get("procedures") or {}).items():
        for node_id, node in (procedure.get("nodes") or {}).items():
            if node.get("run"):
                commands.append(f"шаг «{proc_name}.{node_id}»: {node['run']}")
            if node.get("uses") or node.get("via") == "outbox":
                gate = {"auto": " (гейт: детерминированный, без вопроса)", "human": " (гейт: одобрение человека)"}.get(str(node.get("gate") or ""), "")
                commands.append(f"шаг «{proc_name}.{node_id}»: внешняя система {node.get('uses') or node.get('action')}" + (" через аутбокс" if node.get("via") == "outbox" else " НАПРЯМУЮ") + gate)
    hooks = shown.get("hooks") or []
    for hook in hooks:
        if hook.get("command"):
            commands.append(f"хук «{hook['on']}»: {hook['command']}")
        if hook.get("argv"):
            commands.append(f"хук «{hook['on']}»: {' '.join(str(part) for part in hook['argv'])}")
    resources = shown.get("resources") or {}
    control = shown.get("control") or {}
    rules = shown.get("rules") or []
    return {
        "id": manifest.get("id"),
        "version": manifest.get("version"),
        "allowed_scopes": manifest.get("allowed_scopes") or ["session"],
        "commands": commands,
        "hooks": [dict(hook) for hook in hooks],
        "mcp": [dict(server) for server in resources.get("mcp") or []],
        "connectors": list(resources.get("connectors") or []),
        "permissions": [rule for rule in rules if rule.get("kind") == "permission"],
        "permissions_profile": dict(control.get("permissions") or {}),
        "budgets": dict(control.get("budgets") or {}),
        "agency": dict(shown.get("agency") or {}),
        "control_level": control.get("level"),
        "limits": [rule for rule in rules if rule.get("kind") == "limit"],
        "instruction_rules": sum(1 for rule in rules if rule.get("kind") == "instruction"),
    }


__all__ = [
    "CONTROL_LEVELS",
    "FREE_PROCEDURE",
    "INSTRUCTIONS_FILE",
    "LEVELS",
    "MANIFEST_NAMES",
    "MANIFEST_SUFFIX",
    "Bundle",
    "ManifestError",
    "Violation",
    "content_hash",
    "interpolate",
    "load_bundle",
    "load_schema",
    "parameters_of",
    "parse_manifest",
    "references",
    "render",
    "resolve_parameters",
    "schema_outline",
    "trust_summary",
    "validate_schema",
]
