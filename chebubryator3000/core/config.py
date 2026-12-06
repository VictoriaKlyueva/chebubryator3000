"""Конфигурация ядра: ``~/.chebubryator3000/config.yaml`` + переменные окружения ``CHEBUBRYATOR3000_*``.

В конфигурации ядра нет ключей провайдеров — они живут только в шлюзе (FR-LLM-001).
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any

import yaml

from chebubryator3000.core.errors import ConfigError
from chebubryator3000.core.jsonutil import merge_dicts
from chebubryator3000.core.paths import Home, write_text_atomic

ALIASES: tuple[str, ...] = ("fast", "standard", "strong", "reasoner", "embed")


@dataclass
class GatewayConfig:
    """Единственный адрес моделей — адрес шлюза (I-01): без ``/v1``, клиент дописывает путь сам.

    Режим ``litellm`` — отдельный процесс LiteLLM Proxy; режим ``direct`` — прямой OpenAI-совместимый режим пакета
    шлюза без LiteLLM (FR-LLM-014, ADR-0027). В конфигурации нет ключей провайдеров: в прямом режиме хранится только
    имя записи в ``.env`` шлюза (I-01).
    """

    mode: str = "litellm"  # litellm | direct
    url: str = "http://127.0.0.1:4001"  # адрес текущего режима: LiteLLM Proxy или API провайдера
    litellm_url: str = "http://127.0.0.1:4001"  # адрес LiteLLM Proxy: к нему возвращаемся при переключении режимов
    provider: str = ""  # прямой режим: идентификатор провайдера в таблице шлюза
    api_key_env: str = ""  # прямой режим: ИМЯ записи с ключом провайдера в .env шлюза
    api_key: str = ""  # ключ самого шлюза (не провайдера); по умолчанию из $CHEBUBRYATOR3000_GATEWAY_KEY или .env шлюза
    timeout_s: float = 180.0
    stream: bool = True
    retries: int = 3
    backoff_s: float = 1.5
    aliases: dict[str, str] = field(default_factory=lambda: {"main": "standard"})
    autostart: bool = True  # ядро поднимает процесс шлюза, если он не отвечает
    litellm_command: list[str] = field(default_factory=lambda: ["litellm"])


@dataclass
class BudgetLimits:
    """Лимиты на уровне (владелец, проект, задача, ход, роль): мягкий порог — предупреждение, жёсткий — остановка."""

    tokens: int | None = None
    money: float | None = None  # в условных единицах каталога моделей
    steps: int | None = None
    seconds: float | None = None
    soft_ratio: float = 0.8
    period: str | None = None  # "day" | "month" | None (за всё время)

    def limit(self, kind: str) -> float | None:
        return getattr(self, kind, None)


@dataclass
class ContextConfig:
    """Политика контекста (FR-CTX-012): порог, стратегия сжатия, размер хвоста."""

    threshold: float = 0.8  # заполненность окна, при которой начинается ужимание
    target: float = 0.5  # целевой размер после ужимания
    strategy: str = "staged"  # staged (складывание → хвосты → реинжекция → суммаризация) | summarize | fold
    tail_tokens: int = 20_000
    skill_section_chars: int = 6000  # длиннее — навык подаётся разделами: оглавление, затем выбранные разделы (FR-CTX-015)
    skill_picker: str = "rules"  # rules (оглавление, раздел выбирает диалоговая модель) | model (разделы подбирает решатель-модель; его отказ — весь навык)
    read_max_tokens: int = 25_000  # лимит чтения файла (FR-CTX-011)
    tool_output_max_chars: int = 30_000  # инлайн-лимит вывода инструмента (FR-CORE-007)
    agents_md_max_bytes: int = 32 * 1024  # на один файл
    agents_md_total_max_bytes: int = 64 * 1024  # суммарно на цепочку
    window_default: int = 128_000  # если каталог модели не знает окна
    summarize_alias: str = "fast"
    turn_snapshots: str = "git"  # git | always | off — снимок рабочей области перед ходом, чтобы разговор откатывался вместе с файлами (FR-CORE-030)


@dataclass
class SandboxConfig:
    level: str = "container"  # container | vm | none (только отладка, с флагом владельца — FR-SBX-006)
    runtime: str = "auto"  # auto | docker | podman | bwrap | wsl
    image: str = "chebubryator3000-sandbox:latest"
    isolation: str = "workspace-write"  # read-only | workspace-write | full (FR-SBX-002)
    network: str = "none"  # none | allowlist (FR-SBX-003): allowlist требует прокси с ACL
    network_name: str = ""  # docker-сеть с прокси исходящего трафика
    proxy_url: str = ""  # адрес allowlist-прокси внутри этой сети, например http://egress:3128
    allowlist: list[str] = field(default_factory=list)  # справочно: домены, разрешённые в ACL прокси
    allow_unsandboxed: bool = False  # явный флаг владельца; каждое применение — в аудит
    host_tools: bool = False  # хост-брокер нативных инструментов (ADR-0015), по умолчанию выключен
    cpus: float = 2.0
    memory: str = "2g"
    pids_limit: int = 256
    timeout_default_s: float = 120.0
    timeout_max_s: float = 600.0
    shell_profile: str = "auto"  # auto | pwsh | bash | zsh
    python: str = "python"  # интерпретатор внутри песочницы для код-режима (FR-CORE-016)
    wsl_distro: str = ""  # пусто — дистрибутив WSL по умолчанию
    output_max_chars: int = 2_000_000  # удерживается в памяти; полное — в файл артефактов хода


@dataclass
class PermissionsConfig:
    mode: str = "default"  # default | plan | auto (режим новой сессии; «auto» — только с одобрения человека)
    # Подтверждать риск выше уровня: low (спрашивать всё, кроме чтения) | medium — по умолчанию: изменения внутри
    # песочницы не спрашивают, HIGH и UNKNOWN — спрашивают | high | never. destroy и возможности человека — всегда спрашивают.
    confirm_above: str = "medium"
    unknown_confirm: bool = True  # UNKNOWN → спросить (FR-ROLE-014)
    judge: str = "off"  # off | shadow | active — судья разрешений (FR-ROLE-012)
    judge_threshold: float = 0.85  # уверенность судьи, достаточная для автосогласования ask в active-режиме
    judge_timeout_s: float = 20.0
    rules: list[dict[str, Any]] = field(default_factory=list)  # правила владельца (область system, источник config)


@dataclass
class TelemetryConfig:
    level: str = "info"
    otlp_endpoint: str = ""  # пусто — трассы только в памяти ядра (просмотр из CLI/веба)
    otlp_headers: dict[str, str] = field(default_factory=dict)
    console: bool = False


@dataclass
class WebConfig:
    host: str = "127.0.0.1"  # по умолчанию только localhost (ADR-0016)
    port: int = 0  # 0 — первый свободный
    token: str = ""  # пусто — генерируется при первом запуске и хранится в endpoint.json
    open_browser: bool = False


@dataclass
class CoreConfig:
    home: Home = field(default_factory=Home.default)
    gateway: GatewayConfig = field(default_factory=GatewayConfig)
    budgets: dict[str, BudgetLimits] = field(
        default_factory=lambda: {
            # Бюджеты по умолчанию включены с первого запуска (NFR-007, FR-UI-015).
            "owner": BudgetLimits(money=5.0, tokens=2_000_000, period="day"),
            "project": BudgetLimits(money=30.0, period="day"),
            "task": BudgetLimits(tokens=1_500_000, money=15.0),
            "run": BudgetLimits(tokens=400_000, steps=150, seconds=3 * 3600),
        }
    )
    context: ContextConfig = field(default_factory=ContextConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    permissions: PermissionsConfig = field(default_factory=PermissionsConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    web: WebConfig = field(default_factory=WebConfig)
    timezone: str = ""  # пусто — локальная зона хоста
    default_alias: str = "standard"
    stop_rules: dict[str, int] = field(default_factory=lambda: {"nudge_after": 3, "stop_after": 6, "gate_returns": 2})
    memory: dict[str, Any] = field(
        default_factory=lambda: {"write_policy": "explicit", "index_limit": 20, "auto_recall": True}
    )
    mcp: list[dict[str, Any]] = field(default_factory=list)  # MCP-серверы владельца: {name, transport, command, args, env, url, headers}
    hooks: dict[str, Any] = field(default_factory=dict)  # хуки владельца: {PreToolUse: [{matcher, command, timeout_s}], …}
    connectors: dict[str, Any] = field(default_factory=dict)  # разделы коннекторов: jira: {base_url, project}, github: {repo}, confluence: {base_url, space}
    outbox: dict[str, Any] = field(
        default_factory=lambda: {"max_attempts": 5, "backoff_s": 2.0, "poll_s": 5.0}
    )  # повторы отправки: попыток, начальная пауза (с), период фоновой отправки
    scheduler: dict[str, Any] = field(
        default_factory=lambda: {"tick_s": 15.0, "misfire": "skip", "grace_s": 300.0}
    )  # планировщик: период тика (с); при пропуске — skip (пропустить) или catch_up (догнать одним запуском); запаздывание, которое ещё не пропуск (с)
    assistant: dict[str, Any] = field(
        default_factory=lambda: {
            "default_channel": "web",  # канал напоминаний и результатов по умолчанию: web | cli | telegram
            "search": {"provider": "duckduckgo"},  # веб-поиск: duckduckgo | brave (секрет BRAVE_API_KEY) | searxng (url)
            "web": {"allow_private": False, "max_chars": 20000, "timeout_s": 20.0},  # чтение страниц: частные сети, лимит текста, таймаут
        }
    )
    # личный ассистент (FR-AST): канал по умолчанию, провайдер веб-поиска, чтение страниц, календари — assistant.calendars
    notifications: dict[str, Any] = field(default_factory=lambda: {"channels": []})  # внешние каналы, куда уходит каждое уведомление: telegram (FR-UI-009)
    proxy: str | None = None  # исходящие запросы ядра: None — как у системы, "" — напрямую, иначе адрес прокси http://…
    setup_done: bool = False

    # --- загрузка и сохранение -------------------------------------------------------------------
    @classmethod
    def load(cls, home: Home | Path | None = None, *, project_overrides: dict[str, Any] | None = None) -> CoreConfig:
        """Конфигурация = значения по умолчанию ← ``config.yaml`` ← ``$CHEBUBRYATOR3000_*`` ← переопределения проекта."""
        if home is None:
            home = Home.default()
        elif not isinstance(home, Home):
            home = Home(Path(home))
        data: dict[str, Any] = {}
        if home.config_file.exists():
            try:
                loaded = yaml.safe_load(home.config_file.read_text("utf-8"))
            except yaml.YAMLError as exc:
                raise ConfigError(f"config.yaml не разбирается: {exc}") from exc
            if loaded:
                data = loaded
        data = merge_dicts(data, _env_overrides())
        if project_overrides:
            data = merge_dicts(data, project_overrides)
        cfg = cls.from_dict(data, home=home)
        cfg.home = home
        return cfg

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None, *, home: Home | str | Path | None = None) -> CoreConfig:
        """Конфигурация из словаря (файл, окружение, тест): ``home`` — каталог владельца или готовый ``Home``."""
        data = data or {}
        cfg = cls(home=home if isinstance(home, Home) else Home(Path(home) if home is not None else default_home()))
        return _apply(cfg, data)

    def to_dict(self) -> dict[str, Any]:
        return _strip_home(asdict(self))

    def save(self, path: Path | None = None) -> None:
        """Записать ``config.yaml`` (секциями, ключи отсортированы только внутри секций)."""
        data = self.to_dict()
        text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
        write_text_atomic(path or self.home.config_file, text)


def _strip_home(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_home(v) for k, v in value.items() if k != "home"}
    if isinstance(value, list):
        return [_strip_home(v) for v in value]
    return value


def _env_overrides() -> dict[str, Any]:
    out: dict[str, Any] = {}
    if os.environ.get("CHEBUBRYATOR3000_GATEWAY_URL"):
        out.setdefault("gateway", {})["url"] = os.environ["CHEBUBRYATOR3000_GATEWAY_URL"]
    if os.environ.get("CHEBUBRYATOR3000_GATEWAY_KEY"):
        out.setdefault("gateway", {})["api_key"] = os.environ["CHEBUBRYATOR3000_GATEWAY_KEY"]
    if os.environ.get("CHEBUBRYATOR3000_WEB_HOST"):
        out.setdefault("web", {})["host"] = os.environ["CHEBUBRYATOR3000_WEB_HOST"]
    if os.environ.get("CHEBUBRYATOR3000_WEB_PORT"):
        out.setdefault("web", {})["port"] = int(os.environ["CHEBUBRYATOR3000_WEB_PORT"])
    if os.environ.get("CHEBUBRYATOR3000_PERMISSION_MODE"):
        out.setdefault("permissions", {})["mode"] = os.environ["CHEBUBRYATOR3000_PERMISSION_MODE"]
    if os.environ.get("CHEBUBRYATOR3000_LOG_LEVEL"):
        out.setdefault("telemetry", {})["level"] = os.environ["CHEBUBRYATOR3000_LOG_LEVEL"]
    if os.environ.get("CHEBUBRYATOR3000_OTLP_ENDPOINT"):
        out.setdefault("telemetry", {})["otlp_endpoint"] = os.environ["CHEBUBRYATOR3000_OTLP_ENDPOINT"]
    if os.environ.get("CHEBUBRYATOR3000_TZ"):
        out["timezone"] = os.environ["CHEBUBRYATOR3000_TZ"]
    return out


def _apply(cfg: CoreConfig, data: dict[str, Any]) -> CoreConfig:
    """Рекурсивно наложить словарь на вложенные dataclass (неизвестные ключи — ошибка конфигурации)."""
    for key, value in data.items():
        if key not in {f.name for f in fields(cfg)}:
            raise ConfigError(f"Неизвестный параметр конфигурации: {key}")
        current = getattr(cfg, key)
        if key == "budgets":
            budgets = dict(cfg.budgets)
            for scope, limits in (value or {}).items():
                base = budgets.get(scope, BudgetLimits())
                budgets[scope] = _apply_fields(base, limits, f"budgets.{scope}")
            cfg.budgets = budgets
        elif isinstance(current, dict):
            setattr(cfg, key, dict(value))
        elif hasattr(current, "__dataclass_fields__"):
            setattr(cfg, key, _apply_fields(current, value, key))
        else:
            setattr(cfg, key, value)
    return cfg


def _apply_fields(obj: Any, data: dict[str, Any] | None, where: str) -> Any:
    data = data or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: ожидается отображение")
    changes: dict[str, Any] = {}
    for key, value in data.items():
        if key not in {f.name for f in fields(obj)}:
            raise ConfigError(f"Неизвестный параметр конфигурации: {where}.{key}")
        changes[key] = value
    return replace(obj, **changes)


def with_overrides(cfg: CoreConfig, **changes: Any) -> CoreConfig:
    """Копия конфигурации с заменёнными полями верхнего уровня."""
    return replace(cfg, **changes)
