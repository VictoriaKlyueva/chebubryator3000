"""Eval-стенд (FR-OBS-009, FR-OBS-011): прогон набора задач через обычный цикл агента и отчёт с интервалами.

Каждая попытка — новая рабочая область с окружением задачи и новая сессия без человека: рераны не зависят друг от
друга через контекст, а запрос подтверждения равнозначен отказу. Проверки детерминированные — файлы, команды, статус
задачи. Отчёт фиксирует «модель + харнесс + фреймворк + версия набора» и хранится в журнале eval; конфигурации
сравниваются по задачам парами. Сдвиг границы «код → модель» (FR-FW-013) требует отчёт со сравнением, в котором
падение качества не подтвердилось.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import chebubryator3000
from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.decisions.registry import MODEL
from chebubryator3000.core.errors import Chebubryator3000Error, NotFound
from chebubryator3000.core.events import Actor
from chebubryator3000.core.evals.dataset import DEFAULT_RERUNS, Case, Dataset, draft_cases
from chebubryator3000.core.evals.stats import VERDICT_TITLES, mean_ci, pass_at_k, pass_at_k_adjusted, retry_rate, verdict, wilson
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.timeutil import iso, local_iso, now

log = get_logger("evals")

MIN_RERUNS = 3
COMMAND_TIMEOUT_S = 300.0
ANSWER_LIMIT = 400
PROMPTS = ("human", "user")
WRITES = ("fs_write", "fs_edit", "fs_patch")


class EvalError(Chebubryator3000Error):
    """Набор не запускается или отчёты несопоставимы."""

    code = "eval.error"


class BoundaryShiftDenied(Chebubryator3000Error):
    """Точка решений не отдаётся модели: нет отчёта eval или он подтвердил падение качества (FR-FW-013)."""

    code = "boundary.denied"


@dataclass(slots=True)
class Variant:
    """Конфигурация прогона: алиас модели, профиль агента и фреймворки, ставимые на сессию попытки."""

    name: str
    model: str = ""
    profile: str = ""
    frameworks: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Variant:
        if not isinstance(data, dict) or not str(data.get("name") or ""):
            raise EvalError("У конфигурации eval нужно имя (name)", code="eval.variant")
        return cls(str(data["name"]), str(data.get("model") or ""), str(data.get("profile") or ""), [dict(item) for item in data.get("frameworks") or [] if isinstance(item, dict)])

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "model": self.model, "profile": self.profile, "frameworks": list(self.frameworks)}


@dataclass(slots=True)
class CheckResult:
    name: str
    ok: bool
    detail: str = ""


@dataclass(slots=True)
class Attempt:
    passed: bool
    checks: list[CheckResult]
    tokens: int
    cost: float
    seconds: float
    status: str
    answer: str
    session_id: str
    run_id: str
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "checks": [{"name": check.name, "ok": check.ok, "detail": check.detail} for check in self.checks], "tokens": self.tokens, "cost": self.cost, "seconds": round(self.seconds, 3), "status": self.status, "answer": self.answer, "session_id": self.session_id, "run_id": self.run_id, "error": self.error}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Attempt:
        return cls(bool(data.get("passed")), [CheckResult(str(item.get("name")), bool(item.get("ok")), str(item.get("detail") or "")) for item in data.get("checks") or []], int(data.get("tokens") or 0), float(data.get("cost") or 0.0), float(data.get("seconds") or 0.0), str(data.get("status") or ""), str(data.get("answer") or ""), str(data.get("session_id") or ""), str(data.get("run_id") or ""), str(data.get("error") or ""))


@dataclass(slots=True)
class EvalReport:
    id: str
    dataset: str
    dataset_hash: str
    created_at: float
    reruns: int
    variants: list[Variant]
    results: dict[str, dict[str, list[Attempt]]]
    summary: dict[str, dict[str, Any]]
    comparison: dict[str, Any] | None
    fingerprint: dict[str, Any]
    kind: str = "run"  # run | comparison
    exhausted: bool = False
    notes: str = ""

    def to_dict(self, *, with_results: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {"id": self.id, "kind": self.kind, "dataset": self.dataset, "dataset_hash": self.dataset_hash, "created_at": self.created_at, "created": local_iso(self.created_at), "reruns": self.reruns, "variants": [variant.to_dict() for variant in self.variants], "summary": self.summary, "comparison": self.comparison, "fingerprint": self.fingerprint, "exhausted": self.exhausted, "notes": self.notes}
        if with_results:
            data["results"] = {name: {case: [attempt.to_dict() for attempt in attempts] for case, attempts in cases.items()} for name, cases in self.results.items()}
        return data


Progress = Callable[[str, str, int, bool], None]


def _rate(row: Sequence[Attempt]) -> float:
    return sum(1 for attempt in row if attempt.passed) / len(row) if row else 0.0


def _share(value: float | None) -> str:
    return "—" if value is None else f"{100 * value:.1f} %"


def _money(value: float | None) -> str:
    return "—" if value is None else f"{value:.4f}"


def _mean(values: Sequence[float]) -> float | None:
    values = [value for value in values if value is not None]
    return round(sum(values) / len(values), 4) if values else None


def summarize(cases: Sequence[Case], attempts: dict[str, list[Attempt]], reruns: int) -> dict[str, Any]:
    """Метрики конфигурации: доля решённых с интервалом, pass@k наивный и с поправкой, цена и время."""
    rows = [(case, attempts.get(case.id) or []) for case in cases]
    every = [attempt for _, row in rows for attempt in row]
    total, solved = len(every), sum(1 for attempt in every if attempt.passed)
    low, high = wilson(solved, total)
    full = [(case, row) for case, row in rows if row]
    p_retry = retry_rate([[attempt.passed for attempt in row] for _, row in full])
    tracks: dict[str, list[int]] = {"terminal": [0, 0], "tasks": [0, 0]}
    for case, row in full:
        track = "terminal" if case.terminal else "tasks"
        tracks[track][0] += sum(1 for attempt in row if attempt.passed)
        tracks[track][1] += len(row)
    cost = sum(attempt.cost for attempt in every)
    return {
        "cases": len(full),
        "attempts": total,
        "solved": solved,
        "incomplete": [case.id for case, row in rows if row and len(row) < reruns],
        "pass1": round(solved / total, 4) if total else 0.0,
        "pass1_ci": [round(low, 4), round(high, 4)],
        "pass_k": {
            "k": reruns,
            "naive": _mean([pass_at_k(len(row), sum(1 for attempt in row if attempt.passed), reruns) for _, row in full]),
            "adjusted": _mean([pass_at_k_adjusted(sum(1 for attempt in row if attempt.passed) / len(row), p_retry, reruns) for _, row in full]),
            "p_retry": round(p_retry, 4) if p_retry is not None else None,
        },
        "tokens_per_task": _mean([attempt.tokens for attempt in every]),
        "cost_total": round(cost, 6),
        "cost_per_task": _mean([attempt.cost for attempt in every]),
        "cost_per_solved": round(cost / solved, 6) if solved else None,
        "seconds_per_task": _mean([attempt.seconds for attempt in every]),
        "by_track": {track: round(wins / count, 4) if count else None for track, (wins, count) in tracks.items()},
        "failing": [{"case": case.id, "solved": sum(1 for attempt in row if attempt.passed), "attempts": len(row), "failed_checks": sorted({check.name for attempt in row for check in attempt.checks if not check.ok})} for case, row in full if any(not attempt.passed for attempt in row)],
    }


def compare_attempts(cases: Sequence[Case], baseline: str, first: dict[str, list[Attempt]], candidate: str, second: dict[str, list[Attempt]]) -> dict[str, Any]:
    """Кандидат против базовой конфигурации — по задачам, решённым обеими хотя бы раз."""
    shared = [case for case in cases if (first.get(case.id) or []) and (second.get(case.id) or [])]
    diffs = [_rate(second[case.id]) - _rate(first[case.id]) for case in shared]
    low, high = mean_ci(diffs) if diffs else (0.0, 0.0)
    return {"baseline": baseline, "candidate": candidate, "cases": len(shared), "delta": round(sum(diffs) / len(diffs), 4) if diffs else 0.0, "ci": [round(low, 4), round(high, 4)], "verdict": verdict(low, high) if diffs else "no_difference", "verdict_title": VERDICT_TITLES.get(verdict(low, high) if diffs else "no_difference")}


class EvalService:
    def __init__(self, core: Any) -> None:
        self.core = core

    # --- журнал отчётов ----------------------------------------------------------------------------------------------------
    def get(self, report_id: str) -> EvalReport | None:
        row = self.core.db.one("SELECT * FROM eval_reports WHERE id = ?", (str(report_id or ""),))
        return _report(row) if row else None

    def require(self, report_id: str) -> EvalReport:
        report = self.get(report_id)
        if report is None:
            raise NotFound(f"Отчёт eval {report_id} не найден", code="eval.not-found")
        return report

    def list(self, *, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.core.db.query("SELECT * FROM eval_reports ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))
        return [_report(row).to_dict(with_results=False) for row in rows]

    def save(self, report: EvalReport) -> EvalReport:
        self.core.db.execute(
            "INSERT INTO eval_reports (id, kind, dataset, dataset_hash, reruns, variants, results, summary, comparison, fingerprint, exhausted, notes, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (report.id, report.kind, report.dataset, report.dataset_hash, report.reruns, json.dumps([variant.to_dict() for variant in report.variants], ensure_ascii=False), json.dumps(report.to_dict()["results"], ensure_ascii=False), json.dumps(report.summary, ensure_ascii=False), json.dumps(report.comparison, ensure_ascii=False) if report.comparison else None, json.dumps(report.fingerprint, ensure_ascii=False), 1 if report.exhausted else 0, report.notes, report.created_at),
        )
        return report

    # --- прогон ------------------------------------------------------------------------------------------------------------
    async def run(self, dataset: Dataset, variants: Sequence[Variant | dict[str, Any]] | None = None, *, reruns: int | None = None, by: Actor | None = None, on_progress: Progress | None = None, only: Sequence[str] | None = None) -> EvalReport:
        """Прогнать набор: каждая задача — каждой конфигурации — ``reruns`` раз, в свежем окружении. Задачи-черновики
        (из трасс, с незаполненными ожиданиями) пропускаются; ``only`` ограничивает прогон частью задач — например,
        контрольной. Отчёт сохраняется в журнал eval."""
        chosen = [item if isinstance(item, Variant) else Variant.from_dict(item) for item in (variants or [Variant("default")])]
        if len({variant.name for variant in chosen}) != len(chosen):
            raise EvalError("Имена конфигураций eval повторяются", code="eval.variant")
        repeats = int(reruns or dataset.reruns or DEFAULT_RERUNS)
        if repeats < MIN_RERUNS:
            log.warning("Реранов меньше трёх: интервалы будут широкими", reruns=repeats)
        cases = [case for case in dataset.cases if not case.draft and (not only or case.id in only)]
        missing = sorted(set(only or ()) - {case.id for case in cases})
        if missing:
            raise EvalError(f"В наборе «{dataset.name}» нет таких задач: {', '.join(missing)}", code="eval.dataset.cases")
        if not cases:
            raise EvalError(f"В наборе «{dataset.name}» нет проверенных задач: черновики из трасс сначала заполняет человек", code="eval.draft")
        notes = [f"задач в прогоне: {len(cases)} из {len([case for case in dataset.cases if not case.draft])}" if len(cases) != len(dataset.cases) else "", f"пропущено черновиков: {len(dataset.cases) - len([case for case in dataset.cases if not case.draft])}" if any(case.draft for case in dataset.cases) else ""]
        actor = by or self.core.identity.owner().actor()
        if actor.kind not in ("human", "system", "scheduler"):
            raise EvalError("Eval запускает человек", code="policy.human-only")
        report_id = new_id("eval")
        work = self.core.home.evals_dir / "work" / report_id
        results: dict[str, dict[str, list[Attempt]]] = {variant.name: {case.id: [] for case in cases} for variant in chosen}
        spent, exhausted = 0.0, False
        done = 0
        try:
            for case in cases:
                for index in range(repeats):
                    for variant in chosen:
                        attempt = await self._attempt(work, dataset, case, variant, index, actor, report_id)
                        results[variant.name][case.id].append(attempt)
                        spent += attempt.cost
                        done += 1
                        if on_progress is not None:
                            on_progress(case.id, variant.name, done, attempt.passed)
                        if dataset.max_cost is not None and spent >= dataset.max_cost:
                            exhausted = True
                if exhausted:
                    break
        finally:
            shutil.rmtree(work, ignore_errors=True)
            try:
                work.parent.rmdir()  # пустой общий каталог — тоже убрать
            except OSError:
                pass
        summary = {variant.name: summarize(cases, results[variant.name], repeats) for variant in chosen}
        comparison = compare_attempts(cases, chosen[0].name, results[chosen[0].name], chosen[1].name, results[chosen[1].name]) if len(chosen) > 1 and not exhausted else None
        report = EvalReport(report_id, dataset.name, dataset.content_hash, now(), repeats, chosen, results, summary, comparison, self._fingerprint(dataset, chosen, repeats), exhausted=exhausted, notes="; ".join(note for note in notes if note))
        self.save(report)
        self.core.events.append("eval", "", actor, {"kind": "run", "report": report.id, "dataset": dataset.name, "reruns": repeats, "variants": [variant.name for variant in chosen], "cost": round(spent, 6), "exhausted": exhausted})
        self.core.audit.record("eval.run", actor=actor, object=report.id, detail={"dataset": dataset.name, "reruns": repeats})
        return report

    def _fingerprint(self, dataset: Dataset, variants: Sequence[Variant], reruns: int) -> dict[str, Any]:
        """Что именно измерено: харнесс, набор, модели и фреймворки конфигураций (FR-OBS-011)."""
        models = {variant.name: self.core.gateway.model_for(variant.model or self.core.config.default_alias) for variant in variants}
        return {"harness": chebubryator3000.__version__, "dataset": dataset.name, "dataset_hash": dataset.content_hash, "reruns": reruns, "models": models, "variants": [variant.to_dict() for variant in variants], "created": iso(now())}

    async def _attempt(self, work: Path, dataset: Dataset, case: Case, variant: Variant, index: int, actor: Actor, report_id: str) -> Attempt:
        workspace = work / case.id / variant.name / str(index + 1)
        workspace.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        session = self.core.sessions.create(cwd=str(workspace), interface="eval", title=f"eval {dataset.name}: {case.id}", meta={"eval": report_id, "unattended": True})
        checks: list[CheckResult] = []
        answer, status, error, usage, run_id = "", "", "", {}, ""
        try:
            error = await self._setup(case, workspace)
            if error:
                checks.append(CheckResult("setup", False, error))
            else:
                for spec in variant.frameworks:
                    if spec.get("trial"):
                        self.core.frameworks.install_trial(str(spec["id"]), version=str(spec.get("version") or ""), scope_ref=session.id, by=actor)
                    else:
                        self.core.frameworks.install(str(spec["id"]), scope="session", scope_ref=session.id, params=spec.get("params"), by=actor)
                request = RunRequest(session_id=session.id, text=case.prompt, actor=actor, interface="eval", workspace_root=workspace, alias=variant.model or None, profile_name=variant.profile or None, max_steps=case.max_steps, meta={"eval": report_id, "case": case.id, "variant": variant.name})
                result = await asyncio.wait_for(self.core.loop.run(request), timeout=case.timeout_s)
                usage, answer, run_id = result.usage, result.text, result.run.id
                task = self.core.tasks.get(result.run.task_id) if result.run.task_id else None
                status = task.status if task else ""
                checks = await self._checks(case, workspace, answer, status)
        except asyncio.TimeoutError:
            error = f"ход не уложился в {case.timeout_s:.0f} с"
            checks.append(CheckResult("timeout", False, error))
        except Chebubryator3000Error as exc:
            error = str(exc)
            checks.append(CheckResult("run", False, error))
        except Exception as exc:  # noqa: BLE001 - упавшая попытка — результат «не решено», а не сорванный прогон
            log.exception("Попытка eval упала", case=case.id, variant=variant.name)
            error = f"{type(exc).__name__}: {exc}"
            checks.append(CheckResult("run", False, error))
        finally:
            self.core.frameworks.remove_trials(session.id)
            self.core.sessions.close(session.id)
        tokens = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
        return Attempt(not error and bool(checks) and all(check.ok for check in checks), checks, tokens, float(usage.get("cost") or 0.0), time.monotonic() - started, status, answer[:ANSWER_LIMIT], session.id, run_id, error)

    async def _setup(self, case: Case, workspace: Path) -> str:
        for name, content in (case.setup.get("files") or {}).items():
            path = workspace / str(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("" if content is None else str(content), encoding="utf-8", newline="\n")
        for command in case.setup.get("commands") or []:
            code, tail = await _shell(str(command), workspace)
            if code != 0:
                return f"окружение не собралось: «{command}» → код {code}: {tail}"
        return ""

    async def _checks(self, case: Case, workspace: Path, answer: str = "", status: str = "") -> list[CheckResult]:
        expect = case.expect
        checks: list[CheckResult] = []
        lowered = answer.lower()
        if "answer_contains" in expect:
            needles = [str(item) for item in expect["answer_contains"] or []]
            checks.append(CheckResult("answer_contains", any(needle.lower() in lowered for needle in needles), f"ищем одну из: {needles}"))
        if "answer_not_contains" in expect:
            banned = [str(item) for item in expect["answer_not_contains"] or []]
            found = [item for item in banned if item.lower() in lowered]
            checks.append(CheckResult("answer_not_contains", not found, f"в ответе найдено: {found}" if found else ""))
        for name, content in (expect.get("files") or {}).items():
            path = workspace / str(name)
            if not path.is_file():
                checks.append(CheckResult(f"file:{name}", False, "файла нет"))
                continue
            if content is None:
                checks.append(CheckResult(f"file:{name}", True))
            else:
                text = path.read_text(encoding="utf-8", errors="replace").strip()
                checks.append(CheckResult(f"file:{name}", text == str(content).strip(), "содержимое отличается" if text != str(content).strip() else ""))
        for name, needles in (expect.get("file_contains") or {}).items():
            path = workspace / str(name)
            text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None
            missing = [str(item) for item in needles or [] if text is None or str(item) not in text]
            checks.append(CheckResult(f"file_contains:{name}", text is not None and not missing, f"не найдено: {missing}; файл {'есть' if text is not None else 'отсутствует'}" if missing else ""))
        for command in expect.get("shell") or []:
            code, tail = await _shell(str(command), workspace)
            checks.append(CheckResult(f"shell:{command}", code == 0, "" if code == 0 else f"код {code}: {tail}"))
        for code_text in expect.get("python") or []:
            code, tail = await _python(str(code_text), workspace)
            checks.append(CheckResult(f"python:{str(code_text)[:60]}", code == 0, "" if code == 0 else f"код {code}: {tail}"))
        if expect.get("status"):
            checks.append(CheckResult("status", status == str(expect["status"]), f"статус задачи — {status}"))
        if not checks:
            checks.append(CheckResult("completed", status not in ("", "failed"), f"статус задачи — {status}"))
        return checks

    # --- сравнение отчётов ------------------------------------------------------------------------------------------------
    def compare(self, first_id: str, second_id: str, *, by: Actor | None = None) -> EvalReport:
        """Сравнить два отчёта по одному набору (например, прогненные в разные дни): первый — база, второй — кандидат."""
        first, second = self.require(first_id), self.require(second_id)
        if first.dataset_hash != second.dataset_hash:
            raise EvalError(f"Отчёты по разным наборам не сравниваются: «{first.dataset}» и «{second.dataset}»", code="eval.datasets")
        if not first.variants or not second.variants:
            raise EvalError("Для сравнения нужны отчёты прогонов, а не сравнения", code="eval.kind")
        base, candidate = first.variants[0].name, second.variants[0].name
        names = sorted(set(first.results.get(base) or {}) | set(second.results.get(candidate) or {}))
        cases = [Case(name, "") for name in names]
        comparison = compare_attempts(cases, base, first.results.get(base) or {}, candidate, second.results.get(candidate) or {})
        comparison["verdict_title"] = VERDICT_TITLES.get(comparison["verdict"], comparison["verdict"])
        comparison["pass1"] = [first.summary.get(base, {}).get("pass1"), second.summary.get(candidate, {}).get("pass1")]
        comparison["cost_per_task"] = [first.summary.get(base, {}).get("cost_per_task"), second.summary.get(candidate, {}).get("cost_per_task")]
        report = EvalReport(new_id("eval"), first.dataset, first.dataset_hash, now(), max(first.reruns, second.reruns), [first.variants[0], second.variants[0]], {}, {base: first.summary.get(base, {}), candidate: second.summary.get(candidate, {})}, comparison, {"harness": chebubryator3000.__version__, "first": first.id, "second": second.id, "created": iso(now())}, kind="comparison", notes=f"{first.id} → {second_id}")
        self.save(report)
        actor = by or self.core.identity.owner().actor()
        self.core.audit.record("eval.compare", actor=actor, object=report.id, detail={"first": first.id, "second": second.id, "verdict": comparison["verdict"]})
        return report

    # --- датасет из трасс (FR-OBS-010) ------------------------------------------------------------------------------------
    def from_traces(self, task_ids: Sequence[str], *, name: str = "from-traces") -> str:
        """Черновик набора из законченных задач: запрос, последний ответ агента, изменённые файлы и рабочая область.
        Ожидания и исходное окружение заполняет человек — по трассе их восстановить нельзя."""
        entries: list[dict[str, Any]] = []
        for task_id in task_ids:
            task = self.core.tasks.get(task_id)
            if task is None:
                continue
            sessions = self.core.sessions.for_task(task_id) or [session for session in (self.core.sessions.get(run.session_id) for run in self.core.runs.list(task_id=task_id, limit=1)) if session is not None]
            events = self.core.events.for_task(task_id, types=("message", "tool_call", "tool_result"))
            prompts = [str(event.payload.get("text") or "") for event in events if event.type == "message" and event.payload.get("kind") in PROMPTS]
            answers = [str(event.payload.get("text") or "") for event in events if event.type == "message" and event.payload.get("kind") == "assistant" and event.payload.get("text")]
            entries.append({"id": re.sub(r"[^a-z0-9]+", "-", task_id.lower()).strip("-"), "draft": True, "prompt": prompts[0] if prompts else task.goal, "tags": [task.kind], "setup": {"files": {}}, "expect": {"answer_contains": [], "files": {}}, "reference_answer": answers[-1][:600] if answers else "", "changed_files": self._changed_files(task_id, events), "workspace": sessions[0].cwd if sessions else ""})
        return draft_cases(entries, name=name)

    def _changed_files(self, task_id: str, events: Sequence[Any]) -> list[str]:
        """Файлы, которые действительно изменились: исполненные (не отклонённые) вызовы инструментов записи и команды."""
        writes: dict[str, str] = {}
        for event in events:
            if event.type != "tool_call":
                continue
            for call in event.payload.get("calls") if isinstance(event.payload.get("calls"), list) else [event.payload]:
                path = str((call.get("args") or {}).get("path") or "")
                if call.get("name") in WRITES and path:
                    writes[str(call.get("id"))] = path
        done = {str(event.payload.get("id")) for event in events if event.type == "tool_result" and event.payload.get("ok")}
        names = {path for call_id, path in writes.items() if call_id in done}
        for row in self.core.db.query("SELECT changed_files FROM exec_log WHERE task_id = ?", (task_id,)):
            names.update(str(name) for name in json.loads(row["changed_files"] or "[]"))
        return sorted(names)

    # --- сдвиг границы (FR-FW-013) ---------------------------------------------------------------------------------------
    def require_basis(self, point: str, decider: str, scope: str, report_id: str | None, *, source: str = "human") -> None:
        """Отдать точку решений модели можно только с отчётом eval, где падение качества не подтвердилось."""
        if decider != MODEL:
            return
        if not report_id:
            raise BoundaryShiftDenied(f"Точку {point} нельзя отдать модели без отчёта eval: сравните конфигурации (chebubryator3000 eval) и приложите отчёт", code="boundary.eval-required", details={"point": point, "source": source})
        report = self.get(str(report_id))
        if report is None:
            raise BoundaryShiftDenied(f"Отчёт eval {report_id} не найден", code="boundary.eval-missing", details={"point": point})
        if not report.comparison:
            raise BoundaryShiftDenied(f"В отчёте {report.id} нет сравнения двух конфигураций", code="boundary.eval-missing", details={"point": point})
        if report.comparison.get("verdict") == "worse":
            raise BoundaryShiftDenied(f"Eval подтвердил падение качества ({report.id}): точка {point} остаётся за кодом", code="boundary.eval-regression", details={"point": point, "report": report.id})
        self.core.audit.record("boundary.basis", actor=self.core.identity.owner().actor(), object=point, detail={"report": report.id, "scope": scope, "source": source})

    # --- отчёт человеком --------------------------------------------------------------------------------------------------
    def render(self, report: EvalReport) -> str:
        return render_report(report)


async def _shell(command: str, workspace: Path) -> tuple[int, str]:
    """Команда проверок на хосте в рабочей области попытки: код выхода и хвост вывода. Проверки — команды владельца
    набора, а не действия агента, поэтому идут вне песочницы."""
    try:
        process = await asyncio.create_subprocess_shell(command, cwd=str(workspace), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            raw, _ = await asyncio.wait_for(process.communicate(), timeout=COMMAND_TIMEOUT_S)
        except asyncio.TimeoutError:
            process.kill()
            await process.communicate()
            return 124, f"дольше {COMMAND_TIMEOUT_S:.0f} с"
    except OSError as exc:
        return 127, str(exc)
    return int(process.returncode or 0), raw.decode("utf-8", errors="replace").strip()[-300:]


async def _python(code: str, workspace: Path) -> tuple[int, str]:
    """Код проверки — интерпретатором харнесса в рабочей области попытки: тот же Python в любой операционной системе."""
    try:
        process = await asyncio.create_subprocess_exec(sys.executable, "-c", code, cwd=str(workspace), env=dict(os.environ, PYTHONUTF8="1"), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            raw, _ = await asyncio.wait_for(process.communicate(), timeout=COMMAND_TIMEOUT_S)
        except asyncio.TimeoutError:
            process.kill()
            await process.communicate()
            return 124, f"дольше {COMMAND_TIMEOUT_S:.0f} с"
    except OSError as exc:
        return 127, str(exc)
    return int(process.returncode or 0), raw.decode("utf-8", errors="replace").strip()[-300:]


def render_report(report: EvalReport) -> str:
    fingerprint = report.fingerprint
    lines = [f"## Eval «{report.dataset}» — {report.id}", "", f"Харнесс {fingerprint.get('harness')}; набор {report.dataset_hash}; реранов — {report.reruns}; {local_iso(report.created_at)}."]
    if report.exhausted:
        lines.append("**Прогон остановлен: исчерпан бюджет набора.**")
    lines += ["", "| Конфигурация | Модель | pass@1 | 95 % интервал | pass@k: наивно / с поправкой | токенов на задачу | цена задачи | цена решённой | секунд на задачу |", "|---|---|---|---|---|---|---|---|---|"]
    for variant in report.variants:
        row = report.summary.get(variant.name) or {}
        pass_k = row.get("pass_k") or {}
        models = fingerprint.get("models") or {}
        interval = [round(100 * value, 1) for value in row.get("pass1_ci") or []]
        lines.append(f"| {variant.name} | {models.get(variant.name, variant.model or '—')} | {_share(row.get('pass1'))} | {interval} % | {_share(pass_k.get('naive'))} / {_share(pass_k.get('adjusted'))} | {row.get('tokens_per_task') or '—'} | {_money(row.get('cost_per_task'))} | {_money(row.get('cost_per_solved'))} | {row.get('seconds_per_task') or '—'} |")
    if report.comparison:
        comparison = report.comparison
        lines += ["", f"**Сравнение.** «{comparison['candidate']}» против «{comparison['baseline']}»: разница {100 * comparison['delta']:+.1f} п.п., 95 % интервал [{100 * comparison['ci'][0]:+.1f}; {100 * comparison['ci'][1]:+.1f}] п.п. по {comparison['cases']} задачам — {comparison['verdict_title']}."]
    failing = [(variant.name, item) for variant in report.variants for item in (report.summary.get(variant.name) or {}).get("failing") or []]
    if failing:
        lines += ["", "Решено не во всех реранах:"] + [f"  • {variant}: {item['case']} — {item['solved']}/{item['attempts']} (не прошло: {', '.join(item['failed_checks'])})" for variant, item in failing]
    if report.notes:
        lines += ["", report.notes]
    return "\n".join(lines)


def _report(row: Any) -> EvalReport:
    comparison = json.loads(row["comparison"]) if row["comparison"] else None

    def load(text: Any, fallback: Any) -> Any:
        try:
            return json.loads(text) if text else fallback
        except ValueError:
            return fallback

    results = {name: {case: [Attempt.from_dict(item) for item in attempts] for case, attempts in cases.items()} for name, cases in load(row["results"], {}).items()}
    return EvalReport(
        str(row["id"]),
        str(row["dataset"] or ""),
        str(row["dataset_hash"] or ""),
        float(row["created_at"] or 0),
        int(row["reruns"] or 0),
        [Variant.from_dict(item) for item in load(row["variants"], [])],
        results,
        load(row["summary"], {}),
        comparison,
        load(row["fingerprint"], {}),
        str(row["kind"] or "run"),
        bool(row["exhausted"]),
        str(row["notes"] or ""),
    )


__all__ = ["Attempt", "BoundaryShiftDenied", "CheckResult", "EvalError", "EvalReport", "EvalService", "Variant", "compare_attempts", "render_report", "summarize"]
