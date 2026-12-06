"""Реестр точек решений D1–D10 (FR-CORE-005, ADR-0001).

D1–D6 — точки агентности: их можно отдавать модели и забирать обратно. D7–D9 — точки контроля: всегда за кодом,
настраивается строгость, но не «кому доверить». D10 — точка владельца: границу «код — модель» двигает только человек
по трассам и eval. Привязка решателя в данной области — параметр фреймворка: меняет поведение без правки кода цикла.
Фактический уровень агентности вычисляется из событий решений, а не из заявления (FR-OBS-008).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from chebubryator3000.core.errors import HumanOnly
from chebubryator3000.core.events import Actor

CODE = "code"
MODEL = "model"
HUMAN = "human"
DECIDERS: tuple[str, ...] = (CODE, MODEL, HUMAN)


@dataclass(frozen=True, slots=True)
class DecisionPoint:
    id: str
    key: str
    question: str
    default_decider: str
    group: str  # agency | control | owner
    allowed: tuple[str, ...]  # какие решатели может назначить фреймворк


DECISION_POINTS: tuple[DecisionPoint, ...] = (
    DecisionPoint("D1", "answer", "Что ответить на шаге (текст, класс, число)", MODEL, "agency", (CODE, MODEL)),
    DecisionPoint("D2", "next_step", "Какой шаг следующий", CODE, "agency", (CODE, MODEL)),
    DecisionPoint("D3", "continue_stop", "Продолжать или остановиться; сколько повторов", CODE, "agency", (CODE, MODEL)),
    DecisionPoint("D4", "available_steps", "Какие шаги, инструменты и агенты существуют", CODE, "agency", (CODE, MODEL)),
    DecisionPoint("D5", "decomposition", "Как разбить задачу на подзадачи", MODEL, "agency", (CODE, MODEL, HUMAN)),
    DecisionPoint("D6", "assignment", "Кто выполняет задачу или шаг", CODE, "agency", (CODE, MODEL, HUMAN)),
    DecisionPoint("D7", "verification", "Считать ли результат верным", CODE, "control", (CODE, MODEL, HUMAN)),
    DecisionPoint("D8", "permission", "Разрешить ли действие", CODE, "control", (CODE, HUMAN)),
    DecisionPoint("D9", "context", "Что попадает в контекст; когда уплотнять", CODE, "control", (CODE,)),
    DecisionPoint("D10", "boundary", "Где проходит граница «код — модель»", HUMAN, "owner", (HUMAN,)),
)
POINTS_BY_ID: dict[str, DecisionPoint] = {point.id: point for point in DECISION_POINTS}
POINTS_BY_KEY: dict[str, DecisionPoint] = {point.key: point for point in DECISION_POINTS}

# Фактический уровень агентности по решателям, реально действовавшим в ходе (шкала L0–L5, § 2.3 анализа).
AGENCY_TABLE: dict[str, str] = {
    "L0": "только код: процедура из шагов «код»",
    "L1": "модель отвечает на одном шаге",
    "L2": "процедура из шагов «код» и «модель», путь ведёт код",
    "L3": "L2 + узлы «решение» с решателем «модель»",
    "L4": "шаг «агент»: модель выбирает следующий инструмент в границах стоп-правил",
    "L5": "шаг «агент» с правом порождать шаги: субагенты, код, декомпозиция",
}


class DecisionRegistry:
    def __init__(self, on_change: Callable[[DecisionPoint, str | None, str, Actor], None] | None = None, gate: Callable[..., None] | None = None) -> None:
        self._bindings: dict[tuple[str, str], str] = {}
        self.on_change = on_change  # журнал и аудит: границу двигает только человек (D10)
        self.gate = gate  # проверка сдвига «код → модель»: без отчёта eval точка модели не отдаётся (FR-FW-013)

    @staticmethod
    def point(point: str) -> DecisionPoint:
        found = POINTS_BY_ID.get(point) or POINTS_BY_KEY.get(point)
        if found is None:
            raise ValueError(f"Неизвестная точка решений: {point}")
        return found

    def _toward_model(self, target: DecisionPoint, decider: str, scope: str, report: str | None, source: str) -> None:
        """Сдвиг границы в сторону модели — через проверку основания (eval); возврат к коду и человеку — свободно."""
        if self.gate is not None and decider == MODEL and self.decider(target.id, scope=scope) != MODEL:
            self.gate(target.id, decider, scope, report, source=source)

    def bind(self, point: str, decider: str, *, scope: str = "session", by: Actor | None = None, eval_report: str | None = None) -> DecisionPoint:
        """Назначить решателя в области — только по воле человека (D10). Точки контроля не отдаются модели:
        D8 — код затем человек, D9 — только код. Отдать точку модели можно только с отчётом eval (FR-FW-013)."""
        target = self.point(point)
        if by is None or by.kind not in ("human", "system"):
            raise HumanOnly(f"Решателя точки {target.id} назначает только человек", code="policy.human-only", details={"point": target.id})
        if decider not in DECIDERS:
            raise ValueError(f"Неизвестный решатель: {decider}")
        if decider not in target.allowed:
            reason = "точка контроля всегда за кодом" if target.group == "control" else "это решает только человек"
            raise ValueError(f"Точка {target.id} ({target.key}) не отдаётся решателю «{decider}»: {reason}")
        self._toward_model(target, decider, scope, eval_report, "human")
        self._bindings[(scope, target.id)] = decider
        if self.on_change is not None:
            self.on_change(target, decider, scope, by)
        return target

    def unbind(self, point: str, *, scope: str = "session", by: Actor | None = None) -> None:
        target = self.point(point)
        if by is None or by.kind not in ("human", "system"):
            raise HumanOnly(f"Привязку точки {target.id} снимает только человек", code="policy.human-only", details={"point": target.id})
        self._bindings.pop((scope, target.id), None)
        if self.on_change is not None:
            self.on_change(target, None, scope, by)

    def decider(self, point: str, *, scope: str = "session") -> str:
        target = self.point(point)
        for key in (scope, "system"):
            if (key, target.id) in self._bindings:
                return self._bindings[(key, target.id)]
        return target.default_decider

    def override(self, point: str, decider: str, *, scope: str = "session", source: str = "framework", eval_report: str | None = None) -> None:
        """Привязка от активированного владельцем фреймворка (грань агентности): фреймворк подтверждён человеком при
        активации, но точка уходит модели только с отчётом eval из поля ``agency.eval`` манифеста (FR-FW-013);
        контрольные точки моделью не решаются."""
        target = self.point(point)
        if decider not in target.allowed:
            raise ValueError(f"Точка {target.id} не отдаётся решателю «{decider}»")
        self._toward_model(target, decider, scope, eval_report, source)
        self._bindings[(scope, target.id)] = decider

    def bindings(self) -> dict[str, dict[str, str]]:
        return {point.id: {"key": point.key, "default": point.default_decider, "decider": self.decider(point.id)} for point in DECISION_POINTS}

    def to_dict(self) -> dict[str, Any]:
        rows = []
        for point in DECISION_POINTS:
            decider = self.decider(point.id)
            rows.append({"id": point.id, "key": point.key, "question": point.question, "group": point.group, "default": point.default_decider, "decider": decider, "changed": decider != point.default_decider})
        return {"points": rows, "declared_level": self.declared_level()}

    def declared_level(self) -> str:
        """Заявленный уровень по привязкам: какие точки агентности отданы модели."""
        model = {point.id for point in DECISION_POINTS if point.group == "agency" and self.decider(point.id) == MODEL}
        return agency_level(model)


def agency_level(model_points: set[str], *, single_answer: bool = False) -> str:
    """Уровень L0–L5 по множеству точек, где решала модель.

    L1 (один шаг «модель») и L2 (процедура из шагов «код» и «модель») различаются только числом шагов: если модель
    ответила единственный раз и больше ничего не решала — это L1.
    """
    if model_points & {"D4", "D5"}:
        return "L5"
    if "D2" in model_points:
        return "L4" if "D3" in model_points else "L3"
    if "D1" in model_points:
        return "L1" if single_answer and model_points == {"D1"} else "L2"
    return "L0"


def actual_agency(decisions: list[dict[str, Any]]) -> dict[str, Any]:
    """Фактический уровень хода из событий решений: точка считается отданной модели, если модель решала её вживую."""
    model_points: set[str] = set()
    live_total = 0
    by_point: dict[str, dict[str, int]] = {}
    for decision in decisions:
        point = str(decision.get("point") or "")
        decider = str(decision.get("decider") or "")
        if point not in POINTS_BY_ID:
            continue
        by_point.setdefault(point, {})
        by_point[point][decider] = by_point[point].get(decider, 0) + 1
        if decider == MODEL and decision.get("mode", "live") == "live":
            model_points.add(point)
            live_total += 1
    level = agency_level(model_points, single_answer=live_total == 1)
    return {"level": level, "title": AGENCY_TABLE.get(level, level), "model_points": sorted(model_points), "by_point": by_point}


__all__ = ["AGENCY_TABLE", "CODE", "DECIDERS", "DECISION_POINTS", "HUMAN", "MODEL", "POINTS_BY_ID", "POINTS_BY_KEY", "DecisionPoint", "DecisionRegistry", "actual_agency", "agency_level"]
