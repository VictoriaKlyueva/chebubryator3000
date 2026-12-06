"""Хранилище секретов коннекторов — на хосте владельца (FR-ROLE-010, I-17).

Токены GitHub, Jira, Confluence лежат в ``~/.chebubryator3000/secrets.json``; ключ шифрования — рядом, в ``secrets.key``
(права только владельцу). Значение читает ровно одно место — коннектор в момент отправки, когда оно уходит в заголовок
HTTP-запроса. В контекст модели, в песочницу, в журнал и трассу оно не попадает: инструменты файлов не читают
секретные имена (``secret_tier``), события и аудит пишут только имена, аутбокс вычищает значения из предложений.

Шифрование — AES-GCM, когда установлен ``cryptography`` (``pip install chebubryator3000[secrets]``); без него файл хранится
открытым с правами «только владельцу» — об этом говорит ``status()``. Переменная окружения ``CHEBUBRYATOR3000_SECRET_<ИМЯ>`` важнее файла.
Ключи провайдеров моделей сюда не пишутся: их место — окружение шлюза (I-01).
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.telemetry import get_logger

log = get_logger("secrets")

NAME_PATTERN = r"^[A-Z][A-Z0-9_]{2,63}$"
ENV_PREFIX = "CHEBUBRYATOR3000_SECRET_"
REDACTED = "[секрет]"


class SecretError(Chebubryator3000Error):
    code = "secrets"


def _aesgcm() -> Any:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: PLC0415 - зависимость опциональна

        return AESGCM
    except Exception:  # noqa: BLE001 - без библиотеки хранилище работает открыто
        return None


def _owner_only(path: Path) -> None:
    """Права «только владельцу»: на POSIX — 0600; на Windows файл в профиле пользователя закрыт ACL профиля."""
    try:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


class SecretStore:
    def __init__(self, file: Path, key_file: Path | None = None, *, env: dict[str, str] | None = None) -> None:
        self.file = Path(file)
        self.key_file = Path(key_file) if key_file else self.file.with_suffix(".key")
        self._env = os.environ if env is None else env
        self._cache: dict[str, str] | None = None

    # --- чтение -------------------------------------------------------------------------------------------------
    def get(self, name: str) -> str | None:
        """Значение секрета или ``None``; ошибки называют только имя — значение не попадает ни в сообщение, ни в журнал."""
        from_env = self._env.get(ENV_PREFIX + name)
        if from_env:
            return from_env
        found = self._read().get(name)
        return str(found) if found else None

    def require(self, name: str) -> str:
        found = self.get(name)
        if not found:
            raise SecretError(
                f"Секрет «{name}» не задан: добавьте его командой `chebubryator3000 secrets set {name}` (управление секретами — только человек)",
                code="secrets.missing",
                details={"name": name},
            )
        return found

    def names(self) -> list[str]:
        return sorted({*self._read(), *(key[len(ENV_PREFIX) :] for key in self._env if key.startswith(ENV_PREFIX))})

    def status(self) -> dict[str, Any]:
        return {"file": str(self.file), "encrypted": self._encrypted, "names": self.names()}

    def redact(self, text: str) -> str:
        """Вычистить значения секретов из текста — предложение аутбокса, сообщение об ошибке."""
        for value in self._read().values():
            if len(value) >= 6:
                text = text.replace(value, REDACTED)
        return text

    # --- запись (только человек — FR-ROLE-002) --------------------------------------------------------------------
    def set(self, name: str, value: str) -> None:
        if not re.match(NAME_PATTERN, name):
            raise SecretError(
                f"Имя секрета «{name}» должно быть вида GITHUB_TOKEN: латиница верхним регистром, цифры, подчёркивание",
                code="secrets.name",
                details={"name": name},
            )
        if not value or "\n" in value:
            raise SecretError("Значение секрета пустое или многострочное", code="secrets.value")
        values = self._read()
        values[name] = value
        self._write(values)
        log.info("Секрет сохранён", name=name)

    def delete(self, name: str) -> bool:
        values = self._read()
        if name not in values:
            return False
        del values[name]
        self._write(values)
        log.info("Секрет удалён", name=name)
        return True

    # --- файл ---------------------------------------------------------------------------------------------------
    @property
    def _encrypted(self) -> bool:
        return self.key_file.exists() and _aesgcm() is not None

    def _read(self) -> dict[str, str]:
        if self._cache is not None:
            return dict(self._cache)
        values: dict[str, str] = {}
        if self.file.exists():
            try:
                raw = self.file.read_bytes()
                data = json.loads(raw.decode("utf-8") if raw[:1] == b"{" else self._decrypt(raw))
            except Exception as exc:  # noqa: BLE001 - повреждённый файл = нет секретов; значение в ошибку не попадает
                log.warning("Хранилище секретов не прочитано", error=type(exc).__name__)
                data = {}
            values = {str(key): str(value) for key, value in (data or {}).items() if value}
        self._cache = values
        return dict(values)

    def _write(self, values: dict[str, str]) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        if self._ensure_key():
            self.file.write_bytes(self._encrypt(json.dumps(values, ensure_ascii=False).encode("utf-8")))
        else:
            log.warning("Библиотека cryptography не установлена: секреты хранятся открытым текстом с правами «только владельцу» (pip install chebubryator3000[secrets])")
            self.file.write_text(json.dumps(values, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
        _owner_only(self.file)
        self._cache = dict(values)

    def _ensure_key(self) -> bool:
        """Шифрование доступно, когда есть библиотека и лежит ключ (создаётся при первой записи)."""
        AESGCM = _aesgcm()
        if AESGCM is None:
            return False
        if not self.key_file.exists():
            self.key_file.write_bytes(AESGCM.generate_key(bit_length=256))
            _owner_only(self.key_file)
        return True

    def _encrypt(self, data: bytes) -> bytes:
        nonce = os.urandom(12)
        return b"BM1" + nonce + _aesgcm()(self.key_file.read_bytes()).encrypt(nonce, data, None)

    def _decrypt(self, data: bytes) -> str:
        AESGCM = _aesgcm()
        if AESGCM is None or not self.key_file.exists():
            raise SecretError("Хранилище секретов зашифровано, а ключ или библиотека недоступны", code="secrets.key")
        return AESGCM(self.key_file.read_bytes()).decrypt(data[3:15], data[15:], None).decode("utf-8")


__all__ = ["ENV_PREFIX", "NAME_PATTERN", "REDACTED", "SecretError", "SecretStore"]
