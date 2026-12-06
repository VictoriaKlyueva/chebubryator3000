"""JSON с стабильной сериализацией, хэшированием и приведением к примитивам."""

from __future__ import annotations

import dataclasses
import enum
import hashlib
import json
from pathlib import Path
from typing import Any


def json_dumps(value: Any, *, indent: int | None = None, sort_keys: bool = True) -> str:
    """Сериализация без экранирования не-ASCII (русский текст остаётся читаемым)."""
    return json.dumps(to_jsonable(value), ensure_ascii=False, indent=indent, sort_keys=sort_keys, default=str)


def json_loads(text: str | bytes) -> Any:
    """Разбор JSON; ``None`` для пустой строки."""
    if text is None or text == "":
        return None
    return json.loads(text)


def to_jsonable(value: Any) -> Any:
    """Приведение dataclass / enum / Path / set / bytes к JSON-примитивам."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(to_jsonable(v) for v in value)
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    if hasattr(value, "model_dump"):
        return to_jsonable(value.model_dump())
    if hasattr(value, "to_dict"):
        return to_jsonable(value.to_dict())
    return str(value)


def canonical_json(value: Any) -> str:
    """Канонический вид для хэширования: отсортированные ключи, без лишних пробелов."""
    return json.dumps(to_jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stable_hash(value: Any, *, length: int | None = None) -> str:
    """SHA-256 канонического JSON. Одобрение привязывается к хэшу аргументов действия (I-05, FR-ROLE-007)."""
    digest = hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()
    return digest if length is None else digest[:length]


def file_sha256(path: str | Path, *, chunk: int = 1 << 20) -> str:
    """SHA-256 файла (доверие к хукам и навыкам — по хэшу)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def text_sha256(text: str) -> str:
    """SHA-256 текста в UTF-8."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def merge_dicts(base: dict[str, Any] | None, override: dict[str, Any] | None) -> dict[str, Any]:
    """Глубокое слияние словарей: ``override`` дополняет, а не заменяет вложенные словари."""
    result: dict[str, Any] = dict(base or {})
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge_dicts(result[key], value)
        else:
            result[key] = value
    return result


def deep_get(data: Any, path: str, default: Any = None) -> Any:
    """Значение по точечному пути ``a.b[0].c``; ``default``, если пути нет."""
    cur = data
    for part in _split_path(path):
        try:
            if isinstance(part, int):
                cur = cur[part]
            elif isinstance(cur, dict):
                if part not in cur:
                    return default
                cur = cur[part]
            else:
                return default
        except (KeyError, IndexError, TypeError):
            return default
    return cur


def _split_path(path: str) -> list[Any]:
    parts: list[Any] = []
    for piece in path.split("."):
        if not piece:
            continue
        if "[" in piece:
            name, _, rest = piece.partition("[")
            if name:
                parts.append(name)
            for index in rest.rstrip("]").split("]["):
                parts.append(int(index))
        else:
            parts.append(piece)
    return parts
