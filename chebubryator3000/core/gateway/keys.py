"""Ключи шлюза: ``~/.chebubryator3000/gateway/.env`` — единственное место, где хранятся ключи провайдеров и сам ключ шлюза
(I-01, FR-LLM-001, FR-LLM-014).

В прямом режиме пакет шлюза читает ключ провайдера из этого файла в память процесса — не в окружение: так ключ не
достаётся песочнице и дочерним процессам и не попадает в конфигурацию, журнал, трассы и логи. Процессу LiteLLM файл
отдаётся иначе — тот читает его сам (``os.environ/…`` в ``litellm.yaml``).

Интерфейсу и CLI отдаются только имена записей: значения наружу не возвращаются никогда (I-17).
"""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path
from typing import Any

from chebubryator3000.core.paths import Home

GATEWAY_KEY_ENV = "CHEBUBRYATOR3000_GATEWAY_KEY"
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def parse_env(text: str) -> dict[str, str]:
    """Разбор ``.env``: ``ИМЯ=значение``, комментарии и пустые строки пропускаются, кавычки снимаются."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        values[name.strip()] = value.strip().strip('"').strip("'")
    return values


def read_env(path: Path) -> dict[str, str]:
    try:
        return parse_env(path.read_text(encoding="utf-8"))
    except OSError:
        return {}


def write_env(path: Path, values: dict[str, str]) -> None:
    """Записать ``.env`` целиком: временный файл с правами владельца, затем атомарная замена."""
    lines = "".join(f"{name}={value}\n" for name, value in values.items() if name and _NAME.match(name))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(lines, encoding="utf-8", newline="\n")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def is_env_name(name: str) -> bool:
    """Допустимое имя записи: как имя переменной окружения (латиница, цифры и ``_``, не с цифры)."""
    return bool(_NAME.match(name or ""))


def set_env_value(path: Path, name: str, value: str) -> None:
    if not _NAME.match(name):
        raise ValueError(f"«{name}» — не имя переменной окружения")
    values = read_env(path)
    values[name] = value
    write_env(path, values)


def remove_env_value(path: Path, name: str) -> bool:
    values = read_env(path)
    if name not in values:
        return False
    del values[name]
    write_env(path, values)
    return True


def set_provider_key(home: Home, env_name: str, value: str) -> None:
    """Записать ключ провайдера в ``.env`` шлюза — единственное место, где он хранится (FR-LLM-001)."""
    set_env_value(home.gateway_env_file, env_name, value)


def gateway_key(home: Home) -> str:
    """Ключ доступа к шлюзу (не провайдерский!): ``$CHEBUBRYATOR3000_GATEWAY_KEY`` → ``.env`` шлюза → создаётся."""
    env = os.environ.get(GATEWAY_KEY_ENV)
    if env:
        return env
    stored = read_env(home.gateway_env_file).get(GATEWAY_KEY_ENV)
    if stored:
        return stored
    key = "sk-chebubryator3000-" + secrets.token_hex(16)
    set_env_value(home.gateway_env_file, GATEWAY_KEY_ENV, key)
    return key


class ProviderKeys:
    """Записи ``.env`` шлюза в памяти процесса: чтение при каждом обращении следит за изменением файла, значения
    не выдаются никому, кроме заголовка запроса к провайдеру (FR-LLM-014)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._values: dict[str, str] = {}
        self._stamp: Any = None
        self.reload()

    def reload(self) -> None:
        self._values = read_env(self.path)
        try:
            self._stamp = self.path.stat().st_mtime_ns
        except OSError:
            self._stamp = None

    def _fresh(self) -> dict[str, str]:
        try:
            stamp = self.path.stat().st_mtime_ns
        except OSError:
            stamp = None
        if stamp != self._stamp:
            self.reload()
        return self._values

    def get(self, name: str) -> str:
        return self._fresh().get(name, "") if name else ""

    def has(self, name: str) -> bool:
        return bool(self.get(name))

    def names(self) -> list[str]:
        return sorted(self._fresh())

    def set(self, name: str, value: str) -> None:
        set_env_value(self.path, name, value)
        self.reload()

    def remove(self, name: str) -> bool:
        removed = remove_env_value(self.path, name)
        self.reload()
        return removed

    def scrub(self, text: str) -> str:
        """Заменить в тексте каждое хранимое значение на ``[ключ]`` — так ключ не утечёт через сообщение об ошибке."""
        for value in self._fresh().values():
            if len(value) >= 8 and value in text:
                text = text.replace(value, "[ключ]")
        return text


__all__ = ["GATEWAY_KEY_ENV", "ProviderKeys", "gateway_key", "is_env_name", "parse_env", "read_env", "remove_env_value", "set_env_value", "set_provider_key", "write_env"]
