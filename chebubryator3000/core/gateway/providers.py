"""Провайдеры моделей: адреса, имена ключей, модели по умолчанию (FR-LLM-001, FR-LLM-014).

Адреса и протоколы провайдеров знает только пакет шлюза — остальное ядро зовёт ``GatewayClient`` (NFR-002, NFR-013;
проверяет tests/test_architecture.py). Шлюз работает в двух режимах (ADR-0027):

* ``litellm`` — отдельный процесс LiteLLM Proxy (решение владельца 2026-12-02): знает все протоколы, маршрутизирует алиасы;
* ``direct`` — прямой OpenAI-совместимый режим без LiteLLM (уточнение владельца 2026-12-04): пакет шлюза сам идёт на
  ``<base_url>/v1/chat/completions`` и ``<base_url>/v1/embeddings`` с ключом провайдера из ``.env`` шлюза.

Прямой режим говорит только по OpenAI-совместимому протоколу. Нативные протоколы Anthropic и Google он не знает — эти
провайдеры доступны через LiteLLM Proxy или через OpenAI-совместимый агрегатор (OpenRouter).

В каталоге моделей (ADR-0026) модель записана как ``<провайдер>/<модель>``: ``openrouter/deepseek/deepseek-v4``.
Для LiteLLM это имя модели целиком; в прямом режиме префикс провайдера снимается — провайдеру уходит ``deepseek/deepseek-v4``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from chebubryator3000.core.errors import ConfigError


@dataclass(frozen=True)
class Provider:
    id: str
    title: str
    base_url: str  # без завершающего ``/v1``: клиент сам дописывает ``/v1/…``
    key_env: str  # имя записи с ключом в ``.env`` шлюза; пусто — ключ не нужен
    default_model: str
    context_window: int
    direct: bool = True  # доступен в прямом режиме (OpenAI-совместимый протокол)
    local: bool = False  # локальный сервер — ключа нет по определению
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Сведения для интерфейса и CLI — без секретов (их здесь и нет: только имена записей)."""
        return {
            "id": self.id,
            "title": self.title,
            "base_url": self.base_url,
            "key_env": self.key_env,
            "needs_key": bool(self.key_env) and not self.local,
            "default_model": self.default_model,
            "context_window": self.context_window,
            "direct": self.direct,
            "local": self.local,
            "note": self.note,
        }


PROVIDERS: dict[str, Provider] = {
    "openai": Provider("openai", "OpenAI", "https://api.openai.com", "OPENAI_API_KEY", "gpt-4o", 128_000),
    "deepseek": Provider("deepseek", "DeepSeek", "https://api.deepseek.com", "DEEPSEEK_API_KEY", "deepseek-chat", 128_000),
    "openrouter": Provider("openrouter", "OpenRouter", "https://openrouter.ai/api", "OPENROUTER_API_KEY", "openai/gpt-4o-mini", 128_000, note="Агрегатор: модели OpenAI, Anthropic, Google, DeepSeek и другие одним ключом."),
    "mistral": Provider("mistral", "Mistral", "https://api.mistral.ai", "MISTRAL_API_KEY", "mistral-small-latest", 128_000),
    "groq": Provider("groq", "Groq", "https://api.groq.com/openai", "GROQ_API_KEY", "llama-3.3-70b-versatile", 128_000),
    "ollama": Provider("ollama", "Ollama (локально)", "http://127.0.0.1:11434", "", "qwen2.5:7b", 32_768, local=True, note="Локальный сервер Ollama — ключ не нужен."),
    "lmstudio": Provider("lmstudio", "LM Studio (локально)", "http://127.0.0.1:1234", "", "", 32_768, local=True, note="Локальный сервер LM Studio с включённым OpenAI-совместимым API."),
    "vllm": Provider("vllm", "vLLM (локально)", "http://127.0.0.1:8000", "", "", 32_768, local=True, note="Свой сервер vLLM с OpenAI-совместимым API."),
    "custom": Provider("custom", "Свой OpenAI-совместимый адрес", "", "CUSTOM_API_KEY", "", 128_000, note="Релеи, шлюзы организации, любые серверы с OpenAI-совместимым API; ключ — по желанию."),
    "anthropic": Provider("anthropic", "Anthropic", "", "ANTHROPIC_API_KEY", "claude-sonnet-4-20250514", 200_000, direct=False, note="Только через LiteLLM Proxy или OpenRouter."),
    "google": Provider("google", "Google Gemini", "", "GEMINI_API_KEY", "gemini-2.0-flash", 1_000_000, direct=False, note="Только через LiteLLM Proxy или OpenRouter."),
}


def provider_of(provider_id: str) -> Provider:
    found = PROVIDERS.get(str(provider_id or "").strip().lower())
    if found is None:
        raise ConfigError(f"Неизвестный провайдер «{provider_id}»: {', '.join(PROVIDERS)}", code="gateway.provider")
    return found


def catalog_key(provider_id: str, model: str) -> str:
    """Имя модели в каталоге: ``<провайдер>/<модель>``; уже данный префикс провайдера не удваивается."""
    name = str(model or "").strip()
    if "/" in name:
        head, rest = name.split("/", 1)
        if head == provider_id and rest:
            name = rest
    if not name:
        raise ConfigError("Не задана модель провайдера", code="gateway.model")
    return f"{provider_id}/{name}"


def wire_model(target: str) -> str:
    """Имя модели для запроса провайдеру в прямом режиме: без префикса провайдера."""
    return target.split("/", 1)[1] if "/" in target else target


def normalize_base_url(url: str) -> str:
    """Адрес API без ``/v1`` и без косой черты в конце (клиент дописывает ``/v1/…`` сам); только http и https."""
    value = str(url or "").strip().rstrip("/")
    if value.endswith("/v1"):
        value = value[: -len("/v1")]
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"«{url}» — не адрес API (нужен http:// или https://…)", code="gateway.url")
    return value


def host_of(url: str) -> str:
    """Хост адреса — для сообщений без полного пути (в адресе релея может быть токен)."""
    return urlsplit(str(url or "")).hostname or str(url)


__all__ = ["PROVIDERS", "Provider", "catalog_key", "host_of", "normalize_base_url", "provider_of", "wire_model"]
