"""Настройка шлюза данными, без правки YAML (FR-UI-015, FR-UI-019, FR-UI-020, FR-LLM-014).

Один и тот же код обслуживает мастер первой настройки в интерфейсе, экран настроек и команду ``chebubryator3000
setup``: выбор провайдера и модели записывает каталог моделей (``models.yaml``: алиасы → ``<провайдер>/<модель>``),
режим шлюза — ``config.yaml``, ключ провайдера — только ``.env`` шлюза (I-01). Владельцу не нужно открывать ни один
из трёх файлов.

Прямой режим (``direct``) не требует LiteLLM; режим ``litellm`` подключает процесс LiteLLM Proxy (ADR-0012, ADR-0027).
Изменение режима, адреса или модели вступает в силу после перезапуска ядра — интерфейс делает это кнопкой; смена
ключа — сразу, без перезапуска.
"""

from __future__ import annotations

from typing import Any

import yaml

from chebubryator3000.core.config import BudgetLimits, CoreConfig
from chebubryator3000.core.errors import ConfigError
from chebubryator3000.core.gateway.catalog import ModelCatalog
from chebubryator3000.core.gateway.client import MODES
from chebubryator3000.core.gateway.keys import ProviderKeys, is_env_name, set_env_value
from chebubryator3000.core.gateway.litellm import gateway_port, write_gateway_config
from chebubryator3000.core.gateway.providers import PROVIDERS, Provider, catalog_key, normalize_base_url, provider_of
from chebubryator3000.core.paths import Home

CHAT_ALIASES = ("standard", "fast")  # алиасы диалога: всегда ведут на выбранную модель
EXTRA_ALIASES = ("strong", "reasoner")  # без отдельного выбора — та же модель, чтобы алиас всегда отвечал
DEFAULT_MAX_OUTPUT = 8192
DEFAULT_LITELLM_URL = "http://127.0.0.1:4001"  # запись ``litellm_url`` по умолчанию: она ничего не говорит о реальном адресе шлюза


def read_catalog(home: Home) -> dict[str, Any]:
    """Каталог моделей как словарь (пустой, если файла ещё нет)."""
    if home.catalog_file.is_file():
        try:
            data = yaml.safe_load(home.catalog_file.read_text("utf-8")) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"Каталог моделей не разбирается ({home.catalog_file}): {exc}") from exc
        return dict(data) if isinstance(data, dict) else {}
    return {}


def write_catalog(home: Home, data: dict[str, Any]) -> ModelCatalog:
    """Проверить каталог и записать его в ``models.yaml``; вернуть загруженный объект."""
    catalog = ModelCatalog.from_dict(data)
    catalog.save(home.catalog_file)
    return catalog


def _provider_entry(current: Any, spec: Provider, address: str) -> dict[str, Any]:
    """Запись ``providers.<id>``: адрес API (без ``/v1`` — его дописывает клиент) и имя записи ключа. Адрес пишется всегда:
    каталог читает владелец, и ему видно, куда уходит запрос."""
    entry = dict(current) if isinstance(current, dict) else {}
    if address:
        entry["base_url"] = normalize_base_url(address)
    if spec.key_env:
        entry["api_key_env"] = spec.key_env
    else:
        entry.pop("api_key_env", None)
    return entry


def _extra_alias(current: Any, models: dict[str, Any], spec: Provider, target: str, chosen: str | None) -> dict[str, Any]:
    """Алиас «сложных задач» (``strong``, ``reasoner``): следует за диалоговой моделью, пока ему не выбрали отдельную.

    ``chosen`` — явный выбор формы: имя модели выбранного провайдера или ключ каталога (``<провайдер>/<модель>``);
    пустая строка возвращает алиас за диалоговой моделью, ``None`` — выбора не было. Отдельной моделью алиас считает
    только цель с отметкой ``pinned`` — её ставит форма; любая другая следует за диалоговой, чтобы смена провайдера не
    оставляла алиас на прежнем. У отдельной модели резерв — диалоговая (FR-LLM-003).
    """
    current = current if isinstance(current, dict) else {}
    targets = list(current.get("targets") or [])
    alive = bool(targets) and all(name in models for name in targets)
    if chosen is None and alive and current.get("pinned"):
        extra, pinned = targets[0], bool(current.get("pinned"))
    else:
        pinned = bool(chosen)
        extra = target if not chosen else chosen if chosen in models else catalog_key(spec.id, chosen)
        if chosen and extra not in models and extra != target:
            models[extra] = {"provider": spec.id, "context_window": spec.context_window, "max_output": DEFAULT_MAX_OUTPUT}
    entry = {key: value for key, value in current.items() if key not in ("targets", "fallbacks", "pinned")}
    entry["targets"] = [extra]
    if extra != target:
        fallbacks = list(current.get("fallbacks") or [])
        entry["fallbacks"] = fallbacks if "standard" in fallbacks else ["standard", *fallbacks]
    if pinned:
        entry["pinned"] = True
    return entry


def catalog_for(
    provider: str,
    model: str,
    *,
    keep: dict[str, Any] | None = None,
    base_url: str = "",
    context_window: int = 0,
    max_output: int = 0,
    embed_provider: str = "",
    embed_model: str = "",
    strong_model: str | None = None,
) -> dict[str, Any]:
    """Каталог по выбору владельца: модель провайдера под алиасами диалога; прежние записи сохраняются.

    ``embed_provider``/``embed_model`` задают модель эмбеддингов (у того же или другого провайдера) — алиас ``embed``;
    без них прежняя настройка эмбеддингов не трогается. ``strong_model`` — отдельная модель для алиасов ``strong`` и
    ``reasoner``.
    """
    spec = provider_of(provider)
    target = catalog_key(provider, model or spec.default_model)
    address = (base_url or spec.base_url).strip().rstrip("/")
    if address:
        normalize_base_url(address)  # проверка формата: только http и https
    data = dict(keep or {})
    providers = dict(data.get("providers") or {})
    providers[provider] = _provider_entry(providers.get(provider), spec, address)
    models = dict(data.get("models") or {})
    old = models.get(target) if isinstance(models.get(target), dict) else {}
    models[target] = {
        **old,
        "provider": provider,
        "context_window": int(context_window or old.get("context_window") or spec.context_window),
        "max_output": int(max_output or old.get("max_output") or DEFAULT_MAX_OUTPUT),
    }
    aliases = dict(data.get("aliases") or {})
    for alias in CHAT_ALIASES:
        aliases[alias] = {"targets": [target]}
    for alias in EXTRA_ALIASES:
        aliases[alias] = _extra_alias(aliases.get(alias), models, spec, target, strong_model)
    if embed_model:
        espec = provider_of(embed_provider or provider)
        etarget = catalog_key(espec.id, embed_model)
        if espec.id != provider:  # другой провайдер: его запись уже могла быть задана с своим адресом — адрес сохраняем
            known = providers.get(espec.id)
            providers[espec.id] = _provider_entry(known, espec, str(known.get("base_url") or "") if isinstance(known, dict) else "")
        eold = models.get(etarget) if isinstance(models.get(etarget), dict) else {}
        models[etarget] = {"context_window": espec.context_window, "max_output": DEFAULT_MAX_OUTPUT, **eold, "provider": espec.id}
        aliases["embed"] = {"targets": [etarget]}
    return {**data, "providers": providers, "models": models, "aliases": aliases}


def needs_litellm(provider: str) -> bool:
    """Провайдер не говорит по OpenAI-совместимому протоколу — только через LiteLLM Proxy."""
    return not provider_of(provider).direct


def default_mode(provider: str) -> str:
    """Режим по умолчанию для провайдера: прямой (без LiteLLM), если тот OpenAI-совместимый."""
    return "litellm" if needs_litellm(provider) else "direct"


def apply_settings(
    home: Home,
    config: CoreConfig,
    *,
    mode: str = "direct",
    provider: str,
    model: str = "",
    base_url: str = "",
    key: str = "",
    embed_provider: str = "",
    embed_model: str = "",
    strong_model: str | None = None,
    context_window: int = 0,
    max_output: int = 0,
    budget_day: str = "",
) -> dict[str, Any]:
    """Записать настройки шлюза: ключ — в ``.env`` шлюза, модель — в каталог, режим — в ``config.yaml``.

    Пустой ``key`` не трогает сохранённый. Возвращает отчёт без секретов: режим, провайдер, адрес, имя записи ключа,
    факт сохранения ключа и признак ``restart`` — новый адрес и модель берёт только перезапущенное ядро.
    """
    spec = provider_of(provider)
    mode = str(mode or "direct").strip().lower()
    if mode not in MODES:
        raise ConfigError(f"Неизвестный режим шлюза «{mode}»: {' или '.join(MODES)}", code="gateway.mode")
    if mode == "direct" and not spec.direct:
        raise ConfigError(f"«{spec.title}» отвечает только по своему протоколу — выберите режим LiteLLM Proxy или провайдера OpenRouter", code="gateway.mode")
    if not (base_url or spec.base_url):
        raise ConfigError("Для своего провайдера нужен адрес API (например, https://example.ru/v1)", code="gateway.url")
    if embed_model and mode == "direct" and not provider_of(embed_provider or provider).direct:
        raise ConfigError(f"Эмбеддинги «{(embed_provider or provider)}» недоступны в прямом режиме — выберите OpenAI-совместимого провайдера", code="gateway.provider")
    address = (base_url or spec.base_url).strip().rstrip("/")
    url = normalize_base_url(address)
    key_stored = False
    if key:
        if not spec.key_env:
            raise ConfigError(f"«{spec.title}» — локальный сервер, ключ не нужен", code="gateway.provider")
        set_env_value(home.gateway_env_file, spec.key_env, key.strip())
        key_stored = True
    data = catalog_for(provider, model, keep=read_catalog(home), base_url=address, context_window=context_window, max_output=max_output, embed_provider=embed_provider, embed_model=embed_model, strong_model=strong_model)
    catalog = write_catalog(home, data)
    gateway = config.gateway
    if mode == "direct":
        if gateway.mode != "direct":
            # адрес, по которому LiteLLM работает сейчас, сохраняем: к нему вернёмся. Запись лителлм-адреса по умолчанию
            # не считается — у конфигурации с другим портом шлюза действующий адрес знает только ``url``
            gateway.litellm_url = gateway.litellm_url if gateway.litellm_url != DEFAULT_LITELLM_URL else gateway.url
        gateway.mode, gateway.url = "direct", url
    else:
        if gateway.mode == "direct" and not gateway.litellm_url:
            gateway.litellm_url = "http://127.0.0.1:4001"
        gateway.mode = "litellm"
        gateway.url = gateway.litellm_url
    gateway.provider, gateway.api_key_env = spec.id, spec.key_env
    if budget_day not in ("", None):
        owner = config.budgets.get("owner") or BudgetLimits(period="day")
        config.budgets["owner"] = BudgetLimits(money=float(budget_day), tokens=owner.tokens, steps=owner.steps, seconds=owner.seconds, period=owner.period)
    config.setup_done = True
    config.save()
    if mode == "litellm":
        write_gateway_config(home, catalog, port=gateway_port(gateway.url))
    target = catalog_key(spec.id, model or spec.default_model)
    strong = next((name for name in catalog.targets("strong") if name != target), "")
    return {
        "mode": gateway.mode,
        "provider": spec.id,
        "url": gateway.url,
        "model": target,
        "strong_model": strong,
        "key_env": spec.key_env,
        "key_stored": key_stored,
        "litellm_required": mode == "litellm",
        "catalog": str(home.catalog_file),
        "config": str(home.config_file),
        "restart": True,
    }


def store_key(home: Home, keys: ProviderKeys | None, name: str, value: str) -> dict[str, Any]:
    """Записать ключ по имени записи (например, ``OPENROUTER_API_KEY``); в отчёте — только имя и факт сохранения."""
    if not is_env_name(name):
        raise ConfigError(f"«{name}» — не имя переменной окружения", code="gateway.key")
    value = value.strip()
    if not value:
        raise ConfigError("Ключ пуст — вставьте ключ провайдера", code="gateway.key")
    if keys is not None:
        keys.set(name, value)
    else:
        set_env_value(home.gateway_env_file, name, value)
    return {"name": name, "stored": True}


def providers_table() -> list[dict[str, Any]]:
    """Таблица провайдеров для интерфейса и CLI (без секретов — в ней только имена записей ключей)."""
    return [spec.to_dict() for spec in PROVIDERS.values()]


__all__ = ["CHAT_ALIASES", "DEFAULT_MAX_OUTPUT", "apply_settings", "catalog_for", "default_mode", "needs_litellm", "providers_table", "read_catalog", "store_key", "write_catalog"]
