"""Шлюз как отдельный процесс: конфигурация LiteLLM Proxy из каталога и его запуск (ADR-0012).

Ядро не импортирует LiteLLM: оно только пишет ``litellm.yaml`` (алиасы → модели, fallback'ы, лимиты, бюджеты) и
запускает ``litellm --config …`` дочерним процессом. Ключи провайдеров читает сам шлюз из ``.env``.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.gateway.catalog import ModelCatalog
from chebubryator3000.core.gateway import keys
from chebubryator3000.core.gateway.providers import PROVIDERS
from chebubryator3000.core.paths import Home
from chebubryator3000.core.telemetry import get_logger

log = get_logger("gateway.litellm")

# Ключи шлюза и провайдеров — в ``.env`` шлюза; имена экспортированы здесь для прежних импортов.
GATEWAY_KEY_ENV = keys.GATEWAY_KEY_ENV
gateway_key = keys.gateway_key
set_provider_key = keys.set_provider_key


def render_litellm_config(catalog: ModelCatalog, *, host: str, port: int, master_key: str | None) -> dict[str, Any]:
    """Конфигурация LiteLLM Proxy: для каждого алиаса — записи ``model_list`` (несколько = fallback'ы)."""
    model_list: list[dict[str, Any]] = []
    for alias in catalog.aliases:
        for target in catalog.targets(alias):
            if target not in catalog.models:
                continue  # алиас не настроен владельцем — в конфигурацию шлюза не попадает
            profile = catalog.models[target]
            provider = catalog.providers.get(profile.provider, {})
            params: dict[str, Any] = {"model": target}
            table = PROVIDERS.get(profile.provider)
            base = str(provider.get("base_url") or "").rstrip("/")
            own_address = bool(base) and base != (table.base_url.rstrip("/") if table is not None else None)  # владелец указал не стандартный адрес
            if profile.provider == "custom" or (own_address and (table is None or table.direct)):
                params["model"] = "openai/" + target.split("/", 1)[1]  # свой адрес для LiteLLM — OpenAI-совместимый релей с api_base
                params["api_base"] = base + "/v1"
            elif own_address:
                params["api_base"] = base
            api_key_env = provider.get("api_key_env")
            if api_key_env:
                params["api_key"] = f"os.environ/{api_key_env}"
            if provider.get("extra"):
                params.update(provider["extra"])
            if profile.rpm:
                params["rpm"] = profile.rpm
            if alias == "embed":
                params["mode"] = "embedding"
            model_list.append({"model_name": alias, "litellm_params": params})
    return {
        "model_list": model_list,
        "router_settings": {
            "routing_strategy": "simple-shuffle",
            "num_retries": 3,
            "allowed_fails": 2,
            "cooldown_time": 20,
        },
        "litellm_settings": {"drop_params": True, "num_retries": 3, "request_timeout": 180},
        "general_settings": {"master_key": f"os.environ/{GATEWAY_KEY_ENV}"} if master_key else {},
        "server_settings": {"host": host, "port": port},
    }


def write_gateway_config(home: Home, catalog: ModelCatalog, *, host: str = "127.0.0.1", port: int = 4001) -> Path:
    """Записать ``litellm.yaml`` и вернуть путь."""
    config = render_litellm_config(catalog, host=host, port=port, master_key=gateway_key(home))
    home.gateway_dir.mkdir(parents=True, exist_ok=True)
    path = home.gateway_config_file
    path.write_text(
        "# Сгенерировано ядром «chebubryator3000» из models.yaml — правьте каталог, а не этот файл.\n"
        + yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
        newline="\n",
    )
    return path


def gateway_port(url: str) -> int:
    parsed = urlparse(url)
    return parsed.port or (443 if parsed.scheme == "https" else 80)


class GatewayProcess:
    """Дочерний процесс LiteLLM Proxy, управляемый ядром (``gateway.autostart``)."""

    def __init__(self, config: CoreConfig, catalog: ModelCatalog) -> None:
        self.config = config
        self.catalog = catalog
        self.proc: subprocess.Popen[bytes] | None = None

    def available(self) -> bool:
        return bool(shutil.which(self.config.gateway.litellm_command[0])) or os.path.exists(self.config.gateway.litellm_command[0])

    async def ensure(self) -> tuple[bool, str]:
        """Поднять шлюз, если нужно. Возвращает ``(запущен этим процессом, пояснение)``."""
        from chebubryator3000.core.http import Http

        home = self.config.home
        http = Http()
        try:
            resp = await http.request("GET", self.config.gateway.url.rstrip("/") + "/health/liveliness", timeout=3)
            if resp.ok:
                return False, "шлюз уже работает"
        except Exception:  # noqa: BLE001
            pass
        finally:
            await http.close()
        if not self.available():
            return False, (
                "LiteLLM не установлен. Поставьте шлюз: uv tool install 'litellm[proxy]' (или pipx), затем повторите."
            )
        write_gateway_config(home, self.catalog, port=gateway_port(self.config.gateway.url))
        env = {**keys.read_env(home.gateway_env_file), **os.environ}  # переменные вызывающего процесса важнее файла
        log_file = open(home.logs_dir / "gateway.log", "ab")
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        self.proc = subprocess.Popen(  # noqa: S603 - команда из конфигурации владельца
            [*self.config.gateway.litellm_command, "--config", str(home.gateway_config_file), "--host", "127.0.0.1", "--port", str(gateway_port(self.config.gateway.url))],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            cwd=str(home.gateway_dir),
            env=env,
            **kwargs,
        )
        deadline = time.monotonic() + 60
        http = Http()
        try:
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    return False, f"Процесс шлюза завершился с кодом {self.proc.returncode}; см. {home.logs_dir / 'gateway.log'}"
                try:
                    resp = await http.request("GET", self.config.gateway.url.rstrip("/") + "/health/liveliness", timeout=2)
                    if resp.ok:
                        return True, "шлюз запущен ядром"
                except Exception:  # noqa: BLE001
                    pass
                await asyncio.sleep(0.5)
        finally:
            await http.close()
        return False, "Шлюз не ответил за 60 с"

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


def wait_for_gateway(url: str, timeout_s: float = 30.0) -> bool:
    """Синхронная проверка доступности шлюза (для CLI)."""
    import urllib.request

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url.rstrip("/") + "/health/liveliness", timeout=2) as resp:
                if resp.status < 500:
                    return True
        except (OSError, ValueError):
            time.sleep(0.4)
    return False


def main_gateway(argv: list[str] | None = None) -> int:
    """``chebubryator3000 gateway``: запустить шлюз в текущем процессе (альтернатива автозапуску ядром)."""
    args = list(sys.argv[1:] if argv is None else argv)
    home = Home.default()
    config = CoreConfig.load(home)
    catalog = ModelCatalog.load(home.catalog_file)
    if not catalog.configured():
        print("Алиасы не настроены: добавьте модели в", home.catalog_file, file=sys.stderr)
        return 2
    path = write_gateway_config(home, catalog, port=gateway_port(config.gateway.url))
    for name, value in keys.read_env(home.gateway_env_file).items():
        os.environ.setdefault(name, value)
    command = [*config.gateway.litellm_command, "--config", str(path)]
    if "--" in args:
        command += args[args.index("--") + 1 :]
    print(f"chebubryator3000-gw: {' '.join(command)}", flush=True)
    proc = subprocess.run(command, cwd=str(home.gateway_dir))  # noqa: S603
    return proc.returncode
