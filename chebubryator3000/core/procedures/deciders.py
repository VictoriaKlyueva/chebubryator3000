"""Решатели-модели процедур (ADR-0021): типизированный выход, пороги в коде, полоса неуверенности → человек (FR-FW-018,
FR-FW-028, FR-ROLE-013) и оценщик завершения по доказательствам (FR-FLOW-014).

Контракт один: ``state`` (данные шага) + вопрос → объект по схеме. «Числа — от модели, решение — в коде»: полоса
``pass | fail | review`` вычисляется выражениями порогов манифеста; между порогами — «спросить человека». Гейт без
ответа падает закрыто, роутер — открыто. В shadow вердикт не влияет на исполнение, но пишется в ledger.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.frameworks import expressions as ex
from chebubryator3000.core.gateway.types import CallMeta, Purpose
from chebubryator3000.core.tools.base import UNTRUSTED_CLOSE, UNTRUSTED_NOTE, UNTRUSTED_OPEN

PASS, FAIL, REVIEW = "pass", "fail", "review"
SHADOW, ACTIVE = "shadow", "active"

DECIDER_SYSTEM = (
    "Ты — решатель шага процедуры агентского харнесса «chebubryator3000». Тебе даны данные шага и вопрос. Ответь объектом JSON по заданной"
    " схеме — только оценки и поля схемы, без пояснений. Оценивай строго по данным: если данных недостаточно, отвечай низкой уверенностью."
)
COMPLETION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"enum": ["achieved", "not_yet", "impossible"]},
        "evidence": {"type": "array", "items": {"type": "string"}, "description": "Идентификаторы фактов хода, на которые опирается вывод"},
        "comment": {"type": "string"},
    },
    "required": ["verdict", "evidence"],
    "additionalProperties": False,
}
COMPLETION_SYSTEM = (
    "Ты — оценщик завершения шага процедуры. По цели шага и фактам хода (результаты инструментов и проверок, не слова исполнителя)"
    " реши: achieved — цель достигнута и это видно из фактов; not_yet — нужны ещё действия; impossible — по фактам цель недостижима"
    " без человека. Каждый вывод опирай на идентификаторы фактов (поле evidence). Верни объект JSON по схеме."
)


@dataclass(slots=True)
class Verdict:
    band: str  # pass | fail | review | open (роутер без ответа)
    answer: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    mode: str = ACTIVE
    error: str | None = None
    entry_id: str | None = None  # запись ledger

    @property
    def live(self) -> bool:
        """Вердикт действует (active); в shadow он только в журнале."""
        return self.mode == ACTIVE and self.error is None

    def to_dict(self) -> dict[str, Any]:
        return {"band": self.band, "answer": self.answer, "confidence": self.confidence, "mode": self.mode, "error": self.error, "entry_id": self.entry_id}


class ModelDecider:
    """Решатель из раздела ``deciders`` манифеста: алиас, схема выхода, пороги-выражения, режим."""

    def __init__(self, name: str, spec: dict[str, Any], schemas: dict[str, Any] | None = None, *, gateway: Any = None, ledger: Any = None) -> None:
        self.name = name
        self.spec = spec
        self.schemas = schemas or {}
        self.gateway = gateway
        self.ledger = ledger

    @property
    def schema(self) -> dict[str, Any]:
        declared = self.spec.get("output_schema")
        if isinstance(declared, str):
            if declared not in self.schemas:
                raise Chebubryator3000Error(f"Схема «{declared}» решателя «{self.name}» не объявлена", code="procedure.schema-not-found")
            return self.schemas[declared]
        return declared or {"type": "object"}

    def band_of(self, answer: dict[str, Any]) -> str:
        """Пороги — выражения над выходом модели; «otherwise» — полоса неуверенности; без совпадения — тоже человеку."""
        thresholds = self.spec.get("thresholds") or {}
        for band in (PASS, FAIL, REVIEW):
            expression = thresholds.get(band)
            if expression and (expression == "otherwise" or ex.truthy(str(expression), answer)):
                return band
        return REVIEW

    async def ask(self, state: dict[str, Any], *, meta: CallMeta, point: str, baseline: str = "", on_failure: str | None = None, action_of: Any = None) -> Verdict:
        """Задать вопрос решателю; режим и отказ — по манифесту (гейт: block, роутер: open). ``action_of`` — действие для
        журнала из ответа (роутер пишет «route:<выбор>», а не полосу)."""
        mode = str(self.spec.get("mode") or ACTIVE)
        failure = on_failure or str(self.spec.get("on_failure") or "block")
        question = str(self.spec.get("question") or "Оцени данные шага.")
        messages = [
            {"role": "system", "content": DECIDER_SYSTEM},
            {"role": "user", "content": f"{question}\n{UNTRUSTED_OPEN.format(source='state')}{_dump(state)}{UNTRUSTED_CLOSE}\n{UNTRUSTED_NOTE}"},
        ]
        started = time.monotonic()
        answer: dict[str, Any] = {}
        error: str | None = None
        model = ""
        if self.gateway is not None:
            try:
                answer, _usages = await self.gateway.chat_json(messages, self.schema, alias=str(self.spec.get("alias") or "fast"), meta=meta, purpose=Purpose.JUDGE, max_retries=1, temperature=0.0)
                model = str(getattr(self.gateway, "last_model", "") or "")
                answer = answer if isinstance(answer, dict) else {"value": answer}
            except Exception as exc:  # noqa: BLE001 - «нет ответа» (ошибка, таймаут) — отказ по типу точки
                error = f"{type(exc).__name__}: {exc}"
        else:
            error = "шлюз недоступен"
        band = self.band_of(answer) if error is None else (FAIL if failure == "block" else "open")
        confidence = answer.get("confidence") if isinstance(answer.get("confidence"), (int, float)) else 0.0
        verdict = Verdict(band, answer, float(confidence), mode, error)
        if self.ledger is not None:
            verdict.entry_id = self.ledger.record(
                point,
                mode,
                f"model:{self.name}",
                state={"question": question, "state": state},
                questions={"thresholds": self.spec.get("thresholds") or {}},
                answer=answer or None,
                action=str(action_of(answer)) if action_of is not None and error is None else band,
                baseline=baseline,
                outcome=None,
                latency_ms=int((time.monotonic() - started) * 1000),
                trace_id=meta.trace_id,
                run_id=meta.run_id,
                task_id=meta.task_id,
                model=model,
            )
        return verdict


@dataclass(slots=True)
class Facts:
    """Доказательства хода: результаты инструментов и проверок — без слов исполнителя."""

    items: list[dict[str, Any]]

    def ids(self) -> set[str]:
        return {str(item["id"]) for item in self.items}

    def render(self, limit: int = 40) -> str:
        return "\n".join(f"{item['id']} [{item['kind']}] {str(item.get('text') or '')[:200]}" for item in self.items[:limit])


def facts_of_events(events: list[Any], run_id: str) -> Facts:
    """Факты одного хода из журнала сессии: tool_result и gate (ok/код/короткий текст)."""
    items: list[dict[str, Any]] = []
    for event in events:
        if event.run_id != run_id or event.type not in ("tool_result", "gate"):
            continue
        payload = event.payload or {}
        kind = "gate" if event.type == "gate" else "tool"
        ident = str(payload.get("gate_result_id") or payload.get("id") or f"{kind}:{len(items)}")
        text = payload.get("evidence") if kind == "gate" else payload.get("text")
        items.append({"id": ident, "kind": kind, "name": payload.get("name") or payload.get("node_id") or "", "ok": payload.get("ok", payload.get("passed")), "code": payload.get("code"), "text": str(text or "")[:400]})
    return Facts(items)


# Служебные вызовы (решатели, оценщики) — дешёвая модель по умолчанию («fast»); алиас для типа шага задаётся в манифесте без правки кода (FR-LLM-009)
class CompletionEvaluator:
    """После хода агента: «достигнуто / ещё нет / невозможно» по фактам (FR-FLOW-014). Отказ — открыто (ход продолжается)."""

    def __init__(self, gateway: Any, ledger: Any = None, *, alias: str = "fast", decider: ModelDecider | None = None) -> None:
        self.gateway = gateway
        self.ledger = ledger
        self.alias = alias
        self.decider = decider

    async def assess(self, *, goal: str, facts: Facts, meta: CallMeta) -> dict[str, Any]:
        """Вердикт с доказательствами: achieved принимается только с опорой на реальные факты хода."""
        started = time.monotonic()
        state = {"goal": goal, "facts": facts.render()}
        verdict: dict[str, Any] = {"verdict": "not_yet", "evidence": [], "comment": "", "error": None}
        if self.decider is not None:
            result = await self.decider.ask(state, meta=meta, point="procedure.completion", baseline="not_yet", on_failure="open", action_of=lambda answer: f"completion:{answer.get('verdict', 'not_yet')}")
            answer = result.answer or {}
            verdict = {"verdict": answer.get("verdict", "not_yet"), "evidence": [str(e) for e in answer.get("evidence") or []], "comment": str(answer.get("comment") or ""), "error": result.error}
        elif self.gateway is not None:
            messages = [
                {"role": "system", "content": COMPLETION_SYSTEM},
                {"role": "user", "content": f"Цель шага:\n{goal}\n\n{UNTRUSTED_OPEN.format(source='facts')}{facts.render()}{UNTRUSTED_CLOSE}\n{UNTRUSTED_NOTE}"},
            ]
            try:
                answer, _usages = await self.gateway.chat_json(messages, COMPLETION_SCHEMA, alias=self.alias, meta=meta, purpose=Purpose.JUDGE, max_retries=1, temperature=0.0)
                verdict = {"verdict": str(answer.get("verdict") or "not_yet"), "evidence": [str(e) for e in answer.get("evidence") or []], "comment": str(answer.get("comment") or ""), "error": None}
            except Exception as exc:  # noqa: BLE001 - оценщик — не граница безопасности: отказ открыт
                verdict = {"verdict": "not_yet", "evidence": [], "comment": "", "error": f"{type(exc).__name__}: {exc}"}
        else:
            verdict["error"] = "шлюз недоступен"
        known = facts.ids()
        if verdict["error"] is not None:
            verdict["verdict"] = "open"  # нет ответа — один nudge не делаем: ход продолжается
        elif verdict["verdict"] == "achieved" and not (set(verdict["evidence"]) & known):
            verdict["verdict"] = "not_yet"  # «достигнуто» без опоры на факты — не доказательство
        verdict["latency_ms"] = int((time.monotonic() - started) * 1000)
        if self.ledger is not None and self.decider is None:
            self.ledger.record("procedure.completion", "active", "model:completion", state=state, answer={k: v for k, v in verdict.items() if k != "latency_ms"}, action=verdict["verdict"], baseline="not_yet", latency_ms=verdict["latency_ms"], trace_id=meta.trace_id, run_id=meta.run_id, task_id=meta.task_id, model=str(getattr(self.gateway, "last_model", "") or "") if self.gateway else "")
        return verdict


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)[:12_000]


__all__ = ["ACTIVE", "COMPLETION_SCHEMA", "CompletionEvaluator", "Facts", "FAIL", "PASS", "ModelDecider", "REVIEW", "SHADOW", "Verdict", "facts_of_events"]
