"""Диагностика установки (NFR-008, FR-UI-017, FR-UI-023): один набор проверок для команды ``doctor`` и для экрана
диагностики в интерфейсе. Проверки ничего не меняют в системе; каждая объясняет, что не так и что сделать.

Уровни: ``error`` — без этого ядро не сможет ответить (общий итог «не в порядке»); ``warn`` — работает, но с
ограничением; ``info`` — справочно. Проверки сети (адрес и ключ провайдера) отключаются флагом ``network=False``.
"""

from __future__ import annotations

import shutil
import sys
from typing import Any

from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.gateway.catalog import ModelCatalog
from chebubryator3000.core.gateway.client import probe
from chebubryator3000.core.gateway.keys import GATEWAY_KEY_ENV, ProviderKeys
from chebubryator3000.core.gateway.manager import litellm_installed
from chebubryator3000.core.gateway.providers import PROVIDERS, host_of
from chebubryator3000.core.http import Http
from chebubryator3000.core.paths import Home

LEVELS = ("error", "warn", "info")
SANDBOX_HINT = "Нужен рантайм песочницы: Docker Desktop, WSL2, podman или bwrap. Без рантайма команды и код агента не выполняются — отказ, а не запуск на хосте (I-02)."


def _check(name: str, ok: bool, detail: str, *, hint: str = "", level: str = "error") -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail, "hint": hint, "level": level}


def _summary(checks: list[dict[str, Any]]) -> dict[str, Any]:
    errors = [item["name"] for item in checks if not item["ok"] and item["level"] == "error"]
    warnings = [item["name"] for item in checks if not item["ok"] and item["level"] == "warn"]
    return {"ok": not errors, "errors": errors, "warnings": warnings, "checks": checks}


async def gateway_checks(home: Home, config: CoreConfig, *, network: bool = True) -> list[dict[str, Any]]:
    """Шлюз и модель: режим, провайдер, ключ (по имени записи — значение не читается), алиасы, ответ адреса."""
    gateway = config.gateway
    catalog = ModelCatalog.load(home.catalog_file)
    keys = ProviderKeys(home.gateway_env_file)
    checks: list[dict[str, Any]] = []
    model = next((target for target in catalog.targets("standard") if target in catalog.models), "")
    if gateway.mode == "direct":
        if not gateway.provider:
            return [_check("провайдер модели", False, "не выбран — модель не настроена", hint="Настройки → Модель: выберите провайдера, вставьте ключ и модель.")]
        spec = PROVIDERS.get(gateway.provider)
        title = spec.title if spec else gateway.provider
        checks.append(_check("режим шлюза", True, f"напрямую к провайдеру «{title}» · {host_of(gateway.url)}", level="info"))
        if spec is not None and spec.key_env:
            stored = keys.has(spec.key_env)
            checks.append(_check("ключ провайдера", stored, f"сохранён в .env шлюза как {spec.key_env}" if stored else f"нет записи {spec.key_env}", hint="Вставьте ключ на экране настроек — он уйдёт только в ~/.chebubryator3000/gateway/.env."))
        if spec is None:
            checks.append(_check("провайдер модели", False, f"«{gateway.provider}» не входит в таблицу провайдеров", hint="Выберите провайдера заново в настройках."))
    else:
        installed = litellm_installed(gateway.litellm_command)
        checks.append(_check("режим шлюза", True, f"через LiteLLM Proxy · {host_of(gateway.url)}", level="info"))
        checks.append(_check("LiteLLM Proxy", installed, (shutil.which(gateway.litellm_command[0]) or gateway.litellm_command[0]) if installed else "не установлен: uv tool install 'litellm[proxy]'", hint="Либо установите LiteLLM, либо перейдите в настройках на режим «Напрямую к провайдеру»."))
        checks.append(_check("ключ шлюза", bool(gateway.api_key) or keys.has(GATEWAY_KEY_ENV), f"запись {GATEWAY_KEY_ENV} в .env шлюза" if keys.has(GATEWAY_KEY_ENV) else "создаётся при первом запуске шлюза", level="warn"))
    checks.append(_check("модели (алиасы)", catalog.configured(), model or "алиас standard не ведёт на модель каталога", hint="Укажите модель в настройках шлюза (chebubryator3000 setup)."))
    checks.append(_check("эмбеддинги", catalog.configured("embed"), f"модель {catalog.targets('embed')[0]}" if catalog.configured("embed") else "не настроены — память ищет по словам, а не по смыслу", hint="Необязательно: укажите модель эмбеддингов в настройках шлюза.", level="warn"))
    if network and model and gateway.url:
        secret = keys.get(gateway.api_key_env) if gateway.mode == "direct" else ""
        http = Http()
        try:
            result = await probe(http, gateway.url, secret, timeout_s=8.0)
        finally:
            await http.close()
        status = result.get("status")
        if result["ok"]:
            checks.append(_check("связь с моделью", True, f"{host_of(gateway.url)} отвечает · {result['latency_ms']} мс", level="info"))
        elif status == 404 and gateway.mode == "direct":
            checks.append(_check("связь с моделью", False, f"{host_of(gateway.url)} не отдаёт список моделей — проверьте тестовым вызовом в настройках", hint="Возможно, в адресе не хватает /v1 или провайдер не реализует /v1/models.", level="warn"))
        else:
            checks.append(_check("связь с моделью", False, str(result.get("detail") or "нет ответа"), hint="Проверьте адрес, ключ и доступ к сети; подробнее — «Проверить связь» в настройках."))
    return checks


def sandbox_check(state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Песочница: по состоянию работающего ядра, иначе — по наличию рантайма в PATH (I-02)."""
    if state is not None:
        available = bool(state.get("sandbox_available"))
        return _check("песочница", available, f"{state.get('sandbox_level')}, изоляция {state.get('isolation')}" if available else "нет доступного рантайма", hint="" if available else SANDBOX_HINT)
    found = [name for name in ("docker", "podman", "bwrap") if shutil.which(name)] + (["wsl"] if sys.platform == "win32" and shutil.which("wsl.exe") else [])
    return _check("песочница", bool(found), "рантайм в PATH: " + ", ".join(found) if found else "в PATH нет docker, podman, bwrap или wsl — точнее скажет работающее ядро", hint="" if found else SANDBOX_HINT, level="warn")


async def examine(home: Home, *, network: bool = True, sandbox: dict[str, Any] | None = None) -> dict[str, Any]:
    """Прогнать все проверки и вернуть итог: ``ok``, списки ошибок и замечаний, сами проверки."""
    try:
        config = CoreConfig.load(home)
        config_detail = str(home.config_file) if home.config_file.is_file() else "файла ещё нет — значения по умолчанию"
        config_ok = True
    except Chebubryator3000Error as exc:
        config, config_detail, config_ok = None, str(exc), False
    checks = [
        _check("Python ≥ 3.12", sys.version_info >= (3, 12), sys.version.split()[0]),
        _check("каталог владельца", home.root.is_dir(), str(home.root)),
        _check("конфигурация", config_ok, config_detail, hint="" if config_ok else "Исправьте config.yaml или удалите его — ядро создаст значения по умолчанию."),
        _check("база журнала", home.db_file.is_file(), str(home.db_file) if home.db_file.is_file() else "создаётся при первом запуске ядра", level="info"),
    ]
    if config is not None:
        checks.extend(await gateway_checks(home, config, network=network))
    checks.append(sandbox_check(sandbox))
    return _summary(checks)


def render(report: dict[str, Any]) -> str:
    """Диагностика текстом — для терминала."""
    marks = {"error": "✗", "warn": "!", "info": "·"}
    lines = []
    for item in report["checks"]:
        mark = "✓" if item["ok"] else marks.get(item["level"], "✗")
        lines.append(f"  {mark} {item['name']}: {item['detail']}" + (f"\n      → {item['hint']}" if item["hint"] and not item["ok"] else ""))
    return "\n".join(lines) + "\n" + ("всё в порядке" if report["ok"] else ("есть замечания" if not report["errors"] else "есть ошибки"))


__all__ = ["LEVELS", "examine", "gateway_checks", "render", "sandbox_check"]
