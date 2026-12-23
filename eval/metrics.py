"""Metrics shared by both local evaluations."""

from math import ceil


def percentile(values: list[float], pct: float, *, digits: int = 2) -> float:
    """Nearest rank, using one-based ceil(N * p / 100)."""
    if not values or not 0 < pct <= 100:
        raise ValueError("分位数需要非空样本且百分比在 (0, 100] 内")
    return round(sorted(values)[ceil(len(values) * pct / 100) - 1], digits)
