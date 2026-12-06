"""Встроенные наборы eval (FR-OBS-011): состав, корректность и решаемость каждой задачи.

Каждая задача решается эталонным решением из ``tests/builtin_solutions.py``: после него все проверки проходят, на пустом
окружении — нет. Так набор проверяется кодом, без модели.
"""

from __future__ import annotations

import pytest

from chebubryator3000.core.evals import dataset_named
from chebubryator3000.core.evals.builtin_sets import builtin_datasets
from chebubryator3000.core.evals.service import EvalService
from tests.builtin_solutions import SOLUTIONS
from tests.support import async_test, write


def case_by_id(case_id: str):
    return next(case for dataset in builtin_datasets().values() for case in dataset.cases if case.id == case_id)


def test_builtin_sets_have_thirty_to_fifty_fresh_cases_and_a_terminal_track():
    """Встроенных задач от 30 до 50, есть терминальный трек, у каждой задачи — эталонное решение, идентификаторы
    уникальны по всем наборам; набор делится на обучающую и контрольную части (FR-OBS-011, FR-FW-023)."""
    sets = builtin_datasets()
    assert {dataset_named("builtin:" + name).name for name in sets} == {dataset.name for dataset in sets.values()}
    cases = [case for dataset in sets.values() for case in dataset.cases]
    assert 30 <= len(cases) <= 50 and len({case.id for case in cases}) == len(cases)
    assert sum(len(dataset.terminal_cases()) for dataset in sets.values()) >= 8
    assert set(SOLUTIONS) == {case.id for case in cases}
    for dataset in sets.values():
        train, holdout = dataset.split()
        assert train and holdout and {case.id for case in train} | {case.id for case in holdout} == {case.id for case in dataset.cases}


@async_test
@pytest.mark.parametrize("case_id", sorted(SOLUTIONS))
async def test_builtin_case_passes_after_its_reference_solution_and_fails_on_an_empty_workspace(workdir, case_id):
    """Проверки каждой задачи честные: не проходят на исходном окружении и проходят после эталонного решения;
    проверка кодом выполняется интерпретатором харнесса в рабочей области (FR-OBS-011)."""
    case = case_by_id(case_id)
    for name, content in (case.setup.get("files") or {}).items():
        write(workdir / name, "" if content is None else str(content))
    empty = await EvalService(None)._checks(case, workdir)
    assert empty and not all(item.ok for item in empty), case.id
    SOLUTIONS[case.id](workdir)
    failed = [item for item in await EvalService(None)._checks(case, workdir) if not item.ok]
    assert failed == [], [(item.name, item.detail) for item in failed]
