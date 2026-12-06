"""Eval-стенд (ADR-0025): доли с интервалами и честный pass@k; прогон набора в свежем окружении с реранами; сравнение
двух конфигураций; запрос подтверждения без человека — отказ; датасет из трасс — черновик; точка отдаётся модели
только с отчётом eval (FR-OBS-009, FR-OBS-010, FR-OBS-011, FR-FW-013)."""

from __future__ import annotations

import sys
from typing import Any

import pytest
import yaml

import chebubryator3000
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.evals import BoundaryShiftDenied, DatasetError, EvalError, EvalReport, Variant, dataset_from_dict, load_dataset, pass_at_k, pass_at_k_adjusted, retry_rate, verdict, wilson
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.timeutil import now
from tests.support import async_test, write
from tests.test_frameworks import activated
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish
from tests.test_procedures import manifest_of as framework_manifest

DATASET = {
    "name": "smoke",
    "track": "tasks",
    "reruns": 3,
    "cases": [
        {"id": "notes", "prompt": "Запиши в notes.txt слово «готово» и ответь коротко", "setup": {"files": {"README.md": "# Проект"}}, "expect": {"files": {"notes.txt": "готово"}, "answer_contains": ["готово"]}},
        {"id": "sum", "prompt": "Посчитай сумму чисел из nums.txt и запиши её в sum.txt", "terminal": True, "expect": {"file_contains": {"sum.txt": ["6"]}, "shell": [f'"{sys.executable}" -c "print(6)"'], "status": "done"}},
    ],
}


async def make(home: Any, reply: dict[str, Any], **config: Any) -> tuple[CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.fallback = reply
    data: dict[str, Any] = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    data.update(config)
    return CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG)), server


def user_prompt(body: dict[str, Any]) -> str:
    return next((str(message.get("content") or "") for message in reversed(body.get("messages") or []) if message.get("role") == "user"), "")


async def diligent(body: dict[str, Any]) -> dict[str, Any]:
    """«Модель», которая пишет файлы: после результата инструмента отвечает текстом."""
    if any(message.get("role") == "tool" for message in body.get("messages") or []):
        return gw.text("Готово: файл записан.")
    return gw.tool_calls(("fs_write", {"path": "sum.txt", "content": "6"}) if "sum.txt" in user_prompt(body) else ("fs_write", {"path": "notes.txt", "content": "готово"}))


async def two_models(body: dict[str, Any]) -> dict[str, Any]:
    """Алиас ``standard`` — «ленивая» модель, прочие — та, что пишет файлы."""
    if str(body.get("model")) == "standard":
        return gw.text("Не буду ничего записывать.")
    return await diligent(body)


# --- статистика ----------------------------------------------------------------------------------------------------------


def test_statistics_give_intervals_an_honest_pass_at_k_and_a_verdict():
    assert wilson(0, 0) == (0.0, 0.0) and wilson(0, 10)[1] < 0.34 and wilson(10, 10)[0] > 0.66  # даже 10 из 10 — интервал заметно шире точки
    low, high = wilson(8, 10)
    assert low < 0.8 < high and high - low > 0.2
    assert pass_at_k(3, 3, 3) == 1.0 and pass_at_k(3, 0, 3) == 0.0 and abs(pass_at_k(3, 1, 2) - 2 / 3) < 1e-9 and pass_at_k(2, 1, 3) is None
    rows = [[True, True], [False, False], [True, False], [False, True]]
    assert retry_rate(rows) == 0.5 and retry_rate([[True, True]]) is None  # после неудачи: (F→F) и (F→T) — одна удача из двух
    assert abs(pass_at_k_adjusted(0.5, 0.2, 3) - 0.68) < 1e-9 and pass_at_k_adjusted(0.5, None, 3) == pytest.approx(0.875)  # повторы вслед за неудачей реже удаются — наивная оценка выше
    assert verdict(0.1, 0.4) == "better" and verdict(-0.4, -0.1) == "worse" and verdict(-0.1, 0.2) == "no_difference"


def test_dataset_is_validated_before_it_costs_money(isolated_home):
    assert dataset_from_dict(DATASET).content_hash == dataset_from_dict(DATASET).content_hash and dataset_from_dict(DATASET).terminal_cases()[0].id == "sum"
    path = write(isolated_home.root / "smoke.yaml", yaml.safe_dump(DATASET, allow_unicode=True))
    assert load_dataset(path).to_dict() == dataset_from_dict(DATASET).to_dict()
    for data, code in (
        ({"name": "x", "cases": []}, "eval.dataset.empty"),
        ({"name": "x", "track": "codex", "cases": DATASET["cases"]}, "eval.dataset.track"),
        ({**DATASET, "cases": [DATASET["cases"][0], DATASET["cases"][0]]}, "eval.dataset.duplicate"),
        ({"name": "x", "cases": [{"id": "../escape", "prompt": "выйти"}]}, "eval.dataset.case"),
        ({"name": "x", "cases": [{"id": "a", "prompt": "сделай", "expect": {"vibes": True}}]}, "eval.dataset.check"),
    ):
        with pytest.raises(DatasetError) as error:
            dataset_from_dict(data)
        assert error.value.code == code


# --- прогон и сравнение --------------------------------------------------------------------------------------------------


@async_test
async def test_each_attempt_runs_in_a_fresh_workspace_and_two_configurations_are_compared(isolated_home, workdir):
    core, server = await make(isolated_home, gw.handler(two_models))
    try:
        progress: list[tuple[str, str, bool]] = []
        report = await core.evals.run(dataset_from_dict(DATASET), [Variant("good", model="fast"), Variant("lazy", model="standard")], reruns=3, on_progress=lambda case, variant, _done, ok: progress.append((case, variant, ok)))  # type: ignore[misc]
        good, lazy = report.summary["good"], report.summary["lazy"]
        assert len(report.results["good"]) == 2 and all(len(row) == 3 for rows in report.results.values() for row in rows.values()) and len(progress) == 12  # 2 задачи × 3 рерана × 2 конфигурации
        assert good["pass1"] == 1.0 and 0.6 < good["pass1_ci"][0] < 0.8 < good["pass1_ci"][1] and good["failing"] == [] and good["by_track"] == {"terminal": 1.0, "tasks": 1.0}
        assert lazy["pass1"] == 0.0 and [item["case"] for item in lazy["failing"]] == ["notes", "sum"] and lazy["cost_per_solved"] is None
        assert good["pass_k"] == {"k": 3, "naive": 1.0, "adjusted": 1.0, "p_retry": None} and lazy["pass_k"] == {"k": 3, "naive": 0.0, "adjusted": 0.0, "p_retry": 0.0}
        assert good["tokens_per_task"] > 0 and good["cost_per_solved"] is not None and good["seconds_per_task"] > 0
        assert report.comparison == {"baseline": "good", "candidate": "lazy", "cases": 2, "delta": -1.0, "ci": [-1.0, -1.0], "verdict": "worse", "verdict_title": "падение качества подтвердилось"}
        assert report.fingerprint["harness"] == chebubryator3000.__version__ and report.fingerprint["dataset_hash"] == dataset_from_dict(DATASET).content_hash and report.fingerprint["models"] == {"good": "openai/small", "lazy": "openai/big"}  # фиксация «модель + харнесс + набор»
        first = report.results["good"]["notes"][0]
        assert first.passed and {check.name for check in first.checks} == {"answer_contains", "file:notes.txt"} and first.status == "done" and first.answer == "Готово: файл записан."
        assert [item.interface for item in core.sessions.list()] == [] and not (isolated_home.root / "evals" / "work").exists()  # сессии закрыты, окружения убраны
        stored = core.evals.require(report.id)
        assert stored.to_dict() == report.to_dict() and "results" not in core.evals.list()[0]
        text = core.evals.render(report)
        assert "| good | openai/small | 100.0 % |" in text and "| lazy | openai/big | 0.0 % |" in text and "разница -100.0 п.п." in text
        assert [event.payload.get("kind") for event in core.events.list("", types=("eval",))] == ["run"]
    finally:
        await finish(core, server)


# --- без человека, гейт границы, черновик из трасс ----------------------------------------------------------------------


@async_test
async def test_without_a_human_an_approval_is_a_refusal_and_a_point_goes_to_the_model_only_with_an_eval_report(isolated_home, workdir):
    core, server = await make(isolated_home, gw.handler(diligent), permissions={"rules": [{"effect": "ask", "tools": ["fs_write"], "title": "Правки — с вопроса"}]})
    try:
        asked = dataset_from_dict({"name": "ask", "cases": [{"id": "write", "prompt": "Запиши в out.txt слово x", "expect": {"files": {"out.txt": "x"}}}]})
        report = await core.evals.run(asked, reruns=3)
        attempts = report.results["default"]["write"]
        assert all(not attempt.passed for attempt in attempts) and report.summary["default"]["pass1"] == 0.0 and core.db.scalar("SELECT COUNT(*) FROM interactions") == 0  # вопрос некому задать
        assert core.events.list(attempts[0].session_id, types=("tool_result",))[0].payload["code"] == "policy.unattended"

        for report_id, code in ((None, "boundary.eval-required"), ("eval_nope", "boundary.eval-missing"), (report.id, "boundary.eval-missing")):  # одного прогона без сравнения мало
            with pytest.raises(BoundaryShiftDenied) as error:
                core.bind_decision("D2", "model", by=OWNER, eval_report=report_id)
            assert error.value.code == code
        assert core.decisions.decider("D2") == "code"
        solid = EvalReport("eval_solid", "ask", "hash", now(), 3, [], {}, {}, {"verdict": "no_difference"}, {})
        worse = EvalReport("eval_worse", "ask", "hash", now(), 3, [], {}, {}, {"verdict": "worse"}, {})
        core.evals.save(solid)
        core.evals.save(worse)
        with pytest.raises(BoundaryShiftDenied) as error:
            core.bind_decision("D2", "model", by=OWNER, eval_report=worse.id)
        assert error.value.code == "boundary.eval-regression"
        core.bind_decision("D2", "model", by=OWNER, eval_report=solid.id)
        assert core.decisions.decider("D2") == "model" and [record["action"] for record in core.audit.find(action="boundary.basis")] == ["boundary.basis"]
        core.bind_decision("D2", "code", by=OWNER)  # вернуть коду — свободно
        assert core.decisions.decider("D2") == "code"

        manifest = framework_manifest()
        manifest["agency"]["decisions"] = {"D2": "model"}
        activated(core.frameworks, manifest)
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Работа")
        core.frameworks.install(manifest["id"], scope="session", scope_ref=session.id, by=OWNER)
        assert "D2" not in core.apply_decisions(session.id) and core.decisions.decider("D2", scope=session.id) == "code"  # фреймворк без поля agency.eval точку не получает
        denied = [event.payload for event in core.events.list(session.id, types=("decision",)) if event.payload.get("kind") == "boundary_denied"]
        assert denied[0]["point"] == "D2" and denied[0]["code"] == "boundary.eval-required" and manifest["id"] in denied[0]["source"]

        task_id = core.runs.require(attempts[0].run_id).task_id
        draft = yaml.safe_load(core.evals.from_traces([task_id, "task_missing"], name="draft"))
        case = draft["cases"][0]
        assert len(draft["cases"]) == 1 and case["draft"] is True and case["id"].startswith("tsk-") and case["prompt"] == "Запиши в out.txt слово x" and case["tags"] == ["free_request"]
        assert case["expect"] == {"answer_contains": [], "files": {}} and case["reference_answer"] == "Готово: файл записан." and case["changed_files"] == [] and case["workspace"] == core.sessions.get(attempts[0].session_id).cwd
        with pytest.raises(EvalError) as error:
            await core.evals.run(dataset_from_dict(draft))
        assert error.value.code == "eval.draft"  # черновик с пустыми ожиданиями не прогоняется
    finally:
        await finish(core, server)

