"""Каталог моделей (ADR-0026, FR-EXT-011): алиасы, лимиты, цены, особенности tool calling — данные, а не код ядра.

Файл ``~/.chebubryator3000/gateway/models.yaml`` — единый источник для ядра и для конфигурации шлюза:

```yaml
providers:
  openai: {api_key_env: OPENAI_API_KEY}
models:
  openai/gpt-5:
    provider: openai
    family: openai
    context_window: 400000
    max_output: 32000
    pricing: {input: 1.25, output: 10.0, cache_read: 0.125}
    tool_calling: {parallel: true, strict_schema: true}
    chars_per_token: 4.2
aliases:
  standard: {targets: [openai/gpt-5], fallbacks: [strong]}
  embed: {targets: [openai/text-embedding-3-small], dim: 1536}
```
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from chebubryator3000.core.errors import ConfigError
from chebubryator3000.core.gateway.types import Pricing

DEFAULT_ALIASES: tuple[str, ...] = ("fast", "standard", "strong", "reasoner", "embed")

_DEFAULT_SUPPORTS: dict[str, bool] = {"stream": True, "json_schema": False, "tools": True}


@dataclass
class ToolCallingTraits:
    """Особенности tool calling модели: ядро подстраивается данными, а не ветками ``if model == …``."""

    parallel: bool = True
    strict_schema: bool = False  # поддерживает ``response_format: json_schema`` со strict
    needs_examples: bool = False
    preserves_tool_pairs: bool = True


@dataclass
class ModelProfile:
    name: str
    family: str = "generic"
    provider: str = ""
    context_window: int = 128_000
    max_output: int = 8_192
    pricing: Pricing = field(default_factory=Pricing)
    tool_calling: ToolCallingTraits = field(default_factory=ToolCallingTraits)
    base_prompt: str = ""  # статическая часть промпта от каталога модели
    chars_per_token: float = 4.0
    rpm: int = 0  # 0 — без лимита
    strengths: list[str] = field(default_factory=list)
    supports: dict[str, bool] = field(default_factory=lambda: dict(_DEFAULT_SUPPORTS))

    @property
    def window(self) -> int:
        return max(1024, int(self.context_window))

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "family": self.family,
            "context_window": self.context_window,
            "max_output": self.max_output,
            "pricing": dataclasses.asdict(self.pricing),
            "tool_calling": dataclasses.asdict(self.tool_calling),
            "base_prompt": self.base_prompt,
            "chars_per_token": self.chars_per_token,
            "rpm": self.rpm,
            "strengths": list(self.strengths),
            "supports": dict(self.supports),
        }


@dataclass
class AliasSpec:
    name: str
    targets: list[str] = field(default_factory=list)  # модели или вложенные алиасы
    fallbacks: list[str] = field(default_factory=list)  # резервные алиасы при отказе (FR-LLM-003)
    dim: int | None = None  # размерность эмбеддингов
    pinned: bool = False  # цель выбрана владельцем явно — за диалоговой моделью не следует


_PROFILE_FIELDS = {f.name for f in dataclasses.fields(ModelProfile)} - {"name"}


class ModelCatalog:
    """Алиас → профиль модели. Ядро и фреймворки знают только алиасы (``fast``, ``standard``, ``strong``, ``reasoner``, ``embed``)."""

    def __init__(
        self,
        models: dict[str, ModelProfile] | None = None,
        aliases: dict[str, AliasSpec] | None = None,
        providers: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.models: dict[str, ModelProfile] = dict(models or {})
        self.aliases: dict[str, AliasSpec] = {name: AliasSpec(name, [name]) for name in DEFAULT_ALIASES}
        for name, spec in (aliases or {}).items():
            self.aliases[name] = spec
        self.providers: dict[str, dict[str, Any]] = dict(providers or {})

    # --- загрузка -------------------------------------------------------------------------------------------
    @classmethod
    def load(cls, path: Path) -> ModelCatalog:
        """Прочитать каталог; отсутствие файла — значения по умолчанию (алиасы сами на себя)."""
        if not path.exists():
            return cls()
        try:
            data = yaml.safe_load(path.read_text("utf-8")) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"Каталог моделей не разбирается ({path}): {exc}") from exc
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ModelCatalog:
        models: dict[str, ModelProfile] = {}
        for name, raw in (data.get("models") or {}).items():
            raw = dict(raw or {})
            traits = ToolCallingTraits(**(raw.pop("tool_calling", None) or {}))
            supports = dict(_DEFAULT_SUPPORTS)
            supports["json_schema"] = traits.strict_schema
            supports.update(raw.pop("supports", None) or {})
            unknown = set(raw) - _PROFILE_FIELDS
            if unknown:
                raise ConfigError(f"Каталог моделей: неизвестные поля у «{name}»: {sorted(unknown)}")
            models[name] = ModelProfile(
                name=name,
                pricing=Pricing(**(raw.pop("pricing", None) or {})),
                tool_calling=traits,
                supports=supports,
                **raw,
            )
        aliases: dict[str, AliasSpec] = {}
        for name, raw in (data.get("aliases") or {}).items():
            if isinstance(raw, str):
                raw = {"targets": [raw]}
            aliases[name] = AliasSpec(
                name=name,
                targets=list(raw.get("targets") or []),
                fallbacks=list(raw.get("fallbacks") or []),
                dim=raw.get("dim"),
                pinned=bool(raw.get("pinned")),
            )
        return cls(models, aliases, data.get("providers") or {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "providers": self.providers,
            "models": {name: p.to_dict() for name, p in sorted(self.models.items())},
            "aliases": {
                name: {"targets": s.targets, "fallbacks": s.fallbacks, **({"dim": s.dim} if s.dim else {}), **({"pinned": True} if s.pinned else {})}
                for name, s in sorted(self.aliases.items())
            },
        }

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(self.to_dict(), allow_unicode=True, sort_keys=False), encoding="utf-8")

    # --- запросы --------------------------------------------------------------------------------------------
    def spec(self, alias: str) -> AliasSpec:
        return self.aliases.get(alias) or AliasSpec(alias, [alias])

    def targets(self, alias: str, _seen: tuple[str, ...] = ()) -> list[str]:
        """Развёрнутый список моделей алиаса (алиас может указывать на алиасы)."""
        out: list[str] = []
        for target in self.spec(alias).targets or [alias]:
            if target in self.aliases and target not in _seen and target != alias:
                out.extend(self.targets(target, _seen + (alias,)))
            else:
                out.append(target)
        return out

    def fallbacks(self, alias: str) -> list[str]:
        return [a for a in self.spec(alias).fallbacks if a != alias]

    def profile(self, alias_or_model: str) -> ModelProfile:
        """Профиль по имени модели или (если имени в каталоге нет) по первому target'у алиаса; иначе — нейтральный профиль."""
        if alias_or_model in self.models:
            return self.models[alias_or_model]
        for target in self.targets(alias_or_model):
            if target in self.models:
                return self.models[target]
        return ModelProfile(name=alias_or_model)

    def pricing(self, alias_or_model: str) -> Pricing | None:
        """Цены, если модель известна каталогу; ``None`` — стоимость неизвестна."""
        profile = self.profile(alias_or_model)
        return profile.pricing if profile.name in self.models else None

    def embed_dim(self, alias: str = "embed") -> int | None:
        return self.spec(alias).dim

    def configured(self, alias: str = "standard") -> bool:
        """Алиас настроен владельцем (есть профиль хотя бы у одной целевой модели)."""
        return any(t in self.models for t in self.targets(alias))
