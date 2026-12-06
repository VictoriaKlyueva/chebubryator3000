"""Оценка (eval) как подсистема харнесса (ADR-0025): наборы задач, прогоны через цикл агента, метрики с интервалами,
сравнение конфигураций и основание для сдвига границы «код — модель»."""

from chebubryator3000.core.evals.builtin_sets import builtin_datasets, dataset_named
from chebubryator3000.core.evals.dataset import CHECKS, DEFAULT_RERUNS, TRACKS, Case, Dataset, DatasetError, dataset_from_dict, draft_cases, load_dataset
from chebubryator3000.core.evals.service import Attempt, BoundaryShiftDenied, CheckResult, EvalError, EvalReport, EvalService, Variant, render_report, summarize
from chebubryator3000.core.evals.stats import VERDICT_TITLES, mean_ci, pass_at_k, pass_at_k_adjusted, retry_rate, verdict, wilson

__all__ = [
    "Attempt",
    "BoundaryShiftDenied",
    "CHECKS",
    "Case",
    "CheckResult",
    "DEFAULT_RERUNS",
    "Dataset",
    "DatasetError",
    "EvalError",
    "EvalReport",
    "EvalService",
    "TRACKS",
    "VERDICT_TITLES",
    "Variant",
    "dataset_from_dict",
    "draft_cases",
    "load_dataset",
    "builtin_datasets",
    "dataset_named",
    "mean_ci",
    "pass_at_k",
    "pass_at_k_adjusted",
    "render_report",
    "retry_rate",
    "summarize",
    "verdict",
    "wilson",
]
