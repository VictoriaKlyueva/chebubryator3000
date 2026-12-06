"""Каталоги ядра: ``~/.chebubryator3000/`` (или ``$CHEBUBRYATOR3000_HOME``) и ``.chebubryator3000/`` проекта (ADR-0014, п. 5)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path


def default_home() -> Path:
    """Корень данных ядра: ``$CHEBUBRYATOR3000_HOME`` или ``~/.chebubryator3000``."""
    env = os.environ.get("CHEBUBRYATOR3000_HOME")
    return Path(env).expanduser().resolve() if env else Path.home().resolve() / ".chebubryator3000"


@dataclass(frozen=True)
class Home:
    """Раскладка файлов ядра. Всё личное — локально у владельца (NFR-006)."""

    root: Path

    @classmethod
    def default(cls) -> Home:
        return cls(default_home())

    # --- конфигурация -------------------------------------------------------------
    @property
    def config_file(self) -> Path:
        return self.root / "config.yaml"

    @property
    def agents_md(self) -> Path:
        """Глобальный файл инструкций владельца — вершина иерархии AGENTS.md (FR-CTX-001)."""
        return self.root / "AGENTS.md"

    @property
    def automaton_file(self) -> Path:
        """Таблица реплик эталонного диалогового автомата (FR-UI-011)."""
        return self.root / "automaton.yaml"

    # --- состояние ----------------------------------------------------------------
    @property
    def db_file(self) -> Path:
        """SQLite (WAL): журнал событий, задачи, фреймворки, память, usage (FR-CORE-014)."""
        return self.root / "chebubryator3000.db"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def log_file(self) -> Path:
        return self.logs_dir / "core.jsonl"

    @property
    def run_dir(self) -> Path:
        return self.root / "run"

    @property
    def endpoint_file(self) -> Path:
        """Адрес и токен работающего ядра — единственное, что знает тонкий клиент (ADR-0002)."""
        return self.run_dir / "endpoint.json"

    @property
    def pid_file(self) -> Path:
        return self.run_dir / "core.pid"

    @property
    def artifacts_dir(self) -> Path:
        """Полные выводы инструментов и артефакты ходов (события хранят ссылки, ADR-0003)."""
        return self.root / "artifacts"

    @property
    def exports_dir(self) -> Path:
        """Выгрузки журнала и трасс для отладки и приложений к отчёту (FR-OBS-007)."""
        path = self.root / "exports"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def heldout_dir(self) -> Path:
        """Held-out копии критериев приёмки — вне рабочей области агента (I-04)."""
        return self.root / "heldout"

    @property
    def snapshots_dir(self) -> Path:
        return self.root / "snapshots"

    @property
    def secrets_file(self) -> Path:
        """Хранилище секретов коннекторов (I-17); ключи провайдеров моделей сюда не пишутся."""
        return self.root / "secrets.json"

    @property
    def secrets_key_file(self) -> Path:
        return self.root / "secrets.key"

    # --- ресурсы ------------------------------------------------------------------
    @property
    def skills_dir(self) -> Path:
        return self.root / "skills"

    @property
    def profiles_dir(self) -> Path:
        return self.root / "profiles"

    @property
    def frameworks_dir(self) -> Path:
        return self.root / "frameworks"

    @property
    def plugins_dir(self) -> Path:
        return self.root / "plugins"

    @property
    def hooks_dir(self) -> Path:
        return self.root / "hooks"

    @property
    def evals_dir(self) -> Path:
        return self.root / "evals"

    @property
    def learning_dir(self) -> Path:
        """Предложения цикла улучшения: навыки и правки фреймворков из трасс (FR-MEM-011, FR-FW-023)."""
        return self.root / "learning"

    # --- шлюз ----------------------------------------------------------------------
    @property
    def gateway_dir(self) -> Path:
        """Конфигурация LiteLLM Proxy — отдельный процесс ``chebubryator3000-gw`` (ADR-0012)."""
        return self.root / "gateway"

    @property
    def gateway_env_file(self) -> Path:
        """Ключи провайдеров — только здесь, в окружении шлюза; ядро их не читывает (FR-LLM-001)."""
        return self.gateway_dir / ".env"

    @property
    def gateway_config_file(self) -> Path:
        return self.gateway_dir / "litellm.yaml"

    @property
    def catalog_file(self) -> Path:
        """Каталог моделей: алиасы, лимиты, цены (ADR-0026)."""
        return self.gateway_dir / "models.yaml"

    # --- проект ---------------------------------------------------------------------
    @staticmethod
    def project_dir(root: str | Path) -> Path:
        """Состояние проекта: ``<корень>/.chebubryator3000``."""
        return Path(root) / ".chebubryator3000"

    def ensure(self) -> Home:
        """Создать каталоги ядра (без каталогов проекта)."""
        for path in (
            self.root,
            self.logs_dir,
            self.run_dir,
            self.artifacts_dir,
            self.heldout_dir,
            self.snapshots_dir,
            self.skills_dir,
            self.profiles_dir,
            self.frameworks_dir,
            self.plugins_dir,
            self.hooks_dir,
            self.evals_dir,
            self.gateway_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
        return self


def read_text(path: Path, *, limit: int | None = None) -> str:
    """Чтение текста в UTF-8 (с BOM-толерантностью); при ``limit`` — не более ``limit`` байт."""
    data = path.read_bytes()
    if limit is not None:
        data = data[:limit]
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    return data.decode("utf-8", errors="replace")


def write_text_atomic(path: Path, text: str) -> None:
    """Атомарная запись текста: во временный файл, затем замена — читатели не видят половину файла."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def is_within(path: Path, root: Path) -> bool:
    """``path`` находится внутри ``root`` (по разрешённым путям, без учёта регистра на Windows)."""
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


# --- секреты (I-17) -------------------------------------------------------------------------------------------
# Явные секреты — запрет на чтение и правку агентом; неоднозначные имена (учётные данные, конфиги реестров) — вопрос.
# Образцы (``.env.example``) и открытые ключи (``.pub``) — не секреты.
_SECRET_DENY = re.compile(
    r"(^|/)(\.env(\.[^/]+)?|\.netrc|\.git-credentials|\.pgpass|\.htpasswd|[^/]+\.(pem|key|p12|pfx|jks|keystore)|id_(rsa|dsa|ecdsa|ed25519)|secrets?\.(ya?ml|json|toml)|chebubryator3000-secrets?)$",
    re.IGNORECASE,
)
_SECRET_ASK = re.compile(
    r"(^|/)(\.npmrc|\.pypirc|credentials\.json|[^/]*[-_.]credentials\.json|service[-_]account[^/]*\.json|[^/]*[-_.]token\.json|\.docker/config\.json)$",
    re.IGNORECASE,
)
_SECRET_OPEN = (".example", ".sample", ".template", ".dist", ".pub", ".schema.json")


def secret_tier(path: str | Path) -> str | None:
    """Насколько путь похож на секрет: ``"deny"`` (явный секрет), ``"ask"`` (неоднозначно) или ``None``."""
    parts = str(path).replace("\\", "/").split("/")
    name = parts[-1].lower()
    tail = "/".join(parts[-2:]).lower()
    if name.endswith(_SECRET_OPEN):
        return None
    if _SECRET_DENY.search(name):
        return "deny"
    if _SECRET_ASK.search(name) or _SECRET_ASK.search(tail):
        return "ask"
    return None


def secret_tier_in_text(text: str) -> str | None:
    """Упоминает ли команда (или другой текст) файл-секрет: строгость — максимум по всем упоминаниям."""
    worst: str | None = None
    for token in re.findall(r"[^\s'\"`;&|<>()]+", text or ""):
        tier = secret_tier(token)
        if tier == "deny":
            return "deny"
        if tier == "ask":
            worst = "ask"
    return worst
