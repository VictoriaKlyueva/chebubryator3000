"""Статистика eval (FR-OBS-011): доли с интервалами, сравнение двух конфигураций, pass@k с поправкой на зависимость.

Доля решённых — с интервалом Вильсона (работает и при малых числах). Разница двух конфигураций считается по задачам
парами (одна и та же задача обеим конфигурациям) — бутстрап по задачам с фиксированным зерном, поэтому отчёт
воспроизводим. Наивный pass@k считает попытки независимыми и завышает результат, когда неудачи систематичны: если
агент один раз не справился, повтор с высокой вероятностью тоже не удастся. Поправка — эмпирическая доля успехов
сразу после неудачи (``p_retry``): pass@k = 1 − (1 − p₁) · (1 − p_retry)^(k−1). Если попытки действительно независимы,
p_retry ≈ p₁ и поправка ничего не меняет.
"""

from __future__ import annotations

import math
import random
from typing import Sequence

Z_95 = 1.959964
RESAMPLES = 2000
BOOTSTRAP_SEED = 20251203


def wilson(successes: int, total: int, z: float = Z_95) -> tuple[float, float]:
    """95 %-й интервал Вильсона для доли успехов; без наблюдений — [0, 0]."""
    if total <= 0:
        return 0.0, 0.0
    share = successes / total
    z2 = z * z
    centre = (share + z2 / (2 * total)) / (1 + z2 / total)
    spread = z * math.sqrt(share * (1 - share) / total + z2 / (4 * total * total)) / (1 + z2 / total)
    return max(0.0, centre - spread), min(1.0, centre + spread)


def mean_ci(values: Sequence[float], *, seed: int = BOOTSTRAP_SEED, resamples: int = RESAMPLES) -> tuple[float, float]:
    """Бутстрап-интервал для среднего; при одном значении интервал вырождается в само значение."""
    if not values:
        return 0.0, 0.0
    if len(values) == 1:
        return float(values[0]), float(values[0])
    rng = random.Random(seed)
    count = len(values)
    means = sorted(sum(rng.choice(values) for _ in range(count)) / count for _ in range(resamples))
    return means[int(0.025 * resamples)], means[int(0.975 * resamples) - 1]


def pass_at_k(attempts: int, solved: int, k: int) -> float | None:
    """Независимая оценка pass@k (несмещённая, как в HumanEval): 1 − C(n−c, k) / C(n, k); Attempts < k — нет оценки."""
    if attempts < k or k <= 0:
        return None
    if attempts - solved < k:
        return 1.0
    return 1.0 - math.comb(attempts - solved, k) / math.comb(attempts, k)


def retry_rate(sequences: Sequence[Sequence[bool]]) -> float | None:
    """Доля успешных попыток, идущих сразу после неудачной, по всем рядам реранов; без таких пар — ``None``."""
    wins = losses = 0
    for row in sequences:
        for previous, current in zip(row, row[1:]):
            if not previous:
                losses += 1
                wins += 1 if current else 0
    return wins / losses if losses else None


def pass_at_k_adjusted(pass1: float, p_retry: float | None, k: int) -> float:
    """pass@k с поправкой на зависимость попыток: повтор считается удачей с долей ``p_retry``, а не ``pass1``."""
    retry = pass1 if p_retry is None else p_retry
    return 1.0 - (1.0 - pass1) * (1.0 - retry) ** (k - 1)


def verdict(low: float, high: float) -> str:
    """Качественный вывод по интервалу разницы: ``better`` / ``worse`` / ``no_difference`` (ноль внутри интервала)."""
    if low > 0:
        return "better"
    if high < 0:
        return "worse"
    return "no_difference"


VERDICT_TITLES = {"better": "качество выросло", "worse": "падение качества подтвердилось", "no_difference": "подтверждённой разницы нет"}


__all__ = ["BOOTSTRAP_SEED", "RESAMPLES", "VERDICT_TITLES", "Z_95", "mean_ci", "pass_at_k", "pass_at_k_adjusted", "retry_rate", "verdict", "wilson"]
