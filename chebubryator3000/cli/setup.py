"""Первый запуск (FR-UI-015, FR-UI-019, NFR-008) и управление шлюзом. Вопросы — по одному, ключ модели уходит только в
``.env`` шлюза (I-01), манифесты редактировать не нужно: ``chebubryator3000 setup`` доводит до первого ответа.

Настройка пишет те же файлы, что мастер в интерфейсе (``core/gateway/setup.py``): каталог моделей
(``~/.chebubryator3000/gateway/models.yaml``: алиасы → ``<провайдер>/<модель>``), режим шлюза в ``config.yaml`` и ключ.
По умолчанию — прямой режим без LiteLLM (FR-LLM-014); режим LiteLLM Proxy (ADR-0012, ADR-0027) нужен только
провайдерам с собственным протоколом. Проверка связи (FR-LLM-015) — та же, что в мастере.

Путь «установка → ``chebubryator3000 setup`` → первый ответ» по README укладывается в 15 минут (NFR-008)."""

from __future__ import annotations

import getpass
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.gateway.catalog import ModelCatalog
from chebubryator3000.core.gateway.client import probe
from chebubryator3000.core.gateway.keys import ProviderKeys, gateway_key as proxy_key
from chebubryator3000.core.gateway.litellm import gateway_port, wait_for_gateway, write_gateway_config
from chebubryator3000.core.gateway.manager import litellm_installed
from chebubryator3000.core.gateway.providers import PROVIDERS as PROVIDER_TABLE
from chebubryator3000.core.gateway.providers import Provider
from chebubryator3000.core.gateway.setup import apply_settings, default_mode, providers_table, store_key
from chebubryator3000.core.http import Http
from chebubryator3000.core.paths import Home
from chebubryator3000.core.service import connect, pid_alive, running_endpoint, stop_daemon, terminate

PROVIDERS: dict[str, tuple[str, str, str, int]] = {row["id"]: (row["title"], row["key_env"], row["default_model"], row["context_window"]) for row in providers_table()}
MODES: dict[str, tuple[str, str]] = {
    # ключ: (название, пояснение)
    "direct": ("Напрямую к провайдеру", "без LiteLLM: ничего устанавливать не нужно"),
    "litellm": ("Через LiteLLM Proxy", "отдельный процесс-шлюз: нужен установленный LiteLLM"),
}


class Ask:
    """Вопрос по одному; в канале (не терминал) ответ берётся из ``answers`` по очереди, иначе — значение по умолчанию."""

    def __init__(self, answers: list[str] | None = None, interactive: bool | None = None) -> None:
        self.answers = list(answers or [])
        self.interactive = sys.stdin.isatty() if interactive is None else interactive

    def text(self, title: str, default: str = "") -> str:
        if self.answers:
            return self.answers.pop(0)
        if not self.interactive:
            return default
        print(f"\n{title}" + (f" [{default}]" if default else ""))
        value = input("> ").strip()
        return value or default

    def choice(self, title: str, options: dict[str, tuple[str, ...]], default: str) -> str:
        if self.answers:
            return self.answers.pop(0)
        if not self.interactive:
            return default
        print(f"\n{title}")
        for index, key in enumerate(options, 1):
            print(f"  {index}) {options[key][0]}")
        answer = input(f"номер или название [{options[default][0]}] > ").strip().lower()
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return list(options)[int(answer) - 1]
        return answer if answer in options else default

    def secret(self, title: str) -> str:
        if self.answers:
            return self.answers.pop(0)
        if not self.interactive:
            return ""
        print(f"\n{title}")
        return getpass.getpass("> ").strip()


def _spec(provider: str) -> Provider | None:
    return PROVIDER_TABLE.get(str(provider or "").strip().lower())


async def setup(home: Home, io: Any, *, provider: str = "", model: str = "", key: str = "", budget: str = "", trust: bool | None = None, cwd: Path | None = None, answers: list[str] | None = None, check: bool = True, launch: bool = True, mode: str = "", url: str = "", embed_provider: str = "", embed_model: str = "", restart: bool = True) -> int:
    """Установка → ключ модели в ``.env`` шлюза → «chebubryator3000» отвечает. С ключами ``--provider --model --key`` — без вопросов."""
    ask = Ask(answers)
    provider = (provider or ask.choice("Какой провайдер модели будете использовать?", PROVIDERS, "openai")).lower()
    spec = _spec(provider)
    if spec is None:
        io.err(f"Неизвестный провайдер «{provider}»: {', '.join(PROVIDERS)}")
        return 2
    mode = (mode or default_mode(provider)).strip().lower()
    if mode not in MODES:
        io.err(f"Неизвестный режим шлюза «{mode}»: {' или '.join(MODES)}")
        return 2
    model = model or ask.text(f"Модель {spec.title} (идентификатор у провайдера)", spec.default_model)
    address = url or (ask.text("Адрес API (например, https://example.ru/v1)", "") if spec.id == "custom" else "")
    if spec.key_env and not key:
        key = ask.secret(f"Ключ API {spec.title} — уйдёт только в {home.gateway_env_file}, на экран не выводится")
    config = CoreConfig.load(home)
    limit = budget or ask.text("Дневной бюджет на модели, $ (0 — без лимита)", str(config.budgets.get("owner").money if config.budgets.get("owner") else 5.0))
    try:
        report = apply_settings(home, config, mode=mode, provider=spec.id, model=model, base_url=address, key=key, budget_day=limit, embed_provider=embed_provider, embed_model=embed_model)
    except Chebubryator3000Error as exc:
        io.err(f"  ✗ {exc}")
        return 2
    io.line(f"  ✓ каталог: {report['model']} → алиасы standard, fast ({home.catalog_file})")
    io.line(f"  ✓ режим шлюза: {MODES[report['mode']][0]} ({MODES[report['mode']][1]}) · адрес {report['url']}")
    if report["key_stored"]:
        io.line("  ✓ ключ записан в .env шлюза")
    elif spec.key_env and ask.interactive:
        io.line(f"  ! ключ не задан: вставьте его в {home.gateway_env_file} ({spec.key_env}) или командой chebubryator3000 gateway key {spec.id}")
    io.line(f"  ✓ конфигурация: {home.config_file} (бюджет владельца: ${float(limit) if limit else 0:.2f}/день)")
    if report["litellm_required"]:
        io.line(f"  ✓ конфигурация шлюза: {home.gateway_config_file}")
        if not litellm_installed(config.gateway.litellm_command):
            io.line("  ! LiteLLM Proxy не установлен: uv tool install 'litellm[proxy]' — или выберите OpenAI-совместимого провайдера (прямой режим без установки)")
        elif not wait_for_gateway(config.gateway.url, timeout_s=2.0):
            io.line("  · шлюз не запущен — ядро поднимет его само при первом обращении (gateway.autostart)")
        else:
            io.line("  ✓ шлюз работает")
    folder = (cwd or Path.cwd()).resolve()
    if trust is None:
        answer = ask.text(f"Доверять папке {folder}? Это включит её инструкции, навыки, хуки и MCP (y/N)", "N")
        trust = answer.lower() in ("y", "yes", "да")
    was_running = restart and await running_endpoint(home) is not None
    if was_running:
        io.line("  · ядро перезапускается с новыми настройками…")
        await stop_daemon(home)
    if not trust and not check:
        if was_running and launch:  # ядро работало до настройки — с новыми настройками оно должно работать снова
            await (await connect(home, launch=True)).close()
        return 0
    core = await connect(home, launch=launch)
    try:
        if trust:
            await core.trust_project(str(folder), True)
            io.line(f"  ✓ папке {folder} доверяем")
        if not check:
            return 0
        io.line("\nПроверка: связь с моделью, эталонный автомат (без модели) и первый ответ…")
        status = await core.status(wait=True)
        ok = bool(status["gateway"]["ok"])
        io.line(f"  {'✓' if ok else '✗'} модель: {'отвечает' if ok else 'шлюз не отвечает'}")
        if not ok and report["mode"] == "direct":
            io.line(f"    {await describe_connection(home)}")
        session = await core.create_session(cwd=str(folder), interface="cli", title="Проверка установки", mode="automaton")
        started = await core.submit_message(session["id"], "Привет", interface="cli")
        final = await core.wait_run(started["run_id"], timeout_s=30)
        io.line(f"\n  chebubryator3000: {final['text']}\n")
        io.line("Готово. Откройте диалог командой  chebubryator3000  — та же сессия продолжится в вебе: chebubryator3000 web")
        return 0 if final["status"] == "completed" else 1
    finally:
        await core.close()


async def _probe_saved(home: Home, config: CoreConfig, *, url: str = "", key: str = "", provider: str = "") -> dict[str, Any]:
    """Проверка связи сохранённой конфигурацией (или кандидатом ``url``/``key``): адрес и ключ такие, какими их возьмёт ядро."""
    gateway = config.gateway
    spec = _spec(provider or gateway.provider)
    address = url or gateway.url
    secret = key or (ProviderKeys(home.gateway_env_file).get(gateway.api_key_env) if gateway.mode == "direct" else proxy_key(home))
    http = Http()
    try:
        return await probe(http, address, secret)
    finally:
        await http.close()


async def describe_connection(home: Home) -> str:
    """Почему модель недоступна — одной строкой, без ключей (для подсказки под ошибкой)."""
    try:
        result = await _probe_saved(home, CoreConfig.load(home))
    except Chebubryator3000Error as exc:
        return str(exc)
    return str(result.get("detail") or result.get("error") or "нет ответа")


async def gateway_status(home: Home, io: Any) -> int:
    """Состояние шлюза: режим, адрес, ответ, модель, ключ (по имени записи — значение не читается наружу)."""
    config = CoreConfig.load(home)
    catalog = ModelCatalog.load(home.catalog_file)
    gateway = config.gateway
    if gateway.mode == "direct":
        result = await _probe_saved(home, config)
        ok, detail = bool(result.get("ok")), str(result.get("detail") or "")
    else:
        ok = wait_for_gateway(gateway.url, timeout_s=1.5)
        detail = "" if ok else "не запущен"
    spec = _spec(gateway.provider)
    stored = ProviderKeys(home.gateway_env_file).has(gateway.api_key_env) if gateway.api_key_env else False
    model = next((target for target in catalog.targets("standard") if target in catalog.models), "")
    state = {
        "mode": gateway.mode,
        "url": gateway.url,
        "ok": ok,
        "detail": detail,
        "provider": gateway.provider,
        "model": model,
        "key_env": gateway.api_key_env,
        "key_stored": stored,
        "aliases": catalog.configured(),
        "litellm": {"installed": litellm_installed(gateway.litellm_command), "needed": gateway.mode == "litellm"},
    }
    key_note = "не нужен" if not gateway.api_key_env else ("сохранён (" + gateway.api_key_env + ")" if stored else "не задан (" + gateway.api_key_env + ")")
    title = MODES[gateway.mode][0].lower() if gateway.mode in MODES else gateway.mode

    def human() -> None:
        line = f"шлюз: {title} · {'работает' if ok else 'не запущен или не отвечает'} · {gateway.url}"
        if spec is not None:
            line += f" · провайдер: {spec.title} · ключ: {key_note}"
        if model:
            line += f" · модель: {model}"
        line += " · алиасы: " + ("настроены" if catalog.configured() else "НЕ настроены (chebubryator3000 setup)")
        if not ok and detail:
            line += f"\n  {detail}"
        io.line(line)

    io.data(state, human)
    return 0 if ok and catalog.configured() else 1


async def gateway_check(home: Home, io: Any, *, url: str = "", key: str = "", provider: str = "") -> int:
    """Проверка связи (FR-LLM-015): сохранённые адрес и ключ или кандидаты; ключ-кандидат не записывается."""
    config = CoreConfig.load(home)
    result = await _probe_saved(home, config, url=url, key=key, provider=provider)
    names = result.get("models") or []

    def human() -> None:
        mark = "✓" if result.get("ok") else "✗"
        io.line(f"{mark} {result.get('detail') or 'нет ответа'}" + (f" · {result.get('latency_ms')} мс" if result.get("latency_ms") is not None else ""))
        if result.get("ok") and names:
            io.line("  модели: " + (", ".join(names) if len(names) <= 30 else f"{len(names)} — список в JSON: --json"))

    io.data(result, human)
    return 0 if result.get("ok") else 1


def _litellm_only(config: CoreConfig, io: Any) -> bool:
    """Процесс LiteLLM Proxy есть только в режиме ``litellm``; в прямом режиме сказать об этом и не делать ничего."""
    if config.gateway.mode == "litellm":
        return True
    io.line(f"Прямой режим (без LiteLLM): отдельный процесс шлюза не нужен — ядро само обращается к {config.gateway.url}")
    return False


# --- LiteLLM Proxy как процесс ------------------------------------------------------------------------------------------


def _gateway_pid(home: Home) -> int:
    path = home.run_dir / "gateway.pid"
    try:
        return int(path.read_text("utf-8").strip())
    except (OSError, ValueError):
        return 0


def gateway_start(home: Home, io: Any, *, detach: bool) -> int:
    config = CoreConfig.load(home)
    catalog = ModelCatalog.load(home.catalog_file)
    if not _litellm_only(config, io):
        return 0
    if not catalog.configured():
        io.err("Алиасы не настроены: выполните chebubryator3000 setup")
        return 2
    if wait_for_gateway(config.gateway.url, timeout_s=1.5):
        io.line("шлюз уже работает")
        return 0
    if not litellm_installed(config.gateway.litellm_command):
        io.err("LiteLLM Proxy не установлен: uv tool install 'litellm[proxy]' — или перейдите в прямой режим: chebubryator3000 setup --mode direct")
        return 2
    path = write_gateway_config(home, catalog, port=gateway_port(config.gateway.url))
    env = dict(os.environ)
    for line in home.gateway_env_file.read_text("utf-8").splitlines() if home.gateway_env_file.exists() else []:
        if "=" in line and not line.startswith("#"):
            name, value = line.split("=", 1)
            env.setdefault(name.strip(), value.strip().strip('"').strip("'"))
    command = [*config.gateway.litellm_command, "--config", str(path), "--host", "127.0.0.1", "--port", str(gateway_port(config.gateway.url))]
    if not detach:
        io.line(f"chebubryator3000-gw: {' '.join(command)}")
        return subprocess.run(command, cwd=str(home.gateway_dir), env=env).returncode  # noqa: S603 - команда из конфигурации владельца
    home.run_dir.mkdir(parents=True, exist_ok=True)
    home.logs_dir.mkdir(parents=True, exist_ok=True)
    with open(home.logs_dir / "gateway.log", "ab") as sink:
        options: dict[str, Any] = {"creationflags": getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)} if os.name == "nt" else {"start_new_session": True}
        proc = subprocess.Popen(command, cwd=str(home.gateway_dir), env=env, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT, **options)  # noqa: S603
    (home.run_dir / "gateway.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
    if not wait_for_gateway(config.gateway.url, timeout_s=60):
        io.err(f"шлюз не ответил за 60 с — см. {home.logs_dir / 'gateway.log'}")
        return 1
    io.line(f"шлюз запущен: {config.gateway.url} (pid {proc.pid})")
    return 0


def gateway_stop(home: Home, io: Any) -> int:
    config = CoreConfig.load(home)
    if not _litellm_only(config, io):
        return 0
    pid = _gateway_pid(home)
    if pid and pid_alive(pid):
        terminate(pid)
    try:
        (home.run_dir / "gateway.pid").unlink()
    except OSError:
        pass
    io.line("шлюз остановлен" if pid else "файл процесса шлюза не найден — если шлюз запущен иначе, остановите его сами")
    time.sleep(0.3)
    return 0


def gateway_key(home: Home, provider: str, value: str, io: Any) -> int:
    """Записать ключ провайдера в ``.env`` шлюза; работающее ядро возьмёт его при следующем обращении — перезапуск не нужен."""
    spec = _spec(provider)
    if spec is None:
        io.err(f"Известные провайдеры: {', '.join(PROVIDERS)}; для других запишите переменную в {home.gateway_env_file}")
        return 2
    if not spec.key_env:
        io.line("Локальному провайдеру ключ не нужен")
        return 0
    value = value or getpass.getpass(f"{spec.key_env} (не выводится): ").strip()
    store_key(home, None, spec.key_env, value)
    io.line(f"✓ {spec.key_env} записан в {home.gateway_env_file}")
    return 0


__all__ = ["MODES", "PROVIDERS", "gateway_check", "gateway_key", "gateway_start", "gateway_status", "gateway_stop", "setup"]
