"""Управление шлюзом из интерфейса и CLI (FR-UI-019, FR-UI-020, FR-LLM-015): показать настройки, проверить связь,
применить новые, сменить ключ. Функции принимают ядро (``CoreServices``) — их зовут операции домена ``gateway``
(``core/admin.py``), мастер первой настройки и экран настроек; CLI говорит с ними через тот же контракт.

Наружу уходят только имена записей ключей: значения лежат в ``.env`` шлюза и уходят лишь в заголовок запроса
к провайдеру (I-01, I-17). Применение настроек пишет файлы, но не трогает конфигурацию работающего процесса — новый
адрес, режим и модель берёт только перезапущенное ядро; смена ключа действует сразу.
"""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.errors import ValidationError
from chebubryator3000.core.events import Actor
from chebubryator3000.core.gateway.catalog import DEFAULT_ALIASES
from chebubryator3000.core.gateway.providers import host_of
from chebubryator3000.core.gateway.setup import apply_settings, providers_table, store_key

SETTINGS = ("mode", "provider", "model", "strong_model", "base_url", "key", "embed_provider", "embed_model", "context_window", "max_output", "budget_day")
MODES = (
    {"id": "direct", "title": "Напрямую к провайдеру", "note": "Без LiteLLM: ядро само говорит с OpenAI-совместимым API провайдера. Ничего не нужно устанавливать."},
    {"id": "litellm", "title": "Через LiteLLM Proxy", "note": "Отдельный процесс-шлюз: знает все протоколы (в том числе Anthropic и Google), маршрутизирует алиасы. Нужно установить LiteLLM."},
)


def describe(core: Any) -> dict[str, Any]:
    """Настройки шлюза одним снимком — для мастера, экрана настроек и диагностики; без значений ключей."""
    config, catalog, keys = core.config.gateway, core.catalog, core.gateway_keys
    owner = core.config.budgets.get("owner")
    return {
        "mode": config.mode,
        "modes": [dict(item) for item in MODES],
        "url": config.url,
        "litellm_url": config.litellm_url,
        "provider": config.provider,
        "key_env": config.api_key_env,
        "key_stored": keys.has(config.api_key_env),
        "key_names": keys.names(),
        "model": core.gateway.model_for("standard") if catalog.configured() else "",
        "strong_model": next((name for name in catalog.targets("strong") if name not in catalog.targets("standard")), ""),
        "aliases": {alias: {"targets": catalog.targets(alias), "configured": catalog.configured(alias)} for alias in DEFAULT_ALIASES},
        "providers": [{**row, "key_stored": keys.has(row["key_env"])} for row in providers_table()],
        "health": dict(core.gateway.last_health),
        "setup_done": bool(core.config.setup_done),
        "budget_day": float(owner.money) if owner is not None else 0.0,
        "litellm": {
            "installed": litellm_installed(config.litellm_command),
            "autostart": bool(config.autostart),
            "command": list(config.litellm_command),
            "note": core.gateway_note,
        },
        "env_file": str(core.home.gateway_env_file),
    }


def litellm_installed(command: list[str]) -> bool:
    import os
    import shutil

    return bool(command) and (bool(shutil.which(command[0])) or os.path.exists(command[0]))


async def check(core: Any, *, url: str = "", key: str = "", key_env: str = "", actor: Actor | None = None) -> dict[str, Any]:
    """Проверка связи (FR-LLM-015): адрес и ключ — сохранённые или кандидаты из формы (тогда ключ ещё не записан)."""
    result = await core.gateway.check(url=url, key=key, key_env=key_env)
    if actor is not None:
        core.audit.record("gateway.check", actor=actor, object=host_of(url or core.config.gateway.url), detail={"ok": bool(result.get("ok")), "status": result.get("status"), "candidate": bool(key or url)})
    return result


async def test_model(core: Any, alias: str = "standard", *, actor: Actor | None = None) -> dict[str, Any]:
    """Настоящий короткий вызов модели (FR-LLM-015): подтверждает адрес, ключ, имя модели и расход."""
    result = await core.gateway.test(alias)
    if actor is not None:
        core.audit.record("gateway.test", actor=actor, object=alias, detail={"ok": bool(result.get("ok")), "code": result.get("code")})
    return result


def apply(core: Any, settings: dict[str, Any], *, actor: Actor | None = None) -> dict[str, Any]:
    """Применить настройки шлюза из формы: файлы записываются, работающее ядро ждёт перезапуска (``restart``)."""
    unknown = sorted(set(settings) - set(SETTINGS))
    if unknown:
        raise ValidationError(f"Неизвестные настройки шлюза: {', '.join(unknown)}", code="gateway.settings")
    candidate = CoreConfig.from_dict(core.config.to_dict(), home=core.home)  # копия: работающую конфигурацию не трогаем
    extra = {"strong_model": settings["strong_model"]} if "strong_model" in settings else {}  # пустое значение — вернуться за диалоговой моделью
    report = apply_settings(core.home, candidate, **{name: value for name, value in settings.items() if name != "strong_model" and value not in (None, "")}, **extra)
    if actor is not None:
        core.audit.record("gateway.settings", actor=actor, object=report["provider"], detail={name: report[name] for name in ("mode", "provider", "url", "model", "strong_model", "key_env", "key_stored")})
    return report


def set_key(core: Any, name: str, value: str, *, actor: Actor | None = None) -> dict[str, Any]:
    """Записать ключ провайдера в ``.env`` шлюза; действует сразу — клиент перечитывает файл (FR-UI-020)."""
    report = store_key(core.home, core.gateway_keys, name, value)
    core.gateway.reload()
    if actor is not None:
        core.audit.record("gateway.key", actor=actor, object=name, detail={"stored": True})
    return report


def remove_key(core: Any, name: str, *, actor: Actor | None = None) -> dict[str, Any]:
    """Удалить запись ключа из ``.env`` шлюза (ключ, которым ядро работает сейчас, — тоже можно: решение владельца)."""
    removed = core.gateway_keys.remove(name)
    core.gateway.reload()
    if actor is not None:
        core.audit.record("gateway.key", actor=actor, object=name, detail={"stored": False, "removed": removed})
    return {"name": name, "removed": removed}


__all__ = ["MODES", "SETTINGS", "apply", "check", "describe", "litellm_installed", "remove_key", "set_key", "test_model"]
