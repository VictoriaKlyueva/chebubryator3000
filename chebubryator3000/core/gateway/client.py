"""GatewayClient — единственный выход к моделям (FR-LLM-001, FR-LLM-007): клиентов API провайдеров и агентных
фреймворков в коде ядра нет — это проверяют tests/test_architecture.py (NFR-002); чужие реализации не заимствуются —
только идеи и контракты (NFR-013).

Протокол OpenAI-совместимый (NFR-011): ``POST /v1/chat/completions`` (tools, streaming SSE) и ``POST /v1/embeddings``.
Ядро знает только адрес шлюза и алиасы; ключи провайдеров — в ``.env`` шлюза. Каждый вызов несёт метаданные, проверяется
бюджетом, учитывается в расходе и пишется в журнал вызовов с ``trace_id`` (FR-LLM-002, FR-LLM-003, FR-LLM-004,
FR-LLM-005, FR-LLM-006).

Два режима. ``litellm``: запрос уходит процессу LiteLLM Proxy, тот маршрутизирует алиас и знает все
протоколы. ``direct`` — без LiteLLM (FR-LLM-014): пакет шлюза сам идёт на ``<адрес>/v1/…`` API провайдера, алиас
раскрывается каталогом в имя модели без префикса провайдера, ключ провайдера читается из ``.env`` шлюза в память
процесса — не в окружение. Проверка связи из интерфейса — ``check()`` (адрес и ключ) и ``test()`` (настоящий вызов
модели): FR-LLM-015.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

from chebubryator3000.core.config import GatewayConfig
from chebubryator3000.core.context.tokens import TokenEstimator
from chebubryator3000.core.errors import BudgetExceeded, ConfigError, GatewayBudgetLocked, GatewayError
from chebubryator3000.core.gateway.budgets import BudgetManager
from chebubryator3000.core.gateway.catalog import ModelCatalog
from chebubryator3000.core.gateway.keys import GATEWAY_KEY_ENV, ProviderKeys
from chebubryator3000.core.gateway.providers import PROVIDERS, host_of, normalize_base_url, wire_model
from chebubryator3000.core.gateway.types import CallMeta, ChatResult, FunctionCall, ToolSpec, Usage
from chebubryator3000.core.gateway.usage import UsageService
from chebubryator3000.core.http import Http
from chebubryator3000.core.telemetry import Tracer
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.telemetry.context import current as log_context
from chebubryator3000.core.telemetry.traces import SpanKind

log = get_logger("gateway.client")

_RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
OUTPUT_CEILING = 32_768  # выше этого лимит вывода не поднимается, даже когда модель уложила весь лимит в рассуждения
MODES = ("litellm", "direct")
HEALTH_TTL_S = 15.0  # снимок состояния живёт так долго: дашборд спрашивает его при каждом обновлении
HINTS = {  # что значит ответ провайдера — подсказка владельцу в сообщении об ошибке (FR-LLM-015)
    401: "ключ не принят — проверьте ключ провайдера в настройках шлюза",
    403: "провайдер отказал в доступе: регион, политика безопасности сети или ключ",
    404: "модель или адрес не найдены — проверьте имя модели и адрес API",
    429: "превышен лимит запросов или баланс провайдера",
}
_OPTIONAL_PARAMS = ("stream_options", "parallel_tool_calls")  # не каждый OpenAI-совместимый сервер принимает эти поля

_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("sk-…", re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")),
    ("ghp_…", re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}")),
    ("github_pat_…", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("xox…", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}")),
    ("AKIA…", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b")),
    ("Bearer …", re.compile(r"Bearer\s+[A-Za-z0-9._\-]{16,}")),
    ("PRIVATE KEY", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)),
]


def redact(text: str) -> str:
    """Редакция секретов в логах по паттернам ключей и токенов (FR-LLM-011)."""
    for name, pattern in _SECRET_PATTERNS:
        text = pattern.sub(f"[{name}]", text)
    return text


class _RateLimiter:
    """Лимит частоты на алиас (RPM из каталога) и защита от «шторма» повторов (FR-LLM-012)."""

    def __init__(self) -> None:
        self._last: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def lock(self, alias: str) -> asyncio.Lock:
        return self._locks.setdefault(alias, asyncio.Lock())

    async def wait(self, alias: str, rpm: int) -> None:
        if rpm <= 0:
            return
        interval = 60.0 / rpm
        async with self.lock(alias):
            last = self._last.get(alias, 0.0)
            wait_for = last + interval - time.monotonic()
            if wait_for > 0:
                await asyncio.sleep(wait_for)
            self._last[alias] = time.monotonic()


class GatewayClient:
    def __init__(
        self,
        config: GatewayConfig,
        catalog: ModelCatalog,
        *,
        usage: UsageService | None = None,
        budgets: BudgetManager | None = None,
        tracer: Tracer | None = None,
        http: Http | None = None,
        call_log: Path | None = None,
        on_soft_budget: Any = None,
        keys: ProviderKeys | None = None,
        proxy: str | None = None,
    ) -> None:
        if config.mode not in MODES:
            raise ConfigError(f"Неизвестный режим шлюза «{config.mode}»: {' или '.join(MODES)}", code="gateway.mode")
        self.config = config
        self.catalog = catalog
        self.usage = usage
        self.budgets = budgets
        self.tracer = tracer
        self.http = http or Http(timeout_s=config.timeout_s, proxy=proxy)
        self.call_log = call_log
        self.estimator = TokenEstimator()
        self.on_soft_budget = on_soft_budget
        self.keys = keys
        self._limiter = _RateLimiter()
        self.last_fallback: str | None = None
        self.last_model: str | None = None  # модель последнего успешного вызова (для журналов решений)
        self.last_health: dict[str, Any] = {}  # последний замер здоровья: ok, status, detail — для интерфейса (FR-UI-020)
        self._health_at = 0.0

    # --- служебное --------------------------------------------------------------------------------------------
    @property
    def direct(self) -> bool:
        """Прямой режим: без LiteLLM, ключ в запросе — ключ самого провайдера (FR-LLM-014)."""
        return self.config.mode == "direct"

    def resolve_alias(self, alias: str) -> str:
        """Алиас из конфигурации (``main`` → ``standard``) или сам алиас."""
        return self.config.aliases.get(alias, alias)

    def model_for(self, alias: str) -> str:
        """Модель каталога для алиаса (для профиля, цен и лимитов): ``<провайдер>/<модель>``."""
        resolved = self.resolve_alias(alias)
        targets = self.catalog.targets(resolved)
        return targets[0] if targets else resolved

    def wire_model(self, alias: str) -> str:
        """Имя модели в теле запроса: шлюзу — алиас (маршрутизирует LiteLLM), провайдеру — имя без префикса."""
        return self.route(alias)[1]

    def route(self, alias: str) -> tuple[str, str, str]:
        """Куда идёт вызов алиаса: ``(адрес API без ``/v1``, имя модели в запросе, имя записи ключа)``. В прямом режиме
        провайдера определяет запись каталога модели (``providers.<id>``: адрес и имя ключа; недостающее — из таблицы
        провайдеров), поэтому модель эмбеддингов может жить у другого провайдера, чем диалог (FR-LLM-014)."""
        if not self.direct:
            return self.config.url, alias, ""
        target = self.model_for(alias)
        if target not in self.catalog.models:
            raise GatewayError(f"Модель для алиаса «{alias}» не настроена — укажите её в настройках шлюза", code="gateway.model-unconfigured", details={"alias": alias})
        profile = self.catalog.models[target]
        provider_id = profile.provider or self.config.provider
        entry = self.catalog.providers.get(provider_id) or {}
        spec = PROVIDERS.get(provider_id)
        primary = provider_id == self.config.provider or not provider_id
        url = entry.get("base_url") or (spec.base_url if spec else "") or (self.config.url if primary else "")
        key_env = entry.get("api_key_env") or (spec.key_env if spec else "") or (self.config.api_key_env if primary else "")
        if not url:
            raise ConfigError(f"Провайдеру «{provider_id}» не задан адрес API — укажите его в настройках шлюза", code="gateway.url")
        return normalize_base_url(url), wire_model(target), key_env

    def api_key(self, key_env: str = "") -> str:
        """Ключ заголовка Authorization: шлюзу — его собственный ключ, провайдеру — ключ провайдера из записи ``key_env``.
        Значение живёт только в ``.env`` шлюза и в памяти процесса; наружу его выдаёт только заголовок запроса."""
        if self.direct:
            return self.keys.get(key_env or self.config.api_key_env) if self.keys is not None else ""
        if self.config.api_key:
            return self.config.api_key
        return self.keys.get(GATEWAY_KEY_ENV) if self.keys is not None else ""

    def has_key(self) -> bool:
        return bool(self.api_key())

    def scrub(self, text: str) -> str:
        """Убрать из текста хранимые ключи (провайдер может повторить ключ в сообщении об ошибке) и паттерны секретов."""
        return self.keys.scrub(redact(text)) if self.keys is not None else redact(text)

    def _headers(self, meta: CallMeta, key_env: str = "") -> dict[str, str]:
        """Заголовки запроса. Метаданные вызова (владелец, задача, ход) уходят только своему шлюзу — LiteLLM связывает по
        ним свой журнал с задачей (FR-LLM-006); стороннему провайдеру в прямом режиме нужны лишь принимаемые заголовки и
        его ключ (FR-LLM-014)."""
        headers: dict[str, str] = {"Accept": "application/json", **({} if self.direct else meta.to_headers())}
        key = self.api_key(key_env)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    @staticmethod
    def _join(base: str, path: str) -> str:
        return base.rstrip("/") + path

    def _host(self) -> str:
        return host_of(self.config.url)

    async def health(self, *, force: bool = False) -> bool:
        """Жив ли шлюз или провайдер. В прямом режиме (FR-LLM-014) — ``GET /v1/models`` с ключом: адрес отвечает и ключ
        принят; отказ ключа или доступа значит «не готово», а причина — в ``last_health`` для интерфейса (FR-UI-020).
        Снимок живёт ``HEALTH_TTL_S``: дашборд спрашивает состояние при каждом обновлении."""
        if not force and self._health_at and time.monotonic() - self._health_at < HEALTH_TTL_S:
            return bool(self.last_health.get("ok"))
        self._health_at = time.monotonic()
        self.last_health = {"ok": False, "status": None, "detail": "нет ответа"}
        try:
            if not self.direct:
                resp = await self.http.request("GET", self._join(self.config.url, "/health/liveliness"), timeout=5)
                if resp.ok:
                    self.last_health = {"ok": True, "status": resp.status, "detail": "шлюз работает"}
                    return True
            elif not self.config.provider:
                self.last_health = {"ok": False, "status": None, "detail": "провайдер не выбран — настройте шлюз"}
                return False
            result = await probe(self.http, self.config.url, self.api_key(self.config.api_key_env), timeout_s=5.0)
            if not self.direct and not result["ok"]:
                result = {"ok": result["status"] is not None and result["status"] < 500, "status": result["status"], "detail": result["detail"]}  # шлюз жив, даже если его ключ не принят
            self.last_health = {"ok": bool(result["ok"]), "status": result["status"], "detail": result["detail"]}
            return bool(result["ok"])
        except Exception as exc:  # noqa: BLE001 - здоровье шлюза не должно ронять ядро
            self.last_health = {"ok": False, "status": None, "detail": f"адрес {self._host()} не отвечает ({type(exc).__name__})"}
            return False

    async def check(self, *, url: str = "", key: str = "", key_env: str = "") -> dict[str, Any]:
        """Проверка связи по кнопке в интерфейсе (FR-LLM-015): список моделей по адресу, понятная причина отказа,
        время ответа. Адрес и ключ можно передать кандидатом — тогда проверка идёт до сохранения ключа; без них
        проверяются сохранённые настройки. Настоящий запрос, не из кэша; текст ошибок без ключей."""
        name = key_env or self.config.api_key_env
        secret = key or self.api_key(name)
        if url:
            url = normalize_base_url(url)
        result = await probe(self.http, url or self.config.url, secret, hints=self._hinter())
        self.last_health = {"ok": result["ok"], "status": result["status"], "detail": result["detail"]}
        self._health_at = time.monotonic()
        return result

    def _hinter(self) -> Any:
        return lambda status, body: self._explain(status, body)

    async def test(self, alias: str = "standard") -> dict[str, Any]:
        """Короткий настоящий вызов модели: адрес, ключ, имя модели и расход одним замером (FR-LLM-015)."""
        started = time.monotonic()
        try:
            result = await self.chat(
                [{"role": "user", "content": "Ответь ровно одним словом: готово"}],
                alias=alias,
                meta=CallMeta(purpose="check"),
                purpose="check",
                max_tokens=64,
                stream=False,
                check_budget=False,
            )
        except GatewayError as exc:
            return {"ok": False, "alias": alias, "code": exc.code, "error": self.scrub(str(exc)), "latency_ms": int((time.monotonic() - started) * 1000)}
        empty = not result.content.strip()
        return {
            "ok": True,
            "alias": alias,
            "model": result.model,
            "text": result.content[:200],
            **({"note": "Модель ответила пусто: весь лимит токенов ушёл в размышления. Адрес, ключ и имя модели в порядке."} if empty else {}),
            "usage": result.usage.to_dict(),
            "latency_ms": int((time.monotonic() - started) * 1000),
        }

    def reload(self) -> None:
        """Забыть снимок здоровья и перечитать ``.env`` шлюза — после смены настроек без перезапуска (FR-UI-020)."""
        self.last_health = {}
        self._health_at = 0.0
        if self.keys is not None:
            self.keys.reload()

    def _explain(self, status: int, body: str) -> str:
        return self.scrub(str(self._gateway_error(status, _parse_error(body), retryable=False)))

    def _transport(self, exc: Exception) -> str:
        """Текст транспортной ошибки без ключей и без пути адреса (в адресе релея бывает токен) — только хост."""
        base = self.config.url.rstrip("/")
        return self.scrub(str(exc).replace(base, f"http://{self._host()}"))[:300]

    async def close(self) -> None:
        await self.http.close()

    # --- чат ---------------------------------------------------------------------------------------------------
    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        alias: str = "standard",
        tools: list[ToolSpec] | None = None,
        meta: CallMeta | None = None,
        purpose: str = "generation",
        temperature: float | None = None,
        max_tokens: int | None = None,
        response_schema: dict[str, Any] | None = None,
        schema_name: str = "result",
        stream: bool | None = None,
        on_delta: Any = None,
        extra_body: dict[str, Any] | None = None,
        check_budget: bool = True,
    ) -> ChatResult:
        """Один вызов модели: стриминг SSE, разбор ``tool_calls``, повторы с паузой, fallback, учёт расхода."""
        meta = meta or CallMeta()
        meta.purpose = purpose
        alias = self.resolve_alias(alias)
        chain = [alias, *self.catalog.fallbacks(alias)]
        last_error: Exception | None = None
        for position, current in enumerate(chain):
            try:
                self.wire_model(current)  # ненастроенный алиас — сразу к резервному, без запросов и пауз
                result = await self._chat_alias(
                    messages,
                    current,
                    tools=tools,
                    meta=meta,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    response_schema=response_schema,
                    schema_name=schema_name,
                    stream=stream,
                    on_delta=on_delta,
                    extra_body=extra_body,
                    check_budget=check_budget,
                )
            except BudgetExceeded:
                raise
            except GatewayError as exc:
                last_error = exc
                if not exc.details.get("retryable"):
                    raise
                if position < len(chain) - 1:
                    log.warning("Переход на резервный алиас", alias=current, fallback=chain[position + 1], error=self.scrub(str(exc)))
                    self.last_fallback = f"{current}→{chain[position + 1]}"
                    continue
                raise
            else:
                if position > 0:
                    result.raw.setdefault("chebubryator3000_fallback", {"from": alias, "to": current})
                return result
        raise last_error or GatewayError("Шлюз недоступен")

    async def chat_json(
        self,
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
        *,
        alias: str = "fast",
        meta: CallMeta | None = None,
        purpose: str = "judge",
        max_retries: int = 2,
        temperature: float | None = None,
    ) -> tuple[Any, list[Usage]]:
        """Типизированный выход шага «модель» (FR-CORE-022): объект по JSON Schema; невалидный выход — ограниченный повтор.

        Рассуждающая модель может уложить весь лимит вывода в рассуждения и вернуть пустой текст: тогда повтор идёт
        с удвоенным лимитом и прямой просьбой не рассуждать. Провайдер, не принимающий поднятый лимит, получает
        следующий запрос в обычном."""
        import jsonschema

        attempts: list[Usage] = []
        current = list(messages)
        last_problem = "нет ответа"
        budget: int | None = None
        for attempt in range(max_retries + 1):
            try:
                result = await self.chat(
                    current,
                    alias=alias,
                    meta=meta,
                    purpose=purpose,
                    temperature=temperature,
                    max_tokens=budget,
                    response_schema=schema,
                    schema_name=schema.get("title") or "result",
                )
            except GatewayError as exc:
                if budget is None or attempt >= max_retries:
                    raise
                budget = None  # провайдер не принимает поднятый лимит — дальше в обычном
                last_problem = f"провайдер не принял поднятый лимит вывода: {self.scrub(str(exc))}"
                current = current + [{"role": "user", "content": "Верни JSON по схеме без пояснений."}]
                continue
            attempts.append(result.usage)
            self.last_model = result.model
            candidate, problem = _parse_json(result.content)
            spent_on_reasoning = not result.content.strip() and result.finish_reason == "length"
            if candidate is None:
                last_problem = problem
            else:
                validator = jsonschema.Draft202012Validator(schema)
                errors = sorted(validator.iter_errors(candidate), key=lambda e: list(e.absolute_path))
                if not errors:
                    return candidate, attempts
                last_problem = "; ".join(f"{'/'.join(str(p) for p in e.absolute_path)}: {e.message}" for e in errors[:5])
            if attempt < max_retries:
                if spent_on_reasoning:
                    budget = min((budget or self.catalog.profile(self.resolve_alias(alias)).max_output) * 2, OUTPUT_CEILING)
                    feedback = "Ответ пустой: весь лимит вывода ушёл на рассуждения. Не рассуждай — сразу верни готовый JSON по схеме, компактно и без пояснений."
                else:
                    feedback = f"Ответ не прошёл проверку схемы: {last_problem}. Верни исправленный JSON, соответствующий схеме, без пояснений."
                current = current + [{"role": "assistant", "content": result.content}, {"role": "user", "content": feedback}]
        raise GatewayError(f"Модель не дала валидный JSON после {max_retries + 1} попыток: {last_problem}", code="gateway.invalid_output", details={"usages": [u.to_dict() for u in attempts]})

    async def embed(self, texts: list[str], *, alias: str = "embed", meta: CallMeta | None = None) -> list[list[float]]:
        """Эмбеддинги — с тем же учётом расхода (FR-LLM-013); в прямом режиме алиас раскрывается в имя модели."""
        meta = meta or CallMeta()
        meta.purpose = "embedding"
        alias = self.resolve_alias(alias)
        base, model, key_env = self.route(alias)
        body = {"model": model, "input": texts}
        started = time.monotonic()
        if self.budgets is not None and self.usage is not None:
            est = sum(self.estimator.count(t) for t in texts)
            self.budgets.ensure(meta, est_tokens=est)
        span_ctx = self.tracer.span("model.embed", {"alias": alias, "purpose": "embedding"}, kind=SpanKind.CLIENT) if self.tracer else _Null()
        with span_ctx as span:
            try:
                status, payload = await self.http.json("POST", self._join(base, "/v1/embeddings"), json_body=body, headers=self._headers(meta, key_env))
                if status >= 400:
                    raise self._gateway_error(status, payload, retryable=status in _RETRY_STATUS)
                items = sorted((payload or {}).get("data") or [], key=lambda d: d.get("index", 0))
                vectors = [[float(x) for x in item["embedding"]] for item in items]
                self.last_model = str((payload or {}).get("model") or model)  # память хранит векторы с именем модели
                pricing = self.catalog.pricing(self.model_for(alias))
                usage = Usage.from_openai((payload or {}).get("usage"), pricing)
                usage.latency_ms = int((time.monotonic() - started) * 1000)
                self._account(meta, usage, model=(payload or {}).get("model", model), alias=alias, success=True, request=body, response=payload)
                return vectors
            except GatewayError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise self._wrap(exc, retryable=True) from exc

    # --- внутреннее -------------------------------------------------------------------------------------------
    async def _chat_alias(
        self,
        messages: list[dict[str, Any]],
        alias: str,
        *,
        tools: list[ToolSpec] | None,
        meta: CallMeta,
        temperature: float | None,
        max_tokens: int | None,
        response_schema: dict[str, Any] | None,
        schema_name: str,
        stream: bool | None,
        on_delta: Any,
        extra_body: dict[str, Any] | None,
        check_budget: bool,
    ) -> ChatResult:
        profile = self.catalog.profile(alias)
        base, model, key_env = self.route(alias)
        wants_stream = self.config.stream if stream is None else stream
        use_stream = bool(wants_stream and profile.supports.get("stream", True))
        specs = list(tools or [])
        if tools and not profile.supports.get("tools", True):
            specs = []
        prepared = list(messages)
        body: dict[str, Any] = {"model": model, "messages": prepared}
        if specs:
            body["tools"] = [s.to_openai() for s in specs]
            body["tool_choice"] = "auto"
            if profile.tool_calling.parallel:
                body["parallel_tool_calls"] = True
        if use_stream:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
        if temperature is not None:
            body["temperature"] = temperature
        if max_tokens is not None:
            body["max_tokens"] = max(int(max_tokens), 1)
        if response_schema is not None:
            if profile.supports.get("json_schema"):
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": schema_name, "strict": True, "schema": _strict(response_schema)},
                }
            else:
                prepared.append(
                    {
                        "role": "user",
                        "content": "Ответь только валидным JSON без пояснений и без markdown-ограждений, по схеме:\n"
                        + json.dumps(response_schema, ensure_ascii=False),
                    }
                )
        if extra_body:
            body.update(extra_body)
        if not self.direct:  # метаданные для бюджета и журнала понимает LiteLLM; провайдеру их не шлём (FR-LLM-014)
            body["metadata"] = {**meta.to_metadata(), **(body.get("metadata") or {})}
        if max_tokens is None:
            body["max_tokens"] = profile.max_output
        if profile.rpm:
            await self._limiter.wait(alias, profile.rpm)

        est = self.estimator.count_messages(prepared) + sum(self.estimator.count(s.fingerprint()) for s in specs)
        if check_budget and self.budgets is not None and self.usage is not None:
            pricing = self.catalog.pricing(self.model_for(alias))
            est_cost = est / 1_000_000 * (pricing.input if pricing else 0.0)
            check = self.budgets.ensure(meta, est_tokens=est, est_cost=est_cost)
            await self._soft(check, meta)

        url = self._join(base, "/v1/chat/completions")
        headers = self._headers(meta, key_env)
        bound = log_context()  # сессия хода — в атрибутах спана вызова модели (FR-OBS-002)
        started = time.monotonic()
        span_ctx = (
            self.tracer.span(
                "model.call",
                {"alias": alias, "purpose": meta.purpose, "stream": use_stream, "est_tokens": est, "tools": len(specs), "session_id": bound.session_id, "run_id": meta.run_id, "task_id": meta.task_id, "step": meta.step},
                kind=SpanKind.CLIENT,
            )
            if self.tracer
            else _Null()
        )
        trimmed = False  # прямой режим: провайдер не принял необязательные поля — один повтор без них
        attempt = 0
        with span_ctx as span:
            while True:
                try:
                    if use_stream:
                        result = await self._streamed(url, headers, body, on_delta, pricing_for=alias)
                    else:
                        status, payload = await self.http.json("POST", url, json_body=body, headers=headers)
                        if status >= 400:
                            raise self._gateway_error(status, payload, retryable=status in _RETRY_STATUS)
                        result = _from_plain(payload)
                    result.usage.latency_ms = int((time.monotonic() - started) * 1000)
                    pricing = self.catalog.pricing(self.model_for(alias))
                    if result.usage.total_tokens == 0:
                        result.usage = Usage(
                            input_tokens=est,
                            output_tokens=self.estimator.count(result.content)
                            + sum(self.estimator.count(tc.arguments) for tc in result.tool_calls),
                            cost_known=False,
                        )
                    else:
                        self.estimator.observe(est, result.usage.input_tokens)
                        if pricing is not None:
                            result.usage.cost = pricing.cost(result.usage)
                            result.usage.cost_known = True
                    _set(span, "tokens_in", result.usage.input_tokens)
                    _set(span, "tokens_out", result.usage.output_tokens)
                    _set(span, "cost", result.usage.cost)
                    _set(span, "model", result.model)
                    _set(span, "finish_reason", result.finish_reason)
                    _set(span, "tool_calls", len(result.tool_calls))
                    self._account(
                        meta,
                        result.usage,
                        model=result.model or alias,
                        alias=alias,
                        success=True,
                        request=body,
                        response=result.raw,
                    )
                    if self.budgets is not None and self.usage is not None and check_budget:
                        await self._soft(self.budgets.check(meta), meta)
                    return result
                except GatewayError as exc:
                    if self.direct and not trimmed and exc.details.get("status") == 400 and any(name in body for name in _OPTIONAL_PARAMS):
                        for name in _OPTIONAL_PARAMS:  # FR-LLM-014: не каждый OpenAI-совместимый сервер принимает эти поля
                            body.pop(name, None)
                        trimmed = True
                        log.info("Прямой режим: провайдер не принял необязательные поля — повтор без них")
                        continue
                    retryable = bool(exc.details.get("retryable"))
                    if not retryable or attempt >= self.config.retries:
                        self._account(
                            meta,
                            Usage(latency_ms=int((time.monotonic() - started) * 1000)),
                            model=alias,
                            alias=alias,
                            success=False,
                            error=str(exc)[:500],
                            request=body,
                        )
                        raise
                    attempt += 1
                    delay = min(30.0, self.config.backoff_s * (2 ** (attempt - 1)))
                    log.warning("Повтор вызова шлюза", alias=alias, attempt=attempt, delay=round(delay, 2), error=self.scrub(str(exc))[:200])
                    await asyncio.sleep(delay)
                except Exception as exc:  # noqa: BLE001 - транспортные сбои повторяемы
                    if attempt >= self.config.retries:
                        wrapped = self._wrap(exc, retryable=False)
                        self._account(
                            meta,
                            Usage(latency_ms=int((time.monotonic() - started) * 1000)),
                            model=alias,
                            alias=alias,
                            success=False,
                            error=str(wrapped)[:500],
                            request=body,
                        )
                        raise wrapped from exc
                    attempt += 1
                    await asyncio.sleep(min(30.0, self.config.backoff_s * (2 ** (attempt - 1))))

    async def _streamed(self, url: str, headers: dict[str, str], body: dict[str, Any], on_delta: Any, *, pricing_for: str = "") -> ChatResult:
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        slots: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None
        usage_data: dict[str, Any] | None = None
        model = ""
        raw: dict[str, Any] = {}
        timeout = aiohttp_timeout(self.config.timeout_s)
        async with self.http.stream("POST", url, json_body=body, headers=headers, timeout=None, sock_read=timeout) as resp:
            if resp.status >= 400:
                payload = await resp.read()
                try:
                    parsed = json.loads(payload) if payload else {}
                except json.JSONDecodeError:
                    parsed = {"error": {"message": payload[:500].decode("utf-8", "replace")}}
                raise self._gateway_error(resp.status, parsed, retryable=resp.status in _RETRY_STATUS)
            buffer = b""
            async for line in resp.content:
                buffer += line
                if not buffer.endswith(b"\n"):
                    continue
                text = buffer.decode("utf-8", errors="replace").strip()
                buffer = b""
                if not text or text.startswith(":"):
                    continue
                if not text.startswith("data:"):
                    continue
                data = text[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if chunk.get("error"):
                    raise self._gateway_error(502, chunk, retryable=True)
                if chunk.get("usage"):
                    usage_data = chunk["usage"]
                if chunk.get("model"):
                    model = chunk["model"]
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    piece = delta.get("content")
                    if piece:
                        content_parts.append(piece)
                        if on_delta is not None:
                            await _call(on_delta, piece)
                    for key in ("reasoning_content", "reasoning"):
                        if delta.get(key):
                            reasoning_parts.append(delta[key])
                    for tc in delta.get("tool_calls") or []:
                        index = int(tc.get("index") or 0)
                        slot = slots.setdefault(index, {"id": "", "name": "", "arguments": ""})
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        function = tc.get("function") or {}
                        if function.get("name"):
                            slot["name"] += function["name"]  # имя приходит целиком или частями — конкатенация верна в обоих случаях
                        if function.get("arguments"):
                            slot["arguments"] += function["arguments"]
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]
        calls = [FunctionCall(s["id"] or f"call_{i}", s["name"], s["arguments"]) for i, s in sorted(slots.items())]
        return ChatResult(
            content="".join(content_parts),
            tool_calls=calls,
            finish_reason=finish_reason or ("tool_calls" if calls else "stop"),
            usage=Usage.from_openai(usage_data, self.catalog.pricing(pricing_for or self.model_for(body["model"]))),
            model=model or body["model"],
            reasoning="".join(reasoning_parts),
            raw=raw,
        )

    async def _soft(self, check: Any, meta: CallMeta) -> None:
        if self.budgets is None:
            return
        for warning in self.budgets.soft_warning(check):
            log.warning("Мягкий порог бюджета", scope=warning.scope, kind=warning.kind, used=warning.used, hard=warning.hard)
            if self.on_soft_budget is not None:
                await _call(self.on_soft_budget, warning)

    def _account(
        self,
        meta: CallMeta,
        usage: Usage,
        *,
        model: str,
        alias: str,
        success: bool,
        error: str | None = None,
        request: dict[str, Any] | None = None,
        response: Any = None,
    ) -> None:
        if self.usage is None:
            return
        self.usage.record(meta, usage, model=model, alias=alias, success=success, error=error, trace_id=meta.trace_id)
        self._log_call(meta, alias, model, usage, success, error, request, response)

    def _log_call(
        self,
        meta: CallMeta,
        alias: str,
        model: str,
        usage: Usage,
        success: bool,
        error: str | None,
        request: dict[str, Any] | None,
        response: Any,
    ) -> None:
        """Журнал вызовов: запрос, ответ, задержка, стоимость, ошибки, ``trace_id`` (FR-LLM-006)."""
        if self.call_log is None:
            return
        record = {
            "ts": time.time(),
            "trace_id": meta.trace_id,
            "meta": meta.to_dict(),
            "alias": alias,
            "model": model,
            "usage": usage.to_dict(),
            "success": success,
            "error": self.scrub(error) if error else None,
            "request": request,
            "response": response,
        }
        try:
            self.call_log.parent.mkdir(parents=True, exist_ok=True)
            with open(self.call_log, "a", encoding="utf-8") as fh:
                fh.write(self.scrub(json.dumps(record, ensure_ascii=False, default=str)) + "\n")
        except OSError:
            pass

    def _gateway_error(self, status: int, payload: Any, *, retryable: bool) -> GatewayError:
        """Ошибка шлюза или провайдера: статус, пояснение и подсказка; из текста убраны ключи (FR-LLM-011, FR-LLM-015)."""
        message = ""
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or error)
                if str(error.get("code") or "").lower() in {"budget_exceeded", "budget"} or "budget" in message.lower():
                    return GatewayBudgetLocked(f"Шлюз: бюджет исчерпан — {self.scrub(message)}", details={"status": status})
            else:
                message = str(error or payload)[:400]
        message = self.scrub(message)[:300]
        hint = HINTS.get(status)
        try:
            safe: Any = json.loads(self.scrub(json.dumps(payload, ensure_ascii=False, default=str)))
        except (TypeError, ValueError):
            safe = {"raw": self.scrub(str(payload))[:500]}
        return GatewayError(
            f"{'Модель' if self.direct else 'Шлюз'} вернула {status}: {message}" + (f" — {hint}" if hint else ""),
            details={"status": status, "retryable": retryable, "response": safe if isinstance(safe, dict) else {"raw": str(safe)[:500]}},
        )

    def _wrap(self, exc: Exception, *, retryable: bool) -> GatewayError:
        if isinstance(exc, GatewayError):
            return exc
        return GatewayError(f"Шлюз недоступен ({self._host()}): {type(exc).__name__}: {self._transport(exc)}", details={"retryable": retryable})


def _model_ids(payload: Any) -> list[str]:
    """Имена моделей в порядке провайдера (у агрегаторов первые — флагманские), без повторов."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return []
    names: list[str] = []
    for item in data:
        name = str(item.get("id")) if isinstance(item, dict) and item.get("id") else ""
        if name and name not in names:
            names.append(name)
    return names[:500]


def _plain_detail(status: int, body: str, key: str) -> str:
    """Пояснение отказа без клиента шлюза (CLI, проверка кандидата): статус, сообщение провайдера, подсказка."""
    if status in (401, 403) and not key:
        return "адрес запрашивает ключ, а он не задан — вставьте ключ провайдера в настройках шлюза"
    message = ""
    try:
        payload = json.loads(body)
        error = payload.get("error") if isinstance(payload, dict) else None
        message = str(error.get("message") or error) if isinstance(error, dict) else str(error or payload)
    except (json.JSONDecodeError, TypeError, AttributeError):
        message = body
    clean = redact(message.replace(key, "[ключ]") if key and len(key) >= 6 else message)[:200]
    hint = HINTS.get(status, "")
    return (f"код {status}: {clean}" if clean else f"код {status}") + (f" — {hint}" if hint else "")


async def probe(http: Http, url: str, key: str, *, timeout_s: float = 10.0, hints: Any = None) -> dict[str, Any]:
    """``GET <адрес>/v1/models`` с ключом — проверка связи (FR-LLM-015): ``ok``, ``status``, ``detail``, ``models``,
    ``latency_ms``. Ключ (в том числе кандидат из формы до сохранения) уходит только в заголовок, из текста ошибки
    убирается; ``hints`` — пояснение ошибок клиента шлюза, без него — общее."""
    started = time.monotonic()
    result: dict[str, Any] = {"ok": False, "status": None, "detail": "", "models": []}
    host = host_of(url)
    base = url.rstrip("/")
    clean = (lambda text: redact(text.replace(key, "[ключ]"))) if key and len(key) >= 6 else redact
    headers = {"Accept": "application/json", **({"Authorization": f"Bearer {key}"} if key else {})}
    try:
        resp = await http.request("GET", base + "/v1/models", headers=headers, timeout=timeout_s)
        result["status"] = resp.status
        if resp.ok:
            result["ok"] = True
            result["detail"] = "адрес отвечает, ключ принят"
            result["models"] = _model_ids(resp.json())
        else:
            result["detail"] = clean(hints(resp.status, resp.text())) if hints is not None else _plain_detail(resp.status, resp.text(), key)
    except Exception as exc:  # noqa: BLE001 - транспортный сбой — тоже ответ владельцу, а не падение
        text = clean(str(exc)).replace(base, f"http://{host}")
        text = re.sub(rf"{re.escape(host)}:\d+", host, text)  # адрес показан без порта — и с путём, и парой «хост, порт»
        text = re.sub(rf"\('{re.escape(host)}',\s*\d+\)", host, text)
        result["detail"] = f"адрес {host} не отвечает: {text[:200]}"
    result["latency_ms"] = int((time.monotonic() - started) * 1000)
    return result


def _parse_error(body: str) -> Any:
    try:
        return json.loads(body)
    except (json.JSONDecodeError, TypeError):
        return {"error": {"message": str(body)[:400]}}


class _Null:
    def __enter__(self) -> Any:
        return None

    def __exit__(self, *exc: Any) -> None:
        return None


async def _call(fn: Any, value: Any) -> None:
    result = fn(value)
    if asyncio.iscoroutine(result):
        await result


def _set(span: Any, key: str, value: Any) -> None:
    if span is not None:
        span.set_attribute(key, value)


def aiohttp_timeout(seconds: float) -> float:
    return max(5.0, float(seconds))


def _strict(schema: dict[str, Any]) -> dict[str, Any]:
    """Привести схему к ``strict``: ``additionalProperties: false`` и обязательные поля на каждом уровне объектов."""
    out = dict(schema)
    if out.get("type") == "object" or "properties" in out:
        props = out.get("properties") or {}
        out["additionalProperties"] = False
        out["required"] = sorted(props)
        out["properties"] = {k: _strict(v) if isinstance(v, dict) else v for k, v in props.items()}
    if out.get("type") == "array" and isinstance(out.get("items"), dict):
        out["items"] = _strict(out["items"])
    for key in ("anyOf", "oneOf", "allOf"):
        if isinstance(out.get(key), list):
            out[key] = [_strict(v) if isinstance(v, dict) else v for v in out[key]]
    return out


def _parse_json(text: str) -> tuple[Any, str]:
    """Разобрать JSON из ответа модели (с ограждениями или без); ``(объект | None, проблема)``."""
    stripped = text.strip()
    if not stripped:
        return None, "пустой ответ"
    fence = re.search(r"```(?:json)?\s*(.*?)```", stripped, re.S)
    candidates = [fence.group(1).strip(), stripped] if fence else [stripped]
    first, last = stripped.find("{"), stripped.rfind("}")
    if first >= 0 and last > first:
        candidates.append(stripped[first : last + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate), ""
        except json.JSONDecodeError as exc:
            problem = f"JSON: {exc.msg} (позиция {exc.pos})"
    return None, problem


def _from_plain(payload: dict[str, Any]) -> ChatResult:
    choices = payload.get("choices") or []
    choice = choices[0] if choices else {}
    message = choice.get("message") or {}
    calls = [
        FunctionCall(tc.get("id", ""), (tc.get("function") or {}).get("name", ""), (tc.get("function") or {}).get("arguments", "") or "")
        for tc in message.get("tool_calls") or []
    ]
    return ChatResult(
        content=message.get("content") or "",
        tool_calls=calls,
        finish_reason=choice.get("finish_reason") or ("tool_calls" if calls else "stop"),
        model=payload.get("model") or "",
        reasoning=message.get("reasoning_content") or "",
        raw=payload,
    )


__all__ = ["MODES", "GatewayClient", "probe", "redact"]
