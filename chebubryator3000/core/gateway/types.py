"""Типы протокола ядра ↔ шлюза: OpenAI-совместимый (chat completions + tools, streaming; embeddings) (ADR-0012)."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any

from chebubryator3000.core.jsonutil import to_jsonable


class Purpose:
    """Назначение вызова — ось учёта и бюджета (FR-LLM-002)."""

    GENERATION = "generation"
    SUMMARIZATION = "summarization"
    EMBEDDING = "embedding"
    JUDGE = "judge"

    ALL = (GENERATION, SUMMARIZATION, EMBEDDING, JUDGE)


@dataclass(slots=True)
class CallMeta:
    """Метаданные каждого вызова модели: владелец, проект, задача, ход, шаг, роль, интерфейс, назначение."""

    owner_id: str | None = None
    project_id: str | None = None
    task_id: str | None = None
    run_id: str | None = None
    step: str | None = None
    role: str | None = None
    interface: str | None = None
    purpose: str = Purpose.GENERATION
    trace_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {f.name: to_jsonable(v) for f in dataclasses.fields(self) if (v := getattr(self, f.name)) is not None}

    def to_headers(self) -> dict[str, str]:
        """Заголовки ``x-chebubryator3000-*`` — по ним лог шлюза связывается с задачей и ходом (FR-LLM-002, FR-LLM-006)."""
        return {f"x-chebubryator3000-{k.replace('_', '-')}": str(v) for k, v in self.to_dict().items()}

    def to_metadata(self) -> dict[str, Any]:
        return self.to_dict()


@dataclass(slots=True)
class ToolSpec:
    """Схема инструмента в запросе (FR-CORE-002, FR-CORE-006)."""

    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    strict: bool = False

    def to_openai(self) -> dict[str, Any]:
        function: dict[str, Any] = {"name": self.name, "description": self.description, "parameters": self.parameters}
        if self.strict:
            function["strict"] = True
        return {"type": "function", "function": function}

    def fingerprint(self) -> str:
        """Детерминированный отпечаток для проверки стабильности префикса запроса (FR-CTX-009)."""
        from chebubryator3000.core.jsonutil import canonical_json

        return canonical_json(self.to_openai())


@dataclass(slots=True)
class FunctionCall:
    """Один ``tool_calls[i]`` из ответа модели."""

    id: str
    name: str
    arguments: str  # JSON-строка как в протоколе

    def parsed(self) -> Any:
        import json

        if not self.arguments or not self.arguments.strip():
            return {}
        return json.loads(self.arguments)

    def to_openai(self) -> dict[str, Any]:
        return {"id": self.id, "type": "function", "function": {"name": self.name, "arguments": self.arguments}}


@dataclass(slots=True)
class Pricing:
    """Цены за 1 млн токенов (в условных единицах каталога)."""

    input: float = 0.0
    output: float = 0.0
    cache_read: float | None = None  # None → как input
    cache_write: float | None = None

    def cost(self, usage: Usage) -> float:
        uncached = max(0, usage.input_tokens - usage.cache_read)
        total = uncached * self.input + usage.output_tokens * self.output
        total += usage.cache_read * (self.input if self.cache_read is None else self.cache_read)
        total += usage.cache_write * (self.input if self.cache_write is None else self.cache_write)
        return total / 1_000_000


@dataclass(slots=True)
class Usage:
    """Расход одного вызова: вход, выход, кэш-чтение, кэш-запись, reasoning (FR-LLM-004)."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0
    cost: float = 0.0
    cost_known: bool = True
    latency_ms: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read=self.cache_read + other.cache_read,
            cache_write=self.cache_write + other.cache_write,
            reasoning=self.reasoning + other.reasoning,
            cost=self.cost + other.cost,
            cost_known=self.cost_known and other.cost_known,
            latency_ms=self.latency_ms + other.latency_ms,
        )

    @classmethod
    def zero(cls) -> Usage:
        return cls()

    @classmethod
    def from_openai(cls, data: dict[str, Any] | None, pricing: Pricing | None = None) -> Usage:
        """Разбор ``usage`` из ответа (в том числе полей LiteLLM/Anthropic про кэш)."""
        data = data or {}
        details = data.get("prompt_tokens_details") or {}
        out_details = data.get("completion_tokens_details") or {}
        usage = cls(
            input_tokens=int(data.get("prompt_tokens") or 0),
            output_tokens=int(data.get("completion_tokens") or 0),
            cache_read=int(details.get("cached_tokens") or data.get("cache_read_input_tokens") or 0),
            cache_write=int(data.get("cache_creation_input_tokens") or 0),
            reasoning=int(out_details.get("reasoning_tokens") or 0),
        )
        if data.get("cost") is not None:
            usage.cost = float(data["cost"])
        elif pricing is not None:
            usage.cost = pricing.cost(usage)
        else:
            usage.cost = 0.0
            usage.cost_known = False
        return usage

    def to_dict(self) -> dict[str, Any]:
        return {f.name: to_jsonable(getattr(self, f.name)) for f in dataclasses.fields(self)}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Usage:
        data = data or {}
        return cls(**{f.name: data[f.name] for f in dataclasses.fields(cls) if f.name in data})


@dataclass(slots=True)
class ChatResult:
    """Ответ модели на один вызов: текст, вызовы инструментов, причина завершения, расход."""

    content: str = ""
    tool_calls: list[FunctionCall] = field(default_factory=list)
    finish_reason: str | None = None
    usage: Usage = field(default_factory=Usage)
    model: str = ""
    reasoning: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def assistant_message(self) -> dict[str, Any]:
        """Сообщение ассистента для истории — в том виде, в каком его вернёт протокол ( FR-CTX-009: append-only)."""
        message: dict[str, Any] = {"role": "assistant", "content": self.content or None}
        if self.tool_calls:
            message["tool_calls"] = [tc.to_openai() for tc in self.tool_calls]
        return message
