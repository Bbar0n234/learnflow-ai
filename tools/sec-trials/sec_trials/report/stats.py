"""Интервал Уилсона и мелкие статистики для таблиц."""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence

Z95 = 1.959963984540054


def num(x: float) -> str:
    """Целое без дроби, дробное — с двумя знаками (взвешенные счётчики)."""

    return str(int(round(x))) if abs(x - round(x)) < 1e-9 else f"{x:.2f}"


def wilson(k: float, n: float, z: float = Z95) -> tuple[float, float]:
    """Двусторонний интервал Уилсона для доли k из n; при n = 0 — (0, 1)."""

    if n == 0:
        return 0.0, 1.0
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def share(k: float, n: float) -> str:
    """`k/n (p %, [lo–hi] %)` — доля с числом в знаменателе и интервалом."""

    if n == 0:
        return "—"
    lo, hi = wilson(k, n)
    return f"{num(k)}/{num(n)} ({100 * k / n:.0f} %, {100 * lo:.0f}–{100 * hi:.0f} %)"


def median(values: Sequence[float]) -> float | None:
    return statistics.median(values) if values else None


def percentile(values: Sequence[float], q: float) -> float | None:
    """Процентиль методом ближайшего ранга (q от 0 до 1)."""

    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return ordered[index]


def fmt(value: float | None, digits: int = 1) -> str:
    return "—" if value is None else f"{value:.{digits}f}"
