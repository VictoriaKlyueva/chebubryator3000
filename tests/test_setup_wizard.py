"""Настройка установки данными, без правки YAML (FR-UI-019, FR-UI-020, FR-UI-023): прямой режим шлюза (FR-LLM-014),
проверка связи и тестовый вызов (FR-LLM-015), диагностика, перезапуск ядра на том же адресе, запуск одной командой
(FR-UI-025), понятный отказ при запуске (FR-UI-017) и окно приложения (FR-UI-024). Внешние системы — подставные:
провайдер моделей — локальный сервер OpenAI-совместимого протокола."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from chebubryator3000 import NAME, desktop
from chebubryator3000.cli import main as cli
from chebubryator3000.cli.render import IO
from chebubryator3000.core import doctor
from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.api import CoreApi
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import ConfigError, NotFound, ValidationError
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.gateway.keys import read_env
from chebubryator3000.core.gateway.providers import PROVIDERS
from chebubryator3000.core.gateway.setup import apply_settings, catalog_for
from chebubryator3000.core.paths import Home
from chebubryator3000.core.remote import RemoteCore
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.service import CoreService, connect, endpoint_url, log_tail, running_endpoint, start_daemon, stop_daemon
from tests.support import async_test, write
from tests.test_loop import OWNER

KEY = "sk-test-direct-key-0001"
SECOND = "sk-test-direct-key-0002"
GATEWAY = {"autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}


class Provider(gw.MockGateway):
    """Подставной провайдер: тот же шлюз, но запоминает путь и заголовок Authorization каждого запроса."""

    def __init__(self) -> None:
        super().__init__(embed_dim=32)
        self.auth: list[str] = []
        self.paths: list[str] = []

    def _note(self, request: Any) -> None:
        self.auth.append(str(request.headers.get("Authorization") or ""))
        self.paths.append(str(request.path))

    async def _record(self, request: Any) -> dict[str, Any]:
        self._note(request)
        return await super()._record(request)

    async def _models(self, request: Any) -> Any:
        self._note(request)
        return await super()._models(request)


def screen() -> tuple[IO, io.StringIO, io.StringIO]:
    out, err = io.StringIO(), io.StringIO()
    return IO(out, err), out, err


def names(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in report["checks"]}


# --- прямой режим шлюза (FR-LLM-014) --------------------------------------------------------------------------------------


@async_test
async def test_direct_mode_talks_to_the_provider_itself_and_the_key_lives_only_in_the_gateway_env(isolated_home, workdir):
    """Прямой режим: без LiteLLM пакет шлюза сам идёт на ``/v1/…`` провайдера с его ключом; ключ — только в ``.env``
    шлюза (I-01), наружу — имя записи. Настройки, записанные мастером, читает ядро — и диалог доходит до модели."""
    provider = Provider()
    url = await provider.start()
    try:
        config = CoreConfig.from_dict({}, home=isolated_home)
        report = apply_settings(isolated_home, config, mode="direct", provider="openai", model="big", base_url=url, key=KEY, embed_model="emb")
        assert report["mode"] == "direct" and report["url"] == url and report["model"] == "openai/big" and report["key_env"] == "OPENAI_API_KEY"
        assert report["key_stored"] and report["restart"] and not report["litellm_required"] and config.setup_done
        assert read_env(isolated_home.gateway_env_file) == {"OPENAI_API_KEY": KEY}
        for path in (isolated_home.config_file, isolated_home.catalog_file):
            assert KEY not in path.read_text(encoding="utf-8"), path  # ключ не дублируется в конфигурацию и каталог
        assert KEY not in json.dumps(report) and not isolated_home.gateway_config_file.exists()  # LiteLLM не нужен — его конфигурация не пишется
        catalog = yaml.safe_load(isolated_home.catalog_file.read_text("utf-8"))
        assert catalog["aliases"]["standard"]["targets"] == ["openai/big"] and catalog["aliases"]["embed"]["targets"] == ["openai/emb"] and catalog["providers"]["openai"]["base_url"] == url and catalog["models"]["openai/big"]["provider"] == "openai"

        core = CoreServices.create(CoreConfig.load(isolated_home), runtime=LocalRuntime())
        try:
            await core.start()
            assert core.gateway.direct and core.gateway_process is None and core._gateway_task is None  # прямой режим ничего не запускает
            assert await core.gateway.health() and core.gateway.last_health == {"ok": True, "status": 200, "detail": "адрес отвечает, ключ принят"}
            assert provider.paths == ["/v1/models"] and provider.auth == ["Bearer " + KEY]
            provider.enqueue(gw.text("Привет из провайдера"))
            session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
            task = core.tasks.create(goal="привет", session_id=session.id, actor=OWNER)
            result = await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="привет", actor=OWNER, interface="cli", workspace_root=workdir))
            assert result.ok and result.text == "Привет из провайдера"
            assert provider.requests[-1]["model"] == "big" and not [name for name in provider.headers[-1] if name.startswith("x-chebubryator3000")]  # имя без префикса каталога; метаданные шлюза провайдеру не шлём
            assert provider.paths[-1] == "/v1/chat/completions" and provider.auth[-1] == "Bearer " + KEY
            vectors = await core.gateway.embed(["заметка"])
            assert len(vectors) == 1 and len(vectors[0]) == 32 and provider.requests[-1]["model"] == "emb"
            journal = json.dumps([event.payload for event in core.events.for_task(task.id)], ensure_ascii=False, default=str)
            assert "Привет из провайдера" in journal and KEY not in journal and KEY not in (isolated_home.logs_dir / "gateway.jsonl").read_text("utf-8")  # ключ не попадает в журнал и в лог вызовов (I-01)
        finally:
            await core.close()
    finally:
        await provider.stop()


def test_switching_modes_keeps_the_litellm_address_and_old_models(isolated_home):
    """Режимы меняются данными: адрес LiteLLM сохраняется при переходе в прямой режим и возвращается обратно; прежние
    модели каталога не затираются; алиас без цели ведёт на выбранную модель."""
    config = CoreConfig.from_dict({"gateway": {"mode": "litellm", "url": "http://127.0.0.1:4711"}}, home=isolated_home)
    report = apply_settings(isolated_home, config, mode="direct", provider="openai", model="big", key=KEY, budget_day="2.5")
    assert config.gateway.mode == "direct" and config.gateway.litellm_url == "http://127.0.0.1:4711" and report["url"] == "https://api.openai.com" and report["key_stored"]
    assert config.gateway.url == "https://api.openai.com" and config.gateway.provider == "openai" and config.gateway.api_key_env == "OPENAI_API_KEY" and config.budgets["owner"].money == 2.5
    back = apply_settings(isolated_home, config, mode="litellm", provider="openrouter", model="openrouter/deepseek/deepseek-v4")
    assert config.gateway.mode == "litellm" and config.gateway.url == "http://127.0.0.1:4711" and back["litellm_required"] and back["model"] == "openrouter/deepseek/deepseek-v4" and back["url"] == "http://127.0.0.1:4711"
    stored = CoreConfig.load(isolated_home)
    assert stored.gateway.mode == "litellm" and stored.gateway.litellm_url == "http://127.0.0.1:4711" and stored.setup_done and stored.gateway.provider == "openrouter"
    assert read_env(isolated_home.gateway_env_file)["OPENAI_API_KEY"] == KEY and isolated_home.gateway_config_file.is_file()  # режиму LiteLLM нужна его конфигурация; значения ключей — только в .env
    env = read_env(isolated_home.gateway_env_file)
    written = isolated_home.gateway_config_file.read_text("utf-8")
    assert set(env) == {"OPENAI_API_KEY", "CHEBUBRYATOR3000_GATEWAY_KEY"} and "os.environ/" in written and all(value not in written for value in env.values())  # в конфигурации LiteLLM — ссылки на записи, не ключи
    data = catalog_for("openai", "big", keep={"models": {"old/one": {"context_window": 1000}}, "aliases": {"strong": {"targets": ["gone/one"]}, "embed": {"targets": ["old/one"]}}})
    assert data["models"]["old/one"]["context_window"] == 1000 and data["aliases"]["standard"]["targets"] == ["openai/big"] and data["aliases"]["fast"]["targets"] == ["openai/big"]
    assert data["aliases"]["strong"]["targets"] == ["openai/big"] and data["aliases"]["reasoner"]["targets"] == ["openai/big"] and data["aliases"]["embed"]["targets"] == ["old/one"]
    assert data["models"]["openai/big"]["max_output"] == 8192 and data["models"]["openai/big"]["context_window"] == 128_000


def test_wrong_settings_are_refused_with_a_reason(isolated_home):
    config = CoreConfig.from_dict({}, home=isolated_home)
    for settings, code in (
        ({"provider": "нет-такого"}, "gateway.provider"),
        ({"mode": "direct", "provider": "anthropic", "model": "claude-sonnet-4-20250514"}, "gateway.mode"),  # родной протокол — только через LiteLLM
        ({"mode": "direct", "provider": "custom", "model": "m"}, "gateway.url"),
        ({"mode": "direct", "provider": "openai", "model": "m", "base_url": "ftp://example.ru"}, "gateway.url"),
        ({"mode": "direct", "provider": "ollama", "model": "llama3.1", "key": "лишний"}, "gateway.provider"),
        ({"mode": "direct", "provider": "openai", "model": "m", "embed_model": "text-embedding-3-small", "embed_provider": "google"}, "gateway.provider"),  # родные эмбеддинги — только через LiteLLM
        ({"mode": "proxy", "provider": "openai", "model": "m"}, "gateway.mode"),
    ):
        with pytest.raises(ConfigError) as refused:
            apply_settings(isolated_home, config, **settings)
        assert refused.value.code == code, settings
    assert not isolated_home.config_file.exists() and read_env(isolated_home.gateway_env_file) == {}  # отказ ничего не записывает
    assert [spec_id for spec_id, spec in PROVIDERS.items() if not spec.direct] == ["anthropic", "google"]


@async_test
async def test_an_alias_without_a_model_says_so_instead_of_calling_anyone(isolated_home):
    """Алиас без модели каталога — понятный отказ до всякого запроса; адрес и ключ алиаса берутся из записи каталога."""
    from chebubryator3000.core.config import GatewayConfig
    from chebubryator3000.core.errors import GatewayError
    from chebubryator3000.core.gateway import GatewayClient, ModelCatalog
    from chebubryator3000.core.gateway.keys import ProviderKeys

    write(isolated_home.gateway_env_file, f"CUSTOM_API_KEY={SECOND}\n")
    catalog = ModelCatalog.from_dict(catalog_for("custom", "m", keep=catalog_for("openai", "big"), base_url="https://relay.example.ru/v1/", strong_model="openai/big"))
    client = GatewayClient(GatewayConfig(mode="direct", provider="openai"), catalog, keys=ProviderKeys(isolated_home.gateway_env_file))
    try:
        assert client.route("standard") == ("https://relay.example.ru", "m", "CUSTOM_API_KEY") and client.wire_model("fast") == "m"  # свой адрес — без /v1, его клиент дописывает сам
        assert client.route("reasoner") == ("https://api.openai.com", "big", "OPENAI_API_KEY") and client.api_key("CUSTOM_API_KEY") == SECOND  # другая модель того же каталога — свой адрес и своя запись ключа
        assert client.has_key() is False  # ключа диалога нет: has_key говорит об этом, не падая
        with pytest.raises(GatewayError) as unconfigured:
            client.route("embed")
        assert unconfigured.value.code == "gateway.model-unconfigured"
        with pytest.raises(ConfigError) as mode:
            GatewayClient(GatewayConfig(mode="proxy"), catalog)
            assert mode.value.code == "gateway.mode"
    finally:
        await client.close()


def test_changing_the_provider_moves_the_aliases_that_merely_followed_and_keeps_a_chosen_model():
    """Смена провайдера в настройках уводит за диалоговой моделью и алиасы сложных задач, пока владелец не выбрал им
    отдельную модель: иначе синтез фреймворков ходил бы к прежнему провайдеру. Отдельная модель хранится с отметкой и
    резервом, переживает смену диалоговой и возвращается за ней по явному пустому выбору (FR-UI-020, FR-LLM-003)."""
    from chebubryator3000.core.gateway import ModelCatalog

    first = catalog_for("openrouter", "deepseek-flash")
    assert all(first["aliases"][alias] == {"targets": ["openrouter/deepseek-flash"]} for alias in ("standard", "fast", "strong", "reasoner"))
    second = catalog_for("custom", "m", keep=first, base_url="https://relay.example.ru/v1")
    assert all(second["aliases"][alias] == {"targets": ["custom/m"]} for alias in ("standard", "fast", "strong", "reasoner")) and "openrouter/deepseek-flash" in second["models"]  # прежняя модель осталась в каталоге
    third = catalog_for("custom", "m", keep=second, strong_model="big")
    chosen = {"targets": ["custom/big"], "fallbacks": ["standard"], "pinned": True}
    assert third["aliases"]["strong"] == chosen and third["aliases"]["reasoner"] == chosen and third["models"]["custom/big"]["provider"] == "custom"
    saved = ModelCatalog.from_dict(third)
    assert saved.aliases["strong"].pinned and saved.fallbacks("strong") == ["standard"] and saved.to_dict()["aliases"]["strong"] == chosen  # отметка переживает запись и чтение каталога
    fourth = catalog_for("custom", "m2", keep=saved.to_dict())
    assert fourth["aliases"]["strong"]["targets"] == ["custom/big"] and fourth["aliases"]["standard"]["targets"] == ["custom/m2"]  # явный выбор не трогаем
    fifth = catalog_for("custom", "m3", keep=fourth, strong_model="")
    assert fifth["aliases"]["strong"] == {"targets": ["custom/m3"]} and fifth["aliases"]["reasoner"] == {"targets": ["custom/m3"]}
    orphan = catalog_for("custom", "m3", keep={**fourth, "models": {"custom/m3": {}}}, base_url="https://relay.example.ru/v1")
    assert orphan["aliases"]["strong"] == {"targets": ["custom/m3"]}  # цель исчезла из каталога — алиас следует за диалоговой
    hand = {**second, "aliases": {**second["aliases"], "strong": {"targets": ["custom/other"]}}, "models": {**second["models"], "custom/other": {"provider": "custom"}}}
    assert catalog_for("custom", "m2", keep=hand)["aliases"]["strong"] == {"targets": ["custom/m2"]}  # цель без отметки — не выбор владельца: алиас следует за диалоговой


@async_test
async def test_the_owner_chooses_a_separate_model_for_hard_tasks_from_the_interface(isolated_home):
    """В форме настроек есть поле «Модель сложных задач»: пустое значение возвращает алиасы за диалоговой моделью, а
    пустое поле в консоли операций выбор не трогает; состояние шлюза показывает отдельную модель (FR-UI-018, FR-UI-020)."""
    from chebubryator3000.core.gateway import ModelCatalog

    config = CoreConfig.from_dict({}, home=isolated_home)
    apply_settings(isolated_home, config, provider="custom", model="m", base_url="https://relay.example.ru/v1")
    core = CoreServices.create(CoreConfig.load(isolated_home), runtime=LocalRuntime())
    try:
        api = CoreApi(core)
        chosen = await api.admin("gateway", "apply", {"provider": "custom", "model": "m", "base_url": "https://relay.example.ru/v1", "strong_model": "big"})
        assert chosen["strong_model"] == "custom/big" and (await api.admin("gateway", "describe"))["strong_model"] == ""  # работающее ядро ждёт перезапуска
        assert await api.admin("gateway", "apply", {"provider": "custom", "model": "m", "base_url": "https://relay.example.ru/v1"}) and ModelCatalog.load(isolated_home.catalog_file).aliases["strong"].targets == ["custom/big"]  # без поля — как в консоли: выбор сохранён
        back = await api.admin("gateway", "apply", {"provider": "custom", "model": "m", "base_url": "https://relay.example.ru/v1", "strong_model": ""})
        assert back["strong_model"] == "" and ModelCatalog.load(isolated_home.catalog_file).aliases["strong"].targets == ["custom/m"]
    finally:
        await core.close()
    apply_settings(isolated_home, CoreConfig.load(isolated_home), provider="custom", model="m", base_url="https://relay.example.ru/v1", strong_model="big")
    core = CoreServices.create(CoreConfig.load(isolated_home), runtime=LocalRuntime())  # перезапущенное ядро видит выбор
    try:
        assert (await CoreApi(core).admin("gateway", "describe"))["strong_model"] == "custom/big"
    finally:
        await core.close()
    from chebubryator3000.core.admin_manifest import manifest

    form = next(operation for group in manifest() for domain in group["domains"] if domain["id"] == "gateway" for operation in domain["operations"] if operation["name"] == "apply")
    assert [arg["name"] for arg in form["args"]][:4] == ["mode", "provider", "model", "strong_model"]


# --- проверка связи, тестовый вызов, ключи и применение настроек (FR-LLM-015, FR-UI-019, FR-UI-020) ----------------------


@async_test
async def test_connection_check_and_test_call_explain_a_failure_without_leaking_the_key(isolated_home):
    provider = Provider()
    url = await provider.start()
    try:
        apply_settings(isolated_home, CoreConfig.from_dict({}, home=isolated_home), provider="openai", model="big", base_url=url, key=KEY)
        core = CoreServices.create(CoreConfig.load(isolated_home), runtime=LocalRuntime())
        try:
            api = CoreApi(core)
            candidate = await api.admin("gateway", "check", {"url": url, "key": "sk-candidate-00001"})
            assert candidate["ok"] and candidate["status"] == 200 and candidate["detail"] == "адрес отвечает, ключ принят" and "mock-1" in candidate["models"] and candidate["latency_ms"] >= 0
            assert provider.paths[-1] == "/v1/models" and provider.auth[-1] == "Bearer sk-candidate-00001" and read_env(isolated_home.gateway_env_file) == {"OPENAI_API_KEY": KEY}  # кандидат проверен, но не записан
            offline = await api.admin("gateway", "check", {"url": "http://127.0.0.1:9"})
            assert offline["ok"] is False and offline["status"] is None and "адрес 127.0.0.1 не отвечает" in offline["detail"] and ":9" not in offline["detail"] and offline["latency_ms"] >= 0
            with pytest.raises(ConfigError) as scheme:
                await api.admin("gateway", "check", {"url": "ftp://example.ru"})
            assert scheme.value.code == "gateway.url"
            provider.fail_with.append((401, {"error": {"message": "Incorrect API key provided: " + KEY}}))
            failed = await api.admin("gateway", "test")
            assert failed["ok"] is False and failed["alias"] == "standard" and failed["code"] == "gateway.error" and "ключ не принят" in failed["error"] and KEY not in json.dumps(failed, ensure_ascii=False)  # причина — подсказкой, ключ убран
            assert failed["latency_ms"] >= 0
            provider.enqueue(gw.text("готово"))
            passed = await api.admin("gateway", "test", {"alias": "standard"})
            assert passed["ok"] and passed["text"] == "готово" and passed["model"] and passed["usage"]["input_tokens"] > 0 and passed["latency_ms"] >= 0 and provider.requests[-1]["max_tokens"] == 64 and "note" not in passed
            provider.enqueue(gw.text(""))
            silent = await api.admin("gateway", "test")
            assert silent["ok"] and silent["text"] == "" and "пусто" in silent["note"]  # ответ пуст — это не ошибка связи, и об этом сказано

            described = await api.admin("gateway", "describe")
            assert described["mode"] == "direct" and described["provider"] == "openai" and described["model"] == "openai/big" and described["strong_model"] == "" and described["key_stored"] and described["key_names"] == ["OPENAI_API_KEY"]
            assert described["setup_done"] and described["aliases"]["standard"] == {"targets": ["openai/big"], "configured": True} and [row["id"] for row in described["providers"]] == list(PROVIDERS)
            assert all(row["key_stored"] == (row["key_env"] == "OPENAI_API_KEY") for row in described["providers"]) and KEY not in json.dumps(described, ensure_ascii=False)
            assert (await api.admin("gateway", "set_key", {"name": "OPENAI_API_KEY", "value": SECOND})) == {"name": "OPENAI_API_KEY", "stored": True} and core.gateway.api_key("OPENAI_API_KEY") == SECOND  # действует сразу, без перезапуска
            for name, value in (("не имя", "x"), ("OPENAI_API_KEY", "   ")):
                with pytest.raises(ConfigError) as refused:
                    await api.admin("gateway", "set_key", {"name": name, "value": value})
                assert refused.value.code == "gateway.key"
            assert (await api.admin("gateway", "remove_key", {"name": "OPENAI_API_KEY"})) == {"name": "OPENAI_API_KEY", "removed": True} and not core.gateway.has_key()
            assert (await api.admin("gateway", "remove_key", {"name": "OPENAI_API_KEY"}))["removed"] is False
            applied = await api.admin("gateway", "apply", {"mode": "direct", "provider": "deepseek", "model": "deepseek-chat", "key": SECOND, "budget_day": 1})
            assert applied["provider"] == "deepseek" and applied["restart"] and core.config.gateway.provider == "openai"  # работающее ядро ждёт перезапуска
            assert CoreConfig.load(isolated_home).gateway.provider == "deepseek" and read_env(isolated_home.gateway_env_file) == {"DEEPSEEK_API_KEY": SECOND}
            with pytest.raises(ValidationError) as unknown:
                await api.admin("gateway", "apply", {"provider": "openai", "colour": "red"})
            assert unknown.value.code == "gateway.settings"
            audit = json.dumps(await api.audit(limit=300), ensure_ascii=False, default=str)
            assert '"gateway.check"' in audit and '"gateway.settings"' in audit and '"gateway.key"' in audit and KEY not in audit and SECOND not in audit  # в аудите — имена и факты, не значения (I-01)
        finally:
            await core.close()
    finally:
        await provider.stop()


# --- диагностика (FR-UI-023) ----------------------------------------------------------------------------------------------


@async_test
async def test_doctor_names_what_is_missing_and_what_to_do(isolated_home):
    provider = Provider()
    url = await provider.start()
    try:
        CoreConfig.from_dict({"gateway": {"mode": "direct"}}, home=isolated_home).save()
        empty = await doctor.examine(isolated_home, network=False)
        assert empty["ok"] is False and empty["errors"] == ["провайдер модели"] and names(empty)["провайдер модели"]["hint"] == "Настройки → Модель: выберите провайдера, вставьте ключ и модель."
        assert names(empty)["Python ≥ 3.12"]["ok"] and names(empty)["каталог владельца"]["ok"] and names(empty)["база журнала"]["level"] == "info" and names(empty)["песочница"]["level"] == "warn"
        assert "→ Настройки → Модель" in doctor.render(empty) and doctor.render(empty).endswith("есть ошибки")

        apply_settings(isolated_home, CoreConfig.load(isolated_home), provider="openai", model="big", base_url=url, key=KEY)
        ready = await doctor.examine(isolated_home, network=True, sandbox={"sandbox_available": True, "sandbox_level": "workspace-write", "isolation": "container"})
        assert ready["ok"] and ready["errors"] == [] and ready["warnings"] == ["эмбеддинги"] and names(ready)["режим шлюза"]["detail"].startswith("напрямую к провайдеру «OpenAI»")
        assert names(ready)["ключ провайдера"]["ok"] and "OPENAI_API_KEY" in names(ready)["ключ провайдера"]["detail"] and "отвечает" in names(ready)["связь с моделью"]["detail"] and names(ready)["песочница"]["detail"] == "workspace-write, изоляция container"
        assert KEY not in json.dumps(ready, ensure_ascii=False) and doctor.render(ready).endswith("всё в порядке")

        apply_settings(isolated_home, CoreConfig.load(isolated_home), provider="custom", model="m", base_url="http://127.0.0.1:9")
        silent = await doctor.examine(isolated_home, network=True)
        assert silent["ok"] is False and "связь с моделью" in silent["errors"] and "не отвечает" in names(silent)["связь с моделью"]["detail"] and "127.0.0.1:9" not in json.dumps(silent, ensure_ascii=False)
        assert "связь с моделью" not in names(await doctor.examine(isolated_home, network=False))  # --offline не обращается к провайдеру

        write(isolated_home.config_file, "gateway: [не разобрать")
        broken = await doctor.examine(isolated_home, network=False)
        assert broken["ok"] is False and broken["errors"] == ["конфигурация"] and names(broken)["конфигурация"]["hint"] and "провайдер модели" not in names(broken)
    finally:
        await provider.stop()


@async_test
async def test_doctor_and_the_reference_automaton_run_inside_the_core_and_from_the_cli(isolated_home, workdir):
    """Одни и те же проверки — из интерфейса (операции ``doctor.run``, ``automaton.run``) и из терминала."""
    provider = Provider()
    url = await provider.start()
    try:
        apply_settings(isolated_home, CoreConfig.from_dict({}, home=isolated_home), provider="openai", model="big", base_url=url, key=KEY)
        core = CoreServices.create(CoreConfig.load(isolated_home), runtime=LocalRuntime())
        try:
            api = CoreApi(core)
            report = await api.admin("doctor", "run", {"network": False})
            assert report["ok"] and names(report)["песочница"]["ok"] and names(report)["режим шлюза"]["ok"]
            automaton = await api.admin("automaton", "run", {"cwd": str(workdir)})
            assert automaton["ok"] and automaton["passed"] == automaton["total"] == 14 and [row["ok"] for row in automaton["rows"]] == [True] * 14
            assert {item["action"] for item in await api.audit(limit=50)} >= {"doctor.run", "automaton.run"}
        finally:
            await core.close()
        io_, out, err = screen()
        assert await cli.dispatch(["doctor", "--offline", "--json"], home=isolated_home, io=io_) == 0 and err.getvalue() == ""
        assert json.loads(out.getvalue())["ok"] is True and names(json.loads(out.getvalue()))["ядро"]["detail"] == "не запущено — поднимется при первом обращении"
        io_, out, err = screen()
        assert await cli.dispatch(["doctor", "--offline"], home=isolated_home, io=io_) == 0 and "всё в порядке" in out.getvalue() and "ядро: не запущено" in out.getvalue()
    finally:
        await provider.stop()


# --- управление установкой: перезапуск и остановка ядра (FR-UI-020) --------------------------------------------------------


@async_test
async def test_core_restart_and_stop_keep_the_address_and_the_token(isolated_home):
    """Кнопка «перезапустить»: новое ядро занимает тот же адрес с тем же токеном — открытой странице нужно только
    дождаться готовности. Ядро без службы процесса честно говорит, что перезапустить его нельзя."""
    provider = Provider()
    url = await provider.start()
    try:
        config = CoreConfig.from_dict({"gateway": {**GATEWAY, "url": url}, "web": {"host": "127.0.0.1", "port": 0}}, home=isolated_home)
        service = CoreService(config, runtime=LocalRuntime())
        first = await service.start()
        try:
            info = await service.api.admin("core", "describe")
            assert info["url"] == first["url"] and info["pid"] == first["pid"] and info["restartable"] and info["stoppable"] and info["gateway_mode"] == "litellm" and info["uptime_s"] is not None and info["tools"] > 0
            assert set(info["paths"]) == {"config", "catalog", "database", "log", "daemon_log", "gateway_env", "exports"} and info["paths"]["gateway_env"] == str(isolated_home.gateway_env_file)
            assert (await service.api.admin("core", "daemon_log", {"lines": 5})) == []  # журнал демона ведёт отдельный процесс; здесь ядро в памяти теста
            assert await service.api.admin("core", "restart") == {"restarting": True, "reason": ""} and await asyncio.wait_for(service.wait(), 10) is None
            assert any(item["action"] == "core.restart" for item in await service.api.audit(limit=20))
        finally:
            await service.stop()
        again = CoreService(config, runtime=LocalRuntime())
        second = await again.start()
        try:
            assert second["url"] == first["url"] and second["token"] == first["token"]  # открытые вкладки переподключаются сами
            remote = RemoteCore(second["url"], second["token"])
            try:
                assert (await remote.status(wait=True))["pid"] == second["pid"]
            finally:
                await remote.close()
            assert await again.api.admin("core", "stop") == {"stopping": True}
            await asyncio.wait_for(again.wait(), 10)
        finally:
            await again.stop()
        plain = CoreServices.create(CoreConfig.from_dict({"gateway": {**GATEWAY, "url": url}}, home=isolated_home), runtime=LocalRuntime())
        try:
            api = CoreApi(plain)
            assert (await api.admin("core", "restart")) == {"restarting": False, "reason": "ядро запущено без службы процесса — перезапустите его вручную"} and (await api.admin("core", "describe"))["restartable"] is False
            with pytest.raises(NotFound) as unsupported:
                await api.admin("core", "stop")
            assert unsupported.value.code == "core.stop-unsupported"
        finally:
            await plain.close()
    finally:
        await provider.stop()


# --- запуск: отказ с причиной и журналом (FR-UI-017), окно приложения (FR-UI-024) -----------------------------------------


class Stuck:
    """Процесс демона, который «висит при старте»: не отвечает и не выходит."""

    def __init__(self) -> None:
        self.killed = False

    def poll(self) -> int | None:
        return None

    def kill(self) -> None:
        self.killed = True


@async_test
async def test_a_core_that_fails_to_start_reports_the_reason_and_the_log_at_once(isolated_home, monkeypatch):
    """Демон упал при старте — не ждать до таймаута, а сразу отдать причину и хвост журнала: из Python и в терминале."""
    from chebubryator3000.core import service

    write(isolated_home.config_file, "gateway: [не разобрать")
    with pytest.raises(NotFound) as failed:
        await start_daemon(isolated_home, wait_s=60)
    log = failed.value.details["log"]
    assert failed.value.code == "core.start-failed" and failed.value.details["exit_code"] not in (None, 0) and log and "не запустилось за" not in str(failed.value)
    assert str(isolated_home.logs_dir / "daemon.log") in str(failed.value) and log_tail(isolated_home, 2) == log[-2:]
    io_, out, err = screen()
    assert await cli.dispatch(["status"], home=isolated_home, io=io_) == 1 and out.getvalue() == ""
    assert err.getvalue().startswith("✗") and all("  " + line in err.getvalue() for line in log[-2:])  # журнал — сразу в терминале, а не «см. файл»

    async def silent(home: Any) -> None:
        await asyncio.sleep(0.02)

    stuck = Stuck()
    monkeypatch.setattr(service, "running_endpoint", silent)
    monkeypatch.setattr(service, "spawn_daemon", lambda home: stuck)
    with pytest.raises(NotFound) as timeout:
        await start_daemon(isolated_home, wait_s=0.3)
    assert timeout.value.code == "core.start-timeout" and "за 0.3 с" in str(timeout.value) and stuck.killed and timeout.value.details["log"]  # завис при старте — процесс снят, журнал отдан


@async_test
async def test_one_command_starts_the_core_itself_and_reuses_the_one_that_runs(isolated_home):
    """Запуск одной командой (FR-UI-025): команда сама поднимает ядро, когда его нет, и печатает адрес страницы с ключом
    доступа; повторный вызов пользуется уже работающим ядром — второй процесс не появляется; с ``--no-daemon`` ядро не
    запускают, а честно говорят, что его нет."""
    client = await connect(isolated_home)  # демона нет — поднимется сам и будет ждать готовности
    try:
        endpoint = await running_endpoint(isolated_home)
        assert endpoint is not None
        second = await connect(isolated_home)
        try:
            assert second.url == client.url and (await second.status())["pid"] == endpoint["pid"]  # тот же процесс, а не второй
        finally:
            await second.close()
        io_, out, err = screen()
        assert await cli.dispatch(["web"], home=isolated_home, io=io_) == 0 and err.getvalue() == ""
        assert out.getvalue().strip() == f"{NAME} — веб-интерфейс: {endpoint_url(endpoint)}/?token={endpoint['token']}"  # адрес с ключом доступа — из рук той же команды
        assert (await running_endpoint(isolated_home))["pid"] == endpoint["pid"]  # печать адреса ничего не перезапускает
    finally:
        await client.close()
        assert (await stop_daemon(isolated_home))["stopped"]
    io_, out, err = screen()
    assert await cli.dispatch(["web", "--no-daemon"], home=isolated_home, io=io_) == 1 and out.getvalue() == "" and "Ядро не запущено" in err.getvalue()


def test_the_application_window_is_the_same_interface_in_its_own_profile(isolated_home, tmp_path):
    """Окно приложения: режим ``--app`` браузера без панелей и со своим профилем; страница ошибки — текст как текст,
    с журналом и подсказкой (FR-UI-017)."""
    url = desktop.page_url({"url": "http://127.0.0.1:5000/", "token": "токен-окна"})
    assert url == "http://127.0.0.1:5000/?token=токен-окна"
    command = desktop.window_command(r"C:\Browsers\edge.exe", url, isolated_home)
    assert command == [r"C:\Browsers\edge.exe", f"--app={url}", f"--user-data-dir={desktop.profile_dir(isolated_home)}", f"--window-size={desktop.WINDOW_SIZE}", "--no-first-run", "--no-default-browser-check"]
    assert desktop.profile_dir(isolated_home) == isolated_home.root / "desktop"  # свой профиль, не профиль обычного браузера
    page = desktop.error_page(isolated_home, 'ядро <упало> & "причина"', ["строка журнала 1", "строка журнала 2"])
    text = page.read_text("utf-8")
    assert "&lt;упало&gt; &amp; &quot;причина&quot;" in text and "<упало>" not in text and "строка журнала 2" in text and "chebubryator3000 doctor" in text and "daemon.log" in text
    found = desktop.find_browser()
    assert found is None or Path(found[1]).is_file()
    assert all(Path(row["path"]).is_file() for row in desktop.browsers())
    described = desktop.describe(isolated_home)
    assert described["available"] == (found is not None) and described["window"] == (found is not None) and described["version"]
    assert described["launcher"][1:] == ["-m", "chebubryator3000", "desktop"] and described["shortcut_targets"] == [str(path) for path in desktop.shortcut_paths(isolated_home)]  # домашний каталог задан переменной — флаг не нужен
    other = Home(tmp_path / "другой-каталог")
    assert desktop.launcher(other)[1] == ["-m", "chebubryator3000", "desktop", "--home", str(other.root)]  # другой каталог ярлык называет явно


@async_test
async def test_launch_opens_the_window_or_shows_why_the_core_did_not_start(isolated_home, monkeypatch, tmp_path):
    """``chebubryator3000 desktop``: ядро работает — окно с интерфейсом; ядро не поднялось — окно с причиной и хвостом
    журнала, а команда в терминале выходит с кодом ошибки. Настоящие окна и ярлыки в тесте не трогаются."""
    opened: list[tuple[Any, str]] = []
    show = lambda browser, url, home: opened.append((browser, url)) or {"window": True, "browser": "подставной"}  # noqa: E731 - заглушка открытия окна
    monkeypatch.setattr(desktop, "shortcut_paths", lambda home, desktop=False: [tmp_path / "chebubryator3000.lnk"])

    async def running(home: Any) -> dict[str, Any]:
        return {"url": "http://127.0.0.1:5000/", "token": "токен-окна", "pid": 4242}

    monkeypatch.setattr(desktop, "running_endpoint", running)
    result = await desktop.launch(isolated_home, open_window=show)
    assert result == {"ok": True, "url": "http://127.0.0.1:5000/?token=токен-окна", "endpoint": "http://127.0.0.1:5000", "pid": 4242, "window": True, "browser": "подставной"}
    assert opened == [(desktop.find_browser(), result["url"])]
    io_, out, _ = screen()
    assert await cli.dispatch(["desktop", "--json"], home=isolated_home, io=io_, open_window=show) == 0 and json.loads(out.getvalue())["url"] == result["url"]
    io_, out, _ = screen()
    assert await cli.dispatch(["desktop", "--remove-shortcut", "--json"], home=isolated_home, io=io_) == 0 and json.loads(out.getvalue()) == {"removed": []}
    io_, out, _ = screen()
    assert await cli.dispatch(["desktop", "--remove-shortcut"], home=isolated_home, io=io_) == 0 and out.getvalue().splitlines()[-1] == "ярлыка не было"
    opened_before = len(opened)
    assert await cli.dispatch(["desktop", "--no-window"], home=isolated_home, io=io_, open_window=show) == 0 and len(opened) == opened_before  # без окна ничего не открывает

    async def dying(home: Any, wait_s: float = 60.0) -> dict[str, Any]:
        raise NotFound("Ядро завершилось при запуске (код 1)", code="core.start-failed", details={"log": ["первая строка", "вторая строка"]})

    monkeypatch.setattr(desktop, "running_endpoint", _none)
    monkeypatch.setattr(desktop, "start_daemon", dying)
    failed = await desktop.launch(isolated_home, open_window=show)
    page = isolated_home.run_dir / "launch-error.html"
    assert failed == {"ok": False, "error": "Ядро завершилось при запуске (код 1)", "code": "core.start-failed", "log": ["первая строка", "вторая строка"], "window": True, "browser": "подставной"}
    assert opened[-1][1] == page.resolve().as_uri() and "Ядро завершилось при запуске (код 1)" in page.read_text("utf-8") and "вторая строка" in page.read_text("utf-8")
    io_, out, err = screen()
    assert await cli.dispatch(["desktop", "--json"], home=isolated_home, io=io_, open_window=show) == 1 and json.loads(out.getvalue())["ok"] is False
    io_, out, _ = screen()
    assert await cli.dispatch(["desktop"], home=isolated_home, io=io_, open_window=show) == 1 and "✗ Ядро завершилось при запуске (код 1)" in out.getvalue() and "  вторая строка" in out.getvalue() and "chebubryator3000 doctor" in out.getvalue()

    monkeypatch.setattr(desktop, "find_browser", lambda: None)
    default: list[str] = []
    monkeypatch.setattr(desktop.webbrowser, "open", lambda url: default.append(url) or True)
    monkeypatch.setattr(desktop, "start_daemon", started)
    fallback = await desktop.launch(isolated_home)
    assert fallback["ok"] and fallback["window"] is False and fallback["browser"] == "браузер по умолчанию" and default == [fallback["url"]]


async def _none(home: Any) -> None:
    return None


async def started(home: Any, wait_s: float = 60.0) -> dict[str, Any]:
    return {"url": "http://127.0.0.1:5000/", "token": "токен-окна", "pid": 4242}


def test_the_start_menu_shortcut_launches_the_same_window(isolated_home, monkeypatch, tmp_path):
    """Ярлык меню «Пуск» (в Linux — запись приложений) запускает то же окно без консоли; создаётся и убирается
    командой ``desktop``. Настоящее меню «Пуск» владельца в тесте не трогается."""
    monkeypatch.setattr(desktop, "start_menu_dir", lambda: tmp_path)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    made = desktop.create_shortcut(isolated_home)
    link = tmp_path / "chebubryator3000.lnk" if os.name == "nt" else tmp_path / "applications" / "chebubryator3000.desktop"
    windowed = Path(os.sys.executable).with_name("pythonw.exe")
    assert made["created"] == [str(link)] and link.is_file() and made["command"] == [str(windowed if os.name == "nt" and windowed.is_file() else os.sys.executable), "-m", "chebubryator3000", "desktop"]
    assert [str(path) for path in desktop.shortcut_paths(isolated_home) if path.is_file()] == [str(link)]
    assert desktop.remove_shortcut(isolated_home) == {"removed": [str(link)]} and not link.exists()
