"""Шлюз: клиент OpenAI-совместимого протокола, каталог, бюджеты, учёт (FR-LLM-001, FR-LLM-002, FR-LLM-003, FR-LLM-004,
FR-LLM-005, FR-LLM-006, FR-LLM-008, FR-LLM-009, FR-LLM-010, FR-LLM-011, FR-LLM-012, NFR-009)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from chebubryator3000.core.config import BudgetLimits, CoreConfig, GatewayConfig
from chebubryator3000.core.errors import BudgetExceeded, GatewayBudgetLocked, GatewayError
from chebubryator3000.core.gateway import (
    BudgetManager,
    CallMeta,
    GatewayClient,
    ModelCatalog,
    ToolSpec,
    Usage,
    UsageService,
    redact,
)
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.gateway.litellm import render_litellm_config
from chebubryator3000.core.storage import open_database
from chebubryator3000.core.telemetry import Tracer
from tests.support import async_test, write

CATALOG = {
    "providers": {"openai": {"api_key_env": "OPENAI_API_KEY"}},
    "models": {
        "openai/big": {
            "provider": "openai",
            "context_window": 100_000,
            "pricing": {"input": 1.0, "output": 2.0},
            "tool_calling": {"strict_schema": True},
        },
        "openai/small": {"provider": "openai", "pricing": {"input": 0.1, "output": 0.2}},
        "openai/emb": {"provider": "openai", "pricing": {"input": 0.02}},
    },
    "aliases": {
        "standard": {"targets": ["openai/big"], "fallbacks": ["fast"]},
        "fast": {"targets": ["openai/small"]},
        "strong": {"targets": ["openai/big"]},
        "reasoner": {"targets": ["openai/big"]},
        "embed": {"targets": ["openai/emb"], "dim": 32},
    },
}


async def make(home: Path, **kw) -> tuple[GatewayClient, gw.MockGateway, UsageService, BudgetManager]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    db = open_database(home / "chebubryator3000.db")
    usage = UsageService(db)
    budgets = BudgetManager(db, {"run": BudgetLimits(tokens=kw.pop("run_tokens", None))})
    client = GatewayClient(
        GatewayConfig(url=url, retries=kw.pop("retries", 1), backoff_s=kw.pop("backoff_s", 0.01)),
        ModelCatalog.from_dict(CATALOG),
        usage=usage,
        budgets=budgets,
        tracer=Tracer(),
        call_log=home / "logs" / "gateway.jsonl",
    )
    return client, server, usage, budgets


@async_test
async def test_streaming_text_is_delivered_in_deltas(isolated_home):
    client, server, usage, _ = await make(isolated_home.root)
    try:
        server.enqueue(gw.text("Привет, мир! Это streamed ответ."))
        deltas: list[str] = []
        result = await client.chat([{"role": "user", "content": "привет"}], alias="standard", on_delta=deltas.append)
        assert result.content == "Привет, мир! Это streamed ответ."
        assert len(deltas) > 1, "текст должен приходить частями до завершения вызова"
        assert result.finish_reason == "stop"
        assert usage.totals()["calls"] == 1
    finally:
        await client.close()
        await server.stop()


@async_test
async def test_two_tool_calls_in_one_response_keep_order(isolated_home):
    """FR-CORE-002: два ``tool_calls`` за один ответ — оба разобраны в том же порядке."""
    client, server, _, _ = await make(isolated_home.root)
    try:
        server.enqueue(gw.tool_calls(("fs_read", {"path": "a.txt"}), ("fs_read", {"path": "б.txt"})))
        result = await client.chat(
            [{"role": "user", "content": "прочитай"}],
            alias="standard",
            tools=[ToolSpec("fs_read", "чтение", {"type": "object", "properties": {"path": {"type": "string"}}})],
            meta=CallMeta(run_id="run_1", task_id="tsk_1", purpose="generation"),
        )
        assert [tc.name for tc in result.tool_calls] == ["fs_read", "fs_read"]
        assert [tc.parsed()["path"] for tc in result.tool_calls] == ["a.txt", "б.txt"]
        assert result.finish_reason == "tool_calls"
        assert result.assistant_message()["tool_calls"][0]["function"]["arguments"] == '{"path": "a.txt"}'
    finally:
        await client.close()
        await server.stop()


@async_test
async def test_meta_reaches_gateway_and_usage(isolated_home):
    """FR-LLM-002, FR-LLM-004, FR-LLM-006: метаданные в заголовках, расход записан по измерениям и для дашборда, вызов в журнале с trace_id."""
    client, server, usage, _ = await make(isolated_home.root)
    try:
        server.enqueue(gw.text("ок"))
        meta = CallMeta(owner_id="own", project_id="prj_1", task_id="tsk_9", run_id="run_5", step="s1", role="engineer", interface="cli")
        await client.chat([{"role": "user", "content": "x"}], alias="standard", meta=meta)
        sent = server.headers[-1]
        assert sent["x-chebubryator3000-task-id"] == "tsk_9" and sent["x-chebubryator3000-run-id"] == "run_5"
        assert server.requests[-1]["metadata"]["role"] == "engineer"
        assert usage.totals(task="tsk_9")["calls"] == 1
        assert usage.summary("day")[0]["tokens"] > 0
        board = usage.dashboard(days=7)  # дашборд расхода: итоги, тренд по дням, топ задач (FR-LLM-008)
        assert board["totals"]["calls"] == 1 and len(board["trend"]) == 1 and board["by_task"][0]["key"] == "tsk_9" and board["by_task"][0]["calls"] == 1
        line = (isolated_home.root / "logs" / "gateway.jsonl").read_text("utf-8").splitlines()[-1]
        assert '"tsk_9"' in line and '"request"' in line and '"response"' in line
    finally:
        await client.close()
        await server.stop()


@async_test
async def test_cost_from_catalog_and_cache_accounting(isolated_home):
    """Учёт стоимости по каталогу и попаданий кэша (FR-LLM-004, FR-LLM-010)."""
    client, server, usage, _ = await make(isolated_home.root)
    try:
        reply = gw.text("ок")
        server.enqueue(reply)
        await client.chat([{"role": "user", "content": "стоимость"}], alias="standard")
        total = usage.totals()
        assert total["cost"] > 0, "каталог знает цены — стоимость посчитана"
        assert usage.cache_hit_ratio() is not None
        assert usage.for_task("tsk_x")["total"]["calls"] == 0
    finally:
        await client.close()
        await server.stop()


@async_test
async def test_retry_on_5xx_then_success(isolated_home):
    """FR-LLM-012: кратковременный отказ 5xx не прерывает ход."""
    client, server, usage, _ = await make(isolated_home.root, retries=2)
    try:
        server.fail_with.append((503, {"error": {"message": "upstream down"}}))
        server.enqueue(gw.text("после повтора"))
        result = await client.chat([{"role": "user", "content": "x"}], alias="fast")
        assert result.content == "после повтора"
        assert len(server.requests) == 2
    finally:
        await client.close()
        await server.stop()


@async_test
async def test_fallback_alias_on_persistent_failure(isolated_home):
    """FR-LLM-003: при отказе основного алиаса вызов уходит резервному."""
    client, server, usage, _ = await make(isolated_home.root, retries=0)
    try:
        server.fail_with.append((500, {"error": {"message": "big is down"}}))
        server.enqueue(gw.text("от резервного"))
        result = await client.chat([{"role": "user", "content": "x"}], alias="standard")
        assert result.content == "от резервного"
        assert server.requests[-1]["model"] == "fast"
        assert client.last_fallback == "standard→fast"
    finally:
        await client.close()
        await server.stop()


@async_test
async def test_non_retryable_error_is_raised_and_logged(isolated_home):
    """Неисправимая ошибка шлюза не повторяется в слепую и попадает в журнал вызовов (FR-LLM-006)."""
    client, server, usage, _ = await make(isolated_home.root, retries=2)
    try:
        server.fail_with.append((401, {"error": {"message": "bad key"}}))
        with pytest.raises(GatewayError) as info:
            await client.chat([{"role": "user", "content": "x"}], alias="fast")
        assert info.value.details["status"] == 401
        assert len(server.requests) == 1, "401 не повторяется"
        assert usage.totals()["failures"] == 1
    finally:
        await client.close()
        await server.stop()


@async_test
async def test_gateway_budget_lock_is_typed(isolated_home):
    client, server, _, _ = await make(isolated_home.root, retries=0)
    try:
        server.fail_with.append((429, {"error": {"code": "budget_exceeded", "message": "Budget has been exceeded"}}))
        with pytest.raises(GatewayBudgetLocked):
            await client.chat([{"role": "user", "content": "x"}], alias="fast")
    finally:
        await client.close()
        await server.stop()


@async_test
async def test_hard_budget_stops_before_call(isolated_home):
    """FR-LLM-005: жёсткий бюджет хода останавливает вызов до отправки в шлюз."""
    client, server, usage, budgets = await make(isolated_home.root, run_tokens=50)
    try:
        server.enqueue(gw.text("a" * 400))
        meta = CallMeta(run_id="run_b", task_id="tsk_b")
        await client.chat([{"role": "user", "content": "x"}], alias="fast", meta=meta)
        assert budgets.used("run", "run_b", "tokens", None) > 50
        with pytest.raises(BudgetExceeded) as info:
            await client.chat([{"role": "user", "content": "x"}], alias="fast", meta=meta)
        assert info.value.details["violations"][0]["scope"] == "run"
        assert len(server.requests) == 1
    finally:
        await client.close()
        await server.stop()


@async_test
async def test_chat_json_validates_and_retries(isolated_home):
    """FR-CORE-022: невалидный по схеме выход — ограниченный повтор, затем эскалация."""
    client, server, _, _ = await make(isolated_home.root)
    try:
        server.enqueue(gw.text('{"verifiable": 0.9}'), gw.text('{"verifiable": 0.9, "testable": 0.8}'))
        schema = {
            "type": "object",
            "properties": {"verifiable": {"type": "number"}, "testable": {"type": "number"}},
            "required": ["verifiable", "testable"],
        }
        value, attempts = await client.chat_json([{"role": "user", "content": "оцени"}], schema, alias="fast")
        assert value == {"verifiable": 0.9, "testable": 0.8}
        assert len(attempts) == 2
        server.enqueue(gw.text("не JSON"))
        with pytest.raises(GatewayError) as info:
            await client.chat_json([{"role": "user", "content": "оцени"}], schema, alias="fast", max_retries=1)
        assert info.value.code == "gateway.invalid_output"
    finally:
        await client.close()
        await server.stop()


@async_test
async def test_chat_json_retries_a_reasoning_model_that_spent_the_whole_output_budget(isolated_home):
    """FR-CORE-022: рассуждающая модель уложила весь лимит вывода в рассуждения и вернула пустой текст — повтор идёт
    с удвоенным лимитом и просьбой не рассуждать; провайдер, не принявший поднятый лимит, получает следующий запрос
    в обычном. По-настоящему наблюдалось у провайдера владельца: «создать фреймворк по описанию» дважды падал с
    пустым ответом — по 49 секунд на попытку, лимит вывода целиком уходил в рассуждения."""
    from aiohttp import web

    client, server, _, _ = await make(isolated_home.root)
    schema = {"type": "object", "properties": {"verifiable": {"type": "number"}}, "required": ["verifiable"]}
    ask = [{"role": "user", "content": "оцени"}]
    try:
        server.enqueue(gw.text("", reasoning="долго думаю", finish="length"), gw.text('{"verifiable": 0.7}'))
        value, attempts = await client.chat_json(ask, schema, alias="fast")
        assert value == {"verifiable": 0.7} and len(attempts) == 2
        first, second = server.requests[:2]
        default = first["max_tokens"]
        assert second["max_tokens"] == default * 2 and any("ушёл на рассуждения" in str(message.get("content")) for message in second["messages"])

        async def reject_raised(body):
            return web.json_response({"error": {"message": "max_tokens too large"}}, status=400)

        server.enqueue(gw.text("", finish="length"), gw.handler(reject_raised), gw.text('{"verifiable": 0.6}'))
        value, attempts = await client.chat_json(ask, schema, alias="fast")
        assert value == {"verifiable": 0.6} and [request["max_tokens"] for request in server.requests[2:5]] == [default, default * 2, default]
    finally:
        await client.close()
        await server.stop()


@async_test
async def test_embeddings_go_through_gateway(isolated_home):
    """Служебный вызов идёт через шлюз на модель своего назначения из каталога (FR-LLM-003, FR-LLM-009)."""
    client, server, usage, _ = await make(isolated_home.root)
    try:
        vectors = await client.embed(["кошка сидит", "кошка спит", "ракета летит"], alias="embed")
        assert len(vectors) == 3 and len(vectors[0]) == 32
        assert usage.summary("purpose")[0]["key"] == "embedding", "расход на эмбеддинги виден отдельно"
        sim = lambda a, b: sum(x * y for x, y in zip(a, b))
        assert sim(vectors[0], vectors[1]) > sim(vectors[0], vectors[2])
    finally:
        await client.close()
        await server.stop()


def test_catalog_aliases_prices_and_litellm_config():
    """Каталог моделей (FR-EXT-011): алиасы и цели, резервные алиасы, профиль модели, цены и конфигурация LiteLLM Proxy."""
    catalog = ModelCatalog.from_dict(CATALOG)
    assert catalog.targets("standard") == ["openai/big"] and catalog.fallbacks("standard") == ["fast"]
    assert catalog.profile("standard").context_window == 100_000
    assert catalog.pricing("fast").input == 0.1
    assert not ModelCatalog().configured() and catalog.configured()
    config = render_litellm_config(catalog, host="127.0.0.1", port=4001, master_key="k")
    names = {m["model_name"] for m in config["model_list"]}
    assert names == {"standard", "fast", "strong", "reasoner", "embed"}
    item = next(m for m in config["model_list"] if m["model_name"] == "fast")
    assert item["litellm_params"]["api_key"] == "os.environ/OPENAI_API_KEY"
    assert all(str(m["litellm_params"].get("api_key", "")).startswith("os.environ/") for m in config["model_list"])  # ключи — только через окружение шлюза
    assert all("sk-" not in str(v) for v in config["model_list"]), "в конфигурации нет ключей провайдеров"


def test_budget_periods_and_tightening(isolated_home):
    db = open_database(isolated_home.root / "b.db")
    manager = BudgetManager(db, {"owner": BudgetLimits(money=5.0, period="day")})
    usage = UsageService(db)
    for _ in range(5):
        usage.record(CallMeta(owner_id="o"), Usage(input_tokens=1000, cost=1.0), model="m", alias="fast")
    check: BudgetCheck = manager.check(CallMeta(owner_id="o"), est_cost=1.5)
    assert not check.ok and check.violations[0].kind == "money"
    assert manager.limits_for_scope("owner").money == 5.0
    manager.tighten("owner", "", BudgetLimits(money=3.0))
    assert manager.limits_for_scope("owner").money == 3.0, "правило-потолок только ужесточает"
    manager.tighten("owner", "", BudgetLimits(money=9.0))
    assert manager.limits_for_scope("owner").money == 3.0, "ослабить потолок нижний уровень не может"
    assert len(manager.all_limits()) >= 1


def test_redact_secrets():
    """Редакция секретов в журнале шлюза: паттерны ключей и токенов (FR-LLM-011)."""
    text = "key sk-abcdefghijklmnop and ghp_abcdefghijklmnopqrstuvwxyz012345 and Bearer abcdefghijklmnopqrstuvwxyz0123"
    out = redact(text)
    assert "sk-abcdefghijklmnop" not in out and "ghp_abcdefghijklmnopqrstuvwxyz012345" not in out
    assert "[sk-…]" in out and "[ghp_…]" in out and "[Bearer …]" in out


def test_default_budgets_are_on_from_the_first_launch():
    """NFR-007: бюджеты по умолчанию — на владельца, проект, задачу и ход — включены с первого запуска."""
    defaults = CoreConfig().budgets
    assert set(defaults) == {"owner", "project", "task", "run"}
    assert all(defaults[scope].limit("tokens") or defaults[scope].limit("money") for scope in defaults)
    assert defaults["owner"].period == "day" and defaults["run"].steps and defaults["run"].seconds


@async_test
async def test_cache_hit_ratio_counts_cached_prompt_tokens(isolated_home):
    """FR-LLM-010: доля попаданий кэша во входных токенах — в статистике расхода."""
    usage = UsageService(open_database(isolated_home.root / "cache.db"))
    usage.record(CallMeta(owner_id="o"), Usage(input_tokens=1000, cache_read=400), model="m", alias="fast")
    usage.record(CallMeta(owner_id="o"), Usage(input_tokens=3000), model="m", alias="fast")
    assert usage.cache_hit_ratio() == pytest.approx(0.1) and usage.cache_hit_ratio(alias="other") is None
