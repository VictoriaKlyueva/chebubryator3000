"""Реестр инструментов: имя, описание, схема, класс риска, требование песочницы (FR-CORE-006).

Инструмент без класса риска не попадает в схему запроса. Схемы выдаются в детерминированном порядке (FR-CTX-009).
При десятках инструментов включается отложенная загрузка схем — tool search (FR-CORE-016, FR-EXT-007).

Новый инструмент — ``register`` с классом риска и схемой: цикл подхватывает его без правок (NFR-010).
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from itertools import count
from pathlib import Path
from typing import Any

import jsonschema

from chebubryator3000.core.errors import Chebubryator3000Error, ToolError
from chebubryator3000.core.gateway.types import ToolSpec
from chebubryator3000.core.policy.model import PolicyRequest
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.tools.base import CallAspects, Tool, ToolContext, ToolResult, sanitize_untrusted, wrap_untrusted

log = get_logger("tools.registry")

RISK_CLASSES: frozenset[str] = frozenset(str(c) for c in RiskClass)

# Инструменты, чьи схемы остаются в запросе даже при включённом tool search.
CORE_TOOLS: frozenset[str] = frozenset(
    {
        "fs_read",
        "fs_write",
        "fs_edit",
        "fs_tree",
        "glob",
        "grep",
        "shell",
        "ask_user",
        "plan",
        "skill",
        "tool_search",
    }
)


class ToolRegistry:
    def __init__(self, *, max_output_chars: int = 30_000, artifacts_dir: Path | None = None, preview_chars: int = 1_500) -> None:
        self._tools: dict[str, Tool] = {}
        self.max_output_chars = max_output_chars
        self.artifacts_dir = artifacts_dir
        self.preview_chars = preview_chars
        self.defer_threshold: int | None = None
        self.withheld: set[str] = set()  # не предлагать и не находить поиском в этом запросе (например, вне режима декомпозиции)
        self._counter = count(1)

    # --- регистрация ---------------------------------------------------------------------------------------------
    def register(self, tool: Tool, *, replace: bool = True) -> Tool:
        if not tool.name:
            raise ValueError("Инструмент без имени")
        if not tool.description:
            raise ValueError(f"Инструмент {tool.name} без описания")
        if tool.name in self._tools and not replace:
            raise ValueError(f"Инструмент {tool.name} уже зарегистрирован")
        self._tools[tool.name] = tool
        return tool

    def unregister(self, name: str) -> None:
        self._tools.pop(name, None)

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def list(self) -> list[Tool]:
        return [self._tools[n] for n in self.names()]

    def __len__(self) -> int:
        return len(self._tools)

    # --- схемы для запроса ----------------------------------------------------------------------------------------
    def schemas(self, *, active: set[str] | None = None, include_deferred: bool = False) -> list[ToolSpec]:
        """Схемы инструментов в детерминированном порядке (по имени). При tool search — ядро + активированные."""
        active = active or set()
        use_search = include_search(self)
        specs: list[ToolSpec] = []
        for name in self.names():
            tool = self._tools[name]
            if tool.risk_class not in RISK_CLASSES:
                continue  # инструмент без класса риска не попадает в схему запроса (FR-CORE-006)
            if use_search and not include_deferred and name not in CORE_TOOLS and name not in active:
                continue  # отложенная схема: инструмент найдут через tool_search
            specs.append(tool.spec())
        return specs

    def is_deferred(self, name: str, active: set[str] | None = None) -> bool:
        return include_search(self) and name not in CORE_TOOLS and name not in (active or set())

    def search(self, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
        """Поиск инструментов по имени и описанию ((tool_search): ранжирование по совпадениям слов; изъятые инструменты не находятся."""
        tokens = [t.lower() for t in re.findall(r"\w+", query) if len(t) > 1]
        scored: list[tuple[int, str]] = []
        for name, tool in self._tools.items():
            if name in self.withheld:
                continue
            haystack = f"{name} {tool.description}".lower()
            score = sum(3 if t in name.lower() else 1 for t in tokens if t in haystack)
            if score:
                scored.append((-score, name))
        ranked = [name for _, name in sorted(scored)][:limit]
        return [{"name": n, "description": self._tools[n].description[:300], "parameters": self._tools[n].parameters} for n in ranked]

    # --- исполнение -----------------------------------------------------------------------------------------------
    async def execute(self, name: str, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """Исполнить инструмент: проверка схемы, таймаут, лимит вывода, маркировка недоверенного, единый контракт."""
        tool = self.get(name)
        if tool is None:
            return ToolResult.failure(
                f"Инструмент «{name}» не зарегистрирован",
                next_step="Найдите инструмент через tool_search или используйте: " + ", ".join(self.names()[:12]),
                code="tool.unknown",
            )
        if tool.human_only and ctx.actor.kind != "human":
            return ToolResult.failure(f"«{name}» — возможность, доступная только человеку", code="policy.human-only")
        problems = self.validate(tool, args)
        if problems:
            return ToolResult.failure(
                "Аргументы не прошли схему: " + "; ".join(problems),
                next_step="Исправьте аргументы по схеме инструмента",
                code="tool.invalid-args",
            )
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(tool.execute(args, ctx), timeout=max(1.0, tool.timeout_s))
        except asyncio.TimeoutError:
            if ctx.signal is not None:
                ctx.signal.set()
            return ToolResult.failure(
                f"Превышено время исполнения ({tool.timeout_s:.0f} с)",
                next_step="Уменьшите объём работы, увеличьте timeout или запустите команду в фоне",
                code="tool.timeout",
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        except ToolError as exc:
            result = ToolResult.failure(str(exc), next_step=exc.details.get("next_step"), code=exc.details.get("code", exc.code), duration_ms=_ms(started))
        except Chebubryator3000Error as exc:
            result = ToolResult.failure(str(exc), next_step=exc.details.get("next_step"), code=exc.code, duration_ms=_ms(started))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - ошибка инструмента возвращается модели, а не роняет ход
            log.exception("Инструмент упал", tool=name)
            result = ToolResult.failure(f"Внутренняя ошибка инструмента: {type(exc).__name__}: {exc}", code="tool.internal", duration_ms=_ms(started))
        if not result.duration_ms:
            result.duration_ms = _ms(started)
        self._limit_output(result, name, ctx)
        if tool.untrusted_output and result.ok:
            result.output = wrap_untrusted(sanitize_untrusted(result.text), tool.untrusted_source)
        return result

    def validate(self, tool: Tool, args: dict[str, Any]) -> list[str]:
        """Проверка аргументов по JSON Schema; сообщения — с путём к полю."""
        try:
            validator = jsonschema.Draft202012Validator(tool.parameters or {"type": "object"})
        except jsonschema.SchemaError as exc:
            return [f"схема инструмента некорректна: {exc.message}"]
        errors = sorted(validator.iter_errors(args), key=lambda e: list(e.absolute_path))
        return [f"{'.'.join(str(p) for p in e.absolute_path) or '(корень)'}: {e.message}" for e in errors[:5]]

    def aspects(self, name: str, args: dict[str, Any], ctx: ToolContext) -> CallAspects:
        tool = self.get(name)
        if tool is None:
            return CallAspects()
        try:
            aspects = tool.aspects(args, ctx)
        except ToolError:
            aspects = CallAspects(paths=[str(args.get("path") or "")])  # путь вне корней: политика увидит его и откажет
        aspects.effect = aspects.effect or tool.effect
        aspects.risk_level = aspects.risk_level if aspects.risk_level is not None else tool.risk_level
        return aspects

    def policy_request(self, name: str, args: dict[str, Any], ctx: ToolContext) -> PolicyRequest:
        """Запрос к политике для вызова инструмента: метаданные реестра + аспекты вызова."""
        tool = self.get(name)
        if tool is None:
            return PolicyRequest(name, args, CallAspects(effect=Effect.MODIFY, risk_level=RiskLevel.UNKNOWN), risk_class=RiskClass.EXECUTE, sandbox_required=True)
        return PolicyRequest(
            tool=name,
            args=args,
            aspects=self.aspects(name, args, ctx),
            risk_class=str(tool.risk_class),
            sandbox_required=tool.sandbox_required,
            actor_kind=ctx.actor.kind,
            step=ctx.step,
            host=tool.host,
            human_only=tool.human_only,
            matcher=tool.matcher(args),
        )

    # --- лимиты вывода --------------------------------------------------------------------------------------------
    def _limit_output(self, result: ToolResult, name: str, ctx: ToolContext) -> None:
        text = result.text
        if len(text) <= self.max_output_chars:
            return
        full_path = self.save_output(text, name, ctx)
        head = self.preview_chars
        tail = self.preview_chars // 2
        preview = text[:head] + f"\n… [полный вывод сохранён: {full_path}] …\n" + text[-tail:]
        result.output = preview
        result.truncated = True
        result.full_output_path = str(full_path)

    def save_output(self, text: str, name: str, ctx: ToolContext, *, suffix: str = ".txt") -> Path | None:
        """Полный вывод — в файл артефактов хода; событие хранит ссылку (ADR-0003)."""
        if self.artifacts_dir is None:
            return None
        directory = self.artifacts_dir / (ctx.run_id or "manual")
        directory.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r"[^\w.-]+", "_", name)[:60]
        path = directory / f"{next(self._counter):04d}_{safe_name}{suffix}"
        path.write_text(text, encoding="utf-8")
        return path

    def save_json(self, data: Any, name: str, ctx: ToolContext) -> Path | None:
        return self.save_output(json.dumps(data, ensure_ascii=False, indent=1, default=str), name, ctx, suffix=".json")


def include_search(registry: ToolRegistry) -> bool:
    """Tool search включается, когда инструментов больше порога (иначе все схемы в запросе)."""
    return registry.defer_threshold is not None and len(registry) > registry.defer_threshold


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
