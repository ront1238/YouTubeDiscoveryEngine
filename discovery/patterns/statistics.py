"""Lightweight deterministic statistics helpers for Stage 8.3.

No external scientific library is required. Methods are intentionally simple
and documented so that results are reproducible and testable:

* exact two-sided Fisher test for 2x2 binary tables (log-gamma probabilities);
* Welch t-test with a normal-approximation two-sided p-value for numeric
  features (large-sample approximation, reported honestly as such);
* channel-clustered percentile bootstrap confidence intervals;
* Benjamini-Hochberg multiple-testing correction;
* effect sizes (risk difference, odds ratio, Cohen's d).
"""
from __future__ import annotations

import math
import random
from collections.abc import Callable, Mapping, Sequence


def _log_comb(n: int, k: int) -> float:
    if k < 0 or k > n:
        return float("-inf")
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def fisher_exact_two_sided(a: int, b: int, c: int, d: int) -> float | None:
    """Exact two-sided Fisher test for table [[a,b],[c,d]].

    Returns None when a margin is zero (test not defined).
    """

    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (a, b, c, d)):
        raise ValueError("contingency cell counts must be non-negative integers")
    row1 = a + b
    row2 = c + d
    col1 = a + c
    col2 = b + d
    total = row1 + row2
    if total == 0 or row1 == 0 or row2 == 0 or col1 == 0 or col2 == 0:
        return None
    lower = max(0, row1 - col2)
    upper = min(row1, col1)
    log_denom = _log_comb(total, col1)

    def prob(x: int) -> float:
        return math.exp(
            _log_comb(row1, x)
            + _log_comb(row2, col1 - x)
            - log_denom
        )

    observed = prob(a)
    p_value = 0.0
    for x in range(lower, upper + 1):
        current = prob(x)
        if current <= observed + 1e-12:
            p_value += current
    return max(0.0, min(1.0, p_value))


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _variance(values: Sequence[float]) -> float:
    if len(values) < 2:
        return 0.0
    center = _mean(values)
    return sum((value - center) ** 2 for value in values) / (len(values) - 1)


def welch_t_test(
    success_values: Sequence[float], control_values: Sequence[float]
) -> dict[str, float | int | None]:
    """Welch t statistic with normal-approximation two-sided p-value."""

    n1 = len(success_values)
    n2 = len(control_values)
    if n1 < 2 or n2 < 2:
        return {
            "success_n": n1,
            "control_n": n2,
            "mean_success": _mean(success_values) if n1 else None,
            "mean_control": _mean(control_values) if n2 else None,
            "mean_difference": None,
            "t": None,
            "df": None,
            "p_value": None,
            "cohen_d": None,
            "method": "welch_t_normal_approx",
        }
    mean_s = _mean(success_values)
    mean_c = _mean(control_values)
    var_s = _variance(success_values)
    var_c = _variance(control_values)
    diff = mean_s - mean_c
    se_sq = var_s / n1 + var_c / n2
    if se_sq <= 0.0:
        if abs(diff) <= 1e-15:
            return {
                "success_n": n1,
                "control_n": n2,
                "mean_success": mean_s,
                "mean_control": mean_c,
                "mean_difference": 0.0,
                "t": 0.0,
                "df": None,
                "p_value": 1.0,
                "cohen_d": 0.0,
                "method": "welch_t_normal_approx",
            }
        return {
            "success_n": n1,
            "control_n": n2,
            "mean_success": mean_s,
            "mean_control": mean_c,
            "mean_difference": diff,
            "t": None,
            "df": None,
            "p_value": 0.0,
            "cohen_d": None,
            "method": "welch_t_normal_approx",
        }
    se = math.sqrt(se_sq)
    t_stat = diff / se
    # Welch-Satterthwaite degrees of freedom are recorded; p-value uses the
    # normal approximation (documented limitation, not a hidden assumption).
    numerator = se_sq**2
    denominator = 0.0
    if n1 > 1:
        denominator += (var_s / n1) ** 2 / (n1 - 1)
    if n2 > 1:
        denominator += (var_c / n2) ** 2 / (n2 - 1)
    df = numerator / denominator if denominator > 0 else None
    p_value = math.erfc(abs(t_stat) / math.sqrt(2.0))
    pooled = math.sqrt(
        ((n1 - 1) * var_s + (n2 - 1) * var_c) / max(1, n1 + n2 - 2)
    )
    cohen_d = diff / pooled if pooled > 0 else None
    return {
        "success_n": n1,
        "control_n": n2,
        "mean_success": mean_s,
        "mean_control": mean_c,
        "mean_difference": diff,
        "t": t_stat,
        "df": df,
        "p_value": max(0.0, min(1.0, p_value)),
        "cohen_d": cohen_d,
        "method": "welch_t_normal_approx",
    }


def risk_difference(success_support: int, success_n: int, control_support: int, control_n: int) -> float | None:
    if success_n <= 0 or control_n <= 0:
        return None
    return success_support / success_n - control_support / control_n


def odds_ratio(success_support: int, success_n: int, control_support: int, control_n: int) -> float | None:
    """Odds ratio with Haldane-Anscombe 0.5 correction for zero cells."""

    if success_n <= 0 or control_n <= 0:
        return None
    a = success_support
    b = success_n - success_support
    c = control_support
    d = control_n - control_support
    if min(a, b, c, d) == 0:
        a, b, c, d = a + 0.5, b + 0.5, c + 0.5, d + 0.5
    denominator = b * c
    if denominator == 0:
        return None
    return (a * d) / denominator


def percentile(sorted_values: Sequence[float], q: float) -> float | None:
    if not sorted_values:
        return None
    if not 0.0 <= q <= 1.0:
        raise ValueError("q must be between 0 and 1")
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    position = q * (len(sorted_values) - 1)
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return float(sorted_values[lower])
    weight = position - lower
    return float(sorted_values[lower]) * (1.0 - weight) + float(
        sorted_values[upper]
    ) * weight


def cluster_bootstrap_ci(
    success_records: Sequence[Mapping[str, object]],
    control_records: Sequence[Mapping[str, object]],
    statistic: Callable[[list[Mapping[str, object]], list[Mapping[str, object]]], float | None],
    *,
    group_key: str = "channel_id",
    iterations: int = 300,
    seed: int = 42,
    confidence: float = 0.95,
) -> dict[str, object]:
    """Percentile bootstrap resampling independent channel clusters per group."""

    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 1:
        raise ValueError("iterations must be a positive integer")
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must be between 0 and 1")
    rng = random.Random(int(seed))

    def clusters(records: Sequence[Mapping[str, object]]) -> list[list[Mapping[str, object]]]:
        grouped: dict[str, list[Mapping[str, object]]] = {}
        for record in records:
            key = str(record.get(group_key) or "unknown")
            grouped.setdefault(key, []).append(record)
        return [grouped[key] for key in sorted(grouped)]

    success_clusters = clusters(success_records)
    control_clusters = clusters(control_records)
    if not success_clusters or not control_clusters:
        return {"ci_low": None, "ci_high": None, "iterations": 0}

    estimates: list[float] = []
    for _ in range(iterations):
        sampled_success: list[Mapping[str, object]] = []
        for _index in range(len(success_clusters)):
            sampled_success.extend(rng.choice(success_clusters))
        sampled_control: list[Mapping[str, object]] = []
        for _index in range(len(control_clusters)):
            sampled_control.extend(rng.choice(control_clusters))
        value = statistic(sampled_success, sampled_control)
        if value is not None and math.isfinite(float(value)):
            estimates.append(float(value))
    if not estimates:
        return {"ci_low": None, "ci_high": None, "iterations": 0}
    estimates.sort()
    alpha = 1.0 - confidence
    return {
        "ci_low": percentile(estimates, alpha / 2.0),
        "ci_high": percentile(estimates, 1.0 - alpha / 2.0),
        "iterations": len(estimates),
        "bootstrap_mean": _mean(estimates),
        "bootstrap_std": math.sqrt(_variance(estimates)) if len(estimates) > 1 else 0.0,
    }


def benjamini_hochberg(p_values: Sequence[float | None]) -> list[float | None]:
    """Return BH q-values in the original order; None inputs stay None."""

    indexed = [
        (index, float(value))
        for index, value in enumerate(p_values)
        if value is not None
    ]
    result: list[float | None] = [None] * len(p_values)
    if not indexed:
        return result
    m = len(indexed)
    ordered = sorted(indexed, key=lambda item: (item[1], item[0]))
    adjusted: list[float] = [0.0] * m
    running = 1.0
    for rank in range(m, 0, -1):
        original_index, p_value = ordered[rank - 1]
        candidate = p_value * m / rank
        running = min(running, candidate)
        adjusted[rank - 1] = min(1.0, max(0.0, running))
    for position, (original_index, _p) in enumerate(ordered):
        result[original_index] = adjusted[position]
    return result


__all__ = [
    "benjamini_hochberg",
    "cluster_bootstrap_ci",
    "fisher_exact_two_sided",
    "odds_ratio",
    "percentile",
    "risk_difference",
    "welch_t_test",
]
